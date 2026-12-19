"""Repositorio de parámetros de configuración (tabla `config_parametros`).

Administra pares clave/valor activos con ámbito global (`institucion_id` NULL)
o institucional. La resolución de un parámetro aplica la precedencia
institucional > global (override por institución).

Reglas que no deben romperse:
- `get_param` no puede usar `limit(1)`: PostgREST podría devolver el global y
  ocultar el override institucional; se resuelve en memoria con precedencia.
- Para filas globales el UNIQUE con NULL no aplica, por lo que el upsert
  global se implementa como update por id o insert.
- Las filas desactivadas (`activo=false`) se excluyen de las lecturas.
"""
from __future__ import annotations

from typing import Optional, List, Any

from app.core.supabase import get_supabase_client


class ConfigParametersRepository:
    """Acceso a la tabla `config_parametros` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente Supabase central.
        self.client = client or get_supabase_client()

    def get_param(self, clave: str, institucion_id: Optional[int] = None) -> Optional[dict]:
        """Resuelve un parámetro activo por clave con precedencia institucional.

        Si `institucion_id` está presente y existe una fila de esa institución,
        la devuelve; en caso contrario retorna la fila global. Retorna `None`
        si no hay coincidencia activa.
        """
        # Precedencia: institucional exacto y, si no, global (institucion_id NULL).
        # No usar LIMIT 1: el orden de PostgREST puede devolver primero el global
        # y ocultar el override institucional.
        query = (
            self.client.table("config_parametros")
            .select("*")
            .eq("clave", clave)
            .eq("activo", True)
        )
        response = query.execute()
        rows = response.data or []
        if institucion_id is not None:
            for row in rows:
                if row.get("institucion_id") == institucion_id:
                    return row
        for row in rows:
            if row.get("institucion_id") is None:
                return row
        return None

    def set_param(
        self,
        clave: str,
        valor: str,
        tipo: str = "string",
        institucion_id: Optional[int] = None,
        descripcion: Optional[str] = None,
    ) -> Optional[dict]:
        """Crea o actualiza un parámetro activo y editable desde dashboard.

        Para ámbito institucional hace `upsert` por la clave única
        (`institucion_id,clave`). Para ámbito global busca la fila global y
        actualiza por id o inserta si no existe. Retorna la fila resultante.
        """
        payload = {
            "clave": clave,
            "valor": str(valor),
            "tipo": tipo,
            "institucion_id": institucion_id,
            "descripcion": descripcion,
            "editable_desde_dashboard": True,
            "activo": True,
        }
        # PostgREST espera `on_conflict=col1,col2` (sin paréntesis).
        # Para filas globales (institucion_id NULL) el UNIQUE no aplica
        # (NULLs distintos), por lo que se actualiza por id si ya existe.
        if institucion_id is None:
            existing = self.get_param(clave, None)
            if existing is not None and existing.get("institucion_id") is None:
                response = (
                    self.client.table("config_parametros")
                    .update(payload)
                    .eq("id", existing["id"])
                    .execute()
                )
            else:
                response = self.client.table("config_parametros").insert(payload).execute()
            return response.data[0] if response.data else None

        response = self.client.table("config_parametros").upsert(
            payload, on_conflict="institucion_id,clave"
        ).execute()
        return response.data[0] if response.data else None

    def list_params(self, institucion_id: Optional[int] = None) -> List[dict]:
        """Lista parámetros activos.

        Con `institucion_id` trae los de la institución más los globales
        (`institucion_id` NULL) usando un filtro `.or_`. Sin institución trae
        todos (uso platform admin).
        """
        query = self.client.table("config_parametros").select("*").eq("activo", True)
        if institucion_id is not None:
            # Filtro OR: propios de la institución o globales.
            query = query.or_(f"institucion_id.eq.{institucion_id},institucion_id.is.null")
        else:
            # Global only? Actually for dashboard admin we want global + all institutional
            pass  # no filter = all
        response = query.execute()
        return list(response.data or [])

    def list_effective(self, institucion_id: Optional[int] = None) -> List[dict]:
        """Devuelve los parámetros efectivos del scope en una sola query.

        Incluye los globales (`institucion_id` NULL) y, si hay institución, sus
        propios overrides; si una clave existe en ambos gana la institucional.
        Solo filas activas.
        """
        query = self.client.table("config_parametros").select("*").eq("activo", True)
        if institucion_id is not None:
            query = query.or_(f"institucion_id.eq.{institucion_id},institucion_id.is.null")
        else:
            query = query.is_("institucion_id", "null")
        response = query.execute()
        rows = response.data or []
        effective: dict[str, dict] = {}
        for row in rows:
            if row.get("institucion_id") is None:
                effective[row.get("clave")] = row
        if institucion_id is not None:
            for row in rows:
                if row.get("institucion_id") == institucion_id:
                    effective[row.get("clave")] = row
        return list(effective.values())

    def list_by_institution(self, institucion_id: int) -> List[dict]:
        """Lista parámetros activos visibles para una institución (propios + globales)."""
        response = (
            self.client.table("config_parametros")
            .select("*")
            .eq("activo", True)
            .or_(f"institucion_id.eq.{institucion_id},institucion_id.is.null")
            .execute()
        )
        return list(response.data or [])
