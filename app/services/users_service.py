"""Servicio de caso de uso del usuario autenticado actual (`/me`).

Responsabilidades:
- Leer o crear el registro del usuario en `app_users` a partir del contexto de
  autenticación (JWT de Supabase Auth).
- Actualizar el nombre completo del usuario actual.
- Componer la salida `UserOut` incluyendo membresía institucional activa y flag
  de administrador de plataforma.

Invariantes:
- `external_auth_id` es el identificador estable del usuario (mapea a
  `auth.users.id` en Supabase); el aislamiento por usuario se basa en él.
- `app_users.role` está deprecado como fuente de autorización; solo se expone
  mapeado en `UserOut` por compatibilidad con el frontend.
- La institución y el tipo de miembro provienen de `institucion_miembros`
  (membresía activa), no de `app_users`.
"""
from __future__ import annotations

from datetime import datetime
import logging
import re
from typing import Optional

from app.core.security import AuthContext
from app.repositories.users_repository import UsersRepository
from app.schemas.common import UserOut, UserRole

logger = logging.getLogger(__name__)


class UsersService:
    """Orquesta el perfil del usuario actual contra `UsersRepository`."""

    def __init__(self, repository: Optional[UsersRepository] = None) -> None:
        # Inyección opcional del repositorio para pruebas; por defecto usa Supabase.
        self.repository = repository or UsersRepository()

    def get_or_create_current_user(self, auth: AuthContext) -> UserOut:
        """Devuelve el usuario actual, creándolo en `app_users` si aún no existe.

        Parámetros:
            auth: contexto autenticado (contiene `external_auth_id`).

        Retorna:
            `UserOut` con datos del usuario y su membresía institucional activa.
        """
        user = self.repository.get_or_create_user(auth)
        return self._user_out(user, auth)

    def update_current_user(self, auth: AuthContext, full_name: Optional[str] = None) -> UserOut:
        """Actualiza el nombre del usuario actual.

        Si el usuario todavía no existe en `app_users`, lo crea para mantener la
        consistencia (upsert lógico) y devuelve `UserOut`.
        """
        user = self.repository.update_user(auth.external_auth_id, full_name=full_name)
        if not user:
            # No existía fila previa: se crea para no fallar un PUT /me inicial.
            user = self.repository.get_or_create_user(auth)
        return self._user_out(user, auth)

    def _user_out(self, user: dict, auth: AuthContext) -> UserOut:
        """Compone `UserOut` resolviendo membresía institucional y rol de plataforma.

        La membresía se consulta aparte porque vive en `institucion_miembros` y
        define `institucion_id`/`tipo_miembro`; `is_platform_admin` proviene de
        `platform_admins`.
        """
        # Resolver membresía institucional para completar UserOut
        # Import local para evitar dependencia circular entre repositorios/servicios.
        from app.repositories.institutions_repository import InstitutionsRepository
        inst_repo = InstitutionsRepository()
        membership = inst_repo.get_active_membership(auth.external_auth_id)
        suscripcion_estado: Optional[str] = None
        suscripcion_vigente = False
        if membership and membership.get("institucion_id") is not None:
            try:
                from app.services.subscription_access import get_institution_subscription_access

                suscripcion_estado, suscripcion_vigente = get_institution_subscription_access(
                    membership["institucion_id"]
                )
            except Exception:  # noqa: BLE001 - /me no debe fallar por la suscripción
                logger.warning(
                    "No se pudo resolver la suscripción de la institución %s",
                    membership.get("institucion_id"),
                )
        return UserOut(
            external_auth_id=user["external_auth_id"],
            email=user.get("email"),
            full_name=user.get("full_name"),
            # `role` de app_users es legado y solo se expone mapeado.
            role=_role_out(user.get("role")),
            institucion_id=membership.get("institucion_id") if membership else None,
            tipo_miembro=membership.get("tipo_miembro") if membership else None,
            nombre_institucion=membership.get("nombre_institucion") if membership else None,
            is_platform_admin=inst_repo.is_platform_admin(auth.external_auth_id),
            suscripcion_estado=suscripcion_estado,
            suscripcion_vigente=suscripcion_vigente,
            created_at=_parse_datetime(user["created_at"]),
            updated_at=_parse_datetime(user.get("updated_at") or user["created_at"]),
        )


def _role_out(role: Optional[str]) -> UserRole:
    """Mapea el rol legado de `app_users` al enum `UserRole` de salida.

    Cualquier valor desconocido o vacío cae a `STUDENT` por compatibilidad.
    """
    mapping = {"ADMIN": UserRole.ADMIN, "STAFF": UserRole.STAFF, "STUDENT": UserRole.STUDENT}
    return mapping.get(role or "", UserRole.STUDENT)


def _parse_datetime(value: str | datetime) -> datetime:
    """Normaliza timestamps de Supabase a `datetime` de Python.

    Acepta un `datetime` ya construido o una cadena ISO. Convierte el sufijo
    `Z` a `+00:00` y rellena/recorta la fracción de segundos a 6 dígitos, porque
    Postgres puede devolver microsegundos con distinta longitud y
    `datetime.fromisoformat` es estricto al respecto.
    """
    if isinstance(value, datetime):
        return value
    normalized = value.replace("Z", "+00:00")
    match = re.search(r"\.(\d+)([+-]\d{2}:\d{2})$", normalized)
    if match:
        fraction, offset = match.groups()
        normalized = normalized.replace(f".{fraction}{offset}", f".{fraction.ljust(6, '0')[:6]}{offset}")
    return datetime.fromisoformat(normalized)
