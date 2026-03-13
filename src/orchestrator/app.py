"""Orchestrator handler with durable execution for the Content Prep Agent pipeline.

Coordinates the full content preparation pipeline: classify task, execute phases
in sequence (research → outline → demo_code → script_draft → script_edit),
with human-in-the-loop gates at each phase boundary via Telegram.
"""

import json

from aws_durable_execution_sdk_python import (
    durable_execution,
    durable_step,
    DurableContext,
    StepContext,
)
from aws_durable_execution_sdk_python.config import Duration, StepConfig, StepSemantics, WaitForCallbackConfig
from aws_durable_execution_sdk_python.exceptions import CallbackError

from models import Phase, PipelineRun, TaskClassification
from task_router import classify_task, ClassificationError
from phase_runner import invoke_phase_agent_async
from telegram_notifier import notify_telegram, notify_telegram_info, send_approval_mode_prompt
from artifact_store import upload_artifact, upload_summary


# Ordered pipeline phases
PHASE_SEQUENCE = [
    Phase.RESEARCH,
    Phase.OUTLINE,
    Phase.DEMO_CODE,
    Phase.SCRIPT_DRAFT,
    Phase.SCRIPT_EDIT,
]


# ---- Durable Steps (decorated for automatic naming and reuse) ----


@durable_step
def classify_task_step(step_ctx: StepContext, user_message: str) -> dict:
    """Classify the user message into a pipeline configuration."""
    try:
        tc = classify_task(user_message)
        return {
            "ok": True,
            "result": {
                "topic": tc.topic,
                "scope": tc.scope,
                "start_phase": tc.start_phase.value,
                "parameters": tc.parameters,
            },
        }
    except ClassificationError as exc:
        return {"ok": False, "reason": str(exc)}


@durable_step
def create_pipeline_run_step(step_ctx: StepContext, chat_id: str, topic: str, scope: str, start_phase: str, parameters: dict) -> dict:
    """Create a PipelineRun and return its serializable state."""
    classification = TaskClassification(
        topic=topic, scope=scope,
        start_phase=Phase(start_phase), parameters=parameters,
    )
    run = PipelineRun(
        chat_id=chat_id,
        classification=classification,
        current_phase=classification.start_phase,
    )
    return {
        "run_id": run.run_id,
        "chat_id": run.chat_id,
        "start_phase": start_phase,
        "created_at": run.created_at,
        "status": run.status,
    }


@durable_step
def send_telegram_step(step_ctx: StepContext, chat_id: str, phase: str, output: dict, callback_id: str = "", artifact_url: str = "") -> None:
    """Send a message to Telegram. Reusable for all notifications.

    Uses AT_MOST_ONCE_PER_RETRY semantics because Telegram sends are not
    idempotent — duplicate messages would confuse the user.
    """
    notify_telegram(chat_id=chat_id, phase=phase, output=output, callback_id=callback_id, artifact_url=artifact_url)


@durable_step
def send_telegram_info_step(step_ctx: StepContext, chat_id: str, phase: str, output: dict, artifact_url: str = "") -> None:
    """Send phase output to Telegram without approval buttons (auto-approve mode).

    Uses AT_MOST_ONCE_PER_RETRY semantics because Telegram sends are not
    idempotent — duplicate messages would confuse the user.
    """
    notify_telegram_info(chat_id=chat_id, phase=phase, output=output, artifact_url=artifact_url)


@durable_step
def upload_artifact_step(step_ctx: StepContext, run_id: str, phase: str, output: dict) -> str:
    """Upload phase output as markdown to S3 and return a presigned URL."""
    return upload_artifact(run_id=run_id, phase=phase, output=output)


@durable_step
def upload_summary_step(step_ctx: StepContext, run_id: str, topic: str, phase_outputs: dict) -> str:
    """Upload combined summary of all phase outputs and return a presigned URL."""
    return upload_summary(run_id=run_id, topic=topic, phase_outputs=phase_outputs)


# Step config for non-idempotent Telegram sends
_TELEGRAM_STEP_CONFIG = StepConfig(
    step_semantics=StepSemantics.AT_MOST_ONCE_PER_RETRY,
)


# ---- Pure helpers (deterministic, no side effects) ----


def _build_phase_input(phase, classification, phase_outputs):
    """Build the input dict for a given phase based on previous phase outputs."""
    base = {
        "topic": classification.topic,
        "parameters": classification.parameters,
    }

    if phase == Phase.RESEARCH:
        return base
    if phase == Phase.OUTLINE:
        return {**base, "research": phase_outputs.get(Phase.RESEARCH, {})}
    if phase == Phase.DEMO_CODE:
        return {**base, "outline": phase_outputs.get(Phase.OUTLINE, {})}
    if phase == Phase.SCRIPT_DRAFT:
        return {
            **base,
            "outline": phase_outputs.get(Phase.OUTLINE, {}),
            "demo_code": phase_outputs.get(Phase.DEMO_CODE, {}),
        }
    if phase == Phase.SCRIPT_EDIT:
        return {**base, "draft_script": phase_outputs.get(Phase.SCRIPT_DRAFT, {})}
    return base


_AGENT_MAX_RETRIES = 3


def _invoke_agent_and_wait(context: DurableContext, phase: str, phase_input: dict, iteration: int = 0):
    """Invoke a phase agent async and wait for its callback.

    Retries up to _AGENT_MAX_RETRIES times on failure before giving up.
    Returns the agent output dict, or a dict with _error on failure.
    """
    last_error = None

    for attempt in range(_AGENT_MAX_RETRIES):
        def _submit(callback_id: str, ctx, _phase=phase, _input=phase_input):
            invoke_phase_agent_async(_phase, _input, callback_id)

        if iteration == 0:
            wait_name = f"{phase}/agent" if attempt == 0 else f"{phase}/agent-retry-{attempt}"
        else:
            wait_name = f"{phase}/agent-revision-{iteration}" if attempt == 0 else f"{phase}/agent-revision-{iteration}-retry-{attempt}"

        try:
            output = context.wait_for_callback(
                submitter=_submit,
                name=wait_name,
                config=WaitForCallbackConfig(timeout=Duration.from_minutes(15)),
            )

            if isinstance(output, str):
                output = json.loads(output)

            return output

        except CallbackError as error:
            last_error = error
            if error.error_type == "Timeout":
                context.logger.warn(f"Agent callback timed out for phase '{phase}' (attempt {attempt + 1}/{_AGENT_MAX_RETRIES})")
            else:
                context.logger.error(f"Agent callback failed for phase '{phase}' (attempt {attempt + 1}/{_AGENT_MAX_RETRIES}): {error}")

        except Exception as exc:
            last_error = exc
            context.logger.error(f"Unexpected error waiting for phase '{phase}' (attempt {attempt + 1}/{_AGENT_MAX_RETRIES}): {exc}")

    context.logger.error(f"Phase '{phase}' failed after {_AGENT_MAX_RETRIES} attempts")
    return {"_error": True, "phase": phase, "error_type": getattr(last_error, "error_type", "unknown")}


# ---- Main handler ----


@durable_execution
def handler(event: dict, context: DurableContext) -> dict:
    """Main orchestrator entry point."""
    chat_id = event.get("chat_id", "")
    user_message = event.get("user_message", "")

    context.logger.info(f"Pipeline started for chat_id={chat_id}")

    # Step 1: Classify the task
    classify_result = context.step(classify_task_step(user_message))

    if not classify_result["ok"]:
        context.logger.info(f"Task unclassifiable: {classify_result['reason']}")
        context.step(send_telegram_step(
            chat_id=chat_id,
            phase="clarification",
            output={
                "message": "I couldn't figure out a video topic from that message. "
                           "Please send a new message with a clearer description of "
                           "what you'd like to create content about.",
            },
        ), config=_TELEGRAM_STEP_CONFIG)
        return {"status": "unclassifiable", "reason": classify_result["reason"]}

    cr = classify_result["result"]
    classification = TaskClassification(
        topic=cr["topic"], scope=cr["scope"],
        start_phase=Phase(cr["start_phase"]), parameters=cr["parameters"],
    )

    # Step 2: Create the pipeline run
    run = context.step(create_pipeline_run_step(
        chat_id=chat_id,
        topic=cr["topic"], scope=cr["scope"],
        start_phase=cr["start_phase"], parameters=cr["parameters"],
    ))

    run_id = run["run_id"]
    start_phase = Phase(run["start_phase"])

    context.logger.info(f"Pipeline run created: run_id={run_id}, topic={classification.topic}, start_phase={start_phase.value}")

    # Step 3: Send pipeline confirmation and ask for approval mode
    context.step(send_telegram_step(
        chat_id=chat_id,
        phase="pipeline_start",
        output={
            "run_id": run_id,
            "topic": classification.topic,
            "start_phase": start_phase.value,
            "scope": classification.scope,
        },
    ), config=_TELEGRAM_STEP_CONFIG)

    # Step 3b: Wait for user to choose approval mode
    def _send_mode_prompt(callback_id: str, ctx):
        send_approval_mode_prompt(chat_id=chat_id, callback_id=callback_id, topic=classification.topic)

    mode_result = context.wait_for_callback(
        submitter=_send_mode_prompt,
        name="approval-mode-choice",
        config=WaitForCallbackConfig(timeout=Duration.from_days(30)),
    )

    if isinstance(mode_result, str):
        mode_result = json.loads(mode_result)

    auto_approve = mode_result.get("mode") == "auto"

    context.logger.info(f"Approval mode selected: {'auto' if auto_approve else 'review'}")

    if auto_approve:
        context.step(send_telegram_step(
            chat_id=chat_id, phase="status",
            output={"message": "⏩ Auto-approve enabled. All phases will run back-to-back. Results will be sent as they complete."},
        ), config=_TELEGRAM_STEP_CONFIG)
    else:
        context.step(send_telegram_step(
            chat_id=chat_id, phase="status",
            output={"message": "🔍 Review mode. You'll approve each phase before the next one starts."},
        ), config=_TELEGRAM_STEP_CONFIG)

    # Step 4: Execute phases in sequence
    start_idx = PHASE_SEQUENCE.index(start_phase)
    phases_to_run = PHASE_SEQUENCE[start_idx:]
    phase_outputs = {}
    current_idx = 0

    while current_idx < len(phases_to_run):
        phase = phases_to_run[current_idx]
        phase_input = _build_phase_input(phase, classification, phase_outputs)
        iteration = 0

        context.logger.info(f"Starting phase: {phase.value}")

        # Run the agent async — it calls back when done
        output = _invoke_agent_and_wait(context, phase.value, phase_input)
        if output is None or (isinstance(output, dict) and output.get("_error")):
            context.logger.error(f"Phase '{phase.value}' failed")
            context.step(send_telegram_step(
                chat_id=chat_id, phase=phase.value,
                output={
                    "status": "failed", "run_id": run_id, "phase": phase.value,
                    "message": f"Phase '{phase.value}' failed. Pipeline {run_id} stopped.",
                },
            ), config=_TELEGRAM_STEP_CONFIG)
            return {
                "run_id": run_id, "status": "failed",
                "failed_phase": phase.value,
                "phase_outputs": {p.value: o for p, o in phase_outputs.items()},
            }

        # Upload artifact to S3 and get presigned URL
        artifact_url = context.step(upload_artifact_step(
            run_id=run_id, phase=phase.value, output=output,
        ))

        # Auto-approve path: send output without buttons, move to next phase
        if auto_approve:
            context.step(send_telegram_info_step(
                chat_id=chat_id, phase=phase.value, output=output, artifact_url=artifact_url,
            ), config=_TELEGRAM_STEP_CONFIG)
            phase_outputs[phase] = output
            current_idx += 1

            if current_idx < len(phases_to_run):
                next_phase = phases_to_run[current_idx]
                next_label = next_phase.value.replace("_", " ").title()
                context.step(send_telegram_step(
                    chat_id=chat_id, phase="status",
                    output={"message": f"Starting {next_label}..."},
                ), config=_TELEGRAM_STEP_CONFIG)
            else:
                context.step(send_telegram_step(
                    chat_id=chat_id, phase="status",
                    output={"message": f"🎉 All phases complete! Pipeline {run_id} finished."},
                ), config=_TELEGRAM_STEP_CONFIG)
            continue

        # Human review loop
        while True:
            _phase = phase.value
            _output = output
            _artifact_url = artifact_url

            def _send_for_review(callback_id: str, ctx, _p=_phase, _o=_output, _url=_artifact_url):
                notify_telegram(chat_id=chat_id, phase=_p, output=_o, callback_id=callback_id, artifact_url=_url)

            review_name = f"{phase.value}/review" if iteration == 0 else f"{phase.value}/review-{iteration}"
            callback_result = context.wait_for_callback(
                submitter=_send_for_review,
                name=review_name,
                config=WaitForCallbackConfig(timeout=Duration.from_days(30)),
            )

            if isinstance(callback_result, str):
                callback_result = json.loads(callback_result)

            action = callback_result.get("action", "approve")

            if action == "approve":
                context.logger.info(f"Phase '{phase.value}' approved")
                phase_outputs[phase] = output
                current_idx += 1

                if current_idx < len(phases_to_run):
                    next_phase = phases_to_run[current_idx]
                    approved_label = phase.value.replace("_", " ").title()
                    next_label = next_phase.value.replace("_", " ").title()
                    context.step(send_telegram_step(
                        chat_id=chat_id, phase="status",
                        output={"message": f"✅ {approved_label} approved. Starting {next_label}..."},
                    ), config=_TELEGRAM_STEP_CONFIG)
                else:
                    context.step(send_telegram_step(
                        chat_id=chat_id, phase="status",
                        output={"message": f"🎉 All phases complete! Pipeline {run_id} finished."},
                    ), config=_TELEGRAM_STEP_CONFIG)
                break

            elif action == "iterate":
                feedback = callback_result.get("feedback", "")
                iteration += 1

                context.logger.info(f"Phase '{phase.value}' iteration {iteration} requested")

                phase_label = phase.value.replace("_", " ").title()
                context.step(send_telegram_step(
                    chat_id=chat_id, phase="status",
                    output={"message": f"🔄 Revising {phase_label} with your feedback..."},
                ), config=_TELEGRAM_STEP_CONFIG)

                iterate_input = {
                    **phase_input,
                    "previous_output": output,
                    "feedback": feedback,
                }
                output = _invoke_agent_and_wait(context, phase.value, iterate_input, iteration=iteration)
                if output is None or (isinstance(output, dict) and output.get("_error")):
                    context.logger.error(f"Phase '{phase.value}' failed during revision {iteration}")
                    context.step(send_telegram_step(
                        chat_id=chat_id, phase=phase.value,
                        output={
                            "status": "failed", "run_id": run_id, "phase": phase.value,
                            "message": f"Phase '{phase.value}' failed during revision. Pipeline {run_id} stopped.",
                        },
                    ), config=_TELEGRAM_STEP_CONFIG)
                    return {
                        "run_id": run_id, "status": "failed",
                        "failed_phase": phase.value,
                        "phase_outputs": {p.value: o for p, o in phase_outputs.items()},
                    }

                # Upload revised artifact
                artifact_url = context.step(upload_artifact_step(
                    run_id=run_id, phase=phase.value, output=output,
                ))

            elif action == "go_back":
                target = callback_result.get("target_phase", "")
                target_phase = Phase(target)
                context.logger.info(f"Going back from '{phase.value}' to '{target}'")
                if target_phase in [p for p in phases_to_run[:current_idx]]:
                    current_idx = phases_to_run.index(target_phase)
                break

    # Step 5: Upload final summary and notify
    context.logger.info(f"All phases complete, uploading summary for run_id={run_id}")
    summary_outputs = {p.value: o for p, o in phase_outputs.items()}
    summary_url = context.step(upload_summary_step(
        run_id=run_id, topic=classification.topic, phase_outputs=summary_outputs,
    ))

    context.step(send_telegram_step(
        chat_id=chat_id, phase="summary",
        output={"message": "📋 Pipeline complete."},
        artifact_url=summary_url,
    ), config=_TELEGRAM_STEP_CONFIG)

    return {
        "run_id": run_id,
        "status": "completed",
        "summary_url": summary_url,
        "phase_outputs": summary_outputs,
    }
