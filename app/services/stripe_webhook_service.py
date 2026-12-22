"""Servicio de procesamiento de webhooks de Stripe (billing multi-institución).

Responsabilidades:
- Registrar cada evento entrante en `stripe_eventos` (idempotencia por `stripe_event_id`).
- Traducir eventos de Stripe (suscripción, factura, checkout) a cambios persistidos en
  `suscripciones`, `pagos`, `comprobantes` y `suscripcion_historial`.
- Resolver la institución destinataria vía metadata (`institucion_id`) o vía
  `stripe_customer_id` ↔ `instituciones` para aislar cada operación en su institución.
- Emitir notificaciones automáticas y el correo de comprobante de pago (plantilla
  `PAYMENT_RECEIPT` institucional/global o HTML integrado) con idempotencia
  `payment-receipt-{id}` para no duplicar recibos.

Invariantes que no deben romperse:
- Un evento ya marcado `procesado` se acusa como `already_processed` y no se reprocesa.
- Los fallos durante el manejo marcan el evento como `failed` y se propagan al caller.
- El envío de notificaciones/correos y la generación de comprobantes son de fallo suave:
  nunca deben abortar el procesamiento del webhook ni revertir la persistencia principal.
- El registro de suscripciones y pagos es idempotente por identificador de Stripe.
"""
from __future__ import annotations

import html
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.services.stripe_money import from_stripe_amount
from app.core.config import settings
from app.repositories.billing_repository import BillingRepository
from app.repositories.stripe_events_repository import StripeEventsRepository
from app.repositories.institutions_repository import InstitutionsRepository
from app.services.notification_service import NotificationService
from app.services.stripe_agent_service import get_stripe_agent_service

logger = logging.getLogger(__name__)


def history_event_type(
    *,
    estado_anterior: Optional[str],
    estado_nuevo: Optional[str],
    plan_anterior_id: Optional[int],
    plan_nuevo_id: Optional[int],
) -> str:
    """Tipo de evento válido para `suscripcion_historial` según la transición.

    La tabla tiene un CHECK con el vocabulario `CREATED | ACTIVATED | RENEWED |
    PLAN_CHANGED | CANCELED | EXPIRED | PAUSED | RESUMED | PAYMENT_FAILED |
    PAYMENT_SUCCEEDED`; los nombres de evento de Stripe (p. ej.
    `customer.subscription.updated`) no son válidos y hacían fallar el historial.
    """
    estado = (estado_nuevo or "").upper()
    anterior = (estado_anterior or "").upper()
    if estado == "ACTIVE":
        if anterior == "ACTIVE":
            return "PLAN_CHANGED" if plan_anterior_id != plan_nuevo_id else "RENEWED"
        return "ACTIVATED"
    return {
        "CANCELLED": "CANCELED",
        "EXPIRED": "EXPIRED",
        "SUSPENDED": "PAUSED",
        "PENDING_PAYMENT": "PAYMENT_FAILED",
        "TRIAL": "ACTIVATED",
    }.get(estado, "RENEWED")


class StripeWebhookService:
    """Orquesta el ciclo completo de un webhook de Stripe.

    Depende de repositories (eventos, billing, instituciones) y de
    `NotificationService`. Las dependencias son inyectables para pruebas; si se
    omiten se instancian las implementaciones reales contra Supabase.
    """

    def __init__(
        self,
        events_repo: Optional[StripeEventsRepository] = None,
        billing_repo: Optional[BillingRepository] = None,
        notifications_service: Optional[NotificationService] = None,
        institutions_repo: Optional[InstitutionsRepository] = None,
    ) -> None:
        """Inicializa el servicio con repositories inyectados o por defecto."""
        self.events_repo = events_repo or StripeEventsRepository()
        self.billing_repo = billing_repo or BillingRepository()
        self.notifications_service = notifications_service or NotificationService()
        self.institutions_repo = institutions_repo or InstitutionsRepository()

    def _notify(
        self,
        institucion_id: Optional[int],
        suscripcion_id: Optional[int],
        event_id: str,
        tipo: str,
        asunto: str,
        contenido: str,
    ) -> None:
        """Envía una notificación automática al `email_contacto` de la institución.

        Parámetros:
        - `institucion_id`: institución destino; si es None no hace nada.
        - `suscripcion_id`: suscripción asociada (opcional, para trazabilidad).
        - `event_id`: id del evento Stripe; se usa en la clave de idempotencia
          `stripe-{event_id}-{tipo}` para evitar notificaciones duplicadas.
        - `tipo`: tipo de notificación (p. ej. `SUBSCRIPTION_CANCELED`).
        - `asunto`/`contenido`: contenido del mensaje (texto plano y HTML).

        Efectos secundarios: lectura de institución, envío vía
        `NotificationService.send_automated`. Los errores se registran y se
        absorben (fallo suave) para no romper el webhook.
        """
        try:
            destinatario = None
            if institucion_id is not None:
                institution = self.institutions_repo.get_institucion(institucion_id)
                destinatario = (institution or {}).get("email_contacto")
                if destinatario:
                    self.notifications_service.send_automated(
                        institucion_id,
                        destinatario=destinatario,
                        asunto=asunto,
                        contenido=contenido,
                        contenido_texto=contenido,
                        tipo=tipo,
                        suscripcion_id=suscripcion_id,
                        clave_idempotencia=f"stripe-{event_id}-{tipo}",
                    )
            self._enviar_copia_plataforma(
                institucion_id,
                suscripcion_id=suscripcion_id,
                tipo=tipo,
                asunto=asunto,
                contenido=contenido,
                contenido_texto=contenido,
                clave_base=f"stripe-{event_id}-{tipo}",
                destinatario_institucional=destinatario,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("No se pudo enviar notificación %s para institución %s: %s", tipo, institucion_id, exc)

    def _enviar_copia_plataforma(
        self,
        institucion_id: Optional[int],
        *,
        suscripcion_id: Optional[int],
        tipo: str,
        asunto: str,
        contenido: str,
        contenido_texto: Optional[str],
        clave_base: str,
        destinatario_institucional: Optional[str] = None,
    ) -> None:
        """Envía una copia de la notificación a la casilla de plataforma.

        No duplica si la casilla de plataforma coincide con el destinatario
        institucional. Usa idempotencia propia (`{clave_base}:platform`) y es
        de fallo suave: un error en la copia no afecta el envío institucional.
        """
        destino = (settings.platform_notifications_email or "").strip()
        if not destino:
            return
        if destinatario_institucional and destino.lower() == destinatario_institucional.strip().lower():
            return
        try:
            self.notifications_service.send_automated(
                institucion_id,
                destinatario=destino,
                asunto=asunto,
                contenido=contenido,
                contenido_texto=contenido_texto,
                tipo=tipo,
                suscripcion_id=suscripcion_id,
                clave_idempotencia=f"{clave_base}:platform",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("No se pudo enviar copia de notificación %s a plataforma: %s", tipo, exc)

    def _institution_by_customer(self, stripe_customer_id: Optional[str]) -> Optional[dict]:
        """Resuelve la institución a partir del `customer` de Stripe.

        Retorna el registro de institución o None si no hay id, no existe mapeo
        o la consulta falla (se absorbe la excepción).
        """
        if not stripe_customer_id:
            return None
        try:
            return self.institutions_repo.get_by_customer_id(stripe_customer_id)
        except Exception:
            return None

    def _institution_for_payment(self, payload: dict[str, Any], subscription: Optional[dict] = None) -> Optional[dict]:
        """Determina la institución de un pago/factura.

        Orden de resolución: `metadata.institucion_id` del payload → `institucion_id`
        de la suscripción vinculada → `customer` (payload o suscripción) contra
        `instituciones.stripe_customer_id`. Es la clave del aislamiento por
        institución al generar comprobantes y correos. Retorna None si no encuentra
        ninguna coincidencia.
        """
        metadata = payload.get("metadata") or {}
        institucion_id = metadata.get("institucion_id") or (subscription or {}).get("institucion_id")
        if institucion_id:
            try:
                institution = self.institutions_repo.get_institucion(int(institucion_id))
                if institution:
                    return institution
            except Exception:
                pass
        customer_id = payload.get("customer") or (subscription or {}).get("stripe_customer_id")
        return self._institution_by_customer(customer_id)

    @staticmethod
    def _normalize_timestamp(value: Any) -> Optional[str]:
        """Normaliza timestamps de Stripe (epoch int/float o string) a ISO-8601 UTC.

        Retorna None para valores vacíos; si ya es string lo devuelve tal cual.
        """
        if value is None or value == "":
            return None
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
        return str(value)

    @staticmethod
    def _format_importe(value: Any) -> str:
        """Formatea un importe numérico con separador de miles y 2 decimales.

        Retorna cadena vacía si el valor es vacío y el string original si no es
        convertible a float (presentación del comprobante).
        """
        if value is None or value == "":
            return ""
        try:
            return f"{float(value):,.2f}"
        except (TypeError, ValueError):
            return str(value)

    @staticmethod
    def _format_fecha(value: Any) -> str:
        """Formatea una fecha de pago como `YYYY-MM-DD HH:MM UTC` para el comprobante.

        Si el valor no es parseable como ISO retorna la cadena normalizada sin
        formatear; si está vacío retorna cadena vacía.
        """
        normalized = StripeWebhookService._normalize_timestamp(value)
        if not normalized:
            return ""
        try:
            parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
            return parsed.strftime("%Y-%m-%d %H:%M UTC")
        except ValueError:
            return normalized

    def _retrieve_invoice(self, invoice_id: Optional[str]) -> dict[str, Any]:
        """Recupera el objeto factura desde la API de Stripe (llamada externa).

        Retorna dict vacío si no hay id, si el agente Stripe no está configurado
        o si la llamada falla. Se usa para enriquecer el comprobante en
        `checkout.session.completed` (fechas, número, importe, URLs).
        """
        if not invoice_id:
            return {}
        try:
            service = get_stripe_agent_service()
            if not service.configured:
                return {}
            return service.retrieve_invoice(invoice_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("No se pudo recuperar la factura %s de Stripe: %s", invoice_id, exc)
            return {}

    def _retrieve_receipt_url(self, payment_intent_id: Optional[str]) -> Optional[str]:
        """Obtiene la URL pública del recibo de Stripe para un PaymentIntent.

        Llamada externa de fallo suave: retorna None si no hay id, no está
        configurado Stripe o la consulta falla.
        """
        if not payment_intent_id:
            return None
        try:
            service = get_stripe_agent_service()
            if not service.configured:
                return None
            return service.retrieve_payment_intent_receipt(payment_intent_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("No se pudo recuperar el recibo %s de Stripe: %s", payment_intent_id, exc)
            return None

    def _get_plan(self, plan_id: Optional[int]) -> Optional[dict]:
        """Obtiene el plan de la institución desde billing (fallo suave).

        Retorna None si no hay id, no existe o falla la lectura.
        """
        if not plan_id:
            return None
        try:
            return self.billing_repo.get_plan(plan_id)
        except Exception:
            return None

    def _receipt_data(
        self,
        *,
        institucion: dict,
        pago: dict,
        comprobante: dict,
        plan: Optional[dict],
        stripe_payload: dict,
    ) -> dict[str, str]:
        """Construye el diccionario de variables de plantilla del comprobante.

        Resuelve cada campo con fallbacks en orden comprobante → pago → payload de
        Stripe (p. ej. número, importe, moneda, fecha de pago, URLs de factura/
        recibo). Retorna un mapeo str→str listo para `render_template` o para los
        renderizadores HTML/texto integrados.
        """
        numero = (
            comprobante.get("numero")
            or comprobante.get("referencia_externa")
            or str(comprobante.get("id") or pago.get("id") or "")
        )
        return {
            "institucion_nombre": str(institucion.get("nombre") or ""),
            "numero_comprobante": str(numero),
            "tipo_comprobante": str(comprobante.get("tipo_comprobante") or "COMPROBANTE"),
            "importe": self._format_importe(comprobante.get("importe") or pago.get("importe")),
            "moneda": str(comprobante.get("moneda") or pago.get("moneda") or "USD").upper(),
            "fecha_pago": self._format_fecha(
                comprobante.get("fecha_emision")
                or pago.get("fecha_pago")
                or stripe_payload.get("status_transitions", {}).get("paid_at")
            ),
            "plan_nombre": str((plan or {}).get("nombre") or ""),
            "descripcion": str(pago.get("descripcion") or stripe_payload.get("description") or ""),
            "url_factura": str(stripe_payload.get("hosted_invoice_url") or ""),
            "url_recibo_pdf": str(stripe_payload.get("invoice_pdf") or ""),
            "url_recibo_stripe": str(stripe_payload.get("receipt_url") or ""),
        }

    def _receipt_html(self, data: dict[str, str]) -> str:
        """Renderiza el comprobante en HTML integrado (fallback sin plantilla).

        Escapa todos los valores con `html.escape` (incluidas URLs con `quote=True`)
        para evitar inyección en el correo. Omite filas sin valor.
        """
        rows = [
            ("Comprobante", data.get("numero_comprobante")),
            ("Tipo", data.get("tipo_comprobante")),
            ("Importe", f"{data.get('importe')} {data.get('moneda')}".strip()),
            ("Fecha de pago", data.get("fecha_pago")),
            ("Plan", data.get("plan_nombre")),
            ("Descripción", data.get("descripcion")),
        ]
        rows_html = "".join(
            f"<tr><td style=\"padding:6px 12px;color:#555;\">{html.escape(label)}</td>"
            f"<td style=\"padding:6px 12px;font-weight:600;\">{html.escape(value or '—')}</td></tr>"
            for label, value in rows
            if value
        )
        links = []
        for label, key in (
            ("Ver factura", "url_factura"),
            ("Descargar PDF", "url_recibo_pdf"),
            ("Ver recibo en Stripe", "url_recibo_stripe"),
        ):
            url = data.get(key)
            if url:
                safe_url = html.escape(url, quote=True)
                links.append(f'<p style="margin:8px 0;"><a href="{safe_url}">{html.escape(label)}</a></p>')
        institution = html.escape(data.get("institucion_nombre") or "")
        return (
            "<div style=\"font-family:Arial,Helvetica,sans-serif;max-width:600px;margin:0 auto;color:#222;\">"
            f"<h2 style=\"color:#1f2937;\">Comprobante de pago</h2>"
            f"<p>Hola, confirmamos que recibimos correctamente el pago de <strong>{institution}</strong>.</p>"
            f"<table style=\"border-collapse:collapse;width:100%;background:#f9fafb;border-radius:8px;\">{rows_html}</table>"
            f"{''.join(links)}"
            "<p style=\"margin-top:24px;color:#555;\">Gracias por tu pago.</p>"
            "</div>"
        )

    def _receipt_text(self, data: dict[str, str]) -> str:
        """Renderiza la versión texto plano del comprobante (alternativa al HTML)."""
        lines = [
            "Comprobante de pago",
            "",
            f"Institución: {data.get('institucion_nombre') or '—'}",
            f"Comprobante: {data.get('numero_comprobante') or '—'}",
            f"Tipo: {data.get('tipo_comprobante') or '—'}",
            f"Importe: {data.get('importe')} {data.get('moneda')}".strip(),
            f"Fecha de pago: {data.get('fecha_pago') or '—'}",
        ]
        if data.get("plan_nombre"):
            lines.append(f"Plan: {data['plan_nombre']}")
        if data.get("descripcion"):
            lines.append(f"Descripción: {data['descripcion']}")
        for label, key in (
            ("Ver factura", "url_factura"),
            ("Descargar PDF", "url_recibo_pdf"),
            ("Ver recibo en Stripe", "url_recibo_stripe"),
        ):
            if data.get(key):
                lines.append(f"{label}: {data[key]}")
        lines.extend(["", "Gracias por tu pago."])
        return "\n".join(lines)

    def _render_receipt(self, institucion_id: int, data: dict[str, str]) -> tuple[str, str]:
        """Resuelve asunto y cuerpo del comprobante usando plantilla o fallback.

        Busca la plantilla activa `PAYMENT_RECEIPT` con precedencia institucional
        sobre global (`templates_repo.get_template`). Si no existe o falla el
        render, retorna asunto `Comprobante de pago` y el HTML integrado.
        Retorna `(asunto, contenido_html)`.
        """
        template = None
        try:
            template = self.notifications_service.templates_repo.get_template("PAYMENT_RECEIPT", institucion_id)
        except Exception:
            template = None
        if template:
            try:
                asunto, contenido = self.notifications_service.render_template(template, data)
                return asunto or "Comprobante de pago", contenido or self._receipt_html(data)
            except Exception as exc:  # noqa: BLE001
                logger.warning("No se pudo renderizar la plantilla PAYMENT_RECEIPT: %s", exc)
        return "Comprobante de pago", self._receipt_html(data)

    def _send_payment_receipt(
        self,
        *,
        institucion: Optional[dict],
        suscripcion_id: Optional[int],
        pago: dict,
        comprobante: dict,
        plan: Optional[dict],
        stripe_payload: dict,
    ) -> None:
        """Envía el correo de comprobante de pago al `email_contacto` institucional.

        Arma los datos del comprobante, renderiza asunto/HTML/texto y llama a
        `NotificationService.send_automated` con tipo `PAYMENT_SUCCESS` e
        idempotencia `payment-receipt-{comprobante_id | pago_id}` (garantiza un solo
        correo por comprobante aunque lleguen varios eventos). No envía nada si falta
        institución o email; todos los errores se registran y se absorben.
        """
        try:
            if not institucion:
                return
            institucion_id = institucion.get("id")
            destinatario = institucion.get("email_contacto")
            if not institucion_id:
                return
            data = self._receipt_data(
                institucion=institucion,
                pago=pago,
                comprobante=comprobante,
                plan=plan,
                stripe_payload=stripe_payload,
            )
            asunto, contenido = self._render_receipt(institucion_id, data)
            clave_base = f"payment-receipt-{comprobante.get('id') or pago.get('id')}"
            if destinatario:
                self.notifications_service.send_automated(
                    institucion_id,
                    destinatario=destinatario,
                    asunto=asunto,
                    contenido=contenido,
                    contenido_texto=self._receipt_text(data),
                    tipo="PAYMENT_SUCCESS",
                    suscripcion_id=suscripcion_id,
                    clave_idempotencia=clave_base,
                )
            else:
                logger.warning("Institución sin email_contacto; no se envía comprobante de pago (institución=%s)", institucion_id)
            self._enviar_copia_plataforma(
                institucion_id,
                suscripcion_id=suscripcion_id,
                tipo="PAYMENT_SUCCESS",
                asunto=asunto,
                contenido=contenido,
                contenido_texto=self._receipt_text(data),
                clave_base=clave_base,
                destinatario_institucional=destinatario,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("No se pudo enviar el comprobante de pago: %s", exc)

    def _ensure_comprobante(
        self,
        *,
        institucion: dict,
        pago: dict,
        referencia: str,
        numero: Optional[str],
        tipo_comprobante: str,
        importe: Optional[float],
        moneda: str,
        fecha_emision: Optional[str],
    ) -> dict:
        """Obtiene o crea el comprobante asociado a una referencia externa.

        Idempotencia por `referencia_externa` (p. ej. id de factura de Stripe):
        si ya existe un comprobante con esa referencia lo retorna; si no, lo crea
        en estado `COMPLETED` vinculado al pago y la institución. Retorna el
        registro del comprobante.
        """
        comprobante = self.billing_repo.get_comprobante_by_referencia(referencia)
        if comprobante:
            return comprobante
        return self.billing_repo.create_comprobante(
            institucion_id=institucion.get("id"),
            pago_id=pago["id"],
            tipo_comprobante=tipo_comprobante,
            numero=str(numero) if numero else None,
            estado="COMPLETED",
            importe=importe,
            moneda=moneda,
            referencia_externa=referencia,
            fecha_emision=fecha_emision,
        )

    def register_event(self, stripe_event_id: str, event_type: str, payload: dict[str, Any]) -> dict:
        """Registra el evento en `stripe_eventos` con idempotencia por id.

        Si el `stripe_event_id` ya existe retorna el registro almacenado (sin
        sobrescribir su estado); si no, lo crea con `procesado=False`.
        """
        existing = self.events_repo.get_event(stripe_event_id)
        if existing:
            return existing
        return self.events_repo.create_event(stripe_event_id, event_type, payload, procesado=False)

    def handle_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Punto de entrada para un evento Stripe ya verificado.

        Flujo: registra el evento (idempotente) → si ya estaba `procesado`
        devuelve `{"status": "already_processed"}` → despacha al handler según
        `event["type"]` → marca `procesado`. Si el handler lanza una excepción,
        marca el evento como `failed` con el mensaje y propaga la excepción para
        que Stripe reintente. Eventos de tipos no mapeados se marcan procesados
        sin efectos de negocio. Retorna `{"status", "event_id"}`.
        """
        event_id = event["id"]
        event_type = event["type"]
        stored = self.register_event(event_id, event_type, event)
        if stored.get("procesado"):
            return {"status": "already_processed", "event_id": event_id}

        try:
            handler = self._handlers().get(event_type)
            if handler:
                handler(event)
            self.events_repo.mark_processed(event_id)
            return {"status": "processed", "event_id": event_id}
        except Exception as exc:
            self.events_repo.mark_failed(event_id, str(exc))
            raise

    def _handlers(self) -> dict[str, Any]:
        """Tabla de despacho tipo de evento Stripe → método manejador.

        - `customer.subscription.*`: sincroniza snapshot de suscripción, historial y
          notificaciones de cancelación/expiración/cambio de plan.
        - `invoice.payment_succeeded`: persiste factura, genera comprobante y envía
          recibo si quedó `COMPLETED`.
        - `invoice.payment_failed`: marca la suscripción `PENDING_PAYMENT`, registra
          historial y notifica pago rechazado.
        - `checkout.session.completed`: persiste el pago, activa la suscripción y, si
          `payment_status == paid`, crea comprobante y envía recibo.
        """
        return {
            "customer.subscription.created": self._handle_subscription_event,
            "customer.subscription.updated": self._handle_subscription_event,
            "customer.subscription.deleted": self._handle_subscription_event,
            "invoice.payment_succeeded": self._handle_invoice_event,
            "invoice.payment_failed": self._handle_invoice_event,
            "checkout.session.completed": self._handle_checkout_event,
        }

    def _handle_subscription_event(self, event: dict[str, Any]) -> None:
        """Procesa `customer.subscription.created|updated|deleted`.

        Efectos: captura estado/plan previos, hace upsert del snapshot desde Stripe
        en `suscripciones`, y si cambió el estado o el plan registra una fila de
        `suscripcion_historial` (`SUBSCRIPTION_UPDATED`). Luego notifica según el
        estado resultante (`CANCELLED` → `SUBSCRIPTION_CANCELED`, `EXPIRED` →
        `SUBSCRIPTION_EXPIRED`) y cambio de plan (`PLAN_CHANGED`). Historial y
        notificaciones son de fallo suave (try/except silencioso); el upsert del
        snapshot es la operación principal.
        """
        obj = event.get("data", {}).get("object", {})
        stripe_subscription_id = obj.get("id")
        stripe_customer_id = obj.get("customer")
        if not stripe_subscription_id:
            return
        # Capture previous state for history
        existing = self.billing_repo.get_subscription_by_stripe_id(stripe_subscription_id) if hasattr(self.billing_repo, 'get_subscription_by_stripe_id') else None
        estado_anterior = existing.get("estado") if existing else None
        plan_anterior_id = existing.get("plan_id") if existing else None
        self.billing_repo.upsert_stripe_subscription_snapshot(
            stripe_subscription_id=stripe_subscription_id,
            stripe_customer_id=stripe_customer_id,
            payload=obj,
        )
        # Write history if state changed
        try:
            updated = self.billing_repo.get_subscription_by_stripe_id(stripe_subscription_id)
            if updated and (updated.get("estado") != estado_anterior or updated.get("plan_id") != plan_anterior_id):
                self.billing_repo.create_suscripcion_historial(
                    suscripcion_id=updated.get("id"),
                    tipo_evento=history_event_type(
                        estado_anterior=estado_anterior,
                        estado_nuevo=updated.get("estado"),
                        plan_anterior_id=plan_anterior_id,
                        plan_nuevo_id=updated.get("plan_id"),
                    ),
                    estado_anterior=estado_anterior,
                    estado_nuevo=updated.get("estado"),
                    plan_anterior_id=plan_anterior_id,
                    plan_nuevo_id=updated.get("plan_id"),
                    descripcion=f"Evento Stripe: {event.get('type')}",
                )
        except Exception:
            pass
        # Notificaciones automáticas
        try:
            updated = self.billing_repo.get_subscription_by_stripe_id(stripe_subscription_id)
            if updated:
                institution = self._institution_by_customer(stripe_customer_id)
                inst_id = (institution or {}).get("id")
                sid = updated.get("id")
                estado = updated.get("estado")
                if estado == "CANCELLED":
                    self._notify(inst_id, sid, event["id"], "SUBSCRIPTION_CANCELED", "Suscripción cancelada", "Tu suscripción fue cancelada.")
                elif estado == "EXPIRED":
                    self._notify(inst_id, sid, event["id"], "SUBSCRIPTION_EXPIRED", "Suscripción expirada", "Tu suscripción expiró.")
                if updated.get("plan_id") != plan_anterior_id:
                    self._notify(inst_id, sid, event["id"], "PLAN_CHANGED", "Plan cambiado", "Tu plan fue actualizado.")
        except Exception:
            pass

    def _handle_invoice_event(self, event: dict[str, Any]) -> None:
        """Procesa `invoice.payment_succeeded` y `invoice.payment_failed`.

        Primero hace upsert idempotente de la factura como pago
        (`upsert_stripe_invoice_snapshot`). Si el resultado quedó `COMPLETED`
        (pago exitoso), resuelve la institución por metadata/customer, asegura el
        comprobante tipo `FACTURA` (idempotente por id/número de factura) y envía el
        correo de comprobante (fallo suave). Si es `invoice.payment_failed` (o factura
        `open` impaga), marca la suscripción como `PENDING_PAYMENT`, registra
        historial `PAYMENT_FAILED` y notifica `PAYMENT_FAILED`. Ninguno de los
        bloques auxiliares aborta el webhook.
        """
        obj = event.get("data", {}).get("object", {})
        result = self.billing_repo.upsert_stripe_invoice_snapshot(payload=obj)
        # Si la factura quedó pagada (COMPLETED): comprobante idempotente + correo de recibo.
        # If completed, create receipt and send the payment receipt email
        try:
            if result and result.get("estado") == "COMPLETED" and result.get("id"):
                sub_id = obj.get("subscription")
                sub = self.billing_repo.get_subscription_by_stripe_id(sub_id) if sub_id else None
                institucion = self._institution_for_payment(obj, sub)
                if institucion:
                    # La referencia externa es el id de factura Stripe; asegura un único comprobante por factura.
                    referencia = str(obj.get("id") or obj.get("number") or f"invoice-{result['id']}")
                    fecha_emision = self._normalize_timestamp(obj.get("status_transitions", {}).get("paid_at"))
                    comprobante = self._ensure_comprobante(
                        institucion=institucion,
                        pago=result,
                        referencia=referencia,
                        numero=obj.get("number") or obj.get("id"),
                        tipo_comprobante="FACTURA",
                        importe=result.get("importe") or from_stripe_amount(obj.get("amount_paid") or 0, obj.get("currency") or "usd"),
                        moneda=(obj.get("currency") or "usd").upper(),
                        fecha_emision=fecha_emision,
                    )
                    self._send_payment_receipt(
                        institucion=institucion,
                        suscripcion_id=sub.get("id") if sub else None,
                        pago=result,
                        comprobante=comprobante,
                        plan=self._get_plan((sub or {}).get("plan_id")),
                        stripe_payload=obj,
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Error generando comprobante/correo para factura %s: %s", obj.get("id"), exc)
        # On payment failed, mark subscription PENDING_PAYMENT
        try:
            if obj.get("status") == "open" and obj.get("collection_method") != "charge_automatically":
                pass  # not a failure
            if obj.get("status") == "uncollectible" or obj.get("billing_reason") == "subscription_cycle":
                # Check if failed explicitly (status transition)
                pass
            # Better: detect payment_failed event specifically (invoice.payment_failed)
            # In this handler event_type is invoice.payment_failed when called; update sub if subscription references exist
            # Pago rechazado: la suscripción pasa a PENDING_PAYMENT solo si no lo estaba ya (idempotencia).
            sub_stripe_id = obj.get("subscription")
            if sub_stripe_id and (event.get("type") == "invoice.payment_failed" or obj.get("status") == "open" and obj.get("paid") is False):
                sub = self.billing_repo.get_subscription_by_stripe_id(sub_stripe_id)
                if sub and sub.get("estado") != "PENDING_PAYMENT":
                    self.billing_repo.update_subscription_stripe_refs(sub["id"], estado="PENDING_PAYMENT")
                    # History
                    self.billing_repo.create_suscripcion_historial(
                        suscripcion_id=sub["id"],
                        tipo_evento="PAYMENT_FAILED",
                        estado_anterior=sub.get("estado"),
                        estado_nuevo="PENDING_PAYMENT",
                        descripcion=f"Invoice {obj.get('id')} failed",
                    )
                    self._notify(sub.get("institucion_id"), sub["id"], event["id"], "PAYMENT_FAILED", "Pago rechazado", "Tu pago no pudo procesarse. Revisa tu método de pago.")
        except Exception:
            pass

    def _handle_checkout_event(self, event: dict[str, Any]) -> None:
        """Procesa `checkout.session.completed`.

        Evita duplicar el pago buscando por `checkout_session_id`; si no existe hace
        upsert del snapshot de la sesión. Si la sesión tiene `subscription` y no está
        `ACTIVE`, la activa (`auto_renovacion=True`) y registra historial
        `CHECKOUT_COMPLETED`. Luego, solo si `payment_status == "paid"` y hay pago,
        enriquece con la factura (llamada externa a Stripe), marca el pago
        `COMPLETED`, resuelve institución, asegura comprobante (`FACTURA` si hay
        factura, `CONFIRMACION_PAGO` si no) y envía el recibo. Errores de este
        bloque se registran y se absorben.
        """
        obj = event.get("data", {}).get("object", {})
        session_id = obj.get("id")

        # Avoid duplicating pago if already processed by same checkout session
        pago = None
        try:
            pago = self.billing_repo.get_pago_by_checkout_session(session_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("No se pudo buscar el pago del checkout %s: %s", session_id, exc)
        if pago is None:
            pago = self.billing_repo.upsert_stripe_checkout_snapshot(payload=obj)

        # Activate subscription if linked
        sub_id = obj.get("subscription")
        sub = self.billing_repo.get_subscription_by_stripe_id(sub_id) if sub_id else None
        if sub and sub.get("estado") != "ACTIVE":
            self.billing_repo.update_subscription_stripe_refs(
                sub["id"],
                estado="ACTIVE",
                auto_renovacion=True,
            )
            # History
            try:
                self.billing_repo.create_suscripcion_historial(
                    suscripcion_id=sub["id"],
                    tipo_evento="ACTIVATED",
                    estado_anterior=sub.get("estado"),
                    estado_nuevo="ACTIVE",
                    descripcion=f"Checkout session completed: {session_id}",
                )
            except Exception:
                pass

        if not pago or (obj.get("payment_status") or "").lower() != "paid":
            return

        try:
            invoice_obj = self._retrieve_invoice(obj.get("invoice"))
            fecha_pago = self._normalize_timestamp(
                invoice_obj.get("status_transitions", {}).get("paid_at")
                or obj.get("created")
                or datetime.now(timezone.utc).timestamp()
            )
            updated_pago = self.billing_repo.update_pago(
                pago["id"], estado="COMPLETED", fecha_pago=fecha_pago
            ) or {**pago, "estado": "COMPLETED", "fecha_pago": fecha_pago}
            # Resolución de institución con datos combinados factura+sesión y fallback por customer.
            institucion = self._institution_for_payment({**invoice_obj, **obj}, sub)
            if not institucion:
                return
            referencia = str(invoice_obj.get("id") or obj.get("invoice") or session_id)
            numero = (
                invoice_obj.get("number")
                or obj.get("invoice")
                or obj.get("payment_intent")
                or session_id
            )
            importe = invoice_obj.get("amount_paid")
            if importe is None:
                importe = obj.get("amount_total")
            comprobante = self._ensure_comprobante(
                institucion=institucion,
                pago=updated_pago,
                referencia=referencia,
                numero=numero,
                tipo_comprobante="FACTURA" if invoice_obj else "CONFIRMACION_PAGO",
                importe=from_stripe_amount(importe, (invoice_obj.get("currency") or obj.get("currency") or "usd")) if importe is not None else updated_pago.get("importe"),
                moneda=(invoice_obj.get("currency") or obj.get("currency") or "usd").upper(),
                fecha_emision=fecha_pago,
            )
            # Sin objeto factura, se busca la URL del recibo del PaymentIntent como alternativa.
            stripe_payload = {**invoice_obj, **obj}
            if not invoice_obj:
                stripe_payload["receipt_url"] = self._retrieve_receipt_url(obj.get("payment_intent"))
            self._send_payment_receipt(
                institucion=institucion,
                suscripcion_id=sub.get("id") if sub else None,
                pago=updated_pago,
                comprobante=comprobante,
                plan=self._get_plan((sub or {}).get("plan_id")),
                stripe_payload=stripe_payload,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Error generando comprobante/correo del checkout %s: %s", session_id, exc)
