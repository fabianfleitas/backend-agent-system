"""Schemas compartidos por toda la API.

Incluye enums, paginación y errores genéricos, representaciones de usuarios,
conversaciones, mensajes, fuentes RAG, feedback, documentos/versiones y auditoría,
reutilizados por los endpoints de chat, conversaciones, administración y plataforma.
"""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Generic, List, Optional, Sequence, TypeVar
from uuid import UUID

from pydantic import BaseModel, Field

T = TypeVar("T")


class UserRole(str, Enum):
    """Roles legacy de usuario (`app_users.role` está deprecado como fuente de permisos).

    Se conserva por compatibilidad con el contrato de `UserOut.role`.
    """

    STUDENT = "STUDENT"
    STAFF = "STAFF"
    ADMIN = "ADMIN"


class DocumentStatus(str, Enum):
    """Estado del ciclo de indexación de una versión documental."""

    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    READY = "READY"
    FAILED = "FAILED"


class ApiError(BaseModel):
    """Forma estándar de error de la API (`{"detail": ...}`)."""

    detail: str


class PaginationMeta(BaseModel):
    """Metadatos de paginación incluidos en las respuestas paginadas."""

    total: int
    limit: int
    offset: int


class PaginatedResponse(BaseModel, Generic[T]):
    """Envoltorio genérico para listados paginados."""

    items: Sequence[T]
    pagination: PaginationMeta


class ConversationSummaryOut(BaseModel):
    """Resumen de conversación del usuario (`GET /api/conversations/`)."""

    id: int
    title: str
    last_interaction: datetime
    message_count: int


class AdminConversationOut(BaseModel):
    """Resumen de conversación institucional para administradores (`GET /api/admin/conversations`)."""

    id: int
    title: str
    last_interaction: datetime
    message_count: int
    external_auth_id: str


class ConversationDetailOut(BaseModel):
    """Detalle de conversación del usuario con sus mensajes."""

    id: int
    title: str
    messages: List[MessageOut]


class ConversationBatchIn(BaseModel):
    """Solicitud de detalle en lote (`POST /api/conversations/details`)."""

    conversation_ids: List[int] = Field(min_length=1, max_length=100)


class AdminConversationDetailOut(BaseModel):
    """Detalle institucional de conversación (`GET /api/admin/conversations/{id}`)."""

    id: int
    title: str
    external_auth_id: str
    messages: List[MessageOut]


class MessageOut(BaseModel):
    """Mensaje persistido de una conversación (usuario o asistente).

    Incluye metadatos de generación IA, trazabilidad de auditoría, fuentes RAG y feedback.
    """

    id: int
    conversacion_id: int
    rol_mensaje: str
    contenido_texto: str
    proveedor_ia: Optional[str] = None
    modelo_ia: Optional[str] = None
    temperatura: Optional[float] = None
    tokens_input: Optional[int] = None
    tokens_output: Optional[int] = None
    tiempo_respuesta_ms: Optional[float] = None
    fecha_envio: datetime
    audit_id: Optional[UUID] = None
    sources: List[SourceOut] = []
    # Feedback asociado al mensaje (rating y comentario), si el usuario lo calificó.
    rating: Optional[int] = None
    feedback_comment: Optional[str] = None


class AudioInteractionOut(BaseModel):
    """Metadatos de una interacción de voz (audio original/respuesta y transcripción).

    Las rutas de audio son paths internos de storage, no URLs públicas descargables.
    """

    id: int
    mensaje_id: int
    ruta_audio_original: str
    ruta_audio_respuesta: Optional[str] = None
    transcripcion: Optional[str] = None
    transcription_model: Optional[str] = None
    duracion_segundos: Optional[float] = None
    formato_audio: Optional[str] = None
    tamano_bytes: Optional[int] = None
    fecha_creacion: datetime


class SourceOut(BaseModel):
    """Fuente documental RAG citada en una respuesta."""

    document_id: int
    document: str
    page: int
    # Similitud de recuperación normalizada en el rango [0, 1].
    similarity_score: float = Field(default=0.0, ge=0.0, le=1.0)


class ChatFeedbackIn(BaseModel):
    """Payload de feedback del usuario (`POST /api/chat/feedback`)."""

    message_id: int
    # Calificación en escala de 1 a 5.
    rating: int = Field(ge=1, le=5)
    comment: Optional[str] = None
    audit_id: UUID


class ChatFeedbackOut(BaseModel):
    """Feedback persistido devuelto al usuario."""

    id: int
    message_id: int
    rating: int
    comment: Optional[str] = None
    audit_id: UUID
    created_at: datetime


class UserOut(BaseModel):
    """Perfil del usuario autenticado (`GET /me`, `PUT /me`, listados de usuarios).

    `role` se expone mapeado por compatibilidad con el frontend; los permisos reales
    dependen de `tipo_miembro` e `is_platform_admin`.
    """

    external_auth_id: str
    email: Optional[str] = None
    full_name: Optional[str] = None
    role: UserRole
    institucion_id: Optional[int] = None
    tipo_miembro: Optional[str] = None
    is_platform_admin: bool = False
    nombre_institucion: Optional[str] = None
    # Estado de la suscripción de la institución del usuario. Lo usa el
    # admin-dashboard para mostrar la pantalla de renovación cuando está vencida;
    # no restringe el acceso del estudiante al módulo alumno.
    suscripcion_estado: Optional[str] = None
    suscripcion_vigente: bool = False
    created_at: datetime
    updated_at: datetime


class UserUpdateIn(BaseModel):
    """Payload de actualización del perfil propio (`PUT /me`)."""

    full_name: Optional[str] = None


class DocumentVersionOut(BaseModel):
    """Versión de un documento con metadatos de almacenamiento e indexación."""

    id: int
    documento_id: int
    numero_version: int
    ruta_archivo: str
    status: DocumentStatus = DocumentStatus.PENDING
    es_version_activa: bool = True
    total_chunks: int = 0
    embedding_model: Optional[str] = None
    fecha_carga: datetime
    indexed_at: Optional[datetime] = None
    cargado_por_external_auth_id: str


class DocumentOut(BaseModel):
    """Documento institucional con su versión activa (si existe)."""

    id: int
    categoria_id: Optional[int] = None
    codigo_documento: Optional[str] = None
    titulo: str
    descripcion: Optional[str] = None
    activo: bool = True
    fecha_creacion: datetime
    version_activa: Optional[DocumentVersionOut] = None


class AuditLogOut(BaseModel):
    """Registro de auditoría (`GET /api/admin/audit`, `GET /api/platform/audit`).

    Mezcla eventos de evaluación IA (scores/observaciones) y de gestión
    (acción/entidad/datos antes-después/IP/UA).
    """

    id: UUID
    mensaje_id: Optional[int] = None
    score_fidelidad: Optional[float] = None
    score_relevancia: Optional[float] = None
    score_contexto: Optional[float] = None
    observaciones: Optional[str] = None
    fecha_evaluacion: datetime
    accion: Optional[str] = None
    entidad: Optional[str] = None
    entidad_id: Optional[str] = None
    external_auth_id: Optional[str] = None
    actor_email: Optional[str] = None
    actor_nombre: Optional[str] = None
    datos_antes: Optional[Any] = None
    datos_despues: Optional[Any] = None
    ip: Optional[str] = None
    user_agent: Optional[str] = None
