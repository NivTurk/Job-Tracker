"""Sending messages through the Telegram Bot API.

The bot token is part of the request URL, so errors never include the URL and
httpx's request logging is silenced.
"""

import logging
import ssl
from html import escape

import httpx

from app.config import Config
from app.models import JobLead

API = "https://api.telegram.org/bot{token}/{method}"
LEADS_PER_MESSAGE = 7  # stays under the 4096 character limit at the longest field sizes

logging.getLogger("httpx").setLevel(logging.WARNING)


class TelegramError(Exception):
    pass


def call(token: str, method: str, payload: dict | None = None, timeout: float = 20,
         client: httpx.Client | None = None) -> object:
    url = API.format(token=token, method=method)
    try:
        response = client.post(url, json=payload or {}) if client else \
            httpx.post(url, json=payload or {}, timeout=timeout, verify=ssl.create_default_context())
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise TelegramError(f"Telegram could not be reached ({type(exc).__name__})") from None
    if not data.get("ok"):
        raise TelegramError(f"Telegram refused the request: {data.get('description', 'unknown error')}")
    return data.get("result")


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, client: httpx.Client | None = None) -> None:
        self._token, self._chat_id, self._client = token, chat_id, client

    def send(self, html: str) -> None:
        call(self._token, "sendMessage", {
            "chat_id": self._chat_id, "text": html, "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }, client=self._client)


def notifier_from(config: Config) -> TelegramNotifier | None:
    token, chat_id = config.telegram_bot_token.strip(), config.telegram_chat_id.strip()
    return TelegramNotifier(token, chat_id) if token and chat_id else None


def leads_message(leads: list[JobLead], base_url: str) -> str:
    heading = "נמצאה משרה רלוונטית" if len(leads) == 1 else f"נמצאו {len(leads)} משרות רלוונטיות"
    parts = [f"<b>{heading}</b>"]
    for lead in leads:
        place = f" · {escape(lead.location[:80])}" if lead.location else ""
        parts.append(
            f'<a href="{escape(lead.url, quote=True)}">{escape(lead.title[:150])}</a>\n'
            f"{escape(lead.company[:80])}{place} · התאמה {lead.score}\n{escape(lead.reason[:220])}"
        )
    parts.append(f'<a href="{escape(base_url.rstrip("/"), quote=True)}/jobs">לכל המשרות באפליקציה</a>')
    return "\n\n".join(parts)
