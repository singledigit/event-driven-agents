"""Telegram notifier for sending phase outputs and callback buttons to users."""

import json
import os
import urllib.request
import urllib.error
import urllib.parse
from typing import Optional

from models import Phase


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
    callback_id and store the full ID in the message text for lookup.
    """
    previous = get_previous_phase(phase)
    # Truncate callback_id to fit Telegram's 64-byte callback_data limit
    short_id = callback_id[:40]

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
    chat_id: str, text: str, reply_markup: Optional[dict] = None
) -> dict:
    """Send a message via the Telegram Bot API sendMessage endpoint."""
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    payload = {
        "chat_id": chat_id,
        "text": text,
    }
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
    chat_id: str, phase: str, output: dict, callback_id: str
) -> None:
    """Send phase output to user via Telegram Bot API.

    Formats output for mobile readability, splits long messages into
    sequential chunks (each <= 4096 chars) with part number headers,
    and attaches inline keyboard buttons to the last chunk only.
    """
    formatted = format_phase_output(phase, output)
    # Reserve space for part headers "[Part X/Y]\n" (~16 chars) and cb footer "\n\ncb:{id}" (~170 chars)
    chunks = split_message(formatted, max_length=3800)

    if not chunks:
        chunks = [format_phase_output(phase, {})]

    # For non-pipeline phases (e.g. clarification, failure), send without buttons
    if not callback_id:
        for chunk in chunks:
            _send_telegram_message(chat_id, chunk)
        return

    keyboard = _build_inline_keyboard(callback_id, phase)

    # Append the full callback_id as a hidden reference line for the telegram bot
    cb_footer = f"\n\ncb:{callback_id}"

    if len(chunks) == 1:
        _send_telegram_message(chat_id, chunks[0] + cb_footer, reply_markup=keyboard)
    else:
        total = len(chunks)
        for i, chunk in enumerate(chunks):
            part_header = f"[Part {i + 1}/{total}]\n"
            message_text = part_header + chunk
            if i == total - 1:
                _send_telegram_message(chat_id, message_text + cb_footer, reply_markup=keyboard)
            else:
                _send_telegram_message(chat_id, message_text)
