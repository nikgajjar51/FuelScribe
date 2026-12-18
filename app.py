"""FuelScribe application entry point.

The implementation lives in focused modules: OCR, Telegram API access,
draft workflows, history formatting, and update handlers. This file owns
startup configuration and the long-poll loop.
"""
import os
import subprocess
import time
import urllib.error
from typing import Any

import config as cfg
from draft_store import DraftStore
from telegram_api import api_request, cleanup_receipt_files, required_env
from handlers import handle_message, process_callback


def main() -> None:
    cfg.TOKEN = required_env("TELEGRAM_BOT_TOKEN")
    cfg.ALLOWED_CHAT = os.getenv("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
    cfg.ALLOWED_THREAD_ID = os.getenv("TELEGRAM_ALLOWED_THREAD_ID", "").strip()
    raw_users = os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").strip()
    cfg.ALLOWED_USERS = {int(item.strip()) for item in raw_users.split(",") if item.strip()}
    cfg.OCR_LANGUAGE = os.getenv("OCR_LANGUAGE", "eng").strip() or "eng"
    os.environ.setdefault("TZ", "America/New_York")
    if hasattr(time, "tzset"):
        time.tzset()
    poll_timeout = max(1, min(50, int(os.getenv("POLL_TIMEOUT_SECONDS", "25"))))
    cfg.STORE = DraftStore(os.getenv("DRAFT_DB_PATH", "/data/fuelscribe.sqlite3"))
    cleanup_receipt_files()

    subprocess.run(["tesseract", "--version"], check=True, capture_output=True, timeout=10)
    identity = api_request("getMe")
    cfg.BOT_USERNAME = str(identity.get("username", "")) if isinstance(identity, dict) else ""
    if not cfg.BOT_USERNAME:
        raise RuntimeError("Telegram getMe did not return the bot username")
    if cfg.ALLOWED_CHAT and cfg.ALLOWED_USERS and cfg.ALLOWED_THREAD_ID:
        cfg.LOG.info("FuelScribe started; Telegram chat and user allowlist values loaded")
    else:
        cfg.LOG.warning("Setup mode: only /id will be answered until chat, sender, and forum topic IDs are configured")

    # The next poll acknowledges the prior batch; SQLite update IDs deduplicate photo drafts after restarts.
    offset: int | None = None
    while True:
        payload: dict[str, Any] = {"timeout": poll_timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        try:
            for update in api_request("getUpdates", payload) or []:
                offset = int(update["update_id"]) + 1
                if isinstance(update.get("message"), dict):
                    handle_message(update["message"], int(update["update_id"]))
                elif isinstance(update.get("callback_query"), dict):
                    process_callback(update["callback_query"])
        except (RuntimeError, urllib.error.URLError, TimeoutError) as exc:
            cfg.LOG.warning("Telegram polling or reply failed: %s; retrying shortly", exc)
            time.sleep(5)



if __name__ == "__main__":
    main()
