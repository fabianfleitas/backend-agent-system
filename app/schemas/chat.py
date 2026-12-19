"""Schemas de entrada/salida del chat (`POST /api/chat/query`, `regenerate` y `voice`).

Representan las consultas de texto/voz, la regeneración de respuestas y la respuesta
completa del asistente con fuentes RAG, trazabilidad de auditoría y mensajes persistidos.
"""
from __future__ import annotations

from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.common import AudioInteractionOut, MessageOut, SourceOut


class ChatQueryIn(BaseModel):
    """Payload de consulta de texto (`POST /api/chat/query`)."""

    conversation_id: int
    # La consulta debe tener al menos un carácter.
    message: str = Field(min_length=1)


class ChatRegenerateIn(BaseModel):
    """Solicitud de regeneración de la última respuesta (`POST /api/chat/regenerate`)."""

    conversation_id: int


class ChatRegenerateOut(BaseModel):
    """Respuesta tras regenerar: reemplaza in-place el último mensaje del asistente."""

    response: str
    sources: List[SourceOut] = []
    audit_id: UUID
    conversation_id: int
    assistant_message: MessageOut


class ChatQueryOut(BaseModel):
    """Respuesta de una consulta de texto con mensajes de usuario y asistente."""

    response: str
    sources: List[SourceOut] = []
    audit_id: UUID
    conversation_id: int
    user_message: MessageOut
    assistant_message: MessageOut


class ChatVoiceOut(BaseModel):
    """Respuesta de una consulta de voz (`POST /api/chat/voice`).

    Incluye la transcripción STT, el audio TTS inline (`audio_base64`) para
    reproducirlo sin un segundo request y, opcionalmente, los metadatos de la
    interacción persistida. La persistencia de audio (`audio_interaction`) es
    asíncrona tras la respuesta; el endpoint `GET /api/chat/audio/{id}` sigue
    disponible cuando la fila ya existe.
    """

    response: str
    sources: List[SourceOut] = []
    transcription: str
    audio_interaction: Optional[AudioInteractionOut] = None
    # Bytes del audio TTS en base64 y su MIME (p. ej. audio/mpeg). Vacío si TTS
    # falló o está deshabilitado.
    audio_base64: Optional[str] = None
    audio_content_type: Optional[str] = None
    audit_id: UUID
    conversation_id: int
    user_message: MessageOut
    assistant_message: MessageOut
