"""Servicio de auditoría: registro y consulta de acciones de gestión e interacciones IA.

Responsabilidades:
- Exponer `record_action` para que rutas/servicios registren acciones de gestión
  (DOC_UPLOAD, CONFIG_UPDATE, BILLING_CHECKOUT, etc.) en `audit_logs` con
  entidad/entidad_id y snapshot antes/después (jsonb), incluyendo IP y user_agent
  que completa `AuditContextMiddleware`.
- Proveer `AuditService.list_audit_logs` con aislamiento por institución y filtros
  por acción/entidad/fecha/modelo.
- Enriquecer logs con datos del actor (`attach_actors`).

Invariantes:
- Aislamiento multi-institución: un admin institucional solo ve auditoría de su
  institución; el platform admin puede ver todo (institucion_id=None).
- Por defecto la auditoría es best-effort (no rompe la operación de negocio si
  falla el insert); solo con `fail_closed=True` se propaga la excepción.
- Los valores no serializables (UUID, datetime, Decimal) se normalizan con
  `default=str` para poder persistirlos como jsonb.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from app.core.security import AuthContext
from app.repositories.audit_repository import AuditRepository

logger = logging.getLogger(__name__)


def _json_safe(value: Optional[dict]) -> Optional[dict]:
    """Normaliza valores (UUID, datetime, Decimal) a algo serializable en jsonb."""
    if value is None:
        return None
    try:
        return json.loads(json.dumps(value, default=str, ensure_ascii=False))
    except (TypeError, ValueError):
        # Último recurso si el dict no se puede serializar ni con default=str:
        # se guarda una representación textual cruda para no perder la traza.
        return {"_raw": str(value)}


def record_action(
    action: str,
    auth: Optional[AuthContext] = None,
    *,
    external_auth_id: Optional[str] = None,
    institucion_id: Optional[int] = None,
    entidad: Optional[str] = None,
    entidad_id: Optional[Any] = None,
    antes: Optional[dict] = None,
    despues: Optional[dict] = None,
    detalle: Optional[str] = None,
    fail_closed: bool = False,
) -> None:
    """Registra una acción de gestión con contexto (entidad, antes/después, IP).

    Parámetros relevantes:
    - `action`: nombre de la acción auditada (p. ej. `DOC_UPLOAD`, `CONFIG_UPDATE`).
    - `auth`: contexto del actor; si se pasa, completa `external_auth_id` y, para
      actores no platform admin, `institucion_id` (salvo que se hayan pasado
      explícitamente).
    - `antes`/`despues`: snapshots del estado previo/posterior (se normalizan a
      jsonb con `_json_safe`); útiles para trazabilidad de cambios de config.
    - `fail_closed`: si es True propaga la excepción del repositorio.

    Por defecto es best-effort (no interrumpe la operación si la auditoría falla),
    pero deja constancia del error en el log. Con `fail_closed=True` propaga la
    excepción (usar solo en acciones críticas).

    Efectos secundarios: inserta una fila en `audit_logs` vía `AuditRepository`.
    """
    if auth is not None:
        if external_auth_id is None:
            external_auth_id = auth.external_auth_id
        # Platform admin no tiene institución propia: no se fuerza institucion_id
        # para que la acción quede como global (visibilidad platform).
        if institucion_id is None and not auth.is_platform_admin:
            institucion_id = auth.institucion_id
    try:
        AuditRepository().log_action(
            action,
            external_auth_id=external_auth_id,
            institucion_id=institucion_id,
            detalle=detalle,
            entidad=entidad,
            entidad_id=entidad_id,
            datos_antes=_json_safe(antes),
            datos_despues=_json_safe(despues),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Audit action %s failed: %s", action, exc)
        if fail_closed:
            raise


class AuditService:
    """Caso de uso de consulta de auditoría con filtros y aislamiento institucional."""

    def __init__(self, audit_repository: Optional[AuditRepository] = None) -> None:
        """Inyecta el repositorio de auditoría (por defecto `AuditRepository`)."""
        self.audit_repository = audit_repository or AuditRepository()

    def list_audit_logs(
        self,
        auth=None,
        *,
        accion: Optional[str] = None,
        entidad: Optional[str] = None,
        entidad_id: Optional[str] = None,
        solo_gestion: Optional[bool] = None,
        desde: Optional[str] = None,
        hasta: Optional[str] = None,
        modelo: Optional[str] = None,
    ) -> list[dict]:
        """Lista logs de auditoría visibles para `auth` y aplica filtros en memoria.

        - Si `auth` es admin institucional (no platform admin), restringe al
          `institucion_id` del contexto; si es platform admin o `auth` es None,
          consulta sin restricción institucional.
        - Delega el filtrado detallado en `filter_audit_logs`.

        Retorna la lista de logs ya filtrada (posiblemente vacía).
        """
        institution_id = None
        if auth is not None and not auth.is_platform_admin:
            institution_id = auth.institucion_id
        logs = self.audit_repository.list_audit_logs(institucion_id=institution_id)
        return filter_audit_logs(
            logs,
            accion=accion,
            entidad=entidad,
            entidad_id=entidad_id,
            solo_gestion=solo_gestion,
            desde=desde,
            hasta=hasta,
            modelo=modelo,
        )


def filter_audit_logs(
    logs: list[dict],
    *,
    accion: Optional[str] = None,
    entidad: Optional[str] = None,
    entidad_id: Optional[str] = None,
    solo_gestion: Optional[bool] = None,
    desde: Optional[str] = None,
    hasta: Optional[str] = None,
    modelo: Optional[str] = None,
) -> list[dict]:
    """Filtra logs de auditoría en memoria según acción, entidad, fechas y modelo.

    Criterios:
    - `accion`/`entidad`: comparación exacta case-insensitive (trim).
    - `entidad_id`: comparación por string del id.
    - `solo_gestion=True`: solo acciones de gestión (sin `mensaje_id` ni
      `conversacion_id`, según el modelo de `audit_logs`); `False`: solo
      interacciones de chat/IA (con alguno de esos campos).
    - `desde`/`hasta`: comparan los primeros 10 caracteres de `fecha_evaluacion`
      (formato ISO `YYYY-MM-DD`), inclusivos en ambos extremos.
    - `modelo`: coincidencia parcial (substring) sobre `modelo_ia`.

    No modifica los logs originales; retorna una nueva lista filtrada.
    """
    result = logs
    if accion:
        needle = accion.strip().lower()
        result = [l for l in result if (l.get("accion") or "").lower() == needle]
    if entidad:
        needle = entidad.strip().lower()
        result = [l for l in result if (l.get("entidad") or "").lower() == needle]
    if entidad_id is not None and str(entidad_id) != "":
        needle = str(entidad_id)
        result = [l for l in result if str(l.get("entidad_id") or "") == needle]
    if solo_gestion is True:
        result = [l for l in result if l.get("mensaje_id") is None and l.get("conversacion_id") is None]
    elif solo_gestion is False:
        result = [l for l in result if l.get("mensaje_id") is not None or l.get("conversacion_id") is not None]
    if desde:
        result = [l for l in result if (l.get("fecha_evaluacion") or "")[:10] >= desde]
    if hasta:
        result = [l for l in result if (l.get("fecha_evaluacion") or "")[:10] <= hasta]
    if modelo:
        result = [l for l in result if modelo in (l.get("modelo_ia") or "")]
    return result


def attach_actors(logs: list[dict], users_repository=None) -> list[dict]:
    """Agrega `actor_email` y `actor_nombre` a partir de `app_users` (best-effort).

    Resuelve en una sola consulta a `UsersRepository.list_users` el email y
    nombre de cada `external_auth_id` presente en los logs.

    Si no hay logs, no hay external_auth_id o falla la consulta de usuarios,
    devuelve los logs sin enriquecer (no lanza excepción). Retorna una nueva
    lista de dicts con las claves añadidas (o la original si no hubo cambios).
    """
    if not logs:
        return logs
    eids = {l.get("external_auth_id") for l in logs if l.get("external_auth_id")}
    if not eids:
        return logs
    users: list[dict] = []
    try:
        if users_repository is None:
            # Import diferido para evitar dependencia circular / coste si no se usa.
            from app.repositories.users_repository import UsersRepository

            users_repository = UsersRepository()
        users = users_repository.list_users(institucion_id=None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Audit actor resolution failed: %s", exc)
        return logs
    by_id = {u.get("external_auth_id"): u for u in users if u.get("external_auth_id")}
    enriched: list[dict] = []
    for log in logs:
        actor = by_id.get(log.get("external_auth_id")) or {}
        enriched.append(
            {
                **log,
                "actor_email": actor.get("email"),
                "actor_nombre": actor.get("full_name"),
            }
        )
    return enriched
