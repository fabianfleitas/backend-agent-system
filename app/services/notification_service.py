"""Servicio de notificaciones por correo (SMTP) y registro en `notificaciones`.

Responsabilidades:
- Resolver configuración SMTP con precedencia institucional > global
  (`_get_smtp_config`); un admin institucional actualiza la de su institución
  y el platform admin actualiza la configuración global (`institucion_id` NULL).
- Renderizar plantillas de correo sustituyendo placeholders `{{ variable }}`.
- Enviar correos registrando cada notificación en Supabase con estados
  PENDING -> SENT/FAILED y soporte de idempotencia por `clave_idempotencia`.
- Ofrecer `send_email` (con `AuthContext`), `send_automated` (sin auth, p. ej.
  desde el webhook de Stripe) y `send_test`.

Invariantes:
- Aislamiento: un admin institucional opera solo sobre su institución; el
  platform admin no tiene institución propia (inst=None, config global).
- La idempotencia se verifica antes de crear/enviar: si la clave ya existe se
  devuelve la notificación existente sin reenviar.
- El fallo SMTP no lanza excepción: se persiste estado FAILED con el motivo.
- El password SMTP se lee de `password_secret_ref` (o fallback `settings.smtp_password`).
"""
from __future__ import annotations

import re
import smtplib
from email.message import EmailMessage
from datetime import datetime, timezone
from typing import Optional

from app.core.config import settings
from app.core.security import AuthContext
from app.repositories.notifications_repository import NotificationsRepository
from app.repositories.smtp_config_repository import SmtpConfigRepository
from app.repositories.email_template_repository import EmailTemplateRepository


class NotificationService:
    """Orquesta plantillas, SMTP y persistencia de notificaciones."""

    def __init__(
        self,
        notifications_repo: Optional[NotificationsRepository] = None,
        smtp_repo: Optional[SmtpConfigRepository] = None,
        templates_repo: Optional[EmailTemplateRepository] = None,
    ) -> None:
        """Inyecta repositorios de notificaciones, config SMTP y plantillas."""
        self.notifications_repo = notifications_repo or NotificationsRepository()
        self.smtp_repo = smtp_repo or SmtpConfigRepository()
        self.templates_repo = templates_repo or EmailTemplateRepository()

    def _institution_id(self, auth: Optional[AuthContext]) -> Optional[int]:
        """Extrae la institución del actor; platform admin o auth None => None."""
        if auth is not None and not auth.is_platform_admin:
            return auth.institucion_id
        return None

    def _get_smtp_config(self, institucion_id: Optional[int]) -> Optional[dict]:
        """Config SMTP institucional con fallback a la configuración global (None)."""
        return self.smtp_repo.get_config(institucion_id) or self.smtp_repo.get_config(None)

    def get_smtp_config(self, auth: Optional[AuthContext] = None) -> Optional[dict]:
        """Devuelve la config SMTP efectiva para el actor (inst > global)."""
        return self._get_smtp_config(self._institution_id(auth))

    def update_smtp_config(self, auth: AuthContext, payload) -> dict:
        """Crea/actualiza la configuración SMTP que corresponde al actor.

        Un admin institucional escribe la configuración de su institución; el
        platform admin (sin institución) escribe la configuración global
        (`institucion_id` NULL), usada como fallback por las instituciones que
        no tienen SMTP propio. Efecto secundario: upsert en `smtp_config`.
        Retorna la config guardada.
        """
        inst = self._institution_id(auth)
        password = getattr(payload, "password", None)
        return self.smtp_repo.upsert(
            inst,
            servidor=payload.servidor,
            puerto=payload.puerto,
            cifrado=payload.cifrado,
            usuario=payload.usuario,
            password_secret_ref=password,
            correo_remitente=payload.correo_remitente,
            nombre_remitente=payload.nombre_remitente,
            timeout_segundos=payload.timeout_segundos,
            activo=payload.activo,
        )

    def list_notifications(self, auth: AuthContext) -> list[dict]:
        """Lista notificaciones de la institución del actor ([] si no aplica)."""
        inst = self._institution_id(auth)
        if inst is None:
            return []
        return self.notifications_repo.list_by_institution(inst)

    def render_template(self, template: dict, data: dict) -> tuple[str, str]:
        """Renderiza asunto y contenido reemplazando `{{ clave }}` por `data[clave]`.

        Si una variable no existe en `data`, se deja el placeholder original
        (m.group(0)) para no perder la señal de plantilla incompleta.
        Devuelve `(asunto, contenido)` usando HTML o, si falta, texto plano.
        """
        def _fill(value: str) -> str:
            return re.sub(r"{{\s*([a-zA-Z0-9_]+)\s*}}", lambda m: str(data.get(m.group(1), m.group(0))), value or "")

        asunto = _fill(template.get("asunto") or "")
        contenido = _fill(template.get("contenido_html") or template.get("contenido_texto") or "")
        return asunto, contenido

    def _resolve_password(self, config: dict) -> Optional[str]:
        """Obtiene el password SMTP de la config o cae al valor de settings."""
        return (config.get("password_secret_ref") or "") or settings.smtp_password

    def _send_smtp(self, config: dict, to: str, subject: str, html: Optional[str], text: Optional[str]) -> None:
        """Envía un correo vía smtplib usando la config SMTP indicada.

        Soporta cifrado SSL (implicito) o STARTTLS/TLS; hace login solo si hay
        usuario y password. Cierra la conexión en `finally` sin enmascarar el
        error original. Propaga excepciones de red/autenticación al caller
        (`_send_email` las captura).
        """
        password = self._resolve_password(config)
        servidor = config["servidor"]
        puerto = int(config.get("puerto") or 587)
        cifrado = (config.get("cifrado") or "STARTTLS").upper()
        timeout = int(config.get("timeout_segundos") or 30)
        remitente = config["correo_remitente"]
        nombre = config.get("nombre_remitente")

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"{nombre} <{remitente}>" if nombre else remitente
        msg["To"] = to
        msg.set_content(text or "")
        if html:
            msg.add_alternative(html, subtype="html")

        if cifrado == "SSL":
            server = smtplib.SMTP_SSL(servidor, puerto, timeout=timeout)
        else:
            server = smtplib.SMTP(servidor, puerto, timeout=timeout)
        try:
            if cifrado in ("STARTTLS", "TLS"):
                server.starttls()
            usuario = config.get("usuario")
            if usuario and password:
                server.login(usuario, password)
            server.send_message(msg)
        finally:
            # Si el servidor ya cortó la conexión (p. ej. tras rechazar el login),
            # quit() lanza SMTPServerDisconnected("please run connect() first") y
            # taparía el error real de autenticación/red.
            try:
                server.quit()
            except Exception:  # noqa: BLE001
                server.close()

    def send_email(
        self,
        auth: AuthContext,
        *,
        destinatario: str,
        asunto: str,
        contenido: str,
        contenido_texto: Optional[str] = None,
        tipo: str = "SYSTEM",
        suscripcion_id: Optional[int] = None,
        clave_idempotencia: Optional[str] = None,
    ) -> dict:
        """Envía un correo en nombre de la institución del actor autenticado.

        Delega en `_send_email` con `institucion_id` derivado de `auth`.
        Retorna la fila de notificación resultante (SENT/FAILED o existente).
        """
        return self._send_email(
            self._institution_id(auth),
            destinatario=destinatario,
            asunto=asunto,
            contenido=contenido,
            contenido_texto=contenido_texto,
            tipo=tipo,
            suscripcion_id=suscripcion_id,
            clave_idempotencia=clave_idempotencia,
        )

    def send_automated(
        self,
        institucion_id: Optional[int],
        *,
        destinatario: str,
        asunto: str,
        contenido: str,
        contenido_texto: Optional[str] = None,
        tipo: str = "SYSTEM",
        suscripcion_id: Optional[int] = None,
        clave_idempotencia: Optional[str] = None,
    ) -> dict:
        """Envío sin auth (p. ej. desde webhook Stripe)."""
        return self._send_email(
            institucion_id,
            destinatario=destinatario,
            asunto=asunto,
            contenido=contenido,
            contenido_texto=contenido_texto,
            tipo=tipo,
            suscripcion_id=suscripcion_id,
            clave_idempotencia=clave_idempotencia,
        )

    def _send_email(
        self,
        institucion_id: Optional[int],
        *,
        destinatario: str,
        asunto: str,
        contenido: str,
        contenido_texto: Optional[str] = None,
        tipo: str = "SYSTEM",
        suscripcion_id: Optional[int] = None,
        clave_idempotencia: Optional[str] = None,
    ) -> dict:
        """Implementación común de envío: idempotencia, registro, SMTP y estado final.

        Flujo:
        1. Si viene `clave_idempotencia` y ya existe una notificación con esa
           clave, la retorna sin reenviar (idempotencia para webhooks/reintentos).
        2. Crea la notificación en estado PENDING en Supabase.
        3. Si no hay config SMTP activa la marca FAILED ("SMTP no configurado o
           inactivo").
        4. Intenta el envío SMTP; en éxito marca SENT con timestamp UTC; ante
           excepción marca FAILED con el error y retorna la notificación fallida.
        """
        if clave_idempotencia:
            existing = self.notifications_repo.get_by_idempotency(clave_idempotencia)
            if existing:
                return existing

        config = self._get_smtp_config(institucion_id)
        notification = self.notifications_repo.create(
            {
                "institucion_id": institucion_id,
                "suscripcion_id": suscripcion_id,
                "tipo": tipo,
                "canal": "EMAIL",
                "destinatario": destinatario,
                "asunto": asunto,
                "contenido": contenido,
                "estado": "PENDING",
                "clave_idempotencia": clave_idempotencia,
            }
        )
        if not config or not config.get("activo"):
            return self.notifications_repo.mark_failed(notification["id"], "SMTP no configurado o inactivo")

        try:
            self._send_smtp(config, destinatario, asunto, contenido, contenido_texto)
        except Exception as exc:  # noqa: BLE001
            self.notifications_repo.mark_failed(notification["id"], str(exc))
            # Con clave idempotente se devuelve la fila persistida (con su estado
            # FAILED y fecha); sin clave se construye un dict mínimo de respuesta.
            return self.notifications_repo.get_by_idempotency(clave_idempotencia) if clave_idempotencia else {"id": notification["id"], "estado": "FAILED"}

        now = datetime.now(timezone.utc).isoformat()
        return self.notifications_repo.mark_sent(notification["id"], now)

    def send_test(self, auth: AuthContext, email: str, asunto: Optional[str], mensaje: Optional[str]) -> dict:
        """Envía un correo de prueba con asunto/cuerpo por defecto y clave idempotente.

        La clave incluye timestamp al segundo para permitir envíos repetidos de
        prueba sin colisionar con envíos previos.
        """
        subject = asunto or "Notificación de prueba"
        body = mensaje or "Este es un correo de prueba del sistema."
        return self.send_email(
            auth,
            destinatario=email,
            asunto=subject,
            contenido=body,
            contenido_texto=body,
            tipo="SYSTEM",
            clave_idempotencia=f"test-{email}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}",
        )
