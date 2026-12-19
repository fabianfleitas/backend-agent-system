"""Cliente Speech-to-Text (STT) compatible OpenAI apuntando a OpenRouter.

Propósito:
- Definir ``STTClient`` (protocolo) e ``OpenAICompatibleSTTClient`` que envía
  el audio a ``/audio/transcriptions`` y devuelve la transcripción normalizada
  (``STTResponse``).

Comportamiento e invariantes:
- ``transcribe`` no propaga excepciones del proveedor: ante error devuelve
  ``STTResponse(ok=False, error=...)`` con ``text=""`` para que el service
  aplique degradación controlada.
- El import de ``openai`` y la creación del cliente son perezosos.
- ``response_format`` configurable (por defecto ``verbose_json`` para obtener
  ``duration``); ``duration`` puede no venir según el proveedor/modelo.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Optional, Protocol

logger = logging.getLogger(__name__)


@dataclass
class STTResponse:
    """Resultado de una transcripción de audio.

    ``ok=False`` señala fallo del proveedor (``text=""``, ``error`` con detalle).
    ``duration`` es la duración en segundos si el proveedor la reporta.
    """

    text: str
    model: str
    duration: Optional[float]
    elapsed_ms: float = 0.0
    ok: bool = True
    error: Optional[str] = None


class STTClient(Protocol):
    """Protocolo de clientes de transcripción de voz."""

    def transcribe(self, audio_bytes: bytes, filename: str, content_type: Optional[str]) -> STTResponse: ...


class OpenAICompatibleSTTClient:
    """Cliente STT contra un endpoint compatible OpenAI (OpenRouter)."""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str,
        response_format: str = "verbose_json",
        timeout: float = 60.0,
        max_retries: int = 1,
        provider_only: str = "",
        provider_allow_fallbacks: bool = True,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url
        self.response_format = response_format
        self.timeout = timeout
        self.max_retries = max_retries
        # Proveedores permitidos (coma-separado, p. ej. "groq") y si se permite
        # fallback a otros cuando el preferido falla. Con OpenRouter se envía en
        # `provider` (multipart: JSON string) para fijar el ruteo por latencia.
        self.provider_only = provider_only
        self.provider_allow_fallbacks = provider_allow_fallbacks
        self._client: Optional[Any] = None

    def _provider_extra_body(self) -> Optional[dict]:
        """Construye el `extra_body` de ruteo de proveedor para OpenRouter.

        En el endpoint multipart de transcripciones OpenRouter espera `provider`
        como campo JSON (string); por eso se serializa con `json.dumps`.
        Retorna None si no hay proveedores configurados.
        """
        providers = [p.strip() for p in (self.provider_only or "").split(",") if p.strip()]
        if not providers:
            return None
        import json

        provider_config = {
            "only": providers,
            "allow_fallbacks": bool(self.provider_allow_fallbacks),
        }
        return {"provider": json.dumps(provider_config)}

    def _get_client(self) -> Any:
        """Retorna el cliente OpenAI subyacente compartido (keep-alive por proceso)."""
        from app.integrations.openai_pool import get_shared_openai_client

        if self._client is None:
            self._client = get_shared_openai_client(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=self.timeout,
                max_retries=self.max_retries,
            )
        return self._client

    def transcribe(self, audio_bytes: bytes, filename: str, content_type: Optional[str]) -> STTResponse:
        """Transcribe un audio enviándolo al endpoint ``audio/transcriptions``.

        Args:
            audio_bytes: Contenido binario del audio.
            filename: Nombre de archivo (la extensión ayuda a inferir formato).
            content_type: MIME del audio si se conoce.

        Returns:
            ``STTResponse`` con texto normalizado (strip) y metadata; con
            ``ok=False`` si el proveedor falla (excepción capturada).

        Efectos secundarios: llamada HTTP externa (con costo) y log INFO en éxito.
        """
        start = time.perf_counter()
        try:
            kwargs: dict[str, Any] = {
                "model": self.model,
                "file": (filename, audio_bytes, content_type),
                "response_format": self.response_format,
            }
            provider_extra = self._provider_extra_body()
            if provider_extra is not None:
                kwargs["extra_body"] = provider_extra
            response = self._get_client().audio.transcriptions.create(**kwargs)
            duration = getattr(response, "duration", None)
            result = STTResponse(
                text=(getattr(response, "text", None) or "").strip(),
                model=getattr(response, "model", None) or self.model,
                duration=float(duration) if duration is not None else None,
            )
        except Exception as exc:
            return STTResponse(
                text="",
                model=self.model,
                duration=None,
                elapsed_ms=(time.perf_counter() - start) * 1000.0,
                ok=False,
                error=str(exc),
            )
        result.elapsed_ms = (time.perf_counter() - start) * 1000.0
        logger.info(
            "STT ok model=%s text_len=%s duration=%s elapsed_ms=%.1f",
            result.model,
            len(result.text),
            result.duration,
            result.elapsed_ms,
        )
        return result
