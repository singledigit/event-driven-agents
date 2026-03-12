"""Script Edit Phase Agent for the Content Prep Agent pipeline.

Uses Claude Sonnet 4.5 via Strands Agent to review and improve a draft script
for clarity, pacing, and engagement. Preserves demo_ref values from the input
draft. Returns structured output matching ScriptEditOutput schema.
"""

import json
import re
import traceback

from botocore.config import Config as BotocoreConfig
from strands import Agent
from strands.models import BedrockModel

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


SYSTEM_PROMPT = """You are a script editing agent for a video content preparation pipeline.

Your job is to review and improve a draft video script for clarity, pacing, and engagement while preserving technical accuracy — especially in demo walkthrough sections.

For each request, you must:
1. Refine the **title** for clarity and impact (or keep it if already strong).
2. Edit **sections** — improve wording, pacing, transitions, and engagement across all sections.
   - "narration": Polish spoken content for natural delivery, clarity, and audience engagement.
   - "demo": Improve walkthrough descriptions while preserving technical accuracy. CRITICAL: You MUST keep the exact same "demo_ref" value from the input draft for every demo section. Do NOT change, remove, or rename any demo_ref.
   - "transition": Sharpen bridging text for smooth flow between sections.
3. Preserve all **speaker_cues** where appropriate, and add or refine them for better delivery.
4. CRITICAL: Preserve ALL **demo_ref** values exactly as they appear in the input draft. Every demo section in your output must have the same demo_ref as the corresponding demo section in the input.
5. Preserve or refine **visual_notes** for on-screen visuals, slides, or graphics.
6. Provide **edit_notes** — a list of strings summarizing the key changes you made.

You MUST respond with ONLY a valid JSON object in this exact format:
{
  "title": "<edited script title>",
  "sections": [
    {
      "type": "<narration|demo|transition>",
      "content": "<edited section content>",
      "speaker_cues": "<optional delivery notes or null>",
      "demo_ref": "<MUST match input draft demo_ref exactly, or null for non-demo sections>",
      "visual_notes": "<optional visual/screen notes or null>"
    },
    ...
  ],
  "edit_notes": ["<change summary 1>", "<change summary 2>", ...]
}

Rules:
- title must be non-empty.
- sections must contain at least one "narration" section and at least one "demo" section.
- Each section must have a valid "type": one of "narration", "demo", or "transition".
- Narration sections must have non-empty "content".
- Demo sections must have a non-empty "demo_ref" that EXACTLY matches the corresponding demo_ref from the input draft.
- edit_notes must be a non-empty list summarizing the changes you made.
- Do NOT drop, reorder, or merge demo sections in a way that loses any demo_ref.
- Improve clarity, pacing, and engagement without altering technical meaning.
- Do not include any text outside the JSON object."""


def create_agent() -> Agent:
    """Create a Strands Agent configured for script editing.

    Returns:
        A Strands Agent using Claude Sonnet 4.5 with the script edit system prompt.
    """
    model = BedrockModel(model_id="us.anthropic.claude-sonnet-4-5-20250929-v1:0", streaming=False, boto_client_config=BOTO_CONFIG)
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


def _parse_output(result) -> dict:
    """Parse the agent response into a ScriptEditOutput-compatible dict.

    Extracts JSON from the agent's text output and validates required fields.

    Args:
        result: The result object returned by the Strands Agent.

    Returns:
        A dict matching the ScriptEditOutput schema.

    Raises:
        ValueError: If the response cannot be parsed or is missing required fields.
    """
    try:
        text = str(result)
    except Exception as exc:
        raise ValueError(f"Failed to read agent response: {exc}") from exc

    json_match = re.search(r"\{[\s\S]*\}", text)
    if not json_match:
        raise ValueError(f"No JSON found in agent response: {text!r}")

    try:
        data = json.loads(json_match.group())
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in agent response: {exc}") from exc

    # Validate title
    title = data.get("title", "")
    if not title or not isinstance(title, str):
        raise ValueError("Script edit output 'title' must be a non-empty string")

    # Validate sections
    sections = data.get("sections", [])
    if not isinstance(sections, list) or len(sections) == 0:
        raise ValueError("Script edit output 'sections' must be a non-empty list")

    valid_types = {"narration", "demo", "transition"}
    has_narration = False
    has_demo = False

    validated_sections = []
    for i, section in enumerate(sections):
        if not isinstance(section, dict):
            raise ValueError(f"Section {i} must be a dict")

        section_type = section.get("type", "")
        if section_type not in valid_types:
            raise ValueError(
                f"Section {i} 'type' must be one of {valid_types}, "
                f"got '{section_type}'"
            )

        content = section.get("content", "")
        if not isinstance(content, str):
            raise ValueError(f"Section {i} 'content' must be a string")

        if section_type == "narration":
            has_narration = True
            if not content:
                raise ValueError(
                    f"Narration section {i} must have non-empty 'content'"
                )

        if section_type == "demo":
            has_demo = True
            demo_ref = section.get("demo_ref", "")
            if not demo_ref or not isinstance(demo_ref, str):
                raise ValueError(
                    f"Demo section {i} must have a non-empty 'demo_ref'"
                )

        validated_sections.append({
            "type": section_type,
            "content": content,
            "speaker_cues": section.get("speaker_cues"),
            "demo_ref": section.get("demo_ref"),
            "visual_notes": section.get("visual_notes"),
        })

    if not has_narration:
        raise ValueError(
            "Script edit must contain at least one 'narration' section"
        )
    if not has_demo:
        raise ValueError(
            "Script edit must contain at least one 'demo' section"
        )

    # Validate edit_notes
    edit_notes = data.get("edit_notes", [])
    if not isinstance(edit_notes, list) or len(edit_notes) == 0:
        raise ValueError(
            "Script edit output 'edit_notes' must be a non-empty list"
        )

    return {
        "title": title,
        "sections": validated_sections,
        "edit_notes": edit_notes,
    }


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
    result = agent(prompt)
    return _parse_output(result)


def handler(event, context):
    """Lambda handler for the script edit agent.

    Extracts _callback_id from the event, runs the agent, and sends the
    result back to the orchestrator's durable execution via callback.
    """
    callback_id = event.pop("_callback_id", None)

    try:
        result = run(event)
    except Exception as exc:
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
