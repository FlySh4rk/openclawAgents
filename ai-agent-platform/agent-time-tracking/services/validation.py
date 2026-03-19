from __future__ import annotations

import datetime as dt
import re
from typing import Any

import structlog

logger = structlog.get_logger("validation")

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COMMESSA_PATTERN = re.compile(r"^[A-Za-z0-9\-_]+$")


def validate_track_hours(date: str, hours: float, commessa_id: str) -> dict[str, Any]:
    logger.info("validation_track_hours_started", date=date, hours=hours, commessa_id=commessa_id)

    date_value: str = str(date).strip()
    if not _DATE_PATTERN.match(date_value):
        return {"valid": False, "error": "❌ Data non valida: usa il formato YYYY-MM-DD"}

    try:
        entry_date: dt.date = dt.datetime.strptime(date_value, "%Y-%m-%d").date()
    except ValueError:
        return {"valid": False, "error": "❌ Data non valida: usa il formato YYYY-MM-DD"}

    today: dt.date = dt.date.today()
    if entry_date > today:
        return {"valid": False, "error": "❌ Non puoi tracciare ore nel futuro"}
    if entry_date < (today - dt.timedelta(days=30)):
        return {"valid": False, "error": "❌ Non puoi tracciare ore più vecchie di 30 giorni"}

    try:
        hours_value: float = float(hours)
    except (TypeError, ValueError):
        return {"valid": False, "error": "❌ Inserisci un numero di ore tra 0 e 16 (es: 7.5)"}
    if hours_value <= 0 or hours_value > 16:
        return {"valid": False, "error": "❌ Inserisci un numero di ore tra 0 e 16 (es: 7.5)"}

    commessa_value: str = str(commessa_id).strip()
    if not commessa_value or len(commessa_value) > 50 or not _COMMESSA_PATTERN.match(commessa_value):
        return {
            "valid": False,
            "error": "❌ ID commessa non valido: usa solo lettere, numeri, trattini e underscore",
        }

    logger.info("validation_track_hours_succeeded", commessa_id=commessa_value, date=date_value)
    return {"valid": True, "error": None}


def validate_entry(entry: dict[str, Any]) -> dict[str, Any]:
    hours_value_raw: Any = entry.get("hours", 0)
    try:
        hours_value: float = float(hours_value_raw)
    except (TypeError, ValueError):
        hours_value = -1.0
    return validate_track_hours(
        date=str(entry.get("date", "")).strip(),
        hours=hours_value,
        commessa_id=str(entry.get("project_code", "")).strip(),
    )

