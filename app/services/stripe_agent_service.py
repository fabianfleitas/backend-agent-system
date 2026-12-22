"""Adaptador de Stripe: encapsula llamadas a la SDK stripe-python.

Responsabilidades:
- Exponer operaciones de bajo nivel sobre Stripe (clientes, suscripciones,
  productos/precios, checkout, portal de facturación, invoices, payment intents)
  devolviendo siempre diccionarios Python.
- Verificar la firma de webhooks (`verify_webhook_event`) usando el secreto
  configurado y devolver un `StripeWebhookVerification` normalizado.

Invariantes:
- No contiene lógica de negocio ni persistencia: `BillingService` y las rutas
  de webhook orquestan idempotencia y sincronización con Supabase.
- `_as_dict` normaliza los objetos de stripe-python v15 (`to_dict()`), evitando
  leaks de objetos Stripe hacia la capa superior.
- El cliente se instancia de forma perezosa (`client()`), usando el factory
  `get_stripe_client`; `configured`/`runtime_config` delegan en la config central.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from app.core.config import settings
from app.integrations.stripe_client import get_stripe_client, get_stripe_runtime_config, is_stripe_configured


def _as_dict(obj: Any) -> dict[str, Any]:
    """Normaliza recursos de stripe-python (v15 devuelve objetos, no dicts)."""
    return obj.to_dict() if hasattr(obj, "to_dict") else dict(obj)


def _json_safe(value: Any) -> Any:
    """Convierte recursivamente tipos no serializables a JSON (Decimal, fechas).

    `StripeObject.to_dict()` puede devolver `Decimal` (p. ej. `unit_amount_decimal`
    de ítems de suscripción o facturas); PostgREST no puede serializar `Decimal`
    y el webhook fallaba con 500 al registrar el evento en `stripe_eventos`.
    """
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


@dataclass(frozen=True)
class StripeWebhookVerification:
    """Evento de webhook ya verificado y normalizado (id, tipo, livemode, payload)."""

    event_id: str
    event_type: str
    livemode: bool
    payload: dict[str, Any]


class StripeAgentService:
    """Wrapper sin estado de negocio sobre las APIs relevantes de Stripe."""

    def __init__(self) -> None:
        # Cliente perezoso: no se toca la red ni se exige config al construir.
        self._client = None

    @property
    def configured(self) -> bool:
        """True si Stripe está configurado según el runtime config central."""
        return is_stripe_configured()

    @property
    def runtime_config(self):
        """Devuelve la configuración runtime de Stripe (claves, modo, webhook)."""
        return get_stripe_runtime_config()

    def client(self):
        """Devuelve (y cachea) el cliente Stripe subyacente."""
        if self._client is None:
            self._client = get_stripe_client()
        return self._client

    def create_customer(self, *, email: str, name: Optional[str] = None, metadata: Optional[dict[str, str]] = None) -> dict[str, Any]:
        """Crea un Customer en Stripe (efecto externo) y retorna su dict.

        `metadata` se usa típicamente para propagar `institucion_id`.
        """
        stripe = self.client()
        payload: dict[str, Any] = {"email": email}
        if name:
            payload["name"] = name
        if metadata:
            payload["metadata"] = metadata
        return _as_dict(stripe.Customer.create(**payload))

    def create_subscription(self, *, customer_id: str, price_id: str, metadata: Optional[dict[str, str]] = None) -> dict[str, Any]:
        """Crea una suscripción en Stripe con pago diferido (incomplete inicial).

        Usa `payment_behavior=default_incomplete` para devolver la última factura
        con su PaymentIntent (expandido) y permitir confirmar el pago en frontend
        o vía webhook; adjunta metadata institucional en la suscripción.
        """
        stripe = self.client()
        payload: dict[str, Any] = {
            "customer": customer_id,
            "items": [{"price": price_id}],
            "payment_behavior": "default_incomplete",
            "expand": ["latest_invoice.payment_intent"],
        }
        if metadata:
            payload["metadata"] = metadata
        return _as_dict(stripe.Subscription.create(**payload))

    def cancel_subscription(self, subscription_id: str, *, cancel_at_period_end: bool = True) -> dict[str, Any]:
        """Cancela una suscripción; por defecto programa baja al fin del periodo."""
        stripe = self.client()
        if cancel_at_period_end:
            return _as_dict(stripe.Subscription.modify(subscription_id, cancel_at_period_end=True))
        return _as_dict(stripe.Subscription.cancel(subscription_id))

    def reactivate_subscription(self, subscription_id: str) -> dict[str, Any]:
        """Reactiva una suscripción revirtiendo `cancel_at_period_end`."""
        stripe = self.client()
        return _as_dict(stripe.Subscription.modify(subscription_id, cancel_at_period_end=False))

    def update_subscription_price(self, subscription_id: str, price_id: str) -> dict[str, Any]:
        """Cambia el precio de la suscripción generando prorrateo inmediato.

        Recupera la suscripción para conservar el `item_id` existente y modificar
        el ítem en lugar de añadir uno nuevo; expande la última factura/PaymentIntent.
        """
        stripe = self.client()
        current = _as_dict(stripe.Subscription.retrieve(subscription_id))
        item_id = None
        items = (current.get("items") or {}).get("data") or []
        if items:
            item_id = items[0].get("id")
        payload: dict[str, Any] = {
            "items": [{"id": item_id, "price": price_id}] if item_id else [{"price": price_id}],
            "proration_behavior": "create_prorations",
            "expand": ["latest_invoice.payment_intent"],
        }
        return _as_dict(stripe.Subscription.modify(subscription_id, **payload))

    def create_billing_portal_session(self, *, customer_id: str, return_url: str) -> dict[str, Any]:
        """Crea una sesión del portal de facturación de Stripe para el customer."""
        stripe = self.client()
        return _as_dict(stripe.billing_portal.Session.create(
            customer=customer_id,
            return_url=return_url,
        ))

    def create_or_update_product(self, *, name: str, description: Optional[str] = None, metadata: Optional[dict[str, str]] = None, stripe_product_id: Optional[str] = None) -> dict[str, Any]:
        """Crea o modifica un Product de Stripe según se pase `stripe_product_id`."""
        stripe = self.client()
        payload: dict[str, Any] = {"name": name}
        if description:
            payload["description"] = description
        if metadata:
            payload["metadata"] = metadata
        if stripe_product_id:
            return _as_dict(stripe.Product.modify(stripe_product_id, **payload))
        return _as_dict(stripe.Product.create(**payload))

    def create_or_update_price(
        self,
        *,
        product_id: str,
        unit_amount: int,
        currency: str = "usd",
        recurring_interval: Optional[str] = "month",
        metadata: Optional[dict[str, str]] = None,
        stripe_price_id: Optional[str] = None,
        active: bool = True,
    ) -> dict[str, Any]:
        """Crea o actualiza un Price de Stripe asociado a un Product.

        En Stripe los precios son inmutables salvo `active`/`metadata`: si ya
        existe `stripe_price_id` solo se modifican `active` y metadata; si no, se
        crea un precio nuevo con importe/moneda/periodicidad.
        """
        stripe = self.client()
        payload: dict[str, Any] = {
            "product": product_id,
            "unit_amount": unit_amount,
            "currency": currency.lower(),
            "active": active,
        }
        if recurring_interval:
            payload["recurring"] = {"interval": recurring_interval}
        if metadata:
            payload["metadata"] = metadata
        if stripe_price_id:
            return _as_dict(stripe.Price.modify(stripe_price_id, active=active, metadata=metadata or {}))
        return _as_dict(stripe.Price.create(**payload))

    def create_checkout_session(
        self,
        *,
        customer_id: Optional[str] = None,
        price_id: str,
        success_url: str,
        cancel_url: str,
        mode: str = "subscription",
        metadata: Optional[dict[str, str]] = None,
        subscription_data: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Crea una Checkout Session de Stripe (modo suscripción por defecto).

        `metadata` viaja en la sesión y `subscription_data` permite adjuntar
        metadata (institucion_id/plan_id) a la suscripción resultante para que el
        webhook pueda correlacionarla.
        """
        stripe = self.client()
        payload: dict[str, Any] = {
            "line_items": [{"price": price_id, "quantity": 1}],
            "mode": mode,
            "success_url": success_url,
            "cancel_url": cancel_url,
        }
        if customer_id:
            payload["customer"] = customer_id
        if metadata:
            payload["metadata"] = metadata
        if subscription_data:
            payload["subscription_data"] = subscription_data
        return _as_dict(stripe.checkout.Session.create(**payload))

    def retrieve_subscription(self, subscription_id: str) -> dict[str, Any]:
        """Recupera la suscripción expandiendo la última factura y su PaymentIntent."""
        stripe = self.client()
        return _as_dict(stripe.Subscription.retrieve(subscription_id, expand=["latest_invoice.payment_intent"]))

    def retrieve_invoice(self, invoice_id: str) -> dict[str, Any]:
        """Recupera una factura (Invoice) de Stripe por id."""
        stripe = self.client()
        return _as_dict(stripe.Invoice.retrieve(invoice_id))

    def retrieve_payment_intent_receipt(self, payment_intent_id: str) -> Optional[str]:
        """Devuelve la URL de recibo (`receipt_url`) de un PaymentIntent, o None.

        Expande `latest_charge`; si Stripe devuelve el id como string en vez del
        objeto, lo recupera con `Charge.retrieve` antes de leer la URL.
        """
        stripe = self.client()
        intent = _as_dict(stripe.PaymentIntent.retrieve(payment_intent_id, expand=["latest_charge"]))
        charge = intent.get("latest_charge")
        if isinstance(charge, str):
            charge = _as_dict(stripe.Charge.retrieve(charge))
        if isinstance(charge, dict):
            return charge.get("receipt_url")
        return None

    def verify_webhook_event(self, *, payload: bytes, signature_header: str) -> StripeWebhookVerification:
        """Verifica la firma de un webhook de Stripe y devuelve el evento normalizado.

        Requiere `webhook_secret` en el runtime config; si falta lanza
        `RuntimeError`. `construct_event` valida la firma/antigüedad y lanza
        excepción de Stripe si es inválida. Retorna id, tipo, livemode y payload
        completo para que el caller aplique idempotencia y despacho.
        """
        runtime = self.runtime_config
        if runtime is None or not runtime.webhook_secret:
            raise RuntimeError("Stripe webhook secret is not configured. Set STRIPE_WEBHOOK_SECRET.")
        stripe = self.client()
        event = stripe.Webhook.construct_event(payload, signature_header, runtime.webhook_secret)
        event_dict = event.to_dict() if hasattr(event, "to_dict") else dict(event)
        # Normaliza Decimal/fechas para que el payload sea JSON-serializable (stripe_eventos).
        event_dict = _json_safe(event_dict)
        return StripeWebhookVerification(
            event_id=event_dict.get("id"),
            event_type=event_dict.get("type"),
            livemode=bool(event_dict.get("livemode", False)),
            payload=event_dict,
        )


def get_stripe_agent_service() -> StripeAgentService:
    """Factory de un nuevo `StripeAgentService` (cliente perezoso por instancia)."""
    return StripeAgentService()
