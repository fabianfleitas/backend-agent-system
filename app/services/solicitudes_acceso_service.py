"""Servicio de solicitudes públicas de acceso a la plataforma.

Responsabilidades:
- Aplicar el honeypot (`empresa`) para descartar envíos de bots.
- Persistir la solicitud en `solicitudes_acceso` con estado `PENDIENTE`.
- Notificar por correo a la casilla configurada en `SOLICITUDES_EMAIL` con fallo
  suave (la persistencia no depende del envío).

Invariantes:
- Endpoint público sin autenticación: el servicio no debe exponer datos internos
  ni confiar en campos de control del cliente (el estado siempre lo fija el
  servidor).
- La solicitud se guarda aunque el correo de aviso falle; el aviso usa
  idempotencia por `solicitud-acceso:{id}`.
- El HTML del aviso escapa el contenido para evitar inyección desde campos del
  formulario público.
- El aviso por correo no muestra el `origen` de la solicitud: ese dato se
  conserva en la base y en la auditoría, pero no es útil para quien revisa el
  correo.
"""
from __future__ import annotations

import html
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.core.config import settings
from app.repositories.solicitudes_acceso_repository import SolicitudesAccesoRepository
from app.services.notification_service import NotificationService

logger = logging.getLogger(__name__)


class SolicitudAccesoService:
    """Gestiona la creación y notificación de solicitudes de acceso públicas."""

    def __init__(
        self,
        repo: Optional[SolicitudesAccesoRepository] = None,
        notifier: Optional[NotificationService] = None,
    ) -> None:
        # Repositorio/notificador inyectables para pruebas.
        self.repo = repo or SolicitudesAccesoRepository()
        self.notifier = notifier or NotificationService()

    def es_posible_bot(self, empresa: Optional[str]) -> bool:
        """El campo trampa `empresa` debe llegar vacío; si trae algo, es un bot."""
        return bool((empresa or "").strip())

    def crear(self, payload: Any, origen: str = "desconocido") -> Optional[dict]:
        """Persiste la solicitud. Devuelve None si el honeypot detectó un bot."""
        # Honeypot: un humano no ve ni completa el campo `empresa`.
        if self.es_posible_bot(getattr(payload, "empresa", None)):
            logger.info("Solicitud de acceso descartada por honeypot")
            return None

        # El estado lo controla el servidor (siempre PENDIENTE); el cliente no lo envía.
        solicitud = self.repo.create(
            {
                "institucion_nombre": payload.institucion_nombre,
                "persona_contacto": payload.persona_contacto,
                "email": payload.email,
                "telefono": payload.telefono,
                "cantidad_usuarios_estimada": payload.cantidad_usuarios_estimada,
                "perfil_solicitado": payload.perfil_solicitado,
                "mensaje": payload.mensaje,
                "estado": "PENDIENTE",
                "origen": origen,
            }
        )
        self._avisar(solicitud)
        return solicitud

    def _avisar(self, solicitud: dict) -> None:
        """El aviso por correo falla suave: la solicitud ya quedó persistida."""
        destino = (
            settings.platform_notifications_email or settings.solicitudes_email or ""
        ).strip()
        if not destino:
            logger.info("PLATFORM_NOTIFICATIONS_EMAIL no configurado; no se envía aviso de solicitud")
            return

        institucion = solicitud.get("institucion_nombre") or "(sin nombre)"
        asunto = f"Nueva solicitud de acceso: {institucion}"
        texto = self._cuerpo_texto(solicitud)
        try:
            # Clave de idempotencia por solicitud para no duplicar avisos ante reintentos.
            self.notifier.send_automated(
                None,
                destinatario=destino,
                asunto=asunto,
                contenido=self._cuerpo_html(solicitud),
                contenido_texto=texto,
                tipo="SYSTEM",
                clave_idempotencia=f"solicitud-acceso:{solicitud.get('id')}",
            )
        except Exception:  # noqa: BLE001
            # Fallo suave: nunca debe revertir ni interrumpir la solicitud ya guardada.
            logger.exception("No se pudo enviar el aviso de la solicitud de acceso")

    @staticmethod
    def _filas(solicitud: dict) -> list[tuple[str, Any]]:
        """Filas `Etiqueta: valor` del aviso, sin campos vacíos ni el origen.

        La institución y el mensaje no van aquí: en el HTML se muestran aparte
        (titular y bloque de mensaje), y en texto plano los agrega
        `_cuerpo_texto`.
        """
        campos = [
            ("Persona de contacto", solicitud.get("persona_contacto")),
            ("Correo", solicitud.get("email")),
            ("Teléfono", solicitud.get("telefono")),
            ("Usuarios estimados", solicitud.get("cantidad_usuarios_estimada")),
            ("Perfil solicitado", solicitud.get("perfil_solicitado")),
            ("Fecha de recepción", SolicitudAccesoService._fecha_recepcion(solicitud)),
        ]
        return [(etiqueta, valor) for etiqueta, valor in campos if valor not in (None, "")]

    @classmethod
    def _cuerpo_texto(cls, solicitud: dict) -> str:
        """Arma el cuerpo en texto plano del aviso omitiendo campos vacíos.

        Retorna el listado de `Etiqueta: valor` separado por saltos de línea, o
        un texto por defecto si no hay datos.
        """
        campos = [
            ("Institución", solicitud.get("institucion_nombre")),
            *cls._filas(solicitud),
            ("Mensaje", solicitud.get("mensaje")),
        ]
        lineas = [f"{etiqueta}: {valor}" for etiqueta, valor in campos if valor not in (None, "")]
        return "\n".join(lineas) or "Solicitud sin datos."

    @classmethod
    def _cuerpo_html(cls, solicitud: dict) -> str:
        """Arma el aviso como una tarjeta HTML con estilos en línea.

        Los clientes de correo descartan `<style>` y buena parte de CSS moderno,
        por eso se usan tablas y estilos en línea. Todos los valores provienen
        del formulario público y se escapan antes de insertarlos.
        """
        institucion = html.escape(solicitud.get("institucion_nombre") or "(sin nombre)")
        filas = []
        for etiqueta, valor in cls._filas(solicitud):
            texto = html.escape(str(valor))
            if etiqueta == "Correo":
                celda = f'<a href="mailto:{html.escape(str(valor), quote=True)}" style="color:#345A7D;">{texto}</a>'
            elif etiqueta == "Teléfono":
                celda = f'<a href="tel:{html.escape(str(valor), quote=True)}" style="color:#345A7D;">{texto}</a>'
            else:
                celda = texto
            filas.append(
                f'<tr><td style="padding:8px 12px;color:#696F78;font-size:13px;width:38%;">{html.escape(etiqueta)}</td>'
                f'<td style="padding:8px 12px;font-weight:600;">{celda}</td></tr>'
            )
        mensaje = solicitud.get("mensaje")
        bloque_mensaje = (
            '<h2 style="margin:24px 0 8px;font-size:14px;color:#182734;">Mensaje del solicitante</h2>'
            '<p style="margin:0;padding:12px 16px;background:#F0FBFA;border-left:3px solid #207E7A;'
            'font-style:italic;white-space:pre-wrap;">' + html.escape(str(mensaje)) + "</p>"
            if mensaje not in (None, "")
            else ""
        )
        return (
            '<div style="font-family:Arial,Helvetica,sans-serif;max-width:600px;margin:0 auto;padding:24px 12px;color:#182734;">'
            '<div style="background:#345A7D;border-radius:8px 8px 0 0;padding:20px 24px;">'
            '<p style="margin:0;color:#E7F4FF;font-size:12px;letter-spacing:2px;text-transform:uppercase;">Voxia</p>'
            '<h1 style="margin:6px 0 0;font-size:22px;color:#FFFFFF;">Nueva solicitud de acceso</h1>'
            "</div>"
            '<div style="background:#FFFFFF;border:1px solid #E5E8EC;border-top:none;border-radius:0 0 8px 8px;padding:24px;">'
            f'<p style="margin:0 0 16px;font-size:16px;line-height:1.5;">Recibiste una solicitud de <strong>{institucion}</strong>.</p>'
            f'<table role="presentation" style="border-collapse:collapse;width:100%;background:#F7F8FA;">{"".join(filas)}</table>'
            f"{bloque_mensaje}"
            "</div>"
            '<p style="margin:16px 0 0;color:#838991;font-size:12px;text-align:center;">'
            "Mensaje automático generado por Voxia.</p>"
            "</div>"
        )

    @staticmethod
    def _fecha_recepcion(solicitud: dict) -> str:
        """Formatea `created_at` como `dd/mm/aaaa HH:MM UTC`, o "" si no hay dato.

        `created_at` llega en UTC desde Supabase; si el valor no se puede
        interpretar se muestra tal cual para no perder la referencia.
        """
        valor = str(solicitud.get("created_at") or "").strip()
        if not valor:
            return ""
        try:
            momento = datetime.fromisoformat(valor.replace("Z", "+00:00"))
        except ValueError:
            return valor
        if momento.tzinfo is None:
            momento = momento.replace(tzinfo=timezone.utc)
        return momento.astimezone(timezone.utc).strftime("%d/%m/%Y %H:%M UTC")
