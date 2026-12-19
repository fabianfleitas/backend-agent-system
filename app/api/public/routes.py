"""Rutas públicas sin autenticación (prefijo `/api/public`).

Único endpoint de negocio sin JWT: recepción de solicitudes de acceso desde el
formulario público. Aplica rate limit propio, honeypot anti-bots y captcha
opcional (Turnstile) antes de persistir; el alta registra auditoría con actor
nulo.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from app.schemas.solicitudes import SolicitudAccesoIn, SolicitudAccesoOut
from app.services.captcha_service import (
    CaptchaConfigurationError,
    CaptchaService,
    CaptchaVerificationError,
)
from app.services.solicitudes_acceso_service import SolicitudAccesoService

router = APIRouter()

_CAPTCHA_INVALIDO = "Verificación de seguridad inválida. Recargá la página e intentá de nuevo."


def _verificar_captcha(payload: SolicitudAccesoIn, request: Request) -> None:
    """Valida el token captcha si la política está activa.

    No-op cuando el captcha está deshabilitado. Lanza 503 si falta configuración
    o falla la verificación contra el proveedor, y 400 si el token es inválido.
    """
    remote_ip = request.client.host if request.client else None
    try:
        valido = CaptchaService().verify(payload.captcha_token, remote_ip=remote_ip)
    except CaptchaConfigurationError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="La verificación de seguridad no está disponible.",
        )
    except CaptchaVerificationError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No pudimos validar la verificación de seguridad. Intentá de nuevo.",
        )
    if not valido:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_CAPTCHA_INVALIDO)


# `openapi_extra={"security": []}` sobrescribe el `bearerAuth` global del schema
# OpenAPI para documentar esta ruta como pública (no usa dependencia de auth).
@router.post(
    "/solicitudes-acceso",
    response_model=SolicitudAccesoOut,
    status_code=status.HTTP_201_CREATED,
    openapi_extra={"security": []},
)
def crear_solicitud_acceso(payload: SolicitudAccesoIn, request: Request) -> SolicitudAccesoOut:
    """Solicitud de acceso al servicio. Endpoint público, sin autenticación."""
    # Captcha opcional (Turnstile) previo a cualquier persistencia.
    _verificar_captcha(payload, request)
    origen = (request.headers.get("origin") or "desconocido").strip()[:200] or "desconocido"
    # El servicio valida consentimiento/correo, honeypot (`empresa`) y persiste.
    solicitud = SolicitudAccesoService().crear(payload, origen=origen)
    if solicitud is None:
        # Honeypot: respuesta indistinguible de un alta exitosa, sin persistir nada.
        return SolicitudAccesoOut(id=0, estado="PENDIENTE", created_at=None)
    from app.services.audit_service import record_action

    # Alta pública: actor e institución nulos, entidad solicitud_acceso.
    record_action(
        "ACCESS_REQUEST_CREATE",
        external_auth_id=None,
        institucion_id=None,
        entidad="solicitud_acceso",
        entidad_id=solicitud.get("id"),
        despues={"estado": solicitud.get("estado") or "PENDIENTE", "origen": origen},
        detalle=f"solicitud_acceso_id={solicitud.get('id')}",
    )
    return SolicitudAccesoOut(
        id=solicitud["id"],
        estado=solicitud.get("estado") or "PENDIENTE",
        created_at=str(solicitud["created_at"]) if solicitud.get("created_at") else None,
    )
