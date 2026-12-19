"""Rutas administrativas de plantillas de correo (prefijo `/api/admin`).

CRUD de plantillas institucionales/globales de email, con guard `get_admin_auth`
(ADMIN o SECRETARIA). Cada alta/edición/baja registra acción de auditoría con
snapshot antes/después; las plantillas de otra institución responden 404.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.security import AuthContext, get_admin_auth
from app.schemas.admin import EmailTemplateIn, EmailTemplateOut
from app.services.audit_service import record_action
from app.services.email_template_service import EmailTemplateService

router = APIRouter()

_AUDIT_FIELDS = ("codigo", "nombre", "asunto", "activo")


def _get_service() -> EmailTemplateService:
    return EmailTemplateService()


def _template_snapshot(t) -> dict | None:
    """Recorte de campos auditables de una plantilla (sin contenido HTML completo)."""
    if not isinstance(t, dict):
        return None
    return {k: t.get(k) for k in _AUDIT_FIELDS}


def _existing_template(service, auth: AuthContext, template_id: int) -> dict | None:
    """Lee la fila previa (para auditoría) de forma tolerante a fallos."""
    try:
        repo = getattr(service, "repository", None)
        if repo is None:
            return None
        return repo.get_by_id(template_id)
    except Exception:  # noqa: BLE001
        return None


def _out(t: dict) -> EmailTemplateOut:
    """Mapea la fila persistida al esquema de respuesta `EmailTemplateOut`."""
    return EmailTemplateOut(
        id=t["id"],
        institucion_id=t.get("institucion_id"),
        codigo=t.get("codigo") or "",
        nombre=t.get("nombre") or "",
        asunto=t.get("asunto") or "",
        contenido_html=t.get("contenido_html"),
        contenido_texto=t.get("contenido_texto"),
        activo=t.get("activo", True),
        created_at=str(t.get("created_at")) if t.get("created_at") else None,
        updated_at=str(t.get("updated_at")) if t.get("updated_at") else None,
    )


@router.get("/email-templates", response_model=list[EmailTemplateOut])
def list_templates(auth: AuthContext = Depends(get_admin_auth)) -> list[EmailTemplateOut]:
    """Lista las plantillas disponibles para la institución del admin.

    Guard: staff ADMIN|SECRETARIA. Respuesta: lista completa (sin paginar).
    """
    rows = _get_service().list(auth)
    return [_out(r) for r in rows]


@router.post("/email-templates", response_model=EmailTemplateOut, status_code=status.HTTP_201_CREATED)
def create_template(
    payload: EmailTemplateIn,
    auth: AuthContext = Depends(get_admin_auth),
) -> EmailTemplateOut:
    """Crea una plantilla de correo para la institución del admin.

    Guard: staff ADMIN|SECRETARIA. Devuelve 201 con la plantilla creada.
    Efecto secundario: auditoría `EMAIL_TEMPLATE_CREATE`.
    """
    row = _get_service().create(auth, payload)
    record_action(
        "EMAIL_TEMPLATE_CREATE",
        auth,
        entidad="email_template",
        entidad_id=row.get("id") if isinstance(row, dict) else None,
        despues=_template_snapshot(row),
    )
    return _out(row)


@router.put("/email-templates/{template_id}", response_model=EmailTemplateOut)
def update_template(
    template_id: int,
    payload: EmailTemplateIn,
    auth: AuthContext = Depends(get_admin_auth),
) -> EmailTemplateOut:
    """Actualiza una plantilla existente y registra el cambio en auditoría.

    Guard: staff ADMIN|SECRETARIA. 404 si no existe o pertenece a otra institución.
    Efecto secundario: auditoría `EMAIL_TEMPLATE_UPDATE` (antes/después).
    """
    service = _get_service()
    before = _existing_template(service, auth, template_id)
    row = service.update(auth, template_id, payload)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plantilla no encontrada")
    record_action(
        "EMAIL_TEMPLATE_UPDATE",
        auth,
        entidad="email_template",
        entidad_id=template_id,
        antes=_template_snapshot(before),
        despues=_template_snapshot(row),
    )
    return _out(row)


@router.delete("/email-templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
def deactivate_template(
    template_id: int,
    auth: AuthContext = Depends(get_admin_auth),
) -> None:
    """Desactiva (soft) una plantilla de correo; no la elimina físicamente.

    Guard: staff ADMIN|SECRETARIA. 404 si no existe o es de otra institución.
    Devuelve 204. Efecto secundario: auditoría `EMAIL_TEMPLATE_DEACTIVATE`.
    """
    service = _get_service()
    before = _existing_template(service, auth, template_id)
    row = service.deactivate(auth, template_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plantilla no encontrada")
    record_action(
        "EMAIL_TEMPLATE_DEACTIVATE",
        auth,
        entidad="email_template",
        entidad_id=template_id,
        antes=_template_snapshot(before),
        despues=_template_snapshot(row),
    )