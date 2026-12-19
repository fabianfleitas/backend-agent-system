"""Servicio de transcripción de voz a texto (STT) sobre OpenRouter.

Responsabilidades:
- Invocar el cliente STT compatible OpenAI configurado
  (`OpenAICompatibleSTTClient`) para transcribir el audio recibido.
- Devolver un `TranscriptionResult` homogéneo con texto, modelo, duración,
  tiempo de ejecución y estado `ok`/`error`.

Invariantes:
- Los fallos de STT no lanzan excepción: se devuelven como
  `TranscriptionResult` con `ok=False` y `text=""`. En `chat/voice`, un STT
  fallido se traduce en una respuesta controlada con `STT_FAILED` en
  observaciones.
- Un audio vacío se rechaza sin llamar al proveedor externo.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from app.core.config import settings
from app.integrations.stt_client import OpenAICompatibleSTTClient, STTClient

logger = logging.getLogger(__name__)


@dataclass
class TranscriptionResult:
    """Resultado de una transcripción STT (éxito o fallo controlado)."""
    text: str
    model: str
    duration: Optional[float]
    elapsed_ms: float = 0.0
    ok: bool = True
    error: Optional[str] = None


class TranscriptionService:
    """Envoltorio de alto nivel del cliente STT con manejo de errores."""

    def __init__(
        self,
        client: Optional[STTClient] = None,
        model: Optional[str] = None,
    ) -> None:
        # Cliente inyectable para pruebas; por defecto apunta a OpenRouter con
        # modelo/formato de respuesta tomados de settings (.env).
        self.client = client or OpenAICompatibleSTTClient(
            api_key=settings.openrouter_api_key or "",
            model=settings.stt_model,
            base_url=settings.openrouter_base_url,
            response_format=settings.stt_response_format,
            timeout=settings.stt_request_timeout,
            max_retries=settings.stt_max_retries,
            provider_only=getattr(settings, "stt_provider_only", ""),
            provider_allow_fallbacks=getattr(settings, "stt_provider_allow_fallbacks", True),
        )
        self.model = model or settings.stt_model

    def transcribe(
        self,
        audio_bytes: bytes,
        filename: str,
        content_type: Optional[str] = None,
    ) -> TranscriptionResult:
        """Transcribe un archivo de audio a texto.

        Parámetros:
            audio_bytes: contenido binario del audio original.
            filename: nombre original (se usa para inferir formato en el cliente).
            content_type: MIME del audio, opcional.

        Retorna:
            `TranscriptionResult` con `ok=True` y el texto si tuvo éxito, o
            `ok=False` con `error` y texto vacío si el audio está vacío o el
            proveedor falla. No propaga excepciones del cliente.
        """
        if not audio_bytes:
            return TranscriptionResult(
                text="",
                model=self.model,
                duration=None,
                ok=False,
                error="empty audio",
            )
        response = self.client.transcribe(audio_bytes, filename, content_type)
        if not response.ok:
            # Se loguea el fallo y se devuelve resultado no-ok para que el
            # pipeline de voz aplique su fallback controlado.
            logger.error(
                "STT failed model=%s error=%s elapsed_ms=%.1f",
                self.model,
                response.error,
                response.elapsed_ms,
            )
            return TranscriptionResult(
                text="",
                model=self.model,
                duration=None,
                elapsed_ms=response.elapsed_ms,
                ok=False,
                error=response.error,
            )
        return TranscriptionResult(
            text=response.text,
            model=response.model,
            duration=response.duration,
            elapsed_ms=response.elapsed_ms,
            ok=True,
        )
