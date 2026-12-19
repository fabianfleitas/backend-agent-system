"""Repositorio de feedback de usuarios (tabla `feedback`).

Registra valoraciones de mensajes asistidos (rating, comentario, `audit_id`),
lista feedback acotado por institución y aplica moderación mediante
ocultamiento lógico (`is_active=false`), nunca borrado físico.

Reglas que no deben romperse:
- Todo listado/moderación filtra por `institucion_id` (aislamiento).
- `deactivate_feedback` es soft-delete y exige que el feedback pertenezca a la
  institución del admin.
- Los listados excluyen feedback inactivo salvo `include_inactive=True`.
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.supabase import get_supabase_client


class FeedbackRepository:
    """Acceso a la tabla `feedback` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def create_feedback(
        self,
        message_id: int,
        rating: int,
        comment: Optional[str],
        audit_id: str,
        external_auth_id: str,
        institucion_id: int = None,
    ) -> dict:
        """Registra un feedback para un mensaje y retorna la fila insertada."""
        response = (
            self.client.table("feedback")
            .insert({
                "message_id": message_id,
                "rating": rating,
                "comment": comment,
                "audit_id": audit_id,
                "external_auth_id": external_auth_id,
                "institucion_id": institucion_id,
            })
            .execute()
        )
        return response.data[0]

    def list_feedback_by_institution(self, institucion_id: int) -> list[dict]:
        """Lista todos los registros de feedback de una institución (sin filtros)."""
        response = (
            self.client.table("feedback")
            .select("*")
            .eq("institucion_id", institucion_id)
            .execute()
        )
        return list(response.data or [])

    def get_feedback_by_message_ids(self, message_ids: list[int]) -> list[dict]:
        """Devuelve `message_id, rating, comment` de los mensajes indicados.

        Si la lista está vacía retorna `[]` sin consultar Supabase.
        """
        if not message_ids:
            return []
        response = (
            self.client.table("feedback")
            .select("message_id, rating, comment")
            .in_("message_id", message_ids)
            .execute()
        )
        return list(response.data or [])

    def list_feedback(
        self,
        institucion_id: int,
        conversacion_id: Optional[int] = None,
        message_id: Optional[int] = None,
        rating: Optional[int] = None,
        include_inactive: bool = False,
    ) -> list[dict]:
        """Lista feedback de la institución con filtros opcionales y datos del mensaje.

        Excluye feedback inactivo salvo `include_inactive=True`. Permite filtrar
        por mensaje, rating o conversación; para conversación primero resuelve
        los ids de mensajes y aplica `in_` (si no hay mensajes, retorna `[]`).
        Ordena por `created_at` descendente.
        """
        query = (
            self.client.table("feedback")
            .select("*, mensajes!inner(conversacion_id, contenido_texto)")
            .eq("institucion_id", institucion_id)
        )
        if not include_inactive:
            # Moderación por ocultamiento: los inactivos no se exponen por defecto.
            query = query.eq("is_active", True)
        if message_id is not None:
            query = query.eq("message_id", message_id)
        if rating is not None:
            query = query.eq("rating", rating)
        if conversacion_id is not None:
            # feedback referencia mensajes; se traducen a ids de esa conversación.
            msg_resp = self.client.table("mensajes").select("id").eq("conversacion_id", conversacion_id).execute()
            ids = [m["id"] for m in (msg_resp.data or [])]
            if not ids:
                return []
            query = query.in_("message_id", ids)
        response = query.order("created_at", desc=True).execute()
        return list(response.data or [])

    def deactivate_feedback(self, feedback_id: int, institucion_id: int) -> Optional[dict]:
        """Oculta (soft-delete) un feedback de la institución (`is_active=false`).

        Exige coincidencia de id e institución; retorna la fila actualizada o
        `None` si no existe o pertenece a otra institución. No borra físicamente.
        """
        response = (
            self.client.table("feedback")
            .update({"is_active": False})
            .eq("id", feedback_id)
            .eq("institucion_id", institucion_id)
            .execute()
        )
        return response.data[0] if response.data else None
