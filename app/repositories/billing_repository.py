"""Repositorio de facturación y suscripciones (planos Stripe).

Accede a las tablas `planes`, `suscripciones`, `suscripcion_historial`,
`pagos` y `comprobantes`. Centraliza la sincronización de snapshots que
envía Stripe (suscripciones, facturas, checkouts) con el modelo local.

Reglas que no deben romperse:
- Las consultas institucionales filtran por `institucion_id` (aislamiento).
- Los planes y suscripciones se desactivan lógicamente (`activo=false`), no se
  borran físicamente.
- Los montos de Stripe llegan en centavos y se persisten en unidades.
- Los estados de Stripe se mapean a estados internos (`ACTIVE`, `COMPLETED`,
  etc.) mediante los helpers privados.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional, Any

from app.core.supabase import get_supabase_client
from app.services.stripe_money import from_stripe_amount


def _stripe_ts_to_iso(value: Any) -> Optional[str]:
    """Normaliza timestamps de Stripe (epoch en segundos o ISO) a ISO UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    text = str(value).strip()
    if text.isdigit():
        return datetime.fromtimestamp(int(text), tz=timezone.utc).isoformat()
    return text


def _stripe_subscription_period(payload: dict) -> tuple[Any, Any]:
    """Obtiene el período actual de una suscripción Stripe.

    Las API versiones recientes (2025+) mueven `current_period_start/end` del
    nivel superior a cada ítem (`items.data[0]`); se aceptan ambas formas.
    """
    items = payload.get("items")
    if isinstance(items, dict):
        data = items.get("data") or []
    elif isinstance(items, list):
        data = items
    else:
        data = []
    first = data[0] if data and isinstance(data[0], dict) else {}
    start = payload.get("current_period_start") or first.get("current_period_start")
    end = payload.get("current_period_end") or first.get("current_period_end")
    return start, end


class BillingRepository:
    """Acceso a tablas de billing (`planes`, `suscripciones`, `pagos`, `comprobantes`)."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; por defecto el cliente Supabase central.
        self.client = client or get_supabase_client()

    def list_planes(self, activo: bool = True) -> list[dict]:
        """Lista planes filtrando por `activo` (por defecto solo activos), ordenados por nombre."""
        q = self.client.table("planes").select("*").eq("activo", activo).order("nombre")
        resp = q.execute()
        return list(resp.data or [])

    def get_subscription_by_stripe_id(self, stripe_subscription_id: str) -> Optional[dict]:
        """Busca una suscripción por su `stripe_subscription_id`; retorna la fila o `None`."""
        resp = self.client.table("suscripciones").select("*").eq("stripe_subscription_id", stripe_subscription_id).limit(1).execute()
        return resp.data[0] if resp.data else None

    def get_comprobante_by_referencia(self, referencia_externa: str) -> Optional[dict]:
        """Busca un comprobante por `referencia_externa` (clave de idempotencia de recibos)."""
        resp = self.client.table("comprobantes").select("*").eq("referencia_externa", referencia_externa).limit(1).execute()
        return resp.data[0] if resp.data else None

    def get_pago_by_checkout_session(self, stripe_checkout_session_id: str) -> Optional[dict]:
        """Busca un pago por `stripe_checkout_session_id`; retorna la fila o `None`."""
        resp = (
            self.client.table("pagos")
            .select("*")
            .eq("stripe_checkout_session_id", stripe_checkout_session_id)
            .limit(1)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def update_pago(self, pago_id: int, **campos) -> Optional[dict]:
        """Actualiza las columnas no nulas recibidas en un pago.

        Si no hay campos que actualizar, devuelve el pago actual sin escribir.
        Retorna la fila actualizada o `None`.
        """
        # Se descartan valores None para no pisar columnas existentes.
        payload = {k: v for k, v in campos.items() if v is not None}
        if not payload:
            resp = self.client.table("pagos").select("*").eq("id", pago_id).limit(1).execute()
            return resp.data[0] if resp.data else None
        resp = self.client.table("pagos").update(payload).eq("id", pago_id).execute()
        return resp.data[0] if resp.data else None

    def get_plan_by_price_id(self, stripe_price_id: str) -> Optional[dict]:
        """Resuelve el plan local asociado a un `stripe_price_id`."""
        resp = self.client.table("planes").select("*").eq("stripe_price_id", stripe_price_id).limit(1).execute()
        return resp.data[0] if resp.data else None

    def get_plan(self, plan_id: int) -> Optional[dict]:
        """Obtiene un plan por id; retorna la fila o `None`."""
        resp = self.client.table("planes").select("*").eq("id", plan_id).limit(1).execute()
        return resp.data[0] if resp.data else None

    def create_plan(
        self,
        nombre: str,
        codigo: Optional[str] = None,
        descripcion: Optional[str] = None,
        precio: Optional[float] = None,
        moneda: Optional[str] = None,
        intervalo: Optional[str] = None,
        max_documentos: Optional[int] = None,
        max_usuarios: Optional[int] = None,
        max_estudiantes: Optional[int] = None,
        features: Optional[dict] = None,
    ) -> dict:
        """Crea un plan activo con los campos opcionales provistos.

        Solo incluye en el payload los parámetros no nulos para respetar los
        defaults del esquema. Retorna la fila insertada.
        """
        payload: dict = {"nombre": nombre, "activo": True}
        if codigo is not None:
            payload["codigo"] = codigo
        if descripcion is not None:
            payload["descripcion"] = descripcion
        if precio is not None:
            payload["precio"] = precio
        if moneda is not None:
            payload["moneda"] = moneda
        if intervalo is not None:
            payload["intervalo"] = intervalo
        if max_documentos is not None:
            payload["max_documentos"] = max_documentos
        if max_usuarios is not None:
            payload["max_usuarios"] = max_usuarios
        if max_estudiantes is not None:
            payload["max_estudiantes"] = max_estudiantes
        if features is not None:
            payload["features"] = features
        resp = self.client.table("planes").insert(payload).execute()
        return resp.data[0]

    def update_plan(self, plan_id: int, **campos) -> Optional[dict]:
        """Actualiza columnas no nulas de un plan; si no hay cambios lo devuelve sin escribir."""
        payload = {k: v for k, v in campos.items() if v is not None}
        if not payload:
            return self.get_plan(plan_id)
        resp = (
            self.client.table("planes")
            .update(payload)
            .eq("id", plan_id)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def deactivate_plan(self, plan_id: int) -> Optional[dict]:
        """Soft-deactivate de un plan (`activo=false`); no borra físicamente."""
        resp = (
            self.client.table("planes")
            .update({"activo": False})
            .eq("id", plan_id)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def update_plan_stripe_refs(self, plan_id: int, *, stripe_product_id: Optional[str] = None, stripe_price_id: Optional[str] = None) -> Optional[dict]:
        """Guarda referencias de Stripe (producto/precio) en un plan.

        Si no se pasa ninguna referencia, retorna el plan sin modificar.
        """
        payload = {}
        if stripe_product_id is not None:
            payload["stripe_product_id"] = stripe_product_id
        if stripe_price_id is not None:
            payload["stripe_price_id"] = stripe_price_id
        if not payload:
            return self.get_plan(plan_id)
        resp = self.client.table("planes").update(payload).eq("id", plan_id).execute()
        return resp.data[0] if resp.data else None

    def update_subscription_stripe_refs(
        self,
        suscripcion_id: int,
        *,
        stripe_subscription_id: Optional[str] = None,
        stripe_customer_id: Optional[str] = None,
        estado: Optional[str] = None,
        cancelacion_programada: Optional[bool] = None,
        fecha_cancelacion: Optional[str] = None,
        plan_id: Optional[int] = None,
    ) -> Optional[dict]:
        """Actualiza referencias/estado de una suscripción local.

        Ignora parámetros nulos; si no hay cambios retorna la suscripción
        actual sin escribir. Devuelve la fila actualizada o `None`.
        """
        payload = {}
        if stripe_subscription_id is not None:
            payload["stripe_subscription_id"] = stripe_subscription_id
        if stripe_customer_id is not None:
            payload["stripe_customer_id"] = stripe_customer_id
        if estado is not None:
            payload["estado"] = estado
        if cancelacion_programada is not None:
            payload["cancelacion_programada"] = cancelacion_programada
        if fecha_cancelacion is not None:
            payload["fecha_cancelacion"] = fecha_cancelacion
        if plan_id is not None:
            payload["plan_id"] = plan_id
        if not payload:
            return self.get_subscription_by_id(suscripcion_id)
        resp = self.client.table("suscripciones").update(payload).eq("id", suscripcion_id).execute()
        return resp.data[0] if resp.data else None

    def get_subscription_by_id(self, suscripcion_id: int) -> Optional[dict]:
        """Obtiene una suscripción por id (sin join a plan)."""
        resp = self.client.table("suscripciones").select("*").eq("id", suscripcion_id).limit(1).execute()
        return resp.data[0] if resp.data else None

    def get_subscription_by_institution(self, institucion_id: int) -> Optional[dict]:
        """Devuelve la suscripción más reciente de la institución con datos del plan."""
        # Suscripción más reciente por institución
        resp = (
            self.client.table("suscripciones")
            .select("*, planes!inner(id, nombre, precio, moneda, intervalo, features, activo)")
            .eq("institucion_id", institucion_id)
            .order("fecha_inicio", desc=True)
            .limit(1)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def get_active_subscription_by_institution(self, institucion_id: int) -> Optional[dict]:
        """Devuelve la suscripción más reciente de la institución con su plan.

        Nota: por implementación actual no filtra por `estado`; el consumidor
        decide si está vigente.
        """
        resp = (
            self.client.table("suscripciones")
            .select("*, planes!inner(id, nombre, precio, moneda, intervalo, features, activo)")
            .eq("institucion_id", institucion_id)
            .order("fecha_inicio", desc=True)
            .limit(1)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def list_subscriptions(self, institucion_id: Optional[int] = None) -> list[dict]:
        """Lista suscripciones con su plan embebido.

        Si se indica `institucion_id`, filtra por institución (aislamiento);
        de lo contrario devuelve todas (uso platform admin).
        """
        q = self.client.table("suscripciones").select("*, planes!inner(id, nombre, precio, moneda, intervalo, features, activo)")
        if institucion_id is not None:
            q = q.eq("institucion_id", institucion_id)
        resp = q.execute()
        return list(resp.data or [])

    def list_pagos(self, institucion_id: Optional[int] = None) -> list[dict]:
        """Lista pagos ordenados por `fecha_pago` desc; filtro institucional opcional."""
        q = self.client.table("pagos").select("*").order("fecha_pago", desc=True)
        if institucion_id is not None:
            q = q.eq("institucion_id", institucion_id)
        resp = q.execute()
        return list(resp.data or [])

    def list_suscripcion_historial(self, suscripcion_id: int) -> list[dict]:
        """Lista el historial de eventos de una suscripción, del más reciente al más antiguo."""
        resp = (
            self.client.table("suscripcion_historial")
            .select("*")
            .eq("suscripcion_id", suscripcion_id)
            .order("created_at", desc=True)
            .execute()
        )
        return list(resp.data or [])

    def create_suscripcion_historial(
        self,
        suscripcion_id: int,
        tipo_evento: str,
        estado_anterior: Optional[str] = None,
        estado_nuevo: Optional[str] = None,
        plan_anterior_id: Optional[int] = None,
        plan_nuevo_id: Optional[int] = None,
        descripcion: Optional[str] = None,
        external_auth_id: Optional[str] = None,
    ) -> dict:
        """Inserta un evento en el historial de suscripción.

        Registra transición de estado y/o de plan junto con el actor. Retorna
        la fila insertada o `{}` si Supabase no devuelve datos.
        """
        resp = self.client.table("suscripcion_historial").insert({
            "suscripcion_id": suscripcion_id,
            "tipo_evento": tipo_evento,
            "estado_anterior": estado_anterior,
            "estado_nuevo": estado_nuevo,
            "plan_anterior_id": plan_anterior_id,
            "plan_nuevo_id": plan_nuevo_id,
            "descripcion": descripcion,
            "external_auth_id": external_auth_id,
        }).execute()
        return resp.data[0] if resp.data else {}

    def create_comprobante(
        self,
        institucion_id: int,
        pago_id: int,
        tipo_comprobante: str = "FACTURA",
        numero: Optional[str] = None,
        estado: str = "COMPLETED",
        importe: Optional[float] = None,
        moneda: str = "USD",
        archivo_path: Optional[str] = None,
        proveedor: Optional[str] = "stripe",
        referencia_externa: Optional[str] = None,
        fecha_emision: Optional[str] = None,
    ) -> dict:
        """Crea un comprobante de pago asociado a una institución y un pago.

        `referencia_externa` se usa como clave de idempotencia del recibo.
        Retorna la fila insertada o `{}`.
        """
        resp = self.client.table("comprobantes").insert({
            "institucion_id": institucion_id,
            "pago_id": pago_id,
            "tipo_comprobante": tipo_comprobante,
            "numero": numero,
            "estado": estado,
            "importe": importe,
            "moneda": moneda,
            "archivo_path": archivo_path,
            "proveedor": proveedor,
            "referencia_externa": referencia_externa,
            "fecha_emision": fecha_emision,
        }).execute()
        return resp.data[0] if resp.data else {}

    def list_comprobantes(self, institucion_id: Optional[int] = None) -> list[dict]:
        """Lista comprobantes ordenados por `fecha_emision` desc; filtro institucional opcional."""
        q = self.client.table("comprobantes").select("*").order("fecha_emision", desc=True)
        if institucion_id is not None:
            q = q.eq("institucion_id", institucion_id)
        resp = q.execute()
        return list(resp.data or [])

    def upsert_stripe_subscription_snapshot(self, *, stripe_subscription_id: str, stripe_customer_id: Optional[str], payload: dict) -> dict:
        """Sincroniza una suscripción local a partir de un objeto Subscription de Stripe.

        Si ya existe por `stripe_subscription_id`, actualiza estado, auto-renovación,
        plan (resuelto por price id) y fechas del período. Si no existe, inserta
        una nueva usando metadata (`institucion_id`, `plan_id`) cuando está disponible.
        Los timestamps Unix de Stripe se convierten a ISO UTC. Retorna la fila resultante.
        """
        existing = (
            self.client.table("suscripciones")
            .select("*")
            .eq("stripe_subscription_id", stripe_subscription_id)
            .limit(1)
            .execute()
        )
        update_payload = {
            "stripe_customer_id": stripe_customer_id,
            "estado": self._map_subscription_state(payload.get("status")),
            "auto_renovacion": not bool(payload.get("cancel_at_period_end", False)),
        }
        # Sync plan_id via price
        def _get_items(data):
            # Stripe puede entregar items como lista o como objeto paginado {data: [...]}.
            if isinstance(data, list):
                return data
            if isinstance(data, dict) and "data" in data:
                return data["data"]
            return []
        items_raw = payload.get("items")
        items = _get_items(items_raw)
        stripe_price_id = items[0].get("price") if items else None
        if not stripe_price_id and payload.get("plan") is None:
            # Try from metadata if available in payload
            # Fallback: el price id puede venir en metadata cuando no hay items.
            stripe_price_id = (payload.get("metadata") or {}).get("stripe_price_id")
        if stripe_price_id:
            plan = self.get_plan_by_price_id(stripe_price_id)
            if plan:
                update_payload["plan_id"] = plan["id"]
        # Sync dates
        def _ts_to_iso(val):
            # Stripe envía epoch segundos; se normaliza a ISO UTC para Supabase.
            if val is None:
                return None
            if isinstance(val, (int, float)):
                from datetime import datetime, timezone
                return datetime.fromtimestamp(val, tz=timezone.utc).isoformat()
            return val
        period_start_raw, period_end_raw = _stripe_subscription_period(payload)
        current_period_start = _ts_to_iso(period_start_raw)
        current_period_end = _ts_to_iso(period_end_raw)
        if current_period_start:
            update_payload["fecha_inicio"] = current_period_start
            update_payload["periodo_actual_inicio"] = current_period_start
        if current_period_end:
            update_payload["fecha_vencimiento"] = current_period_end
            update_payload["periodo_actual_fin"] = current_period_end
        if existing.data:
            resp = (
                self.client.table("suscripciones")
                .update(update_payload)
                .eq("stripe_subscription_id", stripe_subscription_id)
                .execute()
            )
            return resp.data[0]
        # Resolve plan from price for insert
        items_raw = payload.get("items")
        items = _get_items(items_raw)
        stripe_price_id = items[0].get("price") if items else None
        if not stripe_price_id:
            stripe_price_id = (payload.get("metadata") or {}).get("stripe_price_id")
        plan_id_for_insert = payload.get("metadata", {}).get("plan_id")
        if stripe_price_id and not plan_id_for_insert:
            plan = self.get_plan_by_price_id(stripe_price_id)
            if plan:
                plan_id_for_insert = plan["id"]
        insert_payload = {
            # La metadata institucional es la fuente para asignar la suscripción creada por Stripe.
            "institucion_id": payload.get("metadata", {}).get("institucion_id"),
            "plan_id": plan_id_for_insert or payload.get("metadata", {}).get("plan_id"),
            "estado": self._map_subscription_state(payload.get("status")),
            "stripe_subscription_id": stripe_subscription_id,
            "stripe_customer_id": stripe_customer_id,
            "auto_renovacion": not bool(payload.get("cancel_at_period_end", False)),
        }
        period_start_raw, period_end_raw = _stripe_subscription_period(payload)
        current_period_start = _ts_to_iso(period_start_raw)
        current_period_end = _ts_to_iso(period_end_raw)
        if current_period_start:
            insert_payload["fecha_inicio"] = current_period_start
            insert_payload["periodo_actual_inicio"] = current_period_start
        if current_period_end:
            insert_payload["fecha_vencimiento"] = current_period_end
            insert_payload["periodo_actual_fin"] = current_period_end
        resp = self.client.table("suscripciones").insert(insert_payload).execute()
        return resp.data[0]

    def upsert_stripe_invoice_snapshot(self, *, payload: dict) -> dict:
        """Sincroniza un pago local a partir de una factura de Stripe.

        - Si existe un pago con el mismo `payment_intent`, actualiza estado y charge.
        - Las API versiones recientes pueden no incluir `payment_intent` en la
          factura: en ese caso se empareja con el pago creado por
          `checkout.session.completed` (mismo importe/moneda, sin `stripe_invoice_id`)
          y se le asigna la factura.
        - Si no hay pago previo, inserta uno nuevo resolviendo la institución por
          metadata de la factura/suscripción o por `stripe_customer_id`.
        Convierte el importe desde unidades mínimas de Stripe según la moneda
        (PYG es cero-decimal) y normaliza `fecha_pago` a ISO UTC. Retorna la fila.
        """
        stripe_payment_intent_id = payload.get("payment_intent")
        stripe_customer_id = payload.get("customer")
        checkout_session_id = payload.get("checkout_session")
        currency = (payload.get("currency") or "usd").upper()
        importe = from_stripe_amount(payload.get("amount_paid") or 0, currency)
        estado = self._map_receipt_state(payload.get("status"))
        fecha_pago = _stripe_ts_to_iso((payload.get("status_transitions") or {}).get("paid_at"))
        existing = None
        if stripe_payment_intent_id:
            existing = (
                self.client.table("pagos")
                .select("*")
                .eq("stripe_payment_intent_id", stripe_payment_intent_id)
                .limit(1)
                .execute()
            )
        if existing and existing.data:
            resp = (
                self.client.table("pagos")
                .update({
                    "estado": estado,
                    "stripe_charge_id": payload.get("charge"),
                })
                .eq("stripe_payment_intent_id", stripe_payment_intent_id)
                .execute()
            )
            return resp.data[0]

        # Resolver institución/suscripción local (metadata de factura o de la suscripción padre).
        parent = payload.get("parent") or {}
        sub_details = parent.get("subscription_details") or {}
        metadata = payload.get("metadata") or {}
        sub_metadata = sub_details.get("metadata") or {}
        institucion_id = metadata.get("institucion_id") or sub_metadata.get("institucion_id")
        suscripcion_id = None
        stripe_subscription_id = sub_details.get("subscription") or payload.get("subscription")
        if stripe_subscription_id:
            local_sub = self.get_subscription_by_stripe_id(stripe_subscription_id)
            if local_sub:
                suscripcion_id = local_sub.get("id")
                institucion_id = institucion_id or local_sub.get("institucion_id")
        if not institucion_id and stripe_customer_id:
            inst = (
                self.client.table("instituciones")
                .select("id")
                .eq("stripe_customer_id", stripe_customer_id)
                .limit(1)
                .execute()
            )
            if inst.data:
                institucion_id = inst.data[0]["id"]

        # Emparejar con el pago COMPLETED creado por checkout.session.completed (sin factura aún).
        match_query = (
            self.client.table("pagos")
            .select("*")
            .is_("stripe_invoice_id", "null")
            .eq("estado", "COMPLETED")
            .is_("stripe_payment_intent_id", "null")
        )
        if institucion_id:
            match_query = match_query.eq("institucion_id", institucion_id)
        candidates = (match_query.order("id", desc=True).limit(10).execute()).data or []
        for candidate in candidates:
            same_amount = abs(float(candidate.get("importe") or 0) - float(importe)) < 0.01
            same_currency = str(candidate.get("moneda") or "").upper() == currency
            if same_amount and same_currency:
                update_fields = {"stripe_invoice_id": payload.get("id")}
                if fecha_pago:
                    update_fields["fecha_pago"] = fecha_pago
                resp = self.client.table("pagos").update(update_fields).eq("id", candidate["id"]).execute()
                return resp.data[0]

        resp = self.client.table("pagos").insert({
            "institucion_id": institucion_id,
            "suscripcion_id": suscripcion_id,
            "importe": importe,
            "moneda": currency,
            "estado": estado,
            "proveedor": "stripe",
            "stripe_payment_intent_id": stripe_payment_intent_id,
            "stripe_checkout_session_id": checkout_session_id,
            "stripe_charge_id": payload.get("charge"),
            "stripe_invoice_id": payload.get("id"),
            "descripcion": payload.get("description"),
            "fecha_pago": fecha_pago,
        }).execute()
        return resp.data[0]

    def upsert_stripe_checkout_snapshot(self, *, payload: dict) -> dict:
        """Registra un pago PENDING a partir de una sesión de Checkout de Stripe.

        Convierte el importe de centavos a unidades y normaliza la moneda; el
        pago se completa luego cuando llega el evento de pago. Retorna la fila.
        """
        resp = self.client.table("pagos").insert({
            "institucion_id": payload.get("metadata", {}).get("institucion_id"),
            "suscripcion_id": payload.get("metadata", {}).get("suscripcion_id"),
            # Centavos de Stripe -> unidades.
            "importe": from_stripe_amount(payload.get("amount_total") or 0, payload.get("currency") or "usd"),
            "moneda": (payload.get("currency") or "usd").upper(),
            "estado": "PENDING",
            "proveedor": "stripe",
            "stripe_checkout_session_id": payload.get("id"),
            "descripcion": payload.get("mode"),
        }).execute()
        return resp.data[0]

    def _map_subscription_state(self, stripe_status: Optional[str]) -> str:
        """Mapea el `status` de una suscripción Stripe al estado interno.

        Cualquier estado desconocido o vacío cae a `PENDING_PAYMENT`.
        """
        mapping = {
            "trialing": "TRIAL",
            "active": "ACTIVE",
            "past_due": "PENDING_PAYMENT",
            "unpaid": "SUSPENDED",
            "canceled": "CANCELLED",
            "incomplete_expired": "EXPIRED",
            "incomplete": "PENDING_PAYMENT",
        }
        return mapping.get((stripe_status or "").lower(), "PENDING_PAYMENT")

    def _map_receipt_state(self, stripe_status: Optional[str]) -> str:
        """Mapea el estado de una factura Stripe al estado interno del pago.

        Estados desconocidos o vacíos caen a `PENDING`.
        """
        mapping = {
            "paid": "COMPLETED",
            "open": "PENDING",
            "void": "FAILED",
            "uncollectible": "FAILED",
            "draft": "PENDING",
        }
        return mapping.get((stripe_status or "").lower(), "PENDING")
