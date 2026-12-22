from __future__ import annotations

"""Tests de conversión de importes Stripe (monedas cero-decimal) y helpers de snapshot."""

from app.repositories.billing_repository import _stripe_subscription_period, _stripe_ts_to_iso
from app.services.stripe_money import from_stripe_amount, is_zero_decimal, to_stripe_amount


def test_pyg_es_cero_decimal():
    assert is_zero_decimal("PYG") is True
    assert is_zero_decimal("pyg") is True
    assert is_zero_decimal("USD") is False
    assert is_zero_decimal(None) is False


def test_to_stripe_amount_pyg_no_multiplica():
    # 2.275.000 guaraníes se envían a Stripe tal cual (no x100).
    assert to_stripe_amount(2275000, "PYG") == 2275000
    assert to_stripe_amount(1200000.0, "pyg") == 1200000


def test_to_stripe_amount_usd_multiplica():
    assert to_stripe_amount(30, "USD") == 3000
    assert to_stripe_amount(19.99, "usd") == 1999


def test_from_stripe_amount_pyg_no_divide():
    assert from_stripe_amount(2275000, "PYG") == 2275000.0
    assert from_stripe_amount("2275000", "pyg") == 2275000.0


def test_from_stripe_amount_usd_divide():
    assert from_stripe_amount(3000, "USD") == 30.0
    assert from_stripe_amount(1999, "usd") == 19.99


def test_from_stripe_amount_none():
    assert from_stripe_amount(None, "PYG") == 0.0


def test_periodo_desde_items_api_reciente():
    payload = {
        "current_period_start": None,
        "current_period_end": None,
        "items": {"data": [{"current_period_start": 1797898276, "current_period_end": 1800576676}]},
    }
    start, end = _stripe_subscription_period(payload)
    assert (start, end) == (1797898276, 1800576676)


def test_periodo_nivel_superior_tiene_precedencia():
    payload = {
        "current_period_start": 100,
        "current_period_end": 200,
        "items": {"data": [{"current_period_start": 1, "current_period_end": 2}]},
    }
    assert _stripe_subscription_period(payload) == (100, 200)


def test_periodo_items_como_lista_o_ausente():
    assert _stripe_subscription_period({"items": [{"current_period_start": 5, "current_period_end": 6}]}) == (5, 6)
    assert _stripe_subscription_period({}) == (None, None)


def test_stripe_ts_a_iso():
    assert _stripe_ts_to_iso(1797898278) == "2026-12-22T00:11:18+00:00"
    assert _stripe_ts_to_iso("1797898278") == "2026-12-22T00:11:18+00:00"
    assert _stripe_ts_to_iso("2026-12-22T00:11:18+00:00") == "2026-12-22T00:11:18+00:00"
    assert _stripe_ts_to_iso(None) is None


def test_json_safe_normaliza_decimal_y_fechas_para_stripe_eventos():
    import json
    from datetime import datetime, timezone
    from decimal import Decimal

    from app.services.stripe_agent_service import _json_safe

    payload = {
        "id": "evt_1",
        "items": {"data": [{"price": {"unit_amount": 2275000, "unit_amount_decimal": Decimal("2275000")}}]},
        "ratio": Decimal("0.50"),
        "created": datetime(2026, 12, 22, 0, 16, 10, tzinfo=timezone.utc),
        "flags": [Decimal("1"), {"nested": Decimal("2.5")}],
    }
    safe = _json_safe(payload)
    encoded = json.dumps(safe)  # no debe lanzar TypeError
    assert '"unit_amount_decimal": 2275000' in encoded
    assert safe["ratio"] == 0.5 and isinstance(safe["ratio"], float)
    assert safe["flags"] == [1, {"nested": 2.5}]
    assert safe["created"].startswith("2026-12-22T00:16:10")


def test_history_event_type_usa_vocabulario_valido():
    from app.services.stripe_webhook_service import history_event_type

    # alta desde EXPIRED/None -> ACTIVATED; renovación estando activo -> RENEWED
    assert history_event_type(estado_anterior="EXPIRED", estado_nuevo="ACTIVE", plan_anterior_id=14, plan_nuevo_id=14) == "ACTIVATED"
    assert history_event_type(estado_anterior=None, estado_nuevo="ACTIVE", plan_anterior_id=None, plan_nuevo_id=14) == "ACTIVATED"
    assert history_event_type(estado_anterior="ACTIVE", estado_nuevo="ACTIVE", plan_anterior_id=14, plan_nuevo_id=14) == "RENEWED"
    assert history_event_type(estado_anterior="ACTIVE", estado_nuevo="ACTIVE", plan_anterior_id=14, plan_nuevo_id=15) == "PLAN_CHANGED"
    assert history_event_type(estado_anterior="ACTIVE", estado_nuevo="CANCELLED", plan_anterior_id=14, plan_nuevo_id=14) == "CANCELED"
    assert history_event_type(estado_anterior="ACTIVE", estado_nuevo="EXPIRED", plan_anterior_id=14, plan_nuevo_id=14) == "EXPIRED"
    assert history_event_type(estado_anterior="ACTIVE", estado_nuevo="PENDING_PAYMENT", plan_anterior_id=14, plan_nuevo_id=14) == "PAYMENT_FAILED"
    valid = {"CREATED", "ACTIVATED", "RENEWED", "PLAN_CHANGED", "CANCELED", "EXPIRED", "PAUSED", "RESUMED", "PAYMENT_FAILED", "PAYMENT_SUCCEEDED"}
    for estado in ("TRIAL", "SUSPENDED", "ACTIVE", "CANCELLED", "EXPIRED", "PENDING_PAYMENT", "OTRO", None):
        for ant in (None, "ACTIVE", "EXPIRED"):
            assert history_event_type(estado_anterior=ant, estado_nuevo=estado, plan_anterior_id=1, plan_nuevo_id=1) in valid
