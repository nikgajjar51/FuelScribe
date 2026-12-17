"""Conservative local receipt OCR parsing and the narrow LubeLogger API client."""

from __future__ import annotations

import json
import mimetypes
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any


# Require a unit next to the number so pump prices and unrelated amounts are not gallons.
_GALLON_AMOUNT_PATTERN = re.compile(
    r"(?<![\d.])(\d{1,2}(?:[.,]\d{1,3})?)\s*(?:gallons?|gals?|gal)\b",
    re.IGNORECASE,
)
# Accept common US, ISO, and written dates; validation happens in _date_from_text.
_RECEIPT_DATE_PATTERN = re.compile(
    r"\b(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|"
    r"[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})\b"
)


def _normalize_money(value: str) -> str | None:
    normalized = re.sub(r"[^\d.,]", "", value)
    if "," in normalized and "." in normalized:
        # Treat comma as a thousands separator when both punctuation marks appear.
        normalized = normalized.replace(",", "")
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+", normalized):
        # A comma followed by groups of three digits is also thousands grouping.
        normalized = normalized.replace(",", "")
    else:
        # Otherwise treat comma as a decimal mark for receipts using that locale.
        normalized = normalized.replace(",", ".")
    try:
        amount = Decimal(normalized)
    except InvalidOperation:
        return None
    if amount <= 0 or amount > Decimal("10000"):
        return None
    return format(amount.quantize(Decimal("0.01")), "f")


def _date_from_text(text: str) -> str | None:
    patterns = (
        (r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})\b", ("%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y")),
        (r"\b(\d{4}-\d{2}-\d{2})\b", ("%Y-%m-%d",)),
        (r"\b([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})\b", ("%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y")),
    )
    for regex, formats in patterns:
        match = re.search(regex, text)
        if match:
            for fmt in formats:
                try:
                    return datetime.strptime(match.group(1), fmt).date().isoformat()
                except ValueError:
                    continue
    return None


def parse_manual_values(caption: str) -> dict[str, str]:
    values: dict[str, str] = {}
    aliases = {
        "gallons": "gallons", "gal": "gallons", "fuel": "gallons",
        "total": "total", "cost": "total", "amount": "total",
        "odo": "odometer", "odometer": "odometer", "mileage": "odometer",
        "date": "date", "station": "station", "merchant": "station",
        "partial": "tank", "tank": "tank", "full": "tank",
    }
    # Stop at the next labeled field or line break, while preserving commas inside
    # currency amounts and written dates such as "Dec 16, 2026".
    field_pattern = re.compile(
        r"\b([a-z]+)\s*[:=]\s*(.*?)(?=(?:[,;]\s*|\s+)[a-z]+\s*[:=]|\n|$)",
        re.IGNORECASE,
    )
    for match in field_pattern.finditer(caption):
        key = aliases.get(match.group(1).lower())
        raw = match.group(2).strip()
        if key == "gallons":
            try:
                number = re.sub(r"\s*(?:gallons?|gals?|gal)\s*$", "", raw.lower()).strip()
                amount = Decimal(number.replace(",", "."))
                if Decimal("0") < amount <= Decimal("100"):
                    values[key] = format(amount.normalize(), "f")
            except InvalidOperation:
                pass
        elif key == "total":
            normalized = _normalize_money(re.sub(r"[^\d.,]", "", raw))
            if normalized:
                values[key] = normalized
        elif key == "odometer":
            digits = re.sub(r"\D", "", raw)
            if digits and 100 <= int(digits) <= 9999999:
                values[key] = digits
        elif key == "date":
            values[key] = _date_from_text(raw) or (raw if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) else "")
        elif key == "station":
            values[key] = raw[:80]
        elif key == "tank":
            lowered = (match.group(1) + " " + raw).lower()
            if "partial" in lowered:
                values[key] = "partial"
            elif "full" in lowered:
                values[key] = "full"
    # Convenient plain caption forms: "odo 82416", "full tank", or "partial".
    odo = re.search(r"\b(?:odo|odometer|mileage)\s+([\d,]{3,8})\b", caption, re.IGNORECASE)
    if odo and "odometer" not in values:
        values["odometer"] = odo.group(1).replace(",", "")
    if re.search(r"\bpartial\b", caption, re.IGNORECASE):
        values["tank"] = "partial"
    elif re.search(r"\bfull(?:\s+tank)?\b", caption, re.IGNORECASE):
        values["tank"] = "full"
    return values


def parse_receipt(ocr_text: str, caption: str) -> dict[str, Any]:
    """Extract supported fields and retain the OCR lines used to support them.

    Conflicting gallon, total, or date candidates are left unset and reported in
    ``ocr_notes`` so the Telegram draft asks the sender instead of guessing.
    """
    values: dict[str, Any] = parse_manual_values(caption)
    # Caption values are explicit user input; OCR-derived values get their own
    # receipt-line evidence below so the draft can distinguish the two sources.
    evidence = {key: "Telegram caption" for key in values}
    ocr_notes: dict[str, str] = {}
    lines = [line.strip() for line in ocr_text.splitlines() if line.strip()]

    if "station" not in values:
        # Merchant logos rarely have a text label. Treat an early header line as
        # a candidate only, and expose the exact text with a "verify" label.
        station = next(
            (
                line for line in lines[:5]
                if len(line) >= 3
                and re.search(r"[A-Za-z]{3}", line)
                and not re.search(
                    r"\b(receipt|thank you|welcome|pump|cashier|register)\b",
                    line,
                    re.IGNORECASE,
                )
            ),
            None,
        )
        if station:
            values["station"] = station[:80]
            evidence["station"] = station[:120]

    if "gallons" not in values:
        gallon_candidates: dict[str, str] = {}
        for line in lines:
            for match in _GALLON_AMOUNT_PATTERN.finditer(line):
                try:
                    amount = Decimal(match.group(1).replace(",", "."))
                except InvalidOperation:
                    continue
                if Decimal("0") < amount <= Decimal("100"):
                    normalized = format(amount.normalize(), "f")
                    gallon_candidates.setdefault(normalized, line[:120])
        # Equal readings repeated on a receipt collapse to one candidate; distinct
        # readings stay unresolved because they may be line-item and total gallons.
        if len(gallon_candidates) == 1:
            values["gallons"], evidence["gallons"] = next(iter(gallon_candidates.items()))
        elif len(gallon_candidates) > 1:
            ocr_notes["gallons"] = (
                "More than one gallon amount appears on the receipt: "
                + ", ".join(gallon_candidates)
            )

    if "total" not in values:
        total_candidates: list[tuple[int, str, str]] = []
        # Prefer explicit payable totals over a generic "total" or "amount" label.
        total_labels = (
            (0, re.compile(r"\b(?:grand\s+total|amount\s+due|total\s+due)\b", re.IGNORECASE)),
            (1, re.compile(r"\b(?:sale\s+total|purchase\s+total|total)\b", re.IGNORECASE)),
            (2, re.compile(r"\bamount\b", re.IGNORECASE)),
        )
        amount_pattern = re.compile(r"(?<![\d.])\$?\s*(\d{1,4}(?:,\d{3})*(?:[.,]\d{2})?)(?!\d)")
        for line in lines:
            for priority, label_pattern in total_labels:
                label = label_pattern.search(line)
                if not label or re.search(r"\b(?:subtotal|per\s+gallon|tax)\b", line, re.IGNORECASE):
                    continue
                match = amount_pattern.search(line[label.end():]) or amount_pattern.search(line[:label.start()])
                if match:
                    normalized = _normalize_money(match.group(1))
                    if normalized:
                        total_candidates.append((priority, normalized, line[:120]))
                break
        if total_candidates:
            # Only compare candidates at the strongest label priority. If those
            # disagree, leave the amount blank rather than selecting by position.
            best_priority = min(item[0] for item in total_candidates)
            best = [item for item in total_candidates if item[0] == best_priority]
            distinct_totals = {item[1] for item in best}
            if len(distinct_totals) == 1:
                _, amount, source = best[0]
                values["total"] = amount
                evidence["total"] = source
            else:
                ocr_notes["total"] = (
                    "Several different totals appear on the receipt: "
                    + ", ".join(sorted(distinct_totals))
                )

    if "date" not in values:
        date_candidates: dict[str, str] = {}
        for line in lines:
            for match in _RECEIPT_DATE_PATTERN.finditer(line):
                normalized = _date_from_text(match.group(0))
                if normalized:
                    date_candidates.setdefault(normalized, line[:120])
        # A receipt may contain several dates. Do not guess which one is the sale
        # date; an unresolved date must be supplied before a fuel record can save.
        if len(date_candidates) == 1:
            values["date"], evidence["date"] = next(iter(date_candidates.items()))
        elif len(date_candidates) > 1:
            ocr_notes["date"] = "Several dates appear on the receipt: " + ", ".join(date_candidates)

    # Mileage and full/partial status are not reliably printed on gas receipts.
    # Leave them for user input rather than infer them from unrelated numbers.
    values.setdefault("odometer", None)
    values.setdefault("tank", None)
    values["evidence"] = evidence
    if ocr_notes:
        values["ocr_notes"] = ocr_notes
    return values


def parse_odometer_photo(ocr_text: str) -> list[str]:
    candidates = re.findall(r"(?<!\d)(\d[\d,]{2,7})(?!\d)", ocr_text)
    normalized = list(dict.fromkeys(value.replace(",", "") for value in candidates))
    return [value for value in normalized if 100 <= int(value) <= 9999999][:5]


class LubeLoggerClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 15):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path,
            data=body,
            headers={"x-api-key": self.api_key, "Content-Type": "application/json", "culture-invariant": ""},
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError) as exc:
            # Do not surface headers or the API key to Telegram or logs.
            raise RuntimeError("Could not connect to LubeLogger") from exc
        try:
            result = json.loads(raw)
        except json.JSONDecodeError:
            result = raw.strip()
        return result

    def vehicles(self) -> list[dict[str, Any]]:
        result = self.request("GET", "/api/vehicles")
        if isinstance(result, dict):
            result = result.get("data", result.get("vehicles"))
        if not isinstance(result, list):
            raise RuntimeError("LubeLogger returned an unexpected vehicle list")
        return [vehicle for vehicle in result if isinstance(vehicle, dict)]

    def fuel_records(self, vehicle_id: int) -> list[dict[str, Any]]:
        """Return the fuel log for one vehicle (LubeLogger's GET records endpoint)."""
        query = urllib.parse.urlencode({"vehicleId": vehicle_id})
        result = self.request("GET", f"/api/vehicle/gasrecords?{query}")
        if isinstance(result, dict):
            result = result.get("data", result.get("records", result.get("gasRecords")))
        if not isinstance(result, list):
            raise RuntimeError("LubeLogger returned an unexpected fuel history")
        return [record for record in result if isinstance(record, dict)]

    def allowed_attachment_extensions(self) -> set[str]:
        """Read LubeLogger's configured extension allowlist before uploading a receipt."""
        result = self.request("GET", "/api/info")
        if not isinstance(result, dict):
            raise RuntimeError("LubeLogger returned unexpected attachment settings")
        raw = result.get("allowedAttachmentExtensions", result.get("AllowedAttachmentExtensions", []))
        if not isinstance(raw, list):
            raise RuntimeError("LubeLogger returned unexpected attachment settings")
        extensions = {str(extension).strip().lower() for extension in raw if str(extension).strip()}
        # LubeLogger reports an empty list when its configured allowlist is "*";
        # its upload endpoint treats that as unrestricted as well.
        return extensions or {"*"}

    def upload_attachment(self, path: str, filename: str) -> dict[str, str]:
        """Upload one receipt and return the attachment reference for a record."""
        from pathlib import Path
        import uuid

        file_path = Path(path)
        extension = file_path.suffix.lower()
        allowed = self.allowed_attachment_extensions()
        if "*" not in allowed and extension not in allowed:
            raise RuntimeError(f"LubeLogger does not allow {extension or 'this file type'} attachments")

        boundary = "FuelScribe" + uuid.uuid4().hex
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        escaped_name = filename.replace('"', "_").replace("\r", "_").replace("\n", "_")
        with file_path.open("rb") as source:
            contents = source.read()
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="documents"; filename="{escaped_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8") + contents + f"\r\n--{boundary}--\r\n".encode("ascii")
        request = urllib.request.Request(
            self.base_url + "/api/documents/upload",
            data=body,
            headers={"x-api-key": self.api_key, "Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError) as exc:
            raise RuntimeError("Could not upload the receipt to LubeLogger") from exc
        try:
            uploaded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("LubeLogger returned an unexpected attachment response") from exc
        if not isinstance(uploaded, list) or len(uploaded) != 1 or not isinstance(uploaded[0], dict):
            raise RuntimeError("LubeLogger returned an unexpected attachment response")
        item = uploaded[0]
        location = item.get("location", item.get("Location"))
        name = item.get("name", item.get("Name"))
        if not isinstance(location, str) or not isinstance(name, str):
            raise RuntimeError("LubeLogger returned an incomplete attachment reference")
        return {"location": location, "name": name}

    def add_fuel(self, vehicle_id: int, values: dict[str, Any], is_full: bool, files: list[dict[str, str]] | None = None) -> Any:
        odometer = values.get("odometer")
        gallons = values.get("gallons")
        total = values.get("total")
        fuel_date = values.get("date")
        if not all((odometer, gallons, total, fuel_date)):
            raise ValueError("Date, odometer, gallons, and total are required")
        payload = {
            "date": fuel_date,
            "odometer": int(odometer),
            "fuelConsumed": float(gallons),
            "cost": float(total),
            "isFillToFull": is_full,
            "missedFuelUp": False,
            "notes": values.get("station", ""),
            "extraFields": [],
            "files": files or [],
            "tags": "",
        }
        query = urllib.parse.urlencode({"vehicleId": vehicle_id})
        return self.request("POST", f"/api/vehicle/gasrecords/add?{query}", payload)

    def add_odometer(self, vehicle_id: int, mileage: int, fuel_date: str) -> Any:
        payload = {"date": fuel_date, "odometer": mileage, "initialOdometer": "", "notes": "Added from Telegram", "extraFields": [], "files": [], "tags": ""}
        query = urllib.parse.urlencode({"vehicleId": vehicle_id})
        return self.request("POST", f"/api/vehicle/odometerrecords/add?{query}", payload)
