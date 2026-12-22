"""Rutas de chat académico, voz y feedback (prefijo `/api/chat`).

Todas requieren JWT (`get_auth_context`) y aíslan historial/audios por usuario e
institución. `query` y `voice` ejecutan el pipeline RAG + LLM (+ juez, PII,
handoff configurables); `voice` exige consentimiento explícito auditable antes
de llamar a STT/TTS externos. Los audios se sirven solo a su dueño (403/404) y
nunca como URLs públicas de storage.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from concurrent.futures import Future, ThreadPoolExecutor
import time
import uuid
from typing import Any, Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from app.core.audit_context import get_audit_request_context
from app.core.config import settings
from app.core.security import AuthContext, get_auth_context
from app.core.timing import warn_slow_stages
from app.repositories.audit_repository import AuditRepository
from app.schemas.chat import ChatQueryIn, ChatQueryOut, ChatRegenerateIn, ChatRegenerateOut, ChatVoiceOut
from app.schemas.common import AudioInteractionOut, ChatFeedbackIn, ChatFeedbackOut, MessageOut, SourceOut
from app.services.audio_service import AudioService
from app.services.chat_service import ChatService
from app.services.synthesis_service import SynthesisResult, SynthesisService
from app.services.transcription_service import TranscriptionService
from app.services.voice_tts_session import VoiceTtsSession

logger = logging.getLogger(__name__)

router = APIRouter()


def _get_chat_service() -> ChatService:
    return ChatService()


def _get_audio_service() -> AudioService:
    return AudioService()


def _get_transcription_service() -> TranscriptionService:
    return TranscriptionService()


def _get_synthesis_service() -> SynthesisService:
    return SynthesisService()


def _get_audit_repository() -> AuditRepository:
    return AuditRepository()


def _persist_audio_interaction_bg(audio_service: AudioService, **kwargs) -> None:
    """Persiste audio original + TTS y metadata después de responder al cliente.

    Se ejecuta como BackgroundTask secuencial (sin paralelizar escrituras sobre
    el cliente Supabase síncrono compartido). Los errores se loguean sin afectar
    la respuesta ya enviada.
    """
    started = time.perf_counter()
    timings: dict[str, float] = {}
    try:
        row = audio_service.create_audio_interaction(timings=timings, **kwargs)
        logger.info(
            "voice_audio_persistence_timing audio_interaction_id=%s conversation_id=%s "
            "total_ms=%.1f stages_ms=%s",
            (row or {}).get("id"),
            kwargs.get("conversation_id"),
            (time.perf_counter() - started) * 1000.0,
            {key: round(value, 1) for key, value in timings.items()},
        )
    except Exception as exc:  # noqa: BLE001 - tarea posterior a la respuesta
        logger.error(
            "voice_audio_persistence_failed conversation_id=%s error_type=%s error=%s",
            kwargs.get("conversation_id"),
            type(exc).__name__,
            exc,
        )


def _audio_out(a) -> AudioInteractionOut:
    """Normaliza la metadata de audio (dict o dataclass) a `AudioInteractionOut`."""
    if isinstance(a, dict):
        return AudioInteractionOut(
            id=a["id"],
            mensaje_id=a["mensaje_id"],
            ruta_audio_original=a["ruta_audio_original"],
            ruta_audio_respuesta=a.get("ruta_audio_respuesta"),
            transcripcion=a.get("transcripcion"),
            transcription_model=a.get("transcription_model"),
            duracion_segundos=float(a["duracion_segundos"]) if a.get("duracion_segundos") is not None else None,
            formato_audio=a.get("formato_audio"),
            tamano_bytes=a.get("tamano_bytes"),
            fecha_creacion=a["fecha_creacion"],
        )
    return AudioInteractionOut(
        id=a.id,
        mensaje_id=a.mensaje_id,
        ruta_audio_original=a.ruta_audio_original,
        ruta_audio_respuesta=a.ruta_audio_respuesta,
        transcripcion=a.transcripcion,
        transcription_model=a.transcription_model,
        duracion_segundos=a.duracion_segundos,
        formato_audio=a.formato_audio,
        tamano_bytes=a.tamano_bytes,
        fecha_creacion=a.fecha_creacion,
    )


def _message_out(message: dict) -> MessageOut:
    """Serializa un mensaje del pipeline de chat (sin fuentes embebidas)."""
    return MessageOut(
        id=message["id"],
        conversacion_id=message["conversacion_id"],
        rol_mensaje=message["rol_mensaje"],
        contenido_texto=message["contenido_texto"],
        proveedor_ia=message.get("proveedor_ia"),
        modelo_ia=message.get("modelo_ia"),
        temperatura=float(message["temperatura"]) if message.get("temperatura") is not None else None,
        tokens_input=message.get("tokens_input"),
        tokens_output=message.get("tokens_output"),
        tiempo_respuesta_ms=message.get("tiempo_respuesta_ms"),
        fecha_envio=message["fecha_envio"],
        audit_id=uuid.UUID(message["audit_id"]) if message.get("audit_id") else None,
    )


def _set_chat_server_timing(response: Response, chat_ms: float) -> None:
    """Agrega `Server-Timing` con auth/handler/total para diagnóstico en DevTools.

    `auth` = tiempo desde que entró al middleware hasta que arrancó el handler
    (dependencias FastAPI incluidas). Si no hay contexto de middleware, solo
    reporta `chat` y `total` iguales al handler.
    """
    ctx = get_audit_request_context()
    if ctx is not None and ctx.started_at is not None:
        total_ms = (time.perf_counter() - ctx.started_at) * 1000.0
        auth_ms = max(0.0, total_ms - chat_ms)
        parts = [
            f"auth;dur={round(auth_ms, 1)}",
            f"chat;dur={round(chat_ms, 1)}",
            f"total;dur={round(total_ms, 1)}",
        ]
    else:
        parts = [
            f"chat;dur={round(chat_ms, 1)}",
            f"total;dur={round(chat_ms, 1)}",
        ]
    response.headers["Server-Timing"] = ", ".join(parts)


@router.post("/query", response_model=ChatQueryOut)
def chat_query(
    payload: ChatQueryIn,
    background_tasks: BackgroundTasks,
    response: Response,
    auth: AuthContext = Depends(get_auth_context),
) -> ChatQueryOut:
    """Responde una consulta académica por texto con RAG y LLM.

    Guard: usuario autenticado. Body: `conversation_id`, `message`.
    Respuesta: texto, fuentes, `audit_id`, ids y mensajes usuario/asistente.
    404 si la conversación no existe o no pertenece al usuario/institución.
    Efectos secundarios: persiste mensajes, `message_documents`, auditoría
    (y posible escalamiento por handoff/guard). Loguea timings por etapa.
    """
    request_started = time.perf_counter()
    result = _get_chat_service().answer_text_query(
        auth=auth,
        conversation_id=payload.conversation_id,
        message=payload.message,
        background_tasks=background_tasks,
    )
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    handler_total_ms = (time.perf_counter() - request_started) * 1000.0
    logger.info(
        "chat_endpoint_timing conversation_id=%s audit_id=%s status=200 total_ms=%.1f service_timings_ms=%s",
        result.conversation_id,
        result.audit_log.get("id"),
        handler_total_ms,
        {key: round(value, 1) for key, value in result.timings_ms.items()},
    )
    _set_chat_server_timing(response, handler_total_ms)

    return ChatQueryOut(
        response=result.response,
        sources=[SourceOut(**s) for s in result.sources],
        audit_id=uuid.UUID(result.audit_log["id"]),
        conversation_id=result.conversation_id,
        user_message=_message_out(result.user_message),
        assistant_message=_message_out(result.assistant_message),
    )


def _sse_event(event: str, data: Any) -> str:
    """Serializa un evento SSE (`event:` + `data:` JSON en una línea)."""
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n"


@router.post("/query/stream")
async def chat_query_stream(
    payload: ChatQueryIn,
    background_tasks: BackgroundTasks,
    chat_service: ChatService = Depends(_get_chat_service),
    auth: AuthContext = Depends(get_auth_context),
) -> StreamingResponse:
    """Responde una consulta de texto por SSE (streaming incremental del LLM).

    Mismo contrato de entrada y mismas reglas que `/api/chat/query`; eventos:
    - `delta`: `{"text": "..."}` texto incremental (ya desanonimizado si PII).
    - `done`: objeto equivalente a `ChatQueryOut` con la respuesta persistida.
    - `error`: `{"detail": "...", "status": ...}` si el proceso falla.

    El preflight (institución + pertenencia de la conversación) se resuelve
    antes de abrir el stream para devolver 403/404 reales. La respuesta final
    se persiste igual que en el endpoint no-stream (RPC, auditoría, fuentes,
    handoff/background); el endpoint `/api/chat/query` sigue disponible igual.
    """
    if auth.institucion_id is None and not auth.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Institution membership required",
        )
    conversation = await run_in_threadpool(
        chat_service.get_owned_conversation,
        payload.conversation_id,
        auth.external_auth_id,
        auth.institucion_id,
    )
    if not conversation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
        )

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    request_started = time.perf_counter()

    def _push(kind: str, data: Any) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, (kind, data))

    def _emit_delta(text: str) -> None:
        if text:
            _push("delta", text)

    def _worker() -> None:
        try:
            result = chat_service.answer_text_query(
                auth=auth,
                conversation_id=payload.conversation_id,
                message=payload.message,
                background_tasks=background_tasks,
                on_delta=_emit_delta,
                prepared_conversation=conversation,
            )
            if not result:
                _push(
                    "error",
                    {"detail": "Conversation not found", "status": status.HTTP_404_NOT_FOUND},
                )
                return
            if "LLM_FAILED_PARTIAL:" in (result.audit_log.get("observaciones") or ""):
                _push(
                    "warning",
                    {
                        "code": "LLM_FAILED_PARTIAL",
                        "detail": "La respuesta se interrumpió y se conservó el texto recibido.",
                    },
                )
            out = ChatQueryOut(
                response=result.response,
                sources=[SourceOut(**s) for s in result.sources],
                audit_id=uuid.UUID(result.audit_log["id"]),
                conversation_id=result.conversation_id,
                user_message=_message_out(result.user_message),
                assistant_message=_message_out(result.assistant_message),
            ).model_dump(mode="json")
            logger.info(
                "chat_stream_timing conversation_id=%s audit_id=%s total_ms=%.1f",
                result.conversation_id,
                result.audit_log.get("id"),
                (time.perf_counter() - request_started) * 1000.0,
            )
            _push("done", out)
        except HTTPException as exc:
            _push("error", {"detail": exc.detail, "status": exc.status_code})
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "chat_stream_failed conversation_id=%s error=%s",
                payload.conversation_id,
                exc,
            )
            _push("error", {"detail": "No fue posible procesar la consulta."})
        finally:
            _push("end", None)

    async def _event_generator():
        yield ": stream-open\n\n"
        task = asyncio.create_task(asyncio.to_thread(_worker))
        deltas_sent = 0
        try:
            while True:
                kind, data = await queue.get()
                if kind == "end":
                    break
                if kind == "delta":
                    deltas_sent += 1
                    yield _sse_event("delta", {"text": data})
                elif kind == "done":
                    if deltas_sent == 0:
                        # Guard/mock/fallback/PII fail-closed: el pipeline no
                        # emitió deltas; se envía la respuesta final como delta.
                        final_text = data.get("response") or ""
                        if final_text:
                            yield _sse_event("delta", {"text": final_text})
                    yield _sse_event("done", data)
                elif kind == "error":
                    yield _sse_event("error", data)
                elif kind == "warning":
                    yield _sse_event("warning", data)
            await task
        except asyncio.CancelledError:
            # Cliente desconectado: el worker sigue y persiste la respuesta.
            raise

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
        background=background_tasks,
    )


@router.post("/regenerate", response_model=ChatRegenerateOut)
def chat_regenerate(
    payload: ChatRegenerateIn,
    response: Response,
    auth: AuthContext = Depends(get_auth_context),
    chat_service: ChatService = Depends(_get_chat_service),
) -> ChatRegenerateOut:
    """Regenera in-place la última respuesta del asistente.

    Guard: usuario autenticado. Body: `conversation_id`. Re-ejecuta RAG+LLM+juez,
    crea nuevo `audit_log` y actualiza `message_documents` sin agregar turno nuevo.
    404 si la conversación no existe, es ajena o no hay turno previo.
    """
    request_started = time.perf_counter()
    result = chat_service.regenerate(
        auth=auth,
        conversation_id=payload.conversation_id,
    )
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found or no previous turn")
    _set_chat_server_timing(response, (time.perf_counter() - request_started) * 1000.0)

    return ChatRegenerateOut(
        response=result["response"],
        sources=[SourceOut(**s) for s in result["sources"]],
        audit_id=uuid.UUID(result["audit_id"]),
        conversation_id=result["conversation_id"],
        assistant_message=_message_out(result["assistant_message"]),
    )


def _require_voice_consent(
    consent_external_processing: bool,
    audit_repository: AuditRepository,
    auth: AuthContext,
    conversation_id: int,
) -> None:
    """Valida consentimiento y registra el recibo auditable fail-closed.

    Se ejecuta antes de cualquier proveedor externo (STT/TTS). 400 si falta el
    consentimiento; 503 si no se puede persistir la auditoría del consentimiento.
    """
    if not consent_external_processing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Se requiere consentimiento explícito para enviar el audio a STT "
                "y el texto de respuesta a TTS externos."
            ),
        )
    try:
        consent_event = audit_repository.log_action(
            "VOICE_EXTERNAL_PROCESSING_CONSENT",
            external_auth_id=auth.external_auth_id,
            institucion_id=auth.institucion_id,
            detalle=json.dumps(
                {
                    "consent": True,
                    "scope": ["audio_to_stt", "response_text_to_tts"],
                    "conversation_id": conversation_id,
                    "stt_enabled": bool(settings.stt_enabled),
                    "tts_enabled": bool(settings.tts_enabled),
                    "consent_version": "voice-external-processing-v1",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
        if not consent_event:
            raise RuntimeError("Consent audit returned no record")
    except Exception as exc:  # noqa: BLE001 - no provider call without an auditable consent receipt
        logger.error(
            "voice_consent_audit_failed conversation_id=%s error_type=%s",
            conversation_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No se pudo registrar el consentimiento. Intenta nuevamente.",
        ) from exc


@router.post("/voice/stream")
async def chat_voice_stream(
    background_tasks: BackgroundTasks,
    audio: UploadFile = File(...),
    consent_external_processing: bool = Form(default=False),
    conversation_id: int = Query(...),
    auth: AuthContext = Depends(get_auth_context),
    chat_service: ChatService = Depends(_get_chat_service),
    audio_service: AudioService = Depends(_get_audio_service),
    transcription_service: TranscriptionService = Depends(_get_transcription_service),
    synthesis_service: SynthesisService = Depends(_get_synthesis_service),
    audit_repository: AuditRepository = Depends(_get_audit_repository),
) -> StreamingResponse:
    """Consulta de voz por SSE: transcripción, texto incremental y audio final.

    Mismo consentimiento fail-closed (`VOICE_EXTERNAL_PROCESSING_CONSENT`) y
    mismas reglas que `/voice`, pero abre un stream con:
    - `stt`: transcripción (`transcription`, `transcription_model`, `duration`).
    - `delta`: texto incremental del LLM (ya restaurado de PII).
    - `done`: `ChatVoiceOut` completo (incluye `audio_base64` si TTS funcionó).
    - `error`: fallo controlado (`detail`, `status` opcional).
    El TTS arranca apenas está lista la respuesta (callback `on_answer_ready`) y
    se solapa con la persistencia del turno; la persistencia de audio y las
    tareas de chat se difieren tras la respuesta.
    """
    handler_started_at = time.perf_counter()
    request_ctx = get_audit_request_context()
    preflight_started_at = (
        request_ctx.started_at
        if request_ctx is not None and request_ctx.started_at is not None
        else handler_started_at
    )
    # Dependencias FastAPI (auth + parseo multipart) ya corrieron antes del handler.
    preflight_deps_ms = (handler_started_at - preflight_started_at) * 1000.0
    if not consent_external_processing:
        _require_voice_consent(False, audit_repository, auth, conversation_id)
    if auth.institucion_id is None and not auth.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Institution membership required",
        )
    conversation_started = time.perf_counter()
    conversation = await run_in_threadpool(
        chat_service.get_owned_conversation,
        conversation_id,
        auth.external_auth_id,
        auth.institucion_id,
    )
    preflight_conversation_ms = (time.perf_counter() - conversation_started) * 1000.0
    if not conversation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
        )
    # Consentimiento auditable ANTES de cualquier llamada externa (fail-closed).
    # Se registra en threadpool y se solapa con la lectura del audio para no
    # bloquear el event loop.
    consent_audio_started = time.perf_counter()
    audio_bytes, _ = await asyncio.gather(
        audio.read(),
        run_in_threadpool(
            _require_voice_consent,
            consent_external_processing,
            audit_repository,
            auth,
            conversation_id,
        ),
    )
    preflight_consent_audio_ms = (
        time.perf_counter() - consent_audio_started
    ) * 1000.0
    source_filename = audio.filename or "audio"
    source_content_type = audio.content_type

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    request_started = time.perf_counter()
    preflight_ms = (request_started - preflight_started_at) * 1000.0

    def _push(kind: str, data: Any) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, (kind, data))

    def _worker() -> None:
        timings: dict[str, float] = {
            "preflight_deps": preflight_deps_ms,
            "preflight_conversation": preflight_conversation_ms,
            "preflight_consent_audio": preflight_consent_audio_ms,
        }
        tts_chunks_sent = 0
        tts_first_chunk_at: Optional[float] = None
        tts_session: Optional[VoiceTtsSession] = None

        def _on_tts_chunk(chunk: bytes, content_type: str) -> None:
            nonlocal tts_chunks_sent, tts_first_chunk_at
            if not chunk:
                return
            if tts_first_chunk_at is None:
                tts_first_chunk_at = time.perf_counter()
            tts_chunks_sent += 1
            _push(
                "audio_chunk",
                {
                    "audio": base64.b64encode(chunk).decode("ascii"),
                    "content_type": content_type,
                },
            )

        def _get_tts_session() -> Optional[VoiceTtsSession]:
            nonlocal tts_session
            if not settings.tts_enabled:
                return None
            if tts_session is None:
                tts_session = VoiceTtsSession(
                    synthesis_service,
                    _on_tts_chunk,
                    sentence_streaming_enabled=bool(
                        settings.tts_sentence_streaming_enabled
                        and settings.tts_stream_enabled
                    ),
                    first_sentence_min_chars=settings.tts_first_sentence_min_chars,
                    segment_max_chars=settings.tts_segment_max_chars,
                )
            return tts_session

        def _emit_delta(text: str) -> None:
            if not text:
                return
            _push("delta", text)
            session = _get_tts_session()
            if session is not None:
                session.feed_text(text)

        def _on_answer_ready(text: str) -> None:
            session = _get_tts_session()
            if session is not None:
                session.finish(text)

        try:
            stt_started = time.perf_counter()
            if settings.stt_enabled:
                stt = transcription_service.transcribe(
                    audio_bytes, source_filename, source_content_type
                )
                if not stt.ok:
                    logger.warning(
                        "voice_stream_stt_failed conversation_id=%s error=%s",
                        conversation_id,
                        stt.error,
                    )
                    _push(
                        "error",
                        {
                            "detail": "No fue posible transcribir el audio. Intenta nuevamente.",
                            "status": status.HTTP_503_SERVICE_UNAVAILABLE,
                        },
                    )
                    return
                transcription = stt.text
                transcription_model = stt.model
                duration = stt.duration
            else:
                transcription = "MOCK: transcripción simulada del audio"
                transcription_model = None
                duration = None
            timings["stt"] = (time.perf_counter() - stt_started) * 1000.0
            _push(
                "stt",
                {
                    "transcription": transcription,
                    "transcription_model": transcription_model,
                    "duration": duration,
                },
            )

            chat_started = time.perf_counter()
            result = chat_service.answer_voice_query(
                auth=auth,
                conversation_id=conversation_id,
                transcription=transcription,
                background_tasks=background_tasks,
                on_delta=_emit_delta,
                prepared_conversation=conversation,
                on_answer_ready=_on_answer_ready,
            )
            timings["chat"] = (time.perf_counter() - chat_started) * 1000.0
            if not result:
                _push(
                    "error",
                    {
                        "detail": "Conversation not found",
                        "status": status.HTTP_404_NOT_FOUND,
                    },
                )
                return
            if "LLM_FAILED_PARTIAL:" in (result.audit_log.get("observaciones") or ""):
                _push(
                    "warning",
                    {
                        "code": "LLM_FAILED_PARTIAL",
                        "detail": "La respuesta se interrumpió y se conservó el texto recibido.",
                    },
                )

            response_audio_bytes = b""
            response_content_type = "audio/wav"
            tts_started = time.perf_counter()
            tts_first_chunk_ms = 0.0
            synth: Optional[SynthesisResult] = None
            if settings.tts_enabled:
                session = _get_tts_session()
                if session is not None:
                    # Idempotente: en el pipeline real `finish` ya se invocó vía
                    # `on_answer_ready` antes de persistir; si el fake/servicio no
                    # llamó el callback, se completa acá con la respuesta final.
                    session.finish(result.response)
                    tts_submit_at = session.first_submit_at
                    if tts_submit_at is not None:
                        tts_started = tts_submit_at
                        timings["tts_first_start"] = (
                            tts_submit_at - preflight_started_at
                        ) * 1000.0
                    synth = session.finalize()
                    timings["tts_segments"] = float(session.segment_count)
                if synth is None:
                    synth = SynthesisResult(
                        audio_bytes=b"",
                        content_type="audio/wav",
                        model="tts",
                        ok=False,
                        error="tts session unavailable",
                    )
                tts_first_chunk_ms = float(getattr(synth, "first_chunk_ms", 0.0) or 0.0)
                if synth.ok:
                    response_audio_bytes = synth.audio_bytes
                    response_content_type = synth.content_type
                else:
                    partial_audio = bool(
                        tts_chunks_sent and getattr(synth, "audio_bytes", b"")
                    )
                    if partial_audio:
                        # TTS SSE cortado a mitad: conservar lo ya emitido.
                        response_audio_bytes = synth.audio_bytes
                        response_content_type = synth.content_type
                        _push(
                            "warning",
                            {
                                "code": "TTS_FAILED_PARTIAL",
                                "detail": "El audio se interrumpió y se conservó lo recibido.",
                            },
                        )
                    logger.warning(
                        "TTS failed conversation_id=%s model=%s error=%s",
                        conversation_id,
                        synth.model,
                        synth.error,
                    )
                    current = result.audit_log.get("observaciones") or ""
                    audit_repository.update_observaciones(
                        result.audit_log["id"],
                        f"{current} | TTS_FAILED: {synth.error}",
                    )
            timings["tts"] = (time.perf_counter() - tts_started) * 1000.0
            if tts_first_chunk_ms:
                timings["tts_first_chunk"] = tts_first_chunk_ms

            audio_base64 = None
            audio_content_type = None
            if response_audio_bytes:
                audio_base64 = base64.b64encode(response_audio_bytes).decode("ascii")
                audio_content_type = response_content_type

            background_tasks.add_task(
                _persist_audio_interaction_bg,
                audio_service,
                auth=auth,
                conversation_id=conversation_id,
                message_id=result.assistant_message["id"],
                audio_bytes=audio_bytes,
                source_filename=source_filename,
                source_content_type=source_content_type,
                transcription=transcription,
                transcription_model=transcription_model,
                duracion_segundos=duration,
                response_audio_bytes=response_audio_bytes,
                response_content_type=response_content_type,
                ensure_user=False,
            )
            out = ChatVoiceOut(
                response=result.response,
                sources=[SourceOut(**s) for s in result.sources],
                transcription=transcription,
                audio_interaction=None,
                audio_base64=audio_base64,
                audio_content_type=audio_content_type,
                audit_id=uuid.UUID(result.audit_log["id"]),
                conversation_id=result.conversation_id,
                user_message=_message_out(result.user_message),
                assistant_message=_message_out(result.assistant_message),
            ).model_dump(mode="json")
            total_ms = (time.perf_counter() - request_started) * 1000.0
            timings["total"] = total_ms
            timings["preflight"] = preflight_ms
            timings["total_client"] = (time.perf_counter() - preflight_started_at) * 1000.0
            if tts_first_chunk_at is not None:
                timings["time_to_first_audio"] = (
                    tts_first_chunk_at - preflight_started_at
                ) * 1000.0
            logger.info(
                "voice_stream_timing conversation_id=%s audit_id=%s total_ms=%.1f stages_ms=%s",
                result.conversation_id,
                result.audit_log.get("id"),
                total_ms,
                {key: round(value, 1) for key, value in timings.items()},
            )
            _push("done", out)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "voice_stream_failed conversation_id=%s error=%s", conversation_id, exc
            )
            _push("error", {"detail": "No fue posible procesar la consulta."})
        finally:
            if tts_session is not None:
                tts_session.abort()
            _push("end", None)

    async def _event_generator():
        yield ": stream-open\n\n"
        task = asyncio.create_task(asyncio.to_thread(_worker))
        deltas_sent = 0
        try:
            while True:
                kind, data = await queue.get()
                if kind == "end":
                    break
                if kind == "delta":
                    deltas_sent += 1
                    yield _sse_event("delta", {"text": data})
                elif kind == "stt":
                    yield _sse_event("stt", data)
                elif kind == "audio_chunk":
                    yield _sse_event("audio_chunk", data)
                elif kind == "done":
                    if deltas_sent == 0:
                        final_text = data.get("response") or ""
                        if final_text:
                            yield _sse_event("delta", {"text": final_text})
                    yield _sse_event("done", data)
                elif kind == "error":
                    yield _sse_event("error", data)
                elif kind == "warning":
                    yield _sse_event("warning", data)
            await task
        except asyncio.CancelledError:
            # Cliente desconectado: el worker sigue y persiste la respuesta.
            raise

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
        background=background_tasks,
    )


@router.post("/voice", response_model=ChatVoiceOut)
async def chat_voice(
    response: Response,
    background_tasks: BackgroundTasks,
    audio: UploadFile = File(...),
    consent_external_processing: bool = Form(default=False),
    conversation_id: int = Query(...),
    auth: AuthContext = Depends(get_auth_context),
    chat_service: ChatService = Depends(_get_chat_service),
    audio_service: AudioService = Depends(_get_audio_service),
    transcription_service: TranscriptionService = Depends(_get_transcription_service),
    synthesis_service: SynthesisService = Depends(_get_synthesis_service),
    audit_repository: AuditRepository = Depends(_get_audit_repository),
) -> ChatVoiceOut:
    """Procesa una consulta por audio: STT, pipeline RAG+LLM y TTS.

    Guard: usuario autenticado. Multipart: `audio` (file), `consent_external_processing`
    (debe ser true), query `conversation_id`.
    Errores: 400 sin consentimiento; 503 si no se puede auditar el consentimiento o
    falla STT; 404 si la conversación no es del usuario.
    Efectos secundarios: auditoría `VOICE_EXTERNAL_PROCESSING_CONSENT` (fail-closed
    antes de cualquier proveedor externo), persiste audio original/respuesta en
    storage y metadata, nota `TTS_FAILED` si falla síntesis (degradación graceful).
    """
    _require_voice_consent(
        consent_external_processing, audit_repository, auth, conversation_id
    )

    request_started = time.perf_counter()
    stage_timings_ms: dict[str, float] = {}
    stage_started = time.perf_counter()
    audio_bytes = await audio.read()
    stage_timings_ms["audio_read"] = (time.perf_counter() - stage_started) * 1000.0

    transcription: str
    transcription_model = None
    duration = None
    stt_provider_ms = 0.0
    stage_started = time.perf_counter()
    if settings.stt_enabled:
        stt = await run_in_threadpool(
            transcription_service.transcribe,
            audio_bytes,
            audio.filename or "audio",
            audio.content_type,
        )
        if not stt.ok:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="No fue posible transcribir el audio. Intenta nuevamente.",
            )
        transcription = stt.text
        transcription_model = stt.model
        duration = stt.duration
        stt_provider_ms = float(getattr(stt, "elapsed_ms", 0.0) or 0.0)
    else:
        transcription = "MOCK: transcripción simulada del audio"
    stage_timings_ms["stt"] = (time.perf_counter() - stage_started) * 1000.0
    stage_timings_ms["stt_provider"] = stt_provider_ms

    stage_started = time.perf_counter()
    result = await run_in_threadpool(
        chat_service.answer_voice_query,
        auth=auth,
        conversation_id=conversation_id,
        transcription=transcription,
        background_tasks=background_tasks,
    )
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    stage_timings_ms["chat_pipeline"] = (time.perf_counter() - stage_started) * 1000.0

    response_audio_bytes = b""
    response_content_type = "audio/wav"
    tts_provider_ms = 0.0
    tts_model = None
    tts_chars = 0
    stage_started = time.perf_counter()
    if settings.tts_enabled:
        synth = await run_in_threadpool(synthesis_service.synthesize, result.response)
        tts_model = synth.model
        tts_chars = len(result.response or "")
        tts_provider_ms = float(getattr(synth, "elapsed_ms", 0.0) or 0.0)
        if synth.ok:
            response_audio_bytes = synth.audio_bytes
            response_content_type = synth.content_type
        else:
            logger.warning(
                "TTS failed conversation_id=%s model=%s error=%s",
                conversation_id,
                synth.model,
                synth.error,
            )
            current = result.audit_log.get("observaciones") or ""
            audit_repository.update_observaciones(
                result.audit_log["id"],
                f"{current} | TTS_FAILED: {synth.error}",
            )
    stage_timings_ms["tts"] = (time.perf_counter() - stage_started) * 1000.0
    stage_timings_ms["tts_provider"] = tts_provider_ms

    audio_base64 = None
    audio_content_type = None
    if response_audio_bytes:
        # Audio inline: el cliente reproduce sin un segundo GET a /chat/audio.
        audio_base64 = base64.b64encode(response_audio_bytes).decode("ascii")
        audio_content_type = response_content_type

    # La persistencia (subidas a Storage + fila audio_interactions) es
    # secuencial pero diferida tras la respuesta HTTP para no sumar ~0.9 s.
    stage_timings_ms["audio_persistence"] = 0.0
    background_tasks.add_task(
        _persist_audio_interaction_bg,
        audio_service,
        auth=auth,
        conversation_id=conversation_id,
        message_id=result.assistant_message["id"],
        audio_bytes=audio_bytes,
        source_filename=audio.filename,
        source_content_type=audio.content_type,
        transcription=transcription,
        transcription_model=transcription_model,
        duracion_segundos=duration,
        response_audio_bytes=response_audio_bytes,
        response_content_type=response_content_type,
        # El pipeline de chat ya resolvió/creó el usuario en esta misma request.
        ensure_user=False,
    )
    total_ms = (time.perf_counter() - request_started) * 1000.0
    meta = {
        "stt_model": transcription_model,
        "stt_bytes": len(audio_bytes),
        "stt_duration_s": duration,
        "stt_text_len": len(transcription or ""),
        "tts_model": tts_model,
        "tts_chars": tts_chars,
        "tts_bytes": len(response_audio_bytes),
        "audio_inline_bytes": len(response_audio_bytes),
        "persistence_scheduled": True,
    }
    logger.info(
        "voice_endpoint_timing conversation_id=%s audit_id=%s status=200 total_ms=%.1f "
        "stages_ms=%s meta=%s",
        result.conversation_id,
        result.audit_log.get("id"),
        total_ms,
        {key: round(value, 1) for key, value in stage_timings_ms.items()},
        meta,
    )
    warn_slow_stages(
        stage_timings_ms,
        operation="voice_endpoint",
        context={
            "conversation_id": result.conversation_id,
            "audit_id": result.audit_log.get("id"),
        },
    )
    # Server-Timing permite ver el desglose por etapa en DevTools > Network sin
    # revisar logs (CORS expone este header en main.py).
    server_timing = ", ".join(
        [
            f"audio_read;dur={round(float(stage_timings_ms.get('audio_read', 0.0)), 1)}",
            f"stt;dur={round(float(stage_timings_ms.get('stt', 0.0)), 1)}",
            f"chat;dur={round(float(stage_timings_ms.get('chat_pipeline', 0.0)), 1)}",
            f"tts;dur={round(float(stage_timings_ms.get('tts', 0.0)), 1)}",
            f"store;dur={round(float(stage_timings_ms.get('audio_persistence', 0.0)), 1)}",
            f"total;dur={round(total_ms, 1)}",
        ]
    )
    response.headers["Server-Timing"] = server_timing

    return ChatVoiceOut(
        response=result.response,
        sources=[SourceOut(**s) for s in result.sources],
        transcription=transcription,
        audio_interaction=None,
        audio_base64=audio_base64,
        audio_content_type=audio_content_type,
        audit_id=uuid.UUID(result.audit_log["id"]),
        conversation_id=result.conversation_id,
        user_message=_message_out(result.user_message),
        assistant_message=_message_out(result.assistant_message),
    )


@router.get("/audio/{audio_interaction_id}")
def get_audio_response(
    audio_interaction_id: int,
    auth: AuthContext = Depends(get_auth_context),
    audio_service: AudioService = Depends(_get_audio_service),
) -> Response:
    """Descarga inline el audio de respuesta TTS de una interacción de voz.

    Guard: usuario autenticado y dueño del audio; 403 si pertenece a otro usuario,
    404 si no existe o no tiene audio de respuesta. Cache privado de 1 hora.
    """
    try:
        audio_data = audio_service.get_response_audio(
            audio_interaction_id=audio_interaction_id,
            auth=auth,
        )
    except PermissionError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No autorizado para acceder a este audio",
        )

    if not audio_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Audio no encontrado",
        )

    audio_bytes, content_type = audio_data
    return Response(
        content=audio_bytes,
        media_type=content_type,
        headers={
            "Content-Disposition": "inline",
            "Cache-Control": "private, max-age=3600",
        },
    )


@router.post("/feedback", response_model=ChatFeedbackOut)
def chat_feedback(
    payload: ChatFeedbackIn,
    auth: AuthContext = Depends(get_auth_context),
) -> ChatFeedbackOut:
    """Registra rating (1-5) y comentario opcional para un mensaje del usuario.

    Guard: usuario autenticado; 404 si el mensaje no existe o no es accesible.
    Asocia el feedback al `audit_id` de la respuesta evaluada.
    """
    fb = _get_chat_service().create_feedback(
        auth=auth,
        message_id=payload.message_id,
        rating=payload.rating,
        comment=payload.comment,
        audit_id=str(payload.audit_id),
    )
    if not fb:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")

    return ChatFeedbackOut(
        id=fb["id"],
        message_id=fb["message_id"],
        rating=fb["rating"],
        comment=fb.get("comment"),
        audit_id=uuid.UUID(fb["audit_id"]),
        created_at=fb["created_at"],
    )
