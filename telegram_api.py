"""Telegram requests, access checks, and receipt file lifecycle."""
import json, logging, os, re, tempfile, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from typing import Any
from PIL import Image, ImageOps
import config as cfg

# Read a required environment setting and report a clear error when absent.
def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Required configuration is missing: {name}")
    return value


# Call Telegram's Bot API, returning its result while hiding token-bearing URLs.
def api_request(method: str, payload: dict[str, Any] | None = None) -> Any:
    url = cfg.API_ROOT.format(cfg.TOKEN) + "/" + method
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
    if cfg.ACTIVE_THREAD_ID is not None:
        payload["message_thread_id"] = cfg.ACTIVE_THREAD_ID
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
    if not cfg.ALLOWED_CHAT:
        return "chat allowlist is empty"
    if not cfg.ALLOWED_USERS:
        return "sender allowlist is empty"
    if str(chat.get("id", "")) != cfg.ALLOWED_CHAT:
        return "message came from a different chat"
    if sender.get("is_bot", False):
        return "message came from another bot"
    if not isinstance(sender.get("id"), int) or sender["id"] not in cfg.ALLOWED_USERS:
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
    if target and target.casefold() != cfg.BOT_USERNAME.casefold():
        return None
    return match.group(1).casefold()


# Apply the same chat and user allowlists to button presses.
def authorized_callback(query: dict[str, Any]) -> bool:
    message = query.get("message", {})
    sender = query.get("from", {})
    return (
        str(message.get("chat", {}).get("id", "")) == cfg.ALLOWED_CHAT
        and bool(cfg.ALLOWED_THREAD_ID)
        and str(message.get("message_thread_id", "")) == cfg.ALLOWED_THREAD_ID
        and isinstance(sender.get("id"), int)
        and sender["id"] in cfg.ALLOWED_USERS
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
    url = cfg.FILE_ROOT.format(cfg.TOKEN) + "/" + urllib.parse.quote(remote_path, safe="/")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=45) as response:
            data = response.read(cfg.MAX_DOWNLOAD_BYTES + 1)
    except urllib.error.URLError as exc:
        raise RuntimeError("Could not download the Telegram photo") from exc
    if len(data) > cfg.MAX_DOWNLOAD_BYTES:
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
    directory = Path(cfg.STORE.path).parent / "pending-receipts"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = directory / f"{draft_id}.jpg"
    with Image.open(image_path) as source:
        receipt = ImageOps.exif_transpose(source).convert("RGB")
        receipt.save(destination, format="JPEG", quality=92, optimize=True)
    try:
        destination.chmod(0o600)
    except OSError:
        cfg.LOG.debug("Could not restrict receipt file permissions on this filesystem")
    return destination


# Remove local receipt copies no longer referenced by active or uncertain drafts.
def cleanup_receipt_files() -> None:
    directory = Path(cfg.STORE.path).parent / "pending-receipts"
    if not directory.exists():
        return
    retained = cfg.STORE.receipt_paths()
    root = directory.resolve()
    for candidate in directory.glob("*.jpg"):
        try:
            resolved = candidate.resolve()
            if resolved.parent == root and str(resolved) not in retained:
                resolved.unlink(missing_ok=True)
        except OSError:
            cfg.LOG.warning("Pending receipt cleanup failed")

