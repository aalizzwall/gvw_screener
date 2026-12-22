import logging
import re
from typing import Optional
import requests
from src.config import TELEGRAM_BOT_TOKEN, TELEGRAM_HOME_CHANNEL

logger = logging.getLogger(__name__)

_TELEGRAM_CHUNK_SIZE = 3800


def _redact_token(message: str, token: str) -> str:
    redacted = message.replace(token, "[REDACTED]") if token else message
    return re.sub(r"(https://api\.telegram\.org/bot)[^/\s]+", r"\1[REDACTED]", redacted)


def send_telegram_message(
    text: str,
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
    reply_markup: Optional[dict] = None,
) -> bool:
    """
    Sends message to Telegram channel/chat.
    """
    token = bot_token or TELEGRAM_BOT_TOKEN
    target_chat = chat_id or TELEGRAM_HOME_CHANNEL

    if not token or not target_chat:
        logger.warning("Telegram token or chat_id not configured. Message not sent.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = (
        [text[i : i + _TELEGRAM_CHUNK_SIZE] for i in range(0, len(text), _TELEGRAM_CHUNK_SIZE)]
        if len(text) > _TELEGRAM_CHUNK_SIZE
        else [text]
    )

    success = True
    for idx, chunk in enumerate(chunks):
        payload = {
            "chat_id": target_chat,
            "text": chunk,
            "parse_mode": "HTML",
        }
        if reply_markup and idx == len(chunks) - 1:
            payload["reply_markup"] = reply_markup

        try:
            response = requests.post(url, json=payload, timeout=30)
            response.raise_for_status()
        except Exception as e:
            logger.error(f"Telegram API Error: {_redact_token(str(e), token)}")
            success = False

    if success:
        logger.info("Message successfully sent to Telegram.")
    return success

