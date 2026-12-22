from __future__ import annotations

"""Tests de notificaciones automáticas del webhook Stripe (PAYMENT_SUCCESS/FAILED,
SUBSCRIPTION_CANCELED/EXPIRED, PLAN_CHANGED) + idempotencia."""

import pytest

from app.core.config import settings
from app.services.stripe_webhook_service import StripeWebhookService


@pytest.fixture(autouse=True)
def _sin_casilla_plataforma(monkeypatch):
    """Aísla los tests del valor real de PLATFORM_NOTIFICATIONS_EMAIL del .env."""
    monkeypatch.setattr(settings, "platform_notifications_email", "")


class FakeEventsRepo:
    def __init__(self):
        self.events = {}

    def get_event(self, sid):
        return self.events.get(sid)

    def create_event(self, stripe_event_id, event_type, payload, procesado=False, error=None):
        self.events[stripe_event_id] = {"stripe_event_id": stripe_event_id, "procesado": procesado}
        return self.events[stripe_event_id]

    def mark_processed(self, sid):
        if sid in self.events:
            self.events[sid]["procesado"] = True

    def mark_failed(self, sid, error=None):
        if sid in self.events:
            self.events[sid]["procesado"] = False


class FakeBillingRepo:
    def __init__(self):
        self.subs = {"sub_1": {"id": 99, "estado": "TRIAL", "plan_id": 1, "institucion_id": 1, "stripe_customer_id": "cus_1"}}
        self.history = []
        self.failed_updates = []
        self.pagos = {}
        self.comprobantes = {}
        self._next_comprobante_id = 1

    def get_subscription_by_stripe_id(self, sid):
        return self.subs.get(sid)

    def upsert_stripe_subscription_snapshot(self, stripe_subscription_id, stripe_customer_id, payload):
        status = payload.get("status")
        estado = "ACTIVE"
        if status == "canceled":
            estado = "CANCELLED"
        elif status == "incomplete_expired":
            estado = "EXPIRED"
        self.subs[stripe_subscription_id] = {
            "id": 99,
            "estado": estado,
            "plan_id": int((payload.get("metadata") or {}).get("plan_id") or 1),
            "institucion_id": 1,
            "stripe_customer_id": stripe_customer_id,
        }
        return self.subs[stripe_subscription_id]

    def create_suscripcion_historial(self, **kw):
        self.history.append(kw)
        return {"id": 1}

    def update_subscription_stripe_refs(self, sid, **kw):
        self.failed_updates.append((sid, kw))
        return {}

    def upsert_stripe_invoice_snapshot(self, payload):
        return {"id": 101, "estado": "COMPLETED", "importe": 10.0}

    def upsert_stripe_checkout_snapshot(self, payload):
        pago = {
            "id": 201,
            "estado": "PENDING",
            "importe": (payload.get("amount_total") or 0) / 100,
            "moneda": (payload.get("currency") or "usd").upper(),
            "stripe_checkout_session_id": payload.get("id"),
            "fecha_pago": None,
        }
        self.pagos[payload.get("id")] = pago
        return pago

    def get_pago_by_checkout_session(self, session_id):
        return self.pagos.get(session_id)

    def update_pago(self, pago_id, **kw):
        for pago in self.pagos.values():
            if pago["id"] == pago_id:
                pago.update({k: v for k, v in kw.items() if v is not None})
                return pago
        return None

    def get_plan(self, plan_id):
        return {"id": plan_id, "nombre": "Plan Profesional"}

    def get_comprobante_by_referencia(self, ref):
        return self.comprobantes.get(ref)

    def create_comprobante(self, **kw):
        comprobante = {"id": self._next_comprobante_id, **kw}
        self._next_comprobante_id += 1
        self.comprobantes[kw.get("referencia_externa")] = comprobante
        return comprobante


class FakeInstitutionsRepo:
    def get_by_customer_id(self, cid):
        return {"id": 1}

    def get_institucion(self, institucion_id):
        return {"id": 1, "nombre": "Universidad Demo", "email_contacto": "billing@inst.edu"}


class FakeNotifications:
    def __init__(self, templates_repo=None):
        self.calls = []
        self.details = []
        self.sent_keys = set()
        self.templates_repo = templates_repo

    def send_automated(self, institucion_id, **kw):
        key = kw.get("clave_idempotencia")
        self.calls.append((institucion_id, kw.get("tipo"), key))
        if key and key in self.sent_keys:
            return {"id": 1, "estado": "SENT"}
        if key:
            self.sent_keys.add(key)
        self.details.append({"institucion_id": institucion_id, **kw})
        return {"id": 1, "estado": "SENT"}

    def render_template(self, template, data):
        asunto = template.get("asunto", "")
        contenido = template.get("contenido_html", "")
        for key, value in data.items():
            asunto = asunto.replace("{{ " + key + " }}", str(value))
            contenido = contenido.replace("{{ " + key + " }}", str(value))
        return asunto, contenido


class FakeTemplatesRepo:
    def __init__(self, template):
        self.template = template

    def get_template(self, codigo, institucion_id):
        return self.template if codigo == "PAYMENT_RECEIPT" else None


def _svc(notifications=None):
    return StripeWebhookService(
        events_repo=FakeEventsRepo(),
        billing_repo=FakeBillingRepo(),
        notifications_service=notifications or FakeNotifications(),
        institutions_repo=FakeInstitutionsRepo(),
    )


def _sub_event(event_id, type, status, plan_id="1"):
    return {
        "id": event_id,
        "type": type,
        "data": {"object": {"id": "sub_1", "status": status, "customer": "cus_1", "metadata": {"plan_id": plan_id, "institucion_id": "1"}}},
    }


def test_payment_success_notifies():
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event({
        "id": "evt_pay",
        "type": "invoice.payment_succeeded",
        "data": {"object": {"id": "in_1", "subscription": "sub_1", "status": "paid", "amount_paid": 1000, "currency": "usd", "customer": "cus_1", "status_transitions": {"paid_at": "2026-08-01T00:00:00Z"}, "number": "INV-001"}},
    })
    assert any(c[1] == "PAYMENT_SUCCESS" for c in notif.calls)


def test_payment_failed_notifies():
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event({
        "id": "evt_fail",
        "type": "invoice.payment_failed",
        "data": {"object": {"id": "in_2", "subscription": "sub_1", "status": "open", "paid": False, "customer": "cus_1"}},
    })
    assert any(c[1] == "PAYMENT_FAILED" for c in notif.calls)


def test_subscription_canceled_notifies():
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event(_sub_event("evt_cancel", "customer.subscription.deleted", "canceled"))
    assert any(c[1] == "SUBSCRIPTION_CANCELED" for c in notif.calls)


def test_subscription_expired_notifies():
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event(_sub_event("evt_exp", "customer.subscription.updated", "incomplete_expired"))
    assert any(c[1] == "SUBSCRIPTION_EXPIRED" for c in notif.calls)


def test_plan_changed_notifies():
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event(_sub_event("evt_plan", "customer.subscription.updated", "active", plan_id="2"))
    assert any(c[1] == "PLAN_CHANGED" for c in notif.calls)


def test_comprobante_dedupe_no_duplicate():
    class FakeBillingWithDedupe(FakeBillingRepo):
        def __init__(self):
            super().__init__()
            self.comprobantes_created = 0

        def get_comprobante_by_referencia(self, ref):
            return {"id": 999}  # ya existe → no crear

        def create_comprobante(self, **kw):
            self.comprobantes_created += 1
            return {"id": 1}

    billing = FakeBillingWithDedupe()
    svc = StripeWebhookService(
        events_repo=FakeEventsRepo(),
        billing_repo=billing,
        notifications_service=FakeNotifications(),
        institutions_repo=FakeInstitutionsRepo(),
    )
    svc.handle_event({
        "id": "evt_dedupe",
        "type": "invoice.payment_succeeded",
        "data": {"object": {"id": "in_1", "subscription": "sub_1", "status": "paid", "amount_paid": 1000, "currency": "usd", "customer": "cus_1", "status_transitions": {"paid_at": "2026-08-01T00:00:00Z"}, "number": "INV-001"}},
    })
    assert billing.comprobantes_created == 0


def test_webhook_idempotent_no_duplicate_notifications():
    notif = FakeNotifications()
    svc = _svc(notif)
    event = _sub_event("evt_dup", "customer.subscription.updated", "active", plan_id="2")
    first = svc.handle_event(event)
    second = svc.handle_event(event)
    assert first["status"] == "processed"
    assert second["status"] == "already_processed"
    assert notif.calls.count((1, "PLAN_CHANGED", "stripe-evt_dup-PLAN_CHANGED")) == 1


def _checkout_event(event_id, *, payment_status="paid", invoice=None, subscription="sub_1"):
    obj = {
        "id": "cs_1",
        "payment_status": payment_status,
        "amount_total": 2500,
        "currency": "usd",
        "customer": "cus_1",
        "created": 1754000000,
        "payment_intent": "pi_1",
        "metadata": {"institucion_id": "1", "plan_id": "1"},
    }
    if subscription:
        obj["subscription"] = subscription
    if invoice:
        obj["invoice"] = invoice
    return {"id": event_id, "type": "checkout.session.completed", "data": {"object": obj}}


def test_checkout_paid_sends_receipt():
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event(_checkout_event("evt_checkout"))
    receipts = [d for d in notif.details if d["tipo"] == "PAYMENT_SUCCESS"]
    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt["clave_idempotencia"].startswith("payment-receipt-")
    assert receipt["asunto"] == "Comprobante de pago"
    assert "25.00" in receipt["contenido_texto"]
    assert "USD" in receipt["contenido_texto"]
    assert "Universidad Demo" in receipt["contenido_texto"]
    assert receipt["suscripcion_id"] == 99


def test_checkout_one_time_paid_sends_receipt():
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event(_checkout_event("evt_checkout_one_time", subscription=None))
    receipts = [d for d in notif.details if d["tipo"] == "PAYMENT_SUCCESS"]
    assert len(receipts) == 1
    assert receipts[0]["suscripcion_id"] is None


def test_checkout_not_paid_does_not_send_receipt():
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event(_checkout_event("evt_checkout_pending", payment_status="unpaid"))
    assert not any(d["tipo"] == "PAYMENT_SUCCESS" for d in notif.details)


def test_receipt_uses_institution_template():
    template = {
        "asunto": "Recibo {{ numero_comprobante }}",
        "contenido_html": "<p>Pago de {{ importe }} {{ moneda }} el {{ fecha_pago }}</p>",
    }
    notif = FakeNotifications(templates_repo=FakeTemplatesRepo(template))
    svc = _svc(notif)
    svc.handle_event(_checkout_event("evt_checkout_template"))
    receipt = [d for d in notif.details if d["tipo"] == "PAYMENT_SUCCESS"][0]
    assert receipt["asunto"] == "Recibo pi_1"
    assert "Pago de 25.00 USD" in receipt["contenido"]


def test_receipt_deduplicated_between_checkout_and_invoice():
    notif = FakeNotifications()
    svc = _svc(notif)
    invoice = {
        "id": "in_1",
        "number": "INV-009",
        "subscription": "sub_1",
        "customer": "cus_1",
        "status": "paid",
        "amount_paid": 2500,
        "currency": "usd",
        "status_transitions": {"paid_at": 1754000000},
        "hosted_invoice_url": "https://stripe.test/invoice",
        "metadata": {"institucion_id": "1"},
    }
    svc._retrieve_invoice = lambda invoice_id: invoice
    svc.handle_event(_checkout_event("evt_checkout_invoice", invoice="in_1"))
    svc.handle_event({
        "id": "evt_invoice_same",
        "type": "invoice.payment_succeeded",
        "data": {"object": invoice},
    })
    receipts = [d for d in notif.details if d["tipo"] == "PAYMENT_SUCCESS"]
    assert len(receipts) == 1
    assert receipts[0]["clave_idempotencia"].startswith("payment-receipt-")

def test_payment_success_envia_copia_a_plataforma(monkeypatch):
    monkeypatch.setattr(settings, "platform_notifications_email", "plataforma@voxia.py")
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event({
        "id": "evt_pay_copy",
        "type": "invoice.payment_succeeded",
        "data": {"object": {"id": "in_1", "subscription": "sub_1", "status": "paid", "amount_paid": 1000, "currency": "usd", "customer": "cus_1", "status_transitions": {"paid_at": "2026-08-01T00:00:00Z"}, "number": "INV-001"}},
    })
    copias = [d for d in notif.details if d["destinatario"] == "plataforma@voxia.py"]
    assert len(copias) == 1
    assert copias[0]["tipo"] == "PAYMENT_SUCCESS"
    assert copias[0]["clave_idempotencia"].endswith(":platform")


def test_checkout_envia_copia_a_plataforma(monkeypatch):
    monkeypatch.setattr(settings, "platform_notifications_email", "plataforma@voxia.py")
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event(_checkout_event("evt_checkout_copy"))
    copias = [
        d for d in notif.details
        if d["tipo"] == "PAYMENT_SUCCESS" and d["destinatario"] == "plataforma@voxia.py"
    ]
    assert len(copias) == 1
    assert "Universidad Demo" in copias[0]["contenido_texto"]


def test_sin_copia_si_plataforma_es_destinatario_institucional(monkeypatch):
    monkeypatch.setattr(settings, "platform_notifications_email", "billing@inst.edu")
    notif = FakeNotifications()
    svc = _svc(notif)
    svc.handle_event(_sub_event("evt_same", "customer.subscription.deleted", "canceled"))
    assert not any((c[2] or "").endswith(":platform") for c in notif.calls)
