"""Connect the Telegram bot: python -m app.telegram_setup

Asks for the bot token (hidden), waits for you to send the bot a one-time code,
so no one else's chat can be picked, then saves both values to .env and sends a test message.
"""

import os
import secrets
import sys
import time
from getpass import getpass
from pathlib import Path

from app.config import PROJECT_ROOT
from app.services.telegram import TelegramError, TelegramNotifier, call

WAIT_SECONDS = 300


def update_env(path: Path, values: dict[str, str]) -> None:
    """Set keys in .env, keep everything else, and keep the file readable by its owner only."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    left = dict(values)
    for index, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if "=" in line and key in values:
            lines[index] = f"{key}={values[key]}"
            left.pop(key, None)
    lines += [f"{key}={value}" for key, value in left.items()]
    temporary = path.with_name(path.name + ".tmp")
    temporary.touch(mode=0o600)
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def find_chat(updates: list[dict], code: str) -> str | None:
    for update in updates:
        message = update.get("message") or {}
        if (message.get("text") or "").strip() == code and message.get("chat", {}).get("type") == "private":
            return str(message["chat"]["id"])
    return None


def main() -> int:
    token = getpass("Bot token from @BotFather (hidden while you paste): ").strip()
    try:
        bot = call(token, "getMe")
        code = f"{secrets.randbelow(10**6):06d}"
        print(f"\nOpen https://t.me/{bot['username']}, press Start, and send this code: {code}")  # type: ignore[index]
        deadline, offset, chat_id = time.monotonic() + WAIT_SECONDS, 0, None
        while chat_id is None and time.monotonic() < deadline:
            updates = call(token, "getUpdates", {"timeout": 20, "offset": offset}, timeout=40)
            chat_id = find_chat(updates, code)  # type: ignore[arg-type]
            if updates:
                offset = updates[-1]["update_id"] + 1  # type: ignore[index]
        if chat_id is None:
            print("The code did not arrive in time. Run this again.")
            return 1
        TelegramNotifier(token, chat_id).send("החיבור עובד. עדכונים על משרות רלוונטיות יגיעו לכאן.")
    except TelegramError as exc:
        print(exc)
        return 1
    update_env(PROJECT_ROOT / ".env", {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": chat_id})
    print("Connected and saved to .env. Restart the app to start using it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
