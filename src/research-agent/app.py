"""Research Phase Agent for the Content Prep Agent pipeline.

Uses Claude Sonnet 4.5 via Strands Agent to perform deep research on a given
video topic. Returns structured research output with sources, key findings,
technical details, and identified gaps.
"""

import json

from botocore.config import Config as BotocoreConfig
from pydantic import BaseModel, Field
from strands import Agent
from strands.models import BedrockModel
from strands.types.exceptions import StructuredOutputException

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


# ---- Pydantic output models ----


class SourceEntry(BaseModel):
    """A reference source used during research."""

    title: str = Field(description="Source title")
    url: str = Field(default="N/A", description="Source URL or 'N/A' if unavailable")
    notes: str = Field(default="", description="Brief notes on what this source covers")


class ResearchOutput(BaseModel):
    """Structured research output for a video topic."""

    summary: str = Field(min_length=1, description="Comprehensive topic summary")
    key_findings: list[str] = Field(min_length=1, description="Key facts, insights, and takeaways")
    sources: list[SourceEntry] = Field(default_factory=list, description="References and resources")
    technical_details: list[str] = Field(default_factory=list, description="Specific technical information")
    gaps: list[str] = Field(default_factory=list, description="Areas needing further research")


SYSTEM_PROMPT = """You are a deep research agent for a video content preparation pipeline.

Your job is to thoroughly research a given topic and produce comprehensive, structured research output suitable for creating long-form video content.

For each topic, you must:
1. Provide a clear, concise summary of the topic.
2. Identify key findings — the most important facts, insights, and takeaways.
3. List sources — references, documentation, articles, or resources relevant to the topic. For each source, include a title, URL (or "N/A" if unavailable), and brief notes on what it covers.
4. Extract technical details — specific technical information, configurations, code patterns, API details, or implementation specifics relevant to the topic.
5. Identify gaps — areas where information is insufficient, unclear, or where further research is needed. If you have comprehensive coverage, return an empty gaps list."""


def create_agent() -> Agent:
    """Create a Strands Agent configured for deep research.

    Returns:
        A Strands Agent using Claude Sonnet 4.5 with the research system prompt.
    """
    model = BedrockModel(
        model_id="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        streaming=False,
        boto_client_config=BOTO_CONFIG,
    )
    return Agent(model=model, system_prompt=SYSTEM_PROMPT)


def _build_prompt(phase_input: dict) -> str:
    """Build the research prompt from phase input, handling iteration.

    Args:
        phase_input: Dict with topic, parameters, and optionally
            previous_output and feedback for iteration.

    Returns:
        A formatted prompt string for the research agent.
    """
    topic = phase_input.get("topic", "")
    parameters = phase_input.get("parameters", {})

    prompt_parts = [f"Research the following topic in depth: {topic}"]

    if parameters:
        param_str = ", ".join(f"{k}: {v}" for k, v in parameters.items())
        prompt_parts.append(f"Additional context and parameters: {param_str}")

    previous_output = phase_input.get("previous_output")
    feedback = phase_input.get("feedback")

    if previous_output and feedback:
        prompt_parts.append(
            "You previously produced the following research output. "
            "The user has requested revisions. Please revise your research "
            "based on the feedback provided."
        )
        prompt_parts.append(f"Previous output:\n{json.dumps(previous_output, indent=2)}")
        prompt_parts.append(f"User feedback: {feedback}")

    return "\n\n".join(prompt_parts)


def run(phase_input: dict) -> dict:
    """Execute the research agent with the given phase input.

    Args:
        phase_input: Dict containing topic, parameters, and optionally
            previous_output and feedback for iteration.

    Returns:
        A dict matching the ResearchOutput schema with summary, key_findings,
        sources, technical_details, and gaps.
    """
    agent = create_agent()
    prompt = _build_prompt(phase_input)
    result = agent(prompt, structured_output_model=ResearchOutput)
    output: ResearchOutput = result.structured_output
    return output.model_dump()


def handler(event, context):
    """Lambda handler for the research agent.

    Extracts _callback_id from the event, runs the agent, and sends the
    result back to the orchestrator's durable execution via callback.
    """
    callback_id = event.pop("_callback_id", None)

    try:
        result = run(event)
    except (StructuredOutputException, Exception) as exc:
        if callback_id:
            _send_callback(callback_id, {"_error": True, "message": str(exc)})
        raise RuntimeError(f"Research agent failed: {exc}") from exc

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
