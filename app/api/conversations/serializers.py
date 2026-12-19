"""Serializadores compartidos de conversaciones y mensajes.

No expone endpoints: convierte filas de conversaciones/mensajes (incluidas
fuentes RAG y feedback precargados) a los esquemas de respuesta de la API.
"""

from __future__ import annotations

from uuid import UUID

from app.schemas.common import ConversationSummaryOut, MessageOut, SourceOut


def summary_out(c: dict, message_count: int) -> ConversationSummaryOut:
    """Resumen de conversación con su última interacción y cantidad de mensajes."""
    return ConversationSummaryOut(
        id=c["id"],
        title=c["title"],
        last_interaction=c["last_interaction"] or c["fecha_creacion"],
        message_count=message_count,
    )


def message_out(m: dict) -> MessageOut:
    """Serializa un mensaje, sus fuentes RAG (`_sources`) y feedback (`_rating`).

    Los campos con prefijo `_` son datos adjuntados por el servicio, no columnas
    crudas de la tabla de mensajes.
    """
    sources = [
        SourceOut(
            document_id=s["document_id"],
            document=s.get("document") or ("#" + str(s["document_id"])),
            page=s.get("page") or 1,
            similarity_score=float(s.get("similarity_score") or 0.0),
        )
        for s in (m.get("_sources") or [])
        if s.get("document_id") is not None
    ]
    return MessageOut(
        id=m["id"],
        conversacion_id=m["conversacion_id"],
        rol_mensaje=m["rol_mensaje"],
        contenido_texto=m["contenido_texto"],
        proveedor_ia=m.get("proveedor_ia"),
        modelo_ia=m.get("modelo_ia"),
        temperatura=float(m["temperatura"]) if m.get("temperatura") is not None else None,
        tokens_input=m.get("tokens_input"),
        tokens_output=m.get("tokens_output"),
        tiempo_respuesta_ms=m.get("tiempo_respuesta_ms"),
        fecha_envio=m["fecha_envio"],
        audit_id=UUID(m["audit_id"]) if m.get("audit_id") else None,
        sources=sources,
        rating=m.get("_rating"),
        feedback_comment=m.get("_feedback_comment"),
    )
