"""Outline Phase Agent for the Content Prep Agent pipeline.

Uses Claude Sonnet 4 via Strands Agent to generate a structured video outline
from research material. Returns structured outline output with sections,
talking points, estimated duration, and narrative arc.
"""

import json
import re
import traceback

from botocore.config import Config as BotocoreConfig
from strands import Agent
from strands.models import BedrockModel

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


SYSTEM_PROMPT = """You are a video outline agent for a content preparation pipeline.

Your job is to create a structured, compelling video outline from research material. The outline should provide a clear narrative arc suitable for long-form video content.

For each request, you must:
1. Create a descriptive **title** for the video.
2. Define **sections** — each with a heading, key talking points, and optionally a demo segment identifier if the section involves a live demonstration.
3. Provide an **estimated_duration** — a rough time estimate for the full video (e.g., "15-20 minutes").
4. Describe the **narrative_arc** — a brief description of how the video flows from introduction through to conclusion.

You MUST respond with ONLY a valid JSON object in this exact format:
{
  "title": "<descriptive video title>",
  "sections": [
    {
      "heading": "<section heading>",
      "talking_points": ["<point 1>", "<point 2>", ...],
      "demo_segment": "<demo segment identifier or null if no demo>"
    },
    ...
  ],
  "estimated_duration": "<estimated duration string>",
  "narrative_arc": "<description of the narrative flow>"
}

Rules:
- title must be non-empty and descriptive.
- sections must contain at least one section.
- Each section must have a non-empty "heading" and a non-empty "talking_points" list.
- "demo_segment" is optional and should be null or omitted if the section has no demo.
- estimated_duration must be a non-empty string.
- narrative_arc must be a non-empty string describing the overall flow.
- Organize sections to support a logical narrative flow suitable for long-form video.
- Do not include any text outside the JSON object."""


def create_agent() -> Agent:
    """Create a Strands Agent configured for outline generation.

    Returns:
        A Strands Agent using Claude Sonnet 4 with the outline system prompt.
    """
    model = BedrockModel(model_id="us.anthropic.claude-sonnet-4-20250514-v1:0", streaming=False, boto_client_config=BOTO_CONFIG)
    return Agent(model=model, system_prompt=SYSTEM_PROMPT)



def _build_prompt(phase_input: dict) -> str:
    """Build the outline prompt from phase input, handling iteration.

    Args:
        phase_input: Dict with research output, topic, parameters, and
            optionally previous_output and feedback for iteration.

    Returns:
        A formatted prompt string for the outline agent.
    """
    topic = phase_input.get("topic", "")
    parameters = phase_input.get("parameters", {})
    research = phase_input.get("research", {})

    prompt_parts = [f"Create a structured video outline for the following topic: {topic}"]

    if parameters:
        param_str = ", ".join(f"{k}: {v}" for k, v in parameters.items())
        prompt_parts.append(f"Additional context and parameters: {param_str}")

    if research:
        prompt_parts.append(
            "Use the following research material as the basis for the outline:"
        )
        prompt_parts.append(f"Research:\n{json.dumps(research, indent=2)}")

    previous_output = phase_input.get("previous_output")
    feedback = phase_input.get("feedback")

    if previous_output and feedback:
        prompt_parts.append(
            "You previously produced the following outline. "
            "The user has requested revisions. Please revise the outline "
            "based on the feedback provided."
        )
        prompt_parts.append(f"Previous outline:\n{json.dumps(previous_output, indent=2)}")
        prompt_parts.append(f"User feedback: {feedback}")

    return "\n\n".join(prompt_parts)


def _parse_outline_output(result) -> dict:
    """Parse the agent response into an OutlineOutput-compatible dict.

    Extracts JSON from the agent's text output and validates required fields.

    Args:
        result: The result object returned by the Strands Agent.

    Returns:
        A dict matching the OutlineOutput schema.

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

    # Validate required fields
    title = data.get("title", "")
    if not title or not isinstance(title, str):
        raise ValueError("Outline output 'title' must be a non-empty string")

    sections = data.get("sections", [])
    if not isinstance(sections, list) or len(sections) == 0:
        raise ValueError("Outline output 'sections' must be a non-empty list")
    for section in sections:
        if not isinstance(section, dict):
            raise ValueError("Each section must be a dict")
        heading = section.get("heading", "")
        if not heading or not isinstance(heading, str):
            raise ValueError("Each section must have a non-empty 'heading' string")
        talking_points = section.get("talking_points", [])
        if not isinstance(talking_points, list) or len(talking_points) == 0:
            raise ValueError("Each section must have a non-empty 'talking_points' list")

    estimated_duration = data.get("estimated_duration", "")
    if not estimated_duration or not isinstance(estimated_duration, str):
        raise ValueError("Outline output 'estimated_duration' must be a non-empty string")

    narrative_arc = data.get("narrative_arc", "")
    if not narrative_arc or not isinstance(narrative_arc, str):
        raise ValueError("Outline output 'narrative_arc' must be a non-empty string")

    return {
        "title": title,
        "sections": [
            {
                "heading": s.get("heading", ""),
                "talking_points": s.get("talking_points", []),
                "demo_segment": s.get("demo_segment"),
            }
            for s in sections
        ],
        "estimated_duration": estimated_duration,
        "narrative_arc": narrative_arc,
    }


def run(phase_input: dict) -> dict:
    """Execute the outline agent with the given phase input.

    Args:
        phase_input: Dict containing research output, topic, parameters,
            and optionally previous_output and feedback for iteration.

    Returns:
        A dict matching the OutlineOutput schema with title, sections,
        estimated_duration, and narrative_arc.
    """
    agent = create_agent()
    prompt = _build_prompt(phase_input)
    result = agent(prompt)
    return _parse_outline_output(result)


def handler(event, context):
    """Lambda handler for the outline agent.

    Extracts _callback_id from the event, runs the agent, and sends the
    result back to the orchestrator's durable execution via callback.
    """
    callback_id = event.pop("_callback_id", None)

    try:
        result = run(event)
    except Exception as exc:
        if callback_id:
            _send_callback(callback_id, {"_error": True, "message": str(exc)})
        raise RuntimeError(f"Outline agent failed: {exc}") from exc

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
