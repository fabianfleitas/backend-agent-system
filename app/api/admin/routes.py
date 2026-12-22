"""Rutas administrativas institucionales (prefijo `/api/admin`).

Agrupa gestión documental (carga, versionado, descarga, reindexación),
auditoría/métricas, usuarios y feedback, configuración operativa, billing
institucional con Stripe, conversaciones institucionales y escalamientos.

Guards granulares:
- `get_admin_auth` (ADMIN|SECRETARIA): operativos (documentos, auditoría,
  métricas, conversaciones, escalamientos).
- `get_institution_admin_only_auth` (solo ADMIN institucional): usuarios,
  feedback, configuración y billing/Stripe.

Aislamiento multi-institución: los recursos de otra institución responden 404
(o 403 si falta membresía institucional). Las acciones de gestión se auditan.
"""

from __future__ import annotations

import json
import uuid
from typing import Callable, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status

from app.core.security import (
    AuthContext,
    get_admin_auth,
    get_institution_admin_only_auth,
    require_institution_admin,
)
from app.schemas.admin import (
    AdminFeedbackOut,
    AdminReindexIn,
    AdminReindexOut,
    AdminUploadDocumentOut,
    AdminUploadVersionOut,
    ComprobanteOut,
    ConfigParamIn,
    ConfigParamOut,
    DocumentDetailOut,
    EscalamientoOut,
    PagoOut,
    PlanOut,
    SubscriptionCreateIn,
    CheckoutSessionIn,
    CheckoutSessionOut,
    SubscriptionCreateOut,
    SubscriptionActionOut,
    SubscriptionCancelIn,
    StripePlanSyncIn,
    StripePlanSyncOut,
    StripeSubscriptionOut,
    StripePortalSessionIn,
    StripePortalSessionOut,
    SubscriptionChangePlanIn,
    SubscriptionChangePlanOut,
    CheckoutSessionOut,
    SubscriptionHistoryOut,
    SubscriptionOut,
)
from app.schemas.common import (
    AdminConversationDetailOut,
    AdminConversationOut,
    AuditLogOut,
    DocumentOut,
    DocumentStatus,
    DocumentVersionOut,
    PaginatedResponse,
    PaginationMeta,
    UserOut,
    UserRole,
)
from app.api.conversations.serializers import message_out
from app.schemas.system import MetricsOut
from app.utils.csv_export import csv_response, metrics_to_csv, to_csv
from app.services.admin_service import AdminService
from app.services.audit_service import AuditService, attach_actors, record_action
from app.services.conversations_service import ConversationsService
from app.services.documents_service import DocumentsService
from app.services.billing_service import BillingService
from app.services.stripe_agent_service import get_stripe_agent_service


router = APIRouter()


def _doc_out(d, v) -> DocumentOut:
    """Normaliza documento+versión activa (dict o dataclass) a `DocumentOut`."""
    if isinstance(d, dict):
        version_activa = _version_out(v) if v else None
        return DocumentOut(
            id=d["id"],
            categoria_id=d.get("categoria_id"),
            codigo_documento=d.get("codigo_documento"),
            titulo=d["titulo"],
            descripcion=d.get("descripcion"),
            activo=d["activo"],
            fecha_creacion=d["fecha_creacion"],
            version_activa=version_activa,
        )
    version_activa = _version_out(v) if v else None
    return DocumentOut(
        id=d.id,
        categoria_id=d.categoria_id,
        codigo_documento=d.codigo_documento,
        titulo=d.titulo,
        descripcion=d.descripcion,
        activo=d.activo,
        fecha_creacion=d.fecha_creacion,
        version_activa=version_activa,
    )


def _version_out(v) -> DocumentVersionOut:
    """Normaliza una versión documental (dict o dataclass) a `DocumentVersionOut`."""
    if isinstance(v, dict):
        status_val = DocumentStatus(v["status"]) if v.get("status") else DocumentStatus.PENDING
        return DocumentVersionOut(
            id=v["id"],
            documento_id=v["documento_id"],
            numero_version=v["numero_version"],
            ruta_archivo=v["ruta_archivo"],
            status=status_val,
            es_version_activa=v["es_version_activa"],
            total_chunks=v["total_chunks"],
            embedding_model=v.get("embedding_model"),
            fecha_carga=v["fecha_carga"],
            indexed_at=v.get("indexed_at"),
            cargado_por_external_auth_id=v["cargado_por_external_auth_id"],
        )
    status_val = DocumentStatus(v.status) if v.status else DocumentStatus.PENDING
    return DocumentVersionOut(
        id=v.id,
        documento_id=v.documento_id,
        numero_version=v.numero_version,
        ruta_archivo=v.ruta_archivo,
        status=status_val,
        es_version_activa=v.es_version_activa,
        total_chunks=v.total_chunks,
        embedding_model=v.embedding_model,
        fecha_carga=v.fecha_carga,
        indexed_at=v.indexed_at,
        cargado_por_external_auth_id=v.cargado_por_external_auth_id,
    )


def _audit_out(a) -> AuditLogOut:
    """Convierte una fila de auditoría al modelo `AuditLogOut` (compat. migración 017)."""
    if isinstance(a, dict):
        accion = a.get("accion")
        if accion is None and a.get("mensaje_id") is None and a.get("conversacion_id") is None:
            # Compatibilidad con filas previas a la migración 017 (acción en respuesta_texto)
            accion = a.get("respuesta_texto")
        return AuditLogOut(
            id=uuid.UUID(a["id"]),
            mensaje_id=a.get("mensaje_id"),
            score_fidelidad=float(a["score_fidelidad"]) if a.get("score_fidelidad") is not None else None,
            score_relevancia=float(a["score_relevancia"]) if a.get("score_relevancia") is not None else None,
            score_contexto=float(a["score_contexto"]) if a.get("score_contexto") is not None else None,
            observaciones=a.get("observaciones"),
            fecha_evaluacion=a["fecha_evaluacion"],
            accion=accion,
            entidad=a.get("entidad"),
            entidad_id=str(a["entidad_id"]) if a.get("entidad_id") is not None else None,
            external_auth_id=a.get("external_auth_id"),
            actor_email=a.get("actor_email"),
            actor_nombre=a.get("actor_nombre"),
            datos_antes=a.get("datos_antes"),
            datos_despues=a.get("datos_despues"),
            ip=a.get("ip"),
            user_agent=a.get("user_agent"),
        )
    return AuditLogOut(
        id=uuid.UUID(a.id),
        mensaje_id=a.mensaje_id,
        score_fidelidad=a.score_fidelidad,
        score_relevancia=a.score_relevancia,
        score_contexto=a.score_contexto,
        observaciones=a.observaciones,
        fecha_evaluacion=a.fecha_evaluacion,
        accion=a.accion,
        entidad=a.entidad,
        entidad_id=a.entidad_id,
        external_auth_id=a.external_auth_id,
        actor_email=a.actor_email,
        actor_nombre=a.actor_nombre,
        datos_antes=a.datos_antes,
        datos_despues=a.datos_despues,
        ip=a.ip,
        user_agent=a.user_agent,
    )


def _json_cell(value) -> str:
    """Serializa celdas JSON/dict para exportación CSV legible."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


AUDIT_EXPORT_COLUMNS = [
    "id",
    "mensaje_id",
    "accion",
    "entidad",
    "entidad_id",
    "external_auth_id",
    "actor_email",
    "score_fidelidad",
    "score_relevancia",
    "score_contexto",
    "observaciones",
    "datos_antes",
    "datos_despues",
    "ip",
    "fecha_evaluacion",
]


def _audit_export_rows(logs: list[dict]) -> list[dict]:
    """Prepara filas de auditoría para CSV aplanando `datos_antes`/`datos_despues`."""
    rows = []
    for log in logs:
        row = dict(log)
        row["datos_antes"] = _json_cell(log.get("datos_antes"))
        row["datos_despues"] = _json_cell(log.get("datos_despues"))
        rows.append(row)
    return rows


@router.post("/documents", response_model=AdminUploadDocumentOut)
async def upload_document(
    file: UploadFile = File(...),
    titulo: str = Form(...),
    descripcion: Optional[str] = Form(default=None),
    categoria_id: Optional[int] = Form(default=None),
    codigo_documento: Optional[str] = Form(default=None),
    auth: AuthContext = Depends(get_admin_auth),
) -> AdminUploadDocumentOut:
    """Sube un documento PDF nuevo con su primera versión y lo indexa.

    Guard: staff ADMIN|SECRETARIA. Multipart: `file`, `titulo`, metadatos opcionales
    (`descripcion`, `categoria_id`, `codigo_documento`).
    Efectos secundarios: guarda archivo en Supabase Storage, persiste documento/
    versión/chunks y audita `DOC_UPLOAD`.
    """

    file_bytes = await file.read()
    doc, version = DocumentsService().upload_document(
        auth=auth,
        file_bytes=file_bytes,
        filename=file.filename,
        content_type=file.content_type,
        titulo=titulo,
        descripcion=descripcion,
        categoria_id=categoria_id,
        codigo_documento=codigo_documento,
    )

    return AdminUploadDocumentOut(
        document=_doc_out(doc, version),
        version=_version_out(version),
    )


@router.get("/documents/{documento_id}", response_model=DocumentDetailOut)
def get_document(
    documento_id: int,
    auth: AuthContext = Depends(get_admin_auth),
) -> DocumentDetailOut:
    """Devuelve un documento con todas sus versiones.

    Guard: staff ADMIN|SECRETARIA. 404 si no existe o es de otra institución
    (404 para no filtrar recursos ajenos).
    """
    result = DocumentsService().get_document(documento_id, auth)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    doc, versions = result
    return DocumentDetailOut(
        id=doc["id"],
        categoria_id=doc.get("categoria_id"),
        codigo_documento=doc.get("codigo_documento"),
        titulo=doc["titulo"],
        descripcion=doc.get("descripcion"),
        activo=doc["activo"],
        fecha_creacion=doc["fecha_creacion"],
        versiones=[_version_out(v) for v in versions],
    )


@router.get("/documents/{documento_id}/download")
def download_document(
    documento_id: int,
    auth: AuthContext = Depends(get_admin_auth),
) -> Response:
    """Descarga el PDF original de la versión activa como attachment.

    Guard: staff ADMIN|SECRETARIA. 404 si no existe o es de otra institución.
    """
    result = DocumentsService().download_original(documento_id, auth)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    content, filename, mime_type, _ruta_archivo = result
    safe_filename = filename or f"documento_{documento_id}.pdf"
    return Response(
        content=content,
        media_type=mime_type or "application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_filename}"',
            "Content-Length": str(len(content)),
        },
    )


@router.delete("/documents/{documento_id}", response_model=DocumentOut)
def deactivate_document(
    documento_id: int,
    auth: AuthContext = Depends(get_admin_auth),
) -> DocumentOut:
    """Desactiva (soft) un documento; no borra el archivo ni las versiones.

    Guard: staff ADMIN|SECRETARIA. 404 si no existe o ya está inactivo.
    Efecto secundario: auditoría `DOC_DEACTIVATE`.
    """
    result = DocumentsService().deactivate_document(documento_id, auth)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found or already inactive")
    doc, version = result
    return _doc_out(doc, version)


@router.post(
    "/documents/{documento_id}/versions",
    response_model=AdminUploadVersionOut,
    status_code=status.HTTP_201_CREATED,
)
async def upload_new_version(
    documento_id: int,
    file: UploadFile = File(...),
    auth: AuthContext = Depends(get_admin_auth),
) -> AdminUploadVersionOut:
    """Carga una nueva versión PDF para un documento existente y la indexa.

    Guard: staff ADMIN|SECRETARIA. 404 si el documento no existe o es ajeno.
    Devuelve 201. Efectos: storage + chunks/embeddings y auditoría `DOC_VERSION`.
    """

    file_bytes = await file.read()
    try:
        doc, version = DocumentsService().upload_new_version(
            documento_id=documento_id,
            auth=auth,
            file_bytes=file_bytes,
            filename=file.filename,
            content_type=file.content_type,
        )
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")

    return AdminUploadVersionOut(
        document=_doc_out(doc, version),
        version=_version_out(version),
    )


@router.get("/documents", response_model=PaginatedResponse[DocumentOut])
def list_documents(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_admin_auth),
) -> PaginatedResponse[DocumentOut]:
    """Lista los documentos de la institución del admin (paginado).

    Guard: staff ADMIN|SECRETARIA. Query: `limit` (1-100), `offset`.
    Incluye la versión activa de cada documento.
    """
    items = DocumentsService().list_documents(auth)
    total = len(items)
    page = items[offset : offset + limit]
    return PaginatedResponse[DocumentOut](
        items=[_doc_out(d, v) for d, v in page],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.post("/reindex", response_model=AdminReindexOut)
def reindex(payload: AdminReindexIn, auth: AuthContext = Depends(get_admin_auth)) -> AdminReindexOut:
    """Reindexa versiones activas (documento puntual o todos) con `IndexingService`.

    Guard: staff ADMIN|SECRETARIA. Body: `documento_id` opcional.
    Devuelve cantidad de versiones actualizadas. 503 si el schema de Supabase
    carece de la columna `updated_at` requerida por el trigger; auditoría `DOC_REINDEX`.
    """
    try:
        updated = DocumentsService().reindex(documento_id=payload.documento_id, auth=auth)
    except Exception as exc:
        if "updated_at" in str(exc):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Supabase schema mismatch: documento_versiones necesita la columna "
                    "updated_at porque existe el trigger trg_documento_versiones_updated_at."
                ),
            ) from exc
        raise
    return AdminReindexOut(updated_versions=updated)


def _call_audit_list(list_fn: Callable, auth, **filters) -> list[dict]:
    """Llama al listado pasando solo filtros no nulos (compatibilidad con fakes/tests)."""
    clean = {k: v for k, v in filters.items() if v is not None}
    if clean:
        return list_fn(auth, **clean)
    return list_fn(auth)


@router.get("/audit", response_model=PaginatedResponse[AuditLogOut])
def get_audit(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    accion: Optional[str] = Query(default=None),
    entidad: Optional[str] = Query(default=None),
    entidad_id: Optional[str] = Query(default=None),
    solo_gestion: Optional[bool] = Query(default=None),
    desde: Optional[str] = Query(default=None),
    hasta: Optional[str] = Query(default=None),
    modelo: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(get_admin_auth),
) -> PaginatedResponse[AuditLogOut]:
    """Lista la auditoría de la institución del admin (paginada).

    Guard: staff ADMIN|SECRETARIA. Query: paginación y filtros `accion`,
    `entidad`, `entidad_id`, `solo_gestion`, `desde`, `hasta`, `modelo`.
    Adjunta email/nombre del actor.
    """
    logs = _call_audit_list(
        AuditService().list_audit_logs,
        auth,
        accion=accion,
        entidad=entidad,
        entidad_id=entidad_id,
        solo_gestion=solo_gestion,
        desde=desde,
        hasta=hasta,
        modelo=modelo,
    )
    logs = attach_actors(logs)
    total = len(logs)
    page = logs[offset : offset + limit]
    return PaginatedResponse[AuditLogOut](
        items=[_audit_out(a) for a in page],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.get("/users", response_model=PaginatedResponse[UserOut])
def list_users(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> PaginatedResponse[UserOut]:
    """Lista los usuarios de la institución del admin (paginado).

    Guard: solo ADMIN institucional (`get_institution_admin_only_auth`).
    Query: `limit` (1-100), `offset`.
    """
    users = AdminService().list_users(auth)
    total = len(users)
    page = users[offset : offset + limit]
    return PaginatedResponse[UserOut](
        items=page,
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.get("/feedback", response_model=PaginatedResponse[AdminFeedbackOut])
def list_feedback(
    conversacion_id: Optional[int] = Query(default=None),
    message_id: Optional[int] = Query(default=None),
    rating: Optional[int] = Query(default=None, ge=1, le=5),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> PaginatedResponse[AdminFeedbackOut]:
    """Lista el feedback de la institución con filtros opcionales.

    Guard: solo ADMIN institucional. Query: `conversacion_id`, `message_id`,
    `rating` (1-5), `limit`, `offset`. Excluye feedback oculto salvo indicación
    del repositorio (`include_inactive`).
    """
    rows = AdminService().list_feedback(
        auth,
        conversacion_id=conversacion_id,
        message_id=message_id,
        rating=rating,
    )
    total = len(rows)
    page = rows[offset : offset + limit]
    return PaginatedResponse[AdminFeedbackOut](
        items=[
            AdminFeedbackOut(
                id=r["id"],
                message_id=r["message_id"],
                conversacion_id=(r.get("mensajes") or {}).get("conversacion_id"),
                rating=r["rating"],
                comment=r.get("comment"),
                external_auth_id=r.get("external_auth_id"),
                contenido_texto=(r.get("mensajes") or {}).get("contenido_texto"),
                audit_id=str(r.get("audit_id")) if r.get("audit_id") else None,
                created_at=str(r.get("created_at")) if r.get("created_at") else None,
            )
            for r in page
        ],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.delete("/feedback/{feedback_id}", status_code=status.HTTP_204_NO_CONTENT)
def deactivate_feedback(
    feedback_id: int,
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> None:
    """Oculta (soft) un feedback de la institución; no lo borra físicamente.

    Guard: solo ADMIN institucional. 404 si no existe o es ajeno.
    Devuelve 204. Auditoría `FEEDBACK_HIDE`.
    """
    ok = AdminService().deactivate_feedback(auth=auth, feedback_id=feedback_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feedback not found or already inactive")


@router.get("/conversations", response_model=PaginatedResponse[AdminConversationOut])
def list_admin_conversations(
    include_hidden: bool = Query(default=False),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_admin_auth),
) -> PaginatedResponse[AdminConversationOut]:
    """Lista todas las conversaciones de la institución (vista agregada).

    Guard: staff ADMIN|SECRETARIA. Query: `include_hidden` (default false),
    `limit` (1-100), `offset`. Aislamiento por `institucion_id`.
    """
    service = ConversationsService()
    convs = service.list_institution_conversations(auth.institucion_id, include_hidden)
    total = len(convs)
    page = convs[offset : offset + limit]
    return PaginatedResponse[AdminConversationOut](
        items=[
            AdminConversationOut(
                id=c["id"],
                title=c["title"],
                last_interaction=c.get("last_interaction"),
                message_count=service.count_messages(c["id"]),
                external_auth_id=c.get("external_auth_id", ""),
            )
            for c in page
        ],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.get("/conversations/{conversation_id}", response_model=AdminConversationDetailOut)
def get_admin_conversation(
    conversation_id: int,
    auth: AuthContext = Depends(get_admin_auth),
) -> AdminConversationDetailOut:
    """Devuelve detalle institucional de una conversación con mensajes y fuentes.

    Guard: staff ADMIN|SECRETARIA. 403 si el admin no tiene membresía
    institucional; 404 si la conversación no existe o es de otra institución.
    """
    if auth.institucion_id is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Institution membership required")

    service = ConversationsService()
    conv = service.get_institution_conversation(conversation_id, auth.institucion_id)
    if not conv:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    return AdminConversationDetailOut(
        id=conv["id"],
        title=conv["title"],
        external_auth_id=conv.get("external_auth_id", ""),
        messages=[message_out(m) for m in service.get_messages(conversation_id)],
    )


@router.get("/audit/export")
def export_audit(
    accion: Optional[str] = Query(default=None),
    entidad: Optional[str] = Query(default=None),
    entidad_id: Optional[str] = Query(default=None),
    solo_gestion: Optional[bool] = Query(default=None),
    desde: Optional[str] = Query(default=None),
    hasta: Optional[str] = Query(default=None),
    modelo: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(get_admin_auth),
) -> Response:
    """Exporta la auditoría institucional filtrada como CSV (`audit.csv`).

    Guard: staff ADMIN|SECRETARIA. Mismos filtros que `GET /audit` (sin paginar).
    """
    logs = _call_audit_list(
        AuditService().list_audit_logs,
        auth,
        accion=accion,
        entidad=entidad,
        entidad_id=entidad_id,
        solo_gestion=solo_gestion,
        desde=desde,
        hasta=hasta,
        modelo=modelo,
    )
    logs = attach_actors(logs)
    csv_text = to_csv(_audit_export_rows(logs), AUDIT_EXPORT_COLUMNS)
    return csv_response(csv_text, "audit.csv")


@router.get("/comprobantes/export")
def export_comprobantes(auth: AuthContext = Depends(get_institution_admin_only_auth)) -> Response:
    """Exporta los comprobantes de la institución como CSV (`comprobantes.csv`).

    Guard: solo ADMIN institucional.
    """
    rows = BillingService().list_comprobantes(auth)
    csv_text = to_csv(
        rows,
        ["id", "institucion_id", "pago_id", "tipo_comprobante", "numero", "estado", "importe", "moneda", "referencia_externa", "fecha_emision"],
    )
    return csv_response(csv_text, "comprobantes.csv")


@router.get("/metrics/export")
def export_metrics(auth: AuthContext = Depends(get_admin_auth)) -> Response:
    """Exporta las métricas IA institucionales como CSV (`metrics.csv`).

    Guard: staff ADMIN|SECRETARIA.
    """
    m = AdminService().get_metrics(auth)
    return csv_response(metrics_to_csv(m), "metrics.csv")


@router.get("/metrics", response_model=MetricsOut)
def get_metrics(
    auth: AuthContext = Depends(get_admin_auth),
    desde: Optional[str] = Query(default=None),
    hasta: Optional[str] = Query(default=None),
    categoria_id: Optional[int] = Query(default=None),
    modelo: Optional[str] = Query(default=None),
    documento_id: Optional[int] = Query(default=None),
    granularidad: Optional[str] = Query(default="day"),
) -> MetricsOut:
    """Métricas IA agregadas de la institución del admin.

    Guard: staff ADMIN|SECRETARIA. Filtros opcionales: `desde`, `hasta`,
    `categoria_id`, `modelo`, `documento_id`, `granularidad` (default `day`).
    """
    return AdminService().get_metrics(
        auth,
        desde=desde,
        hasta=hasta,
        categoria_id=categoria_id,
        modelo=modelo,
        documento_id=documento_id,
        granularidad=granularidad,
    )


@router.get("/config", response_model=List[ConfigParamOut])
def list_config(auth: AuthContext = Depends(get_institution_admin_only_auth)) -> List[ConfigParamOut]:
    """Lista parámetros de configuración activos (institucionales + globales).

    Guard: solo ADMIN institucional. Un platform admin ve solo los globales.
    Respuesta: lista sin paginar; excluye filas con `activo=false`.
    """
    from app.repositories.config_repository import ConfigParametersRepository
    repo = ConfigParametersRepository()
    inst_id = auth.institucion_id if not auth.is_platform_admin else None
    rows = repo.list_by_institution(inst_id) if inst_id else repo.list_params()
    # For dashboard: include institutional + global; filter active only; respect precedence manually handled by repo
    return [
        ConfigParamOut(
            id=r.get("id"),
            institucion_id=r.get("institucion_id"),
            clave=r.get("clave"),
            valor=r.get("valor"),
            tipo=r.get("tipo"),
            descripcion=r.get("descripcion"),
            editable_desde_dashboard=r.get("editable_desde_dashboard", True),
            activo=r.get("activo", True),
            created_at=str(r.get("created_at")) if r.get("created_at") else None,
            updated_at=str(r.get("updated_at")) if r.get("updated_at") else None,
        )
        for r in rows if r.get("activo") is not False
    ]


@router.put("/config/{clave}", response_model=ConfigParamOut)
def update_config(
    clave: str,
    payload: ConfigParamIn,
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> ConfigParamOut:
    """Actualiza (o crea override institucional de) un parámetro de configuración.

    Guard: solo ADMIN institucional; platform admin edita filas globales.
    403 si la fila no es `editable_desde_dashboard`; 500 si falla la escritura.
    Efecto secundario: auditoría `CONFIG_UPDATE` con valores antes/después.

    Un admin institucional nunca modifica la fila global: `set_param` crea/actualiza
    una fila propia con `institucion_id` (override por precedencia institucional).
    """
    # Institucional no puede editar globales (institucion_id NULL); plataforma sí puede editar globales
    from app.repositories.config_repository import ConfigParametersRepository
    repo = ConfigParametersRepository()
    # Check existing row
    existing = repo.get_param(clave, auth.institucion_id if not auth.is_platform_admin else None)
    # If row is not editable_desde_dashboard, block
    if existing and existing.get("editable_desde_dashboard") is False:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not editable from dashboard")
    # Si un admin institucional edita una clave que solo existe como global,
    # `set_param` crea/actualiza una fila institucional (override). La fila
    # global no se modifica; eso queda reservado al platform admin.
    result = repo.set_param(
        clave=clave,
        valor=str(payload.valor),
        tipo=payload.tipo,
        institucion_id=auth.institucion_id if not auth.is_platform_admin else None,
        descripcion=payload.descripcion,
    )
    if not result:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Update failed")
    # Invalida la caché compartida de ConfigService para que el cambio se
    # refleje de inmediato en los pipelines (chat/voz/retrieval).
    from app.services.config_service import ConfigService
    ConfigService().invalidate(clave, result.get("institucion_id"))
    # Auditoría de cambio de configuración (antes/después)
    record_action(
        "CONFIG_UPDATE",
        auth,
        entidad="config_parametro",
        entidad_id=clave,
        antes={
            "valor": existing.get("valor") if existing else None,
            "tipo": existing.get("tipo") if existing else None,
            "institucion_id": existing.get("institucion_id") if existing else None,
        },
        despues={
            "valor": result.get("valor"),
            "tipo": result.get("tipo"),
            "institucion_id": result.get("institucion_id"),
        },
        detalle=f"clave={clave} tipo={payload.tipo} (global={auth.is_platform_admin})",
    )
    return ConfigParamOut(
        id=result.get("id"),
        institucion_id=result.get("institucion_id"),
        clave=result.get("clave"),
        valor=result.get("valor"),
        tipo=result.get("tipo"),
        descripcion=result.get("descripcion"),
        editable_desde_dashboard=result.get("editable_desde_dashboard", True),
        activo=result.get("activo", True),
        created_at=str(result.get("created_at")) if result.get("created_at") else None,
        updated_at=str(result.get("updated_at")) if result.get("updated_at") else None,
    )


# --- Billing lectura institucional ---
@router.get("/subscription/history", response_model=PaginatedResponse[SubscriptionHistoryOut])
def get_subscription_history(
    auth: AuthContext = Depends(get_institution_admin_only_auth),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> PaginatedResponse[SubscriptionHistoryOut]:
    """Historial de suscripciones de la institución (paginado).

    Guard: solo ADMIN institucional. Query: `limit` (1-100), `offset`.
    """
    from app.services.billing_service import BillingService
    items = BillingService().get_subscription_history(auth)
    total = len(items)
    page = items[offset:offset+limit]
    return PaginatedResponse[SubscriptionHistoryOut](
        items=[SubscriptionHistoryOut(**item) for item in page],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )

@router.get("/subscription", response_model=SubscriptionOut)
def get_subscription(
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> SubscriptionOut:
    """Suscripción actual de la institución junto con su plan.

    Guard: solo ADMIN institucional. 404 si la institución no tiene suscripción.
    """
    from app.services.billing_service import BillingService
    sub = BillingService().get_subscription(auth)
    if not sub:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")
    plan = BillingService().get_plan_for_subscription(auth)
    return SubscriptionOut(
        id=sub.get("id"),
        institucion_id=sub.get("institucion_id"),
        plan_id=sub.get("plan_id"),
        estado=sub.get("estado"),
        fecha_inicio=str(sub.get("fecha_inicio")) if sub.get("fecha_inicio") else None,
        fecha_vencimiento=str(sub.get("fecha_vencimiento")) if sub.get("fecha_vencimiento") else None,
        fecha_cancelacion=str(sub.get("fecha_cancelacion")) if sub.get("fecha_cancelacion") else None,
        cancelacion_programada=sub.get("cancelacion_programada") or False,
        auto_renovacion=sub.get("auto_renovacion") or False,
        periodo_prueba_inicio=str(sub.get("periodo_prueba_inicio")) if sub.get("periodo_prueba_inicio") else None,
        periodo_prueba_fin=str(sub.get("periodo_prueba_fin")) if sub.get("periodo_prueba_fin") else None,
        stripe_subscription_id=sub.get("stripe_subscription_id"),
        stripe_customer_id=sub.get("stripe_customer_id"),
        plan=PlanOut(
            id=plan.get("id"),
            codigo=plan.get("codigo"),
            nombre=plan.get("nombre") or "",
            descripcion=plan.get("descripcion"),
            precio=plan.get("precio"),
            moneda=plan.get("moneda"),
            intervalo=plan.get("intervalo"),
            max_documentos=plan.get("max_documentos"),
            max_usuarios=plan.get("max_usuarios"),
            max_estudiantes=plan.get("max_estudiantes"),
            features=plan.get("features") if isinstance(plan.get("features"), dict) else None,
            activo=plan.get("activo", True),
            created_at=str(plan.get("created_at")) if plan.get("created_at") else None,
            updated_at=str(plan.get("updated_at")) if plan.get("updated_at") else None,
        ) if plan else None,
        created_at=str(sub.get("created_at")) if sub.get("created_at") else None,
        updated_at=str(sub.get("updated_at")) if sub.get("updated_at") else None,
    )


@router.get("/plan", response_model=PlanOut)
def get_plan(
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> PlanOut:
    """Plan vigente asociado a la suscripción de la institución.

    Guard: solo ADMIN institucional. 404 si no hay plan/suscripción.
    """
    from app.services.billing_service import BillingService
    plan = BillingService().get_plan_for_subscription(auth)
    if not plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    return PlanOut(
        id=plan.get("id"),
        codigo=plan.get("codigo"),
        nombre=plan.get("nombre") or "",
        descripcion=plan.get("descripcion"),
        precio=plan.get("precio"),
        moneda=plan.get("moneda"),
        intervalo=plan.get("intervalo"),
        max_documentos=plan.get("max_documentos"),
        max_usuarios=plan.get("max_usuarios"),
        max_estudiantes=plan.get("max_estudiantes"),
        features=plan.get("features") if isinstance(plan.get("features"), dict) else None,
        activo=plan.get("activo", True),
        stripe_product_id=plan.get("stripe_product_id"),
        stripe_price_id=plan.get("stripe_price_id"),
        created_at=str(plan.get("created_at")) if plan.get("created_at") else None,
        updated_at=str(plan.get("updated_at")) if plan.get("updated_at") else None,
    )


@router.get("/plans", response_model=list[PlanOut])
def list_plans(
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> list[PlanOut]:
    """Lista los planes disponibles que el admin institucional puede contratar.

    Guard: solo ADMIN institucional. Respuesta: lista sin paginar.
    """
    plans = BillingService().list_plans_for_admin()
    return [
        PlanOut(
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
            stripe_product_id=p.get("stripe_product_id"),
            stripe_price_id=p.get("stripe_price_id"),
            created_at=str(p.get("created_at")) if p.get("created_at") else None,
            updated_at=str(p.get("updated_at")) if p.get("updated_at") else None,
        )
        for p in plans
    ]


@router.get("/pagos", response_model=PaginatedResponse[PagoOut])
def list_pagos(
    auth: AuthContext = Depends(get_institution_admin_only_auth),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> PaginatedResponse[PagoOut]:
    """Lista los pagos de la institución del admin (paginado).

    Guard: solo ADMIN institucional. Query: `limit` (1-100), `offset`.
    """
    from app.services.billing_service import BillingService
    rows = BillingService().list_pagos(auth)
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


@router.post("/stripe/sync-plan", response_model=StripePlanSyncOut)
def sync_plan_with_stripe(
    payload: StripePlanSyncIn,
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> StripePlanSyncOut:
    """Sincroniza un plan local con Stripe (crea/actualiza product y price).

    Guard: solo ADMIN institucional. 503 si Stripe no está configurado; 404 si
    el plan no existe. Efectos secundarios: llamadas a Stripe, actualización de
    `stripe_product_id`/`stripe_price_id` y auditoría `BILLING_SYNC_PLAN`.
    """
    service = get_stripe_agent_service()
    if not service.configured:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Stripe is not configured")

    repo = BillingService().repo
    plan = repo.get_plan(payload.plan_id)
    if not plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")

    metadata = {"plan_id": str(plan["id"]), "codigo": plan.get("codigo") or ""}
    product_created = False
    price_created = False

    product = service.create_or_update_product(
        name=plan["nombre"],
        description=plan.get("descripcion"),
        metadata=metadata,
        stripe_product_id=plan.get("stripe_product_id"),
    )
    if not plan.get("stripe_product_id"):
        product_created = True

    interval = (plan.get("intervalo") or "monthly").lower()
    recurring_interval = "month" if interval.startswith("month") else "year" if interval.startswith("year") else None
    currency = (plan.get("moneda") or "USD").lower()
    # Monedas cero-decimal (PYG) no se multiplican por 100: Stripe las recibe tal cual.
    from app.services.stripe_money import to_stripe_amount

    unit_amount = to_stripe_amount(plan.get("precio"), currency)

    price = service.create_or_update_price(
        product_id=product["id"],
        unit_amount=unit_amount,
        currency=currency,
        recurring_interval=recurring_interval,
        metadata=metadata,
        stripe_price_id=plan.get("stripe_price_id"),
        active=bool(plan.get("activo", True)),
    )
    if not plan.get("stripe_price_id"):
        price_created = True

    updated = repo.update_plan_stripe_refs(payload.plan_id, stripe_product_id=product["id"], stripe_price_id=price["id"])
    try:
        from app.repositories.audit_repository import AuditRepository

        AuditRepository().log_action(
            "BILLING_SYNC_PLAN",
            external_auth_id=auth.external_auth_id,
            institucion_id=auth.institucion_id,
            detalle=f"plan_id={payload.plan_id}",
        )
    except Exception:  # noqa: BLE001
        pass
    return StripePlanSyncOut(
        plan_id=payload.plan_id,
        stripe_product_id=updated.get("stripe_product_id") if updated else product["id"],
        stripe_price_id=updated.get("stripe_price_id") if updated else price["id"],
        stripe_product_created=product_created,
        stripe_price_created=price_created,
    )


@router.post("/stripe/create-subscription", response_model=SubscriptionCreateOut)
def create_subscription_with_stripe(
    payload: SubscriptionCreateIn,
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> SubscriptionCreateOut:
    """Crea una suscripción Stripe para la institución con el `plan_id` indicado.

    Guard: solo ADMIN institucional. Errores: 403 sin permiso institucional,
    404 plan no encontrado, 503 Stripe no configurado/error operativo.
    Efectos secundarios: Stripe + persistencia local + auditoría `BILLING_CREATE_SUBSCRIPTION`.
    """
    try:
        subscription = BillingService().create_subscription_for_institution(auth, payload.plan_id)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))

    latest_invoice = subscription.get("latest_invoice") or {}
    payment_intent = latest_invoice.get("payment_intent") or {}
    client_secret = payment_intent.get("client_secret") if isinstance(payment_intent, dict) else None
    return SubscriptionCreateOut(
        subscription_id=subscription["id"],
        customer_id=subscription["customer"],
        status=subscription.get("status"),
        latest_invoice_payment_intent_id=payment_intent.get("id") if isinstance(payment_intent, dict) else None,
        client_secret=client_secret,
    )


@router.post("/stripe/cancel-subscription", response_model=SubscriptionActionOut)
def cancel_subscription_with_stripe(
    payload: SubscriptionCancelIn,
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> SubscriptionActionOut:
    """Cancela la suscripción Stripe de la institución (inmediata o al fin del período).

    Guard: solo ADMIN institucional. Errores: 403/404/503.
    Efectos: Stripe + persistencia + auditoría `BILLING_CANCEL`.
    """
    try:
        updated = BillingService().cancel_subscription_for_institution(auth, cancel_at_period_end=payload.cancel_at_period_end)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))

    return SubscriptionActionOut(
        subscription_id=updated["id"],
        customer_id=updated.get("customer"),
        status=updated.get("status"),
        cancel_at_period_end=bool(updated.get("cancel_at_period_end", False)),
        canceled_at=str(updated.get("canceled_at")) if updated.get("canceled_at") else None,
    )


@router.post("/stripe/checkout", response_model=CheckoutSessionOut)
def create_checkout_session(
    payload: CheckoutSessionIn,
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> CheckoutSessionOut:
    """Crea una sesión de Stripe Checkout para contratar un plan.

    Guard: solo ADMIN institucional. Body: `plan_id`, `success_url`, `cancel_url`.
    Devuelve URL y `session_id`. Efectos: Stripe + auditoría `BILLING_CHECKOUT`.
    """
    session = BillingService().create_checkout_session_for_institution(
        auth, payload.plan_id, payload.success_url, payload.cancel_url
    )
    return CheckoutSessionOut(url=session.get("url"), session_id=session.get("id"))


@router.get("/stripe/subscription", response_model=StripeSubscriptionOut)
def get_stripe_subscription(
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> StripeSubscriptionOut:
    """Consulta en Stripe el estado de la suscripción de la institución.

    Guard: solo ADMIN institucional. Errores: 403, 404 (sin suscripción),
    503 (Stripe no configurado) y 502 si Stripe SDK falla (para no romper CORS).
    """
    try:
        result = BillingService().get_stripe_subscription(auth)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except Exception as exc:  # noqa: BLE001 - Stripe SDK errors must not bypass CORS
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Stripe request failed: {exc}")

    latest_invoice = result.get("latest_invoice") or {}
    payment_intent = latest_invoice.get("payment_intent") or {}
    return StripeSubscriptionOut(
        subscription_id=result.get("id"),
        customer_id=result.get("customer"),
        status=result.get("status"),
        cancel_at_period_end=bool(result.get("cancel_at_period_end", False)),
        current_period_end=str(result.get("current_period_end")) if result.get("current_period_end") else None,
        current_period_start=str(result.get("current_period_start")) if result.get("current_period_start") else None,
        latest_invoice_payment_intent_id=payment_intent.get("id") if isinstance(payment_intent, dict) else None,
        latest_invoice_status=latest_invoice.get("status") if isinstance(latest_invoice, dict) else None,
    )


@router.post("/stripe/reactivate-subscription", response_model=SubscriptionActionOut)
def reactivate_subscription_with_stripe(
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> SubscriptionActionOut:
    """Reactiva una suscripción cancelada al fin del período.

    Guard: solo ADMIN institucional. Errores: 403/404/503.
    Efectos: Stripe + persistencia + auditoría `BILLING_REACTIVATE`.
    """
    try:
        updated = BillingService().reactivate_subscription_for_institution(auth)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))

    return SubscriptionActionOut(
        subscription_id=updated["id"],
        customer_id=updated.get("customer"),
        status=updated.get("status"),
        cancel_at_period_end=bool(updated.get("cancel_at_period_end", False)),
        canceled_at=str(updated.get("canceled_at")) if updated.get("canceled_at") else None,
    )


@router.post("/stripe/portal-session", response_model=StripePortalSessionOut)
def create_portal_session(
    payload: StripePortalSessionIn,
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> StripePortalSessionOut:
    """Crea una sesión del Customer Portal de Stripe para gestionar el billing.

    Guard: solo ADMIN institucional. Body: `return_url`.
    Efectos: llamada a Stripe + auditoría `BILLING_PORTAL`.
    """
    result = BillingService().create_billing_portal_session(auth, return_url=payload.return_url)
    return StripePortalSessionOut(
        url=result.get("url"),
        id=result.get("id"),
        customer_id=result.get("customer"),
    )


@router.post("/stripe/change-plan", response_model=SubscriptionChangePlanOut)
def change_plan_with_stripe(
    payload: SubscriptionChangePlanIn,
    auth: AuthContext = Depends(get_institution_admin_only_auth),
) -> SubscriptionChangePlanOut:
    """Cambia el plan de la suscripción activa en Stripe.

    Guard: solo ADMIN institucional. Body: `plan_id`.
    Efectos: Stripe + persistencia + auditoría `BILLING_CHANGE_PLAN`; puede
    devolver `client_secret` si el prorrateo genera un pago pendiente.
    """
    updated = BillingService().change_subscription_plan(auth, payload.plan_id)
    latest_invoice = updated.get("latest_invoice") or {}
    payment_intent = latest_invoice.get("payment_intent") or {}
    return SubscriptionChangePlanOut(
        subscription_id=updated.get("id"),
        customer_id=updated.get("customer"),
        status=updated.get("status"),
        latest_invoice_payment_intent_id=payment_intent.get("id") if isinstance(payment_intent, dict) else None,
        client_secret=payment_intent.get("client_secret") if isinstance(payment_intent, dict) else None,
    )


@router.get("/comprobantes", response_model=PaginatedResponse[ComprobanteOut])
def list_comprobantes(
    auth: AuthContext = Depends(get_institution_admin_only_auth),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> PaginatedResponse[ComprobanteOut]:
    """Lista los comprobantes de la institución del admin (paginado).

    Guard: solo ADMIN institucional. Query: `limit` (1-100), `offset`.
    """
    from app.services.billing_service import BillingService
    rows = BillingService().list_comprobantes(auth)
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


@router.get("/escalamientos", response_model=PaginatedResponse[EscalamientoOut])
def list_escalamientos(
    auth: AuthContext = Depends(get_admin_auth),
    estado: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> PaginatedResponse[EscalamientoOut]:
    """Lista los escalamientos a operador humano de la institución.

    Guard: staff ADMIN|SECRETARIA. Query: `estado` (workflow PENDING/RESOLVED),
    `limit`, `offset`. Reutiliza la tabla `notificaciones` con `datos` jsonb.
    """
    from app.services.handoff_service import HandoffService
    rows = HandoffService().list_escalamientos(
        institucion_id=auth.institucion_id,
        workflow_estado=estado,
        limit=limit,
        offset=offset,
    )
    total = len(rows)
    return PaginatedResponse[EscalamientoOut](
        items=[
            EscalamientoOut(
                id=r.get("id"),
                institucion_id=r.get("institucion_id"),
                motivo=r.get("datos", {}).get("motivo"),
                resumen=r.get("datos", {}).get("resumen"),
                conversacion_id=r.get("datos", {}).get("conversacion_id"),
                mensaje_id=r.get("datos", {}).get("mensaje_id"),
                audit_id=r.get("datos", {}).get("audit_id"),
                external_auth_id=r.get("datos", {}).get("external_auth_id"),
                workflow_estado=r.get("datos", {}).get("workflow_estado", "PENDING"),
                resolved_by=r.get("datos", {}).get("resolved_by"),
                resolved_at=r.get("datos", {}).get("resolved_at"),
                created_at=str(r.get("created_at")) if r.get("created_at") else None,
            ) for r in rows
        ],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.post("/escalamientos/{notification_id}/resolve", response_model=EscalamientoOut)
def resolve_escalamiento(
    notification_id: int,
    auth: AuthContext = Depends(get_admin_auth),
) -> EscalamientoOut:
    """Marca un escalamiento como RESOLVED registrando al staff que lo resolvió.

    Guard: staff ADMIN|SECRETARIA. 404 si no existe o no es accesible.
    Efecto secundario: actualiza workflow y audita `ESCALAMIENTO_RESOLVE`.
    """
    from app.services.handoff_service import HandoffService
    updated = HandoffService().resolve_escalation(
        notification_id=notification_id,
        resolved_by=auth.external_auth_id,
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Escalamiento not found")
    datos = updated.get("datos") or {}
    record_action(
        "ESCALAMIENTO_RESOLVE",
        auth,
        entidad="escalamiento",
        entidad_id=notification_id,
        antes={"workflow_estado": "PENDING"},
        despues={
            "workflow_estado": datos.get("workflow_estado", "RESOLVED"),
            "resolved_by": datos.get("resolved_by"),
            "resolved_at": datos.get("resolved_at"),
        },
        detalle=f"notification_id={notification_id}",
    )
    return EscalamientoOut(
        id=updated.get("id"),
        institucion_id=updated.get("institucion_id"),
        motivo=datos.get("motivo"),
        resumen=datos.get("resumen"),
        conversacion_id=datos.get("conversacion_id"),
        mensaje_id=datos.get("mensaje_id"),
        audit_id=datos.get("audit_id"),
        external_auth_id=datos.get("external_auth_id"),
        workflow_estado=datos.get("workflow_estado", "PENDING"),
        resolved_by=datos.get("resolved_by"),
        resolved_at=datos.get("resolved_at"),
        created_at=str(updated.get("created_at")) if updated.get("created_at") else None,
    )
