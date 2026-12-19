"""Repositorio de recuperación semántica (RPC `match_document_chunks`).

Invoca la función RPC de Supabase/pgvector que busca los chunks activos más
similares al embedding de la consulta, aplicando umbral de similitud y
aislamiento obligatorio por `institucion_id` (`p_institucion_id`).

Regla que no debe romperse:
- El embedding debe serializarse con `vector_to_pgstring` (literal pgvector).
- `institucion_id` es obligatorio para impedir recuperar contexto de otra
  institución (aislamiento RAG).
"""
from __future__ import annotations

from typing import Any, List, Optional

from app.core.supabase import get_supabase_client
from app.repositories.embeddings_repository import vector_to_pgstring


class RetrievalRepository:
    """Cliente de la RPC de búsqueda vectorial de chunks."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def match_chunks(
        self,
        query_embedding: List[float],
        match_count: int,
        similarity_threshold: float,
        institucion_id: int,
    ) -> List[dict]:
        """Recupera los `match_count` chunks más similares de la institución.

        Parámetros de la RPC: `query_embedding` (literal pgvector),
        `match_count`, `similarity_threshold` y `p_institucion_id` para el
        filtro de aislamiento. Retorna la lista de chunks con su score de
        similitud (vacía si no hay coincidencias).
        """
        response = (
            self.client.rpc(
                "match_document_chunks",
                {
                    # pgvector espera el vector como texto "[x,y,...]".
                    "query_embedding": vector_to_pgstring(query_embedding),
                    "match_count": match_count,
                    "similarity_threshold": similarity_threshold,
                    # Filtro obligatorio de aislamiento institucional dentro de la RPC.
                    "p_institucion_id": institucion_id,
                },
            )
            .execute()
        )
        return list(response.data or [])
