"""Repositorio de embeddings documentales (tabla `document_embeddings`).

Inserta vectores asociados a chunks/versiones en lotes y provee el helper
`vector_to_pgstring` para serializar embeddings como literal de vector de
PostgreSQL/pgvector, requerido por los parámetros RPC.

Reglas que no deben romperse:
- El formato del literal vectorial (`[x,y,...]`) debe coincidir con lo que
  espera la función `match_document_chunks` (pgvector).
- Los inserts se particionan según `indexing_insert_batch_size`.
"""
from __future__ import annotations

from typing import Any, List, Optional

from app.core.config import settings
from app.core.supabase import get_supabase_client


def vector_to_pgstring(vector: List[float]) -> str:
    """Convierte una lista de floats en un literal vectorial de pgvector.

    Formatea cada componente con 8 decimales y devuelve `[v1,v2,...]`.
    Se usa para pasar embeddings a funciones RPC de Supabase.
    """
    formatted = ",".join(f"{x:.8f}" for x in vector)
    return f"[{formatted}]"


class EmbeddingsRepository:
    """Acceso a la tabla `document_embeddings` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def insert_embeddings(self, rows: List[dict]) -> List[dict]:
        """Inserta embeddings en lotes de `indexing_insert_batch_size`.

        Cada fila debe traer las columnas requeridas por el esquema. Retorna
        todas las filas insertadas concatenadas.
        """
        inserted: List[dict] = []
        batch_size = settings.indexing_insert_batch_size
        for offset in range(0, len(rows), batch_size):
            # Partición en lotes para no exceder límites del payload.
            batch = rows[offset : offset + batch_size]
            response = (
                self.client.table("document_embeddings")
                .insert(batch)
                .execute()
            )
            inserted.extend(response.data or [])
        return inserted
