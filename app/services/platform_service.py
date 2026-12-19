"""Servicio de administración global de la plataforma (`/api/platform/*`).

Responsabilidades:
- Gestionar instituciones (alta, edición, desactivación lógica).
- Gestionar planes de billing (alta, edición, desactivación lógica).
- Administrar membresías institucionales, usuarios y platform admins.
- Exponer métricas y logs de auditoría con alcance global (todas las
  instituciones) mediante `AdminService`/`AuditRepository`.

Invariantes:
- Solo se invoca detrás del guard `require_platform_admin()` en las rutas; este
  servicio no re-valida el rol pero opera con alcance global (no filtra por
  institución).
- Todas las bajas son soft-delete (desactivación), nunca borrado físico.
- `create_user` exige que el usuario no exista y que la institución (si se pasa)
  exista; crea `app_users` con rol legado `STUDENT` y opcionalmente la membresía
  en un solo llamado.
- `grant_platform_admin` es idempotente-negativo: falla si el usuario no existe
  o ya es platform admin activo.
"""
from __future__ import annotations

from typing import Optional

from app.core.security import AuthContext
from app.repositories.institutions_repository import InstitutionsRepository
from app.repositories.audit_repository import AuditRepository
from app.repositories.billing_repository import BillingRepository
from app.repositories.users_repository import UsersRepository
from app.services.admin_service import AdminService
from app.schemas.common import UserOut
from app.services.admin_service import _parse_datetime, _role_out


class PlatformService:
    """Fachada de operaciones de administración global sobre repositorios."""

    def __init__(
        self,
        institutions_repo: Optional[InstitutionsRepository] = None,
        audit_repo: Optional[AuditRepository] = None,
        admin_service: Optional[AdminService] = None,
        billing_repo: Optional[BillingRepository] = None,
        users_repository: Optional[UsersRepository] = None,
    ) -> None:
        # Dependencias inyectables para pruebas.
        self.institutions_repo = institutions_repo or InstitutionsRepository()
        self.audit_repo = audit_repo or AuditRepository()
        self.admin_service = admin_service or AdminService()
        self.billing_repo = billing_repo or BillingRepository()
        self.users_repository = users_repository or UsersRepository()

    def list_institutions(self, activo: bool = True) -> list[dict]:
        """Lista instituciones; por defecto solo las activas."""
        return self.institutions_repo.list_instituciones(activo=activo)

    def get_institution(self, institucion_id: int) -> Optional[dict]:
        """Obtiene una institución por id o `None` si no existe."""
        return self.institutions_repo.get_institucion(institucion_id)

    def create_institution(self, **campos) -> dict:
        """Crea una institución con los campos recibidos; retorna la fila creada."""
        return self.institutions_repo.create_institucion(**campos)

    def update_institution(self, institucion_id: int, **campos) -> Optional[dict]:
        """Actualiza campos de una institución; retorna la fila o `None`."""
        return self.institutions_repo.update_institucion(institucion_id, **campos)

    def deactivate_institution(self, institucion_id: int) -> Optional[dict]:
        """Desactiva lógicamente una institución (`activo=false`)."""
        return self.institutions_repo.deactivate_institucion(institucion_id)

    def create_plan(self, **campos) -> dict:
        """Crea un plan de billing; retorna la fila creada."""
        return self.billing_repo.create_plan(**campos)

    def update_plan(self, plan_id: int, **campos) -> Optional[dict]:
        """Actualiza un plan de billing; retorna la fila o `None`."""
        return self.billing_repo.update_plan(plan_id, **campos)

    def deactivate_plan(self, plan_id: int) -> Optional[dict]:
        """Desactiva lógicamente un plan de billing."""
        return self.billing_repo.deactivate_plan(plan_id)

    def list_members(self, institucion_id: int) -> list[dict]:
        """Lista los miembros de una institución."""
        return self.institutions_repo.list_members(institucion_id)

    def add_member(self, institucion_id: int, external_auth_id: str, tipo_miembro: str) -> dict:
        """Agrega (o reactiva) una membresía institucional con el tipo indicado."""
        from app.core.security import clear_auth_context_cache

        row = self.institutions_repo.add_member(institucion_id, external_auth_id, tipo_miembro)
        clear_auth_context_cache(external_auth_id)
        return row

    def deactivate_member(self, membre_id: int) -> dict:
        """Desactiva lógicamente una membresía por id de miembro."""
        from app.core.security import clear_auth_context_cache

        row = self.institutions_repo.deactivate_member(membre_id)
        clear_auth_context_cache((row or {}).get("external_auth_id"))
        return row

    def list_users(self, auth: Optional[AuthContext] = None) -> list:
        """Lista usuarios delegando en `AdminService` (sin filtro institucional en platform)."""
        return self.admin_service.list_users(auth)

    def create_user(
        self,
        external_auth_id: str,
        email: str,
        full_name: Optional[str] = None,
        institucion_id: Optional[int] = None,
        tipo_miembro: str = "ESTUDIANTE",
    ) -> UserOut:
        """Crea un usuario en `app_users` y opcionalmente su membresía institucional.

        Parámetros:
            external_auth_id: id del usuario en Supabase Auth (`auth.users.id`).
            email, full_name: datos de perfil.
            institucion_id: si se indica, crea también la membresía en esa institución.
            tipo_miembro: rol institucional (`ADMIN | SECRETARIA | ESTUDIANTE`).

        Retorna:
            `UserOut` con la membresía resuelta si se creó.

        Excepciones:
            ValueError si el usuario ya existe o la institución indicada no existe.

        Nota: escribe `role='STUDENT'` en `app_users` solo por compatibilidad de
        esquema (el rol efectivo es `institucion_miembros.tipo_miembro`).
        """
        existing = self.users_repository.get_user_by_external_auth_id(external_auth_id)
        if existing:
            raise ValueError("User already exists")
        user = self.users_repository.create_user(
            external_auth_id=external_auth_id,
            email=email,
            role="STUDENT",
            full_name=full_name,
        )
        membership = None
        if institucion_id is not None:
            inst = self.institutions_repo.get_institucion(institucion_id)
            if not inst:
                # Se valida antes de crear la membresía para no dejar referencia colgante.
                raise ValueError("Institution not found")
            self.institutions_repo.add_member(institucion_id, external_auth_id, tipo_miembro)
            membership = self.institutions_repo.get_active_membership(external_auth_id)
        return UserOut(
            external_auth_id=user["external_auth_id"],
            email=user.get("email"),
            full_name=user.get("full_name"),
            role=_role_out(user.get("role")),
            institucion_id=(membership or {}).get("institucion_id"),
            tipo_miembro=(membership or {}).get("tipo_miembro"),
            is_platform_admin=False,
            nombre_institucion=(membership or {}).get("nombre_institucion"),
            created_at=_parse_datetime(user["created_at"]),
            updated_at=_parse_datetime(user.get("updated_at") or user["created_at"]),
        )

    def deactivate_user(self, external_auth_id: str) -> bool:
        """Desactiva en cascada (soft) un usuario, su membresía y platform admin.

        Retorna `True` si la operación se completó en el repositorio.
        """
        from app.core.security import clear_auth_context_cache

        removed = self.users_repository.remove_user(external_auth_id)
        clear_auth_context_cache(external_auth_id)
        return removed

    def list_platform_admins(self) -> list[dict]:
        """Lista los administradores de plataforma."""
        return self.users_repository.list_platform_admins()

    def grant_platform_admin(self, external_auth_id: str) -> dict:
        """Concede rol de platform admin a un usuario existente.

        Retorna la fila upsert de `platform_admins`.

        Excepciones:
            ValueError si el usuario no existe o ya es platform admin activo.
        """
        user = self.users_repository.get_user_by_external_auth_id(external_auth_id)
        if not user:
            raise ValueError("User not found")
        admins = self.users_repository.list_platform_admins()
        for admin in admins:
            if admin.get("external_auth_id") == external_auth_id and admin.get("is_active") is not False:
                raise ValueError("User is already a platform admin")
        from app.core.security import clear_auth_context_cache

        row = self.users_repository.grant_platform_admin(external_auth_id)
        clear_auth_context_cache(external_auth_id)
        return row

    def revoke_platform_admin(self, external_auth_id: str) -> bool:
        """Revoca (soft) el rol de platform admin de un usuario."""
        from app.core.security import clear_auth_context_cache

        revoked = self.users_repository.revoke_platform_admin(external_auth_id)
        clear_auth_context_cache(external_auth_id)
        return revoked

    def get_metrics(self, auth: Optional[AuthContext] = None, **filters) -> object:
        """Obtiene métricas agregadas delegando en `AdminService` (scope global)."""
        return self.admin_service.get_metrics(auth, **filters)

    def list_audit_logs(
        self,
        auth: Optional[AuthContext] = None,
        desde: Optional[str] = None,
        hasta: Optional[str] = None,
        modelo: Optional[str] = None,
        **filters,
    ) -> list[dict]:
        """Lista logs de auditoría de todas las instituciones y los filtra.

        Obtiene los logs globales (`institucion_id=None` en el filtro de
        repositorio) y aplica los filtros de fecha, modelo y adicionales con
        `audit_service.filter_audit_logs`.
        """
        from app.services.audit_service import filter_audit_logs

        logs = self.audit_repo.list_audit_logs(institucion_id=None)
        return filter_audit_logs(logs, desde=desde, hasta=hasta, modelo=modelo, **filters)
