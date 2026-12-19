"""Servicio de plantillas de correo (globales e institucionales).

Responsabilidades:
- Resolver el alcance (`scope`) según el tipo de actor: un platform admin opera
  sobre plantillas globales (`institucion_id=None`); un admin institucional
  opera sobre plantillas de su propia institución.
- Listar, crear, actualizar y desactivar (soft-delete) plantillas respetando el
  aislamiento por institución.

Invariantes:
- Un admin institucional nunca puede ver ni modificar plantillas de otra
  institución ni las globales: `_get_owned` devuelve `None` (la ruta lo traduce
  a 404).
- La desactivación es lógica (`activo=false`), no borrado físico.
- Las plantillas institucionales tienen precedencia sobre las globales al
  resolverse por código en el envío de correos (ver NotificationService).
"""
from __future__ import annotations

from typing import Optional

from app.core.security import AuthContext
from app.repositories.email_template_repository import EmailTemplateRepository


class EmailTemplateService:
    """CRUD de plantillas de correo con alcance global o institucional."""

    def __init__(self, repository: Optional[EmailTemplateRepository] = None) -> None:
        # Inyección opcional para pruebas.
        self.repository = repository or EmailTemplateRepository()

    def _scope(self, auth: AuthContext) -> Optional[int]:
        """institucion_id destino: None = global (platform), inst = institucional."""
        # Si no hay institución ni es platform admin, no tiene alcance válido:
        # se devuelve None y las operaciones de listado devuelven vacío / el
        # repositorio recibirá None según corresponda.
        if auth.institucion_id is None and not auth.is_platform_admin:
            return None
        # Platform admin gestiona únicamente plantillas globales (institucion_id NULL).
        return None if auth.is_platform_admin else auth.institucion_id

    def list(self, auth: AuthContext) -> list[dict]:
        """Lista plantillas visibles para el actor autenticado.

        - Platform admin: plantillas globales.
        - Admin institucional: plantillas de su institución.
        - Sin membresía ni rol de plataforma: lista vacía.
        """
        scope = self._scope(auth)
        if scope is None:
            if auth.is_platform_admin:
                return self.repository.list_global()
            return []
        return self.repository.list_by_institution(scope)

    def create(self, auth: AuthContext, payload) -> dict:
        """Crea una plantilla en el alcance del actor (global o institucional).

        Efecto secundario: inserta en Supabase. El `institucion_id` se deriva del
        auth, no del payload, para evitar que un admin cree plantillas de otra
        institución.
        """
        scope = self._scope(auth)
        return self.repository.create(
            institucion_id=scope,
            codigo=payload.codigo,
            nombre=payload.nombre,
            asunto=payload.asunto,
            contenido_html=payload.contenido_html,
            contenido_texto=payload.contenido_texto,
            activo=payload.activo,
        )

    def _get_owned(self, auth: AuthContext, template_id: int) -> Optional[dict]:
        """Devuelve la plantilla solo si el actor tiene permiso sobre ella.

        Platform admin puede gestionar cualquier plantilla; un admin
        institucional solo las de su misma institución. Retorna `None` si no
        existe o no pertenece al alcance (se interpreta como 404).
        """
        template = self.repository.get_by_id(template_id)
        if not template:
            return None
        if auth.is_platform_admin:
            return template
        if template.get("institucion_id") != auth.institucion_id:
            return None
        return template

    def update(self, auth: AuthContext, template_id: int, payload) -> Optional[dict]:
        """Actualiza una plantilla si pertenece al alcance del actor.

        Retorna la plantilla actualizada o `None` si no existe/no es accesible.
        """
        if not self._get_owned(auth, template_id):
            return None
        return self.repository.update(
            template_id,
            codigo=payload.codigo,
            nombre=payload.nombre,
            asunto=payload.asunto,
            contenido_html=payload.contenido_html,
            contenido_texto=payload.contenido_texto,
            activo=payload.activo,
        )

    def deactivate(self, auth: AuthContext, template_id: int) -> Optional[dict]:
        """Desactiva lógicamente una plantilla (`activo=false`).

        Retorna la plantilla resultante o `None` si no existe/no es accesible.
        """
        if not self._get_owned(auth, template_id):
            return None
        return self.repository.deactivate(template_id)
