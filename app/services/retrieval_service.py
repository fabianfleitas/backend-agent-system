"""Servicio de recuperación RAG (retrieval) aislado por institución.

Responsabilidades:
- Convertir la consulta del usuario en embedding (`EmbeddingService`).
- Resolver parámetros de recuperación (`retrieval_match_count`,
  `retrieval_similarity_threshold`) con precedencia institución > global > .env
  mediante `ConfigService`.
- Buscar chunks similares en Supabase vía RPC (`RetrievalRepository.match_chunks`)
  filtrando SIEMPRE por `institucion_id`, y aplicar un filtro cliente extra por
  umbral de similitud.

Invariantes:
- Aislamiento multi-institución: sin `institucion_id` la recuperación falla
  cerrada (`ok=False`, `error='institution_id required...'`) y no consulta la DB.
- Cualquier fallo (embedding, RPC) se devuelve como `RetrievalResult` con
  `ok=False` y `error`; no se lanzan excepciones al llamador para permitir que
  el pipeline de chat aplique fallback/guard.
- Los resultados se ordenan por similitud descendente y exponen trazabilidad
  (`chunk_id`, `document_id`, `document_version_id`, título y página).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import List, Optional

from app.core.config import settings
from app.repositories.retrieval_repository import RetrievalRepository
from app.services.config_service import ConfigService
from app.services.embedding_service import EmbeddingService

logger = logging.getLogger(__name__)


@dataclass
class RetrievedChunk:
    """Fragmento de documento recuperado con metadatos de trazabilidad."""
    chunk_id: int
    document_id: int
    document_version_id: int
    document_title: str
    page_number: int
    chunk_text: str
    similarity: float


@dataclass
class RetrievalResult:
    """Resultado de retrieval (chunks, métricas y estado de éxito/error)."""
    chunks: List[RetrievedChunk] = field(default_factory=list)
    total: int = 0
    elapsed_ms: float = 0.0
    ok: bool = True
    error: Optional[str] = None
    timings_ms: dict[str, float] = field(default_factory=dict)


class RetrievalService:
    """Recupera contexto institucional relevante para una consulta."""

    def __init__(
        self,
        embedding_service: Optional[EmbeddingService] = None,
        retrieval_repository: Optional[RetrievalRepository] = None,
        match_count: Optional[int] = None,
        similarity_threshold: Optional[float] = None,
        config_service: Optional[Any] = None,
    ) -> None:
        # Dependencias y overrides inyectables para pruebas. Si match_count o
        # similarity_threshold son None se resuelven dinámicamente por institución.
        self.embedding_service = embedding_service or EmbeddingService()
        self.retrieval_repository = retrieval_repository or RetrievalRepository()
        self.match_count = match_count
        self.similarity_threshold = similarity_threshold
        self.config_service = config_service or ConfigService()

    def _resolve_params(self, institucion_id: Optional[int]) -> tuple[int, float]:
        """Resuelve `match_count` y `similarity_threshold` para la institución.

        Los overrides del constructor tienen prioridad; si no, se consulta
        `ConfigService` (precedencia institucional > global > `.env`).
        Retorna la tupla `(match_count, similarity_threshold)`.
        """
        mc = self.match_count
        st = self.similarity_threshold
        if mc is None:
            mc = self.config_service.get_int("retrieval_match_count", institucion_id, settings.retrieval_match_count)
        if st is None:
            st = self.config_service.get_float("retrieval_similarity_threshold", institucion_id, settings.retrieval_similarity_threshold)
        return mc, st

    def retrieve(self, query: str, institucion_id: Optional[int] = None) -> RetrievalResult:
        """Recupera chunks relevantes de la institución para la consulta.

        Flujo:
        1. Valida consulta no vacía.
        2. Genera embedding de la consulta.
        3. Exige `institucion_id` (aislamiento) y resuelve parámetros.
        4. Ejecuta la búsqueda vectorial en Supabase (RPC).
        5. Convierte filas a `RetrievedChunk`, filtra por umbral y ordena por
           similitud descendente.

        Parámetros:
            query: pregunta del usuario.
            institucion_id: institución sobre la que se aísla la búsqueda.

        Retorna:
            `RetrievalResult`; en errores devuelve `ok=False` con `error` (no
            lanza excepciones). No modifica datos.
        """
        start = time.perf_counter()
        result = RetrievalResult()
        timings: dict[str, float] = {
            "embed_query": 0.0,
            "embed_cache_hit": 0.0,
            "resolve_params": 0.0,
            "match_chunks": 0.0,
            "post_process": 0.0,
        }
        result.timings_ms = timings
        if not query.strip():
            result.ok = False
            result.error = "empty query"
            return result

        phase_started = time.perf_counter()
        embedding = self.embedding_service.embed_query(query)
        timings["embed_query"] = (time.perf_counter() - phase_started) * 1000.0
        timings["embed_cache_hit"] = 1.0 if bool(getattr(embedding, "cache_hit", False)) else 0.0
        if not embedding.ok or not embedding.embedding:
            # Falla de embeddings: se corta la recuperación y el pipeline decidirá
            # el fallback (sin contexto no se puede responder con fidelidad).
            result.ok = False
            result.error = embedding.error or "query embedding failed"
            result.elapsed_ms = (time.perf_counter() - start) * 1000.0
            logger.warning(
                "Retrieval skipped query_len=%s reason=%s elapsed_ms=%.1f",
                len(query),
                result.error,
                result.elapsed_ms,
            )
            return result

        try:
            if institucion_id is None:
                # Falla cerrada: nunca buscar sin filtro de institución.
                result.ok = False
                result.error = "institution_id required for retrieval isolation"
                result.elapsed_ms = (time.perf_counter() - start) * 1000.0
                return result
            phase_started = time.perf_counter()
            match_count, similarity_threshold = self._resolve_params(institucion_id)
            timings["resolve_params"] = (time.perf_counter() - phase_started) * 1000.0
            # Se guardan los valores efectivos para que el filtro cliente use el
            # mismo umbral aplicado en la consulta.
            self.match_count = match_count
            self.similarity_threshold = similarity_threshold
            phase_started = time.perf_counter()
            rows = self.retrieval_repository.match_chunks(
                query_embedding=embedding.embedding,
                match_count=match_count,
                similarity_threshold=similarity_threshold,
                institucion_id=institucion_id,
            )
            timings["match_chunks"] = (time.perf_counter() - phase_started) * 1000.0
        except Exception as exc:
            # Degradación graceful: la RPC puede fallar por Supabase no disponible.
            result.ok = False
            result.error = str(exc)
            result.elapsed_ms = (time.perf_counter() - start) * 1000.0
            logger.error(
                "Retrieval RPC failed model=%s error=%s elapsed_ms=%.1f",
                embedding.model,
                exc,
                result.elapsed_ms,
            )
            return result

        phase_started = time.perf_counter()
        chunks = [self._to_chunk(row) for row in rows]
        # Doble filtro por umbral (defensivo ante diferencias de precisión en RPC).
        chunks = self._apply_client_filter(chunks)
        chunks.sort(key=lambda c: c.similarity, reverse=True)
        timings["post_process"] = (time.perf_counter() - phase_started) * 1000.0
        result.chunks = chunks
        result.total = len(chunks)
        result.elapsed_ms = (time.perf_counter() - start) * 1000.0
        logger.info(
            "Retrieval done model=%s total=%s top_similarity=%s threshold=%.3f "
            "embed_cache_hit=%s elapsed_ms=%.1f",
            embedding.model,
            result.total,
            f"{chunks[0].similarity:.4f}" if chunks else "n/a",
            self.similarity_threshold,
            bool(getattr(embedding, "cache_hit", False)),
            result.elapsed_ms,
        )
        return result

    def _to_chunk(self, row: dict) -> RetrievedChunk:
        """Convierte una fila de la RPC a `RetrievedChunk` con casting defensivo."""
        return RetrievedChunk(
            chunk_id=int(row["chunk_id"]),
            document_id=int(row["document_id"]),
            document_version_id=int(row["document_version_id"]),
            document_title=row.get("document_title") or "",
            page_number=int(row["page_number"] or 0),
            chunk_text=row.get("chunk_text") or "",
            similarity=float(row.get("similarity") or 0.0),
        )

    def _apply_client_filter(self, chunks: List[RetrievedChunk]) -> List[RetrievedChunk]:
        """Filtra chunks que no alcanzan el umbral de similitud vigente."""
        return [c for c in chunks if c.similarity >= self.similarity_threshold]
