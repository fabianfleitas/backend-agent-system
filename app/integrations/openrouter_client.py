"""Cliente LLM compatible OpenAI apuntando a OpenRouter.

Propósito:
- Definir ``LLMClient`` (protocolo) y ``OpenRouterLLMClient`` que ejecuta
  ``chat/completions`` contra ``OPENROUTER_BASE_URL`` con ``OPENROUTER_API_KEY``.
- Soportar enrutamiento de proveedor (``provider.order``/``allow_fallbacks``) y
  ``reasoning.effort`` vía ``extra_body`` cuando están configurados.

Comportamiento e invariantes:
- ``chat_completion`` nunca lanza por fallos del proveedor: devuelve un
  ``LLMResponse`` con ``ok=False`` y ``error`` para que el service aplique su
  fallback controlado y registre ``LLM_FAILED`` en auditoría.
- Se mide ``elapsed_ms`` con ``perf_counter`` (tiempo de la llamada real, útil
  para métricas/SLO).
- El modelo puede venir sobrescrito por institución en ``config_parametros``;
  el cliente recibe el modelo ya resuelto en su constructor.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, List, Optional, Protocol

logger = logging.getLogger(__name__)


@dataclass
class LLMResponse:
    """Resultado normalizado de una generación LLM.

    ``ok=False`` indica fallo del proveedor (``text=""``, tokens 0, ``error``
    con el mensaje). ``elapsed_ms`` siempre se completa cuando hay respuesta.
    """

    text: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    elapsed_ms: float = 0.0
    ok: bool = True
    error: Optional[str] = None
    # True si `text` contiene un parcial emitido antes de un fallo mid-stream.
    partial: bool = False


class LLMClient(Protocol):
    """Protocolo de cliente LLM de chat completion."""

    def chat_completion(
        self,
        messages: List[dict],
        temperature: float,
        max_tokens: int,
    ) -> LLMResponse: ...


def build_provider_preferences(order: str, allow_fallbacks: bool = True) -> Optional[dict]:
    """Convierte LLM_PROVIDER_ORDER (coma-separado) al formato de OpenRouter.

    Args:
        order: Lista de proveedores separados por coma (p. ej. "Groq,DeepInfra").
        allow_fallbacks: Si OpenRouter puede caer a otros proveedores.

    Returns:
        ``{"order": [...], "allow_fallbacks": bool}`` o ``None`` si no hay
        proveedores (enrutamiento automático por OpenRouter).
    """
    providers = [item.strip() for item in (order or "").split(",") if item.strip()]
    if not providers:
        return None
    return {"order": providers, "allow_fallbacks": allow_fallbacks}


class OpenRouterLLMClient:
    """Cliente de chat completions contra la API compatible OpenAI de OpenRouter."""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = "https://openrouter.ai/api/v1",
        timeout: float = 45.0,
        max_retries: int = 1,
        provider: Optional[dict] = None,
        reasoning_effort: Optional[str] = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url
        self.timeout = timeout
        self.max_retries = max_retries
        self.provider = provider
        self.reasoning_effort = reasoning_effort
        self._client: Optional[Any] = None

    def _get_client(self) -> Any:
        """Retorna el cliente ``openai.OpenAI`` compartido (keep-alive por proceso)."""
        from app.integrations.openai_pool import get_shared_openai_client

        if self._client is None:
            self._client = get_shared_openai_client(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=self.timeout,
                max_retries=self.max_retries,
            )
        return self._client

    def chat_completion(
        self,
        messages: List[dict],
        temperature: float,
        max_tokens: int,
    ) -> LLMResponse:
        """Solicita una completion de chat a OpenRouter.

        Args:
            messages: Mensajes en formato OpenAI (system/user/assistant).
            temperature: Temperatura de muestreo.
            max_tokens: Límite de tokens de salida.

        Returns:
            ``LLMResponse``. Ante cualquier excepción del SDK/proveedor devuelve
            ``ok=False`` con ``error`` (no propaga la excepción).

        Efectos secundarios: llamada HTTP externa (con costo) y log INFO en éxito.
        """
        start = time.perf_counter()
        try:
            request: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            # Preferencias específicas de OpenRouter viajan en extra_body para
            # no romper la validación del SDK de OpenAI.
            extra_body: dict[str, Any] = {}
            if self.provider:
                extra_body["provider"] = self.provider
            if self.reasoning_effort:
                extra_body["reasoning"] = {"effort": self.reasoning_effort}
            if extra_body:
                request["extra_body"] = extra_body
            response = self._get_client().chat.completions.create(**request)
            result = LLMResponse(
                text=response.choices[0].message.content or "",
                model=response.model or self.model,
                prompt_tokens=response.usage.prompt_tokens if response.usage else 0,
                completion_tokens=response.usage.completion_tokens if response.usage else 0,
            )
        except Exception as exc:
            # Fallo controlado: el service decidirá degradación/fallback.
            return LLMResponse(
                text="",
                model=self.model,
                prompt_tokens=0,
                completion_tokens=0,
                elapsed_ms=(time.perf_counter() - start) * 1000.0,
                ok=False,
                error=str(exc),
            )
        result.elapsed_ms = (time.perf_counter() - start) * 1000.0
        logger.info(
            "LLM ok model=%s prompt_tokens=%s completion_tokens=%s elapsed_ms=%.1f",
            result.model,
            result.prompt_tokens,
            result.completion_tokens,
            result.elapsed_ms,
        )
        return result

    def chat_completion_stream(
        self,
        messages: List[dict],
        temperature: float,
        max_tokens: int,
        on_delta: Any,
    ) -> LLMResponse:
        """Solicita una completion en streaming y notifica cada delta de texto.

        Usa `stream=true` + `stream_options.include_usage=true` en el endpoint
        compatible OpenAI de OpenRouter. `on_delta` recibe cada trozo de texto
        según llega. Ante fallo mid-stream devuelve `ok=False`, `partial=True`
        y el texto ya recibido en `text` (no se reintenta para no duplicar
        tokens ya emitidos); si falla antes del primer token, `text=""`.
        """
        start = time.perf_counter()
        parts: List[str] = []
        model = self.model
        prompt_tokens = 0
        completion_tokens = 0
        try:
            request: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            extra_body: dict[str, Any] = {}
            if self.provider:
                extra_body["provider"] = self.provider
            if self.reasoning_effort:
                extra_body["reasoning"] = {"effort": self.reasoning_effort}
            if extra_body:
                request["extra_body"] = extra_body
            stream = self._get_client().chat.completions.create(**request)
            for chunk in stream:
                chunk_model = getattr(chunk, "model", None)
                if chunk_model:
                    model = chunk_model
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    prompt_tokens = getattr(usage, "prompt_tokens", None) or prompt_tokens
                    completion_tokens = (
                        getattr(usage, "completion_tokens", None) or completion_tokens
                    )
                choices = getattr(chunk, "choices", None) or []
                if choices:
                    delta = getattr(choices[0], "delta", None)
                    content = getattr(delta, "content", None) if delta is not None else None
                    if content:
                        parts.append(content)
                        try:
                            on_delta(content)
                        except Exception as cb_exc:  # noqa: BLE001
                            logger.warning("LLM stream delta callback failed: %s", cb_exc)
        except Exception as exc:
            partial = "".join(parts)
            elapsed = (time.perf_counter() - start) * 1000.0
            logger.warning(
                "LLM stream failed model=%s partial_len=%s error=%s elapsed_ms=%.1f",
                model,
                len(partial),
                exc,
                elapsed,
            )
            return LLMResponse(
                text=partial,
                model=model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                elapsed_ms=elapsed,
                ok=False,
                error=str(exc),
                partial=bool(partial),
            )
        elapsed = (time.perf_counter() - start) * 1000.0
        result = LLMResponse(
            text="".join(parts),
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            elapsed_ms=elapsed,
            ok=True,
        )
        logger.info(
            "LLM ok stream=true model=%s prompt_tokens=%s completion_tokens=%s elapsed_ms=%.1f",
            result.model,
            result.prompt_tokens,
            result.completion_tokens,
            result.elapsed_ms,
        )
        return result
