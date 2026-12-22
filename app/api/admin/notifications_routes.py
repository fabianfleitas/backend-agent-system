"""Rutas administrativas de SMTP y notificaciones (prefijo `/api/admin`).

Configuración SMTP (institucional para admins de institución; global para el
platform admin), bandeja de notificaciones persistidas y envío de correo de
prueba. Las rutas de SMTP y envío de prueba usan `get_smtp_admin_auth`
(staff ADMIN|SECRETARIA o platform admin); el listado usa `get_admin_auth`.
Las acciones sensibles se auditan con `record_action`.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.security import AuthContext, get_admin_auth, get_smtp_admin_auth
from app.schemas.admin import NotificationOut, SendTestIn, SmtpConfigIn, SmtpConfigOut
from app.schemas.common import PaginatedResponse, PaginationMeta
from app.services.audit_service import record_action
from app.services.notification_service import NotificationService

router = APIRouter()


def _get_service() -> NotificationService:
    return NotificationService()


def _smtp_snapshot(payload: SmtpConfigIn) -> dict:
    """Datos no sensibles de la configuración SMTP (nunca la contraseña)."""
    return {
        "servidor": payload.servidor,
        "puerto": payload.puerto,
        "cifrado": payload.cifrado,
        "usuario": payload.usuario,
        "correo_remitente": payload.correo_remitente,
        "nombre_remitente": payload.nombre_remitente,
        "timeout_segundos": payload.timeout_segundos,
        "activo": payload.activo,
        "password_actualizado": bool(payload.password),
    }


def _smtp_out(c: dict) -> SmtpConfigOut:
    """Mapea la fila de configuración SMTP al esquema de salida (nunca expone password)."""
    return SmtpConfigOut(
        institucion_id=c.get("institucion_id"),
        servidor=c.get("servidor") or "",
        puerto=int(c.get("puerto") or 587),
        cifrado=c.get("cifrado") or "STARTTLS",
        usuario=c.get("usuario"),
        correo_remitente=c.get("correo_remitente") or "",
        nombre_remitente=c.get("nombre_remitente"),
        timeout_segundos=int(c.get("timeout_segundos") or 30),
        activo=c.get("activo", True),
    )


def _notification_out(n: dict) -> NotificationOut:
    """Convierte una fila de `notificaciones` al modelo `NotificationOut`."""
    return NotificationOut(
        id=n["id"],
        institucion_id=n.get("institucion_id"),
        tipo=n.get("tipo") or "SYSTEM",
        canal=n.get("canal") or "EMAIL",
        destinatario=n.get("destinatario") or "",
        asunto=n.get("asunto"),
        contenido=n.get("contenido"),
        estado=n.get("estado") or "PENDING",
        fecha_programada=str(n.get("fecha_programada")) if n.get("fecha_programada") else None,
        fecha_envio=str(n.get("fecha_envio")) if n.get("fecha_envio") else None,
        error=n.get("error"),
        created_at=str(n.get("created_at")) if n.get("created_at") else None,
    )


@router.get("/smtp", response_model=SmtpConfigOut)
def get_smtp(auth: AuthContext = Depends(get_smtp_admin_auth)) -> SmtpConfigOut:
    """Obtiene la configuración SMTP de la institución del admin.

    Guard: staff ADMIN|SECRETARIA. 404 si la institución no tiene SMTP configurado.
    """
    config = _get_service().get_smtp_config(auth)
    if not config:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="SMTP no configurado")
    return _smtp_out(config)


@router.put("/smtp", response_model=SmtpConfigOut)
def update_smtp(
    payload: SmtpConfigIn,
    auth: AuthContext = Depends(get_smtp_admin_auth),
) -> SmtpConfigOut:
    """Crea/actualiza la configuración SMTP del actor.

    Guard: staff ADMIN|SECRETARIA; un admin institucional guarda la config de
    su institución y el platform admin la config global (`institucion_id` NULL).
    Efecto secundario: auditoría `SMTP_UPDATE` (sin guardar la contraseña en el
    snapshot de auditoría).
    """
    config = _get_service().update_smtp_config(auth, payload)
    record_action(
        "SMTP_UPDATE",
        auth,
        entidad="smtp_config",
        entidad_id=config.get("institucion_id"),
        despues=_smtp_snapshot(payload),
        detalle=f"servidor={payload.servidor} remitente={payload.correo_remitente}",
    )
    return _smtp_out(config)


@router.get("/notifications", response_model=PaginatedResponse[NotificationOut])
def list_notifications(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_admin_auth),
) -> PaginatedResponse[NotificationOut]:
    """Lista las notificaciones persistidas de la institución del admin.

    Guard: staff ADMIN|SECRETARIA. Query: `limit` (1-100, default 20), `offset`.
    Incluye notificaciones de escalamiento (tipo SYSTEM, canal IN_APP).
    """
    rows = _get_service().list_notifications(auth)
    total = len(rows)
    page = rows[offset : offset + limit]
    return PaginatedResponse[NotificationOut](
        items=[_notification_out(n) for n in page],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.post("/notifications/send-test", response_model=NotificationOut)
def send_test(
    payload: SendTestIn,
    auth: AuthContext = Depends(get_smtp_admin_auth),
) -> NotificationOut:
    """Envía un correo de prueba con la configuración SMTP de la institución.

    Guard: staff ADMIN|SECRETARIA. Body: `email`, `asunto`, `mensaje`.
    Efecto secundario: envío SMTP real y auditoría `NOTIFICATION_SEND_TEST`;
    persiste la notificación resultante.
    """
    notification = _get_service().send_test(auth, payload.email, payload.asunto, payload.mensaje)
    record_action(
        "NOTIFICATION_SEND_TEST",
        auth,
        entidad="notification",
        entidad_id=notification.get("id") if isinstance(notification, dict) else None,
        despues={"destinatario": payload.email, "asunto": payload.asunto},
        detalle=f"send-test destinatario={payload.email}",
    )
    return _notification_out(notification)