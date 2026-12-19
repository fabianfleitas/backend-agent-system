"""Servicio de readiness del sistema (`GET /ready`).

Responsabilidades:
- Consultar el estado de las dependencias críticas mediante `SystemRepository`
  (base de datos, almacenamiento y vector store de embeddings).
- Reportar si OpenAI está configurado (presencia de API key), como dato
  informativo.
- Exponer `ReadyOut` con estado global `ready`/`not_ready` y detalle por servicio.

Invariantes:
- El estado global solo es `ready` si base de datos, storage y vector store están
  operativos; la ausencia de clave de OpenAI no degrada por sí sola el readiness
  (se informa en `services.openai`).
- Si Supabase no está configurado, los checks del repositorio devuelven `False`.
"""
from __future__ import annotations

from typing import Optional

from app.core.config import settings
from app.repositories.system_repository import SystemRepository
from app.schemas.system import ReadyOut


class SystemService:
    """Verifica readiness agregando los checks del repositorio y la config .env."""

    def __init__(self, repository: Optional[SystemRepository] = None) -> None:
        # Inyección opcional para pruebas.
        self.repository = repository or SystemRepository()

    def get_readiness(self) -> ReadyOut:
        """Ejecuta los checks de dependencias y arma la respuesta de readiness.

        Retorna:
            `ReadyOut` con `status` (`"ready"` o `"not_ready"`) y el mapa
            `services` indicando cada componente (`database`, `storage`,
            `vector_store`, `openai`).
        """
        database_ok = self.repository.check_database()
        storage_ok = self.repository.check_storage()
        vector_store_ok = self.repository.check_vector_store()
        # La disponibilidad de OpenAI es solo informativa: no bloquea el readiness
        # porque el sistema puede operar con LLM mock cuando LLM_ENABLED=false.
        openai_ok = bool(settings.openai_api_key)
        # Los tres componentes de persistencia/recuperación son obligatorios.
        ready = database_ok and storage_ok and vector_store_ok

        return ReadyOut(
            status="ready" if ready else "not_ready",
            services={
                "database": database_ok,
                "storage": storage_ok,
                "vector_store": vector_store_ok,
                "openai": openai_ok,
            },
        )
