"""Servicio de conversaciones e historial con aislamiento por usuario/institución.

Responsabilidades:
- Crear conversaciones para el usuario autenticado dentro de su institución.
- Recuperar conversaciones propias o institucionales (para staff admin).
- Ocultar conversaciones (soft-delete: `hidden=true`, nunca borrado físico).
- Devolver mensajes de una conversación enriquecidos con fuentes RAG
  (`_sources`) y feedback del usuario (`_rating`, `_feedback_comment`).

Invariantes:
- Aislamiento estricto: `get_owned_conversation` exige coincidencia de
  `external_auth_id` y (si se pasa) `institucion_id`; acceso cruzado equivale a
  "no existe" (`None`) para que la ruta devuelva 404.
- Crear conversación requiere membresía institucional (o ser platform admin);
  si falta, se lanza HTTPException 403.
- Ocultar conserva el registro físico y sus mensajes (el historial permanente
  no se borra).
- Los enriquecimientos de fuentes/feedback degradan a vacío si fallan: no deben
  impedir listar el historial.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Optional

from app.core.security import AuthContext
from fastapi import HTTPException
from app.repositories.conversations_repository import ConversationsRepository
from app.repositories.messages_repository import MessagesRepository
from app.repositories.message_documents_repository import MessageDocumentsRepository
from app.repositories.feedback_repository import FeedbackRepository
from app.repositories.users_repository import UsersRepository


class ConversationsService:
    """Orquesta conversaciones, mensajes, fuentes RAG y feedback asociado."""

    def __init__(
        self,
        conversations_repository: Optional[ConversationsRepository] = None,
        messages_repository: Optional[MessagesRepository] = None,
        users_repository: Optional[UsersRepository] = None,
        message_documents_repository: Optional[MessageDocumentsRepository] = None,
        feedback_repository: Optional[FeedbackRepository] = None,
    ) -> None:
        # Todos los repositorios son inyectables para pruebas.
        self.conversations_repository = conversations_repository or ConversationsRepository()
        self.messages_repository = messages_repository or MessagesRepository()
        self.users_repository = users_repository or UsersRepository()
        self.message_documents_repository = message_documents_repository or MessageDocumentsRepository()
        self.feedback_repository = feedback_repository or FeedbackRepository()

    def create_conversation(self, auth: AuthContext) -> dict:
        """Crea una conversación nueva para el usuario autenticado.

        Efectos secundarios: asegura la fila del usuario en `app_users` y crea la
        conversación en Supabase con título basado en la fecha UTC.

        Excepciones:
            HTTPException(403) si el usuario no tiene institución ni es platform
            admin (no puede crear conversaciones fuera de una institución).
        """
        self.users_repository.get_or_create_user(auth)
        if auth.institucion_id is None and not auth.is_platform_admin:
            raise HTTPException(status_code=403, detail="Institution membership required")
        title = f"Conversación {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}"
        return self.conversations_repository.create_conversation(
            auth.external_auth_id, title, auth.institucion_id
        )

    def get_owned_conversation(self, conversation_id: int, external_auth_id: str, institucion_id: int = None) -> Optional[dict]:
        """Devuelve la conversación solo si pertenece al usuario (y institución) dado.

        Retorna `None` si no existe, es de otro usuario o de otra institución
        (la ruta lo traduce a 404 para no filtrar existencia).
        """
        conversation = self.conversations_repository.get_conversation(conversation_id, institucion_id=institucion_id)
        if not conversation or conversation.get("external_auth_id") != external_auth_id:
            return None
        return conversation

    def get_institution_conversation(self, conversation_id: int, institucion_id: int) -> Optional[dict]:
        """Devuelve una conversación de la institución (acceso staff admin).

        El filtro por `institucion_id` garantiza aislamiento entre instituciones;
        retorna `None` si no existe o es de otra institución.
        """
        return self.conversations_repository.get_conversation(conversation_id, institucion_id=institucion_id)

    def list_conversations(self, external_auth_id: str, include_hidden: bool, institucion_id: int) -> list[dict]:
        """Lista las conversaciones del usuario en su institución.

        `include_hidden=False` excluye las ocultas (soft-deleted).
        """
        return self.conversations_repository.list_conversations(external_auth_id, include_hidden, institucion_id)

    def list_institution_conversations(self, institucion_id: int, include_hidden: bool = False) -> list[dict]:
        """Lista todas las conversaciones de una institución (vista admin)."""
        return self.conversations_repository.list_by_institution(institucion_id, include_hidden)

    def hide_conversation(self, external_auth_id: str, conversation_id: int, institucion_id: int) -> Optional[dict]:
        """Oculta (soft-delete) una conversación del usuario en su institución.

        No borra registros físicamente; solo marca la conversación como oculta.
        Retorna la conversación actualizada o `None` si no es accesible.
        """
        return self.conversations_repository.hide_conversation(external_auth_id, conversation_id, institucion_id)

    def _enrich_messages(self, messages: list[dict]) -> list[dict]:
        """Adjunta `_sources`, `_rating` y `_feedback_comment` a una lista de mensajes.

        Hace las consultas batch por todos los `message_ids` recibidos. Los
        enriquecimientos degradan a vacío si fallan (no rompen el historial).
        """
        if not messages:
            return messages
        message_ids = [m.get("id") for m in messages if m.get("id")]
        if not message_ids:
            return messages

        # Fuentes RAG por mensaje (trazabilidad retrieval → respuesta).
        sources_by_msg: dict[int, list[dict]] = defaultdict(list)
        try:
            source_rows = self.message_documents_repository.get_sources_by_message_ids(message_ids)
            # Títulos de documentos en una sola consulta para evitar N+1.
            doc_ids = list({s.get("documento_id") for s in source_rows if s.get("documento_id")})
            titles = self.message_documents_repository.get_document_titles(doc_ids) if doc_ids else {}
            for s in source_rows:
                msg_id = s.get("mensaje_id")
                if msg_id is None:
                    continue
                sources_by_msg[msg_id].append(
                    {
                        "document_id": s.get("documento_id"),
                        "document": titles.get(s.get("documento_id")),
                        "page": s.get("page_number"),
                        "similarity_score": s.get("similarity_score", 0.0),
                    }
                )
        except Exception:
            # Trazabilidad opcional: un fallo no debe ocultar el historial.
            sources_by_msg = defaultdict(list)

        # Feedback (rating/comentario) por mensaje.
        feedback_by_msg: dict[int, dict] = {}
        try:
            fb_rows = self.feedback_repository.get_feedback_by_message_ids(message_ids)
            for f in fb_rows:
                if f.get("message_id") is not None:
                    feedback_by_msg[f["message_id"]] = {"rating": f.get("rating"), "comment": f.get("comment")}
        except Exception:
            feedback_by_msg = {}

        for m in messages:
            mid = m.get("id")
            m["_sources"] = sources_by_msg.get(mid, [])
            m["_rating"] = feedback_by_msg.get(mid, {}).get("rating")
            m["_feedback_comment"] = feedback_by_msg.get(mid, {}).get("comment")
        return messages

    def get_messages(self, conversation_id: int) -> list[dict]:
        """Devuelve los mensajes de una conversación con fuentes RAG y feedback.

        Para cada mensaje agrega:
        - `_sources`: lista de fuentes de documentos usadas (documento, título,
          página, similitud) desde `message_documents`.
        - `_rating` / `_feedback_comment`: feedback del usuario si existe.

        Los enriquecimientos consultan tablas adicionales; si fallan, se
        degradan a listas/vacío sin romper la devolución del historial.

        Retorna lista vacía si la conversación no tiene mensajes.
        """
        messages = self.messages_repository.get_conversation_messages(conversation_id)
        if not messages:
            return messages
        return self._enrich_messages(messages)

    def get_conversations_details(self, auth: AuthContext, conversation_ids: list[int]) -> list[dict]:
        """Detalle de varias conversaciones propias en lote (5 queries fijas).

        Filtra por propietario/institución (las ajenas se omiten) y enriquece
        todos los mensajes con fuentes RAG/feedback en una sola pasada batch.
        Retorna lista de `{"conversation": dict, "messages": list[dict]}` en el
        orden solicitado (solo conversaciones accesibles).
        """
        ids = [int(cid) for cid in conversation_ids if cid is not None]
        if not ids:
            return []
        owned = self.conversations_repository.get_conversations_by_ids(
            ids, auth.external_auth_id, auth.institucion_id
        )
        if not owned:
            return []
        owned_ids = [c["id"] for c in owned]
        grouped = self.messages_repository.get_messages_by_conversation_ids(owned_ids)
        all_messages = [m for cid in owned_ids for m in grouped.get(cid, [])]
        self._enrich_messages(all_messages)
        by_id = {c["id"]: c for c in owned}
        result: list[dict] = []
        for cid in ids:
            conv = by_id.get(cid)
            if conv is not None:
                result.append({"conversation": conv, "messages": grouped.get(cid, [])})
        return result

    def count_messages(self, conversation_id: int) -> int:
        """Cuenta los mensajes persistidos de una conversación."""
        return self.messages_repository.count_conversation_messages(conversation_id)

    def count_messages_by_conversation_ids(self, conversation_ids: list[int]) -> dict[int, int]:
        """Cuenta mensajes de varias conversaciones en una sola consulta."""
        return self.messages_repository.count_messages_by_conversation_ids(conversation_ids)
