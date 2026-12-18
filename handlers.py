"""Route Telegram messages and button callbacks through the app workflows."""
import logging, os, re, subprocess, time, urllib.error
from pathlib import Path
from typing import Any
import config as cfg
from telegram_api import authorized_callback, answer_callback, send_message, message_denial_reason, telegram_command, download_photo, cleanup_receipt_files
from ocr import run_ocr
from drafts import is_odometer_photo, create_odometer_draft, create_fuel_draft, merge_text_into_draft, lube_api, vehicle_label, vehicle_name, show_fuel_draft, show_odometer_draft
from history import show_fuel_history, fuel_history_text, history_keyboard

# Keep conversation routing here: command handling, draft replies, photo intake,
# and confirmation button actions. Field recognition itself stays in records.py.
# Validate a confirmation action and safely write or cancel its stored draft.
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
    thread_value = message.get("message_thread_id")
    cfg.ACTIVE_THREAD_ID = thread_value if isinstance(thread_value, int) else None
    history_match = re.fullmatch(r"history-(\d+)", str(query.get("data", "")))
    if history_match:
        answer_callback(query_id, "Loading fuel history…")
        try:
            show_fuel_history(chat_id, int(history_match.group(1)))
        except (RuntimeError, ValueError, TypeError) as exc:
            cfg.LOG.warning("LubeLogger fuel history lookup failed: %s", exc)
            send_message(chat_id, "I couldn't load this car's fuel history. Please try again in a little while.")
        return
    # Callback data is action:draft-id; vehicle picker actions include an ID in the action.
    parts = data.split(":")
    if len(parts) != 2:
        answer_callback(query_id, "Invalid confirmation")
        return
    action, draft_id = parts
    draft = cfg.STORE.get(draft_id)
    if not draft or draft["status"] != "pending":
        answer_callback(query_id, "Draft expired or already handled")
        return
    if draft["chat_id"] != chat_id or draft["sender_id"] != sender_id:
        answer_callback(query_id, "This draft belongs to another user")
        return
    if cfg.ACTIVE_THREAD_ID is None:
        stored_thread = draft["payload"].get("telegram_thread_id")
        cfg.ACTIVE_THREAD_ID = stored_thread if isinstance(stored_thread, int) else None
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
        cfg.STORE.update_payload(draft_id, payload)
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
        cfg.STORE.cancel(draft_id, sender_id, chat_id)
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
    claimed = cfg.STORE.claim(draft_id, sender_id, chat_id)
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
            cfg.STORE.finish(draft_id, "complete" if success else "uncertain")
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
            cfg.STORE.finish(draft_id, "complete" if success else "uncertain")
            if success:
                answer_callback(query_id, "Saved")
                send_message(chat_id, f"Odometer record ({mileage}) saved to LubeLogger.")
            else:
                answer_callback(query_id, "Check LubeLogger")
                send_message(chat_id, "LubeLogger replied, but I couldn't verify the result. Check the odometer log before retrying.")
    except Exception:
        # A timeout may happen after LubeLogger committed. Never automatically retry a write.
        cfg.STORE.finish(draft_id, "uncertain")
        cfg.LOG.warning("LubeLogger write result is uncertain")
        answer_callback(query_id, "Check LubeLogger")
        send_message(chat_id, "I couldn't confirm whether LubeLogger saved this record. Check the log before retrying to avoid a duplicate.")


# Route an incoming Telegram message to commands, corrections, or photo intake.
def handle_message(message: dict[str, Any], update_id: int) -> None:
    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")
    if not isinstance(chat_id, int):
        return
    thread_value = message.get("message_thread_id")
    cfg.ACTIVE_THREAD_ID = thread_value if isinstance(thread_value, int) else None
    text = (message.get("text") or "").strip()
    command = telegram_command(text)
    if cfg.ALLOWED_THREAD_ID:
        if str(thread_value or "") != cfg.ALLOWED_THREAD_ID:
            cfg.LOG.info("Ignoring Telegram message outside the configured forum topic")
            return
    elif command != "id":
        cfg.LOG.info("Ignoring Telegram message until the bot's forum topic is configured")
        return
    # /id intentionally bypasses the allowlist so setup can discover the intended chat/user IDs.
    if command == "id":
        if cfg.ALLOWED_CHAT and str(chat_id) != cfg.ALLOWED_CHAT:
            cfg.LOG.info("Ignoring /id outside the configured group")
            return
        sender_id = message.get("from", {}).get("id", "unknown")
        topic_id = thread_value if isinstance(thread_value, int) else "not in a forum topic"
        send_message(chat_id, f"Setup IDs — chat ID: {chat_id}; your user ID: {sender_id}; topic ID: {topic_id}. Set TELEGRAM_ALLOWED_THREAD_ID to the topic ID where this command was sent.", message_id)
        return
    denial = message_denial_reason(message)
    if denial:
        cfg.LOG.info("Ignoring Telegram message: %s", denial)
        # Give a useful response only inside the configured group; other chats stay silent.
        if str(message.get("chat", {}).get("id", "")) == cfg.ALLOWED_CHAT and denial == "sender is not on the user allowlist":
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
            f"topic lock: {'set' if cfg.ALLOWED_THREAD_ID else 'not set'}; "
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
            cfg.LOG.warning("LubeLogger vehicle lookup failed: %s", exc)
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
            cfg.LOG.warning("LubeLogger fuel history lookup failed: %s", exc)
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
        cfg.LOG.warning("Photo processing failed")
        send_message(chat_id, "I couldn't process that photo. Try a clear JPG/PNG under 10 MB.", message_id)
    finally:
        if image_path is not None:
            try:
                image_path.unlink(missing_ok=True)
            except OSError:
                cfg.LOG.warning("Temporary photo cleanup failed")

