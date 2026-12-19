"""Repositorio de verificación de readiness del sistema.

Realiza chequeos ligeros contra Supabase (tabla `app_users`, bucket de
documentos y tabla `document_embeddings`) para el endpoint `/ready`. Cada
método captura excepciones y devuelve un booleano, nunca propaga errores.
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.config import settings
from app.core.supabase import get_supabase_client


class SystemRepository:
    """Chequeos de disponibilidad de dependencias externas."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Cliente inyectable en tests; fallback al cliente centralizado.
        self.client = client or get_supabase_client()

    def check_database(self) -> bool:
        """Verifica acceso a la base consultando `app_users` (limit 1).

        Retorna `True` si responde, `False` ante cualquier excepción.
        """
        try:
            self.client.table("app_users").select("id").limit(1).execute()
        except Exception:
            return False
        return True

    def check_storage(self) -> bool:
        """Verifica acceso al bucket de documentos de Storage.

        Retorna `True` si el bucket se consulta sin error, `False` en caso contrario.
        """
        try:
            self.client.storage.get_bucket(settings.supabase_storage_bucket_documents)
        except Exception:
            return False
        return True

    def check_vector_store(self) -> bool:
        """Verifica acceso a la tabla de embeddings `document_embeddings`.

        Retorna `True` si responde, `False` ante cualquier excepción.
        """
        try:
            self.client.table("document_embeddings").select("id").limit(1).execute()
        except Exception:
            return False
        return True
