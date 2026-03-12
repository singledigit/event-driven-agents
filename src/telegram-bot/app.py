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
    based on update type.
    """
    body = event.get("body", "{}")
    if isinstance(body, str):
        update = json.loads(body)
    else:
        update = body

    logger.info("Received Telegram update: %s", json.dumps(update))

    if "callback_query" in update:
        _handle_callback_query(update["callback_query"])
    elif "message" in update:
        _handle_message(update["message"])

    return {"statusCode": 200, "body": json.dumps({"ok": True})}


def _handle_callback_query(callback_query):
    """Route callback queries from inline keyboard buttons.

    Callback data formats (short prefixes to fit Telegram's 64-byte limit):
      - a:{short_callback_id}        (approve)
      - i:{short_callback_id}        (iterate)
      - g:{short_callback_id}:{phase} (go back)

    The full callback_id is embedded in the message text as "cb:{full_id}".
    """
    callback_query_id = callback_query["id"]
    data = callback_query.get("data", "")
    chat_id = str(callback_query["message"]["chat"]["id"])
    message_text = callback_query.get("message", {}).get("text", "")

    # Extract full callback_id from the message text
    full_callback_id = _extract_callback_id_from_text(message_text)

    parts = data.split(":")

    if not full_callback_id:
        answer_callback_query(callback_query_id, "Could not find callback reference.")
        return

    if len(parts) >= 2 and parts[0] == "a":
        lambda_client.send_durable_execution_callback_success(
            CallbackId=full_callback_id,
            Result=json.dumps({"action": "approve"}),
        )
        answer_callback_query(callback_query_id, "Phase approved!")

    elif len(parts) >= 2 and parts[0] == "i":
        _pending_feedback[chat_id] = full_callback_id
        answer_callback_query(callback_query_id, "Send your feedback as a reply.")
        send_telegram_message(
            chat_id,
            "Please reply with your feedback for this phase.",
        )

    elif len(parts) >= 3 and parts[0] == "g":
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

    # Check if this is a reply to a message with inline keyboard buttons
    reply_to = message.get("reply_to_message")
    if reply_to:
        reply_text = reply_to.get("text", "")
        callback_id = _extract_callback_id_from_text(reply_text)
        if callback_id:
            lambda_client.send_durable_execution_callback_success(
                CallbackId=callback_id,
                Result=json.dumps({"action": "iterate", "feedback": text}),
            )
            send_telegram_message(chat_id, "Feedback sent! The phase will be revised.")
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


def _extract_callback_id_from_text(text):
    """Extract the full callback_id from a message containing 'cb:{id}'.

    The orchestrator embeds the full callback_id as a line like 'cb:{full_id}'
    at the end of phase output messages.

    Returns the callback_id or None.
    """
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("cb:"):
            return line[3:]
    return None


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
