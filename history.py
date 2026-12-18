"""Fuel history formatting and lookup."""
from typing import Any
from drafts import vehicle_name, lube_api
from telegram_api import send_message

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

