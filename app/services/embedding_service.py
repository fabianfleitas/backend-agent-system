"""Servicio de embeddings: genera vectores para chunks de documentos y consultas.

Se apoya en `EmbeddingsClient` (por defecto `OpenAIEmbeddingsClient`, modelo y
dimensión configurables por settings). Responsabilidades:
- `embed_chunks`: filtra chunks vacíos o que exceden el límite de tokens,
  los envía en lotes (`embedding_batch_size`) al proveedor y devuelve
  `EmbeddedChunk`s con su vector y metadatos.
- `embed_query`: embebe una consulta individual para el retrieval RAG.

Invariantes:
- Nunca propaga excepciones del proveedor: devuelve resultados con `ok=False`
  y `error` para permitir degradación controlada en indexación/chat.
- Un chunk que excede `embedding_max_tokens_per_chunk` se omite (con warning)
  para no exceder el límite del modelo de embeddings.
- Si no hay chunks elegibles no se llama al proveedor (retorno temprano ok).
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from app.core.config import settings
from app.integrations.embeddings_client import (
    EmbeddingsClient,
    OpenAIEmbeddingsClient,
)
from app.services.chunking_service import Chunk

logger = logging.getLogger(__name__)

# Caché LRU por proceso de vectores de consulta. Solo guarda hash de la clave y
# el vector (nunca el texto crudo). Compartida entre requests aunque cada uno
# cree su propio EmbeddingService.
_query_cache: "OrderedDict[str, Tuple[float, Tuple[float, ...]]]" = OrderedDict()
_query_cache_lock = threading.Lock()


def clear_query_embedding_cache() -> None:
    """Limpia la caché de embeddings de consulta (tests/administración)."""
    with _query_cache_lock:
        _query_cache.clear()


def _normalize_query(text: str) -> str:
    return " ".join(text.split()).lower()


def _query_cache_key(model: str, dimensions: int, text: str) -> str:
    payload = f"{model}\x00{dimensions}\x00{_normalize_query(text)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _get_cached_query(key: str) -> Optional[List[float]]:
    if not bool(getattr(settings, "embedding_query_cache_enabled", False)):
        return None
    ttl = float(getattr(settings, "embedding_query_cache_ttl_seconds", 0.0) or 0.0)
    if ttl <= 0:
        return None
    now = time.time()
    with _query_cache_lock:
        entry = _query_cache.get(key)
        if entry is None:
            return None
        cached_at, vector = entry
        if now - cached_at > ttl:
            _query_cache.pop(key, None)
            return None
        _query_cache.move_to_end(key)
        return list(vector)


def _store_cached_query(key: str, vector: List[float]) -> None:
    if not bool(getattr(settings, "embedding_query_cache_enabled", False)):
        return
    ttl = float(getattr(settings, "embedding_query_cache_ttl_seconds", 0.0) or 0.0)
    max_entries = int(getattr(settings, "embedding_query_cache_max_entries", 0) or 0)
    if ttl <= 0 or max_entries <= 0 or not vector:
        return
    with _query_cache_lock:
        _query_cache[key] = (time.time(), tuple(float(v) for v in vector))
        _query_cache.move_to_end(key)
        while len(_query_cache) > max_entries:
            _query_cache.popitem(last=False)


@dataclass
class EmbeddedChunk:
    """Chunk ya vectorizado: conserva metadatos de origen y el vector generado."""

    chunk_index: int
    page_number: int
    text: str
    char_count: int
    token_count: int
    embedding: List[float]
    embedding_model: str


@dataclass
class QueryEmbeddingResult:
    """Resultado de embeber una consulta de búsqueda (vector o error controlado)."""

    embedding: Optional[List[float]] = None
    dimensions: int = 0
    model: str = ""
    ok: bool = True
    error: Optional[str] = None
    # True si el vector vino de la caché LRU de consultas.
    cache_hit: bool = False


@dataclass
class EmbeddingResult:
    """Resultado agregado de embeber un documento: vectores, tokens y estado."""

    embedded_chunks: List[EmbeddedChunk] = field(default_factory=list)
    total: int = 0
    total_tokens: int = 0
    dimensions: int = 0
    model: str = ""
    elapsed_ms: float = 0.0
    ok: bool = True
    error: Optional[str] = None


class EmbeddingService:
    """Orquesta el cliente de embeddings con loteo y manejo de errores tolerante."""

    def __init__(
        self,
        client: Optional[EmbeddingsClient] = None,
        model: Optional[str] = None,
        batch_size: Optional[int] = None,
        max_tokens_per_chunk: Optional[int] = None,
    ) -> None:
        """Inicializa el servicio con cliente/modelo/lote desde settings si no se inyectan."""
        self.client = client or OpenAIEmbeddingsClient(
            api_key=settings.openai_api_key or "",
            dimensions=settings.embedding_dimensions,
            timeout=settings.embedding_request_timeout,
            max_retries=settings.embedding_max_retries,
        )
        self.model = model or settings.embedding_model
        self.batch_size = batch_size or settings.embedding_batch_size
        self.max_tokens_per_chunk = max_tokens_per_chunk or settings.embedding_max_tokens_per_chunk
        self.dimensions = settings.embedding_dimensions

    def embed_chunks(self, chunks: List[Chunk]) -> EmbeddingResult:
        """Embebe una lista de chunks en lotes y devuelve el resultado agregado.

        Flujo:
        1. Separa chunks "elegibles" (texto no vacío y `token_count` dentro del
           límite) de los que exceden el máximo (se descartan con warning).
        2. Si no hay elegibles, retorna resultado vacío ok sin llamar al proveedor.
        3. Recorre los elegibles en bloques de `self.batch_size` y llama una vez
           por lote a `client.embed(textos, modelo)`; acumula tokens y arma
           `EmbeddedChunk` emparejando por orden (`zip`).
        4. Ante cualquier excepción devuelve `ok=False` con `error` y lista vacía.

        Efectos secundarios: llamadas HTTP al proveedor de embeddings y logging.
        """
        result = EmbeddingResult(model=self.model)
        eligible = [
            c
            for c in chunks
            if c.text.strip() and c.token_count <= self.max_tokens_per_chunk
        ]
        skipped = [
            c
            for c in chunks
            if c.text.strip() and c.token_count > self.max_tokens_per_chunk
        ]
        for chunk in skipped:
            logger.warning(
                "Skipping chunk over token limit chunk_index=%s token_count=%s max_tokens=%s",
                chunk.chunk_index,
                chunk.token_count,
                self.max_tokens_per_chunk,
            )
        if not eligible:
            logger.info("Embedding skipped: no eligible chunks model=%s", self.model)
            return result

        start = time.perf_counter()
        try:
            embedded: List[EmbeddedChunk] = []
            total_tokens = 0
            # Loteo secuencial: el orden de `vectors` coincide con el del batch,
            # por eso se empareja con zip con seguridad.
            for offset in range(0, len(eligible), self.batch_size):
                batch = eligible[offset : offset + self.batch_size]
                vectors = self.client.embed([c.text for c in batch], self.model)
                for chunk, vector in zip(batch, vectors):
                    embedded.append(
                        EmbeddedChunk(
                            chunk_index=chunk.chunk_index,
                            page_number=chunk.page_number,
                            text=chunk.text,
                            char_count=chunk.char_count,
                            token_count=chunk.token_count,
                            embedding=vector,
                            embedding_model=self.model,
                        )
                    )
                    total_tokens += chunk.token_count
            result.embedded_chunks = embedded
            result.total = len(embedded)
            result.total_tokens = total_tokens
            result.dimensions = self.dimensions
        except Exception as exc:
            # Falla abierta a nivel servicio: el caller decide (p. ej. marcar FAILED).
            result.ok = False
            result.error = str(exc)
            result.embedded_chunks = []
            result.total = 0
            result.total_tokens = 0
            logger.error(
                "Embedding failed model=%s error=%s",
                self.model,
                exc,
            )
            return result

        result.elapsed_ms = (time.perf_counter() - start) * 1000.0
        batches = (len(eligible) + self.batch_size - 1) // self.batch_size
        logger.info(
            "Embedding ok model=%s total=%s total_tokens=%s dimensions=%s batches=%s elapsed_ms=%.1f",
            self.model,
            result.total,
            result.total_tokens,
            result.dimensions,
            batches,
            result.elapsed_ms,
        )
        return result

    def embed_query(self, text: str) -> QueryEmbeddingResult:
        """Embebe una consulta individual para el retrieval RAG.

        Texto vacío devuelve `ok=False` con error `"empty query"` sin llamar al
        proveedor. Los errores del cliente se capturan y se devuelven como
        `ok=False` + `error`, manteniendo `embedding=None`. Llamada HTTP externa.
        """
        result = QueryEmbeddingResult(model=self.model)
        if not text.strip():
            result.ok = False
            result.error = "empty query"
            return result
        cache_key = (
            _query_cache_key(self.model, self.dimensions, text)
            if bool(getattr(settings, "embedding_query_cache_enabled", False))
            else None
        )
        if cache_key:
            cached = _get_cached_query(cache_key)
            if cached is not None:
                result.embedding = cached
                result.dimensions = self.dimensions
                result.cache_hit = True
                return result
        try:
            vectors = self.client.embed([text], self.model)
            result.embedding = list(vectors[0])
            result.dimensions = self.dimensions
            if cache_key and result.embedding:
                _store_cached_query(cache_key, result.embedding)
        except Exception as exc:
            result.ok = False
            result.error = str(exc)
            logger.error(
                "Query embedding failed model=%s text_len=%s error=%s",
                self.model,
                len(text),
                exc,
            )
        return result
