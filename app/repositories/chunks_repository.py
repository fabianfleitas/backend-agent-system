"""Repositorio de chunks documentales (tabla `document_chunks`).

Almacena los fragmentos de texto indexados por versión de documento
(`documento_version_id`), ordenados por `chunk_index`. Los chunks se insertan
en lotes configurables para no superar límites del payload de Supabase.

Reglas que no deben romperse:
- Toda operación se acota por `documento_version_id`; la pertenencia
  institucional se valida en capas superiores a partir de la versión/documento.
- La reindexación borra los chunks previos de la versión antes de recrearlos.
"""
from __future__ import annotations

from typing import Any, List, Optional

from app.core.config import settings
from app.core.supabase import get_supabase_client


class ChunksRepository:
    """Acceso a la tabla `document_chunks` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def insert_chunks(self, version_id: int, rows: List[dict]) -> List[dict]:
        """Inserta los chunks de una versión en lotes de `indexing_insert_batch_size`.

        `version_id` se recibe para trazabilidad de la llamada; cada fila del
        payload ya debe contener su `documento_version_id`. Retorna todas las
        filas insertadas concatenadas.
        """
        inserted: List[dict] = []
        batch_size = settings.indexing_insert_batch_size
        for offset in range(0, len(rows), batch_size):
            # Partición en lotes para evitar payloads demasiado grandes a PostgREST.
            batch = rows[offset : offset + batch_size]
            response = (
                self.client.table("document_chunks")
                .insert(batch)
                .execute()
            )
            inserted.extend(response.data or [])
        return inserted

    def delete_by_version(self, version_id: int) -> int:
        """Elimina los chunks de una versión (borrado real) y retorna la cantidad borrada.

        Usado durante reindexación para evitar duplicados.
        """
        response = (
            self.client.table("document_chunks")
            .delete()
            .eq("documento_version_id", version_id)
            .execute()
        )
        return len(response.data or [])

    def list_by_version(self, version_id: int) -> List[dict]:
        """Lista los chunks de una versión ordenados por `chunk_index`."""
        response = (
            self.client.table("document_chunks")
            .select("*")
            .eq("documento_version_id", version_id)
            .order("chunk_index")
            .execute()
        )
        return list(response.data or [])
