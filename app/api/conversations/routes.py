"""Rutas de historial de conversaciones del estudiante (prefijo `/api/conversations`).

Todas requieren JWT válido (`get_auth_context`, cualquier miembro institucional
activo). Cada conversación queda aislada por `external_auth_id` e
`institucion_id`: el acceso ajeno responde 404 (no se revela su existencia).
Ocultar una conversación es soft-delete (no borra registros físicamente) y se
audita.
"""

from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.conversations.serializers import message_out, summary_out
from app.core.security import AuthContext, get_auth_context
from app.schemas.common import (
    ConversationBatchIn,
    ConversationDetailOut,
    ConversationSummaryOut,
    MessageOut,
    PaginatedResponse,
    PaginationMeta,
)
from app.services.audit_service import record_action
from app.services.conversations_service import ConversationsService

router = APIRouter()


def _get_service() -> ConversationsService:
    return ConversationsService()


def _check_ownership(
    service: ConversationsService,
    conversation_id: int,
    auth: AuthContext,
) -> dict:
    """Verifica pertenencia usuario+institución; si no, responde 404.

    Se usa 404 (y no 403) para no filtrar la existencia de conversaciones ajenas.
    """
    conv = service.get_owned_conversation(conversation_id, auth.external_auth_id, auth.institucion_id)
    if not conv:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    return conv


@router.get("/", response_model=PaginatedResponse[ConversationSummaryOut])
def list_conversations(
    include_hidden: bool = Query(default=False),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_auth_context),
) -> PaginatedResponse[ConversationSummaryOut]:
    """Lista las conversaciones del usuario autenticado en su institución.

    Guard: estudiante/usuario autenticado (`get_auth_context`).
    Query: `include_hidden` (default false), `limit` (1-100), `offset`.
    Devuelve resumen con conteo de mensajes y paginación.
    """
    service = _get_service()
    conversations = service.list_conversations(auth.external_auth_id, include_hidden=include_hidden, institucion_id=auth.institucion_id)
    total = len(conversations)
    page = conversations[offset : offset + limit]
    batch_counter = getattr(service, "count_messages_by_conversation_ids", None)
    counts = batch_counter([c["id"] for c in page]) if batch_counter is not None else None
    return PaginatedResponse[ConversationSummaryOut](
        items=[
            summary_out(
                c,
                counts.get(c["id"], 0) if counts is not None else service.count_messages(c["id"]),
            )
            for c in page
        ],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.post("/", response_model=ConversationDetailOut, status_code=status.HTTP_201_CREATED)
def create_conversation(
    auth: AuthContext = Depends(get_auth_context),
) -> ConversationDetailOut:
    """Crea una conversación vacía para el usuario autenticado.

    Guard: usuario autenticado. Devuelve 201 con el detalle sin mensajes.
    Efecto secundario: auditoría `CONVERSATION_CREATE`.
    """
    conv = _get_service().create_conversation(auth)
    record_action(
        "CONVERSATION_CREATE",
        auth,
        entidad="conversacion",
        entidad_id=conv.get("id"),
        despues={"titulo": conv.get("title")},
    )
    return ConversationDetailOut(id=conv["id"], title=conv["title"], messages=[])


@router.post("/details", response_model=List[ConversationDetailOut])
def get_conversations_details_batch(
    payload: ConversationBatchIn,
    auth: AuthContext = Depends(get_auth_context),
) -> List[ConversationDetailOut]:
    """Devuelve el detalle de varias conversaciones propias en una sola carga.

    Reemplaza el N+1 del historial (1 GET por conversación): resuelve
    conversaciones + mensajes + fuentes + feedback en ~5 queries en total.
    Las conversaciones ajenas o inexistentes se omiten (mismo criterio de
    aislamiento que el endpoint individual); el orden de salida sigue al de
    `conversation_ids`.
    """
    service = _get_service()
    items = service.get_conversations_details(auth, payload.conversation_ids)
    return [
        ConversationDetailOut(
            id=item["conversation"]["id"],
            title=item["conversation"]["title"],
            messages=[message_out(m) for m in item["messages"]],
        )
        for item in items
    ]


@router.get("/{conversation_id}", response_model=ConversationDetailOut)
def get_conversation(
    conversation_id: int,
    auth: AuthContext = Depends(get_auth_context),
) -> ConversationDetailOut:
    """Devuelve el detalle de una conversación con sus mensajes serializados.

    Guard: usuario autenticado y dueño de la conversación; 404 si no existe o es
    de otro usuario/institución.
    """
    service = _get_service()
    conv = _check_ownership(service, conversation_id, auth)
    messages = service.get_messages(conversation_id)
    return ConversationDetailOut(
        id=conv["id"],
        title=conv["title"],
        messages=[message_out(m) for m in messages],
    )


@router.delete("/{conversation_id}", response_model=ConversationSummaryOut)
def hide_conversation(
    conversation_id: int,
    auth: AuthContext = Depends(get_auth_context),
) -> ConversationSummaryOut:
    """Oculta (soft) una conversación del usuario; no la elimina físicamente.

    Guard: usuario autenticado y dueño; 404 si no existe o es ajena.
    Efecto secundario: auditoría `CONVERSATION_HIDE` con estado antes/después.
    """
    service = _get_service()
    conv = service.hide_conversation(auth.external_auth_id, conversation_id, auth.institucion_id)
    if not conv:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    record_action(
        "CONVERSATION_HIDE",
        auth,
        entidad="conversacion",
        entidad_id=conversation_id,
        antes={"hidden": False},
        despues={"hidden": True},
        detalle=f"conversacion_id={conversation_id}",
    )
    return summary_out(conv, service.count_messages(conv["id"]))


@router.get("/{conversation_id}/messages", response_model=List[MessageOut])
def get_conversation_messages(
    conversation_id: int,
    auth: AuthContext = Depends(get_auth_context),
) -> List[MessageOut]:
    """Lista los mensajes de una conversación con sus fuentes RAG y feedback.

    Guard: usuario autenticado y dueño; 404 si la conversación no existe o es
    ajena (aislamiento por usuario e institución).
    """
    service = _get_service()
    _check_ownership(service, conversation_id, auth)
    messages = service.get_messages(conversation_id)
    return [message_out(m) for m in messages]
