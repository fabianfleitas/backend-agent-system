"""Repositorio de notificaciones y escalamientos (tabla `notificaciones`).

Almacena correos/notificaciones in-app y reutiliza la misma tabla para los
escalamientos a operador humano (`tipo='SYSTEM'`, `canal='IN_APP'`,
`datos.escalamiento=true`). Soporta idempotencia por `clave_idempotencia`.

Reglas que no deben romperse:
- La idempotencia se resuelve con `get_by_idempotency` antes de crear.
- Los escalamientos se listan siempre filtrados por `institucion_id`.
- El error de envío se recorta a 500 caracteres en `mark_failed`.
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.supabase import get_supabase_client


class NotificationsRepository:
    """Acceso a la tabla `notificaciones` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def get_by_idempotency(self, clave_idempotencia: str) -> Optional[dict]:
        """Busca una notificación por su clave de idempotencia; retorna la fila o `None`."""
        resp = (
            self.client.table("notificaciones")
            .select("*")
            .eq("clave_idempotencia", clave_idempotencia)
            .limit(1)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def get_by_id(self, notification_id: int) -> Optional[dict]:
        """Obtiene una notificación por id; retorna la fila o `None`."""
        resp = (
            self.client.table("notificaciones")
            .select("*")
            .eq("id", notification_id)
            .limit(1)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def create(self, payload: dict) -> dict:
        """Inserta una notificación con el payload provisto y retorna la fila creada."""
        resp = self.client.table("notificaciones").insert(payload).execute()
        return resp.data[0]

    def mark_sent(self, notification_id: int, fecha_envio: str) -> Optional[dict]:
        """Marca la notificación como `SENT` con fecha de envío; retorna la fila o `None`."""
        resp = (
            self.client.table("notificaciones")
            .update({"estado": "SENT", "fecha_envio": fecha_envio})
            .eq("id", notification_id)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def mark_failed(self, notification_id: int, error: str) -> Optional[dict]:
        """Marca la notificación como `FAILED` y guarda el error truncado a 500 caracteres."""
        resp = (
            self.client.table("notificaciones")
            .update({"estado": "FAILED", "error": error[:500]})
            .eq("id", notification_id)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def list_by_institution(self, institucion_id: int) -> list[dict]:
        """Lista las notificaciones de la institución, más recientes primero."""
        resp = (
            self.client.table("notificaciones")
            .select("*")
            .eq("institucion_id", institucion_id)
            .order("created_at", desc=True)
            .execute()
        )
        return list(resp.data or [])

    def list_escalamientos(
        self,
        institucion_id: int,
        workflow_estado: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """Lista notificaciones de tipo SYSTEM marcadas como escalamiento.

        Filtra en memoria las filas cuyo `datos.escalamiento` es `true` (jsonb
        no consultable con filtro directo simple), opcionalmente por
        `workflow_estado`, y aplica paginación `limit`/`offset` sobre el
        resultado ya ordenado por `created_at` desc.
        """
        resp = (
            self.client.table("notificaciones")
            .select("*")
            .eq("institucion_id", institucion_id)
            .eq("tipo", "SYSTEM")
            .order("created_at", desc=True)
            .execute()
        )
        # El flag de escalamiento vive dentro del JSON `datos`; se filtra en Python.
        rows = [
            r for r in (resp.data or [])
            if isinstance(r.get("datos"), dict) and r["datos"].get("escalamiento") is True
        ]
        if workflow_estado is not None:
            rows = [
                r for r in rows
                if r["datos"].get("workflow_estado") == workflow_estado
            ]
        # Paginación en memoria tras el filtrado.
        return list(rows[offset : offset + limit])

    def update_datos(self, notification_id: int, datos: dict) -> Optional[dict]:
        """Reemplaza el jsonb `datos` de una notificación (p. ej. resolver escalamiento)."""
        resp = (
            self.client.table("notificaciones")
            .update({"datos": datos})
            .eq("id", notification_id)
            .execute()
        )
        return resp.data[0] if resp.data else None
