"""Repositorio de solicitudes de acceso (tabla `solicitudes_acceso`).

Persiste las solicitudes enviadas desde el formulario público de acceso con
estado inicial `PENDIENTE`. No requiere autenticación en la capa de API; la
validación de consentimiento/correo/captcha ocurre antes de llamar aquí.

Reglas que no deben romperse:
- Las solicitudes se conservan (no hay borrado ni ocultamiento desde este repo).
- El payload ya viene normalizado por el servicio (estado `PENDIENTE`, etc.).
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.supabase import get_supabase_client


class SolicitudesAccesoRepository:
    """Acceso a la tabla `solicitudes_acceso` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def create(self, payload: dict) -> dict:
        """Inserta una solicitud de acceso y retorna la fila creada.

        Lanza excepción de Supabase si el insert falla.
        """
        resp = self.client.table("solicitudes_acceso").insert(payload).execute()
        return resp.data[0]
