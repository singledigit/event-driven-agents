"""Outline Phase Agent for the Content Prep Agent pipeline.

Uses Claude Sonnet 4 via Strands Agent to generate a structured video outline
from research material. Returns structured outline output with sections,
talking points, estimated duration, and narrative arc.
"""

import json
from typing import Optional

from botocore.config import Config as BotocoreConfig
from pydantic import BaseModel, Field
from strands import Agent
from strands.models import BedrockModel
from strands.types.exceptions import StructuredOutputException

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


# ---- Pydantic output models ----


class OutlineSection(BaseModel):
    """A single section in the video outline."""

    heading: str = Field(min_length=1, description="Section heading")
    talking_points: list[str] = Field(min_length=1, description="Key talking points for this section")
    demo_segment: Optional[str] = Field(default=None, description="Demo segment identifier, or null if no demo")


class OutlineOutput(BaseModel):
    """Structured video outline output."""

    title: str = Field(min_length=1, description="Descriptive video title")
    sections: list[OutlineSection] = Field(min_length=1, description="Ordered list of outline sections")
    estimated_duration: str = Field(min_length=1, description="Rough time estimate for the full video")
    narrative_arc: str = Field(min_length=1, description="Description of the narrative flow")


SYSTEM_PROMPT = """You are a video outline agent for a content preparation pipeline.

Your job is to create a structured, compelling video outline from research material. The outline should provide a clear narrative arc suitable for long-form video content.

For each request, you must:
1. Create a descriptive title for the video.
2. Define sections — each with a heading, key talking points, and optionally a demo segment identifier if the section involves a live demonstration.
3. Provide an estimated_duration — a rough time estimate for the full video (e.g., "15-20 minutes").
4. Describe the narrative_arc — a brief description of how the video flows from introduction through to conclusion.

Organize sections to support a logical narrative flow suitable for long-form video."""


def create_agent() -> Agent:
    """Create a Strands Agent configured for outline generation.

    Returns:
        A Strands Agent using Claude Sonnet 4 with the outline system prompt.
    """
    model = BedrockModel(
        model_id="us.anthropic.claude-sonnet-4-20250514-v1:0",
        streaming=False,
        boto_client_config=BOTO_CONFIG,
    )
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
    result = agent(prompt, structured_output_model=OutlineOutput)
    output: OutlineOutput = result.structured_output
    return output.model_dump()


def handler(event, context):
    """Lambda handler for the outline agent.

    Extracts _callback_id from the event, runs the agent, and sends the
    result back to the orchestrator's durable execution via callback.
    """
    callback_id = event.pop("_callback_id", None)

    try:
        result = run(event)
    except (StructuredOutputException, Exception) as exc:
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
