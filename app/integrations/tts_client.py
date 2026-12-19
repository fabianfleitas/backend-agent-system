"""Cliente Text-to-Speech (TTS) compatible OpenAI apuntando a OpenRouter.

Propósito:
- Definir ``TTSClient`` (protocolo) e ``OpenAICompatibleTTSClient`` que
  sintetiza la respuesta de texto a audio vía ``/audio/speech`` y devuelve
  ``TTSResponse`` con bytes, modelo y content-type.

Comportamiento e invariantes:
- ``synthesize`` captura cualquier error del proveedor y devuelve
  ``TTSResponse(ok=False, audio_bytes=b"", error=...)``: la voz degrada
  gracefully y el service registra ``TTS_FAILED`` en observaciones.
- El mapeo de ``response_format`` a MIME usa ``_CONTENT_TYPES``; si el formato
  no está mapeado cae a ``audio/mpeg``.
- El import de ``openai`` y la creación del cliente son perezosos.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Optional, Protocol

logger = logging.getLogger(__name__)


@dataclass
class TTSResponse:
    """Resultado de una síntesis de voz.

    ``ok=False`` señala fallo del proveedor (``audio_bytes=b""``, ``error``).
    """

    audio_bytes: bytes
    model: str
    content_type: str
    elapsed_ms: float = 0.0
    ok: bool = True
    error: Optional[str] = None


class TTSClient(Protocol):
    """Protocolo de clientes de síntesis de voz."""

    def synthesize(self, text: str) -> TTSResponse: ...


class OpenAICompatibleTTSClient:
    """Cliente TTS contra un endpoint compatible OpenAI (OpenRouter)."""

    # MIME por formato de salida solicitado a /audio/speech.
    _CONTENT_TYPES = {
        "mp3": "audio/mpeg",
        "pcm": "audio/pcm",
        "wav": "audio/wav",
    }

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str,
        voice: str = "alloy",
        response_format: str = "mp3",
        timeout: float = 60.0,
        max_retries: int = 1,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url
        self.voice = voice
        self.response_format = response_format
        self.timeout = timeout
        self.max_retries = max_retries
        self._client: Optional[Any] = None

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

    def synthesize(self, text: str) -> TTSResponse:
        """Sintetiza ``text`` a audio mediante ``audio/speech.create``.

        Args:
            text: Texto a sintetizar (el llamador debe respetar
                ``tts_max_input_chars`` antes de invocar).

        Returns:
            ``TTSResponse`` con bytes de audio y ``content_type``; con
            ``ok=False`` si el proveedor falla (excepción capturada).

        Efectos secundarios: llamada HTTP externa (con costo) y log INFO en éxito.
        """
        start = time.perf_counter()
        try:
            response = self._get_client().audio.speech.create(
                model=self.model,
                input=text,
                voice=self.voice,
                response_format=self.response_format,
            )
            audio_bytes = bytes(response.content) if response.content else b""
        except Exception as exc:
            return TTSResponse(
                audio_bytes=b"",
                model=self.model,
                content_type="audio/wav",
                elapsed_ms=(time.perf_counter() - start) * 1000.0,
                ok=False,
                error=str(exc),
            )
        result = TTSResponse(
            audio_bytes=audio_bytes,
            model=self.model,
            content_type=self._CONTENT_TYPES.get(self.response_format, "audio/mpeg"),
            elapsed_ms=(time.perf_counter() - start) * 1000.0,
        )
        logger.info(
            "TTS ok model=%s text_len=%s bytes=%s format=%s elapsed_ms=%.1f",
            result.model,
            len(text),
            len(result.audio_bytes),
            self.response_format,
            result.elapsed_ms,
        )
        return result
