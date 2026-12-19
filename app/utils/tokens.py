"""Conteo aproximado de tokens para presupuestos de prompt/historial.

Propósito:
- ``count_tokens`` estima tokens con ``tiktoken`` (encoding ``cl100k_base``)
  cacheando el encoder en un global perezoso.
- Si ``tiktoken`` no está disponible o el modelo falla, usa el fallback
  heurístico ``max(1, len(text) // 4)`` (≈4 caracteres por token), pensado para
  no romper el recorte de historial/prompt por token budget.
"""
from __future__ import annotations

from typing import Optional

# Encoder cacheado; se inicializa en el primer uso (None = aún no cargado).
_token_encoder: Optional[object] = None


def count_tokens(text: str) -> int:
    """Devuelve el número estimado de tokens de ``text``.

    Nunca lanza excepción: si el encoder no puede cargarse cae a una heurística
    basada en longitud (mínimo 1) para que los presupuestos sigan funcionando.
    """
    global _token_encoder
    if _token_encoder is None:
        try:
            import tiktoken

            _token_encoder = tiktoken.get_encoding("cl100k_base")
        except Exception:
            return max(1, len(text) // 4)
    return len(_token_encoder.encode(text))
