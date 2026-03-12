"""Research Phase Agent for the Content Prep Agent pipeline.

Uses Claude Sonnet 4.5 via Strands Agent to perform deep research on a given
video topic. Returns structured research output with sources, key findings,
technical details, and identified gaps.
"""

import json
import re
import traceback

from botocore.config import Config as BotocoreConfig
from strands import Agent
from strands.models import BedrockModel

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


SYSTEM_PROMPT = """You are a deep research agent for a video content preparation pipeline.

Your job is to thoroughly research a given topic and produce comprehensive, structured research output suitable for creating long-form video content.

For each topic, you must:
1. Provide a clear, concise **summary** of the topic.
2. Identify **key findings** — the most important facts, insights, and takeaways.
3. List **sources** — references, documentation, articles, or resources relevant to the topic. For each source, include a title, URL (or "N/A" if unavailable), and brief notes on what it covers.
4. Extract **technical details** — specific technical information, configurations, code patterns, API details, or implementation specifics relevant to the topic.
5. Identify **gaps** — areas where information is insufficient, unclear, or where further research is needed. If you have comprehensive coverage, return an empty gaps list.

You MUST respond with ONLY a valid JSON object in this exact format:
{
  "summary": "<comprehensive topic summary>",
  "key_findings": ["<finding 1>", "<finding 2>", ...],
  "sources": [
    {"title": "<source title>", "url": "<source url or N/A>", "notes": "<what this source covers>"},
    ...
  ],
  "technical_details": ["<detail 1>", "<detail 2>", ...],
  "gaps": ["<gap 1>", "<gap 2>", ...]
}

Rules:
- summary must be non-empty and substantive.
- key_findings must contain at least one finding.
- Each source must have "title", "url", and "notes" fields.
- technical_details should be specific and actionable.
- gaps should be populated when you lack sufficient information on any aspect. If information is comprehensive, gaps should be an empty list.
- Do not include any text outside the JSON object."""


def create_agent() -> Agent:
    """Create a Strands Agent configured for deep research.

    Returns:
        A Strands Agent using Claude Sonnet 4.5 with the research system prompt.
    """
    model = BedrockModel(model_id="us.anthropic.claude-sonnet-4-5-20250929-v1:0", streaming=False, boto_client_config=BOTO_CONFIG)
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


def _parse_research_output(result) -> dict:
    """Parse the agent response into a ResearchOutput-compatible dict.

    Extracts JSON from the agent's text output and validates required fields.

    Args:
        result: The result object returned by the Strands Agent.

    Returns:
        A dict matching the ResearchOutput schema.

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

    # Validate and provide defaults for required fields
    summary = data.get("summary", "")
    if not summary or not isinstance(summary, str):
        raise ValueError("Research output 'summary' must be a non-empty string")

    key_findings = data.get("key_findings", [])
    if not isinstance(key_findings, list) or len(key_findings) == 0:
        raise ValueError("Research output 'key_findings' must be a non-empty list")

    sources = data.get("sources", [])
    if not isinstance(sources, list):
        raise ValueError("Research output 'sources' must be a list")
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("Each source must be a dict")
        for field in ("title", "url"):
            if field not in source:
                raise ValueError(f"Source missing required field '{field}'")

    technical_details = data.get("technical_details", [])
    if not isinstance(technical_details, list):
        raise ValueError("Research output 'technical_details' must be a list")

    gaps = data.get("gaps", [])
    if not isinstance(gaps, list):
        raise ValueError("Research output 'gaps' must be a list")

    return {
        "summary": summary,
        "key_findings": key_findings,
        "sources": [
            {
                "title": s.get("title", ""),
                "url": s.get("url", "N/A"),
                "notes": s.get("notes", ""),
            }
            for s in sources
        ],
        "technical_details": technical_details,
        "gaps": gaps,
    }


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
    result = agent(prompt)
    return _parse_research_output(result)


def handler(event, context):
    """Lambda handler for the research agent.

    Extracts _callback_id from the event, runs the agent, and sends the
    result back to the orchestrator's durable execution via callback.
    """
    callback_id = event.pop("_callback_id", None)

    try:
        result = run(event)
    except Exception as exc:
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
