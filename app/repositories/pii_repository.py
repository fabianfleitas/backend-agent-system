"""Repositorio de mapeos PII (tabla `pii_mappings`).

Persiste la correspondencia token <-> valor original detectado al anonimizar
preguntas antes de enviarlas a proveedores externos, asociada a un `audit_id`
y con fecha de expiración (`expires_at`) para la purga TTL.

Reglas que no deben romperse:
- Los mapeos tienen vencimiento; `list_expired`/`purge_expired` eliminan solo
  filas con `expires_at` anterior al corte.
- El borrado físico aquí es intencional (política de retención de datos
  sensibles), a diferencia del ocultamiento lógico de otros dominios.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, List, Optional

from app.core.supabase import get_supabase_client


class PiiRepository:
    """Acceso a la tabla `pii_mappings` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def insert_mappings(self, rows: List[dict]) -> List[dict]:
        """Inserta los mapeos PII de un turno; retorna `[]` si no hay filas."""
        if not rows:
            return []
        response = self.client.table("pii_mappings").insert(rows).execute()
        return list(response.data or [])

    def list_expired(self, before: Optional[datetime] = None) -> List[dict]:
        """Lista ids de mapeos expirados antes del instante dado (default: ahora UTC)."""
        cutoff = before or datetime.now(timezone.utc)
        response = (
            self.client.table("pii_mappings")
            .select("id")
            .lt("expires_at", cutoff.isoformat())
            .execute()
        )
        return list(response.data or [])

    def list_by_audit(self, audit_id: str) -> List[dict]:
        """Devuelve `token, pii_type, original_value` de los mapeos de un audit."""
        response = (
            self.client.table("pii_mappings")
            .select("token, pii_type, original_value")
            .eq("audit_id", audit_id)
            .execute()
        )
        return list(response.data or [])

    def purge_expired(self, before: Optional[datetime] = None) -> int:
        """Elimina físicamente los mapeos con `expires_at` anterior al corte.

        Retorna la cantidad de filas eliminadas. Usado por el script de purga TTL.
        """
        cutoff = before or datetime.now(timezone.utc)
        response = (
            self.client.table("pii_mappings")
            .delete()
            .lt("expires_at", cutoff.isoformat())
            .execute()
        )
        return len(response.data or [])
