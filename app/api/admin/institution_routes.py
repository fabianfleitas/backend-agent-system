"""Rutas de configuración de la institución propia (prefijo `/api/admin`).

`GET/PUT /api/admin/institution`: el ADMIN institucional lee y actualiza los
datos de su propia institución (`auth.institucion_id`). El platform admin no
tiene institución propia: gestiona cualquiera vía `/api/platform/institutions`.
Guard `get_institution_admin_only_auth` (solo ADMIN institucional). Las
actualizaciones se auditan como `INSTITUTION_UPDATE`.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.security import AuthContext, get_institution_admin_only_auth
from app.repositories.institutions_repository import InstitutionCodeConflictError
from app.schemas.admin import InstitutionProfileIn, InstitutionProfileOut
from app.services.audit_service import record_action
from app.services.institution_service import InstitutionService

router = APIRouter()


def _get_service() -> InstitutionService:
    return InstitutionService()


def _profile_out(row: dict) -> InstitutionProfileOut:
    """Mapea una fila de `instituciones` al esquema de configuración institucional."""
    return InstitutionProfileOut(
        id=row.get("id"),
        codigo=row.get("codigo"),
        nombre=row.get("nombre") or "",
        nombre_comercial=row.get("nombre_comercial"),
        email_contacto=row.get("email_contacto"),
        telefono_contacto=row.get("telefono_contacto"),
        direccion=row.get("direccion"),
        ciudad=row.get("ciudad"),
        pais=row.get("pais"),
        activo=row.get("activo", True),
        created_at=str(row.get("created_at")) if row.get("created_at") else None,
        updated_at=str(row.get("updated_at")) if row.get("updated_at") else None,
    )


def _snapshot(row: dict) -> dict:
    """Datos editables para la auditoría (antes/después)."""
    return {
        "nombre": row.get("nombre"),
        "codigo": row.get("codigo"),
        "nombre_comercial": row.get("nombre_comercial"),
        "email_contacto": row.get("email_contacto"),
        "telefono_contacto": row.get("telefono_contacto"),
        "direccion": row.get("direccion"),
        "ciudad": row.get("ciudad"),
        "pais": row.get("pais"),
    }


@router.get("/institution", response_model=InstitutionProfileOut)
def get_institution_profile(
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> InstitutionProfileOut:
    """Devuelve los datos de la institución del admin autenticado.

    Guard: solo ADMIN institucional. 404 si la institución no existe.
    """
    row = _get_service().get_profile(auth)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Institución no encontrada")
    return _profile_out(row)


@router.put("/institution", response_model=InstitutionProfileOut)
def update_institution_profile(
    payload: InstitutionProfileIn,
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> InstitutionProfileOut:
    """Actualiza los datos de la institución del admin autenticado.

    Guard: solo ADMIN institucional. Solo modifica los campos enviados; `null` o
    cadena vacía limpia un campo opcional. 409 si el `codigo` ya está en uso.
    Efecto secundario: auditoría `INSTITUTION_UPDATE` con antes/después.
    """
    service = _get_service()
    antes = service.get_profile(auth)
    if not antes:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Institución no encontrada")

    # exclude_unset distingue "campo omitido" (no se toca) de `null` (se limpia).
    campos = payload.model_dump(exclude_unset=True)
    try:
        row = service.update_profile(auth, **campos)
    except InstitutionCodeConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Institución no encontrada")

    record_action(
        "INSTITUTION_UPDATE",
        auth,
        entidad="institucion",
        entidad_id=antes.get("id"),
        antes=_snapshot(antes),
        despues=_snapshot(row),
        detalle=f"institucion_id={antes.get('id')} campos={','.join(sorted(campos))}",
    )
    return _profile_out(row)
