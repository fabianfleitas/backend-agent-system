"""Repositorio de auditoría (tabla `audit_logs`).

Registra la trazabilidad de cada respuesta generada por IA (pregunta original
y anonimizada, respuesta, proveedor/modelo, tokens, latencia, observaciones,
scores del juez, embeddings usados e institución) y las acciones de gestión
administrativa (altas/bajas de documentos, categorías, billing, platform,
configuración, etc.).

Reglas que no deben romperse:
- Las acciones de gestión usan `conversacion_id`/`mensaje_id` NULL y guardan
  el tipo en `accion` y también en `respuesta_texto` por compatibilidad.
- Los registros de auditoría no se borran ni ocultan físicamente.
- Toda consulta de listado debe poder acotarse por `institucion_id`.
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.supabase import get_supabase_client


class AuditRepository:
    """Acceso a la tabla `audit_logs` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente Supabase central.
        self.client = client or get_supabase_client()

    def create_audit_log(
        self,
        conversation_id: int,
        message_id: int,
        external_auth_id: str,
        respuesta_texto: str,
        proveedor_ia: Optional[str],
        modelo_ia: Optional[str],
        tokens_input: Optional[int],
        tokens_output: Optional[int],
        tiempo_respuesta_ms: Optional[float],
        pregunta_original: Optional[str] = None,
        pregunta_anonimizada: Optional[str] = None,
        observaciones: Optional[str] = None,
        embedding_model: Optional[str] = None,
        institucion_id: Optional[int] = None,
        score_fidelidad: Optional[float] = None,
        score_relevancia: Optional[float] = None,
        score_contexto: Optional[float] = None,
    ) -> dict:
        """Inserta el log de auditoría de un turno de chat y devuelve la fila.

        Incluye datos de IA (proveedor, modelo, tokens, latencia redondeada a
        entero), PII (pregunta original/anonimizada), observaciones de
        degradación y scores del LLM-as-a-Judge. La fila queda asociada a la
        institución mediante `institucion_id`.
        """
        response = (
            self.client.table("audit_logs")
            .insert({
                "conversacion_id": conversation_id,
                "mensaje_id": message_id,
                "external_auth_id": external_auth_id,
                "pregunta_original": pregunta_original,
                "pregunta_anonimizada": pregunta_anonimizada,
                "respuesta_texto": respuesta_texto,
                "proveedor_ia": proveedor_ia,
                "modelo_ia": modelo_ia,
                "tokens_input": tokens_input,
                "tokens_output": tokens_output,
                "tiempo_respuesta_ms": _milliseconds_as_int(tiempo_respuesta_ms),
                "observaciones": observaciones,
                "embedding_model": embedding_model,
                "institucion_id": institucion_id,
                "score_fidelidad": score_fidelidad,
                "score_relevancia": score_relevancia,
                "score_contexto": score_contexto,
            })
            .execute()
        )
        return response.data[0]

    def list_audit_logs(self, institucion_id: Optional[int] = None) -> list[dict]:
        """Lista los logs de auditoría ordenados por `fecha_evaluacion` desc.

        Si se entrega `institucion_id`, acota al ámbito de esa institución.
        Retorna una lista (vacía si no hay registros).
        """
        query = self.client.table("audit_logs").select("*").order("fecha_evaluacion", desc=True)
        # Aislamiento multi-institución opcional.
        if institucion_id is not None:
            query = query.eq("institucion_id", institucion_id)
        response = query.execute()
        return list(response.data or [])

    def get_by_id(self, audit_id: str) -> Optional[dict]:
        """Busca un log de auditoría por `id`; retorna la fila o `None`."""
        resp = (
            self.client.table("audit_logs")
            .select("*")
            .eq("id", audit_id)
            .limit(1)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def update_observaciones(self, audit_id: str, observaciones: str) -> Optional[dict]:
        """Actualiza `observaciones` de un log (p. ej. estado del escalamiento).

        Retorna la fila actualizada o `None` si el id no existe.
        """
        response = (
            self.client.table("audit_logs")
            .update({"observaciones": observaciones})
            .eq("id", audit_id)
            .execute()
        )
        return response.data[0] if response.data else None

    def log_action(
        self,
        action: str,
        *,
        external_auth_id: Optional[str],
        institucion_id: Optional[int] = None,
        detalle: Optional[str] = None,
        entidad: Optional[str] = None,
        entidad_id: Optional[Any] = None,
        datos_antes: Optional[dict] = None,
        datos_despues: Optional[dict] = None,
        ip: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Optional[dict]:
        """Registra una acción administrativa de gestión en `audit_logs`.

        `conversacion_id`/`mensaje_id` quedan NULL (acciones no vinculadas a un
        turno de chat). `action` es el tipo (DOC_UPLOAD, CATEGORY_CREATE, ...) y
        se guarda en `accion` (y en `respuesta_texto` por compatibilidad).
        `detalle` va en observaciones. IP y user-agent se toman del contexto de
        la petición si no se pasan explícitamente.
        """
        # Completa IP/UA desde el contexto de la request actual si no vinieron dados.
        if ip is None or user_agent is None:
            from app.core.audit_context import get_audit_request_context

            ctx = get_audit_request_context()
            if ctx is not None:
                ip = ip if ip is not None else ctx.ip
                user_agent = user_agent if user_agent is not None else ctx.user_agent
        response = (
            self.client.table("audit_logs")
            .insert({
                # Acción de gestión: sin conversación/mensaje asociados.
                "conversacion_id": None,
                "mensaje_id": None,
                "external_auth_id": external_auth_id,
                # Se replica en respuesta_texto para compatibilidad con consumidores previos.
                "respuesta_texto": action,
                "accion": action,
                "entidad": entidad,
                # `entidad_id` en BD es texto; se serializa el id recibido.
                "entidad_id": str(entidad_id) if entidad_id is not None else None,
                "datos_antes": datos_antes,
                "datos_despues": datos_despues,
                "ip": ip,
                "user_agent": user_agent,
                "proveedor_ia": None,
                "modelo_ia": None,
                "tokens_input": None,
                "tokens_output": None,
                "tiempo_respuesta_ms": None,
                "observaciones": detalle,
                "embedding_model": None,
                "institucion_id": institucion_id,
            })
            .execute()
        )
        return response.data[0] if response.data else None


def _milliseconds_as_int(value: Optional[float]) -> Optional[int]:
    """Normaliza una latencia en ms a entero (o `None` si no se midió)."""
    if value is None:
        return None
    return int(round(value))
