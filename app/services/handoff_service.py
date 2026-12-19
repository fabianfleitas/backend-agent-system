"""Servicio de derivación a operador humano (escalamiento / handoff).

Responsabilidades:
- Decidir si una consulta debe escalarse según configuración por institución:
  guard de dominio fuera de alcance, fallo del LLM o frustración detectada por
  palabras clave (precedencia institucional > global > `.env` vía `ConfigService`).
- Crear el escalamiento reutilizando la tabla `notificaciones` (tipo SYSTEM,
  canal IN_APP, destinatario SECRETARIA) con el workflow PENDING/RESOLVED en
  `datos` jsonb.
- Resolver escalamientos (marcar RESOLVED con quién y cuándo) y listarlos por
  institución.

Invariantes:
- Idempotencia: la clave `handoff:{audit_id}` evita duplicar escalamientos si el
  mismo audit se procesa dos veces; si ya existe, se devuelve el existente.
- Aislamiento: los escalamientos se consultan siempre filtrados por
  `institucion_id`.
- El fallo al persistir un escalamiento se registra y devuelve `None` (fallo
  suave), sin romper la respuesta al usuario.
- La resolución actualiza `datos` del workflow sin borrar el registro.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from app.core.config import settings
from app.repositories.notifications_repository import NotificationsRepository
from app.services.config_service import ConfigService

logger = logging.getLogger(__name__)

WORKFLOW_PENDING = "PENDING"
WORKFLOW_RESOLVED = "RESOLVED"
WORKFLOW_CANCELLED = "CANCELLED"

RECIPIENT_LABEL = "SECRETARIA"


class HandoffService:
    """Derivación a operador humano (RF-06) reutilizando la tabla `notificaciones`.

    Se modela como notificación `tipo='SYSTEM'`, `canal='IN_APP'`, con el flujo
    de trabajo (PENDING/RESOLVED) en `datos.workflow_estado`. No requiere cambios
    de esquema.
    """

    def __init__(
        self,
        notifications_repo: Optional[NotificationsRepository] = None,
        config_service: Optional[ConfigService] = None,
    ) -> None:
        # Repo lazy: no construye el cliente Supabase hasta que se persiste.
        self.notifications_repo = notifications_repo
        self.config_service = config_service or ConfigService()

    def _repo(self) -> NotificationsRepository:
        """Instancia `NotificationsRepository` de forma perezosa (primera persistencia)."""
        if self.notifications_repo is None:
            self.notifications_repo = NotificationsRepository()
        return self.notifications_repo

    def enabled(self, institucion_id: Optional[int]) -> bool:
        """Indica si el handoff está habilitado para la institución."""
        # Precedencia: config_parametros institución > global > .env (settings).
        return self.config_service.get_bool(
            "handoff_enabled", institucion_id, settings.handoff_enabled
        )

    def should_escalate(
        self,
        message: str,
        institucion_id: Optional[int],
        guard_triggered: bool = False,
        llm_failed: bool = False,
    ) -> Optional[str]:
        """Devuelve el motivo de escalamiento o None si no corresponde.

        Evalúa en orden de prioridad:
        1. `DOMAIN_OUT_OF_SCOPE` si el guard bloqueó la consulta y el trigger está ON.
        2. `LLM_FAILURE` si falló el LLM y el trigger está ON.
        3. `FRUSTRATION` si se detectan palabras clave y la detección está ON.

        Parámetros:
            message: texto de la consulta/usuario para heurística de frustración.
            institucion_id: scope de configuración.
            guard_triggered: indica que el guard de dominio se activó.
            llm_failed: indica que la generación LLM falló.

        Retorna:
            Motivo como string o `None` si el handoff está deshabilitado o no aplica.
        """
        if not self.enabled(institucion_id):
            return None
        if guard_triggered and self.config_service.get_bool(
            "handoff_trigger_on_guard", institucion_id, settings.handoff_trigger_on_guard
        ):
            return "DOMAIN_OUT_OF_SCOPE"
        if llm_failed and self.config_service.get_bool(
            "handoff_trigger_on_llm_failure",
            institucion_id,
            settings.handoff_trigger_on_llm_failure,
        ):
            return "LLM_FAILURE"
        if self.config_service.get_bool(
            "handoff_frustration_enabled",
            institucion_id,
            settings.handoff_frustration_enabled,
        ) and self._detect_frustration(message):
            return "FRUSTRATION"
        return None

    def create_escalation(
        self,
        *,
        institucion_id: Optional[int],
        conversacion_id: int,
        mensaje_id: int,
        audit_id: str,
        external_auth_id: str,
        motivo: str,
        resumen: str,
    ) -> Optional[dict]:
        """Crea una notificación de escalamiento con workflow PENDING.

        Idempotente por `handoff:{audit_id}`: si ya existe un escalamiento para
        ese audit, lo retorna sin crear otro.

        Efectos secundarios: escritura en `notificaciones` (Supabase). Si la
        persistencia falla se loguea y retorna `None` (no rompe el flujo de chat).

        Retorna:
            La fila creada/existente o `None` si no se pudo persistir.
        """
        clave = f"handoff:{audit_id}"
        # Idempotencia: un mismo audit no debe generar dos escalamientos.
        existing = self._repo().get_by_idempotency(clave)
        if existing:
            return existing
        # Workflow embebido en `datos` jsonb para evitar cambios de esquema.
        datos = {
            "escalamiento": True,
            "motivo": motivo,
            "resumen": resumen,
            "conversacion_id": conversacion_id,
            "mensaje_id": mensaje_id,
            "audit_id": audit_id,
            "external_auth_id": external_auth_id,
            "workflow_estado": WORKFLOW_PENDING,
            "resolved_by": None,
            "resolved_at": None,
        }
        payload = {
            "institucion_id": institucion_id,
            "tipo": "SYSTEM",
            "canal": "IN_APP",
            "destinatario": RECIPIENT_LABEL,
            "asunto": f"Escalamiento: {motivo}",
            # El contenido se trunca para respetar límites de la columna.
            "contenido": (resumen or "")[:2000],
            "estado": "PENDING",
            "clave_idempotencia": clave,
            "datos": datos,
        }
        try:
            return self._repo().create(payload)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Escalation persist failed audit_id=%s motivo=%s error=%s",
                audit_id,
                motivo,
                exc,
            )
            return None

    def resolve_escalation(
        self,
        notification_id: int,
        resolved_by: str,
    ) -> Optional[dict]:
        """Marca un escalamiento como RESOLVED registrando operador y timestamp UTC.

        Retorna la notificación actualizada o `None` si no existe. Actualiza solo
        `datos` (workflow), sin eliminar la fila.
        """
        repo = self._repo()
        current = repo.get_by_id(notification_id)
        if not current:
            return None
        # Se copia el dict para no mutar la estructura original (aunque local).
        datos = dict(current.get("datos") or {})
        datos["workflow_estado"] = WORKFLOW_RESOLVED
        datos["resolved_by"] = resolved_by
        datos["resolved_at"] = datetime.now(timezone.utc).isoformat()
        return repo.update_datos(notification_id, datos)

    def list_escalamientos(
        self,
        institucion_id: int,
        workflow_estado: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """Lista escalamientos paginados de una institución.

        Permite filtrar por `workflow_estado` (p. ej. PENDING/RESOLVED) y
        garantiza aislamiento por `institucion_id`.
        """
        return self._repo().list_escalamientos(
            institucion_id=institucion_id,
            workflow_estado=workflow_estado,
            limit=limit,
            offset=offset,
        )

    @staticmethod
    def _detect_frustration(text: str) -> bool:
        """Heurística simple: detecta si el texto contiene alguna palabra clave de frustración.

        Las palabras clave se leen de `settings.handoff_frustration_keywords`
        (lista separada por comas) y se comparan en minúsculas por subcadena.
        """
        lowered = (text or "").lower()
        keywords = [k.strip() for k in settings.handoff_frustration_keywords.split(",") if k.strip()]
        return any(kw in lowered for kw in keywords)
