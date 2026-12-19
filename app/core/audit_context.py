"""Contexto de petición (IP / user-agent) para auditoría de acciones.

Propósito:
- Capturar en un ``ContextVar`` la IP y el user-agent de la petición HTTP actual
  mediante ``AuditContextMiddleware``, para que ``AuditRepository.log_action``
  los persista en ``audit_logs`` sin contaminar firmas de services/rutas.

Invariantes:
- El ``ContextVar`` se resetea siempre en ``finally`` (soporte async/thread safe,
  evita fugas entre peticiones).
- IP y user-agent se truncan (64/300 chars) para respetar límites de columna.
- IP se toma de ``X-Forwarded-For`` (primer salto) si existe; fallback a
  ``scope["client"]``.
"""
from __future__ import annotations

import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class AuditRequestContext:
    """Metadatos de red de la petición actual usados al auditar."""

    ip: Optional[str] = None
    user_agent: Optional[str] = None
    # Inicio del request en el middleware (perf_counter) para Server-Timing.
    started_at: Optional[float] = None


# ContextVar por tarea/petición; default None fuera del middleware.
_current_request_context: ContextVar[Optional[AuditRequestContext]] = ContextVar(
    "audit_request_context", default=None
)


def get_audit_request_context() -> Optional[AuditRequestContext]:
    """Devuelve el contexto de auditoría de la petición actual (o None)."""
    return _current_request_context.get()


def _extract_context(scope) -> AuditRequestContext:
    """Extrae IP (X-Forwarded-For o client) y user-agent desde el scope ASGI."""
    headers = {k.lower(): v for k, v in (scope.get("headers") or [])}

    ip: Optional[str] = None
    forwarded = headers.get(b"x-forwarded-for")
    if forwarded:
        # Primer elemento = cliente original (asume proxy confiable).
        ip = forwarded.decode("latin-1", errors="replace").split(",")[0].strip() or None
    if not ip:
        client = scope.get("client")
        ip = client[0] if client else None

    user_agent = headers.get(b"user-agent")
    ua = user_agent.decode("latin-1", errors="replace").strip() if user_agent else None

    # Truncado defensivo según tamaño de columnas en audit_logs.
    return AuditRequestContext(
        ip=ip[:64] if ip else None,
        user_agent=ua[:300] if ua else None,
        started_at=time.perf_counter(),
    )


class AuditContextMiddleware:
    """Guarda IP y user-agent de la petición actual para que la auditoría los lea."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        """Dispatch ASGI: setea el contexto para HTTP y lo resetea al salir."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        token = _current_request_context.set(_extract_context(scope))
        try:
            await self.app(scope, receive, send)
        finally:
            _current_request_context.reset(token)
