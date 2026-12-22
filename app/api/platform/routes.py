"""Rutas de administración global / platform admin (prefijo `/api/platform`).

Todas las rutas exigen `get_platform_admin_auth` (`is_platform_admin`); sin
bypass institucional. Gestionan instituciones, membresías, usuarios globales,
platform admins, planes, métricas/auditoría globales y lectura de billing de
todas las instituciones. Las escrituras registran auditoría con institución
nula; los DELETE son desactivaciones soft.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.admin.routes import _audit_out, get_admin_auth
from app.core.security import AuthContext, get_auth_context, get_platform_admin_auth, require_platform_admin
from app.repositories.audit_repository import AuditRepository
from app.schemas.admin import (
    InstitutionIn,
    InstitutionOut,
    MemberIn,
    MemberOut,
    PlanIn,
    PlanOut,
    PlatformAdminIn,
    PlatformAdminOut,
    SubscriptionOut,
    PagoOut,
    ComprobanteOut,
    UserCreateIn,
)
from app.schemas.common import AuditLogOut, PaginatedResponse, PaginationMeta, UserOut
from app.schemas.common import PaginatedResponse, PaginationMeta
from app.schemas.common import AuditLogOut, UserOut
from app.schemas.system import MetricsOut
from app.utils.csv_export import csv_response, metrics_to_csv, to_csv
from app.repositories.institutions_repository import InstitutionCodeConflictError
from app.services.platform_service import PlatformService

router = APIRouter()


def _get_plat_service() -> PlatformService:
    return PlatformService()


def _log_platform_action(action: str, auth: AuthContext, detalle: Optional[str] = None) -> None:
    """Registra una acción global en auditoría; un fallo de auditoría no corta la respuesta."""
    try:
        AuditRepository().log_action(
            action,
            external_auth_id=auth.external_auth_id,
            institucion_id=None,
            detalle=detalle,
        )
    except Exception:  # noqa: BLE001
        pass


def _plan_out(p: dict) -> PlanOut:
    """Mapea una fila de `planes` al esquema `PlanOut`."""
    return PlanOut(
        id=p.get("id"),
        codigo=p.get("codigo"),
        nombre=p.get("nombre") or "",
        descripcion=p.get("descripcion"),
        precio=p.get("precio"),
        moneda=p.get("moneda"),
        intervalo=p.get("intervalo"),
        max_documentos=p.get("max_documentos"),
        max_usuarios=p.get("max_usuarios"),
        max_estudiantes=p.get("max_estudiantes"),
        features=p.get("features") if isinstance(p.get("features"), dict) else None,
        activo=p.get("activo", True),
        created_at=str(p.get("created_at")) if p.get("created_at") else None,
        updated_at=str(p.get("updated_at")) if p.get("updated_at") else None,
    )


def _institution_out(i: dict) -> InstitutionOut:
    """Mapea una fila de `instituciones` al esquema `InstitutionOut`."""
    return InstitutionOut(
        id=i.get("id"),
        codigo=i.get("codigo"),
        nombre=i.get("nombre") or "",
        nombre_comercial=i.get("nombre_comercial"),
        ciudad=i.get("ciudad"),
        pais=i.get("pais"),
        direccion=i.get("direccion"),
        email_contacto=i.get("email_contacto"),
        telefono_contacto=i.get("telefono_contacto"),
        activo=i.get("activo", True),
        stripe_customer_id=i.get("stripe_customer_id"),
        created_at=str(i.get("created_at")) if i.get("created_at") else None,
        updated_at=str(i.get("updated_at")) if i.get("updated_at") else None,
    )


@router.get("/institutions", response_model=list[InstitutionOut])
def list_institutions(
    auth: AuthContext = Depends(get_platform_admin_auth),
    activo: bool = Query(default=True),
    service: PlatformService = Depends(_get_plat_service),
) -> list[InstitutionOut]:
    """Lista instituciones de la plataforma filtrando por estado `activo` (default true).

    Guard: platform admin. Respuesta: lista sin paginar.
    """
    rows = service.list_institutions(activo=activo)
    return [_institution_out(r) for r in rows]


@router.get("/institutions/{institucion_id}", response_model=InstitutionOut)
def get_institution(
    institucion_id: int,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> InstitutionOut:
    """Obtiene una institución por id.

    Guard: platform admin. 404 si no existe.
    """
    row = service.get_institution(institucion_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Institution not found")
    return _institution_out(row)


@router.post("/institutions", response_model=InstitutionOut, status_code=status.HTTP_201_CREATED)
def create_institution(
    payload: InstitutionIn,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> InstitutionOut:
    """Crea una institución nueva. Guard: platform admin. Devuelve 201.

    Efecto secundario: auditoría `PLATFORM_INSTITUTION_CREATE`.
    """
    try:
        row = service.create_institution(**payload.model_dump())
    except InstitutionCodeConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    _log_platform_action("PLATFORM_INSTITUTION_CREATE", auth, f"institucion_id={row.get('id')} nombre={row.get('nombre')}")
    return _institution_out(row)


@router.put("/institutions/{institucion_id}", response_model=InstitutionOut)
def update_institution(
    institucion_id: int,
    payload: InstitutionIn,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> InstitutionOut:
    """Actualiza los datos de una institución.

    Guard: platform admin. 404 si no existe. Auditoría `PLATFORM_INSTITUTION_UPDATE`.
    """
    # exclude_unset: un campo omitido no se toca; `null` explícito limpia el campo.
    try:
        row = service.update_institution(institucion_id, **payload.model_dump(exclude_unset=True))
    except InstitutionCodeConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Institution not found")
    _log_platform_action("PLATFORM_INSTITUTION_UPDATE", auth, f"institucion_id={institucion_id}")
    return _institution_out(row)


@router.delete("/institutions/{institucion_id}", status_code=status.HTTP_204_NO_CONTENT)
def deactivate_institution(
    institucion_id: int,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> None:
    """Desactiva (soft, `activo=false`) una institución.

    Guard: platform admin. 404 si no existe. Devuelve 204.
    Auditoría `PLATFORM_INSTITUTION_DEACTIVATE`.
    """
    row = service.deactivate_institution(institucion_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Institution not found")
    _log_platform_action("PLATFORM_INSTITUTION_DEACTIVATE", auth, f"institucion_id={institucion_id}")


@router.get("/institutions/{institucion_id}/members", response_model=list[MemberOut])
def list_members(
    institucion_id: int,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> list[MemberOut]:
    """Lista las membresías de una institución (incluye datos del usuario embebidos).

    Guard: platform admin.
    """
    rows = service.list_members(institucion_id)
    return [
        MemberOut(
            id=r.get("id"),
            external_auth_id=r.get("external_auth_id"),
            tipo_miembro=r.get("tipo_miembro"),
            activo=r.get("activo", True),
            fecha_ingreso=str(r.get("fecha_ingreso")) if r.get("fecha_ingreso") else None,
            email=(r.get("app_users") or {}).get("email") if isinstance(r.get("app_users"), dict) else r.get("email"),
            full_name=(r.get("app_users") or {}).get("full_name") if isinstance(r.get("app_users"), dict) else r.get("full_name"),
        )
        for r in rows
    ]


@router.post("/institutions/{institucion_id}/members", response_model=MemberOut, status_code=status.HTTP_201_CREATED)
def add_member(
    institucion_id: int,
    payload: MemberIn,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> MemberOut:
    """Agrega una membresía institucional (ADMIN|SECRETARIA|ESTUDIANTE).

    Guard: platform admin. 409 si el usuario ya es miembro/alta duplicada.
    Devuelve 201. Auditoría `PLATFORM_MEMBER_ADD`.
    """
    try:
        row = service.add_member(institucion_id, payload.external_auth_id, payload.tipo_miembro)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    _log_platform_action(
        "PLATFORM_MEMBER_ADD",
        auth,
        f"institucion_id={institucion_id} external_auth_id={row.get('external_auth_id')} tipo={row.get('tipo_miembro')}",
    )
    return MemberOut(
        id=row.get("id"),
        external_auth_id=row.get("external_auth_id"),
        tipo_miembro=row.get("tipo_miembro"),
        activo=True,
        fecha_ingreso=str(row.get("fecha_ingreso")) if row.get("fecha_ingreso") else None,
    )


@router.delete("/institutions/{institucion_id}/members/{member_id}", status_code=status.HTTP_204_NO_CONTENT)
def deactivate_member(
    institucion_id: int,
    member_id: int,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> None:
    """Desactiva (soft) una membresía institucional. Guard: platform admin.

    Devuelve 204. Auditoría `PLATFORM_MEMBER_DEACTIVATE`.
    """
    service.deactivate_member(member_id)
    _log_platform_action("PLATFORM_MEMBER_DEACTIVATE", auth, f"member_id={member_id} institucion_id={institucion_id}")


@router.get("/users", response_model=PaginatedResponse[UserOut])
def list_users(
    auth: AuthContext = Depends(get_platform_admin_auth),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    service: PlatformService = Depends(_get_plat_service),
) -> PaginatedResponse[UserOut]:
    """Lista todos los usuarios de la plataforma (global, paginado).

    Guard: platform admin. Query: `limit` (1-100), `offset`.
    """
    users = service.list_users(auth)
    total = len(users)
    page = users[offset : offset + limit]
    return PaginatedResponse[UserOut](
        items=page,
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: UserCreateIn,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> UserOut:
    """Crea un usuario global y, opcionalmente, su membresía institucional.

    Guard: platform admin. 404 si la institución referenciada no existe; 409 si
    el usuario ya existe. Devuelve 201. Auditoría `PLATFORM_USER_CREATE`.
    """
    try:
        row = service.create_user(**payload.model_dump())
    except ValueError as exc:
        if "not found" in str(exc).lower():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    _log_platform_action("PLATFORM_USER_CREATE", auth, f"external_auth_id={payload.external_auth_id}")
    return row


@router.delete("/users/{external_auth_id}", status_code=status.HTTP_204_NO_CONTENT)
def deactivate_user(
    external_auth_id: str,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> None:
    """Desactiva en cascada (soft) un usuario global, sus membresías y su flag de platform admin.

    Guard: platform admin. 404 si no existe. Devuelve 204.
    Auditoría `PLATFORM_USER_DEACTIVATE`.
    """
    if not service.deactivate_user(external_auth_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    _log_platform_action("PLATFORM_USER_DEACTIVATE", auth, f"external_auth_id={external_auth_id}")


@router.get("/admins", response_model=list[PlatformAdminOut])
def list_platform_admins(
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> list[PlatformAdminOut]:
    """Lista los platform admins registrados. Guard: platform admin."""
    rows = service.list_platform_admins()
    return [
        PlatformAdminOut(
            external_auth_id=r.get("external_auth_id"),
            email=(r.get("app_users") or {}).get("email") if isinstance(r.get("app_users"), dict) else r.get("email"),
            full_name=(r.get("app_users") or {}).get("full_name") if isinstance(r.get("app_users"), dict) else r.get("full_name"),
            is_active=r.get("is_active", True),
            created_at=str(r.get("created_at")) if r.get("created_at") else None,
        )
        for r in rows
    ]


@router.post("/admins", response_model=PlatformAdminOut, status_code=status.HTTP_201_CREATED)
def grant_platform_admin(
    payload: PlatformAdminIn,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> PlatformAdminOut:
    """Concede acceso de platform admin (upsert soft). Guard: platform admin.

    404 si el usuario no existe; 409 si el alta es inválida/duplicada.
    Devuelve 201. Auditoría `PLATFORM_ADMIN_GRANT`.
    """
    try:
        row = service.grant_platform_admin(payload.external_auth_id)
    except ValueError as exc:
        if "not found" in str(exc).lower():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    _log_platform_action("PLATFORM_ADMIN_GRANT", auth, f"external_auth_id={row.get('external_auth_id')}")
    return PlatformAdminOut(
        external_auth_id=row.get("external_auth_id"),
        is_active=row.get("is_active", True),
    )


@router.delete("/admins/{external_auth_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_platform_admin(
    external_auth_id: str,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> None:
    """Revoca (soft, `is_active=false`) un platform admin.

    Guard: platform admin. 404 si no existe. Devuelve 204.
    Auditoría `PLATFORM_ADMIN_REVOKE`.
    """
    if not service.revoke_platform_admin(external_auth_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Platform admin not found")
    _log_platform_action("PLATFORM_ADMIN_REVOKE", auth, f"external_auth_id={external_auth_id}")


@router.get("/metrics", response_model=MetricsOut)
def get_metrics(
    auth: AuthContext = Depends(get_platform_admin_auth),
    desde: Optional[str] = Query(default=None),
    hasta: Optional[str] = Query(default=None),
    categoria_id: Optional[int] = Query(default=None),
    modelo: Optional[str] = Query(default=None),
    documento_id: Optional[int] = Query(default=None),
    granularidad: Optional[str] = Query(default="day"),
    service: PlatformService = Depends(_get_plat_service),
) -> MetricsOut:
    """Métricas IA agregadas de toda la plataforma.

    Guard: platform admin. Filtros opcionales: `desde`, `hasta`, `categoria_id`,
    `modelo`, `documento_id`, `granularidad` (default `day`).
    """
    return service.get_metrics(auth, desde=desde, hasta=hasta, categoria_id=categoria_id, modelo=modelo, documento_id=documento_id, granularidad=granularidad)


def _list_platform_audit(service, auth, **filters) -> list[dict]:
    """Llama al listado pasando solo filtros no nulos (compatibilidad con fakes)."""
    clean = {k: v for k, v in filters.items() if v is not None}
    if clean:
        return service.list_audit_logs(auth, **clean)
    return service.list_audit_logs(auth)


@router.get("/audit", response_model=PaginatedResponse[AuditLogOut])
def get_audit(
    auth: AuthContext = Depends(get_platform_admin_auth),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    desde: Optional[str] = Query(default=None),
    hasta: Optional[str] = Query(default=None),
    modelo: Optional[str] = Query(default=None),
    accion: Optional[str] = Query(default=None),
    entidad: Optional[str] = Query(default=None),
    entidad_id: Optional[str] = Query(default=None),
    solo_gestion: Optional[bool] = Query(default=None),
    service: PlatformService = Depends(_get_plat_service),
) -> PaginatedResponse[AuditLogOut]:
    """Lista la auditoría global de la plataforma (paginada).

    Guard: platform admin. Query: paginación (`limit`/`offset`) y filtros
    `desde`, `hasta`, `modelo`, `accion`, `entidad`, `entidad_id`, `solo_gestion`.
    Adjunta email/nombre del actor.
    """
    from app.services.audit_service import attach_actors

    logs = _list_platform_audit(
        service,
        auth,
        desde=desde,
        hasta=hasta,
        modelo=modelo,
        accion=accion,
        entidad=entidad,
        entidad_id=entidad_id,
        solo_gestion=solo_gestion,
    )
    logs = attach_actors(logs)
    total = len(logs)
    page = logs[offset : offset + limit]
    return PaginatedResponse[AuditLogOut](
        items=[_audit_out(a) for a in page],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.get("/audit/export")
def export_audit_platform(
    auth: AuthContext = Depends(get_platform_admin_auth),
    desde: Optional[str] = Query(default=None),
    hasta: Optional[str] = Query(default=None),
    modelo: Optional[str] = Query(default=None),
    accion: Optional[str] = Query(default=None),
    entidad: Optional[str] = Query(default=None),
    entidad_id: Optional[str] = Query(default=None),
    solo_gestion: Optional[bool] = Query(default=None),
) -> Response:
    """Exporta la auditoría global filtrada como CSV (`audit.csv`).

    Guard: platform admin. Mismos filtros que `GET /audit` (sin paginar).
    """
    from app.api.admin.routes import AUDIT_EXPORT_COLUMNS, _audit_export_rows
    from app.services.audit_service import attach_actors

    logs = _list_platform_audit(
        _get_plat_service(),
        auth,
        desde=desde,
        hasta=hasta,
        modelo=modelo,
        accion=accion,
        entidad=entidad,
        entidad_id=entidad_id,
        solo_gestion=solo_gestion,
    )
    logs = attach_actors(logs)
    return csv_response(to_csv(_audit_export_rows(logs), AUDIT_EXPORT_COLUMNS), "audit.csv")


@router.get("/comprobantes/export")
def export_comprobantes_platform(auth: AuthContext = Depends(get_platform_admin_auth)) -> Response:
    """Exporta todos los comprobantes de la plataforma como CSV (`comprobantes.csv`).

    Guard: platform admin.
    """
    from app.repositories.billing_repository import BillingRepository
    rows = BillingRepository().list_comprobantes()
    return csv_response(to_csv(rows, ["id", "institucion_id", "pago_id", "tipo_comprobante", "numero", "estado", "importe", "moneda", "referencia_externa", "fecha_emision"]), "comprobantes.csv")


@router.get("/metrics/export")
def export_metrics_platform(auth: AuthContext = Depends(get_platform_admin_auth)) -> Response:
    """Exporta las métricas globales como CSV (`metrics.csv`). Guard: platform admin."""
    m = _get_plat_service().get_metrics(auth)
    return csv_response(metrics_to_csv(m), "metrics.csv")


# --- Billing lectura global (platform) ---
@router.get("/plans", response_model=list[PlanOut])
def list_plans(
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> list[PlanOut]:
    """Lista todos los planes de la plataforma (activos e inactivos).

    Guard: platform admin. Lectura directa desde billing repository.
    """
    from app.repositories.billing_repository import BillingRepository
    rows = BillingRepository().list_planes()
    return [
        PlanOut(
            id=r.get("id"),
            codigo=r.get("codigo"),
            nombre=r.get("nombre") or "",
            descripcion=r.get("descripcion"),
            precio=r.get("precio"),
            moneda=r.get("moneda"),
            intervalo=r.get("intervalo"),
            max_documentos=r.get("max_documentos"),
            max_usuarios=r.get("max_usuarios"),
            max_estudiantes=r.get("max_estudiantes"),
            features=r.get("features") if isinstance(r.get("features"), dict) else None,
            activo=r.get("activo", True),
            created_at=str(r.get("created_at")) if r.get("created_at") else None,
            updated_at=str(r.get("updated_at")) if r.get("updated_at") else None,
        ) for r in rows
    ]


@router.post("/plans", response_model=PlanOut, status_code=status.HTTP_201_CREATED)
def create_plan(
    payload: PlanIn,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> PlanOut:
    """Crea un plan de suscripción. Guard: platform admin. Devuelve 201.

    Auditoría `PLATFORM_PLAN_CREATE`.
    """
    row = service.create_plan(**payload.model_dump())
    _log_platform_action("PLATFORM_PLAN_CREATE", auth, f"plan_id={row.get('id')} codigo={row.get('codigo')}")
    return _plan_out(row)


@router.put("/plans/{plan_id}", response_model=PlanOut)
def update_plan(
    plan_id: int,
    payload: PlanIn,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> PlanOut:
    """Actualiza un plan existente. Guard: platform admin.

    404 si no existe. Auditoría `PLATFORM_PLAN_UPDATE`.
    """
    row = service.update_plan(plan_id, **payload.model_dump())
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    _log_platform_action("PLATFORM_PLAN_UPDATE", auth, f"plan_id={plan_id}")
    return _plan_out(row)


@router.delete("/plans/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
def deactivate_plan(
    plan_id: int,
    auth: AuthContext = Depends(get_platform_admin_auth),
    service: PlatformService = Depends(_get_plat_service),
) -> None:
    """Desactiva (soft, `activo=false`) un plan. Guard: platform admin.

    404 si no existe. Devuelve 204. Auditoría `PLATFORM_PLAN_DEACTIVATE`.
    """
    row = service.deactivate_plan(plan_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    _log_platform_action("PLATFORM_PLAN_DEACTIVATE", auth, f"plan_id={plan_id}")


@router.get("/subscriptions", response_model=PaginatedResponse[SubscriptionOut])
def list_subscriptions_platform(
    auth: AuthContext = Depends(get_platform_admin_auth),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    service: PlatformService = Depends(_get_plat_service),
) -> PaginatedResponse[SubscriptionOut]:
    """Lista las suscripciones de todas las instituciones (paginado).

    Guard: platform admin. Query: `limit` (1-100), `offset`.
    """
    from app.repositories.billing_repository import BillingRepository
    rows = BillingRepository().list_subscriptions()
    total = len(rows)
    page = rows[offset:offset+limit]
    return PaginatedResponse[SubscriptionOut](
        items=[
            SubscriptionOut(
                id=r.get("id"),
                institucion_id=r.get("institucion_id"),
                plan_id=r.get("plan_id"),
                estado=r.get("estado"),
                fecha_inicio=str(r.get("fecha_inicio")) if r.get("fecha_inicio") else None,
                fecha_vencimiento=str(r.get("fecha_vencimiento")) if r.get("fecha_vencimiento") else None,
                fecha_cancelacion=str(r.get("fecha_cancelacion")) if r.get("fecha_cancelacion") else None,
                cancelacion_programada=r.get("cancelacion_programada") or False,
                auto_renovacion=r.get("auto_renovacion") or False,
                periodo_prueba_inicio=str(r.get("periodo_prueba_inicio")) if r.get("periodo_prueba_inicio") else None,
                periodo_prueba_fin=str(r.get("periodo_prueba_fin")) if r.get("periodo_prueba_fin") else None,
                stripe_subscription_id=r.get("stripe_subscription_id"),
                stripe_customer_id=r.get("stripe_customer_id"),
                plan=_plan_out(r.get("planes")) if isinstance(r.get("planes"), dict) else None,
                created_at=str(r.get("created_at")) if r.get("created_at") else None,
                updated_at=str(r.get("updated_at")) if r.get("updated_at") else None,
            ) for r in page
        ],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.get("/pagos", response_model=PaginatedResponse[PagoOut])
def list_pagos_platform(
    auth: AuthContext = Depends(get_platform_admin_auth),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    service: PlatformService = Depends(_get_plat_service),
) -> PaginatedResponse[PagoOut]:
    """Lista los pagos globales de la plataforma (paginado).

    Guard: platform admin. Query: `limit` (1-100), `offset`.
    """
    from app.repositories.billing_repository import BillingRepository
    rows = BillingRepository().list_pagos()
    total = len(rows)
    page = rows[offset:offset+limit]
    return PaginatedResponse[PagoOut](
        items=[
            PagoOut(
                id=r.get("id"),
                institucion_id=r.get("institucion_id"),
                suscripcion_id=r.get("suscripcion_id"),
                importe=r.get("importe"),
                moneda=r.get("moneda"),
                estado=r.get("estado"),
                proveedor=r.get("proveedor"),
                descripcion=r.get("descripcion"),
                fecha_pago=str(r.get("fecha_pago")) if r.get("fecha_pago") else None,
                created_at=str(r.get("created_at")) if r.get("created_at") else None,
            ) for r in page
        ],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.get("/comprobantes", response_model=PaginatedResponse[ComprobanteOut])
def list_comprobantes_platform(
    auth: AuthContext = Depends(get_platform_admin_auth),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    service: PlatformService = Depends(_get_plat_service),
) -> PaginatedResponse[ComprobanteOut]:
    """Lista los comprobantes globales de la plataforma (paginado).

    Guard: platform admin. Query: `limit` (1-100), `offset`.
    """
    from app.repositories.billing_repository import BillingRepository
    rows = BillingRepository().list_comprobantes()
    total = len(rows)
    page = rows[offset:offset+limit]
    return PaginatedResponse[ComprobanteOut](
        items=[
            ComprobanteOut(
                id=r.get("id"),
                institucion_id=r.get("institucion_id"),
                pago_id=r.get("pago_id"),
                tipo_comprobante=r.get("tipo_comprobante"),
                numero=r.get("numero"),
                estado=r.get("estado"),
                importe=r.get("importe"),
                moneda=r.get("moneda"),
                archivo_path=r.get("archivo_path"),
                proveedor=r.get("proveedor"),
                referencia_externa=r.get("referencia_externa"),
                fecha_emision=str(r.get("fecha_emision")) if r.get("fecha_emision") else None,
                created_at=str(r.get("created_at")) if r.get("created_at") else None,
            ) for r in page
        ],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )
