"""Repositorio de eventos Stripe (tabla `stripe_eventos`).

Registra cada webhook recibido de Stripe por `stripe_event_id` para garantizar
idempotencia (si el evento ya existe no se reprocesa) y llevar estado de
procesamiento (`procesado`, `error`, `procesado_at`).

Reglas que no deben romperse:
- La clave de idempotencia es `stripe_event_id`.
- `mark_processed` limpia `error` y fija `procesado=true` con timestamp UTC;
  `mark_failed` deja `procesado=false` con el error para reintento.
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.supabase import get_supabase_client


class StripeEventsRepository:
    """Acceso a la tabla `stripe_eventos` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def get_event(self, stripe_event_id: str) -> Optional[dict]:
        """Busca un evento por `stripe_event_id`; retorna la fila o `None`.

        Se usa para idempotencia de webhooks.
        """
        resp = (
            self.client.table("stripe_eventos")
            .select("*")
            .eq("stripe_event_id", stripe_event_id)
            .limit(1)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def create_event(self, stripe_event_id: str, tipo_evento: str, payload: dict, procesado: bool = False, error: Optional[str] = None) -> dict:
        """Registra un evento Stripe nuevo y retorna la fila insertada.

        Guarda el payload completo para trazabilidad/reintentos.
        """
        resp = (
            self.client.table("stripe_eventos")
            .insert({
                "stripe_event_id": stripe_event_id,
                "tipo_evento": tipo_evento,
                "payload": payload,
                "procesado": procesado,
                "error": error,
            })
            .execute()
        )
        return resp.data[0]

    def mark_processed(self, stripe_event_id: str) -> Optional[dict]:
        """Marca el evento como procesado (`procesado=true`, limpia error, fija `procesado_at`)."""
        from datetime import datetime, timezone
        resp = (
            self.client.table("stripe_eventos")
            .update({"procesado": True, "procesado_at": datetime.now(timezone.utc).isoformat(), "error": None})
            .eq("stripe_event_id", stripe_event_id)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def mark_failed(self, stripe_event_id: str, error: str) -> Optional[dict]:
        """Marca el evento como fallido (`procesado=false`) conservando el error."""
        resp = (
            self.client.table("stripe_eventos")
            .update({"procesado": False, "error": error})
            .eq("stripe_event_id", stripe_event_id)
            .execute()
        )
        return resp.data[0] if resp.data else None
