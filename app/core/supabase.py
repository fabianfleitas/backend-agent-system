"""Punto centralizado para instanciar el cliente de Supabase.

Regla del proyecto: no crear clientes Supabase sueltos en rutas ni services;
todo acceso a Supabase debe pasar por ``get_supabase_client()`` (directa o
indirectamente vía repositories).

Invariantes:
- Se usa la service role key (acceso servidor) y nunca se expone al frontend.
- El cliente se cachea **por thread** (``threading.local``): los endpoints
  síncronos de FastAPI corren en threads del threadpool y el cliente
  Supabase/httpx síncrono con HTTP/2 **no es seguro** para peticiones
  concurrentes sobre la misma conexión (produce PROTOCOL_ERROR / Errno 35).
  Cada worker thread reutiliza su propio cliente y connection pool.
- Si Supabase no está configurado o falta el paquete ``supabase`` se lanza
  ``RuntimeError`` (los llamadores traducen a ``not_ready``/503 según el caso).
"""
from __future__ import annotations

import threading
from typing import Any

from app.core.config import settings

# Cliente por thread (cada worker del threadpool mantiene su propio httpx pool).
_thread_local = threading.local()


def get_supabase_client() -> Any:
    """Devuelve el cliente Supabase cacheado del thread actual.

    Raises:
        RuntimeError: si faltan ``SUPABASE_URL``/service role key o si el
            paquete ``supabase`` no está instalado.

    Returns:
        Cliente Supabase listo para operar (REST/Auth/Storage).
    """
    client = getattr(_thread_local, "client", None)
    if client is not None:
        return client

    if not settings.supabase_configured:
        raise RuntimeError(
            "Supabase is not configured. Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY."
        )

    try:
        from supabase import create_client
    except ImportError as exc:
        raise RuntimeError(
            "The 'supabase' package is not installed. Run `pip install -r requirements.txt`."
        ) from exc

    client = create_client(settings.supabase_project_url, settings.supabase_service_role_key)
    _thread_local.client = client
    return client


def clear_thread_supabase_client() -> None:
    """Descarta el cliente del thread actual (tests o cambio de credenciales)."""
    if hasattr(_thread_local, "client"):
        delattr(_thread_local, "client")
