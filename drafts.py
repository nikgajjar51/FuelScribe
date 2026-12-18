"""Fuel and mileage draft parsing, corrections, and review messages."""
import logging, os, re, uuid
from pathlib import Path
from typing import Any
from records import LubeLoggerClient, parse_manual_values, parse_odometer_photo, parse_receipt
import config as cfg
from telegram_api import required_env, send_message

# This module is the user-editable review stage between OCR and a saved record.
# OCR parsing comes from records.py; the preview keeps source evidence visible,
# and merge_text_into_draft is the correction path for any value you want to fix.
def lube_api() -> LubeLoggerClient:
    base_url = required_env("LUBELOGGER_BASE_URL")
    api_key = required_env("LUBELOGGER_API_KEY")
    return LubeLoggerClient(base_url, api_key)


def vehicle_name(vehicle: dict[str, Any]) -> str:
    year = vehicle.get("year", "")
    make = vehicle.get("make", "")
    model = vehicle.get("model", "")
    name = " ".join(str(value) for value in (year, make, model) if value)
    if not name:
        name = str(vehicle.get("name", vehicle.get("vehicleName", "Vehicle")))
    return name


def vehicle_label(vehicle: dict[str, Any]) -> str:
    identifier = vehicle.get("id", vehicle.get("vehicleId", "?"))
    return f"{identifier}: {vehicle_name(vehicle)}"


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
    draft = cfg.STORE.get(draft_id)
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
        cfg.LOG.warning("Unable to load vehicle choices for draft: %s", exc)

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
    draft = cfg.STORE.get(draft_id)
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
        draft_id = cfg.STORE.create(requested_id, chat_id, sender_id, "fuel", values, update_id)
    except Exception:
        receipt_path.unlink(missing_ok=True)
        raise
    # Telegram may redeliver an already-processed update after a restart. Keep the
    # original draft's receipt and discard the redundant copy made for this replay.
    stored = cfg.STORE.get(draft_id)
    if stored and stored["payload"].get("receipt_attachment_path") != str(receipt_path):
        receipt_path.unlink(missing_ok=True)
    cleanup_receipt_files()
    show_fuel_draft(draft_id, chat_id, message.get("message_id"))


# Parse a dashboard photo, filling a pending fuel draft or creating mileage draft.
def create_odometer_draft(message: dict[str, Any], ocr_text: str, update_id: int) -> None:
    chat_id = message["chat"]["id"]
    sender_id = message["from"]["id"]
    candidates = parse_odometer_photo(ocr_text)
    pending_fuel = cfg.STORE.latest(sender_id, "fuel")
    if pending_fuel:
        if len(candidates) == 1:
            payload = pending_fuel["payload"]
            payload["odometer"] = candidates[0]
            cfg.STORE.update_payload(pending_fuel["id"], payload)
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
    draft_id = cfg.STORE.create(draft_id, chat_id, sender_id, "odometer", payload, update_id)
    show_odometer_draft(draft_id, chat_id, message.get("message_id"))


# Apply recognized manual corrections to the sender's latest pending fuel draft.
def merge_text_into_draft(message: dict[str, Any], text: str) -> bool:
    sender_id = message.get("from", {}).get("id")
    draft = cfg.STORE.latest(sender_id, "fuel") if isinstance(sender_id, int) else None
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
    cfg.STORE.update_payload(draft["id"], payload)
    show_fuel_draft(draft["id"], message["chat"]["id"], message.get("message_id"))
    return True

