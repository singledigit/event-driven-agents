"""Task router for classifying user messages into pipeline configurations.

Uses Claude Haiku 4.5 via Strands Agent to extract topic, scope, start phase,
and parameters from user messages.
"""

import json
import re

from botocore.config import Config as BotocoreConfig
from strands import Agent
from strands.models import BedrockModel

from models import TaskClassification, Phase

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


class ClassificationError(Exception):
    """Raised when a user message cannot be classified into a valid pipeline configuration."""

    pass


ROUTER_SYSTEM_PROMPT = """You are a task classification assistant for a video content preparation pipeline.

Your job is to analyze user messages and extract structured information to configure the pipeline.

For each message, determine:
1. **topic**: The main video topic the user wants to create content about.
2. **scope**: Either "full" (complete pipeline from research to final script) or "partial" (starting from a later phase, e.g. the user already has research).
3. **start_phase**: Which phase to begin with. One of: "research", "outline", "demo_code", "script_draft", "script_edit".
   - Default to "research" for full scope.
   - For partial scope, pick the appropriate starting phase based on context.
4. **parameters**: A JSON object with additional context that influences how agents process their work. Include keys like "emphasis", "target_audience", "duration_minutes", "style", or any other relevant details extracted from the message.

You MUST respond with ONLY a valid JSON object in this exact format:
{
  "topic": "<extracted topic>",
  "scope": "full" | "partial",
  "start_phase": "research" | "outline" | "demo_code" | "script_draft" | "script_edit",
  "parameters": { ... }
}

If the message does not describe a video topic or content request, respond with:
{"error": "unclassifiable", "reason": "<brief explanation>"}

Do not include any text outside the JSON object."""


def classify_task(user_message: str) -> TaskClassification:
    """Classify a user message to determine pipeline configuration.

    Args:
        user_message: The raw message from the user describing their content request.

    Returns:
        A TaskClassification with topic, scope, start_phase, and parameters.

    Raises:
        ClassificationError: If the message cannot be classified.
    """
    model = BedrockModel(model_id="us.anthropic.claude-haiku-4-5-20251001-v1:0", streaming=False, boto_client_config=BOTO_CONFIG)
    router_agent = Agent(model=model, system_prompt=ROUTER_SYSTEM_PROMPT)
    result = router_agent(user_message)
    return parse_classification(result)


def parse_classification(result) -> TaskClassification:
    """Extract a structured TaskClassification from the agent response.

    Parses JSON from the agent's text output and maps it to a TaskClassification.

    Args:
        result: The result object returned by the Strands Agent.

    Returns:
        A TaskClassification dataclass instance.

    Raises:
        ClassificationError: If the response cannot be parsed or indicates
            an unclassifiable input.
    """
    try:
        text = str(result)
    except Exception as exc:
        raise ClassificationError(f"Failed to read agent response: {exc}") from exc

    # Extract JSON from the response text (may be wrapped in markdown fences)
    json_match = re.search(r"\{[\s\S]*\}", text)
    if not json_match:
        raise ClassificationError(f"No JSON found in agent response: {text!r}")

    try:
        data = json.loads(json_match.group())
    except json.JSONDecodeError as exc:
        raise ClassificationError(f"Invalid JSON in agent response: {exc}") from exc

    # Check for explicit unclassifiable signal
    if "error" in data and data["error"] == "unclassifiable":
        reason = data.get("reason", "unknown")
        raise ClassificationError(f"Task could not be classified: {reason}")

    # Validate required fields
    for field in ("topic", "scope", "start_phase"):
        if field not in data:
            raise ClassificationError(f"Missing required field '{field}' in classification")

    topic = data["topic"]
    if not topic or not isinstance(topic, str):
        raise ClassificationError("Classification 'topic' must be a non-empty string")

    scope = data["scope"]
    if scope not in ("full", "partial"):
        raise ClassificationError(f"Invalid scope '{scope}': must be 'full' or 'partial'")

    try:
        start_phase = Phase(data["start_phase"])
    except ValueError:
        valid = [p.value for p in Phase]
        raise ClassificationError(
            f"Invalid start_phase '{data['start_phase']}': must be one of {valid}"
        )

    parameters = data.get("parameters", {})
    if not isinstance(parameters, dict):
        raise ClassificationError("Classification 'parameters' must be a dict")

    return TaskClassification(
        topic=topic,
        scope=scope,
        start_phase=start_phase,
        parameters=parameters,
    )
