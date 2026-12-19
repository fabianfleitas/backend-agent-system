"""Repositorio de conversaciones (tabla `conversaciones`).

Gestiona el ciclo de vida de las conversaciones por estudiante e institución:
creación, consulta, listado y ocultamiento. Las conversaciones nunca se
borran físicamente desde aquí: ocultar solo marca `hidden=true` y conserva
el historial permanente.

Reglas que no deben romperse:
- Todo acceso se filtra por `external_auth_id` e `institucion_id` para
  mantener aislamiento entre usuarios e instituciones.
- El ocultamiento (`hidden=true`) no elimina registros ni mensajes.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from app.core.supabase import get_supabase_client


class ConversationsRepository:
    """Acceso a la tabla `conversaciones` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def create_conversation(self, external_auth_id: str, title: str, institucion_id: int) -> dict:
        """Crea una conversación para el usuario e institución dados.

        Inicializa `last_interaction` en UTC actual. Retorna la fila insertada.
        """
        now = _utc_now_iso()
        response = (
            self.client.table("conversaciones")
            .insert({"external_auth_id": external_auth_id, "title": title, "last_interaction": now, "institucion_id": institucion_id})
            .execute()
        )
        return response.data[0]

    def get_conversation(self, conversation_id: int, institucion_id: Optional[int] = None) -> Optional[dict]:
        """Obtiene una conversación por id.

        Si se pasa `institucion_id`, aplica filtro de aislamiento (una
        conversación de otra institución equivale a inexistente). Retorna la
        fila o `None`.
        """
        query = self.client.table("conversaciones").select("*").eq("id", conversation_id).limit(1)
        if institucion_id is not None:
            query = query.eq("institucion_id", institucion_id)
        response = query.execute()
        return response.data[0] if response.data else None

    def get_conversations_by_ids(
        self,
        conversation_ids: list[int],
        external_auth_id: str,
        institucion_id: Optional[int] = None,
    ) -> list[dict]:
        """Obtiene varias conversaciones del usuario en una sola consulta.

        Filtra por `external_auth_id` (y `institucion_id` si se indica): las
        ajenas/inexistentes simplemente no aparecen (mismo criterio de
        aislamiento que `get_conversation`).
        """
        ids = sorted({int(cid) for cid in conversation_ids if cid is not None})
        if not ids:
            return []
        query = (
            self.client.table("conversaciones")
            .select("*")
            .in_("id", ids)
            .eq("external_auth_id", external_auth_id)
        )
        if institucion_id is not None:
            query = query.eq("institucion_id", institucion_id)
        response = query.execute()
        return list(response.data or [])

    def list_conversations(self, external_auth_id: str, include_hidden: bool, institucion_id: int) -> list[dict]:
        """Lista las conversaciones de un usuario dentro de su institución.

        Por defecto excluye las ocultas; con `include_hidden=True` las incluye.
        Ordena por `last_interaction` descendente.
        """
        query = (
            self.client.table("conversaciones")
            .select("*")
            .eq("external_auth_id", external_auth_id)
            .eq("institucion_id", institucion_id)
        )
        if not include_hidden:
            # Ocultar es un soft-hide: solo se excluye del listado, no se borra.
            query = query.eq("hidden", False)
        response = query.order("last_interaction", desc=True).execute()
        return list(response.data or [])

    def list_by_institution(self, institucion_id: int, include_hidden: bool = False) -> list[dict]:
        """Lista todas las conversaciones de la institución (vista admin).

        Excluye las ocultas por defecto; `include_hidden=True` las incluye.
        """
        query = self.client.table("conversaciones").select("*").eq("institucion_id", institucion_id)
        if not include_hidden:
            query = query.eq("hidden", False)
        response = query.order("last_interaction", desc=True).execute()
        return list(response.data or [])

    def hide_conversation(self, external_auth_id: str, conversation_id: int, institucion_id: int) -> Optional[dict]:
        """Marca una conversación como oculta (`hidden=true`) y actualiza su última interacción.

        Exige que coincidan id, propietario e institución para evitar ocultar
        conversaciones ajenas. No borra datos. Retorna la fila o `None`.
        """
        now = _utc_now_iso()
        response = (
            self.client.table("conversaciones")
            .update({"hidden": True, "last_interaction": now})
            .eq("id", conversation_id)
            .eq("external_auth_id", external_auth_id)
            .eq("institucion_id", institucion_id)
            .execute()
        )
        return response.data[0] if response.data else None

    def touch_conversation(self, conversation_id: int) -> None:
        """Actualiza `last_interaction` al instante UTC actual.

        Efecto secundario: mantiene el orden por actividad reciente. No lanza
        si no hay filas.
        """
        now = _utc_now_iso()
        (
            self.client.table("conversaciones")
            .update({"last_interaction": now})
            .eq("id", conversation_id)
            .execute()
        )


def _utc_now_iso() -> str:
    """Devuelve la fecha/hora actual en UTC en formato ISO 8601."""
    return datetime.now(timezone.utc).isoformat()
