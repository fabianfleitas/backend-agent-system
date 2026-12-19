"""Servicio de chunking documental: divide páginas de PDF en chunks con solapamiento.

Pipeline (`chunk_pages`):
1. Limpia el texto de cada página (`clean_page_text`).
2. Deduplica páginas consecutivas idénticas (normalizadas) para evitar indexar
   encabezados/pies repetidos o páginas duplicadas por el extractor.
3. Une las páginas conservando offsets globales para mapear cada chunk a su
   página original.
4. Divide primero por estructura normativa (Artículo/Título/Capítulo/Sección)
   y luego recursivamente por separadores jerárquicos (`\\n\\n`, `\\n`, `. `,
   `, `, espacio) con tamaño `CHUNK_SIZE` y solapamiento `CHUNK_OVERLAP`.
5. Fusiona chunks demasiado cortos (`MIN_CHUNK_CHARS`) con el anterior.

Invariantes:
- `chunk_pages` nunca lanza: ante error retorna `ChunkingResult(ok=False, error=...)`.
- El solapamiento preserva continuidad semántica entre chunks vecinos para
  mejorar el recall del retrieval RAG.
- `page_number` se deriva del offset de inicio del chunk sobre el texto unido.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from app.services.text_cleaner import clean_page_text, normalize_for_dedup
from app.utils.tokens import count_tokens as _count_tokens

logger = logging.getLogger(__name__)

# Parámetros de partición: ~1200 caracteres por chunk con 200 de solapamiento
# (mantiene contexto entre chunks adyacentes sin inflar demasiado el prompt).
CHUNK_SIZE = 1200
CHUNK_OVERLAP = 200
# Chunks más cortos que esto se fusionan con el anterior para evitar ruido.
MIN_CHUNK_CHARS = 100
_PAGE_SEPARATOR = "\n\n"
# Separadores en orden de preferencia: párrafos, líneas, oraciones, cláusulas,
# palabras y, como último recurso, corte duro por caracteres ("").
_SEPARATORS = ["\n\n", "\n", ". ", ", ", " ", ""]
# Detecta inicios de unidades normativas para respetar su frontera al chunkear.
_STRUCTURAL_PATTERN = re.compile(r"(?im)^\s*(?:art[ií]culo|t[ií]tulo|cap[ií]tulo|secci[oó]n)\s+\S+")


@dataclass
class PageText:
    """Texto de una página del documento (número de página 1-based o 0 sintético)."""

    page_number: int
    text: str


@dataclass
class Chunk:
    """Fragmento indexable con metadatos de posición, tamaño y tokens."""

    chunk_index: int
    page_number: int
    text: str
    char_count: int
    token_count: int


@dataclass
class ChunkingResult:
    """Resultado del chunking: chunks, totales y estado de error controlado."""

    chunks: List[Chunk] = field(default_factory=list)
    total_chunks: int = 0
    total_tokens: int = 0
    total_chars: int = 0
    dropped_duplicate_pages: int = 0
    ok: bool = True
    error: Optional[str] = None


def chunk_pages(pages: List[PageText]) -> ChunkingResult:
    """Chunkifica una lista de páginas de texto y retorna `ChunkingResult`.

    Pasos: limpieza y deduplicación de páginas, unión con offsets, split
    estructural, split recursivo con solapamiento, fusión de chunks pequeños y
    cálculo de página/tokens por chunk.

    Nunca lanza: captura excepciones y devuelve `ok=False` con `error` y listas
    vacías. Loguea métricas del resultado.
    """
    result = ChunkingResult()
    try:
        cleaned = [PageText(page.page_number, clean_page_text(page.text)) for page in pages]
        deduped, dropped = _deduplicate_pages(cleaned)
        result.dropped_duplicate_pages = dropped

        full_text, page_offsets = _join_pages(deduped)
        if not full_text.strip():
            return result

        # 1) Respetar fronteras normativas (Artículo/Título/...); 2) dentro de
        # cada segmento aplicar split recursivo con solapamiento.
        segments = _structural_split(full_text)
        pieces: List[Tuple[str, int]] = []
        for text, start_offset in segments:
            pieces.extend(_recursive_split(text, start_offset, CHUNK_SIZE, CHUNK_OVERLAP))
        pieces = _merge_small_chunks(pieces)

        chunks: List[Chunk] = []
        for index, (text, start_offset) in enumerate(pieces):
            text = text.strip()
            if not text:
                continue
            chunks.append(
                Chunk(
                    chunk_index=index,
                    page_number=_page_for_offset(page_offsets, start_offset),
                    text=text,
                    char_count=len(text),
                    token_count=_count_tokens(text),
                )
            )

        result.chunks = chunks
        result.total_chunks = len(chunks)
        result.total_tokens = sum(chunk.token_count for chunk in chunks)
        result.total_chars = sum(chunk.char_count for chunk in chunks)
    except Exception as exc:
        result.ok = False
        result.error = str(exc)
        result.chunks = []
        result.total_chunks = 0
        result.total_tokens = 0
        result.total_chars = 0
        logger.error("Chunking failed: %s", exc)
    else:
        logger.info(
            "Chunking ok total_chunks=%s total_tokens=%s total_chars=%s dropped_duplicate_pages=%s",
            result.total_chunks,
            result.total_tokens,
            result.total_chars,
            result.dropped_duplicate_pages,
        )
    return result


def _deduplicate_pages(pages: List[PageText]) -> Tuple[List[PageText], int]:
    """Elimina páginas consecutivas cuyo texto normalizado es idéntico.

    Solo compara con la página inmediata anterior no descartada (`previous`),
    lo que cubre encabezados/pies repetidos y duplicados de extracción.
    Retorna `(páginas_únicas, cantidad_descartada)`.
    """
    result: List[PageText] = []
    previous: Optional[str] = None
    dropped = 0
    for page in pages:
        normalized = normalize_for_dedup(page.text)
        if normalized and normalized == previous:
            dropped += 1
            logger.debug("Dropping duplicate page number=%s", page.page_number)
            continue
        previous = normalized
        result.append(page)
    return result, dropped


def _join_pages(pages: List[PageText]) -> Tuple[str, List[Tuple[int, int]]]:
    """Une páginas con `_PAGE_SEPARATOR` y devuelve `(texto, [(offset, page)])`.

    Los offsets permiten mapear luego cualquier posición del texto unido a su
    número de página original.
    """
    parts: List[str] = []
    offsets: List[Tuple[int, int]] = []
    cursor = 0
    for page in pages:
        offsets.append((cursor, page.page_number))
        parts.append(page.text)
        cursor += len(page.text) + len(_PAGE_SEPARATOR)
    return _PAGE_SEPARATOR.join(parts), offsets


def _structural_split(text: str) -> List[Tuple[str, int]]:
    """Divide el texto en segmentos que comienzan en cada encabezado normativo.

    Cada segmento conserva su offset de inicio en el texto original (ajustado
    tras `lstrip`). Si no hay encabezados retorna el texto completo como un
    único segmento.
    """
    matches = list(_STRUCTURAL_PATTERN.finditer(text))
    if not matches:
        return [_strip_leading(text, 0)]
    segments: List[Tuple[str, int]] = []
    start = 0
    for match in matches:
        if match.start() > start:
            segments.append(_strip_leading(text[start : match.start()], start))
        start = match.start()
    segments.append(_strip_leading(text[start:], start))
    return segments


def _strip_leading(text: str, start: int) -> Tuple[str, int]:
    """Quita espacios iniciales y ajusta el offset para conservar posiciones."""
    stripped = text.lstrip()
    return stripped, start + (len(text) - len(stripped))


def _recursive_split(
    text: str,
    start_offset: int,
    chunk_size: int,
    overlap: int,
    separators: Optional[List[str]] = None,
) -> List[Tuple[str, int]]:
    """Divide `text` recursivamente usando separadores jerárquicos y solapamiento.

    - Si el texto cabe en `chunk_size`, se devuelve tal cual con su offset.
    - Se elige el primer separador presente en el texto; se parte por él, se
      agrupan trozos con `_merge_splits` y los grupos aún mayores que
      `chunk_size` se subdividen recursivamente con los separadores restantes.
    - Si no queda separador (cadena vacía), se hace corte duro por ventana de
      `chunk_size` avanzando `chunk_size - overlap` para mantener solapamiento.

    Retorna lista de `(fragmento, offset_global)`.
    """
    if len(text) <= chunk_size:
        return [(text, start_offset)]

    separators = separators or _SEPARATORS
    separator: str = separators[-1]
    next_separators: List[str] = []
    for index, candidate in enumerate(separators):
        if candidate and candidate in text:
            separator = candidate
            next_separators = separators[index + 1 :]
            break

    if not separator:
        # Corte duro con solapamiento: el paso es chunk_size-overlap (mínimo 1
        # para evitar bucle infinito si overlap >= chunk_size).
        chunks: List[Tuple[str, int]] = []
        offset = 0
        while offset < len(text):
            chunk = text[offset : offset + chunk_size]
            chunks.append((chunk, start_offset + offset))
            offset += max(1, chunk_size - overlap)
        return chunks

    splits = text.split(separator)
    merged = _merge_splits(splits, separator, chunk_size, overlap)
    results: List[Tuple[str, int]] = []
    offset = 0
    for piece in merged:
        if len(piece) > chunk_size:
            results.extend(
                _recursive_split(piece, start_offset + offset, chunk_size, overlap, next_separators)
            )
        else:
            results.append((piece, start_offset + offset))
        offset += len(piece)
    return results


def _merge_splits(splits: List[str], separator: str, chunk_size: int, overlap: int) -> List[str]:
    """Agrupa trozos en buffers <= `chunk_size`, reiniciando con cola de solapamiento.

    Al cerrar un buffer, el siguiente comienza con los últimos `overlap`
    caracteres del anterior (`buffer[-overlap:].lstrip()`), de modo que nunca se
    supera `chunk_size` de forma intencional salvo piezas indivisibles.
    """
    merged: List[str] = []
    buffer = ""
    for split in splits:
        candidate = buffer + separator + split if buffer else split
        if len(candidate) > chunk_size and buffer:
            merged.append(buffer)
            buffer = buffer[-overlap:].lstrip() + separator + split if overlap else split
        else:
            buffer = candidate
    if buffer:
        merged.append(buffer)
    return merged


def _merge_small_chunks(pieces: List[Tuple[str, int]]) -> List[Tuple[str, int]]:
    """Fusiona chunks más cortos que `MIN_CHUNK_CHARS` con el chunk anterior.

    Conserva el offset del chunk anterior (posición de inicio real de la fusión)
    y usa `_PAGE_SEPARATOR` como unión.
    """
    merged: List[Tuple[str, int]] = []
    for text, start_offset in pieces:
        if merged and len(text) < MIN_CHUNK_CHARS:
            previous_text, previous_offset = merged[-1]
            merged[-1] = (previous_text + _PAGE_SEPARATOR + text, previous_offset)
        else:
            merged.append((text, start_offset))
    return merged


def _page_for_offset(page_offsets: List[Tuple[int, int]], offset: int) -> int:
    """Devuelve el número de página correspondiente a un offset del texto unido."""
    page = page_offsets[0][1] if page_offsets else 1
    for start, page_number in page_offsets:
        if offset >= start:
            page = page_number
        else:
            break
    return page
