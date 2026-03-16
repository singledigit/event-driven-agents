"""Telegram bot webhook handler for the Content Prep Agent pipeline.

Routes Telegram webhook events: new messages (pipeline initiation),
callback queries (approve/iterate/go-back), and reply messages (feedback).
"""

import json
import logging
import os
import urllib.request
import urllib.parse

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

lambda_client = boto3.client("lambda")
_dynamodb = boto3.resource("dynamodb")

# In-memory mapping of chat_id -> callback_id for pending iterate feedback.
# When a user taps "Iterate", we store the callback_id here so that their
# next text reply can be correlated back to the correct durable execution callback.
_pending_feedback = {}

HELP_MESSAGE = (
    "Hi! I'm the Content Prep Agent bot.\n\n"
    "Send me a video topic to start a new content preparation pipeline.\n\n"
    "When reviewing phase outputs, use the inline buttons:\n"
    "  - Approve: move to the next phase\n"
    "  - Iterate: provide feedback to revise the current phase\n"
    "  - Go Back: return to a previous phase\n\n"
    "You can also reply directly to a phase output message with feedback text."
)


def handler(event, context):
    """Main Lambda handler that routes Telegram webhook events.

    Parses the Telegram update from the API Gateway event body and routes
    based on update type. Validates the secret token header, then performs
    username-based auth check before processing.
    """
    # Verify the request is actually from Telegram via the secret token header
    headers = event.get("headers", {})
    secret_token = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
    incoming_token = headers.get("X-Telegram-Bot-Api-Secret-Token") or headers.get("x-telegram-bot-api-secret-token", "")

    if not secret_token or incoming_token != secret_token:
        logger.warning("Rejected: invalid or missing webhook secret token")
        return {"statusCode": 403, "body": json.dumps({"error": "Forbidden"})}

    body = event.get("body", "{}")
    if isinstance(body, str):
        update = json.loads(body)
    else:
        update = body

    logger.info("Received Telegram update: %s", json.dumps(update))

    # Username-based authorization
    username = _extract_username(update)
    if not username or not _is_allowed_user(username):
        logger.warning("Denied: username=%s", username)
        return {"statusCode": 200, "body": json.dumps({"ok": True})}

    if "callback_query" in update:
        _handle_callback_query(update["callback_query"])
    elif "message" in update:
        _handle_message(update["message"])

    return {"statusCode": 200, "body": json.dumps({"ok": True})}


def _handle_callback_query(callback_query):
    """Route callback queries from inline keyboard buttons.

    Callback data formats (short prefixes to fit Telegram's 64-byte limit):
      - a:{short_callback_id}                (approve)
      - i:{short_callback_id}                (iterate)
      - g:{short_callback_id}:{phase}        (go back)
      - mode_review:{short_callback_id}      (review each phase)
      - mode_auto:{short_callback_id}        (auto-approve all)

    The full callback_id is looked up from DynamoDB using the short_id.
    """
    callback_query_id = callback_query["id"]
    data = callback_query.get("data", "")
    chat_id = str(callback_query["message"]["chat"]["id"])

    parts = data.split(":")

    if len(parts) < 2:
        answer_callback_query(callback_query_id, "Unrecognized action.")
        return

    # Approval-mode choice (upfront, before phases start)
    if parts[0] == "mode_review":
        short_id = parts[1]
        full_callback_id = _lookup_callback_id(short_id)
        if not full_callback_id:
            answer_callback_query(callback_query_id, "Could not find callback reference.")
            return
        lambda_client.send_durable_execution_callback_success(
            CallbackId=full_callback_id,
            Result=json.dumps({"mode": "review"}),
        )
        answer_callback_query(callback_query_id, "Review mode selected.")
        return

    if parts[0] == "mode_auto":
        short_id = parts[1]
        full_callback_id = _lookup_callback_id(short_id)
        if not full_callback_id:
            answer_callback_query(callback_query_id, "Could not find callback reference.")
            return
        lambda_client.send_durable_execution_callback_success(
            CallbackId=full_callback_id,
            Result=json.dumps({"mode": "auto"}),
        )
        answer_callback_query(callback_query_id, "Auto-approve enabled!")
        return

    short_id = parts[1]
    full_callback_id = _lookup_callback_id(short_id)

    if not full_callback_id:
        answer_callback_query(callback_query_id, "Could not find callback reference.")
        return

    if parts[0] == "a":
        lambda_client.send_durable_execution_callback_success(
            CallbackId=full_callback_id,
            Result=json.dumps({"action": "approve"}),
        )
        answer_callback_query(callback_query_id, "Phase approved!")

    elif parts[0] == "i":
        _pending_feedback[chat_id] = full_callback_id
        answer_callback_query(callback_query_id, "Send your feedback as a reply.")
        send_telegram_message(
            chat_id,
            "Please reply with your feedback for this phase.",
        )

    elif parts[0] == "g" and len(parts) >= 3:
        phase = parts[2]
        lambda_client.send_durable_execution_callback_success(
            CallbackId=full_callback_id,
            Result=json.dumps({"action": "go_back", "target_phase": phase}),
        )
        answer_callback_query(callback_query_id, f"Going back to {phase}.")

    else:
        answer_callback_query(callback_query_id, "Unrecognized action.")


def _handle_message(message):
    """Route incoming text messages.

    - If the message is a reply to a phase output with inline keyboard,
      extract the callback_id and send iterate feedback.
    - If there is a pending feedback request for this chat, send the
      iterate callback with the user's text.
    - Otherwise, treat the message as a new video topic and start the pipeline.
    """
    chat_id = str(message["chat"]["id"])
    text = message.get("text", "").strip()

    if not text:
        send_telegram_message(chat_id, HELP_MESSAGE)
        return

    # Check if there's a pending iterate feedback request for this chat
    if chat_id in _pending_feedback:
        callback_id = _pending_feedback.pop(chat_id)
        lambda_client.send_durable_execution_callback_success(
            CallbackId=callback_id,
            Result=json.dumps({"action": "iterate", "feedback": text}),
        )
        send_telegram_message(chat_id, "Feedback sent! The phase will be revised.")
        return

    # Treat as a new video topic — start the pipeline
    _start_pipeline(chat_id, text)


def _start_pipeline(chat_id, text):
    """Invoke the orchestrator Lambda (async) to start a new pipeline run."""
    orchestrator_function = os.environ["ORCHESTRATOR_FUNCTION_NAME"]
    payload = json.dumps({"chat_id": chat_id, "user_message": text})

    lambda_client.invoke(
        FunctionName=orchestrator_function,
        InvocationType="Event",
        Payload=payload.encode("utf-8"),
    )

    send_telegram_message(
        chat_id,
        f"Starting content pipeline for your topic. Hang tight!",
    )


def _lookup_callback_id(short_id):
    """Look up the full callback_id from DynamoDB using the short_id.

    Returns the full callback_id or None if not found.
    """
    table = _dynamodb.Table(os.environ["CALLBACK_MAPPING_TABLE"])
    resp = table.get_item(Key={"short_id": short_id})
    item = resp.get("Item")
    if item:
        return item["callback_id"]
    return None


def _extract_username(update: dict) -> str | None:
    """Extract Telegram username from a webhook update."""
    if "message" in update:
        return update["message"].get("from", {}).get("username")
    if "callback_query" in update:
        return update["callback_query"].get("from", {}).get("username")
    return None


def _is_allowed_user(username: str) -> bool:
    """Check if username exists in the allowed users table."""
    table = _dynamodb.Table(os.environ["CALLBACK_MAPPING_TABLE"])
    resp = table.get_item(Key={"short_id": f"user#{username.lower()}"})
    return "Item" in resp


# --- Helper functions ---


def send_telegram_message(chat_id, text):
    """Send a message via Telegram Bot API."""
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    payload = {
        "chat_id": chat_id,
        "text": text,
    }

    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


def answer_callback_query(callback_query_id, text):
    """Answer a Telegram callback query (dismisses the loading indicator)."""
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    url = f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery"

    payload = {
        "callback_query_id": callback_query_id,
        "text": text,
    }

    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))
