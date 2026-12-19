"""Pool de clientes OpenAI reutilizables por proceso (keep-alive HTTP/TLS).

Problema: los servicios de integración (`OpenAICompatibleSTTClient`,
`OpenAICompatibleTTSClient`, `OpenRouterLLMClient`, `OpenAIEmbeddingsClient`)
se instancian por request, y cada instancia creaba su propio `openai.OpenAI`.
Eso descarta el pool de conexiones y vuelve a hacer el handshake TLS en cada
llamada externa (STT, embeddings, LLM, TTS), sumando cientos de ms por request.

Solución: este módulo devuelve el mismo cliente subyacente para la misma
configuración `(api_key, base_url, timeout, max_retries)`. El cliente `openai`
(httpx) es thread-safe y mantiene conexiones keep-alive.

Notas:
- La clave incluye la API key pero nunca se loguea.
- Si cambian base_url/timeout/retries (p. ej. en tests con monkeypatch de
  `settings`) se crea un cliente distinto automáticamente.
"""
from __future__ import annotations

import threading
from typing import Any, Optional

_clients: dict[tuple[str, Optional[str], float, int], Any] = {}
_lock = threading.Lock()


def get_shared_openai_client(
    *,
    api_key: str,
    base_url: Optional[str] = None,
    timeout: float = 60.0,
    max_retries: int = 1,
) -> Any:
    """Devuelve un cliente `openai.OpenAI` compartido para la configuración dada."""
    key = (api_key or "", base_url, float(timeout), int(max_retries))
    client = _clients.get(key)
    if client is not None:
        return client
    with _lock:
        client = _clients.get(key)
        if client is None:
            import openai

            client = openai.OpenAI(
                api_key=api_key,
                base_url=base_url,
                timeout=timeout,
                max_retries=max_retries,
            )
            _clients[key] = client
    return client


def clear_shared_openai_clients() -> None:
    """Limpia el pool (tests o cambio de credenciales en caliente)."""
    with _lock:
        _clients.clear()
