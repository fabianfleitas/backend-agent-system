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

import base64
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

logger = logging.getLogger(__name__)


@dataclass
class TTSResponse:
    """Resultado de una síntesis de voz.

    ``ok=False`` señala fallo del proveedor.
    - ``streamed``: hubo chunks de audio emitidos (posible parcial si ``ok=False``).
    - ``unsupported_stream``: el endpoint/modelo no soporta SSE; permite fallback
      a la síntesis no-stream.
    - ``first_chunk_ms``: tiempo hasta el primer chunk de audio.
    """

    audio_bytes: bytes
    model: str
    content_type: str
    elapsed_ms: float = 0.0
    ok: bool = True
    error: Optional[str] = None
    streamed: bool = False
    unsupported_stream: bool = False
    first_chunk_ms: float = 0.0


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
        http_client: Optional[Any] = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url
        self.voice = voice
        self.response_format = response_format
        self.timeout = timeout
        self.max_retries = max_retries
        self._client: Optional[Any] = None
        self._http_client: Optional[Any] = http_client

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

    def _get_http_client(self) -> Any:
        """Retorna el `httpx.Client` compartido para streaming SSE."""
        if self._http_client is None:
            from app.integrations.httpx_pool import get_shared_httpx_client

            self._http_client = get_shared_httpx_client(self.timeout)
        return self._http_client

    def synthesize_stream(
        self,
        text: str,
        on_chunk: Callable[[bytes, str], None],
    ) -> TTSResponse:
        """Sintetiza por SSE de OpenRouter (`stream_format: "sse"`).

        Llama directamente a `POST /audio/speech` (el SDK OpenAI no expone el
        framing SSE). Cada evento `speech.audio.delta` trae audio base64 que se
        decodifica y se entrega a `on_chunk(bytes, content_type)`; al final
        `speech.audio.done` confirma el media_type. Ante HTTP 400/404/405/422
        (modelo sin SSE) devuelve `unsupported_stream=True` para fallback.
        Fallo mid-stream devuelve `ok=False` conservando el parcial en
        `audio_bytes` y `streamed=True`.
        """
        start = time.perf_counter()
        url = f"{self.base_url.rstrip('/')}/audio/speech"
        default_media = self._CONTENT_TYPES.get(self.response_format, "audio/mpeg")
        payload: dict[str, Any] = {
            "model": self.model,
            "input": text,
            "response_format": self.response_format,
            "stream_format": "sse",
        }
        if self.voice:
            payload["voice"] = self.voice
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        chunks: list[bytes] = []
        first_chunk_ms = 0.0
        media_type = default_media
        error: Optional[str] = None
        unsupported = False
        try:
            with self._get_http_client().stream(
                "POST", url, headers=headers, json=payload
            ) as response:
                response_media = response.headers.get("x-audio-media-type") or ""
                content_type_header = response.headers.get("content-type") or ""
                if response.status_code != 200:
                    body = response.read()
                    text_body = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
                    if response.status_code in (400, 404, 405, 422):
                        unsupported = True
                    return TTSResponse(
                        audio_bytes=b"",
                        model=self.model,
                        content_type=response_media or default_media,
                        elapsed_ms=(time.perf_counter() - start) * 1000.0,
                        ok=False,
                        error=f"HTTP {response.status_code}: {text_body[:300]}",
                        unsupported_stream=unsupported,
                    )
                if response_media:
                    media_type = response_media
                elif content_type_header and "text/event-stream" not in content_type_header:
                    media_type = content_type_header.split(";")[0].strip() or default_media

                if "text/event-stream" not in content_type_header:
                    # El endpoint devolvió audio crudo (no SSE): se lee por chunks.
                    for raw_chunk in response.iter_raw():
                        if not raw_chunk:
                            continue
                        chunks.append(bytes(raw_chunk))
                        if not first_chunk_ms:
                            first_chunk_ms = (time.perf_counter() - start) * 1000.0
                        try:
                            on_chunk(bytes(raw_chunk), media_type)
                        except Exception as cb_exc:  # noqa: BLE001
                            logger.warning("TTS stream chunk callback failed: %s", cb_exc)
                else:
                    for line in response.iter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw:
                            continue
                        try:
                            event = json.loads(raw)
                        except ValueError:
                            continue
                        event_type = event.get("type")
                        if event_type == "speech.audio.delta":
                            audio_b64 = event.get("audio") or ""
                            if not audio_b64:
                                continue
                            try:
                                audio_chunk = base64.b64decode(audio_b64)
                            except Exception:  # noqa: BLE001
                                continue
                            if not audio_chunk:
                                continue
                            chunks.append(audio_chunk)
                            if not first_chunk_ms:
                                first_chunk_ms = (time.perf_counter() - start) * 1000.0
                            try:
                                on_chunk(audio_chunk, media_type)
                            except Exception as cb_exc:  # noqa: BLE001
                                logger.warning("TTS SSE chunk callback failed: %s", cb_exc)
                        elif event_type == "speech.audio.done":
                            done_media = event.get("media_type")
                            if done_media:
                                media_type = str(done_media)
                        elif event_type == "error":
                            err_obj = event.get("error")
                            if isinstance(err_obj, dict):
                                error = str(err_obj.get("message") or err_obj)
                            else:
                                error = str(err_obj or event)
                            break
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
            audio = b"".join(chunks)
            elapsed = (time.perf_counter() - start) * 1000.0
            logger.warning(
                "TTS stream failed model=%s partial_bytes=%s error=%s elapsed_ms=%.1f",
                self.model,
                len(audio),
                error,
                elapsed,
            )
            return TTSResponse(
                audio_bytes=audio,
                model=self.model,
                content_type=media_type,
                elapsed_ms=elapsed,
                ok=False,
                error=error,
                streamed=bool(chunks),
                first_chunk_ms=first_chunk_ms,
            )

        audio = b"".join(chunks)
        elapsed = (time.perf_counter() - start) * 1000.0
        if error or not audio:
            final_error = error or "empty audio stream"
            logger.warning(
                "TTS stream failed model=%s partial_bytes=%s error=%s elapsed_ms=%.1f",
                self.model,
                len(audio),
                final_error,
                elapsed,
            )
            return TTSResponse(
                audio_bytes=audio,
                model=self.model,
                content_type=media_type,
                elapsed_ms=elapsed,
                ok=False,
                error=final_error,
                streamed=bool(chunks),
                first_chunk_ms=first_chunk_ms,
            )
        logger.info(
            "TTS ok stream=true model=%s text_len=%s bytes=%s format=%s "
            "first_chunk_ms=%.1f elapsed_ms=%.1f",
            self.model,
            len(text),
            len(audio),
            self.response_format,
            first_chunk_ms,
            elapsed,
        )
        return TTSResponse(
            audio_bytes=audio,
            model=self.model,
            content_type=media_type,
            elapsed_ms=elapsed,
            ok=True,
            streamed=True,
            first_chunk_ms=first_chunk_ms,
        )
