"""Repositorio de Supabase Storage para documentos y audio.

Sube y descarga archivos binarios en los buckets configurados
(`SUPABASE_STORAGE_BUCKET_DOCUMENTS`, `SUPABASE_STORAGE_BUCKET_AUDIO`). Los
paths se generan con prefijo institucional y UUID en capas superiores; aquí
se valida que el path no sea peligroso antes de operar.

Reglas que no deben romperse:
- Todo path debe pasar `_validate_bucket_path`: se rechazan `..`, paths
  absolutos POSIX (`/`) y Windows (`\\`) lanzando `ValueError("unsafe_bucket_path")`.
- No se exponen URLs públicas; se devuelve la ruta interna del bucket.
- Los archivos no se sirven como públicos sin requerimiento explícito.
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.config import settings
from app.core.supabase import get_supabase_client


def _validate_bucket_path(path: str) -> str:
    """Valida que el path dentro del bucket no permita path traversal.

    Rechaza `..` y paths absolutos; lanza `ValueError("unsafe_bucket_path")`
    si es inseguro. Retorna el mismo path si es válido.
    """
    if ".." in path or path.startswith("/") or path.startswith("\\"):
        raise ValueError("unsafe_bucket_path")
    return path


class StorageRepository:
    """Operaciones de archivos sobre Supabase Storage."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def upload_document(
        self,
        path: str,
        content: bytes,
        content_type: Optional[str],
        upsert: bool = False,
    ) -> str:
        """Sube un documento al bucket de documentos y retorna el path usado."""
        return self.upload_file(
            bucket_name=settings.supabase_storage_bucket_documents,
            path=path,
            content=content,
            content_type=content_type,
            upsert=upsert,
        )

    def download_document(self, path: str) -> bytes:
        """Descarga un documento del bucket de documentos.

        Valida el path (lanza `ValueError("unsafe_bucket_path")` si es
        inseguro). Retorna los bytes del archivo.
        """
        _validate_bucket_path(path)
        return (
            self.client.storage.from_(settings.supabase_storage_bucket_documents)
            .download(path)
        )

    def upload_audio(
        self,
        path: str,
        content: bytes,
        content_type: Optional[str],
        upsert: bool = False,
    ) -> str:
        """Sube un audio (original o sintetizado) al bucket de audio y retorna el path."""
        return self.upload_file(
            bucket_name=settings.supabase_storage_bucket_audio,
            path=path,
            content=content,
            content_type=content_type,
            upsert=upsert,
        )

    def download_audio(self, path: str) -> bytes:
        """Descarga un audio del bucket de audio; valida el path antes de operar."""
        _validate_bucket_path(path)
        return (
            self.client.storage.from_(settings.supabase_storage_bucket_audio)
            .download(path)
        )

    def upload_file(
        self,
        bucket_name: str,
        path: str,
        content: bytes,
        content_type: Optional[str],
        upsert: bool = False,
    ) -> str:
        """Sube `content` al bucket indicado con opciones de contenido y upsert.

        Valida el path antes de subir; usa `application/octet-stream` si no se
        indica `content_type`. Retorna el path almacenado.
        """
        bucket = self.client.storage.from_(bucket_name)
        path = _validate_bucket_path(path)
        bucket.upload(
            path,
            content,
            file_options={
                "content-type": content_type or "application/octet-stream",
                # El SDK espera el booleano como string "true"/"false".
                "upsert": str(upsert).lower(),
            },
        )
        return path
