"""Repositorio de instituciones y membresías (tablas `instituciones`,
`institucion_miembros`, `platform_admins`).

Resuelve instituciones, su referencia de cliente Stripe, membresías activas
(un usuario pertenece como máximo a una institución activa) y la bandera de
platform admin. Las desactivaciones son lógicas (`activo=false` /
`is_active=false`), nunca borrado físico.

Reglas que no deben romperse:
- Un usuario no puede tener membresías activas en dos instituciones distintas
  (se valida en `add_member`, incluida la carrera por unicidad).
- `get_active_membership` asume membresía única; si hay duplicados históricos
  elige la más reciente (por `fecha_ingreso` desc) y deja warning.
- `is_platform_admin` solo considera filas con `is_active=true`.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from app.core.supabase import get_supabase_client

# Centinela para distinguir "campo no enviado" de `None` (limpiar el campo).
_UNSET: Any = object()


class InstitutionCodeConflictError(ValueError):
    """El `codigo` de institución ya está en uso (restricción UNIQUE)."""


def _is_unique_violation(exc: Exception) -> bool:
    """True si la excepción de Supabase/PostgREST corresponde a un UNIQUE violado."""
    code = getattr(exc, "code", None)
    if code == "23505":
        return True
    return "duplicate key" in str(exc).lower()


class InstitutionsRepository:
    """Acceso a `instituciones`, `institucion_miembros` y `platform_admins`."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def get_institucion(self, institucion_id: int) -> Optional[dict]:
        """Obtiene una institución por id; retorna la fila o `None`."""
        resp = self.client.table("instituciones").select("*").eq("id", institucion_id).limit(1).execute()
        return resp.data[0] if resp.data else None

    def update_stripe_customer_id(self, institucion_id: int, stripe_customer_id: str) -> Optional[dict]:
        """Asocia un `stripe_customer_id` a la institución; retorna la fila o `None`."""
        resp = (
            self.client.table("instituciones")
            .update({"stripe_customer_id": stripe_customer_id})
            .eq("id", institucion_id)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def create_institucion(
        self,
        nombre: str,
        codigo: Optional[str] = None,
        nombre_comercial: Optional[str] = None,
        ciudad: Optional[str] = None,
        pais: Optional[str] = None,
        direccion: Optional[str] = None,
        email_contacto: Optional[str] = None,
        telefono_contacto: Optional[str] = None,
    ) -> dict:
        """Crea una institución activa con los campos opcionales no nulos.

        Retorna la fila insertada.
        """
        payload: dict = {
            "nombre": nombre,
            "activo": True,
        }
        if codigo is not None:
            payload["codigo"] = codigo
        if nombre_comercial is not None:
            payload["nombre_comercial"] = nombre_comercial
        if ciudad is not None:
            payload["ciudad"] = ciudad
        if pais is not None:
            payload["pais"] = pais
        if direccion is not None:
            payload["direccion"] = direccion
        if email_contacto is not None:
            payload["email_contacto"] = email_contacto
        if telefono_contacto is not None:
            payload["telefono_contacto"] = telefono_contacto
        try:
            resp = self.client.table("instituciones").insert(payload).execute()
        except Exception as exc:  # noqa: BLE001
            if _is_unique_violation(exc):
                raise InstitutionCodeConflictError("Ya existe una institución con ese código") from exc
            raise
        return resp.data[0]

    def update_institucion(
        self,
        institucion_id: int,
        *,
        nombre: Any = _UNSET,
        codigo: Any = _UNSET,
        nombre_comercial: Any = _UNSET,
        ciudad: Any = _UNSET,
        pais: Any = _UNSET,
        direccion: Any = _UNSET,
        email_contacto: Any = _UNSET,
        telefono_contacto: Any = _UNSET,
    ) -> Optional[dict]:
        """Actualiza solo los campos enviados de una institución.

        Un campo omitido (centinela `_UNSET`) no se toca; `None` explícito limpia
        la columna (para campos opcionales). Lanza `InstitutionCodeConflictError`
        si el `codigo` ya existe. Si no hay cambios retorna la fila actual sin
        escribir; devuelve la fila actualizada o `None` si no existe.
        """
        campos = {
            "nombre": nombre,
            "codigo": codigo,
            "nombre_comercial": nombre_comercial,
            "ciudad": ciudad,
            "pais": pais,
            "direccion": direccion,
            "email_contacto": email_contacto,
            "telefono_contacto": telefono_contacto,
        }
        payload = {k: v for k, v in campos.items() if v is not _UNSET}
        if not payload:
            return self.get_institucion(institucion_id)
        payload["updated_at"] = datetime.now(timezone.utc).isoformat()
        try:
            resp = (
                self.client.table("instituciones")
                .update(payload)
                .eq("id", institucion_id)
                .execute()
            )
        except Exception as exc:  # noqa: BLE001
            if _is_unique_violation(exc):
                raise InstitutionCodeConflictError("Ya existe una institución con ese código") from exc
            raise
        return resp.data[0] if resp.data else None

    def deactivate_institucion(self, institucion_id: int) -> Optional[dict]:
        """Soft-deactivate de institución (`activo=false`); no borra físicamente."""
        resp = (
            self.client.table("instituciones")
            .update({"activo": False})
            .eq("id", institucion_id)
            .execute()
        )
        return resp.data[0] if resp.data else None

    def get_by_customer_id(self, stripe_customer_id: str) -> Optional[dict]:
        """Busca una institución por su `stripe_customer_id` (webhooks Stripe)."""
        resp = self.client.table("instituciones").select("*").eq("stripe_customer_id", stripe_customer_id).limit(1).execute()
        return resp.data[0] if resp.data else None

    def list_instituciones(self, activo: bool = True) -> list[dict]:
        """Lista instituciones filtrando por `activo` (por defecto activas), ordenadas por nombre."""
        q = self.client.table("instituciones").select("*").eq("activo", activo).order("nombre")
        resp = q.execute()
        return list(resp.data or [])

    def get_active_membership(self, external_auth_id: str) -> Optional[dict]:
        """Devuelve la membresía activa del usuario en una institución.

        Considera activas las filas con `activo=true` y `fecha_salida` NULL,
        ordenadas por `fecha_ingreso` desc. Si hubiera duplicados históricos,
        elige la más reciente y registra un warning. Retorna un dict con
        `institucion_id`, `tipo_miembro` y `nombre_institucion`, o `None`.
        """
        # una sola membresía activa por usuario (membresía única)
        # Intentar determinista: si hay >1 (por datos históricos), usar la más reciente y loggear
        resp = (
            self.client.table("institucion_miembros")
            .select("*, instituciones(nombre) as nombre_institucion")
            .eq("external_auth_id", external_auth_id)
            .eq("activo", True)
            .is_("fecha_salida", None)
            .order("fecha_ingreso", desc=True)
            .execute()
        )
        rows = resp.data or []
        if len(rows) > 1:
            import logging
            logging.getLogger(__name__).warning(
                "Duplicate active memberships for %s: %d found; using most recent (id=%s, inst=%s)",
                external_auth_id, len(rows), rows[0].get("id"), rows[0].get("institucion_id"),
            )
        if rows:
            row = rows[0]
            # Normaliza el nombre de la institución venga embebido como alias o como objeto.
            return {
                "institucion_id": row.get("institucion_id"),
                "tipo_miembro": row.get("tipo_miembro"),
                "nombre_institucion": row.get("nombre_institucion") or row.get("instituciones", {}).get("nombre"),
            }
        return None

    def is_platform_admin(self, external_auth_id: str) -> bool:
        """Indica si el usuario es platform admin activo (`is_active=true`)."""
        resp = (
            self.client.table("platform_admins")
            .select("*")
            .eq("external_auth_id", external_auth_id)
            .eq("is_active", True)
            .limit(1)
            .execute()
        )
        return bool(resp.data and resp.data[0])

    def list_members(self, institucion_id: int) -> list[dict]:
        """Lista las membresías activas de la institución con datos básicos del usuario."""
        resp = (
            self.client.table("institucion_miembros")
            .select("*, app_users(email, full_name)")
            .eq("institucion_id", institucion_id)
            .eq("activo", True)
            .execute()
        )
        return list(resp.data or [])

    def add_member(self, institucion_id: int, external_auth_id: str, tipo_miembro: str) -> dict:
        """Agrega una membresía activa o devuelve la existente en la misma institución.

        Lanza `ValueError` si el usuario ya tiene membresía activa en otra
        institución (regla de membresía única). Si el insert choca con una
        restricción de unicidad (carrera concurrente), reintenta lectura y
        devuelve la fila propia o lanza `ValueError` si pertenece a otra.
        """
        # Regla: un usuario no debe pertenecer a varias instituciones simultáneamente
        existing = self.client.table("institucion_miembros").select("*").eq("external_auth_id", external_auth_id).eq("activo", True).execute()
        for row in (existing.data or []):
            if row.get("institucion_id") != institucion_id:
                raise ValueError("User already has active membership in another institution")
            # Si ya es miembro activo de esta misma institución, no duplicar
            if row.get("institucion_id") == institucion_id:
                return row
        try:
            resp = (
                self.client.table("institucion_miembros")
                .insert({
                    "institucion_id": institucion_id,
                    "external_auth_id": external_auth_id,
                    "tipo_miembro": tipo_miembro,
                    "activo": True,
                })
                .execute()
            )
            return resp.data[0]
        except Exception as exc:
            # Capturar violación de unicidad DB como defensa adicional
            msg = str(exc).lower()
            if "unique" in msg or "constraint" in msg or "duplicate" in msg or "institution" in msg:
                # Intentar leer si ya existía (race)
                existing_after = self.client.table("institucion_miembros").select("*").eq("external_auth_id", external_auth_id).eq("activo", True).execute()
                for row in (existing_after.data or []):
                    if row.get("institucion_id") == institucion_id:
                        return row
                raise ValueError("User already has active membership in another institution") from exc
            raise

    def deactivate_member(self, membre_id: int) -> dict:
        """Soft-delete de membresía (`activo=false`, `fecha_salida='now()'`).

        Retorna la fila actualizada o `{}` si no existía.
        """
        resp = (
            self.client.table("institucion_miembros")
            .update({"activo": False, "fecha_salida": "now()"})
            .eq("id", membre_id)
            .execute()
        )
        return resp.data[0] if resp.data else {}
