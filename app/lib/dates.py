"""Fechas en la zona horaria del residencial y utilidades de período."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

MONTHS_ES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]
MONTHS_ES_SHORT = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def today_in(tz: str) -> date:
    return datetime.now(ZoneInfo(tz)).date()


def first_of_month(d: date) -> date:
    return d.replace(day=1)


def add_months(d: date, months: int) -> date:
    """Suma meses a una fecha que es día 1."""
    month_index = d.year * 12 + (d.month - 1) + months
    return date(month_index // 12, month_index % 12 + 1, 1)


def month_label(d: date, short: bool = False) -> str:
    names = MONTHS_ES_SHORT if short else MONTHS_ES
    return f"{names[d.month - 1]} {d.year}" if not short else f"{names[d.month - 1]} {str(d.year)[2:]}"


def format_date(d: date | datetime | None) -> str:
    if d is None:
        return "—"
    if isinstance(d, datetime):
        d = d.date()
    return f"{d.day:02d}/{d.month:02d}/{d.year}"
