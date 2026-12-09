"""Importes: siempre en céntimos (int). Conversión y formato para mostrar."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

SYMBOLS = {"DOP": "RD$", "USD": "US$", "EUR": "€", "MXN": "MX$", "COP": "COL$"}


def to_cents(value: str | int | float | Decimal) -> int:
    """'3,500.50' | 3500.5 | Decimal('3500.50') → 350050. Lanza ValueError si no es válido."""
    if isinstance(value, str):
        value = value.strip().replace(" ", "").replace(",", "")
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"Importe no válido: {value!r}") from exc
    if not amount.is_finite():
        raise ValueError(f"Importe no válido: {value!r}")
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def format_money(cents: int | None, currency: str = "DOP") -> str:
    """350050 → 'RD$ 3,500.50'."""
    cents = cents or 0
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    symbol = SYMBOLS.get(currency, currency)
    return f"{sign}{symbol} {whole:,}.{frac:02d}"


def format_money_short(cents: int | None, currency: str = "DOP") -> str:
    """Versión compacta para tarjetas: 1234567800 → 'RD$ 12.3 M'."""
    cents = cents or 0
    value = abs(cents) / 100
    sign = "-" if cents < 0 else ""
    symbol = SYMBOLS.get(currency, currency)
    if value >= 1_000_000:
        return f"{sign}{symbol} {value / 1_000_000:.1f} M"
    if value >= 10_000:
        return f"{sign}{symbol} {value / 1_000:.1f} K"
    return format_money(cents, currency)
