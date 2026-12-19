"""Repositorio de configuración SMTP (tabla `configuracion_smtp`).

Administra la configuración de envío de correo por ámbito: global
(`institucion_id` NULL) o institucional. Guarda solo la referencia al secreto
de contraseña (`password_secret_ref`), nunca la contraseña en claro.

Reglas que no deben romperse:
- `get_config` con `institucion_id` filtra por esa institución; con `None`
  busca la fila global (`institucion_id` NULL).
- `upsert` actualiza la fila existente por id o inserta una nueva; no
  sobrescribe `password_secret_ref` si no se proporciona.
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.supabase import get_supabase_client


class SmtpConfigRepository:
    """Acceso a la tabla `configuracion_smtp` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def get_config(self, institucion_id: Optional[int]) -> Optional[dict]:
        """Obtiene la configuración SMTP global (`None`) o de una institución.

        Retorna la fila o `None` si no está configurada.
        """
        query = self.client.table("configuracion_smtp").select("*").limit(1)
        if institucion_id is None:
            # Ámbito global: institucion_id NULL.
            query = query.is_("institucion_id", None)
        else:
            query = query.eq("institucion_id", institucion_id)
        resp = query.execute()
        return resp.data[0] if resp.data else None

    def upsert(
        self,
        institucion_id: Optional[int],
        *,
        servidor: str,
        puerto: int,
        cifrado: str,
        usuario: Optional[str],
        password_secret_ref: Optional[str],
        correo_remitente: str,
        nombre_remitente: Optional[str],
        timeout_segundos: int,
        activo: bool,
    ) -> dict:
        """Crea o actualiza la configuración SMTP del ámbito indicado.

        Si ya existe configuración para el ámbito, actualiza por id; si no,
        inserta con `institucion_id`. Solo incluye `password_secret_ref` cuando
        se recibe, para conservar el secreto previo en actualizaciones.
        Retorna la fila resultante.
        """
        existing = self.get_config(institucion_id)
        payload = {
            "servidor": servidor,
            "puerto": puerto,
            "cifrado": cifrado,
            "usuario": usuario,
            "correo_remitente": correo_remitente,
            "nombre_remitente": nombre_remitente,
            "timeout_segundos": timeout_segundos,
            "activo": activo,
        }
        if password_secret_ref is not None:
            payload["password_secret_ref"] = password_secret_ref
        if existing:
            resp = self.client.table("configuracion_smtp").update(payload).eq("id", existing["id"]).execute()
        else:
            payload["institucion_id"] = institucion_id
            resp = self.client.table("configuracion_smtp").insert(payload).execute()
        return resp.data[0]
