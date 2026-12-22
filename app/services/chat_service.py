"""Pipeline central de consultas del asistente academico institucional.

Este modulo orquesta el flujo completo de una consulta de chat (texto o voz) y
de su regeneracion. Responsabilidades:

- Resolver el usuario (`app_users`) y verificar la pertenencia y propiedad de la
  conversacion (aislamiento por usuario e institucion; recurso ajeno = None/404).
- Aplicar la politica de anonimizacion PII antes de cualquier llamada externa
  (retrieval, LLM, judge) con comportamiento fail-closed si el detector no esta
  disponible.
- Ejecutar retrieval RAG aislado por institucion, construir el historial previo
  de la conversacion y generar la respuesta con el LLM (OpenRouter) o con los
  fallbacks controlados (mock / guard de dominio / mensaje de indisponibilidad).
- Evaluar opcionalmente con LLM-as-a-Judge (muestreo configurable) y registrar
  handoff/escalamiento a operador humano cuando corresponde.
- Persistir mensajes, auditoria, trazabilidad de fuentes (`message_documents`) y
  mappings PII, restaurando la informacion PII en la respuesta antes de
  persistirla (desanonimizacion local).

Reglas e invariantes que NO deben romperse:

- Toda consulta a una institucion distinta devuelve None (la ruta responde 404).
- El texto anonimizado es el que llega al proveedor externo; el original queda
  en el mensaje/audit (`pregunta_original`), nunca al reves.
- Si la politica PII esta activa y el detector no esta disponible, se falla
  cerrado: no se hacen llamadas externas y se registra `PII_UNAVAILABLE`.
- Las notas de trazabilidad van en `observaciones` del audit con prefijos fijos
  (`LLM:`, `LLM_FAILED:`, `GUARD:`, `RETRIEVAL:`, `MOCK:`, `JUDGE:ok`,
  `JUDGE_FAILED`, `JUDGE:skipped_sample`, `PII:n`, `DEANON:n`, `HANDOFF:<motivo>`,
  `PII_UNAVAILABLE`, `TTS_FAILED` en la capa de voz). No cambiar los prefijos sin
  actualizar consumidores/métricas.
- La precedencia de configuracion operativa es institucional > global
  (`config_parametros`) > `settings`/.env.
- Los fallos de persistencia de trazabilidad o de creacion del escalamiento no
  deben tumbar la respuesta ya generada (se registran como warning).
"""
from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, List, Optional

from app.core.config import settings
from app.core.timing import warn_slow_stages
from app.services.config_service import ConfigService
from app.core.security import AuthContext
from app.repositories.audit_repository import AuditRepository
from app.repositories.conversations_repository import ConversationsRepository
from app.repositories.feedback_repository import FeedbackRepository
from app.repositories.messages_repository import MessagesRepository
from app.repositories.message_documents_repository import MessageDocumentsRepository
from app.repositories.users_repository import UsersRepository
from app.services.generation_service import GenerationService
from app.services.handoff_service import HandoffService
from app.services.judge_service import JudgeService
from app.services.pii_service import PiiService
from app.services.retrieval_service import RetrievalService
from app.utils.tokens import count_tokens

logger = logging.getLogger(__name__)

def _persist_message_documents_bg(
    repository: MessageDocumentsRepository,
    rows: List[dict],
    conversation_id: int,
    audit_id: Any,
) -> None:
    """Persiste trazabilidad `message_documents` fuera de la respuesta HTTP."""
    started = time.perf_counter()
    try:
        repository.insert_message_documents(rows)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Message_documents persist failed conversation_id=%s error=%s",
            conversation_id,
            exc,
        )
    finally:
        logger.info(
            "chat_bg_timing task=message_documents conversation_id=%s audit_id=%s elapsed_ms=%.1f rows=%s",
            conversation_id,
            audit_id,
            (time.perf_counter() - started) * 1000.0,
            len(rows),
        )


def _touch_conversation_bg(
    repository: ConversationsRepository,
    conversation_id: int,
    audit_id: Any,
) -> None:
    """Actualiza la marca de actividad de la conversación fuera de la respuesta."""
    started = time.perf_counter()
    try:
        repository.touch_conversation(conversation_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Conversation touch failed conversation_id=%s error=%s",
            conversation_id,
            exc,
        )
    finally:
        logger.info(
            "chat_bg_timing task=touch_conversation conversation_id=%s audit_id=%s elapsed_ms=%.1f",
            conversation_id,
            audit_id,
            (time.perf_counter() - started) * 1000.0,
        )


# Respuesta fija cuando el retrieval RAG no recupera ningun chunk: la consulta se
# considera fuera de dominio institucional (guard) y no se llama al LLM.
class _StreamingPiiRestorer:
    """Restaura tokens PII en streaming sin emitir tokens incompletos.

    Si un chunk termina en un `[` sin `]` posterior, se retiene desde ese `[`
    hasta que cierre el token (o termine el stream). El texto restaurado emitido
    equivale exactamente a `PiiService.restore(texto_completo, mappings)`.
    """

    def __init__(self, mappings: List[dict]) -> None:
        self._mappings = mappings
        self._buffer = ""

    def _restore(self, text: str) -> str:
        if not text:
            return ""
        return PiiService.restore(text, self._mappings)

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buffer += chunk
        last_open = self._buffer.rfind("[")
        if last_open != -1 and "]" not in self._buffer[last_open:]:
            safe = self._buffer[:last_open]
            self._buffer = self._buffer[last_open:]
        else:
            safe = self._buffer
            self._buffer = ""
        return self._restore(safe)

    def flush(self) -> str:
        if not self._buffer:
            return ""
        tail = self._buffer
        self._buffer = ""
        return self._restore(tail)


def _create_handoff_bg(
    handoff_service: HandoffService,
    audit_repository: AuditRepository,
    *,
    institucion_id: Optional[int],
    conversation_id: int,
    message_id: int,
    audit_id: str,
    external_auth_id: str,
    motivo: str,
    resumen: str,
    observaciones_previas: str,
) -> None:
    """Crea el escalamiento y anota HANDOFF en audit fuera de la respuesta HTTP."""
    started = time.perf_counter()
    try:
        escalation = handoff_service.create_escalation(
            institucion_id=institucion_id,
            conversacion_id=conversation_id,
            mensaje_id=message_id,
            audit_id=audit_id,
            external_auth_id=external_auth_id,
            motivo=motivo,
            resumen=resumen,
        )
        if escalation:
            audit_repository.update_observaciones(
                audit_id, f"{observaciones_previas} | HANDOFF:{motivo}"
            )
    except Exception as exc:  # noqa: BLE001 - fallo posterior a la respuesta
        logger.warning(
            "Escalation creation failed conversation_id=%s error=%s",
            conversation_id,
            exc,
        )
    finally:
        logger.info(
            "chat_bg_timing task=handoff conversation_id=%s audit_id=%s motivo=%s elapsed_ms=%.1f",
            conversation_id,
            audit_id,
            motivo,
            (time.perf_counter() - started) * 1000.0,
        )


DOMAIN_GUARD_MESSAGE = (
    "No tengo información institucional suficiente para responder esa consulta. "
    "Por favor, reformule su pregunta dentro del ámbito académico institucional."
)

# Respuesta fija cuando el LLM falla o la politica PII no pudo aplicarse
# (fail-closed). Tambien se usa como centinela en `_build_history` para excluir
# turnos de asistente fallidos del historial.
LLM_UNAVAILABLE_MESSAGE = (
    "No fue posible generar la respuesta en este momento. Intenta nuevamente."
)


@dataclass
class ChatResult:
    """Resultado completo de una consulta de chat ya persistida.

    Attributes:
        conversation_id: Conversacion a la que pertenece el turno.
        user_message: Fila del mensaje USER creado/recuperado en Supabase.
        response: Texto final de la respuesta del asistente (ya restaurado PII).
        assistant_message: Fila del mensaje ASSISTANT persistido (con audit_id).
        audit_log: Fila del registro de auditoria creado para la respuesta.
        elapsed_ms: Tiempo del pipeline de respuesta (retrieval+generacion+judge).
        sources: Fuentes RAG usadas para trazabilidad (documento, pagina, score).
        timings_ms: Desglose opcional de latencias por fase del pipeline.
    """
    conversation_id: int
    user_message: dict
    response: str
    assistant_message: dict
    audit_log: dict
    elapsed_ms: float
    sources: List[dict] = field(default_factory=list)
    timings_ms: dict[str, float] = field(default_factory=dict)


class ChatService:
    """Orquestador de consultas del chat y feedback asociado.

    Las dependencias (repositorios y servicios) se inyectan opcionalmente para
    pruebas; si no se pasan se instancian las implementaciones reales. Marca si
    GenerationService/JudgeService fueron inyectados para respetar esa instancia
    y no reconstruirla al resolver el modelo por institucion.
    """

    def __init__(
        self,
        conversations_repository: Optional[ConversationsRepository] = None,
        messages_repository: Optional[MessagesRepository] = None,
        audit_repository: Optional[AuditRepository] = None,
        feedback_repository: Optional[FeedbackRepository] = None,
        users_repository: Optional[UsersRepository] = None,
        retrieval_service: Optional[RetrievalService] = None,
        message_documents_repository: Optional[MessageDocumentsRepository] = None,
        generation_service: Optional[GenerationService] = None,
        pii_service: Optional[PiiService] = None,
        judge_service: Optional[JudgeService] = None,
        handoff_service: Optional[HandoffService] = None,
    ) -> None:
        self.conversations_repository = conversations_repository or ConversationsRepository()
        self.messages_repository = messages_repository or MessagesRepository()
        self.audit_repository = audit_repository or AuditRepository()
        self.feedback_repository = feedback_repository or FeedbackRepository()
        self.users_repository = users_repository or UsersRepository()
        self.retrieval_service = retrieval_service or RetrievalService()
        self.message_documents_repository = message_documents_repository or MessageDocumentsRepository()
        self.generation_service = generation_service or GenerationService()
        self.pii_service = pii_service or PiiService()
        self.judge_service = judge_service or JudgeService()
        # Flags para saber si el servicio vino inyectado (tests) y no reemplazarlo.
        self._generation_service_injected = generation_service is not None
        self._judge_service_injected = judge_service is not None
        self.handoff_service = handoff_service or HandoffService()

    def get_owned_conversation(self, conversation_id: int, external_auth_id: str, institucion_id: int = None) -> Optional[dict]:
        """Devuelve la conversacion solo si pertenece al usuario y a la institucion.

        La institucion ya se filtra en el repositorio (conversacion de otra
        institucion no se encuentra). Si el `external_auth_id` no coincide con el
        dueno, retorna None para que la capa API responda 404 (no revelar
        existencia de recursos ajenos).
        """
        conversation = self.conversations_repository.get_conversation(conversation_id, institucion_id=institucion_id)
        if not conversation or conversation.get("external_auth_id") != external_auth_id:
            return None
        # Si se pasó institucion_id y el recurso pertenece a otra, ya filtrado por repo; 
        # si no coincide el external_auth_id, es 404 (no existe para este usuario/institución)
        return conversation

    def answer_text_query(
        self,
        auth: AuthContext,
        conversation_id: int,
        message: str,
        background_tasks: Optional[Any] = None,
        on_delta: Optional[Any] = None,
        prepared_conversation: Optional[dict] = None,
    ) -> Optional[ChatResult]:
        """Procesa una consulta de chat de texto por el pipeline RAG+LLM completo.

        Retorna None si la conversacion no existe o no pertenece al usuario.
        `background_tasks` (FastAPI BackgroundTasks) difiere escrituras no
        críticas (`message_documents`, `touch_conversation`, `handoff`) tras la
        respuesta. `on_delta(texto)` habilita streaming del LLM (texto ya
        restaurado de PII). `prepared_conversation` evita repetir la lectura de
        la conversación cuando la ruta ya la validó (endpoint streaming).
        """
        return self._answer_query(
            auth,
            conversation_id,
            message,
            origin="text",
            background_tasks=background_tasks,
            on_delta=on_delta,
            prepared_conversation=prepared_conversation,
        )

    def answer_voice_query(
        self,
        auth: AuthContext,
        conversation_id: int,
        transcription: str,
        background_tasks: Optional[Any] = None,
        on_delta: Optional[Any] = None,
        prepared_conversation: Optional[dict] = None,
        on_answer_ready: Optional[Any] = None,
    ) -> Optional[ChatResult]:
        """Procesa una consulta de voz con la transcripcion ya obtenida por STT.

        Con `stt_enabled=False` usa el camino mock historico (`_answer_voice_mock`);
        con STT real habilitado reutiliza el mismo pipeline que el texto,
        marcando `origin="voice"` en las notas de auditoria. `on_delta` habilita
        streaming del texto del LLM (restaurado de PII) antes del TTS final.
        """
        if not settings.stt_enabled:
            return self._answer_voice_mock(auth, conversation_id, transcription)
        return self._answer_query(
            auth,
            conversation_id,
            transcription,
            origin="voice",
            background_tasks=background_tasks,
            on_delta=on_delta,
            prepared_conversation=prepared_conversation,
            on_answer_ready=on_answer_ready,
        )

    def _answer_query(
        self,
        auth: AuthContext,
        conversation_id: int,
        message: str,
        origin: str,
        background_tasks: Optional[Any] = None,
        on_delta: Optional[Any] = None,
        prepared_conversation: Optional[dict] = None,
        on_answer_ready: Optional[Any] = None,
    ) -> Optional[ChatResult]:
        """Pipeline completo de respuesta para una consulta (texto o voz real).

        Orden de etapas (el orden importa para latencias y trazabilidad):
        1) alta/recuperacion del usuario y validacion de institucion;
        2) verificacion de propiedad de la conversacion;
        3) lectura de config PII y anonimizacion (fail-closed si detector cae);
        4) persistencia del mensaje USER (con `contenido_anonimizado`);
        5) retrieval RAG (si `embeddings_enabled`), guard si no hay chunks;
        6) generacion LLM o fallback controlado (mock / LLM_FAILED);
        7) judge opcional con muestreo y su nota en `observaciones`;
        8) desanonimizacion local de la respuesta (`DEANON`);
        9) evaluacion de handoff/escalamiento;
        10) persistencia de ASSISTANT, audit, mappings PII, trazabilidad de fuentes,
            escalamiento y `touch_conversation`.

        Retorna None si la conversacion no pertenece al usuario/institucion.
        Lanza HTTPException(403) si el usuario no tiene institucion (salvo
        platform admin).
        Efectos secundarios: escritura en Supabase (mensajes, audit, mappings,
        message_documents, notificaciones de escalamiento, conversacion) y
        llamadas externas a OpenRouter (embeddings/LLM/judge).
        """
        service_started = time.perf_counter()
        timings_ms: dict[str, float] = {}
        timings_ms["user_lookup"] = 0.0
        from fastapi import HTTPException
        # Se exige institucion activa; solo platform admin puede operar sin ella.
        if auth.institucion_id is None and not auth.is_platform_admin:
            raise HTTPException(status_code=403, detail="Institution membership required")
        conversation = prepared_conversation or self.get_owned_conversation(
            conversation_id, auth.external_auth_id, auth.institucion_id
        )
        if (
            not conversation
            or conversation.get("external_auth_id") != auth.external_auth_id
            or (
                auth.institucion_id is not None
                and conversation.get("institucion_id") not in (None, auth.institucion_id)
            )
        ):
            return None

        phase_started = time.perf_counter()
        config = ConfigService()
        # Precedencia: override institucional > global en config_parametros > .env.
        pii_enabled = config.get_bool(
            "pii_anonymization_enabled",
            auth.institucion_id,
            settings.pii_anonymization_enabled,
        )
        timings_ms["config_lookup"] = (time.perf_counter() - phase_started) * 1000.0
        query_text = message
        # Texto que efectivamente viaja al proveedor externo (anonimizado si PII ON).
        contenido_anonimizado: Optional[str] = None
        pending_mappings: List[dict] = []
        pii_count = 0
        pii_fail_closed = False
        pii_result = None
        phase_started = time.perf_counter()
        if pii_enabled:
            pii_result = self.pii_service.anonymize(
                message,
                user_profile={
                    # Perfil ya resuelto/cacheado por get_auth_context (sin query extra).
                    "full_name": auth.profile_full_name or auth.full_name,
                    "email": auth.profile_email or auth.email,
                },
            )
            if pii_result.available:
                query_text = pii_result.text
                contenido_anonimizado = pii_result.text
                pending_mappings = pii_result.mappings
                pii_count = pii_result.detected_count
            else:
                # Fail-closed: si la politica PII esta activa y el detector no esta
                # disponible, se aborta sin llamadas externas (retrieval/LLM/judge)
                # y se responde el mensaje generico con nota PII_UNAVAILABLE.
                pii_fail_closed = True
                logger.warning(
                    "PII policy enabled but detector unavailable; external calls skipped conversation_id=%s",
                    conversation_id,
                )
        timings_ms["pii"] = (time.perf_counter() - phase_started) * 1000.0
        # La carga del detector PII ocurre en startup (PII_WARMUP_ON_STARTUP);
        # se conserva la clave en 0.0 por compatibilidad de logs/diagnóstico.
        timings_ms["pii_engine_load_once"] = 0.0

        # Streaming de texto: restaura tokens PII antes de emitir (reteniendo
        # un posible token partido entre chunks).
        stream_restorer: Optional[_StreamingPiiRestorer] = (
            _StreamingPiiRestorer(pending_mappings)
            if on_delta is not None and pending_mappings
            else None
        )

        generation_started_holder: dict[str, Optional[float]] = {"value": None}
        first_delta_recorded = False

        def _emit_delta(chunk: str) -> None:
            nonlocal first_delta_recorded
            if on_delta is None or not chunk:
                return
            if not first_delta_recorded and generation_started_holder["value"] is not None:
                timings_ms["generation_ttft"] = (
                    time.perf_counter() - generation_started_holder["value"]
                ) * 1000.0
                first_delta_recorded = True
            if stream_restorer is not None:
                safe = stream_restorer.feed(chunk)
                if safe:
                    on_delta(safe)
            else:
                on_delta(chunk)

        def _flush_stream_restorer() -> None:
            if stream_restorer is None or on_delta is None:
                return
            tail = stream_restorer.flush()
            if tail:
                on_delta(tail)

        phase_started = time.perf_counter()

        def _persist_user_message() -> dict:
            started = time.perf_counter()
            row = self.messages_repository.create_message(
                conversation_id=conversation_id,
                external_auth_id=auth.external_auth_id,
                role="USER",
                content=message,
                contenido_anonimizado=contenido_anonimizado,
            )
            timings_ms["user_message_persistence"] = (
                time.perf_counter() - started
            ) * 1000.0
            return row

        # Con retrieval activo, el mensaje USER se persiste en paralelo con la
        # consulta de embedding/RAG (su id solo hace falta al construir el
        # historial y persistir el turno ASSISTANT, que esperan al future).
        parallel_retrieval = bool(settings.embeddings_enabled and not pii_fail_closed)
        persist_pool = None
        user_message_future = None
        user_message: Optional[dict] = None
        if parallel_retrieval:
            from concurrent.futures import ThreadPoolExecutor

            persist_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="chat-persist")
            user_message_future = persist_pool.submit(_persist_user_message)
        else:
            user_message = _persist_user_message()

        start = time.perf_counter()
        embedding_model = None
        modelo_ia = "mock"
        tokens_input: Optional[int] = None
        tokens_output: Optional[int] = None
        score_fidelidad: Optional[float] = None
        score_relevancia: Optional[float] = None
        score_contexto: Optional[float] = None
        handoff_motivo: Optional[str] = None
        handoff_resumen: Optional[str] = None
        sources: List[dict] = []
        retrieved = None
        timings_ms["retrieval"] = 0.0
        timings_ms["generation"] = 0.0
        timings_ms["judge"] = 0.0
        judge_enabled = False
        generation_model: Optional[str] = None
        generation_elapsed_ms = 0.0
        generation_chars = 0
        timings_ms["history_build"] = 0.0
        timings_ms["generation_llm"] = 0.0
        timings_ms["generation_ttft"] = 0.0
        timings_ms["generation_overhead"] = 0.0
        timings_ms["pii_restore"] = 0.0
        if pii_fail_closed:
            # Camino fail-closed: sin retrieval ni LLM; tokens aproximados por palabras.
            answer = LLM_UNAVAILABLE_MESSAGE
            observaciones = f"PII_UNAVAILABLE: {pii_result.error} [{origin}]"
            tokens_input = len(query_text.split())
            tokens_output = len(answer.split())
        else:
            # `llm_enabled` se resuelve antes del retrieval (config cacheada) para
            # poder prefetchear el historial en paralelo con el retrieval.
            config_started = time.perf_counter()
            llm_enabled = (
                config.get_bool("llm_enabled", auth.institucion_id, settings.llm_enabled)
                if settings.embeddings_enabled
                else False
            )
            timings_ms["llm_config"] = (time.perf_counter() - config_started) * 1000.0
            history: List[dict] = []
            history_future = None
            try:
                if persist_pool is not None and llm_enabled:
                    voice_history = origin == "voice"
                    history_token_limit = (
                        int(getattr(settings, "llm_voice_history_max_tokens", 300) or 0)
                        if voice_history
                        else None
                    )
                    history_message_limit = (
                        int(getattr(settings, "llm_voice_history_max_messages", 2) or 0)
                        if voice_history
                        else None
                    )

                    def _timed_history() -> List[dict]:
                        # Espera la persistencia USER (en el mismo pool) y recién
                        # entonces arma el historial excluyendo el mensaje actual.
                        row = (
                            user_message_future.result()
                            if user_message_future is not None
                            else user_message
                        )
                        started = time.perf_counter()
                        built = self._build_history(
                            conversation_id,
                            row["id"],
                            max_tokens=history_token_limit,
                            max_messages=history_message_limit,
                        )
                        timings_ms["history_build"] = (time.perf_counter() - started) * 1000.0
                        return built

                    history_future = persist_pool.submit(_timed_history)
                retrieval_started = time.perf_counter()
                # Retrieval aislado por institucion; solo se ejecuta si embeddings esta ON.
                retrieved = self.retrieval_service.retrieve(query_text, auth.institucion_id) if settings.embeddings_enabled else None
                timings_ms["retrieval"] = (time.perf_counter() - retrieval_started) * 1000.0
                # Sub-tiempos del retrieval (embedding HTTP, params, RPC, post-proceso)
                # reportados por RetrievalService; compatibles con fakes de tests.
                for sub_stage, sub_ms in (getattr(retrieved, "timings_ms", None) or {}).items():
                    timings_ms[f"retrieval_{sub_stage}"] = float(sub_ms or 0.0)
                if user_message_future is not None:
                    user_message = user_message_future.result()
                if history_future is not None:
                    # El historial se leyó en paralelo con el retrieval: solo
                    # agrega tiempo si fue más lento que el retrieval.
                    history = history_future.result()
            finally:
                if persist_pool is not None:
                    persist_pool.shutdown(wait=False)
            if retrieved is not None and not retrieved.ok:
                # Fallo del retrieval (p.ej. Supabase/embeddings caidos): fallback mock
                # controlado para no romper la conversacion.
                logger.warning(
                    "Retrieval failed falling back to mock conversation_id=%s error=%s",
                    conversation_id,
                    retrieved.error,
                )
                answer = f"MOCK: Recibí tu consulta institucional: {message}"
                observaciones = f"MOCK: sin evaluación automática [{origin}]"
                tokens_input = len(query_text.split())
                tokens_output = len(answer.split())
            elif retrieved is not None and retrieved.ok and not retrieved.chunks:
                # Guard de dominio: sin contexto institucional recuperado no se
                # consulta al LLM; se responde el mensaje de guard y se evalua
                # si corresponde derivar a operador humano.
                answer = DOMAIN_GUARD_MESSAGE
                observaciones = f"GUARD: sin contexto institucional recuperado [{origin}]"
                tokens_input = len(query_text.split())
                tokens_output = len(answer.split())
                handoff_motivo = self.handoff_service.should_escalate(
                    message,
                    institucion_id=auth.institucion_id,
                    guard_triggered=True,
                )
                if handoff_motivo:
                    handoff_resumen = message
            elif retrieved is not None and retrieved.ok:
                embedding_model = settings.embedding_model
                if origin == "voice":
                    max_voice_chunks = int(
                        getattr(settings, "llm_voice_max_context_chunks", 2) or 0
                    )
                    if max_voice_chunks > 0 and len(retrieved.chunks) > max_voice_chunks:
                        retrieved.chunks = retrieved.chunks[:max_voice_chunks]
                        retrieved.total = len(retrieved.chunks)
                # Fuentes expuestas al cliente; el score se acota a [0, 1].
                sources = [
                    {
                        "document_id": chunk.document_id,
                        "document": chunk.document_title,
                        "page": chunk.page_number,
                        "similarity_score": min(1.0, max(0.0, chunk.similarity)),
                    }
                    for chunk in retrieved.chunks
                ]
                generation_service = (
                    self._generation_service_for(
                        config, auth.institucion_id, origin=origin
                    )
                    if llm_enabled
                    else self.generation_service
                )
                if llm_enabled:
                    # Historial ya prefetcheado en paralelo con el retrieval.
                    generation_kwargs: dict[str, Any] = {}
                    if origin == "voice":
                        generation_kwargs.update(
                            {
                                "max_tokens": settings.llm_voice_max_tokens,
                                "voice_mode": True,
                            }
                        )
                    if on_delta is not None:
                        generation_kwargs["on_delta"] = _emit_delta
                    generation_started = time.perf_counter()
                    generation_started_holder["value"] = generation_started
                    generation = generation_service.generate(
                        query_text,
                        retrieved.chunks,
                        history=history,
                        **generation_kwargs,
                    )
                    # Emite el remanente retenido por el restaurador PII (token
                    # partido al final) antes de continuar con la persistencia.
                    _flush_stream_restorer()
                    timings_ms["generation"] = (time.perf_counter() - generation_started) * 1000.0
                    generation_model = generation.model
                    generation_elapsed_ms = float(getattr(generation, "elapsed_ms", 0.0) or 0.0)
                    # Tiempo atribuible a la llamada HTTP al LLM (reportado por el
                    # cliente OpenRouter) vs overhead local (prompt, parseo, etc.).
                    timings_ms["generation_llm"] = generation_elapsed_ms
                    timings_ms["generation_overhead"] = max(
                        0.0, timings_ms["generation"] - generation_elapsed_ms
                    )
                    if generation.ok:
                        answer = generation.text
                        modelo_ia = generation.model
                        tokens_input = generation.tokens_input
                        tokens_output = generation.tokens_output
                        observaciones = f"LLM: OpenRouter (contexto RAG) [{origin}]"
                        judge_config_started = time.perf_counter()
                        judge_enabled = config.get_bool(
                            "judge_enabled", auth.institucion_id, settings.judge_enabled
                        )
                        timings_ms["judge_config"] = (
                            time.perf_counter() - judge_config_started
                        ) * 1000.0
                        if judge_enabled and self._judge_selected_for_sampling(
                            config, auth.institucion_id
                        ):
                            judge_service = self._judge_service_for(config, auth.institucion_id)
                            judge_started = time.perf_counter()
                            judge = judge_service.evaluate(
                                question=query_text,
                                answer=answer,
                                chunks=retrieved.chunks,
                            )
                            timings_ms["judge"] = (time.perf_counter() - judge_started) * 1000.0
                            if judge.ok:
                                score_fidelidad = judge.fidelidad
                                score_relevancia = judge.relevancia
                                score_contexto = judge.contexto
                                observaciones = f"{observaciones} | JUDGE:ok ({judge.model})"
                            else:
                                # El fallo del juez no invalida la respuesta generada.
                                observaciones = f"{observaciones} | JUDGE_FAILED: {judge.error}"
                        elif judge_enabled:
                            # Juez activo pero la consulta no cayo en la muestra configurable.
                            observaciones = f"{observaciones} | JUDGE:skipped_sample"
                    else:
                        partial_text = (
                            generation.text
                            if on_delta is not None
                            and getattr(generation, "partial", False)
                            and generation.text
                            else ""
                        )
                        if partial_text:
                            # Fallo mid-stream con texto ya emitido: se conserva
                            # el parcial (el cliente ya lo recibió) en lugar de
                            # reemplazarlo por el mensaje genérico.
                            logger.error(
                                "LLM stream partial failure conversation_id=%s model=%s error=%s",
                                conversation_id,
                                generation.model,
                                generation.error,
                            )
                            answer = partial_text
                            modelo_ia = generation.model
                            tokens_input = generation.tokens_input
                            tokens_output = generation.tokens_output
                            observaciones = (
                                f"LLM_FAILED_PARTIAL: {generation.error} [{origin}]"
                            )
                            handoff_motivo = self.handoff_service.should_escalate(
                                message,
                                institucion_id=auth.institucion_id,
                                llm_failed=True,
                            )
                            if handoff_motivo:
                                handoff_resumen = f"Fallo del modelo: {generation.error}"
                        else:
                            # Fallback controlado si el LLM falla: mensaje generico,
                            # nota LLM_FAILED y potencial handoff por fallo de modelo.
                            logger.error(
                                "LLM generation failed conversation_id=%s model=%s error=%s",
                                conversation_id,
                                generation.model,
                                generation.error,
                            )
                            answer = LLM_UNAVAILABLE_MESSAGE
                            modelo_ia = generation.model
                            observaciones = f"LLM_FAILED: {generation.error} [{origin}]"
                            handoff_motivo = self.handoff_service.should_escalate(
                                message,
                                institucion_id=auth.institucion_id,
                                llm_failed=True,
                            )
                            if handoff_motivo:
                                handoff_resumen = f"Fallo del modelo: {generation.error}"
                else:
                    # LLM deshabilitado: respuesta mock que muestra conteo y preview
                    # del primer fragmento recuperado (utilidad de desarrollo).
                    preview = retrieved.chunks[0].chunk_text[:200]
                    answer = (
                        f"MOCK: Recuperé {retrieved.total} fragmentos relevantes. "
                        f"Primer fragmento: {preview} "
                        f"(respuesta real pendiente de OpenRouter)."
                    )
                    modelo_ia = "mock-retrieval"
                    observaciones = f"RETRIEVAL: contexto recuperado; respuesta pendiente de OpenRouter [{origin}]"
                    tokens_input = len(query_text.split())
                    tokens_output = len(answer.split())
            else:
                # Embeddings deshabilitados: no hay retrieval ni guard; mock directo.
                answer = f"MOCK: Recibí tu consulta institucional: {message}"
                observaciones = f"MOCK: sin evaluación automática [{origin}]"
                tokens_input = len(query_text.split())
                tokens_output = len(answer.split())
        # Nota PII:n ademas de las notas propias del camino seguido.
        if pii_enabled and not pii_fail_closed:
            observaciones = f"{observaciones} | PII:{pii_count}"
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        # Desanonimizacion local: la respuesta almacenada y devuelta conserve el
        # texto original del usuario aunque el proveedor solo vio tokens [PII_*].
        deanon_count = 0
        if pii_enabled and not pii_fail_closed and pending_mappings:
            restore_started = time.perf_counter()
            restored = self.pii_service.restore(answer, pending_mappings)
            timings_ms["pii_restore"] = (time.perf_counter() - restore_started) * 1000.0
            if restored != answer:
                answer = restored
                deanon_count = len(pending_mappings)
                observaciones = f"{observaciones} | DEANON:{deanon_count}"

        # Si ningun camino previo decidio handoff (guard/LLM), se evaluan triggers
        # generales (p.ej. frustracion) sobre el mensaje original.
        if not handoff_motivo:
            handoff_motivo = self.handoff_service.should_escalate(
                message,
                institucion_id=auth.institucion_id,
            )
            if handoff_motivo:
                handoff_resumen = message

        # Aviso temprano con la respuesta final ya desanonimizada: la ruta de
        # voz lo usa para arrancar TTS en paralelo con la persistencia del turno.
        callback_started = time.perf_counter()
        if on_answer_ready is not None:
            try:
                on_answer_ready(answer)
            except Exception as exc:  # noqa: BLE001 - no debe tumbar la respuesta
                logger.warning(
                    "on_answer_ready callback failed conversation_id=%s error=%s",
                    conversation_id,
                    exc,
                )
        timings_ms["answer_ready_callback"] = (
            time.perf_counter() - callback_started
        ) * 1000.0

        phase_started = time.perf_counter()
        assistant_msg = None
        audit_log = None
        timings_ms["persist_turn_rpc"] = 0.0
        create_turn = getattr(self.messages_repository, "create_assistant_turn", None)
        if create_turn is not None:
            turn_started = time.perf_counter()
            try:
                turn = create_turn(
                    conversation_id=conversation_id,
                    external_auth_id=auth.external_auth_id,
                    content=answer,
                    proveedor_ia="OpenRouter",
                    modelo_ia=modelo_ia,
                    temperatura=0.2,
                    tokens_input=tokens_input,
                    tokens_output=tokens_output,
                    tiempo_respuesta_ms=elapsed_ms,
                    pregunta_original=message,
                    pregunta_anonimizada=contenido_anonimizado,
                    respuesta_texto=answer,
                    observaciones=observaciones,
                    embedding_model=embedding_model,
                    institucion_id=auth.institucion_id,
                    score_fidelidad=score_fidelidad,
                    score_relevancia=score_relevancia,
                    score_contexto=score_contexto,
                )
                if turn:
                    assistant_msg = turn.get("assistant_message")
                    audit_log = turn.get("audit_log")
            except Exception as exc:  # noqa: BLE001 - fallback si falta la RPC
                logger.warning(
                    "create_assistant_turn RPC failed; fallback secuencial conversation_id=%s error=%s",
                    conversation_id,
                    exc,
                )
            timings_ms["persist_turn_rpc"] = (time.perf_counter() - turn_started) * 1000.0

        if assistant_msg is not None and audit_log is not None:
            # Turno persistido en una sola ida y vuelta (RPC create_assistant_turn).
            timings_ms["persist_assistant"] = 0.0
            timings_ms["audit_insert"] = 0.0
        else:
            phase_started = time.perf_counter()
            assistant_msg = self.messages_repository.create_message(
                conversation_id=conversation_id,
                external_auth_id=auth.external_auth_id,
                role="ASSISTANT",
                content=answer,
                proveedor_ia="OpenRouter",
                modelo_ia=modelo_ia,
                temperatura=0.2,
                tokens_input=tokens_input,
                tokens_output=tokens_output,
                tiempo_respuesta_ms=elapsed_ms,
            )
            timings_ms["persist_assistant"] = (time.perf_counter() - phase_started) * 1000.0

            audit_started = time.perf_counter()
            audit_log = self.audit_repository.create_audit_log(
                conversation_id=conversation_id,
                message_id=assistant_msg["id"],
                external_auth_id=auth.external_auth_id,
                pregunta_original=message,
                pregunta_anonimizada=contenido_anonimizado,
                respuesta_texto=answer,
                proveedor_ia="OpenRouter",
                modelo_ia=assistant_msg.get("modelo_ia") or "mock",
                tokens_input=tokens_input,
                tokens_output=tokens_output,
                tiempo_respuesta_ms=elapsed_ms,
                observaciones=observaciones,
                embedding_model=embedding_model,
                institucion_id=auth.institucion_id,
                score_fidelidad=score_fidelidad,
                score_relevancia=score_relevancia,
                score_contexto=score_contexto,
            )
            timings_ms["audit_insert"] = (time.perf_counter() - audit_started) * 1000.0
            link_started = time.perf_counter()
            # Vincula el mensaje con su audit (trazabilidad bidireccional).
            assistant_msg = (
                self.messages_repository.update_message_audit_id(assistant_msg["id"], audit_log["id"])
                or assistant_msg
            )
            timings_ms["audit_link_and_pii"] = (time.perf_counter() - link_started) * 1000.0

        # Los mappings PII se persisten asociados al audit para permitir
        # desanonimizacion posterior (regenerate) y purgado por TTL.
        if pending_mappings:
            pii_started = time.perf_counter()
            self.pii_service.persist_mappings(
                pending_mappings,
                audit_id=audit_log["id"],
                external_auth_id=auth.external_auth_id,
                institucion_id=auth.institucion_id,
            )
            if assistant_msg is not None and audit_log is not None:
                timings_ms["audit_link_and_pii"] = (
                    time.perf_counter() - pii_started
                ) * 1000.0
        elif "audit_link_and_pii" not in timings_ms:
            timings_ms["audit_link_and_pii"] = 0.0
        documents_started = time.perf_counter()
        if sources:
            # Trazabilidad por chunk: enlaza mensaje/audit con documento,
            # version y chunk usados; un fallo aqui no invalida la respuesta.
            traceability_rows = [
                {
                    "mensaje_id": assistant_msg["id"],
                    "audit_id": audit_log["id"],
                    "documento_id": source["document_id"],
                    "documento_version_id": chunk.document_version_id,
                    "chunk_id": chunk.chunk_id,
                    "similarity_score": source["similarity_score"],
                    "page_number": chunk.page_number,
                }
                for source, chunk in zip(sources, retrieved.chunks)
            ]
            if background_tasks is not None:
                background_tasks.add_task(
                    _persist_message_documents_bg,
                    self.message_documents_repository,
                    traceability_rows,
                    conversation_id,
                    audit_log["id"],
                )
            else:
                try:
                    self.message_documents_repository.insert_message_documents(traceability_rows)
                except Exception as exc:
                    logger.warning(
                        "Message_documents persist failed conversation_id=%s error=%s",
                        conversation_id,
                        exc,
                    )
        timings_ms["message_documents"] = (time.perf_counter() - documents_started) * 1000.0
        handoff_started = time.perf_counter()
        if handoff_motivo:
            if background_tasks is not None:
                background_tasks.add_task(
                    _create_handoff_bg,
                    self.handoff_service,
                    self.audit_repository,
                    institucion_id=auth.institucion_id,
                    conversation_id=conversation_id,
                    message_id=assistant_msg["id"],
                    audit_id=audit_log["id"],
                    external_auth_id=auth.external_auth_id,
                    motivo=handoff_motivo,
                    resumen=handoff_resumen or "",
                    observaciones_previas=observaciones,
                )
            else:
                try:
                    # Idempotencia del escalamiento gestionada por HandoffService
                    # (clave handoff:{audit_id}); si se crea, se anota HANDOFF en audit.
                    escalation = self.handoff_service.create_escalation(
                        institucion_id=auth.institucion_id,
                        conversacion_id=conversation_id,
                        mensaje_id=assistant_msg["id"],
                        audit_id=audit_log["id"],
                        external_auth_id=auth.external_auth_id,
                        motivo=handoff_motivo,
                        resumen=handoff_resumen or "",
                    )
                    if escalation:
                        new_obs = f"{observaciones} | HANDOFF:{handoff_motivo}"
                        self.audit_repository.update_observaciones(audit_log["id"], new_obs)
                        audit_log["observaciones"] = new_obs
                except Exception as exc:  # noqa: BLE001
                    # Fallo de escalamiento no debe perder la respuesta ya guardada.
                    logger.warning(
                        "Escalation creation failed conversation_id=%s error=%s",
                        conversation_id,
                        exc,
                    )
        timings_ms["handoff"] = (time.perf_counter() - handoff_started) * 1000.0
        touch_started = time.perf_counter()
        # Actualiza la marca de actividad de la conversacion (no borra nada).
        if background_tasks is not None:
            background_tasks.add_task(
                _touch_conversation_bg,
                self.conversations_repository,
                conversation_id,
                audit_log["id"],
            )
        else:
            self.conversations_repository.touch_conversation(conversation_id)
        timings_ms["touch_conversation"] = (time.perf_counter() - touch_started) * 1000.0
        timings_ms["persistence_and_handoff"] = (time.perf_counter() - phase_started) * 1000.0
        timings_ms["service_total"] = (time.perf_counter() - service_started) * 1000.0
        rounded_timings = {key: round(value, 1) for key, value in timings_ms.items()}
        logger.info(
            "chat_timing conversation_id=%s audit_id=%s origin=%s judge_enabled=%s "
            "timings_ms=%s pipeline_ms=%.1f model=%s chunks=%s tokens_in=%s tokens_out=%s",
            conversation_id,
            audit_log.get("id"),
            origin,
            judge_enabled,
            rounded_timings,
            elapsed_ms,
            generation_model or modelo_ia,
            len(getattr(retrieved, "chunks", None) or []),
            tokens_input,
            tokens_output,
        )
        warn_slow_stages(
            rounded_timings,
            operation="chat_pipeline",
            context={
                "conversation_id": conversation_id,
                "audit_id": audit_log.get("id"),
                "origin": origin,
                "model": generation_model or modelo_ia,
            },
        )
        return ChatResult(
            conversation_id=conversation_id,
            user_message=user_message,
            response=answer,
            assistant_message=assistant_msg,
            audit_log=audit_log,
            elapsed_ms=elapsed_ms,
            sources=sources,
            timings_ms=timings_ms,
        )

    def regenerate(self, auth: AuthContext, conversation_id: int) -> Optional[dict]:
        """Regenera la última respuesta del asistente reemplazándola in-place (S11).

        Reutiliza el último turno (USER + ASSISTANT) y re-ejecuta el pipeline
        (RAG + LLM + judge). No agrega un turno nuevo: actualiza el mensaje del
        asistente y crea un nuevo `audit_log`.

        Detalles clave:
        - El mensaje USER no se duplica: se reutiliza su `contenido_anonimizado`
          (o el original si no hubo anonimizacion) como consulta al retrieval/LLM.
        - No se re-ejecuta la anonimizacion (reutiliza la pregunta ya anonimizada);
          si habia mappings PII del audit anterior, se restauran en la respuesta
          con `DEANON:` y nota `PII:`.
        - No re-evalua handoff (la regeneracion solo actualiza respuesta/audit).
        - Si la conversacion no pertenece al usuario o no hay turno ASSISTANT
          previo con USER anterior, retorna None (la ruta responde 404).
        Efectos secundarios: update del mensaje ASSISTANT, nuevo audit_log,
        reemplazo de filas de trazabilidad en `message_documents`, touch de la
        conversacion y llamadas externas al LLM/juez.
        """
        self.users_repository.get_or_create_user(auth)
        conversation = self.get_owned_conversation(conversation_id, auth.external_auth_id, auth.institucion_id)
        if not conversation:
            return None

        messages = self.messages_repository.get_conversation_messages(conversation_id)
        assistant_idx: Optional[int] = None
        last_assistant: Optional[dict] = None
        # Busca el ULTIMO mensaje ASSISTANT de la conversacion.
        for i, m in enumerate(messages):
            if m.get("rol_mensaje") == "ASSISTANT":
                last_assistant = m
                assistant_idx = i
        if last_assistant is None or assistant_idx is None:
            return None

        # El turno USER que corresponde es el ultimo USER anterior a ese ASSISTANT.
        user_msg: Optional[dict] = None
        for m in reversed(messages[:assistant_idx]):
            if m.get("rol_mensaje") == "USER":
                user_msg = m
                break
        if user_msg is None:
            return None

        config = ConfigService()
        pii_enabled = config.get_bool(
            "pii_anonymization_enabled",
            auth.institucion_id,
            settings.pii_anonymization_enabled,
        )
        # Se prioriza el texto ya anonimizado para no reenviar PII al proveedor.
        query_text = user_msg.get("contenido_anonimizado") or user_msg.get("contenido_texto") or ""

        start = time.perf_counter()
        embedding_model = None
        modelo_ia = "mock"
        tokens_input: Optional[int] = None
        tokens_output: Optional[int] = None
        score_fidelidad: Optional[float] = None
        score_relevancia: Optional[float] = None
        score_contexto: Optional[float] = None
        sources: List[dict] = []
        answer: Optional[str] = None
        observaciones = ""

        if settings.embeddings_enabled:
            retrieved = self.retrieval_service.retrieve(query_text, auth.institucion_id)
            if retrieved is not None and retrieved.ok and retrieved.chunks:
                embedding_model = settings.embedding_model
                sources = [
                    {
                        "document_id": chunk.document_id,
                        "document": chunk.document_title,
                        "page": chunk.page_number,
                        "similarity_score": min(1.0, max(0.0, chunk.similarity)),
                    }
                    for chunk in retrieved.chunks
                ]
                if config.get_bool("llm_enabled", auth.institucion_id, settings.llm_enabled):
                    # Historial excluyendo el USER actual; el ASSISTANT previo esta
                    # en la lista pero el LLM recibe nueva respuesta para el turno.
                    history = self._build_history(conversation_id, exclude_id=user_msg["id"])
                    generation_service = self._generation_service_for(config, auth.institucion_id)
                    generation = generation_service.generate(query_text, retrieved.chunks, history=history)
                    if generation.ok:
                        answer = generation.text
                        modelo_ia = generation.model
                        tokens_input = generation.tokens_input
                        tokens_output = generation.tokens_output
                        observaciones = "LLM: OpenRouter (contexto RAG) [regenerate]"
                        if config.get_bool("judge_enabled", auth.institucion_id, settings.judge_enabled):
                            if self._judge_selected_for_sampling(config, auth.institucion_id):
                                judge_service = self._judge_service_for(config, auth.institucion_id)
                                judge = judge_service.evaluate(
                                    question=query_text, answer=answer, chunks=retrieved.chunks
                                )
                                if judge.ok:
                                    score_fidelidad = judge.fidelidad
                                    score_relevancia = judge.relevancia
                                    score_contexto = judge.contexto
                                    observaciones = f"{observaciones} | JUDGE:ok ({judge.model})"
                                else:
                                    observaciones = f"{observaciones} | JUDGE_FAILED: {judge.error}"
                            else:
                                observaciones = f"{observaciones} | JUDGE:skipped_sample"
                    else:
                        answer = LLM_UNAVAILABLE_MESSAGE
                        modelo_ia = generation.model
                        observaciones = f"LLM_FAILED: {generation.error} [regenerate]"
                else:
                    preview = retrieved.chunks[0].chunk_text[:200]
                    answer = (
                        f"MOCK: Recuperé {retrieved.total} fragmentos relevantes. "
                        f"Primer fragmento: {preview} (respuesta real pendiente de OpenRouter)."
                    )
                    modelo_ia = "mock-retrieval"
                    observaciones = "RETRIEVAL: contexto recuperado; respuesta pendiente de OpenRouter [regenerate]"
                    tokens_input = len(query_text.split())
                    tokens_output = len(answer.split())
            else:
                # Sin chunks (o retrieval fallido) se responde el guard de dominio.
                answer = DOMAIN_GUARD_MESSAGE
                observaciones = "GUARD: sin contexto institucional recuperado [regenerate]"
                tokens_input = len(query_text.split())
                tokens_output = len(answer.split())
        else:
            answer = f"MOCK: Recibí tu consulta institucional: {user_msg.get('contenido_texto')}"
            observaciones = "MOCK: sin evaluación automática [regenerate]"
            tokens_input = len(query_text.split())
            tokens_output = len(answer.split())

        elapsed_ms = (time.perf_counter() - start) * 1000.0

        # Restauracion PII usando los mappings del audit previo del mismo mensaje
        # (la regeneracion no genera mappings nuevos). Cualquier error del repo se
        # ignora: la respuesta queda con tokens anonimizados antes que fallar.
        if pii_enabled and last_assistant.get("audit_id"):
            try:
                repo = getattr(self.pii_service, "repository", None)
                mappings = repo.list_by_audit(last_assistant["audit_id"]) if repo else []
            except Exception:  # noqa: BLE001
                mappings = []
            if mappings:
                restored = self.pii_service.restore(answer, mappings)
                if restored != answer:
                    answer = restored
                    observaciones = f"{observaciones} | DEANON:{len(mappings)} | PII:{len(mappings)}"

        # Reemplazo in-place del contenido del ultimo mensaje ASSISTANT.
        assistant_msg = self.messages_repository.update_message(
            last_assistant["id"],
            contenido_texto=answer,
            proveedor_ia="OpenRouter",
            modelo_ia=modelo_ia,
            temperatura=0.2,
            tokens_input=tokens_input,
            tokens_output=tokens_output,
            tiempo_respuesta_ms=elapsed_ms,
        ) or last_assistant

        # Nuevo audit para la regeneracion (historial de auditoria no se pierde).
        audit_log = self.audit_repository.create_audit_log(
            conversation_id=conversation_id,
            message_id=last_assistant["id"],
            external_auth_id=auth.external_auth_id,
            pregunta_original=user_msg.get("contenido_texto"),
            pregunta_anonimizada=user_msg.get("contenido_anonimizado"),
            respuesta_texto=answer,
            proveedor_ia="OpenRouter",
            modelo_ia=modelo_ia,
            tokens_input=tokens_input,
            tokens_output=tokens_output,
            tiempo_respuesta_ms=elapsed_ms,
            observaciones=observaciones,
            embedding_model=embedding_model,
            institucion_id=auth.institucion_id,
            score_fidelidad=score_fidelidad,
            score_relevancia=score_relevancia,
            score_contexto=score_contexto,
        )
        assistant_msg = (
            self.messages_repository.update_message_audit_id(last_assistant["id"], audit_log["id"])
            or assistant_msg
        )

        if sources:
            try:
                # Reemplaza la trazabilidad del mensaje con las fuentes del nuevo audit.
                traceability_rows = [
                    {
                        "mensaje_id": last_assistant["id"],
                        "audit_id": audit_log["id"],
                        "documento_id": source["document_id"],
                        "documento_version_id": chunk.document_version_id,
                        "chunk_id": chunk.chunk_id,
                        "similarity_score": source["similarity_score"],
                        "page_number": chunk.page_number,
                    }
                    for source, chunk in zip(sources, retrieved.chunks)
                ]
                self.message_documents_repository.insert_message_documents(traceability_rows)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Message_documents persist failed conversation_id=%s error=%s", conversation_id, exc)

        self.conversations_repository.touch_conversation(conversation_id)
        return {
            "conversation_id": conversation_id,
            "response": answer,
            "sources": sources,
            "audit_id": audit_log["id"],
            "assistant_message": assistant_msg,
        }

    def _judge_selected_for_sampling(
        self,
        config: ConfigService,
        institucion_id: Optional[int],
    ) -> bool:
        """Decide si esta consulta se evalúa con el juez.

        `judge_sample_rate` permite mantener el juez fuera de la ruta crítica
        (RNF-05) y evaluar solo una fracción configurable de consultas.
        0.0 = ninguna; 1.0 = todas (corridas de evaluación).
        Precedencia del parametro: institucional > global > settings; el valor se
        acota a [0.0, 1.0] por seguridad.
        """
        rate = config.get_float(
            "judge_sample_rate", institucion_id, settings.judge_sample_rate
        )
        rate = min(1.0, max(0.0, rate))
        if rate <= 0.0:
            return False
        if rate >= 1.0:
            return True
        return random.random() < rate

    def _generation_service_for(
        self,
        config: ConfigService,
        institucion_id: Optional[int],
        origin: str = "text",
    ) -> GenerationService:
        """Resuelve el modelo de generación con precedencia institucional.

        Orden: institución > global (`config_parametros`) > `settings`/.env.
        Para `origin="voice"`, si `llm_voice_model` está definido (institución,
        global o `.env`) se usa ese modelo con `llm_voice_reasoning_effort`
        (default `""`, sin razonamiento) para evitar modelos cuyo streaming de
        contenido llega en ráfaga al final. Si no hay override de voz, aplica el
        modelo normal `llm_model`.
        Si el servicio fue inyectado (tests), se respeta sin cambios.
        Si el modelo resuelto coincide con el actual y el razonamiento efectivo
        también, reutiliza la instancia; si no, crea un GenerationService nuevo
        conservando temperatura/max_tokens/system_prompt del servicio base.
        """
        if self._generation_service_injected:
            return self.generation_service
        model = config.get_str("llm_model", institucion_id, settings.llm_model)
        voice_reasoning: Optional[str] = None
        if origin == "voice":
            voice_model = config.get_str(
                "llm_voice_model", institucion_id, settings.llm_voice_model or ""
            )
            if voice_model:
                model = voice_model
                voice_reasoning = config.get_str(
                    "llm_voice_reasoning_effort",
                    institucion_id,
                    settings.llm_voice_reasoning_effort or "",
                )
        current_reasoning = getattr(self.generation_service, "reasoning_effort", "") or ""
        if model == self.generation_service.model and (
            voice_reasoning is None or voice_reasoning == current_reasoning
        ):
            return self.generation_service
        kwargs: dict[str, Any] = {
            "model": model,
            "temperature": self.generation_service.temperature,
            "max_tokens": self.generation_service.max_tokens,
            "system_prompt": self.generation_service.system_prompt,
        }
        if voice_reasoning is not None:
            kwargs["reasoning_effort"] = voice_reasoning
        return GenerationService(**kwargs)

    def _judge_service_for(
        self,
        config: ConfigService,
        institucion_id: Optional[int],
    ) -> JudgeService:
        """Resuelve el modelo del juez con precedencia institucional.

        Orden: institución > global (`config_parametros`) > `settings`/.env.
        Respeta la instancia inyectada en tests; si crea una nueva conserva
        temperature/max_tokens del servicio base.
        """
        if self._judge_service_injected:
            return self.judge_service
        model = config.get_str("judge_model", institucion_id, settings.judge_model)
        if model == self.judge_service.model:
            return self.judge_service
        return JudgeService(
            model=model,
            temperature=self.judge_service.temperature,
            max_tokens=self.judge_service.max_tokens,
        )

    def _build_history(
        self,
        conversation_id: int,
        exclude_id: int,
        *,
        max_tokens: Optional[int] = None,
        max_messages: Optional[int] = None,
    ) -> List[dict]:
        """Construye el historial reciente para el prompt del LLM.

        Parametros:
            conversation_id: Conversacion cuyos mensajes se leen.
            exclude_id: id del mensaje USER actual a excluir (se envia como consulta).

        Reglas:
            - Si `llm_history_enabled` esta OFF retorna lista vacia.
            - Solo incluye turnos USER/ASSISTANT con contenido; usa
              `contenido_anonimizado` cuando existe (no filtrar PII al LLM).
            - Excluye respuestas que fueron `LLM_UNAVAILABLE_MESSAGE`.
            - Recorta desde el final (mensajes mas recientes) respetando un tope de
              tokens (`llm_history_max_tokens`) y de cantidad de mensajes
              (`llm_history_max_messages`), y restaura el orden cronologico.
            - El historial es de la conversacion (ya aislada por usuario), por lo
              que no se mezclan turnos de otras conversaciones/usuarios.
        """
        if not settings.llm_history_enabled:
            return []
        messages = self.messages_repository.get_conversation_messages(conversation_id)
        history: List[tuple[int, str, str]] = []
        for row in messages:
            role = row.get("rol_mensaje")
            content = row.get("contenido_anonimizado") or row.get("contenido_texto")
            if role not in ("USER", "ASSISTANT") or not content:
                continue
            if int(row["id"]) == exclude_id:
                continue
            if role == "ASSISTANT" and content == LLM_UNAVAILABLE_MESSAGE:
                continue
            history.append((int(row["id"]), role, content))

        budget_limit = (
            settings.llm_history_max_tokens if max_tokens is None else max_tokens
        )
        message_limit = (
            settings.llm_history_max_messages if max_messages is None else max_messages
        )
        budget = 0
        selected: List[tuple[int, str, str]] = []
        for message_id, role, content in reversed(history):
            budget += count_tokens(content)
            if budget > budget_limit or len(selected) >= message_limit:
                break
            selected.append((message_id, role, content))
        selected.reverse()

        return [
            {"role": "user" if role == "USER" else "assistant", "content": content}
            for _, role, content in selected
        ]

    def _answer_voice_mock(
        self,
        auth: AuthContext,
        conversation_id: int,
        transcription: str,
    ) -> Optional[ChatResult]:
        """Camino mock historico de voz cuando `stt_enabled=False`.

        Persiste el turno USER (transcripcion), genera una respuesta simulada fija
        y su audit con nota `MOCK: sin evaluación automática [voice]`, sin
        retrieval ni llamadas externas. Retorna None si la conversacion no es del
        usuario/institucion.
        """
        self.users_repository.get_or_create_user(auth)
        conversation = self.get_owned_conversation(conversation_id, auth.external_auth_id, auth.institucion_id)
        if not conversation:
            return None

        user_message = self.messages_repository.create_message(
            conversation_id=conversation_id,
            external_auth_id=auth.external_auth_id,
            role="USER",
            content=transcription,
        )

        start = time.perf_counter()
        answer = "MOCK: respuesta simulada basada en reglamentos institucionales (voz sin STT real)"
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        tokens_input = len(transcription.split())
        tokens_output = len(answer.split())
        assistant_msg = self.messages_repository.create_message(
            conversation_id=conversation_id,
            external_auth_id=auth.external_auth_id,
            role="ASSISTANT",
            content=answer,
            proveedor_ia="OpenRouter",
            modelo_ia="mock",
            temperatura=0.2,
            tokens_input=tokens_input,
            tokens_output=tokens_output,
            tiempo_respuesta_ms=elapsed_ms,
        )

        audit_log = self.audit_repository.create_audit_log(
            conversation_id=conversation_id,
            message_id=assistant_msg["id"],
            external_auth_id=auth.external_auth_id,
            pregunta_original=transcription,
            respuesta_texto=answer,
            proveedor_ia="OpenRouter",
            modelo_ia="mock",
            tokens_input=tokens_input,
            tokens_output=tokens_output,
            tiempo_respuesta_ms=elapsed_ms,
            observaciones="MOCK: sin evaluación automática [voice]",
            institucion_id=auth.institucion_id,
        )
        assistant_msg = (
            self.messages_repository.update_message_audit_id(assistant_msg["id"], audit_log["id"])
            or assistant_msg
        )
        self.conversations_repository.touch_conversation(conversation_id)
        return ChatResult(
            conversation_id=conversation_id,
            user_message=user_message,
            response=answer,
            assistant_message=assistant_msg,
            audit_log=audit_log,
            elapsed_ms=elapsed_ms,
            sources=[],
        )

    def create_feedback(
        self,
        auth: AuthContext,
        message_id: int,
        rating: int,
        comment: Optional[str],
        audit_id: str,
    ) -> Optional[dict]:
        """Registra feedback del usuario sobre un mensaje ASSISTANT propio.

        Valida doble aislamiento: el mensaje debe pertenecer al `external_auth_id`
        y su conversacion a la institucion del usuario. Retorna None si no existe
        o no cumple (la ruta responde 404). Efecto secundario: inserta en
        `feedback` via repositorio.
        """
        self.users_repository.get_or_create_user(auth)
        message = self.messages_repository.get_message(message_id)
        if not message or message.get("external_auth_id") != auth.external_auth_id:
            return None
        # Validación de institución: el mensaje debe pertenecer a la misma institución
        conversation = self.conversations_repository.get_conversation(
            message.get("conversacion_id"), institucion_id=auth.institucion_id
        )
        if not conversation:
            return None  # 404: mensaje de otra institución
        return self.feedback_repository.create_feedback(
            message_id=message_id,
            rating=rating,
            comment=comment,
            audit_id=audit_id,
            external_auth_id=auth.external_auth_id,
            institucion_id=auth.institucion_id,
        )
