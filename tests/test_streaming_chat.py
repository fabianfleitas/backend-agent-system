from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List, Optional

from app.integrations.openrouter_client import LLMResponse, OpenRouterLLMClient
from app.services.generation_service import GenerationService
from app.services.retrieval_service import RetrievedChunk


def _chunk() -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=1,
        document_id=1,
        document_version_id=1,
        document_title="Reglamento.pdf",
        page_number=1,
        chunk_text="Contenido institucional.",
        similarity=0.9,
    )


def _delta_chunk(content: Optional[str] = None, *, model: Optional[str] = None, usage=None):
    choices = [SimpleNamespace(delta=SimpleNamespace(content=content))] if content is not None else []
    return SimpleNamespace(choices=choices, model=model, usage=usage)


class _FakeCompletions:
    def __init__(self, chunks: List[Any], fail_after: int | None = None) -> None:
        self.chunks = chunks
        self.fail_after = fail_after
        self.calls: List[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)

        def iterator():
            for index, chunk in enumerate(self.chunks):
                if self.fail_after is not None and index >= self.fail_after:
                    raise RuntimeError("stream cut")
                yield chunk
            if self.fail_after is not None and self.fail_after >= len(self.chunks):
                raise RuntimeError("stream cut")

        return iterator()


class _FakeClient:
    def __init__(self, chunks: List[Any], fail_after: int | None = None) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(chunks, fail_after))


def _make_llm_client(fake: _FakeClient) -> OpenRouterLLMClient:
    client = OpenRouterLLMClient(
        api_key="test",
        model="fake-llm",
        provider={"order": ["Groq"], "allow_fallbacks": False},
        reasoning_effort="low",
    )
    client._client = fake
    return client


def test_chat_completion_stream_emits_deltas_and_usage():
    usage = SimpleNamespace(prompt_tokens=11, completion_tokens=7)
    fake = _FakeClient(
        [
            _delta_chunk("Hola ", model="model-x"),
            _delta_chunk("mundo"),
            _delta_chunk(None, usage=usage),
        ]
    )
    client = _make_llm_client(fake)
    deltas: List[str] = []

    response = client.chat_completion_stream(
        messages=[{"role": "user", "content": "hola"}],
        temperature=0.2,
        max_tokens=100,
        on_delta=deltas.append,
    )

    assert response.ok is True
    assert response.partial is False
    assert response.text == "Hola mundo"
    assert response.model == "model-x"
    assert response.prompt_tokens == 11
    assert response.completion_tokens == 7
    assert deltas == ["Hola ", "mundo"]
    request = fake.chat.completions.calls[0]
    assert request["stream"] is True
    assert request["stream_options"] == {"include_usage": True}
    assert request["extra_body"]["provider"] == {"order": ["Groq"], "allow_fallbacks": False}
    assert request["extra_body"]["reasoning"] == {"effort": "low"}


def test_chat_completion_stream_midstream_error_returns_partial_text():
    fake = _FakeClient([_delta_chunk("Hola "), _delta_chunk("mundo")], fail_after=1)
    client = _make_llm_client(fake)
    deltas: List[str] = []

    response = client.chat_completion_stream(
        messages=[], temperature=0.2, max_tokens=100, on_delta=deltas.append
    )

    assert response.ok is False
    assert response.partial is True
    assert response.text == "Hola "
    assert response.error
    assert deltas == ["Hola "]


def test_chat_completion_stream_error_before_first_token_not_partial():
    fake = _FakeClient([], fail_after=0)
    client = _make_llm_client(fake)
    deltas: List[str] = []

    response = client.chat_completion_stream(
        messages=[], temperature=0.2, max_tokens=100, on_delta=deltas.append
    )

    assert response.ok is False
    assert response.partial is False
    assert response.text == ""
    assert deltas == []


class _StreamingFakeLLM:
    def __init__(self) -> None:
        self.stream_calls = 0
        self.normal_calls = 0

    def chat_completion_stream(self, messages, temperature, max_tokens, on_delta):
        self.stream_calls += 1
        on_delta("Hola ")
        on_delta("mundo")
        return LLMResponse(text="Hola mundo", model="fake-llm", prompt_tokens=5, completion_tokens=2)

    def chat_completion(self, messages, temperature, max_tokens):
        self.normal_calls += 1
        return LLMResponse(text="full", model="fake-llm", prompt_tokens=1, completion_tokens=1)


class _NonStreamingFakeLLM:
    def __init__(self) -> None:
        self.normal_calls = 0
        self.messages = None

    def chat_completion(self, messages, temperature, max_tokens):
        self.normal_calls += 1
        self.messages = messages
        return LLMResponse(text="única", model="fake-llm", prompt_tokens=1, completion_tokens=1)


def test_generation_service_uses_stream_only_when_on_delta_present():
    fake = _StreamingFakeLLM()
    service = GenerationService(client=fake, model="fake-llm")
    deltas: List[str] = []

    streamed = service.generate("pregunta", [_chunk()], on_delta=deltas.append)
    assert streamed.ok and streamed.text == "Hola mundo"
    assert deltas == ["Hola ", "mundo"]
    assert fake.stream_calls == 1 and fake.normal_calls == 0

    plain = service.generate("pregunta", [_chunk()])
    assert plain.ok
    assert fake.stream_calls == 1 and fake.normal_calls == 1


def test_generation_service_fallback_emits_full_text_once_for_non_stream_client():
    fake = _NonStreamingFakeLLM()
    service = GenerationService(client=fake, model="fake-llm")
    deltas: List[str] = []

    result = service.generate("pregunta", [_chunk()], on_delta=deltas.append)

    assert result.ok and result.text == "única"
    assert fake.normal_calls == 1
    assert deltas == ["única"]


def test_generation_service_preserves_partial_on_stream_failure():
    class _PartialClient:
        def chat_completion_stream(self, messages, temperature, max_tokens, on_delta):
            on_delta("parcial")
            return LLMResponse(
                text="parcial",
                model="fake-llm",
                prompt_tokens=3,
                completion_tokens=2,
                ok=False,
                error="cut",
                partial=True,
            )

    service = GenerationService(client=_PartialClient(), model="fake-llm")
    deltas: List[str] = []
    result = service.generate("pregunta", [_chunk()], on_delta=deltas.append)

    assert result.ok is False
    assert result.partial is True
    assert result.text == "parcial"
    assert result.tokens_input == 3
    assert result.tokens_output == 2
    assert deltas == ["parcial"]


def test_streaming_pii_restorer_handles_split_tokens_and_tail():
    from app.services.chat_service import _StreamingPiiRestorer

    restorer = _StreamingPiiRestorer(
        [{"token": "[PII_CI_1]", "pii_type": "CI", "original_value": "12345678"}]
    )
    emitted = ""
    for chunk in ["Mi cédula es [PI", "I_CI_1] y", " listo [" , "texto]"]:
        emitted += restorer.feed(chunk)
    emitted += restorer.flush()
    assert emitted == "Mi cédula es 12345678 y listo [texto]"
    assert "[PII_" not in emitted


def test_chat_service_streaming_emits_deltas_and_persists_final(monkeypatch):
    from app.core.config import settings
    from app.services.chat_service import ChatService
    from tests.test_chat_service import (
        FakeAuditRepository,
        FakeConversationsRepository,
        FakeFeedbackRepository,
        FakeHandoffService,
        FakeMessageDocumentsRepository,
        FakeMessagesRepository,
        FakeRetrievalService,
        FakeUsersRepository,
        _GenerationResult,
        _RetrievalResult,
        _auth,
        _chunk,
    )

    monkeypatch.setattr(settings, "embeddings_enabled", True)
    monkeypatch.setattr(settings, "llm_enabled", True)

    class _StreamingGen:
        def __init__(self) -> None:
            self.calls = []

        def generate(self, query, chunks, history=None, on_delta=None, **kwargs):
            self.calls.append({"query": query, "on_delta": on_delta})
            if on_delta is not None:
                on_delta("Hola ")
                on_delta("mundo")
            return _GenerationResult(text="Hola mundo")

    generation = _StreamingGen()
    messages = FakeMessagesRepository()
    audit = FakeAuditRepository()
    md = FakeMessageDocumentsRepository()
    service = ChatService(
        conversations_repository=FakeConversationsRepository(
            {"id": 1, "external_auth_id": "student-1", "institucion_id": 1}
        ),
        messages_repository=messages,
        audit_repository=audit,
        feedback_repository=FakeFeedbackRepository(),
        users_repository=FakeUsersRepository(),
        retrieval_service=FakeRetrievalService(_RetrievalResult([_chunk(10, 0.85)])),
        message_documents_repository=md,
        generation_service=generation,
        handoff_service=FakeHandoffService(None),  # type: ignore[arg-type]
    )
    deltas: List[str] = []
    result = service.answer_text_query(_auth(), 1, "¿requisitos?", on_delta=deltas.append)

    assert result is not None
    assert result.response == "Hola mundo"
    assert deltas == ["Hola ", "mundo"]
    assert "".join(deltas) == result.response
    assert result.timings_ms["generation_ttft"] >= 0.0
    assert audit.logs and audit.logs[0]["observaciones"].startswith("LLM: OpenRouter")
    assert len(md.rows) == 1


def test_chat_service_streaming_midstream_partial_is_kept(monkeypatch):
    from types import SimpleNamespace

    from app.core.config import settings
    from app.services.chat_service import ChatService
    from tests.test_chat_service import (
        FakeAuditRepository,
        FakeConversationsRepository,
        FakeFeedbackRepository,
        FakeHandoffService,
        FakeMessageDocumentsRepository,
        FakeMessagesRepository,
        FakeRetrievalService,
        FakeUsersRepository,
        _RetrievalResult,
        _auth,
        _chunk,
    )

    monkeypatch.setattr(settings, "embeddings_enabled", True)
    monkeypatch.setattr(settings, "llm_enabled", True)

    class _PartialGen:
        def generate(self, query, chunks, history=None, on_delta=None, **kwargs):
            if on_delta is not None:
                on_delta("Parcial ")
            return SimpleNamespace(
                ok=False,
                text="Parcial ",
                partial=True,
                model="fake-llm",
                tokens_input=10,
                tokens_output=3,
                elapsed_ms=50.0,
                error="stream cut",
            )

    audit = FakeAuditRepository()
    handoff = FakeHandoffService(None)
    service = ChatService(
        conversations_repository=FakeConversationsRepository(
            {"id": 1, "external_auth_id": "student-1", "institucion_id": 1}
        ),
        messages_repository=FakeMessagesRepository(),
        audit_repository=audit,
        feedback_repository=FakeFeedbackRepository(),
        users_repository=FakeUsersRepository(),
        retrieval_service=FakeRetrievalService(_RetrievalResult([_chunk(10, 0.85)])),
        message_documents_repository=FakeMessageDocumentsRepository(),
        generation_service=_PartialGen(),
        handoff_service=handoff,  # type: ignore[arg-type]
    )
    deltas: List[str] = []
    result = service.answer_text_query(_auth(), 1, "¿requisitos?", on_delta=deltas.append)

    assert result is not None
    assert result.response == "Parcial "
    assert deltas == ["Parcial "]
    assert "".join(deltas) == result.response
    assert audit.logs[0]["observaciones"].startswith("LLM_FAILED_PARTIAL:")
