"""Servicio de síntesis de voz (TTS) sobre OpenRouter.

Responsabilidades:
- Invocar el cliente TTS compatible OpenAI configurado (`OpenAICompatibleTTSClient`).
- Truncar el texto de entrada al máximo configurado (`tts_max_input_chars`) y
  devolver un `SynthesisResult` homogéneo con estado `ok`/`error`, modelo y
  tiempo de ejecución.

Invariantes:
- Los fallos de TTS no lanzan excepción: se devuelven como `SynthesisResult` con
  `ok=False` y `audio_bytes=b""` para permitir la degradación graceful en
  `chat/voice` (la respuesta textual permanece, se registra `TTS_FAILED`).
- Un texto vacío o solo espacios se rechaza sin llamar al proveedor externo.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from app.core.config import settings
from app.integrations.tts_client import OpenAICompatibleTTSClient, TTSClient

logger = logging.getLogger(__name__)


@dataclass
class SynthesisResult:
    """Resultado de una síntesis TTS (éxito o fallo controlado)."""
    audio_bytes: bytes
    content_type: str
    model: str
    elapsed_ms: float = 0.0
    ok: bool = True
    error: Optional[str] = None


class SynthesisService:
    """Envoltorio de alto nivel del cliente TTS con truncado y manejo de errores."""

    def __init__(
        self,
        client: Optional[TTSClient] = None,
        model: Optional[str] = None,
    ) -> None:
        # Cliente inyectable para pruebas; por defecto apunta a OpenRouter con
        # los parámetros de voz/audio tomados de settings (.env).
        self.client = client or OpenAICompatibleTTSClient(
            api_key=settings.openrouter_api_key or "",
            model=settings.tts_model,
            base_url=settings.openrouter_base_url,
            voice=settings.tts_voice,
            response_format=settings.tts_response_format,
            timeout=settings.tts_request_timeout,
            max_retries=settings.tts_max_retries,
        )
        self.model = model or settings.tts_model

    def synthesize(self, text: str) -> SynthesisResult:
        """Sintetiza texto a audio mediante el proveedor TTS.

        Parámetros:
            text: texto de la respuesta del asistente a convertir en voz.

        Retorna:
            `SynthesisResult` con `ok=True` y los bytes de audio si tuvo éxito, o
            `ok=False` con `error` y bytes vacíos ante texto vacío o fallo del
            cliente. No propaga excepciones del proveedor.
        """
        if not text or not text.strip():
            return SynthesisResult(
                audio_bytes=b"",
                content_type="audio/wav",
                model=self.model,
                ok=False,
                error="empty text",
            )
        # Acota la longitud para respetar los límites del modelo TTS y costos.
        clamped = text[: settings.tts_max_input_chars]
        response = self.client.synthesize(clamped)
        if not response.ok:
            # Degradación graceful: se registra el fallo y se devuelve resultado
            # no-ok para que el llamador continúe sin audio de respuesta.
            logger.error(
                "TTS failed model=%s error=%s elapsed_ms=%.1f",
                self.model,
                response.error,
                response.elapsed_ms,
            )
            return SynthesisResult(
                audio_bytes=b"",
                content_type="audio/wav",
                model=self.model,
                elapsed_ms=response.elapsed_ms,
                ok=False,
                error=response.error,
            )
        return SynthesisResult(
            audio_bytes=response.audio_bytes,
            content_type=response.content_type,
            model=response.model,
            elapsed_ms=response.elapsed_ms,
            ok=True,
        )
