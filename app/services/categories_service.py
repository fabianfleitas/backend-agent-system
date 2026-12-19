"""Servicio de categorías documentales (globales e institucionales).

Responsabilidades:
- CRUD de categorías con aislamiento por institución y visibilidad de
  categorías globales (`institucion_id NULL`).
- Auditar cada operación de gestión (`CATEGORY_CREATE/UPDATE/DEACTIVATE`)
  mediante `audit_service.record_action`, incluyendo estado antes/después.
- La desactivación es lógica (soft-delete, `activo=false`).

Reglas de alcance:
- Platform admin gestiona solo categorías globales (`institucion_id=None`) y
  las ve únicamente a ellas.
- Admin institucional opera sobre su institución y, al listar/consultar, ve la
  fusión global + institucional con precedencia institucional por nombre
  (case-insensitive) resuelta en el repositorio.
- Un actor sin institución ni rol de plataforma no puede crear/editar/listar.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import HTTPException
from app.core.security import AuthContext
from app.repositories.categories_repository import CategoriesRepository

logger = logging.getLogger(__name__)


def _log_audit_action(
    action: str,
    auth: AuthContext,
    detalle: Optional[str] = None,
    *,
    entidad: Optional[str] = None,
    entidad_id: Optional[object] = None,
    antes: Optional[dict] = None,
    despues: Optional[dict] = None,
) -> None:
    """Registra una acción de gestión en `audit_logs` mediante `audit_service`.

    Import diferido de `record_action` para evitar ciclos de importación. Actúa
    como efecto secundario de auditoría (no retorna valor).
    """
    from app.services.audit_service import record_action

    record_action(
        action,
        auth,
        entidad=entidad,
        entidad_id=entidad_id,
        antes=antes,
        despues=despues,
        detalle=detalle,
    )


class CategoriesService:
    """Gestiona categorías documentales y registra su auditoría."""

    def __init__(self, repository: Optional[CategoriesRepository] = None) -> None:
        # Repositorio inyectable para pruebas.
        self.repository = repository or CategoriesRepository()

    def create(self, auth: AuthContext, nombre: str, descripcion: Optional[str] = None) -> dict:
        """Crea una categoría en el alcance del actor.

        Platform admin crea una categoría global; admin institucional la crea en
        su institución (`auth.institucion_id`). Efectos secundarios: inserción y
        auditoría `CATEGORY_CREATE`.

        Excepciones:
            HTTPException(403) si el actor no tiene institución ni es platform admin.
        """
        if auth.institucion_id is None and not auth.is_platform_admin:
            raise HTTPException(status_code=403, detail="Institution membership required")
        created = self.repository.create(auth.institucion_id, nombre, descripcion)
        _log_audit_action(
            "CATEGORY_CREATE",
            auth,
            f"categoria_id={created.get('id')} nombre={nombre}",
            entidad="categoria",
            entidad_id=created.get("id"),
            despues={"nombre": nombre, "descripcion": descripcion, "activo": True},
        )
        return created

    def update(self, auth: AuthContext, categoria_id: int, nombre: Optional[str] = None, descripcion: Optional[str] = None) -> Optional[dict]:
        """Actualiza una categoría existente y audita el cambio (antes/después).

        Lee el estado previo de forma best-effort para registrar `antes`; si esa
        lectura falla, la actualización continúa igual.

        Retorna la categoría actualizada o `None` si no existe/no pertenece al
        alcance del actor (la ruta responde 404).

        Excepciones:
            HTTPException(403) si el actor no tiene alcance válido.
        """
        if auth.institucion_id is None and not auth.is_platform_admin:
            raise HTTPException(status_code=403, detail="Institution membership required")
        before = None
        try:
            before = self.get_by_id(auth, categoria_id)
        except Exception:  # noqa: BLE001
            # Snapshot previo solo para auditoría; no debe bloquear el update.
            before = None
        updated = self.repository.update(categoria_id, auth.institucion_id, nombre=nombre, descripcion=descripcion)
        _log_audit_action(
            "CATEGORY_UPDATE",
            auth,
            f"categoria_id={categoria_id}",
            entidad="categoria",
            entidad_id=categoria_id,
            antes={"nombre": before.get("nombre"), "descripcion": before.get("descripcion")} if isinstance(before, dict) else None,
            despues={"nombre": (updated or {}).get("nombre", nombre), "descripcion": (updated or {}).get("descripcion", descripcion)},
        )
        return updated

    def deactivate(self, auth: AuthContext, categoria_id: int) -> Optional[dict]:
        """Desactiva lógicamente una categoría (`activo=false`) y audita la acción.

        No borra físicamente la fila. Retorna el resultado del repositorio o
        `None` si no se pudo desactivar (inexistente/fuera de alcance).

        Excepciones:
            HTTPException(403) si el actor no tiene alcance válido.
        """
        if auth.institucion_id is None and not auth.is_platform_admin:
            raise HTTPException(status_code=403, detail="Institution membership required")
        result = self.repository.deactivate(categoria_id, auth.institucion_id)
        _log_audit_action(
            "CATEGORY_DEACTIVATE",
            auth,
            f"categoria_id={categoria_id}",
            entidad="categoria",
            entidad_id=categoria_id,
            antes={"activo": True},
            despues={"activo": False},
        )
        return result

    def get_by_id(self, auth: AuthContext, categoria_id: int) -> Optional[dict]:
        """Obtiene una categoría por id respetando visibilidad y aislamiento.

        - Platform admin: búsqueda directa (solo categorías activas según repo).
        - Admin institucional: permite la categoría de su institución o una
          global (`get_by_id_with_global`).
        - Sin alcance: `None`.
        """
        if auth.institucion_id is None and not auth.is_platform_admin:
            return None
        # Platform admin opera en el scope global; institucional usa su id.
        institution_id = auth.institucion_id if not auth.is_platform_admin else None
        if institution_id is not None:
            return self.repository.get_by_id_with_global(categoria_id, institution_id)
        # Platform admin: direct lookup by id (repo filter activo=True applies)
        return self.repository.get_by_id_any(categoria_id)

    def list_by_institution(self, auth: AuthContext) -> list[dict]:
        """Lista las categorías visibles para el actor.

        - Platform admin: solo categorías globales.
        - Admin institucional: fusión globales + institucionales, con precedencia
          institucional por nombre (case-insensitive).
        - Sin alcance: lista vacía.
        """
        if auth.institucion_id is None and not auth.is_platform_admin:
            return []
        # Platform admin: gestiona las categorías globales.
        if auth.is_platform_admin:
            return self.repository.list_global()
        # Admin institucional: fusiona globales + institucionales, institucional prevalece.
        return self.repository.list_by_institution_and_global(auth.institucion_id)
