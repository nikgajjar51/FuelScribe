"""Mutable runtime settings initialized once by app.main()."""
import logging, os
from draft_store import DraftStore
logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO").upper(),format="%(asctime)s %(levelname)s %(message)s")
LOG=logging.getLogger("fuelscribe")
API_ROOT="https://api.telegram.org/bot{}"
FILE_ROOT="https://api.telegram.org/file/bot{}"
MAX_DOWNLOAD_BYTES=10*1024*1024
TOKEN=""; BOT_USERNAME=""
STORE: DraftStore
ALLOWED_CHAT=""; ALLOWED_USERS:set[int]=set(); ALLOWED_THREAD_ID=""
# Polling is sequential, so Telegram replies stay in their originating topic.
ACTIVE_THREAD_ID:int|None=None
OCR_LANGUAGE="eng"
