"""Repositorio de trazabilidad RAG mensaje-documento (tabla `message_documents`).

Vincula cada mensaje asistido con los fragmentos/documentos usados como
fuente durante la recuperación, permitiendo citar fuentes y auditar qué
contexto alimentó la respuesta.

Reglas que no deben romperse:
- Las consultas se acotan por `mensaje_id`; el aislamiento institucional se
  garantiza porque los mensajes pertenecen a conversaciones de la institución.
- Los inserts se realizan en lotes configurables.
"""
from __future__ import annotations

from typing import Any, List, Optional

from app.core.config import settings
from app.core.supabase import get_supabase_client


class MessageDocumentsRepository:
    """Acceso a la tabla `message_documents` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def insert_message_documents(self, rows: List[dict]) -> List[dict]:
        """Inserta trazas de fuentes en lotes de `indexing_insert_batch_size`.

        Retorna todas las filas insertadas concatenadas.
        """
        inserted: List[dict] = []
        batch_size = settings.indexing_insert_batch_size
        for offset in range(0, len(rows), batch_size):
            # Partición en lotes para limitar el tamaño del request.
            batch = rows[offset : offset + batch_size]
            response = (
                self.client.table("message_documents")
                .insert(batch)
                .execute()
            )
            inserted.extend(response.data or [])
        return inserted

    def get_sources_by_message_ids(self, message_ids: List[int]) -> List[dict]:
        """Devuelve las filas de fuentes para una lista de mensajes.

        Si `message_ids` está vacío retorna `[]` sin consultar Supabase.
        """
        if not message_ids:
            return []
        response = (
            self.client.table("message_documents")
            .select("*")
            .in_("mensaje_id", message_ids)
            .execute()
        )
        return list(response.data or [])

    def get_document_titles(self, document_ids: List[int]) -> dict[int, Optional[str]]:
        """Resuelve títulos de documentos en un mapa `{document_id: titulo}`.

        Si `document_ids` está vacío retorna `{}`. Los ids inexistentes quedan
        fuera del mapa.
        """
        if not document_ids:
            return {}
        response = (
            self.client.table("documentos")
            .select("id, titulo")
            .in_("id", document_ids)
            .execute()
        )
        return {r.get("id"): r.get("titulo") for r in (response.data or [])}
