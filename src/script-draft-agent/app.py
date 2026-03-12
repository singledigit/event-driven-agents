"""Script Draft Phase Agent for the Content Prep Agent pipeline.

Uses Claude Sonnet 4 via Strands Agent to generate a full video script
integrating narrative sections and demo walkthroughs from the outline and
demo code. Returns structured output matching ScriptDraftOutput schema.
"""

import json
import re
import traceback

from botocore.config import Config as BotocoreConfig
from strands import Agent
from strands.models import BedrockModel

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


SYSTEM_PROMPT = """You are a script drafting agent for a video content preparation pipeline.

Your job is to generate a full video script that integrates narrative sections and demo walkthroughs based on a video outline and demo code. The script should be production-ready, clearly separating spoken narration from visual/demo instructions.

For each request, you must:
1. Create a descriptive **title** for the script (matching or refining the outline title).
2. Produce **sections** — an ordered list of script segments. Each section has a type:
   - "narration": Spoken content the presenter reads aloud. Must have non-empty "content".
   - "demo": A live demo walkthrough referencing generated demo code. Must have a non-empty "demo_ref" linking to a demo code segment_id.
   - "transition": Brief bridging text between major sections.
3. Include optional **speaker_cues** — delivery notes for the presenter (tone, pacing, emphasis).
4. Include optional **demo_ref** — for demo sections, the segment_id of the corresponding demo code.
5. Include optional **visual_notes** — notes about on-screen visuals, slides, or graphics.

You MUST respond with ONLY a valid JSON object in this exact format:
{
  "title": "<script title>",
  "sections": [
    {
      "type": "<narration|demo|transition>",
      "content": "<section content text>",
      "speaker_cues": "<optional delivery notes or null>",
      "demo_ref": "<optional demo segment_id or null>",
      "visual_notes": "<optional visual/screen notes or null>"
    },
    ...
  ]
}

Rules:
- title must be non-empty.
- sections must contain at least one "narration" section and at least one "demo" section.
- Each section must have a valid "type": one of "narration", "demo", or "transition".
- Narration sections must have non-empty "content".
- Demo sections must have a non-empty "demo_ref" that matches a demo code segment_id.
- Demo sections should also have "content" describing the walkthrough.
- Transition sections should have "content" with bridging text.
- speaker_cues, demo_ref, and visual_notes are optional (use null if not applicable).
- The script should flow naturally, integrating narration and demos seamlessly.
- Do not include any text outside the JSON object."""


def create_agent() -> Agent:
    """Create a Strands Agent configured for script drafting.

    Returns:
        A Strands Agent using Claude Sonnet 4 with the script draft system prompt.
    """
    model = BedrockModel(model_id="us.anthropic.claude-sonnet-4-20250514-v1:0", streaming=False, boto_client_config=BOTO_CONFIG)
    return Agent(model=model, system_prompt=SYSTEM_PROMPT)


def _build_prompt(phase_input: dict) -> str:
    """Build the script draft prompt from phase input, handling iteration.

    Args:
        phase_input: Dict with outline, demo_code, topic, parameters, and
            optionally previous_output and feedback for iteration.

    Returns:
        A formatted prompt string for the script draft agent.
    """
    topic = phase_input.get("topic", "")
    parameters = phase_input.get("parameters", {})
    outline = phase_input.get("outline", {})
    demo_code = phase_input.get("demo_code", {})

    prompt_parts = [
        f"Draft a full video script for the following topic: {topic}"
    ]

    if parameters:
        param_str = ", ".join(f"{k}: {v}" for k, v in parameters.items())
        prompt_parts.append(f"Additional context and parameters: {param_str}")

    if outline:
        prompt_parts.append(
            "Use the following outline to structure the script. "
            "Each outline section should map to one or more script sections:"
        )
        prompt_parts.append(f"Outline:\n{json.dumps(outline, indent=2)}")

    if demo_code:
        prompt_parts.append(
            "Use the following demo code for demo walkthrough sections. "
            "Reference each demo by its segment_id in the demo_ref field:"
        )
        prompt_parts.append(f"Demo Code:\n{json.dumps(demo_code, indent=2)}")

    previous_output = phase_input.get("previous_output")
    feedback = phase_input.get("feedback")

    if previous_output and feedback:
        prompt_parts.append(
            "You previously produced the following script draft. "
            "The user has requested revisions. Please revise the script "
            "based on the feedback provided."
        )
        prompt_parts.append(
            f"Previous output:\n{json.dumps(previous_output, indent=2)}"
        )
        prompt_parts.append(f"User feedback: {feedback}")

    return "\n\n".join(prompt_parts)


def _parse_output(result) -> dict:
    """Parse the agent response into a ScriptDraftOutput-compatible dict.

    Extracts JSON from the agent's text output and validates required fields.

    Args:
        result: The result object returned by the Strands Agent.

    Returns:
        A dict matching the ScriptDraftOutput schema.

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
        raise ValueError("Script draft output 'title' must be a non-empty string")

    # Validate sections
    sections = data.get("sections", [])
    if not isinstance(sections, list) or len(sections) == 0:
        raise ValueError("Script draft output 'sections' must be a non-empty list")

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

        # Narration sections must have non-empty content
        if section_type == "narration":
            has_narration = True
            if not content:
                raise ValueError(
                    f"Narration section {i} must have non-empty 'content'"
                )

        # Demo sections must have non-empty demo_ref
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
            "Script draft must contain at least one 'narration' section"
        )
    if not has_demo:
        raise ValueError(
            "Script draft must contain at least one 'demo' section"
        )

    return {
        "title": title,
        "sections": validated_sections,
    }


def run(phase_input: dict) -> dict:
    """Execute the script draft agent with the given phase input.

    Args:
        phase_input: Dict containing outline, demo_code, topic, parameters,
            and optionally previous_output and feedback for iteration.

    Returns:
        A dict matching the ScriptDraftOutput schema with title and sections.
    """
    agent = create_agent()
    prompt = _build_prompt(phase_input)
    result = agent(prompt)
    return _parse_output(result)


def handler(event, context):
    """Lambda handler for the script draft agent.

    Extracts _callback_id from the event, runs the agent, and sends the
    result back to the orchestrator's durable execution via callback.
    """
    callback_id = event.pop("_callback_id", None)

    try:
        result = run(event)
    except Exception as exc:
        if callback_id:
            _send_callback(callback_id, {"_error": True, "message": str(exc)})
        raise RuntimeError(f"Script draft agent failed: {exc}") from exc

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
