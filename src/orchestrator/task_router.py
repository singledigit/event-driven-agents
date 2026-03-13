"""Task router for classifying user messages into pipeline configurations.

Uses Claude Haiku 4.5 via Strands Agent to extract topic, scope, start phase,
and parameters from user messages.
"""

from typing import Optional

from botocore.config import Config as BotocoreConfig
from pydantic import BaseModel, Field, model_validator
from strands import Agent
from strands.models import BedrockModel
from strands.types.exceptions import StructuredOutputException

from models import TaskClassification, Phase

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


class ClassificationError(Exception):
    """Raised when a user message cannot be classified into a valid pipeline configuration."""

    pass


# ---- Pydantic output model ----


class ClassificationOutput(BaseModel):
    """Structured classification of a user message for the pipeline."""

    topic: str = Field(min_length=1, description="The main video topic")
    scope: str = Field(description="Either 'full' or 'partial'")
    start_phase: str = Field(description="Phase to begin with: research, outline, demo_code, script_draft, or script_edit")
    parameters: dict = Field(default_factory=dict, description="Additional context parameters")
    error: Optional[str] = Field(default=None, description="Set to 'unclassifiable' if the message cannot be classified")
    reason: Optional[str] = Field(default=None, description="Explanation if unclassifiable")

    @model_validator(mode="after")
    def validate_classification(self):
        if self.error == "unclassifiable":
            return self
        if self.scope not in ("full", "partial"):
            raise ValueError(f"Invalid scope '{self.scope}': must be 'full' or 'partial'")
        valid_phases = [p.value for p in Phase]
        if self.start_phase not in valid_phases:
            raise ValueError(f"Invalid start_phase '{self.start_phase}': must be one of {valid_phases}")
        return self


ROUTER_SYSTEM_PROMPT = """You are a task classification assistant for a video content preparation pipeline.

Your job is to analyze user messages and extract structured information to configure the pipeline.

For each message, determine:
1. topic: The main video topic the user wants to create content about.
2. scope: Either "full" (complete pipeline from research to final script) or "partial" (starting from a later phase, e.g. the user already has research).
3. start_phase: Which phase to begin with. One of: "research", "outline", "demo_code", "script_draft", "script_edit".
   - Default to "research" for full scope.
   - For partial scope, pick the appropriate starting phase based on context.
4. parameters: Additional context that influences how agents process their work. Include keys like "emphasis", "target_audience", "duration_minutes", "style", or any other relevant details extracted from the message.

If the message does not describe a video topic or content request, set error to "unclassifiable" and provide a reason."""


def classify_task(user_message: str) -> TaskClassification:
    """Classify a user message to determine pipeline configuration.

    Args:
        user_message: The raw message from the user describing their content request.

    Returns:
        A TaskClassification with topic, scope, start_phase, and parameters.

    Raises:
        ClassificationError: If the message cannot be classified.
    """
    model = BedrockModel(
        model_id="us.anthropic.claude-haiku-4-5-20251001-v1:0",
        streaming=False,
        boto_client_config=BOTO_CONFIG,
    )
    router_agent = Agent(model=model, system_prompt=ROUTER_SYSTEM_PROMPT)

    try:
        result = router_agent(user_message, structured_output_model=ClassificationOutput)
    except StructuredOutputException as exc:
        raise ClassificationError(f"Failed to classify task: {exc}") from exc

    output: ClassificationOutput = result.structured_output

    if output.error == "unclassifiable":
        reason = output.reason or "unknown"
        raise ClassificationError(f"Task could not be classified: {reason}")

    return TaskClassification(
        topic=output.topic,
        scope=output.scope,
        start_phase=Phase(output.start_phase),
        parameters=output.parameters,
    )
