"""Pool de clientes httpx compartidos por proceso para streaming HTTP.

Usado por integraciones que necesitan streaming real (p. ej. TTS SSE de
OpenRouter), donde el SDK OpenAI no expone el framing `text/event-stream`.
`httpx.Client` es thread-safe (HTTP/1.1); se cachea por timeout para reutilizar
conexiones keep-alive entre requests.
"""
from __future__ import annotations

import threading
from typing import Any

_clients: dict[float, Any] = {}
_lock = threading.Lock()


def get_shared_httpx_client(timeout: float = 60.0) -> Any:
    """Devuelve un `httpx.Client` compartido para el timeout dado."""
    key = float(timeout)
    client = _clients.get(key)
    if client is not None:
        return client
    with _lock:
        client = _clients.get(key)
        if client is None:
            import httpx

            client = httpx.Client(timeout=key)
            _clients[key] = client
    return client


def clear_shared_httpx_clients() -> None:
    """Cierra y limpia los clientes compartidos (tests/cierre)."""
    with _lock:
        for client in _clients.values():
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        _clients.clear()
