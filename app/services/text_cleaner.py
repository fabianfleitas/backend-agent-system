"""Utilidades de limpieza y normalización de texto extraído de PDFs.

Responsabilidades:
- `clean_page_text`: limpiar texto de una página antes de indexarlo (normalizar
  Unicode, quitar caracteres de control/invisibles, unificar comillas
  tipográficas, normalizar saltos de línea y colapsar espacios repetidos).
- `normalize_for_dedup`: generar una forma normalizada (sin acentos, minúsculas,
  sin espacios) para detectar contenido duplicado.

Invariantes:
- La limpieza es determinista y no altera el significado del texto; no debe
  eliminar letras acentuadas ni signos de puntuación relevantes.
- `normalize_for_dedup` se usa solo como clave de comparación, nunca como texto
  mostrado al usuario ni enviado al LLM.
"""
from __future__ import annotations

import re
import unicodedata

# Caracteres de ancho cero (zero-width space/joiner, BOM) que suelen aparecer en PDFs.
_ZERO_WIDTH_CHARS = "\u200b\u200c\u200d\ufeff"
# Rango de caracteres de control no imprimibles, preservando tabulador (\x09) y
# saltos de línea (\x0a, \x0d) que luego se normalizan.
_CONTROL_CHARS_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# Traducción de comillas tipográficas/angulares a comillas ASCII simples para
# facilitar búsquedas y consistencia del corpus.
_TYPOGRAPHIC_QUOTES = str.maketrans(
    {
        "\u201c": '"',
        "\u201d": '"',
        "\u2018": "'",
        "\u2019": "'",
        "\u00ab": '"',
        "\u00bb": '"',
    }
)


def clean_page_text(text: str) -> str:
    """Limpia el texto extraído de una página de PDF.

    Parámetros:
        text: texto crudo extraído por el extractor de PDFs.

    Retorna:
        Texto normalizado y recortado; cadena vacía si la entrada está vacía.
    """
    if not text:
        return ""
    # NFKC unifica ligaduras y variantes de compatibilidad sin perder acentos.
    text = unicodedata.normalize("NFKC", text)
    text = _CONTROL_CHARS_PATTERN.sub("", text)
    # Quita caracteres invisibles y homogeneiza comillas.
    text = text.translate(str.maketrans("", "", _ZERO_WIDTH_CHARS)).translate(_TYPOGRAPHIC_QUOTES)
    # Unifica finales de línea antes de colapsar espacios alrededor de saltos.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    # Máximo dos saltos de línea consecutivos (un párrafo en blanco).
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()


def normalize_for_dedup(text: str) -> str:
    """Normaliza texto para deduplicación (sin acentos, minúsculas, sin espacios).

    Se descompone con NFKD y se descartan los caracteres no ASCII (acentos,
    diacríticos), luego se eliminan todos los espacios y se pasa a minúsculas.
    """
    decomposed = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", "", decomposed).lower()
