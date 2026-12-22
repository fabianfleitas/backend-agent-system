"""Servicio de configuración de la institución propia (admin institucional).

Permite al ADMIN de una institución leer y actualizar los datos de contacto y
perfil de **su** institución (`auth.institucion_id`). El platform admin no usa
este servicio: gestiona cualquier institución vía `/api/platform/institutions`.
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.security import AuthContext
from app.repositories.institutions_repository import InstitutionsRepository


class InstitutionService:
    """Fachada de lectura/actualización de la institución del actor."""

    def __init__(self, repo: Optional[InstitutionsRepository] = None) -> None:
        self.repo = repo or InstitutionsRepository()

    def get_profile(self, auth: AuthContext) -> Optional[dict]:
        """Retorna la fila de la institución del actor o `None` si no tiene/no existe."""
        if auth.is_platform_admin or not auth.institucion_id:
            return None
        return self.repo.get_institucion(auth.institucion_id)

    def update_profile(self, auth: AuthContext, **campos: Any) -> Optional[dict]:
        """Actualiza solo los campos enviados de la institución del actor.

        Lanza `InstitutionCodeConflictError` si el código ya está en uso.
        Retorna la fila actualizada o `None` si la institución no existe.
        """
        if auth.is_platform_admin or not auth.institucion_id:
            return None
        return self.repo.update_institucion(auth.institucion_id, **campos)
