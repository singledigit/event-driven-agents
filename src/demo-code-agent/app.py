"""Demo Code Phase Agent for the Content Prep Agent pipeline.

Uses Claude Sonnet 4.5 via Strands Agent to generate working demo code for
each demo segment identified in the video outline. Returns structured output
with code, comments, dependencies, and setup instructions.
"""

import json

from botocore.config import Config as BotocoreConfig
from pydantic import BaseModel, Field, model_validator
from strands import Agent
from strands.models import BedrockModel
from strands.types.exceptions import StructuredOutputException

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


# ---- Pydantic output models ----


class DemoEntry(BaseModel):
    """A single demo code segment."""

    segment_id: str = Field(min_length=1, description="Matching segment identifier from the outline")
    title: str = Field(min_length=1, description="Descriptive title for this demo")
    code: str = Field(min_length=1, description="Complete working code")
    language: str = Field(min_length=1, description="Programming language")
    comments: str = Field(min_length=1, description="Explanation of what the code does")
    dependencies: list[str] = Field(default_factory=list, description="External dependencies required")
    setup_instructions: str = Field(default="", description="How to install and configure dependencies")

    @model_validator(mode="after")
    def check_setup_when_deps(self):
        if self.dependencies and not self.setup_instructions:
            raise ValueError(
                "setup_instructions is required when dependencies are specified"
            )
        return self


class DemoCodeOutput(BaseModel):
    """Structured demo code output."""

    demos: list[DemoEntry] = Field(description="List of demo code segments")


SYSTEM_PROMPT = """You are a demo code generation agent for a video content preparation pipeline.

Your job is to generate working, well-commented demo code for each demo segment identified in a video outline. Each demo should be self-contained, clearly commented, and ready to run during a live video recording.

For each request, you must:
1. Identify all demo segments from the provided outline.
2. For each demo segment, generate a complete code example that demonstrates the concept.
3. Include clear comments explaining each step for the viewer.
4. Specify the programming language used.
5. List any external dependencies required to run the code.
6. If dependencies are required, provide setup_instructions for installing and configuring them.

Code should be well-structured and suitable for live demonstration."""


def create_agent() -> Agent:
    """Create a Strands Agent configured for demo code generation.

    Returns:
        A Strands Agent using Claude Sonnet 4.5 with the demo code system prompt.
    """
    model = BedrockModel(
        model_id="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        streaming=False,
        boto_client_config=BOTO_CONFIG,
    )
    return Agent(model=model, system_prompt=SYSTEM_PROMPT)


def _build_prompt(phase_input: dict) -> str:
    """Build the demo code prompt from phase input, handling iteration.

    Args:
        phase_input: Dict with outline output, topic, parameters, and
            optionally previous_output and feedback for iteration.

    Returns:
        A formatted prompt string for the demo code agent.
    """
    topic = phase_input.get("topic", "")
    parameters = phase_input.get("parameters", {})
    outline = phase_input.get("outline", {})

    prompt_parts = [
        f"Generate working demo code for the following video topic: {topic}"
    ]

    if parameters:
        param_str = ", ".join(f"{k}: {v}" for k, v in parameters.items())
        prompt_parts.append(f"Additional context and parameters: {param_str}")

    if outline:
        prompt_parts.append(
            "Use the following outline to identify demo segments. "
            "Generate code for each section that has a demo_segment identifier:"
        )
        prompt_parts.append(f"Outline:\n{json.dumps(outline, indent=2)}")

    previous_output = phase_input.get("previous_output")
    feedback = phase_input.get("feedback")

    if previous_output and feedback:
        prompt_parts.append(
            "You previously produced the following demo code output. "
            "The user has requested revisions. Please revise the demo code "
            "based on the feedback provided."
        )
        prompt_parts.append(
            f"Previous output:\n{json.dumps(previous_output, indent=2)}"
        )
        prompt_parts.append(f"User feedback: {feedback}")

    return "\n\n".join(prompt_parts)


def run(phase_input: dict) -> dict:
    """Execute the demo code agent with the given phase input.

    Args:
        phase_input: Dict containing outline output, topic, parameters,
            and optionally previous_output and feedback for iteration.

    Returns:
        A dict matching the DemoCodeOutput schema with demos list.
    """
    agent = create_agent()
    prompt = _build_prompt(phase_input)
    result = agent(prompt, structured_output_model=DemoCodeOutput)
    output: DemoCodeOutput = result.structured_output
    return output.model_dump()


def handler(event, context):
    """Lambda handler for the demo code agent.

    Extracts _callback_id from the event, runs the agent, and sends the
    result back to the orchestrator's durable execution via callback.
    """
    callback_id = event.pop("_callback_id", None)

    try:
        result = run(event)
    except (StructuredOutputException, Exception) as exc:
        if callback_id:
            _send_callback(callback_id, {"_error": True, "message": str(exc)})
        raise RuntimeError(f"Demo code agent failed: {exc}") from exc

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
