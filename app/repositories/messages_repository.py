"""Repositorio de mensajes (tabla `mensajes`).

Persiste los turnos de conversación (usuario/asistente) con sus metadatos de
IA: proveedor, modelo, temperatura, tokens, latencia, `audit_id` y el
`contenido_anonimizado` cuando aplica PII. Permite listar, contar, recuperar y
actualizar mensajes (p. ej. regeneración in-place).

Reglas que no deben romperse:
- El historial es permanente; no hay borrado físico desde este repositorio.
- Los mensajes heredan su institución vía `conversacion_id`; el aislamiento se
  valida en la capa de servicio comprobando la conversación.
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.supabase import get_supabase_client


class MessagesRepository:
    """Acceso a la tabla `mensajes` vía cliente Supabase."""

    # Se desactiva el RPC si PostgREST responde que la función no existe
    # (migración 018 sin aplicar), evitando pagar una llamada fallida por turno.
    _create_turn_rpc_missing = False

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def create_message(
        self,
        conversation_id: int,
        external_auth_id: str,
        role: str,
        content: str,
        proveedor_ia: Optional[str] = None,
        modelo_ia: Optional[str] = None,
        temperatura: Optional[float] = None,
        tokens_input: Optional[int] = None,
        tokens_output: Optional[int] = None,
        tiempo_respuesta_ms: Optional[float] = None,
        audit_id: Optional[str] = None,
        contenido_anonimizado: Optional[str] = None,
    ) -> dict:
        """Inserta un mensaje en la conversación y retorna la fila creada.

        Mapea `role` a la columna `rol_mensaje` y `content` a `contenido_texto`.
        `tiempo_respuesta_ms` se normaliza a entero. `contenido_anonimizado`
        guarda la versión anonimizada enviada al proveedor cuando PII está activo.
        """
        response = (
            self.client.table("mensajes")
            .insert(
                {
                    "conversacion_id": conversation_id,
                    "external_auth_id": external_auth_id,
                    "rol_mensaje": role,
                    "contenido_texto": content,
                    "contenido_anonimizado": contenido_anonimizado,
                    "proveedor_ia": proveedor_ia,
                    "modelo_ia": modelo_ia,
                    "temperatura": temperatura,
                    "tokens_input": tokens_input,
                    "tokens_output": tokens_output,
                    "tiempo_respuesta_ms": _milliseconds_as_int(tiempo_respuesta_ms),
                    "audit_id": audit_id,
                }
            )
            .execute()
        )
        return response.data[0]

    def create_assistant_turn(
        self,
        *,
        conversation_id: int,
        external_auth_id: str,
        content: str,
        proveedor_ia: Optional[str],
        modelo_ia: Optional[str],
        temperatura: Optional[float],
        tokens_input: Optional[int],
        tokens_output: Optional[int],
        tiempo_respuesta_ms: Optional[float],
        pregunta_original: Optional[str],
        pregunta_anonimizada: Optional[str],
        respuesta_texto: Optional[str],
        observaciones: Optional[str],
        embedding_model: Optional[str],
        institucion_id: Optional[int],
        score_fidelidad: Optional[float],
        score_relevancia: Optional[float],
        score_contexto: Optional[float],
    ) -> Optional[dict]:
        """Persiste mensaje ASSISTANT + audit_log + link en un solo RPC.

        Retorna `{"assistant_message": dict, "audit_log": dict}` o `None` si la
        respuesta no tiene la forma esperada. Si la función SQL no existe,
        propaga la excepción para que `ChatService` haga fallback al camino
        secuencial de 3 inserts.
        """
        if MessagesRepository._create_turn_rpc_missing:
            return None
        try:
            response = self.client.rpc(
                "create_assistant_turn",
                {
                    "p_conversation_id": conversation_id,
                    "p_external_auth_id": external_auth_id,
                    "p_contenido": content,
                    "p_proveedor_ia": proveedor_ia,
                    "p_modelo_ia": modelo_ia,
                    "p_temperatura": temperatura,
                    "p_tokens_input": tokens_input,
                    "p_tokens_output": tokens_output,
                    "p_tiempo_respuesta_ms": _milliseconds_as_int(tiempo_respuesta_ms),
                    "p_pregunta_original": pregunta_original,
                    "p_pregunta_anonimizada": pregunta_anonimizada,
                    "p_respuesta_texto": respuesta_texto,
                    "p_observaciones": observaciones,
                    "p_embedding_model": embedding_model,
                    "p_institucion_id": institucion_id,
                    "p_score_fidelidad": score_fidelidad,
                    "p_score_relevancia": score_relevancia,
                    "p_score_contexto": score_contexto,
                },
            ).execute()
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
            lowered = message.lower()
            if "pgrst202" in lowered or "could not find the function" in lowered:
                MessagesRepository._create_turn_rpc_missing = True
            raise
        data = response.data
        if isinstance(data, list):
            data = data[0] if data else None
        if isinstance(data, str):
            import json

            try:
                data = json.loads(data)
            except ValueError:
                return None
        if isinstance(data, dict) and data.get("assistant_message") and data.get("audit_log"):
            return data
        return None

    def get_conversation_messages(self, conversation_id: int) -> list[dict]:
        """Devuelve los mensajes de una conversación ordenados por `fecha_envio` asc.

        El orden cronológico es usado por el historial de prompt y la UI.
        """
        response = (
            self.client.table("mensajes")
            .select("*")
            .eq("conversacion_id", conversation_id)
            .order("fecha_envio")
            .execute()
        )
        return list(response.data or [])

    def get_messages_by_conversation_ids(self, conversation_ids: list[int]) -> dict[int, list[dict]]:
        """Devuelve mensajes de varias conversaciones agrupados por id en 1 query.

        Ordena por `fecha_envio` ascendente dentro de cada conversación. Las
        conversaciones sin mensajes no aparecen en el mapa.
        """
        ids = sorted({int(cid) for cid in conversation_ids if cid is not None})
        if not ids:
            return {}
        response = (
            self.client.table("mensajes")
            .select("*")
            .in_("conversacion_id", ids)
            .order("fecha_envio")
            .execute()
        )
        grouped: dict[int, list[dict]] = {cid: [] for cid in ids}
        for row in response.data or []:
            cid = row.get("conversacion_id")
            if cid is not None:
                grouped.setdefault(int(cid), []).append(row)
        return grouped

    def get_message(self, message_id: int) -> Optional[dict]:
        """Obtiene un mensaje por id; retorna la fila o `None`."""
        response = (
            self.client.table("mensajes")
            .select("*")
            .eq("id", message_id)
            .limit(1)
            .execute()
        )
        return response.data[0] if response.data else None

    def count_conversation_messages(self, conversation_id: int) -> int:
        """Cuenta los mensajes de una conversación.

        Trae solo la columna `id` y cuenta en memoria (no usa count de PostgREST).
        """
        response = (
            self.client.table("mensajes")
            .select("id")
            .eq("conversacion_id", conversation_id)
            .execute()
        )
        return len(response.data or [])

    def count_messages_by_conversation_ids(self, conversation_ids: list[int]) -> dict[int, int]:
        """Cuenta mensajes de varias conversaciones en una sola consulta.

        Evita N roundtrips secuenciales en el listado de historial. Retorna
        `{conversacion_id: count}` (0 para conversaciones sin mensajes).
        """
        ids = [int(cid) for cid in conversation_ids if cid is not None]
        if not ids:
            return {}
        response = (
            self.client.table("mensajes")
            .select("conversacion_id")
            .in_("conversacion_id", ids)
            .execute()
        )
        counts: dict[int, int] = {cid: 0 for cid in ids}
        for row in response.data or []:
            cid = row.get("conversacion_id")
            if cid is not None:
                counts[int(cid)] = counts.get(int(cid), 0) + 1
        return counts

    def update_message_audit_id(self, message_id: int, audit_id: str) -> Optional[dict]:
        """Asocia un `audit_id` a un mensaje ya creado; retorna la fila o `None`."""
        response = (
            self.client.table("mensajes")
            .update({"audit_id": audit_id})
            .eq("id", message_id)
            .execute()
        )
        return response.data[0] if response.data else None

    def update_message(self, message_id: int, **fields) -> Optional[dict]:
        """Actualiza columnas arbitrarias de un mensaje (p. ej. regeneración in-place).

        Retorna la fila actualizada o `None`.
        """
        response = (
            self.client.table("mensajes")
            .update(fields)
            .eq("id", message_id)
            .execute()
        )
        return response.data[0] if response.data else None


def _milliseconds_as_int(value: Optional[float]) -> Optional[int]:
    """Normaliza una latencia en ms a entero (o `None` si no se midió)."""
    if value is None:
        return None
    return int(round(value))
