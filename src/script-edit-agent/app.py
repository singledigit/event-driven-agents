"""Script Edit Phase Agent for the Content Prep Agent pipeline.

Uses Claude Sonnet 4.5 via Strands Agent to review and improve a draft script
for clarity, pacing, and engagement. Preserves demo_ref values from the input
draft. Returns structured output matching ScriptEditOutput schema.
"""

import json
from enum import Enum
from typing import Optional

from botocore.config import Config as BotocoreConfig
from pydantic import BaseModel, Field, model_validator
from strands import Agent
from strands.models import BedrockModel
from strands.types.exceptions import StructuredOutputException

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


# ---- Pydantic output models ----


class SectionType(str, Enum):
    NARRATION = "narration"
    DEMO = "demo"
    TRANSITION = "transition"


class EditedSection(BaseModel):
    """A single edited section of the video script."""

    type: SectionType = Field(description="Section type: narration, demo, or transition")
    content: str = Field(default="", description="Edited section content")
    speaker_cues: Optional[str] = Field(default=None, description="Delivery notes for the presenter")
    demo_ref: Optional[str] = Field(default=None, description="Must match input draft demo_ref exactly")
    visual_notes: Optional[str] = Field(default=None, description="Notes about on-screen visuals")

    @model_validator(mode="after")
    def validate_section(self):
        if self.type == SectionType.NARRATION and not self.content:
            raise ValueError("Narration sections must have non-empty content")
        if self.type == SectionType.DEMO and (not self.demo_ref or not isinstance(self.demo_ref, str)):
            raise ValueError("Demo sections must have a non-empty demo_ref")
        return self


class ScriptEditOutput(BaseModel):
    """Structured script edit output."""

    title: str = Field(min_length=1, description="Edited script title")
    sections: list[EditedSection] = Field(min_length=1, description="Ordered list of edited sections")
    edit_notes: list[str] = Field(min_length=1, description="Summary of key changes made")

    @model_validator(mode="after")
    def check_section_types(self):
        has_narration = any(s.type == SectionType.NARRATION for s in self.sections)
        has_demo = any(s.type == SectionType.DEMO for s in self.sections)
        if not has_narration:
            raise ValueError("Script edit must contain at least one narration section")
        if not has_demo:
            raise ValueError("Script edit must contain at least one demo section")
        return self


SYSTEM_PROMPT = """You are a script editing agent for a video content preparation pipeline.

Your job is to review and improve a draft video script for clarity, pacing, and engagement while preserving technical accuracy — especially in demo walkthrough sections.

For each request, you must:
1. Refine the title for clarity and impact (or keep it if already strong).
2. Edit sections — improve wording, pacing, transitions, and engagement across all sections.
   - "narration": Polish spoken content for natural delivery, clarity, and audience engagement.
   - "demo": Improve walkthrough descriptions while preserving technical accuracy. CRITICAL: You MUST keep the exact same demo_ref value from the input draft for every demo section. Do NOT change, remove, or rename any demo_ref.
   - "transition": Sharpen bridging text for smooth flow between sections.
3. Preserve all speaker_cues where appropriate, and add or refine them for better delivery.
4. CRITICAL: Preserve ALL demo_ref values exactly as they appear in the input draft. Every demo section in your output must have the same demo_ref as the corresponding demo section in the input.
5. Preserve or refine visual_notes for on-screen visuals, slides, or graphics.
6. Provide edit_notes — a list of strings summarizing the key changes you made.

Do NOT drop, reorder, or merge demo sections in a way that loses any demo_ref.
Improve clarity, pacing, and engagement without altering technical meaning."""


def create_agent() -> Agent:
    """Create a Strands Agent configured for script editing.

    Returns:
        A Strands Agent using Claude Sonnet 4.5 with the script edit system prompt.
    """
    model = BedrockModel(
        model_id="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        streaming=False,
        boto_client_config=BOTO_CONFIG,
    )
    return Agent(model=model, system_prompt=SYSTEM_PROMPT)


def _build_prompt(phase_input: dict) -> str:
    """Build the script edit prompt from phase input, handling iteration.

    Args:
        phase_input: Dict with draft_script, topic, parameters, and
            optionally previous_output and feedback for iteration.

    Returns:
        A formatted prompt string for the script edit agent.
    """
    topic = phase_input.get("topic", "")
    parameters = phase_input.get("parameters", {})
    draft_script = phase_input.get("draft_script", {})

    prompt_parts = [
        f"Edit and polish the following video script for the topic: {topic}"
    ]

    if parameters:
        param_str = ", ".join(f"{k}: {v}" for k, v in parameters.items())
        prompt_parts.append(f"Additional context and parameters: {param_str}")

    if draft_script:
        prompt_parts.append(
            "Here is the draft script to edit. "
            "CRITICAL: You MUST preserve all demo_ref values exactly as they "
            "appear below. Do not change, remove, or rename any demo_ref."
        )
        prompt_parts.append(
            f"Draft Script:\n{json.dumps(draft_script, indent=2)}"
        )

    previous_output = phase_input.get("previous_output")
    feedback = phase_input.get("feedback")

    if previous_output and feedback:
        prompt_parts.append(
            "You previously produced the following edited script. "
            "The user has requested further revisions. Please apply the "
            "feedback while maintaining overall script coherence."
        )
        prompt_parts.append(
            f"Previous output:\n{json.dumps(previous_output, indent=2)}"
        )
        prompt_parts.append(f"User feedback: {feedback}")

    return "\n\n".join(prompt_parts)


def run(phase_input: dict) -> dict:
    """Execute the script edit agent with the given phase input.

    Args:
        phase_input: Dict containing draft_script, topic, parameters,
            and optionally previous_output and feedback for iteration.

    Returns:
        A dict matching the ScriptEditOutput schema with title, sections,
        and edit_notes.
    """
    agent = create_agent()
    prompt = _build_prompt(phase_input)
    result = agent(prompt, structured_output_model=ScriptEditOutput)
    output: ScriptEditOutput = result.structured_output
    return output.model_dump()


def handler(event, context):
    """Lambda handler for the script edit agent.

    Extracts _callback_id from the event, runs the agent, and sends the
    result back to the orchestrator's durable execution via callback.
    """
    callback_id = event.pop("_callback_id", None)

    try:
        result = run(event)
    except (StructuredOutputException, Exception) as exc:
        if callback_id:
            _send_callback(callback_id, {"_error": True, "message": str(exc)})
        raise RuntimeError(f"Script edit agent failed: {exc}") from exc

    if callback_id:
        _send_callback(callback_id, result)

    return result


def _send_callback(callback_id: str, result: dict) -> None:
    """Send result back to the orchestrator via durable execution callback."""
    import boto3

    client = boto3.client("lambda")
    client.send_durable_execution_callback_success(
        CallbackId=callback_id,
        Result=json.dumps(result),
    )
