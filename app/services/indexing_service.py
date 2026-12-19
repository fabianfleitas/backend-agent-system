"""Servicio de indexación documental: PDF -> texto -> chunks -> embeddings -> DB.

Orquesta el pipeline completo para una `documento_version`:
1. Marca la versión como `PROCESSING` y resuelve el texto (bytes inyectados,
   `texto_extraido` ya persistido, o descarga del PDF desde Supabase Storage).
2. Limpia/chunkifica páginas con `chunk_pages`.
3. Genera embeddings con `EmbeddingService` en lotes.
4. Persiste chunks y vectores en Supabase (`chunks_repository`,
   `embeddings_repository`) tras borrar los chunks previos de la versión.
5. Marca la versión `READY` con metadatos (`total_chunks`, `embedding_model`,
   `indexed_at`, `texto_extraido`) o `FAILED` con `error_message`.

Invariantes:
- Nunca lanza excepción al caller: cualquier fallo se traduce a estado `FAILED`
  en la versión y `IndexingResult.ok=False`.
- La reindexación es idempotente a nivel de chunks: se eliminan los chunks
  previos de la versión antes de insertar los nuevos.
- Los vectores se serializan con `vector_to_pgstring` para pgvector.
- Efectos secundarios: lecturas/descargas/escrituras en Storage y Supabase.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional

from app.core.config import settings
from app.integrations.pdf_extractor import extract_text_from_pdf
from app.repositories.chunks_repository import ChunksRepository
from app.repositories.documents_repository import DocumentsRepository
from app.repositories.embeddings_repository import EmbeddingsRepository, vector_to_pgstring
from app.repositories.storage_repository import StorageRepository
from app.services.chunking_service import PageText, chunk_pages
from app.services.embedding_service import EmbeddingResult, EmbeddingService

logger = logging.getLogger(__name__)


@dataclass
class IndexingResult:
    """Resultado de indexar una versión de documento (estado, métricas y error)."""

    version_id: int
    status: str
    total_chunks: int = 0
    total_tokens: int = 0
    embedding_model: str = ""
    elapsed_ms: float = 0.0
    ok: bool = False
    error: Optional[str] = None


class IndexingService:
    """Pipeline de indexación documental desacoplado de rutas HTTP."""

    def __init__(
        self,
        chunks_repository: Optional[ChunksRepository] = None,
        embeddings_repository: Optional[EmbeddingsRepository] = None,
        documents_repository: Optional[DocumentsRepository] = None,
        storage_repository: Optional[StorageRepository] = None,
        embedding_service: Optional[EmbeddingService] = None,
    ) -> None:
        """Inyecta repositorios y servicio de embeddings (con defaults reales)."""
        self.chunks_repository = chunks_repository or ChunksRepository()
        self.embeddings_repository = embeddings_repository or EmbeddingsRepository()
        self.documents_repository = documents_repository or DocumentsRepository()
        self.storage_repository = storage_repository or StorageRepository()
        self.embedding_service = embedding_service or EmbeddingService()

    def index_version(self, version_id: int, file_bytes: Optional[bytes] = None, institucion_id: Optional[int] = None) -> IndexingResult:
        """Indexa una versión documental y devuelve su `IndexingResult`.

        Parámetros:
        - `version_id`: id de `documento_versiones`.
        - `file_bytes`: PDF en memoria (si viene de una subida); si es None se usa
          `texto_extraido` de la versión o se descarga `ruta_archivo` de Storage.
        - `institucion_id`: filtro de aislamiento multi-institución para leer la
          versión (opcional; None = sin filtro, p. ej. reindex global).

        Flujo y efectos secundarios:
        - Verifica existencia de la versión (si no existe retorna FAILED sin DB).
        - Marca `PROCESSING` en DB; si falla extracción/chunking/embeddings o la
          persistencia, marca `FAILED` con el mensaje y retorna `ok=False`.
        - Persiste chunks+embeddings y actualiza la versión a `READY`.
        """
        start = time.perf_counter()
        # Se consulta con aislamiento institucional: si no coincide, no se toca.
        version = self.documents_repository.get_version_by_id(version_id, institucion_id=institucion_id)
        if not version:
            return IndexingResult(
                version_id=version_id,
                status="FAILED",
                ok=False,
                error="version not found",
            )
        self.documents_repository.update_version(version_id, institucion_id=institucion_id, status="PROCESSING", error_message=None)

        try:
            pages, texto_extraido = self._resolve_text(version, file_bytes)
            if not pages:
                return self._finish_failed(
                    version_id, "extraction produced no pages", start
                )
            chunk_result = chunk_pages(pages)
            if not chunk_result.ok or chunk_result.total_chunks == 0:
                return self._finish_failed(
                    version_id, chunk_result.error or "chunking produced no chunks", start
                )
            logger.info(
                "Indexing chunked version_id=%s total_chunks=%s total_tokens=%s",
                version_id,
                chunk_result.total_chunks,
                chunk_result.total_tokens,
            )

            embedding_result = self.embedding_service.embed_chunks(chunk_result.chunks)
            if not embedding_result.ok or embedding_result.total == 0:
                return self._finish_failed(
                    version_id, embedding_result.error or "embedding produced no vectors", start
                )

            self._persist(version_id, embedding_result)
        except Exception as exc:
            # Cualquier error de extracción/descarga/persistencia deja la versión
            # en FAILED para que el dashboard y el reindex puedan reintentar.
            logger.error("Indexing persist failed version_id=%s error=%s", version_id, exc)
            return self._finish_failed(version_id, str(exc), start)

        update_fields: dict = {
            "status": "READY",
            "total_chunks": embedding_result.total,
            "embedding_model": embedding_result.model,
            "indexed_at": datetime.now(timezone.utc).isoformat(),
        }
        # Solo se sobrescribe texto_extraido si en esta corrida se extrajo de PDF;
        # si se reutilizó texto existente se conserva el valor previo.
        if texto_extraido is not None:
            update_fields["texto_extraido"] = texto_extraido
        self.documents_repository.update_version(version_id, **update_fields)
        elapsed = (time.perf_counter() - start) * 1000.0
        logger.info(
            "Indexing done version_id=%s status=READY total_chunks=%s total_tokens=%s model=%s elapsed_ms=%.1f",
            version_id,
            embedding_result.total,
            embedding_result.total_tokens,
            embedding_result.model,
            elapsed,
        )
        return IndexingResult(
            version_id=version_id,
            status="READY",
            total_chunks=embedding_result.total,
            total_tokens=embedding_result.total_tokens,
            embedding_model=embedding_result.model,
            elapsed_ms=elapsed,
            ok=True,
        )

    def _resolve_text(
        self, version: dict, file_bytes: Optional[bytes]
    ) -> tuple[list[PageText], Optional[str]]:
        """Obtiene las páginas de texto de la versión y el texto extraído (si aplica).

        Prioridad:
        1. `file_bytes` pasados explícitamente (extrae con `extract_text_from_pdf`).
        2. `version["texto_extraido"]` ya persistido (una sola página sintética 0).
        3. Descarga el PDF desde Storage vía `ruta_archivo` y extrae.

        Lanza `RuntimeError` si la extracción falla o no hay fuente de texto.
        Retorna `(pages, texto_extraido)`; `texto_extraido` es None cuando se
        reutilizó el texto existente.
        """
        if file_bytes is not None:
            extraction = extract_text_from_pdf(file_bytes)
            if not extraction.ok:
                raise RuntimeError(extraction.error or "pdf extraction failed")
            pages = [
                PageText(page.page_number, page.text) for page in extraction.pages
            ]
            texto_extraido = "\n\n".join(page.text for page in extraction.pages)
            return pages, texto_extraido

        existing_text = version.get("texto_extraido")
        if existing_text:
            # Reindexación sin re-extraer: todo el texto como página 0 (señala
            # que no hay paginación real disponible).
            return [PageText(0, existing_text)], None

        if version.get("ruta_archivo"):
            # Descarga desde Supabase Storage: efecto secundario de red.
            file_bytes = self.storage_repository.download_document(version["ruta_archivo"])
            extraction = extract_text_from_pdf(file_bytes)
            if not extraction.ok:
                raise RuntimeError(extraction.error or "pdf extraction failed")
            pages = [
                PageText(page.page_number, page.text) for page in extraction.pages
            ]
            texto_extraido = "\n\n".join(page.text for page in extraction.pages)
            return pages, texto_extraido

        raise RuntimeError("no file and no extracted text available for version")

    def _persist(self, version_id: int, embedding_result: EmbeddingResult) -> None:
        """Persiste chunks y embeddings de la versión en Supabase.

        Borra primero los chunks existentes de la versión (idempotencia en
        reindexación), inserta los nuevos y mapea `chunk_index -> id` generado
        para asociar cada embedding a su `chunk_id`. Efectos secundarios en DB.
        """
        self.chunks_repository.delete_by_version(version_id)
        chunk_rows = [
            {
                "documento_version_id": version_id,
                "chunk_index": chunk.chunk_index,
                "page_number": chunk.page_number,
                "chunk_text": chunk.text,
                "token_count": chunk.token_count,
            }
            for chunk in embedding_result.embedded_chunks
        ]
        inserted_chunks = self.chunks_repository.insert_chunks(version_id, chunk_rows)
        id_by_index: dict[int, int] = {}
        for row in inserted_chunks:
            id_by_index[int(row["chunk_index"])] = int(row["id"])
        embedding_rows = [
            {
                "chunk_id": id_by_index[chunk.chunk_index],
                "embedding": vector_to_pgstring(chunk.embedding),
                "embedding_model": chunk.embedding_model,
            }
            for chunk in embedding_result.embedded_chunks
        ]
        self.embeddings_repository.insert_embeddings(embedding_rows)

    def _finish_failed(self, version_id: int, error: str, start: float) -> IndexingResult:
        """Marca la versión como FAILED en DB, loguea el motivo y retorna el resultado."""
        self.documents_repository.update_version(version_id, status="FAILED", error_message=error)
        elapsed = (time.perf_counter() - start) * 1000.0
        logger.warning(
            "Indexing failed version_id=%s error=%s elapsed_ms=%.1f",
            version_id,
            error,
            elapsed,
        )
        return IndexingResult(
            version_id=version_id,
            status="FAILED",
            elapsed_ms=elapsed,
            ok=False,
            error=error,
        )
