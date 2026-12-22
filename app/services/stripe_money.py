"""Conversión de importes entre unidades de negocio y unidades mínimas de Stripe.

Stripe expresa los importes en la unidad mínima de cada moneda: las monedas con
decimales (USD, EUR) se multiplican por 100, pero las monedas cero-decimal
(guaraní PYG, yen JPY, won KRW, etc.) se envían tal cual. Multiplicar o dividir
siempre por 100 cobra 100 veces más de lo debido en PYG.
"""
from __future__ import annotations

from typing import Optional

# Lista oficial de monedas cero-decimal de Stripe (https://docs.stripe.com/currencies#zero-decimal).
ZERO_DECIMAL_CURRENCIES = frozenset({
    "bif", "clp", "djf", "gnf", "jpy", "kmf", "krw", "mga", "pyg",
    "rwf", "ugx", "vnd", "vuv", "xaf", "xof", "xpf",
})


def is_zero_decimal(currency: Optional[str]) -> bool:
    """`True` si la moneda no usa decimales en las unidades mínimas de Stripe."""
    return (currency or "").lower() in ZERO_DECIMAL_CURRENCIES


def to_stripe_amount(amount, currency: Optional[str]) -> int:
    """Convierte un importe de negocio (p. ej. 2.275.000 PYG) a unidades mínimas de Stripe."""
    if amount is None:
        return 0
    value = float(amount)
    return int(round(value)) if is_zero_decimal(currency) else int(round(value * 100))


def from_stripe_amount(amount, currency: Optional[str]) -> float:
    """Convierte un importe de Stripe a unidades de negocio (p. ej. 2275000 PYG -> 2275000.0)."""
    if amount is None:
        return 0.0
    value = float(amount)
    return value if is_zero_decimal(currency) else value / 100.0
