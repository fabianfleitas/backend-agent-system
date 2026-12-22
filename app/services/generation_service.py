"""Servicio de generación de respuestas con LLM vía OpenRouter.

Responsabilidades:
- Construir el prompt (system prompt institucional + historial opcional +
  contexto RAG + pregunta) y llamar al cliente LLM compatible OpenAI.
- Devolver `GenerationResult` con texto, modelo, tokens de entrada/salida,
  latencia y estado `ok`/`error`.

Invariantes:
- La fuente de verdad es el contexto RAG (`chunks`); el historial solo ayuda a
  entender referencias de seguimiento. Sin chunks no se llama al LLM: se
  devuelve `ok=False`, `error='no context provided'`.
- Los fallos del cliente LLM no lanzan excepción: se devuelven como
  `GenerationResult` con `ok=False` y `text=""` para que el pipeline de chat
  aplique el fallback controlado (`LLM_FAILED`) y opcionalmente derive a humano.
- El system prompt prohibe Markdown y referencias a fuentes en el texto (se
  muestran aparte en la UI) para que la respuesta sea apta para TTS.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, List, Optional

from app.core.config import settings
from app.integrations.openrouter_client import (
    LLMClient,
    OpenRouterLLMClient,
    build_provider_preferences,
)
from app.services.retrieval_service import RetrievedChunk

logger = logging.getLogger(__name__)

# Prompt de sistema fijo: define dominio académico institucional, español en
# prosa continua apta para lectura en voz alta y restricción a la evidencia RAG.
SYSTEM_PROMPT = (
     "Eres un asistente académico institucional. Responde en español, en prosa continua "
    "y lenguaje natural, pensado para ser leído en voz alta. "
    "Usa SOLO el contexto institucional proporcionado como fuente de verdad; no inventes "
    "información ni respondas temas fuera del dominio académico-institucional. "
    "El historial solo sirve para entender referencias de seguimiento, no como fuente. "
    "No uses Markdown ni formato especial: no escribas asteriscos, negritas, guiones de "
    "lista, encabezados con almohadilla, comillas invertidas ni tablas. "
    "No menciones documentos, artículos, páginas, números de fuente ni referencias dentro "
    "de la respuesta. Las fuentes se muestran por separado en la interfaz; tú solo explica "
    "la respuesta con palabras. "
    "Si el contexto no alcanza, indica que no tienes información suficiente y sugiere "
    "consultar con Secretaría. Sé conciso, formal y claro."
)

# Versión compacta para voz: mismas reglas de dominio/formato con menos tokens
# de prefill (impacta directamente en el TTFT del LLM).
VOICE_SYSTEM_PROMPT = (
    "Eres un asistente académico institucional. Responde en español, en prosa "
    "natural apta para voz, sin Markdown ni referencias a documentos o páginas. "
    "Usa solo el contexto institucional como verdad; el historial solo aclara "
    "referencias y no es fuente. Si el contexto no alcanza, indica que no tienes "
    "información suficiente y sugiere consultar con Secretaría."
)


# Instrucción adicional cuando la respuesta se leerá por voz: acota extensión
# para reducir latencia de TTS y mejorar la escucha. El máximo de palabras se
# configura con LLM_VOICE_MAX_WORDS (default 40).
def voice_brevity_instruction(max_words: int) -> str:
    return (
        f" Responde de forma muy breve para ser leída en voz alta: como máximo "
        f"{max_words} palabras y dos o tres frases completas. Empieza con una "
        f"oración corta y directa."
    )


@dataclass
class GenerationResult:
    """Resultado de una generación LLM (éxito o fallo controlado)."""
    text: str
    model: str
    tokens_input: int
    tokens_output: int
    elapsed_ms: float = 0.0
    ok: bool = True
    error: Optional[str] = None
    # True si `text` es un parcial emitido antes de un fallo mid-stream.
    partial: bool = False


class GenerationService:
    """Ejecuta la generación de respuestas sobre el contexto recuperado."""

    def __init__(
        self,
        client: Optional[LLMClient] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        system_prompt: Optional[str] = None,
        provider: Optional[dict] = None,
        reasoning_effort: Optional[str] = None,
    ) -> None:
        # Resolución de parámetros: overrides explícitos > settings (.env).
        # El modelo suele venir resuelto por institución desde el pipeline de chat.
        resolved_model = model or settings.llm_model
        # Preferencias de proveedor/fallback de OpenRouter (orden y allow_fallbacks).
        resolved_provider = (
            provider
            if provider is not None
            else build_provider_preferences(
                settings.llm_provider_order,
                settings.llm_provider_allow_fallbacks,
            )
        )
        # None usa el default de settings; "" desactiva el razonamiento (útil
        # para modelos no-reasoning en voz).
        resolved_reasoning = (
            reasoning_effort
            if reasoning_effort is not None
            else (settings.llm_reasoning_effort or None)
        )
        self.reasoning_effort = resolved_reasoning or ""
        self.client = client or OpenRouterLLMClient(
            api_key=settings.openrouter_api_key or "",
            model=resolved_model,
            base_url=settings.openrouter_base_url,
            timeout=settings.llm_request_timeout,
            max_retries=settings.llm_max_retries,
            provider=resolved_provider,
            reasoning_effort=resolved_reasoning,
        )
        self.model = resolved_model
        self.temperature = (
            temperature if temperature is not None else settings.llm_temperature
        )
        self.max_tokens = max_tokens or settings.llm_max_tokens
        self.system_prompt = system_prompt or SYSTEM_PROMPT
        self._custom_system_prompt = system_prompt is not None
        self.voice_system_prompt = (
            system_prompt if self._custom_system_prompt else VOICE_SYSTEM_PROMPT
        )

    def generate(
        self,
        query: str,
        chunks: List[RetrievedChunk],
        history: Optional[List[dict]] = None,
        max_tokens: Optional[int] = None,
        voice_mode: bool = False,
        on_delta: Optional[Callable[[str], None]] = None,
    ) -> GenerationResult:
        """Genera una respuesta para la consulta usando chunks RAG e historial.

        Parámetros:
            query: pregunta del usuario (ya anonimizada si la política PII está ON).
            chunks: fragmentos recuperados que conforman la única fuente de verdad.
            history: turnos previos en formato chat (`role`/`content`), opcional.
            max_tokens: tope de tokens de salida; si es None usa `self.max_tokens`.
            voice_mode: si es True agrega instrucción de brevedad para TTS.
            on_delta: callback opcional de streaming; si se entrega y el cliente
                lo soporta, emite texto incremental por chunk.

        Retorna:
            `GenerationResult` con texto y métricas si tuvo éxito, o `ok=False`
            con `error` si no hay contexto o falla el proveedor. No lanza
            excepciones del cliente.

        Efecto secundario: llamada externa a OpenRouter (LLM).
        """
        if not chunks:
            # Sin evidencia recuperada no se invoca al LLM (evita alucinaciones).
            return GenerationResult(
                text="",
                model=self.model,
                tokens_input=0,
                tokens_output=0,
                ok=False,
                error="no context provided",
            )
        if voice_mode:
            max_chunk_chars = int(
                getattr(settings, "llm_voice_max_chunk_chars", 700) or 0
            )
            context = self._build_context(
                chunks, max_chunk_chars=max_chunk_chars if max_chunk_chars > 0 else None
            )
            use_compact = bool(
                getattr(settings, "llm_voice_compact_prompt", True)
                or self._custom_system_prompt
            )
            base_system_prompt = (
                self.voice_system_prompt if use_compact else self.system_prompt
            )
            max_words = max(10, int(getattr(settings, "llm_voice_max_words", 40) or 40))
            system_prompt = f"{base_system_prompt}{voice_brevity_instruction(max_words)}"
        else:
            context = self._build_context(chunks)
            system_prompt = self.system_prompt
        # Orden del prompt: system → historial previo → contexto RAG + pregunta actual.
        messages: List[dict] = [{"role": "system", "content": system_prompt}]
        if history:
            messages.extend(history)
        messages.append(
            {
                "role": "user",
                "content": f"Contexto institucional:\n{context}\n\nPregunta: {query}",
            }
        )
        stream_fn = getattr(self.client, "chat_completion_stream", None)
        if on_delta is not None and callable(stream_fn):
            response = stream_fn(
                messages=messages,
                temperature=self.temperature,
                max_tokens=max_tokens or self.max_tokens,
                on_delta=on_delta,
            )
        else:
            response = self.client.chat_completion(
                messages=messages,
                temperature=self.temperature,
                max_tokens=max_tokens or self.max_tokens,
            )
            # Fallback para clientes sin streaming: emite el texto completo una vez.
            if on_delta is not None and response.ok and response.text:
                on_delta(response.text)
        if not response.ok:
            # Fallo controlado: se registra y se devuelve resultado no-ok para que
            # el pipeline aplique fallback y, si corresponde, handoff. Si hubo
            # texto parcial en streaming, se conserva (partial=True).
            logger.error(
                "Generation failed model=%s error=%s elapsed_ms=%.1f partial=%s",
                self.model,
                response.error,
                response.elapsed_ms,
                response.partial,
            )
            keep_partial = on_delta is not None and response.partial
            return GenerationResult(
                text=response.text if keep_partial else "",
                model=self.model,
                tokens_input=response.prompt_tokens if keep_partial else 0,
                tokens_output=response.completion_tokens if keep_partial else 0,
                elapsed_ms=response.elapsed_ms,
                ok=False,
                error=response.error,
                partial=bool(keep_partial),
            )
        return GenerationResult(
            text=response.text,
            model=response.model,
            tokens_input=response.prompt_tokens,
            tokens_output=response.completion_tokens,
            elapsed_ms=response.elapsed_ms,
            ok=True,
        )

    def _build_context(
        self,
        chunks: List[RetrievedChunk],
        *,
        max_chunk_chars: Optional[int] = None,
    ) -> str:
        """Formatea los chunks como bloques numerados con título y página.

        El etiquetado `[Fuente N: ...]` permite al modelo citar evidencia durante
        el razonamiento; el system prompt le indica no exponer estas etiquetas en
        la respuesta final. `max_chunk_chars` trunca cada texto (usado en voz
        para reducir prefill).
        """
        blocks = []
        for i, chunk in enumerate(chunks):
            text = chunk.chunk_text
            if max_chunk_chars is not None and len(text) > max_chunk_chars:
                text = text[:max_chunk_chars]
            blocks.append(
                f"[Fuente {i + 1}: {chunk.document_title} | página {chunk.page_number}]\n{text}"
            )
        return "\n\n".join(blocks)
