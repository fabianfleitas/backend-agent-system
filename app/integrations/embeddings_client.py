"""Cliente de embeddings OpenAI para indexación RAG.

Propósito:
- Definir el protocolo ``EmbeddingsClient`` (inyectable/fake en tests) y la
  implementación real ``OpenAIEmbeddingsClient`` que llama a
  ``/embeddings`` de OpenAI.
- Usar OpenAI directo (no OpenRouter) con ``OPENAI_API_KEY``; la dimensión se
  fija por configuración (default 1536, ``text-embedding-3-small``) y debe
  coincidir con la columna vectorial en Supabase.

Notas:
- El cliente ``openai.OpenAI`` se crea perezosamente (import diferido) para no
  exigir la dependencia hasta que realmente se usen embeddings.
- ``embed`` ordena los resultados por ``item.index`` para garantizar
  correspondencia 1:1 con el orden de ``texts`` (la API puede devolverlos
  desordenados).
"""
from __future__ import annotations

import logging
from typing import Any, List, Optional, Protocol

logger = logging.getLogger(__name__)


class EmbeddingsClient(Protocol):
    """Protocolo de cliente de embeddings (textos → vectores)."""

    def embed(self, texts: List[str], model: str) -> List[List[float]]: ...


class OpenAIEmbeddingsClient:
    """Implementación de ``EmbeddingsClient`` usando el SDK de OpenAI."""

    def __init__(
        self,
        api_key: str,
        dimensions: int = 1536,
        timeout: float = 30.0,
        max_retries: int = 2,
    ) -> None:
        self.api_key = api_key
        self.dimensions = dimensions
        self.timeout = timeout
        self.max_retries = max_retries
        # Cliente perezoso: se instancia en el primer uso.
        self._client: Optional[Any] = None

    def _get_client(self) -> Any:
        """Retorna el cliente OpenAI subyacente compartido (keep-alive por proceso)."""
        from app.integrations.openai_pool import get_shared_openai_client

        if self._client is None:
            self._client = get_shared_openai_client(
                api_key=self.api_key,
                timeout=self.timeout,
                max_retries=self.max_retries,
            )
        return self._client

    def embed(self, texts: List[str], model: str) -> List[List[float]]:
        """Genera embeddings para ``texts`` con el ``model`` indicado.

        Llama a OpenAI (efecto externo con costo). Si la API falla, propaga la
        excepción del SDK para que el service de indexación decida reintentar o
        marcar error.
        Returns:
            Lista de vectores en el mismo orden que ``texts``.
        """
        client = self._get_client()
        response = client.embeddings.create(
            model=model,
            input=texts,
            dimensions=self.dimensions,
        )
        # Reordenar por index para alinear con el orden de entrada solicitado.
        ordered = sorted(response.data, key=lambda item: item.index)
        return [list(item.embedding) for item in ordered]
