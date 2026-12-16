"""Conservative local receipt OCR parsing and the narrow LubeLogger API client."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any


def _normalize_money(value: str) -> str | None:
    normalized = re.sub(r"[^\d.,]", "", value)
    if "," in normalized and "." in normalized:
        normalized = normalized.replace(",", "")
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+", normalized):
        normalized = normalized.replace(",", "")
    else:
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
    for match in re.finditer(r"\b([a-z]+)\s*[:=]\s*(.*?)(?=(?:[,;]\s*|\s+)[a-z]+\s*[:=]|\n|$)", caption, re.IGNORECASE):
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
    values: dict[str, Any] = parse_manual_values(caption)
    lines = [line.strip() for line in ocr_text.splitlines() if line.strip()]
    if "station" not in values:
        station = next((line for line in lines[:5] if len(line) >= 3), None)
        if station:
            values["station"] = station[:80]
    if "date" not in values:
        values["date"] = _date_from_text(ocr_text) or date.today().isoformat()
        values["date_source"] = "today" if not _date_from_text(ocr_text) else "receipt"

    if "gallons" not in values:
        for match in re.finditer(r"(\d{1,2}(?:[.,]\d{1,3})?)\s*(?:gal(?:lons?)?\b|gals?\b)", ocr_text, re.IGNORECASE):
            try:
                amount = Decimal(match.group(1).replace(",", "."))
                if Decimal("0") < amount <= Decimal("100"):
                    values["gallons"] = format(amount.normalize(), "f")
                    break
            except InvalidOperation:
                continue

    if "total" not in values:
        total_matches = list(re.finditer(r"(?:grand\s+)?total\s*[:$ ]{0,8}(?:\$\s*)?(\d{1,5}[.,]\d{2})", ocr_text, re.IGNORECASE))
        if total_matches:
            values["total"] = _normalize_money(total_matches[-1].group(1))

    if "odometer" not in values:
        values["odometer"] = None
    if "tank" not in values:
        values["tank"] = None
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

    def add_fuel(self, vehicle_id: int, values: dict[str, Any], is_full: bool) -> Any:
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
            "files": [],
            "tags": "",
        }
        query = urllib.parse.urlencode({"vehicleId": vehicle_id})
        return self.request("POST", f"/api/vehicle/gasrecords/add?{query}", payload)

    def add_odometer(self, vehicle_id: int, mileage: int, fuel_date: str) -> Any:
        payload = {"date": fuel_date, "odometer": mileage, "initialOdometer": "", "notes": "Added from Telegram", "extraFields": [], "files": [], "tags": ""}
        query = urllib.parse.urlencode({"vehicleId": vehicle_id})
        return self.request("POST", f"/api/vehicle/odometerrecords/add?{query}", payload)
