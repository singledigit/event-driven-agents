"""Telegram notifier for sending phase outputs and callback buttons to users."""

import html
import json
import os
import time
import urllib.request
import urllib.error
import urllib.parse
from typing import Optional

import boto3

from models import Phase


_dynamodb = boto3.resource("dynamodb")

# Phase pipeline sequence
_PHASE_SEQUENCE = [
    Phase.RESEARCH,
    Phase.OUTLINE,
    Phase.DEMO_CODE,
    Phase.SCRIPT_DRAFT,
    Phase.SCRIPT_EDIT,
]


def get_previous_phase(phase: str) -> Optional[str]:
    """Return the previous phase in the pipeline sequence.

    Returns None for the first phase (research).
    """
    try:
        current = Phase(phase)
    except ValueError:
        return None

    idx = _PHASE_SEQUENCE.index(current)
    if idx == 0:
        return None
    return _PHASE_SEQUENCE[idx - 1].value


def split_message(text: str, max_length: int = 4096) -> list[str]:
    """Split text into chunks where each chunk is <= max_length characters.

    No empty chunks. Concatenation of all chunks equals the original text.
    Returns an empty list for empty input.
    """
    if not text:
        return []

    chunks = []
    for i in range(0, len(text), max_length):
        chunks.append(text[i : i + max_length])
    return chunks


def format_phase_output(phase: str, output: dict) -> str:
    """Format phase output dict into a readable string with a phase name header."""
    header = f"== {phase.upper().replace('_', ' ')} =="
    lines = [header, ""]

    for key, value in output.items():
        label = key.replace("_", " ").title()
        if isinstance(value, list):
            lines.append(f"{label}:")
            for item in value:
                if isinstance(item, dict):
                    parts = [f"{k}: {v}" for k, v in item.items()]
                    lines.append(f"  - {', '.join(parts)}")
                else:
                    lines.append(f"  - {item}")
        elif isinstance(value, dict):
            lines.append(f"{label}:")
            for k, v in value.items():
                lines.append(f"  {k}: {v}")
        else:
            lines.append(f"{label}: {value}")

    return "\n".join(lines)


def _build_inline_keyboard(callback_id: str, phase: str) -> dict:
    """Build Telegram inline keyboard with Approve, Iterate, and Go Back buttons.

    Telegram limits callback_data to 64 bytes. We use a short prefix of the
    callback_id and store the full ID in DynamoDB for lookup.
    """
    previous = get_previous_phase(phase)
    short_id = callback_id[:40]

    # Store short_id → full callback_id in DynamoDB (TTL 30 days)
    table = _dynamodb.Table(os.environ["CALLBACK_MAPPING_TABLE"])
    table.put_item(Item={
        "short_id": short_id,
        "callback_id": callback_id,
        "ttl": int(time.time()) + 30 * 24 * 3600,
    })

    buttons = [
        [
            {"text": "✅ Approve", "callback_data": f"a:{short_id}"},
            {"text": "🔄 Iterate", "callback_data": f"i:{short_id}"},
        ]
    ]

    if previous is not None:
        buttons[0].append(
            {
                "text": "⬅️ Go Back",
                "callback_data": f"g:{short_id}:{previous}",
            }
        )

    return {"inline_keyboard": buttons}


def _send_telegram_message(
    chat_id: str, text: str, reply_markup: Optional[dict] = None,
    parse_mode: Optional[str] = None,
) -> dict:
    """Send a message via the Telegram Bot API sendMessage endpoint."""
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    payload = {
        "chat_id": chat_id,
        "text": text,
    }
    if parse_mode is not None:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = json.dumps(reply_markup)

    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Telegram API error {exc.code}: {error_body} "
            f"(text length={len(text)}, has_markup={reply_markup is not None})"
        ) from exc


def notify_telegram(
    chat_id: str, phase: str, output: dict, callback_id: str,
    artifact_url: str = "",
) -> None:
    """Send phase output to user via Telegram Bot API.

    Formats output for mobile readability, splits long messages into
    sequential chunks (each <= 4096 chars) with part number headers,
    and attaches inline keyboard buttons to the last chunk only.
    Optionally includes a presigned URL link to the full markdown artifact.
    """
    formatted = format_phase_output(phase, output)

    # Reserve space for part headers "[Part X/Y]\n" (~16 chars)
    chunks = split_message(formatted, max_length=4000)

    if not chunks:
        chunks = [format_phase_output(phase, {})]

    # For non-pipeline phases (e.g. clarification, failure), send without buttons
    if not callback_id:
        for chunk in chunks:
            _send_telegram_message(chat_id, chunk)
        if artifact_url:
            phase_label = phase.replace("_", " ").title()
            _send_telegram_message(
                chat_id,
                f'📄 <a href="{html.escape(artifact_url)}">View full {phase_label} output</a>',
                parse_mode="HTML",
            )
        return

    keyboard = _build_inline_keyboard(callback_id, phase)

    if len(chunks) == 1:
        if artifact_url:
            phase_label = phase.replace("_", " ").title()
            link_line = f'\n\n📄 <a href="{html.escape(artifact_url)}">View full {phase_label} output</a>'
            _send_telegram_message(
                chat_id, html.escape(chunks[0]) + link_line,
                reply_markup=keyboard, parse_mode="HTML",
            )
        else:
            _send_telegram_message(chat_id, chunks[0], reply_markup=keyboard)
    else:
        total = len(chunks)
        for i, chunk in enumerate(chunks):
            part_header = f"[Part {i + 1}/{total}]\n"
            message_text = part_header + chunk
            if i == total - 1:
                _send_telegram_message(chat_id, message_text, reply_markup=keyboard)
            else:
                _send_telegram_message(chat_id, message_text)
        # Send artifact link as a separate message to avoid HTML splitting issues
        if artifact_url:
            phase_label = phase.replace("_", " ").title()
            _send_telegram_message(
                chat_id,
                f'📄 <a href="{html.escape(artifact_url)}">View full {phase_label} output</a>',
                parse_mode="HTML",
            )


def build_approval_mode_keyboard(callback_id: str) -> dict:
    """Build inline keyboard for the upfront approval-mode choice.

    Two options: review each phase one at a time, or auto-approve all.
    """
    short_id = callback_id[:40]

    table = _dynamodb.Table(os.environ["CALLBACK_MAPPING_TABLE"])
    table.put_item(Item={
        "short_id": short_id,
        "callback_id": callback_id,
        "ttl": int(time.time()) + 30 * 24 * 3600,
    })

    return {
        "inline_keyboard": [
            [
                {"text": "🔍 Review Each Phase", "callback_data": f"mode_review:{short_id}"},
                {"text": "✅ Approve All", "callback_data": f"mode_auto:{short_id}"},
            ]
        ]
    }


def send_approval_mode_prompt(chat_id: str, callback_id: str, topic: str) -> None:
    """Send the upfront approval-mode choice to the user before phases start."""
    keyboard = build_approval_mode_keyboard(callback_id)
    text = (
        f"📋 Pipeline ready for: {topic}\n\n"
        "How would you like to handle phase approvals?\n\n"
        "🔍 Review Each Phase — you'll approve/iterate after each phase\n"
        "✅ Approve All — phases run back-to-back, results sent to you without waiting"
    )
    _send_telegram_message(chat_id, text, reply_markup=keyboard)


def notify_telegram_info(
    chat_id: str, phase: str, output: dict, artifact_url: str = "",
) -> None:
    """Send phase output to Telegram without approval buttons (auto-approve mode).

    Same formatting as notify_telegram but no inline keyboard.
    Includes an auto-approved status indicator.
    """
    formatted = format_phase_output(phase, output)
    chunks = split_message(formatted, max_length=4000)

    if not chunks:
        chunks = [format_phase_output(phase, {})]

    for i, chunk in enumerate(chunks):
        if len(chunks) > 1:
            chunk = f"[Part {i + 1}/{len(chunks)}]\n" + chunk
        _send_telegram_message(chat_id, chunk)

    if artifact_url:
        phase_label = phase.replace("_", " ").title()
        _send_telegram_message(
            chat_id,
            f'📄 <a href="{html.escape(artifact_url)}">View full {phase_label} output</a>',
            parse_mode="HTML",
        )

    phase_label = phase.replace("_", " ").title()
    _send_telegram_message(chat_id, f"⏩ {phase_label} auto-approved.")
