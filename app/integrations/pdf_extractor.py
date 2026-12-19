"""Extracción de texto de PDFs usando PyMuPDF (``fitz``).

Propósito:
- Convertir los bytes de un PDF en texto por página (``PdfPageText``) y un
  resumen de extracción (``PdfExtractionResult``) para alimentar el pipeline de
  indexación/RAG.

Invariantes:
- No lanza excepciones por PDFs corruptos/ilegibles: captura ``RuntimeError`` y
  ``ValueError`` y devuelve ``ok=False`` con ``error`` y listas vacías.
- ``page_number`` es 1-based (``page.number + 1``) para trazabilidad humana.
- ``char_count`` y ``total_chars`` permiten decidir si el documento tiene texto
  extraíble (PDFs escaneados sin OCR devuelven 0 chars, no se indexan).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import List, Optional

import fitz

logger = logging.getLogger(__name__)


@dataclass
class PdfPageText:
    """Texto extraído de una página concreta del PDF."""

    page_number: int
    text: str
    char_count: int


@dataclass
class PdfExtractionResult:
    """Resultado agregado de la extracción de un PDF."""

    page_count: int
    pages: List[PdfPageText] = field(default_factory=list)
    total_chars: int = 0
    ok: bool = True
    error: Optional[str] = None


def extract_text_from_pdf(file_bytes: bytes) -> PdfExtractionResult:
    """Extrae el texto de todas las páginas de un PDF en memoria.

    Args:
        file_bytes: Contenido binario completo del PDF.

    Returns:
        ``PdfExtractionResult`` con ``ok=True`` y páginas extraídas, o
        ``ok=False`` con ``error`` si el documento no pudo abrirse/procesarse
        (``page_count`` puede quedar en 0, ``pages=[]``, ``total_chars=0``).
    """
    result = PdfExtractionResult(page_count=0)
    try:
        # Se abre desde stream en memoria para no depender de archivos temporales.
        document = fitz.open(stream=file_bytes, filetype="pdf")
        result.page_count = document.page_count
        for page in document:
            text = page.get_text("text")
            page_text = PdfPageText(
                page_number=page.number + 1,
                text=text,
                char_count=len(text),
            )
            result.pages.append(page_text)
            result.total_chars += len(text)
        document.close()
    except (RuntimeError, ValueError) as exc:
        # PDF inválido/cifrado/corrupto: degradar sin tumbar la carga.
        result.ok = False
        result.error = str(exc)
        result.pages = []
        result.total_chars = 0
    return result
