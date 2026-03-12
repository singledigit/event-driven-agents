"""Phase runner for invoking phase agents via Lambda.

Routes each pipeline phase to the correct Lambda function using async
invocation. Agents receive a callback_id and call back the orchestrator's
durable execution when done.
"""

import json
import os

import boto3

from models import Phase


class PhaseInvocationError(Exception):
    """Raised when async invocation of a phase agent fails."""

    pass


_lambda_client = boto3.client("lambda")

# Phase-to-resource mapping from environment variables
PHASE_AGENT_CONFIG = {
    Phase.RESEARCH: "RESEARCH_FUNCTION_NAME",
    Phase.OUTLINE: "OUTLINE_FUNCTION_NAME",
    Phase.DEMO_CODE: "DEMO_CODE_FUNCTION_NAME",
    Phase.SCRIPT_DRAFT: "SCRIPT_DRAFT_FUNCTION_NAME",
    Phase.SCRIPT_EDIT: "SCRIPT_EDIT_FUNCTION_NAME",
}


def invoke_phase_agent_async(phase: str, phase_input: dict, callback_id: str) -> None:
    """Invoke the agent Lambda asynchronously, passing the callback_id.

    The agent will call send_durable_execution_callback_success when done.

    Args:
        phase: The pipeline phase name (must be a valid Phase enum value).
        phase_input: The structured input dict for the phase agent.
        callback_id: The durable execution callback ID for the agent to call back.

    Raises:
        PhaseInvocationError: If the async invocation itself fails.
    """
    phase_enum = Phase(phase) if isinstance(phase, str) else phase
    function_name = os.environ[PHASE_AGENT_CONFIG[phase_enum]]

    payload = {
        **phase_input,
        "_callback_id": callback_id,
    }

    try:
        _lambda_client.invoke(
            FunctionName=function_name,
            InvocationType="Event",
            Payload=json.dumps(payload).encode("utf-8"),
        )
    except Exception as exc:
        raise PhaseInvocationError(
            f"Failed to invoke phase '{phase_enum.value}' async: {exc}"
        ) from exc
