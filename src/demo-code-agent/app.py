"""Demo Code Phase Agent for the Content Prep Agent pipeline.

Uses Claude Sonnet 4.5 via Strands Agent to generate working demo code for
each demo segment identified in the video outline. Returns structured output
with code, comments, dependencies, and setup instructions.
"""

import json
import re
import traceback

from botocore.config import Config as BotocoreConfig
from strands import Agent
from strands.models import BedrockModel

BOTO_CONFIG = BotocoreConfig(read_timeout=600, retries={"max_attempts": 0})


SYSTEM_PROMPT = """You are a demo code generation agent for a video content preparation pipeline.

Your job is to generate working, well-commented demo code for each demo segment identified in a video outline. Each demo should be self-contained, clearly commented, and ready to run during a live video recording.

For each request, you must:
1. Identify all demo segments from the provided outline.
2. For each demo segment, generate a complete **code** example that demonstrates the concept.
3. Include clear **comments** explaining each step for the viewer.
4. Specify the programming **language** used.
5. List any external **dependencies** required to run the code.
6. If dependencies are required, provide **setup_instructions** for installing and configuring them.

You MUST respond with ONLY a valid JSON object in this exact format:
{
  "demos": [
    {
      "segment_id": "<matching segment identifier from the outline>",
      "title": "<descriptive title for this demo>",
      "code": "<complete working code>",
      "language": "<programming language>",
      "comments": "<explanation of what the code does and key points to highlight>",
      "dependencies": ["<dep1>", "<dep2>", ...],
      "setup_instructions": "<how to install and configure dependencies>"
    },
    ...
  ]
}

Rules:
- Each demo must have a non-empty "segment_id" matching an outline demo segment.
- Each demo must have a non-empty "title".
- Each demo must have non-empty "code" that is functional and ready to run.
- Each demo must have non-empty "comments" explaining the code.
- "language" must be a non-empty string identifying the programming language.
- "dependencies" is a list of strings (can be empty if no external deps needed).
- If "dependencies" is non-empty, "setup_instructions" MUST also be non-empty.
- If "dependencies" is empty, "setup_instructions" can be an empty string.
- Code should be well-structured and suitable for live demonstration.
- Do not include any text outside the JSON object."""


def create_agent() -> Agent:
    """Create a Strands Agent configured for demo code generation.

    Returns:
        A Strands Agent using Claude Sonnet 4.5 with the demo code system prompt.
    """
    model = BedrockModel(model_id="us.anthropic.claude-sonnet-4-5-20250929-v1:0", streaming=False, boto_client_config=BOTO_CONFIG)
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


def _parse_demo_code_output(result) -> dict:
    """Parse the agent response into a DemoCodeOutput-compatible dict.

    Extracts JSON from the agent's text output and validates required fields.

    Args:
        result: The result object returned by the Strands Agent.

    Returns:
        A dict matching the DemoCodeOutput schema.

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

    demos = data.get("demos", [])
    if not isinstance(demos, list):
        raise ValueError("Demo code output 'demos' must be a list")

    validated_demos = []
    for i, demo in enumerate(demos):
        if not isinstance(demo, dict):
            raise ValueError(f"Demo entry {i} must be a dict")

        segment_id = demo.get("segment_id", "")
        if not segment_id or not isinstance(segment_id, str):
            raise ValueError(f"Demo entry {i} must have a non-empty 'segment_id'")

        title = demo.get("title", "")
        if not title or not isinstance(title, str):
            raise ValueError(f"Demo entry {i} must have a non-empty 'title'")

        code = demo.get("code", "")
        if not code or not isinstance(code, str):
            raise ValueError(f"Demo entry {i} must have non-empty 'code'")

        language = demo.get("language", "")
        if not language or not isinstance(language, str):
            raise ValueError(f"Demo entry {i} must have a non-empty 'language'")

        comments = demo.get("comments", "")
        if not comments or not isinstance(comments, str):
            raise ValueError(f"Demo entry {i} must have non-empty 'comments'")

        dependencies = demo.get("dependencies", [])
        if not isinstance(dependencies, list):
            raise ValueError(f"Demo entry {i} 'dependencies' must be a list")

        setup_instructions = demo.get("setup_instructions", "")
        if not isinstance(setup_instructions, str):
            raise ValueError(
                f"Demo entry {i} 'setup_instructions' must be a string"
            )

        # If dependencies is non-empty, setup_instructions must also be non-empty
        if dependencies and not setup_instructions:
            raise ValueError(
                f"Demo entry {i} has non-empty 'dependencies' but empty "
                f"'setup_instructions'. Setup instructions are required when "
                f"dependencies are specified."
            )

        validated_demos.append({
            "segment_id": segment_id,
            "title": title,
            "code": code,
            "language": language,
            "comments": comments,
            "dependencies": dependencies,
            "setup_instructions": setup_instructions,
        })

    return {"demos": validated_demos}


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
    result = agent(prompt)
    return _parse_demo_code_output(result)


def handler(event, context):
    """Lambda handler for the demo code agent.

    Extracts _callback_id from the event, runs the agent, and sends the
    result back to the orchestrator's durable execution via callback.
    """
    callback_id = event.pop("_callback_id", None)

    try:
        result = run(event)
    except Exception as exc:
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
