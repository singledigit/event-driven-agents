"""Lambda authorizer for Telegram webhook requests.

Extracts the Telegram username from the webhook body and checks it against
an allowlist stored in DynamoDB (CallbackMappingTable) using the key pattern
"user#<username>".
"""

import json
import logging
import os

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_dynamodb = boto3.resource("dynamodb")


def handler(event, context):
    """REQUEST-type Lambda authorizer.

    Parses the Telegram update from the request body, extracts the username,
    and checks it against allowed users in DynamoDB.
    """
    body = event.get("body", "{}")
    if isinstance(body, str):
        try:
            update = json.loads(body)
        except (json.JSONDecodeError, TypeError):
            logger.warning("Failed to parse request body")
            return _deny(event)
    else:
        update = body

    username = _extract_username(update)
    if not username:
        logger.warning("No username found in Telegram update")
        return _deny(event)

    if _is_allowed(username):
        logger.info("Authorized: %s", username)
        return _allow(event, username)

    logger.warning("Denied: %s", username)
    return _deny(event)


def _extract_username(update: dict) -> str | None:
    """Extract Telegram username from a webhook update."""
    if "message" in update:
        return update["message"].get("from", {}).get("username")
    if "callback_query" in update:
        return update["callback_query"].get("from", {}).get("username")
    return None


def _is_allowed(username: str) -> bool:
    """Check if username exists in the allowed users table."""
    table = _dynamodb.Table(os.environ["CALLBACK_MAPPING_TABLE"])
    resp = table.get_item(Key={"short_id": f"user#{username.lower()}"})
    return "Item" in resp


def _policy(event: dict, effect: str, principal: str = "denied") -> dict:
    """Build an IAM policy for the authorizer response."""
    arn = event.get("methodArn", "*")
    # Wildcard the method/resource so the policy covers the whole API stage
    parts = arn.split("/")
    resource_arn = "/".join(parts[:2]) + "/*"

    return {
        "principalId": principal,
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Action": "execute-api:Invoke",
                    "Effect": effect,
                    "Resource": resource_arn,
                }
            ],
        },
    }


def _allow(event: dict, username: str) -> dict:
    return _policy(event, "Allow", principal=username)


def _deny(event: dict) -> dict:
    return _policy(event, "Deny")
