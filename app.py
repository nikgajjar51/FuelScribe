"""Telegram receipt and odometer intake for LubeLogger."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from draft_store import DraftStore
from records import LubeLoggerClient, parse_manual_values, parse_odometer_photo, parse_receipt


logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("fuelscribe")
API_ROOT = "https://api.telegram.org/bot{}"
FILE_ROOT = "https://api.telegram.org/file/bot{}"
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
TOKEN = ""
STORE: DraftStore
ALLOWED_CHAT = ""
ALLOWED_USERS: set[int] = set()
OCR_LANGUAGE = "eng"


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Required configuration is missing: {name}")
    return value


def api_request(method: str, payload: dict[str, Any] | None = None) -> Any:
    url = API_ROOT.format(TOKEN) + "/" + method
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"} if body is not None else {},
        method="POST" if body is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            parsed = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        # Telegram bot tokens are part of the request URL; never log the URL.
        raise RuntimeError(f"Telegram API request failed ({method})") from exc
    if not parsed.get("ok"):
        raise RuntimeError(f"Telegram API returned an error ({method})")
    return parsed.get("result")


def send_message(chat_id: int, text: str, reply_to: int | None = None, keyboard: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if reply_to is not None:
        payload["reply_to_message_id"] = reply_to
        payload["allow_sending_without_reply"] = True
    if keyboard:
        payload["reply_markup"] = keyboard
    api_request("sendMessage", payload)


def authorized_message(message: dict[str, Any]) -> bool:
    chat = message.get("chat", {})
    sender = message.get("from", {})
    return (
        bool(ALLOWED_CHAT)
        and bool(ALLOWED_USERS)
        and str(chat.get("id", "")) == ALLOWED_CHAT
        and isinstance(sender.get("id"), int)
        and sender["id"] in ALLOWED_USERS
        and not sender.get("is_bot", False)
    )


def authorized_callback(query: dict[str, Any]) -> bool:
    message = query.get("message", {})
    sender = query.get("from", {})
    return (
        str(message.get("chat", {}).get("id", "")) == ALLOWED_CHAT
        and isinstance(sender.get("id"), int)
        and sender["id"] in ALLOWED_USERS
        and not sender.get("is_bot", False)
    )


def answer_callback(query_id: str, text: str = "") -> None:
    api_request("answerCallbackQuery", {"callback_query_id": query_id, "text": text[:180]})


def download_photo(photo_sizes: list[dict[str, Any]]) -> Path:
    if not photo_sizes:
        raise ValueError("No photo sizes were received")
    best = max(photo_sizes, key=lambda photo: photo.get("file_size", 0))
    metadata = api_request("getFile", {"file_id": best["file_id"]})
    remote_path = metadata.get("file_path")
    if not remote_path:
        raise ValueError("Telegram did not provide a file path")
    url = FILE_ROOT.format(TOKEN) + "/" + urllib.parse.quote(remote_path, safe="/")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=45) as response:
            data = response.read(MAX_DOWNLOAD_BYTES + 1)
    except urllib.error.URLError as exc:
        raise RuntimeError("Could not download the Telegram photo") from exc
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ValueError("Photo is larger than 10 MB")
    suffix = Path(remote_path).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
        suffix = ".jpg"
    handle = tempfile.NamedTemporaryFile(prefix="fuelscribe-", suffix=suffix, delete=False)
    try:
        handle.write(data)
        return Path(handle.name)
    finally:
        handle.close()


def run_ocr(image_path: Path) -> str:
    result = subprocess.run(
        ["tesseract", str(image_path), "stdout", "-l", OCR_LANGUAGE],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError("Local OCR could not read the image")
    return result.stdout.strip()


def is_odometer_photo(caption: str) -> bool:
    return bool(re.match(r"^\s*(?:/|@\w+\s+)?(?:odo|odometer)(?:\s+photo)?\s*$", caption, re.IGNORECASE))


def fuel_preview(values: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    date_value = values.get("date")
    date_source = values.get("date_source")
    rows = ["Fuel receipt draft — check the values before saving:"]
    rows.append(f"Date: {date_value or 'NEEDED'}" + (" (today; not read from receipt)" if date_source == "today" else ""))
    rows.append(f"Station: {values.get('station') or 'not read'}")
    rows.append(f"Fuel: {values.get('gallons') or 'NEEDED'} gallons")
    rows.append(f"Total: ${values.get('total') or 'NEEDED'}")
    rows.append(f"Odometer: {values.get('odometer') or 'NEEDED'}")
    rows.append(f"Tank: {values.get('tank') or 'choose below'}")
    needed = [key for key in ("gallons", "total", "odometer", "date") if not values.get(key)]
    if needed:
        rows.append("Reply with corrections, e.g. gallons=12.4 total=43.20 odo=82155 date=2026-12-11. You can also send an odometer photo captioned odo.")
        return "\n".join(rows), None
    if values.get("tank") in {"full", "partial"}:
        action = values["tank"]
        choice = [{"text": f"Confirm · {action} tank", "callback_data": action}]
        rows.append(f"Confirm the {action}-tank entry to save.")
    else:
        choice = [
            {"text": "Confirm · full tank", "callback_data": "full"},
            {"text": "Confirm · partial", "callback_data": "partial"},
        ]
        rows.append("Choose the tank status to confirm and save.")
    keyboard = {"inline_keyboard": [choice, [{"text": "Cancel", "callback_data": "cancel"}]]}
    return "\n".join(rows), keyboard


def show_fuel_draft(draft_id: str, chat_id: int, message_id: int | None = None) -> None:
    draft = STORE.get(draft_id)
    if not draft or draft["status"] != "pending":
        return
    text, keyboard = fuel_preview(draft["payload"])
    if keyboard:
        for row in keyboard["inline_keyboard"]:
            for button in row:
                button["callback_data"] += ":" + draft_id
    send_message(chat_id, text, message_id, keyboard)


def create_fuel_draft(message: dict[str, Any], ocr_text: str, update_id: int) -> None:
    chat_id = message["chat"]["id"]
    sender_id = message["from"]["id"]
    caption = message.get("caption", "")
    values = parse_receipt(ocr_text, caption)
    draft_id = STORE.create(uuid.uuid4().hex[:24], chat_id, sender_id, "fuel", values, update_id)
    show_fuel_draft(draft_id, chat_id, message.get("message_id"))


def create_odometer_draft(message: dict[str, Any], ocr_text: str, update_id: int) -> None:
    chat_id = message["chat"]["id"]
    sender_id = message["from"]["id"]
    candidates = parse_odometer_photo(ocr_text)
    pending_fuel = STORE.latest(sender_id, "fuel")
    if pending_fuel:
        if len(candidates) == 1:
            payload = pending_fuel["payload"]
            payload["odometer"] = candidates[0]
            STORE.update_payload(pending_fuel["id"], payload)
            send_message(chat_id, f"Possible odometer: {candidates[0]}. I added it to your pending fuel draft; verify the value below.")
            show_fuel_draft(pending_fuel["id"], chat_id)
        else:
            send_message(chat_id, "I found several possible numbers. Reply with `odo 82155` to set the correct mileage.")
        return
    if len(candidates) != 1:
        send_message(chat_id, "I couldn't identify one clear odometer value. Reply with `odo 82155` or try a clearer dashboard photo.", message.get("message_id"))
        return
    draft_id = uuid.uuid4().hex[:24]
    payload = {"odometer": candidates[0]}
    draft_id = STORE.create(draft_id, chat_id, sender_id, "odometer", payload, update_id)
    keyboard = {"inline_keyboard": [[
        {"text": f"Confirm {candidates[0]}", "callback_data": f"odo:{draft_id}"},
        {"text": "Cancel", "callback_data": f"cancel:{draft_id}"},
    ]]}
    send_message(chat_id, f"Possible dashboard reading: {candidates[0]} miles. Confirm to add an odometer record.", message.get("message_id"), keyboard)


def merge_text_into_draft(message: dict[str, Any], text: str) -> bool:
    sender_id = message.get("from", {}).get("id")
    draft = STORE.latest(sender_id, "fuel") if isinstance(sender_id, int) else None
    if not draft:
        return False
    changes = parse_manual_values(text)
    if not changes:
        return False
    payload = draft["payload"]
    payload.update(changes)
    STORE.update_payload(draft["id"], payload)
    show_fuel_draft(draft["id"], message["chat"]["id"], message.get("message_id"))
    return True


def lube_api() -> LubeLoggerClient:
    base_url = required_env("LUBELOGGER_BASE_URL")
    api_key = required_env("LUBELOGGER_API_KEY")
    return LubeLoggerClient(base_url, api_key)


def lube_client() -> tuple[LubeLoggerClient, int]:
    client = lube_api()
    vehicle_id = int(required_env("LUBELOGGER_VEHICLE_ID"))
    if vehicle_id <= 0:
        raise RuntimeError("LUBELOGGER_VEHICLE_ID must be a positive integer")
    return client, vehicle_id


def vehicle_label(vehicle: dict[str, Any]) -> str:
    identifier = vehicle.get("id", vehicle.get("vehicleId", "?"))
    year = vehicle.get("year", "")
    make = vehicle.get("make", "")
    model = vehicle.get("model", "")
    name = " ".join(str(value) for value in (year, make, model) if value)
    if not name:
        name = str(vehicle.get("name", vehicle.get("vehicleName", "Vehicle")))
    return f"{identifier}: {name}"


def process_callback(query: dict[str, Any]) -> None:
    query_id = query.get("id", "")
    if not authorized_callback(query):
        answer_callback(query_id, "Not authorized")
        return
    data = str(query.get("data", ""))
    message = query.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    sender_id = query.get("from", {}).get("id")
    if not isinstance(chat_id, int) or not isinstance(sender_id, int):
        answer_callback(query_id, "Invalid confirmation")
        return
    parts = data.split(":")
    if len(parts) != 2 or parts[0] not in {"full", "partial", "odo", "cancel"}:
        answer_callback(query_id, "Invalid confirmation")
        return
    action, draft_id = parts
    draft = STORE.get(draft_id)
    if not draft or draft["status"] != "pending":
        answer_callback(query_id, "Draft expired or already handled")
        return
    if action == "cancel":
        STORE.cancel(draft_id, sender_id, chat_id)
        answer_callback(query_id, "Cancelled")
        send_message(chat_id, "Draft cancelled.")
        return
    try:
        client, vehicle_id = lube_client()
    except (RuntimeError, ValueError):
        answer_callback(query_id, "LubeLogger is not configured")
        send_message(chat_id, "Not saved: LubeLogger settings are incomplete. Configure its base URL, Editor API key, and vehicle ID in the local .env file.")
        return
    claimed = STORE.claim(draft_id, sender_id, chat_id)
    if not claimed:
        answer_callback(query_id, "Draft expired or already handled")
        return
    try:
        if claimed["kind"] == "fuel":
            result = client.add_fuel(vehicle_id, claimed["payload"], action == "full")
            success = isinstance(result, dict) and (result.get("success") is True or result.get("status") is True or "Gas Record Added" in str(result))
            # Successful HTTP response is still checked for an explicit failure payload.
            if isinstance(result, dict) and result.get("status") is False:
                raise RuntimeError("LubeLogger declined the fuel record")
            STORE.finish(draft_id, "complete" if success else "uncertain")
            if success:
                answer_callback(query_id, "Saved")
                send_message(chat_id, "Fuel record saved to LubeLogger.")
            else:
                answer_callback(query_id, "Check LubeLogger")
                send_message(chat_id, "LubeLogger replied, but I couldn't verify the result. Check the fuel log before retrying.")
        else:
            mileage = int(claimed["payload"]["odometer"])
            result = client.add_odometer(vehicle_id, mileage, time.strftime("%Y-%m-%d"))
            success = isinstance(result, dict) and (result.get("success") is True or result.get("status") is True or "Odometer Record Added" in str(result))
            if isinstance(result, dict) and result.get("status") is False:
                raise RuntimeError("LubeLogger declined the odometer record")
            STORE.finish(draft_id, "complete" if success else "uncertain")
            if success:
                answer_callback(query_id, "Saved")
                send_message(chat_id, f"Odometer record ({mileage}) saved to LubeLogger.")
            else:
                answer_callback(query_id, "Check LubeLogger")
                send_message(chat_id, "LubeLogger replied, but I couldn't verify the result. Check the odometer log before retrying.")
    except Exception:
        # A timeout may happen after LubeLogger committed. Never automatically retry a write.
        STORE.finish(draft_id, "uncertain")
        LOG.warning("LubeLogger write result is uncertain")
        answer_callback(query_id, "Check LubeLogger")
        send_message(chat_id, "I couldn't confirm whether LubeLogger saved this record. Check the log before retrying to avoid a duplicate.")


def handle_message(message: dict[str, Any], update_id: int) -> None:
    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")
    if not isinstance(chat_id, int):
        return
    text = (message.get("text") or "").strip()
    if text.startswith("/id"):
        sender_id = message.get("from", {}).get("id", "unknown")
        send_message(chat_id, f"Setup IDs — chat ID: {chat_id}; your user ID: {sender_id}. Add these to your local .env.", message_id)
        return
    if not authorized_message(message):
        return
    if text.startswith("/start") or text.startswith("/help"):
        send_message(
            chat_id,
            "Send a gas-receipt photo (in a group, tag this bot in the caption or reply to one of its messages). "
            "Include mileage as odo 82155 in the caption or a reply. Caption a dashboard photo with odo. "
            "For corrections, reply with gallons=12.4 total=43.20 odo=82155 date=2026-12-11. "
            "I preview records and only save when you confirm.",
            message_id,
        )
        return
    if text.startswith("/vehicles"):
        try:
            vehicles = lube_api().vehicles()
            summary = "\n".join(vehicle_label(vehicle) for vehicle in vehicles)
            send_message(chat_id, "LubeLogger vehicles:\n" + (summary or "No vehicles returned."), message_id)
        except (RuntimeError, ValueError):
            send_message(chat_id, "I couldn't read LubeLogger vehicles. Check its base URL and API key in the local .env file.", message_id)
        return
    if text.startswith("/"):
        send_message(chat_id, "Use `/help` for supported receipt and mileage formats.", message_id)
        return
    if text and merge_text_into_draft(message, text):
        return

    photos = message.get("photo")
    if not isinstance(photos, list):
        if text:
            send_message(chat_id, "Send a receipt photo, or reply to a pending draft with corrections. Use `/help` for examples.", message_id)
        return
    image_path: Path | None = None
    try:
        image_path = download_photo(photos)
        image_text = run_ocr(image_path)
        caption = message.get("caption", "")
        if is_odometer_photo(caption):
            create_odometer_draft(message, image_text, update_id)
        else:
            create_fuel_draft(message, image_text, update_id)
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
        LOG.warning("Photo processing failed")
        send_message(chat_id, "I couldn't process that photo. Try a clear JPG/PNG under 10 MB.", message_id)
    finally:
        if image_path is not None:
            try:
                image_path.unlink(missing_ok=True)
            except OSError:
                LOG.warning("Temporary photo cleanup failed")


def main() -> None:
    global TOKEN, STORE, ALLOWED_CHAT, ALLOWED_USERS, OCR_LANGUAGE
    TOKEN = required_env("TELEGRAM_BOT_TOKEN")
    ALLOWED_CHAT = os.getenv("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
    raw_users = os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").strip()
    ALLOWED_USERS = {int(item.strip()) for item in raw_users.split(",") if item.strip()}
    OCR_LANGUAGE = os.getenv("OCR_LANGUAGE", "eng").strip() or "eng"
    os.environ.setdefault("TZ", "America/New_York")
    if hasattr(time, "tzset"):
        time.tzset()
    poll_timeout = max(1, min(50, int(os.getenv("POLL_TIMEOUT_SECONDS", "25"))))
    STORE = DraftStore(os.getenv("DRAFT_DB_PATH", "/data/fuelscribe.sqlite3"))

    subprocess.run(["tesseract", "--version"], check=True, capture_output=True, timeout=10)
    api_request("getMe")
    if ALLOWED_CHAT and ALLOWED_USERS:
        LOG.info("FuelScribe started; authorized group configured")
    else:
        LOG.warning("Setup mode: only /id will be answered until chat and sender allowlists are configured")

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
        except (RuntimeError, urllib.error.URLError, TimeoutError):
            LOG.warning("Telegram polling failed; retrying shortly")
            time.sleep(5)


if __name__ == "__main__":
    main()
