"""Telegram receipt and odometer intake for LubeLogger."""

from __future__ import annotations

import json
import logging
import math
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

from PIL import Image, ImageFilter, ImageOps

from draft_store import DraftStore
from records import LubeLoggerClient, parse_manual_values, parse_odometer_photo, parse_receipt


logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(message)s")
# Shared logger and Telegram endpoints; TOKEN is filled from the environment at startup.
LOG = logging.getLogger("fuelscribe")
API_ROOT = "https://api.telegram.org/bot{}"
FILE_ROOT = "https://api.telegram.org/file/bot{}"
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
TOKEN = ""
BOT_USERNAME = ""
STORE: DraftStore
ALLOWED_CHAT = ""
ALLOWED_USERS: set[int] = set()
ALLOWED_THREAD_ID = ""
# Poll updates are handled sequentially, so this keeps each reply in its source topic.
ACTIVE_THREAD_ID: int | None = None
OCR_LANGUAGE = "eng"


# Read a required environment setting and report a clear error when absent.
def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Required configuration is missing: {name}")
    return value


# Call Telegram's Bot API, returning its result while hiding token-bearing URLs.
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
    except urllib.error.HTTPError as exc:
        # Telegram's error description is useful for issues such as a competing poller or active webhook.
        try:
            error = json.loads(exc.read().decode("utf-8"))
            description = error.get("description", "")
        except (json.JSONDecodeError, UnicodeDecodeError):
            description = ""
        detail = f": {description}" if description else ""
        raise RuntimeError(f"Telegram API {method} returned HTTP {exc.code}{detail}") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        # Telegram bot tokens are part of the request URL; never log the URL.
        raise RuntimeError(f"Telegram API request failed ({method})") from exc
    if not parsed.get("ok"):
        raise RuntimeError(f"Telegram API returned an error ({method})")
    return parsed.get("result")


# Send a message and route it into the active forum topic when one is set.
def send_message(chat_id: int, text: str, reply_to: int | None = None, keyboard: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if ACTIVE_THREAD_ID is not None:
        payload["message_thread_id"] = ACTIVE_THREAD_ID
    if reply_to is not None:
        payload["reply_to_message_id"] = reply_to
        payload["allow_sending_without_reply"] = True
    if keyboard:
        payload["reply_markup"] = keyboard
    api_request("sendMessage", payload)


# Return a short reason when a message fails the configured chat/user allowlists.
def message_denial_reason(message: dict[str, Any]) -> str | None:
    chat = message.get("chat", {})
    sender = message.get("from", {})
    if not ALLOWED_CHAT:
        return "chat allowlist is empty"
    if not ALLOWED_USERS:
        return "sender allowlist is empty"
    if str(chat.get("id", "")) != ALLOWED_CHAT:
        return "message came from a different chat"
    if sender.get("is_bot", False):
        return "message came from another bot"
    if not isinstance(sender.get("id"), int) or sender["id"] not in ALLOWED_USERS:
        return "sender is not on the user allowlist"
    return None


# Apply the message allowlist result in a form convenient for control flow.
def authorized_message(message: dict[str, Any]) -> bool:
    return message_denial_reason(message) is None


# Parse /commands and accept them only when addressed to this bot (if a target is given).
def telegram_command(text: str) -> str | None:
    match = re.match(r"^/([a-z0-9_]+)(?:@([a-z0-9_]+))?(?:\s|$)", text, re.IGNORECASE)
    if not match:
        return None
    target = match.group(2)
    if target and target.casefold() != BOT_USERNAME.casefold():
        return None
    return match.group(1).casefold()


# Apply the same chat and user allowlists to button presses.
def authorized_callback(query: dict[str, Any]) -> bool:
    message = query.get("message", {})
    sender = query.get("from", {})
    return (
        str(message.get("chat", {}).get("id", "")) == ALLOWED_CHAT
        and bool(ALLOWED_THREAD_ID)
        and str(message.get("message_thread_id", "")) == ALLOWED_THREAD_ID
        and isinstance(sender.get("id"), int)
        and sender["id"] in ALLOWED_USERS
        and not sender.get("is_bot", False)
    )


# Acknowledge a Telegram button press and keep its status text short.
def answer_callback(query_id: str, text: str = "") -> None:
    api_request("answerCallbackQuery", {"callback_query_id": query_id, "text": text[:180]})


# Download the largest Telegram photo to a temporary local file.
def download_photo(photo_sizes: list[dict[str, Any]]) -> Path:
    if not photo_sizes:
        raise ValueError("No photo sizes were received")
    # Telegram supplies several resolutions; use the largest and cap bytes read below.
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


# Keep a normalized receipt image on the persistent data volume until its fuel
# draft is resolved. LubeLogger 1.7.5's default attachment allowlist includes JPEG.
def preserve_receipt_for_draft(image_path: Path, draft_id: str) -> Path:
    directory = Path(STORE.path).parent / "pending-receipts"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = directory / f"{draft_id}.jpg"
    with Image.open(image_path) as source:
        receipt = ImageOps.exif_transpose(source).convert("RGB")
        receipt.save(destination, format="JPEG", quality=92, optimize=True)
    try:
        destination.chmod(0o600)
    except OSError:
        LOG.debug("Could not restrict receipt file permissions on this filesystem")
    return destination


# Remove local receipt copies no longer referenced by active or uncertain drafts.
def cleanup_receipt_files() -> None:
    directory = Path(STORE.path).parent / "pending-receipts"
    if not directory.exists():
        return
    retained = STORE.receipt_paths()
    root = directory.resolve()
    for candidate in directory.glob("*.jpg"):
        try:
            resolved = candidate.resolve()
            if resolved.parent == root and str(resolved) not in retained:
                resolved.unlink(missing_ok=True)
        except OSError:
            LOG.warning("Pending receipt cleanup failed")


# Prepare complementary image variants because thermal receipts often have faint,
# uneven print; a thresholded copy can clarify it, while grayscale preserves detail.
def prepare_ocr_variants(image_path: Path) -> list[Path]:
    with Image.open(image_path) as source:
        # Phone photos can store rotation in EXIF metadata instead of pixel order.
        image = ImageOps.exif_transpose(source).convert("RGB")
    image = ImageOps.grayscale(image)
    width, height = image.size
    # Enlarge small photos, but cap the resulting pixel count because tall receipts
    # can consume substantial memory even when their width is modest.
    scale = min(3.0, max(1.0, 1800 / max(width, 1)))
    max_pixels = 12_000_000
    if width * height * scale * scale > max_pixels:
        scale = min(scale, math.sqrt(max_pixels / (width * height)))
    if scale > 1:
        image = image.resize((int(width * scale), int(height * scale)), Image.Resampling.LANCZOS)
    # Stretch faint thermal-print contrast and remove isolated speckles before OCR.
    image = ImageOps.autocontrast(image, cutoff=1).filter(ImageFilter.MedianFilter(size=3))
    # Keep a grayscale pass as well; hard thresholding can erase faint characters.
    threshold = image.point(lambda pixel: 255 if pixel >= 165 else 0)

    variants: list[Path] = []
    try:
        for variant in (image, threshold):
            handle = tempfile.NamedTemporaryFile(prefix="fuelscribe-ocr-", suffix=".png", delete=False)
            handle.close()
            variant_path = Path(handle.name)
            variants.append(variant_path)
            variant.save(variant_path, format="PNG")
    except Exception:
        # Clean up earlier variants if creating a later image fails.
        for variant_path in variants:
            try:
                variant_path.unlink(missing_ok=True)
            except OSError:
                LOG.warning("Temporary OCR image cleanup failed")
        raise
    return variants


# Run multiple Tesseract layouts against both image variants. Prefer output that
# includes receipt-specific markers; text length is only a tie-breaker, not proof.
def run_ocr(image_path: Path) -> str:
    variants = prepare_ocr_variants(image_path)
    candidates: list[str] = []
    try:
        for variant in variants:
            # PSM 6 treats the receipt as a text block; PSM 11 handles sparse layouts.
            for page_mode in ("6", "11"):
                result = subprocess.run(
                    [
                        "tesseract", str(variant), "stdout", "-l", OCR_LANGUAGE,
                        "--psm", page_mode, "-c", "preserve_interword_spaces=1",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if result.returncode == 0 and result.stdout.strip():
                    candidates.append(result.stdout.strip())
    finally:
        for variant in variants:
            try:
                variant.unlink()
            except OSError:
                LOG.warning("Temporary OCR image cleanup failed")

    if not candidates:
        raise RuntimeError("Local OCR could not read the image")

    def score(text: str) -> tuple[int, int]:
        lowered = text.lower()
        # These markers correlate with the fields the receipt parser can extract.
        # They rank OCR passes only; the user still reviews every value and source.
        field_hits = sum((
            bool(re.search(r"\b(?:gal|gallons?)\b", lowered)),
            bool(re.search(r"\btotal\b", lowered)),
            bool(re.search(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b", text)),
            bool(re.search(r"\$\s*\d", text)),
        ))
        return field_hits, len(text)

    return max(candidates, key=score)


# Recognize captions that explicitly mark an image as an odometer photo.
def is_odometer_photo(caption: str) -> bool:
    return bool(re.match(r"^\s*(?:/|@\w+\s+)?(?:odo|odometer)(?:\s+photo)?\s*$", caption, re.IGNORECASE))


# Build vehicle selection buttons while keeping callback data within Telegram's compact format.
def vehicle_selection_rows(options: list[dict[str, Any]]) -> list[list[dict[str, str]]]:
    buttons = [
        {"text": str(option["label"])[:48], "callback_data": f"vehicle-{int(option['id'])}"}
        for option in options
    ]
    return [buttons[index:index + 2] for index in range(0, len(buttons), 2)]


# Show the OCR line supporting a value, masking long digit runs before echoing it to the group.
def append_field_source(rows: list[str], values: dict[str, Any], key: str) -> None:
    source = values.get("evidence", {}).get(key)
    if source:
        if source in {"Telegram caption", "Manual correction"}:
            rows.append(f"  Source: {source.lower()}")
            return
        safe_source = re.sub(r"(?<!\d)(?:\d[ -]?){12,19}(?!\d)", "••••", str(source))[:120]
        rows.append(f'  Receipt text: “{safe_source}”')


# Format a fuel draft and gate confirmation on its fields and chosen vehicle.
def fuel_preview(values: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    date_value = values.get("date")
    vehicle_name = values.get("vehicle_label")
    evidence = values.get("evidence", {})
    rows = ["Fuel-up draft — check each value and its receipt text:"]
    rows.append(f"Vehicle: {vehicle_name or 'choose below'}")
    rows.append(f"Date: {date_value or 'NEEDS INPUT'}")
    append_field_source(rows, values, "date")
    station_is_ocr_candidate = (
        values.get("station")
        and evidence.get("station") not in {"Telegram caption", "Manual correction"}
    )
    station_label = "Possible station (verify)" if station_is_ocr_candidate else "Station"
    rows.append(f"{station_label}: {values.get('station') or 'not read'}")
    append_field_source(rows, values, "station")
    rows.append(f"Fuel: {values.get('gallons') or 'NEEDS INPUT'} gallons")
    append_field_source(rows, values, "gallons")
    rows.append(f"Total: {('$' + values['total']) if values.get('total') else 'NEEDS INPUT'}")
    append_field_source(rows, values, "total")
    rows.append(f"Odometer: {values.get('odometer') or 'NEEDS INPUT'} mi")
    append_field_source(rows, values, "odometer")
    rows.append(f"Tank: {values.get('tank') or 'choose below'}")
    append_field_source(rows, values, "tank")
    for key, note in values.get("ocr_notes", {}).items():
        rows.append(f"Check {key}: {note}. Please enter the correct value below.")
    # Do not offer a save action while required data or the vehicle is unresolved.
    needed = [key for key in ("gallons", "total", "odometer", "date") if not values.get(key)]
    options = values.get("vehicle_options", [])
    if not values.get("vehicle_id") and options:
        rows.append("Choose the vehicle for this fill-up:")
        keyboard_rows = vehicle_selection_rows(options)
        keyboard_rows.append([{"text": "Cancel", "callback_data": "cancel"}])
        return "\n".join(rows), {"inline_keyboard": keyboard_rows}
    if not values.get("vehicle_id"):
        rows.append("Vehicle selection is unavailable. Check LubeLogger settings, then send the receipt again.")
        keyboard = {"inline_keyboard": [[{"text": "Cancel", "callback_data": "cancel"}]]}
        return "\n".join(rows), keyboard
    if needed:
        rows.extend((
            "Reply to this message with any corrections, one per line:",
            "Fuel: 12.4 gallons",
            "Total: $45.39",
            "Odometer: 82,155",
            "Date: Dec 16, 2026",
            "Station: Shell",
        ))
        keyboard = {"inline_keyboard": [[{"text": "Cancel", "callback_data": "cancel"}]]}
        return "\n".join(rows), keyboard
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


# Show a pending fuel draft; button payloads carry its ID for later validation.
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


# Build vehicle choices from LubeLogger, using the old configured ID only as a fallback.
def attach_vehicle_options(payload: dict[str, Any]) -> None:
    options: list[dict[str, Any]] = []
    try:
        for vehicle in lube_api().vehicles():
            raw_id = vehicle.get("id", vehicle.get("vehicleId"))
            try:
                vehicle_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if vehicle_id > 0:
                options.append({"id": vehicle_id, "label": vehicle_name(vehicle)})
    except (RuntimeError, ValueError) as exc:
        LOG.warning("Unable to load vehicle choices for draft: %s", exc)

    if len(options) == 1:
        payload["vehicle_id"] = options[0]["id"]
        payload["vehicle_label"] = options[0]["label"]
    elif len(options) > 1:
        payload["vehicle_options"] = options
    else:
        fallback = os.getenv("LUBELOGGER_VEHICLE_ID", "").strip()
        if fallback.isdigit() and int(fallback) > 0:
            payload["vehicle_id"] = int(fallback)
            payload["vehicle_label"] = f"Vehicle {fallback} (configured default)"


# Show an odometer draft with a vehicle picker when LubeLogger has multiple cars.
def show_odometer_draft(draft_id: str, chat_id: int, message_id: int | None = None) -> None:
    draft = STORE.get(draft_id)
    if not draft or draft["status"] != "pending":
        return
    payload = draft["payload"]
    rows = ["Odometer entry — please review:", f"Reading: {int(payload['odometer']):,} mi"]
    if payload.get("vehicle_label"):
        rows.append(f"Vehicle: {payload['vehicle_label']}")
    options = payload.get("vehicle_options", [])
    if not payload.get("vehicle_id") and options:
        rows.append("Which vehicle is this mileage for?")
        keyboard_rows = vehicle_selection_rows(options)
        for row in keyboard_rows:
            for button in row:
                button["callback_data"] += ":" + draft_id
        keyboard_rows.append([{"text": "Cancel", "callback_data": f"cancel:{draft_id}"}])
    elif payload.get("vehicle_id"):
        keyboard_rows = [[
            {"text": "Confirm odometer", "callback_data": f"odo:{draft_id}"},
            {"text": "Cancel", "callback_data": f"cancel:{draft_id}"},
        ]]
    else:
        rows.append("Vehicle selection is unavailable. Check LubeLogger settings, then send the dashboard photo again.")
        keyboard_rows = [[{"text": "Cancel", "callback_data": f"cancel:{draft_id}"}]]
    send_message(chat_id, "\n".join(rows), message_id, {"inline_keyboard": keyboard_rows} if keyboard_rows else None)


# Parse receipt OCR and save the resulting fuel draft for user review.
def create_fuel_draft(message: dict[str, Any], ocr_text: str, update_id: int, image_path: Path) -> None:
    chat_id = message["chat"]["id"]
    sender_id = message["from"]["id"]
    caption = message.get("caption", "")
    values = parse_receipt(ocr_text, caption)
    if isinstance(message.get("message_thread_id"), int):
        values["telegram_thread_id"] = message["message_thread_id"]
    attach_vehicle_options(values)
    requested_id = uuid.uuid4().hex[:24]
    receipt_path = preserve_receipt_for_draft(image_path, requested_id)
    values["receipt_attachment_path"] = str(receipt_path)
    try:
        draft_id = STORE.create(requested_id, chat_id, sender_id, "fuel", values, update_id)
    except Exception:
        receipt_path.unlink(missing_ok=True)
        raise
    # Telegram may redeliver an already-processed update after a restart. Keep the
    # original draft's receipt and discard the redundant copy made for this replay.
    stored = STORE.get(draft_id)
    if stored and stored["payload"].get("receipt_attachment_path") != str(receipt_path):
        receipt_path.unlink(missing_ok=True)
    cleanup_receipt_files()
    show_fuel_draft(draft_id, chat_id, message.get("message_id"))


# Parse a dashboard photo, filling a pending fuel draft or creating mileage draft.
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
    if isinstance(message.get("message_thread_id"), int):
        payload["telegram_thread_id"] = message["message_thread_id"]
    attach_vehicle_options(payload)
    draft_id = STORE.create(draft_id, chat_id, sender_id, "odometer", payload, update_id)
    show_odometer_draft(draft_id, chat_id, message.get("message_id"))


# Apply recognized manual corrections to the sender's latest pending fuel draft.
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
    # User corrections replace OCR provenance and clear any ambiguity note for that field.
    evidence = payload.setdefault("evidence", {})
    for key in changes:
        evidence[key] = "Manual correction"
    notes = payload.get("ocr_notes", {})
    for key in changes:
        notes.pop(key, None)
    if not notes:
        payload.pop("ocr_notes", None)
    if "date" in changes:
        payload.pop("date_source", None)
    STORE.update_payload(draft["id"], payload)
    show_fuel_draft(draft["id"], message["chat"]["id"], message.get("message_id"))
    return True


# Build a LubeLogger client from its required URL and API key settings.
def lube_api() -> LubeLoggerClient:
    base_url = required_env("LUBELOGGER_BASE_URL")
    api_key = required_env("LUBELOGGER_API_KEY")
    return LubeLoggerClient(base_url, api_key)


# Create a readable vehicle name using whichever API fields are available.
def vehicle_name(vehicle: dict[str, Any]) -> str:
    year = vehicle.get("year", "")
    make = vehicle.get("make", "")
    model = vehicle.get("model", "")
    name = " ".join(str(value) for value in (year, make, model) if value)
    if not name:
        name = str(vehicle.get("name", vehicle.get("vehicleName", "Vehicle")))
    return name


# Include the numeric LubeLogger ID in the vehicle list used during setup.
def vehicle_label(vehicle: dict[str, Any]) -> str:
    identifier = vehicle.get("id", vehicle.get("vehicleId", "?"))
    return f"{identifier}: {vehicle_name(vehicle)}"


def history_keyboard(options: list[dict[str, Any]]) -> dict[str, Any]:
    rows = [[{"text": str(option["label"])[:48], "callback_data": f"history-{int(option['id'])}"}] for option in options]
    return {"inline_keyboard": rows}


def _record_value(record: dict[str, Any], *names: str) -> Any:
    for name in names:
        if record.get(name) is not None:
            return record[name]
    return None


def fuel_history_text(vehicle: dict[str, Any], records: list[dict[str, Any]]) -> str:
    """Create a plain-language lifetime summary and a compact recent log."""
    def number(record: dict[str, Any], *names: str) -> float | None:
        raw = _record_value(record, *names)
        try:
            return float(str(raw).replace(",", "")) if raw not in (None, "") else None
        except (TypeError, ValueError):
            return None

    ordered = sorted(records, key=lambda item: str(_record_value(item, "date", "Date") or ""), reverse=True)
    gallons = [value for row in records if (value := number(row, "fuelConsumed", "FuelConsumed")) is not None and value > 0]
    costs = [value for row in records if (value := number(row, "cost", "Cost")) is not None and value >= 0]
    economy = [value for row in records if (value := number(row, "fuelEconomy", "FuelEconomy")) is not None and value > 0]
    priced_volume = [
        (volume, cost)
        for row in records
        if (volume := number(row, "fuelConsumed", "FuelConsumed")) is not None and volume > 0
        if (cost := number(row, "cost", "Cost")) is not None and cost >= 0
    ]
    total_gallons = sum(gallons)
    total_cost = sum(costs)
    lines = [f"⛽ Fuel history — {vehicle_name(vehicle)}", "Lifetime at a glance:", f"• {len(records)} fill-ups recorded"]
    if gallons:
        lines.append(f"• {total_gallons:,.1f} gallons recorded")
    if costs:
        lines.append(f"• ${total_cost:,.2f} spent on recorded fill-ups")
    paired_gallons = sum(volume for volume, _ in priced_volume)
    if paired_gallons > 0:
        lines.append(f"• ${sum(cost for _, cost in priced_volume) / paired_gallons:.2f} average per gallon")
    if economy:
        lines.append(f"• {sum(economy) / len(economy):.1f} MPG average ({len(economy)} records with MPG)")
    else:
        lines.append("• MPG average is not available in the saved fuel records yet")
    lines.extend(["", "Recent fill-ups:"])
    if not ordered:
        lines.append("No fuel-ups have been recorded for this car yet.")
    else:
        for row in ordered[:8]:
            date = str(_record_value(row, "date", "Date") or "Date not listed")[:10]
            odo = number(row, "odometer", "Odometer")
            amount = number(row, "fuelConsumed", "FuelConsumed")
            cost = number(row, "cost", "Cost")
            details = [date]
            if odo is not None:
                details.append(f"{odo:,.0f} mi")
            if amount is not None:
                details.append(f"{amount:.2f} gal")
            if cost is not None:
                details.append(f"${cost:.2f}")
            note = _record_value(row, "notes", "Notes", "description", "Description")
            if note:
                details.append(str(note)[:35])
            lines.append("• " + " · ".join(details))
        if len(ordered) > 8:
            lines.append(f"Showing the latest 8 of {len(ordered)} fill-ups.")
    lines.extend(["", "Stats use the fuel records currently saved in LubeLogger."])
    return "\n".join(lines)


def show_fuel_history(chat_id: int, vehicle_id: int) -> None:
    client = lube_api()
    vehicles = client.vehicles()
    vehicle = next((item for item in vehicles if int(item.get("id", item.get("vehicleId", 0)) or 0) == vehicle_id), None)
    if vehicle is None:
        send_message(chat_id, "I couldn't find that car in LubeLogger. Try /history again.")
        return
    send_message(chat_id, fuel_history_text(vehicle, client.fuel_records(vehicle_id)))


# Validate a confirmation action and safely write or cancel its stored draft.
def process_callback(query: dict[str, Any]) -> None:
    global ACTIVE_THREAD_ID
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
    thread_value = message.get("message_thread_id")
    ACTIVE_THREAD_ID = thread_value if isinstance(thread_value, int) else None
    history_match = re.fullmatch(r"history-(\d+)", str(query.get("data", "")))
    if history_match:
        answer_callback(query_id, "Loading fuel history…")
        try:
            show_fuel_history(chat_id, int(history_match.group(1)))
        except (RuntimeError, ValueError, TypeError) as exc:
            LOG.warning("LubeLogger fuel history lookup failed: %s", exc)
            send_message(chat_id, "I couldn't load this car's fuel history. Please try again in a little while.")
        return
    # Callback data is action:draft-id; vehicle picker actions include an ID in the action.
    parts = data.split(":")
    if len(parts) != 2:
        answer_callback(query_id, "Invalid confirmation")
        return
    action, draft_id = parts
    draft = STORE.get(draft_id)
    if not draft or draft["status"] != "pending":
        answer_callback(query_id, "Draft expired or already handled")
        return
    if draft["chat_id"] != chat_id or draft["sender_id"] != sender_id:
        answer_callback(query_id, "This draft belongs to another user")
        return
    if ACTIVE_THREAD_ID is None:
        stored_thread = draft["payload"].get("telegram_thread_id")
        ACTIVE_THREAD_ID = stored_thread if isinstance(stored_thread, int) else None
    vehicle_match = re.fullmatch(r"vehicle-(\d+)", action)
    if vehicle_match:
        vehicle_id = int(vehicle_match.group(1))
        option = next((item for item in draft["payload"].get("vehicle_options", []) if int(item["id"]) == vehicle_id), None)
        if option is None:
            answer_callback(query_id, "That vehicle is not available for this draft")
            return
        payload = draft["payload"]
        payload["vehicle_id"] = vehicle_id
        payload["vehicle_label"] = option["label"]
        STORE.update_payload(draft_id, payload)
        answer_callback(query_id, "Vehicle selected")
        if draft["kind"] == "fuel":
            show_fuel_draft(draft_id, chat_id)
        else:
            show_odometer_draft(draft_id, chat_id)
        return
    if action not in {"full", "partial", "odo", "cancel"}:
        answer_callback(query_id, "Invalid confirmation")
        return
    if action == "cancel":
        STORE.cancel(draft_id, sender_id, chat_id)
        cleanup_receipt_files()
        answer_callback(query_id, "Cancelled")
        send_message(chat_id, "Draft cancelled.")
        return
    try:
        client = lube_api()
        configured_vehicle_id = draft["payload"].get("vehicle_id") or os.getenv("LUBELOGGER_VEHICLE_ID", "").strip()
        vehicle_id = int(configured_vehicle_id)
        if vehicle_id <= 0:
            raise ValueError("Vehicle must be selected")
    except (RuntimeError, ValueError):
        answer_callback(query_id, "LubeLogger is not configured")
        send_message(chat_id, "Not saved: select a vehicle and check the LubeLogger URL and API key in the stack settings.")
        return
    receipt_path = draft["payload"].get("receipt_attachment_path")
    if draft["kind"] == "fuel" and receipt_path:
        try:
            allowed_extensions = client.allowed_attachment_extensions()
        except RuntimeError:
            answer_callback(query_id, "LubeLogger unavailable")
            send_message(chat_id, "Not saved: I couldn't check LubeLogger's attachment settings. The draft is still open; try again later.")
            return
        if "*" not in allowed_extensions and ".jpg" not in allowed_extensions:
            answer_callback(query_id, "JPEG attachments are disabled")
            send_message(chat_id, "Not saved: LubeLogger does not allow .jpg attachments. Enable .jpg in its allowed file extensions, then confirm this draft again.")
            return
    claimed = STORE.claim(draft_id, sender_id, chat_id)
    if not claimed:
        answer_callback(query_id, "Draft expired or already handled")
        return
    try:
        if claimed["kind"] == "fuel":
            payload = claimed["payload"]
            receipt_path = payload.get("receipt_attachment_path")
            files: list[dict[str, str]] = []
            if receipt_path:
                # Upload first; the returned file reference is then attached in the
                # same gas-record request so the saved record owns the receipt.
                files.append(client.upload_attachment(receipt_path, "fuel-receipt.jpg"))
            result = client.add_fuel(vehicle_id, payload, action == "full", files)
            success = isinstance(result, dict) and (result.get("success") is True or result.get("status") is True or "Gas Record Added" in str(result))
            # Successful HTTP response is still checked for an explicit failure payload.
            if isinstance(result, dict) and result.get("status") is False:
                raise RuntimeError("LubeLogger declined the fuel record")
            STORE.finish(draft_id, "complete" if success else "uncertain")
            if success:
                cleanup_receipt_files()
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


# Route an incoming Telegram message to commands, corrections, or photo intake.
def handle_message(message: dict[str, Any], update_id: int) -> None:
    global ACTIVE_THREAD_ID
    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")
    if not isinstance(chat_id, int):
        return
    thread_value = message.get("message_thread_id")
    ACTIVE_THREAD_ID = thread_value if isinstance(thread_value, int) else None
    text = (message.get("text") or "").strip()
    command = telegram_command(text)
    if ALLOWED_THREAD_ID:
        if str(thread_value or "") != ALLOWED_THREAD_ID:
            LOG.info("Ignoring Telegram message outside the configured forum topic")
            return
    elif command != "id":
        LOG.info("Ignoring Telegram message until the bot's forum topic is configured")
        return
    # /id intentionally bypasses the allowlist so setup can discover the intended chat/user IDs.
    if command == "id":
        if ALLOWED_CHAT and str(chat_id) != ALLOWED_CHAT:
            LOG.info("Ignoring /id outside the configured group")
            return
        sender_id = message.get("from", {}).get("id", "unknown")
        topic_id = thread_value if isinstance(thread_value, int) else "not in a forum topic"
        send_message(chat_id, f"Setup IDs — chat ID: {chat_id}; your user ID: {sender_id}; topic ID: {topic_id}. Set TELEGRAM_ALLOWED_THREAD_ID to the topic ID where this command was sent.", message_id)
        return
    denial = message_denial_reason(message)
    if denial:
        LOG.info("Ignoring Telegram message: %s", denial)
        # Give a useful response only inside the configured group; other chats stay silent.
        if str(message.get("chat", {}).get("id", "")) == ALLOWED_CHAT and denial == "sender is not on the user allowlist":
            send_message(chat_id, "Your Telegram user ID isn't allowed yet. Ask the bot owner to add it to TELEGRAM_ALLOWED_USER_IDS.", message_id)
        return
    if command in {"start", "help"}:
        send_message(
            chat_id,
            "Send a gas-receipt photo (in a group, tag this bot in the caption or reply to one of its messages). "
            "Include mileage as odo 82155 in the caption or a reply. Caption a dashboard photo with odo. "
            "The draft shows receipt text behind detected values. To edit, reply with lines such as Fuel: 12.4 gallons, Total: $45.39, "
            "Odometer: 82,155, Date: Dec 16, 2026, Station: Shell. Choose the vehicle and tank status, then confirm to save. "
            "Use /history to see a car's fuel history and lifetime stats, /status to check settings, or /vehicles to list cars.",
            message_id,
        )
        return
    if command == "status":
        base_configured = bool(os.getenv("LUBELOGGER_BASE_URL", "").strip())
        key_configured = bool(os.getenv("LUBELOGGER_API_KEY", "").strip())
        vehicle_configured = bool(os.getenv("LUBELOGGER_VEHICLE_ID", "").strip())
        send_message(
            chat_id,
            "FuelScribe status: access allowed. "
            f"topic lock: {'set' if ALLOWED_THREAD_ID else 'not set'}; "
            f"LubeLogger URL: {'set' if base_configured else 'missing'}; "
            f"API key: {'set' if key_configured else 'missing'}; "
            f"default vehicle ID: {'set' if vehicle_configured else 'not needed when vehicle selection is available'}.",
            message_id,
        )
        return
    if command == "vehicles":
        try:
            vehicles = lube_api().vehicles()
            summary = "\n".join(vehicle_label(vehicle) for vehicle in vehicles)
            send_message(chat_id, "LubeLogger vehicles (ID: name):\n" + (summary or "No vehicles returned.") + "\nThe bot selects the only vehicle automatically or asks you to choose when there are several.", message_id)
        except (RuntimeError, ValueError) as exc:
            LOG.warning("LubeLogger vehicle lookup failed: %s", exc)
            send_message(chat_id, "I couldn't read LubeLogger vehicles. Check its base URL and API key in the stack settings.", message_id)
        return
    if command == "history":
        try:
            client = lube_api()
            vehicles = client.vehicles()
            options = []
            for vehicle in vehicles:
                raw_id = vehicle.get("id", vehicle.get("vehicleId"))
                try:
                    vehicle_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if vehicle_id > 0:
                    options.append({"id": vehicle_id, "label": vehicle_name(vehicle)})
            if not options:
                send_message(chat_id, "I couldn't find any cars in LubeLogger. Use /status to check the connection.", message_id)
            elif len(options) == 1:
                send_message(chat_id, fuel_history_text(options[0], client.fuel_records(options[0]["id"])), message_id)
            else:
                send_message(chat_id, "Which car's fuel history would you like to see?", message_id, history_keyboard(options))
        except (RuntimeError, ValueError, TypeError) as exc:
            LOG.warning("LubeLogger fuel history lookup failed: %s", exc)
            send_message(chat_id, "I couldn't load fuel history. Please check the LubeLogger connection and try again.", message_id)
        return
    if command is not None or text.startswith("/"):
        send_message(chat_id, "Use `/help` for supported receipt and mileage formats.", message_id)
        return
    if text and merge_text_into_draft(message, text):
        return

    photos = message.get("photo")
    if not isinstance(photos, list):
        if text:
            send_message(chat_id, "Send a receipt photo, or reply to a pending draft with corrections. Use `/help` for examples.", message_id)
        return
    # Always clean up the temporary image, including when OCR or parsing fails.
    image_path: Path | None = None
    try:
        image_path = download_photo(photos)
        image_text = run_ocr(image_path)
        caption = message.get("caption", "")
        if is_odometer_photo(caption):
            create_odometer_draft(message, image_text, update_id)
        else:
            create_fuel_draft(message, image_text, update_id, image_path)
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
        LOG.warning("Photo processing failed")
        send_message(chat_id, "I couldn't process that photo. Try a clear JPG/PNG under 10 MB.", message_id)
    finally:
        if image_path is not None:
            try:
                image_path.unlink(missing_ok=True)
            except OSError:
                LOG.warning("Temporary photo cleanup failed")


# Load configuration, verify dependencies, and continuously poll Telegram updates.
def main() -> None:
    global TOKEN, BOT_USERNAME, STORE, ALLOWED_CHAT, ALLOWED_USERS, ALLOWED_THREAD_ID, OCR_LANGUAGE
    TOKEN = required_env("TELEGRAM_BOT_TOKEN")
    ALLOWED_CHAT = os.getenv("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
    ALLOWED_THREAD_ID = os.getenv("TELEGRAM_ALLOWED_THREAD_ID", "").strip()
    raw_users = os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").strip()
    ALLOWED_USERS = {int(item.strip()) for item in raw_users.split(",") if item.strip()}
    OCR_LANGUAGE = os.getenv("OCR_LANGUAGE", "eng").strip() or "eng"
    os.environ.setdefault("TZ", "America/New_York")
    if hasattr(time, "tzset"):
        time.tzset()
    poll_timeout = max(1, min(50, int(os.getenv("POLL_TIMEOUT_SECONDS", "25"))))
    STORE = DraftStore(os.getenv("DRAFT_DB_PATH", "/data/fuelscribe.sqlite3"))
    cleanup_receipt_files()

    subprocess.run(["tesseract", "--version"], check=True, capture_output=True, timeout=10)
    identity = api_request("getMe")
    BOT_USERNAME = str(identity.get("username", "")) if isinstance(identity, dict) else ""
    if not BOT_USERNAME:
        raise RuntimeError("Telegram getMe did not return the bot username")
    if ALLOWED_CHAT and ALLOWED_USERS and ALLOWED_THREAD_ID:
        LOG.info("FuelScribe started; Telegram chat and user allowlist values loaded")
    else:
        LOG.warning("Setup mode: only /id will be answered until chat, sender, and forum topic IDs are configured")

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
            LOG.warning("Telegram polling or reply failed: %s; retrying shortly", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
