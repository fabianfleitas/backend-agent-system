from __future__ import annotations

import base64
import json
from typing import Optional

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.chat import routes as chat_routes
from app.core.config import settings
from app.services.synthesis_service import SynthesisResult
from app.services.transcription_service import TranscriptionResult
from tests.test_chat_voice_route import (
    AUDIT_ID,
    FakeAudioService,
    FakeAuditRepository,
    FakeSynthesisService,
    FakeTranscriptionService,
)
from tests.conftest import make_auth


class StreamingVoiceChatService:
    def __init__(self, result=None, owned: bool = True) -> None:
        self.result = result
        self.owned = owned
        self.calls: list[dict] = []

    def get_owned_conversation(self, conversation_id, external_auth_id, institucion_id=None):
        if not self.owned or conversation_id != 1:
            return None
        return {
            "id": 1,
            "external_auth_id": external_auth_id,
            "institucion_id": institucion_id,
        }

    def answer_voice_query(
        self,
        *,
        auth,
        conversation_id,
        transcription,
        background_tasks=None,
        on_delta=None,
        prepared_conversation=None,
        on_answer_ready=None,
    ):
        self.calls.append(
            {
                "conversation_id": conversation_id,
                "transcription": transcription,
                "on_delta": on_delta,
                "prepared": prepared_conversation is not None,
                "background_tasks": background_tasks is not None,
                "has_answer_ready": on_answer_ready is not None,
            }
        )
        if self.result is None:
            return None
        if on_delta is not None:
            on_delta("Hola ")
            on_delta("mundo")
        return self.result


def _result():
    class _R:
        conversation_id = 1
        response = "Hola mundo"
        sources = []
        user_message = {
            "id": 10,
            "conversacion_id": 1,
            "rol_mensaje": "USER",
            "contenido_texto": "¿Requisitos?",
            "proveedor_ia": None,
            "modelo_ia": None,
            "temperatura": None,
            "tokens_input": None,
            "tokens_output": None,
            "tiempo_respuesta_ms": None,
            "fecha_envio": "2026-08-20T00:00:00Z",
            "audit_id": None,
        }
        assistant_message = {
            "id": 11,
            "conversacion_id": 1,
            "rol_mensaje": "ASSISTANT",
            "contenido_texto": "Hola mundo",
            "proveedor_ia": "OpenRouter",
            "modelo_ia": "fake-llm",
            "temperatura": 0.2,
            "tokens_input": 8,
            "tokens_output": 2,
            "tiempo_respuesta_ms": 0.0,
            "fecha_envio": "2026-08-20T00:00:00Z",
            "audit_id": AUDIT_ID,
        }
        audit_log = {"id": AUDIT_ID, "observaciones": "LLM: OpenRouter (contexto RAG) [voice]"}

    return _R()


def _configure(
    chat,
    transcription,
    audio,
    synthesis=None,
    audit=None,
    *,
    stt_enabled=False,
    tts_enabled=False,
) -> FastAPI:
    app = FastAPI()
    app.include_router(chat_routes.router, prefix="/api/chat")
    app.dependency_overrides[chat_routes._get_chat_service] = lambda: chat
    app.dependency_overrides[chat_routes._get_transcription_service] = lambda: transcription
    app.dependency_overrides[chat_routes._get_audio_service] = lambda: audio
    app.dependency_overrides[chat_routes._get_synthesis_service] = (
        lambda: synthesis or FakeSynthesisService()
    )
    app.dependency_overrides[chat_routes._get_audit_repository] = (
        lambda: audit or FakeAuditRepository()
    )
    from app.core.security import get_auth_context

    app.dependency_overrides[get_auth_context] = lambda: make_auth(
        external_auth_id="student-1", institucion_id=1, tipo_miembro="ESTUDIANTE"
    )
    return app


def _post_stream(client: TestClient, consent: Optional[bool] = True):
    files = {"audio": ("voice.wav", b"RIFF-data", "audio/wav")}
    data = {}
    if consent is not None:
        data["consent_external_processing"] = "true" if consent else "false"
    return client.post(
        "/api/chat/voice/stream",
        params={"conversation_id": 1},
        files=files,
        data=data,
    )


def _event_payloads(body: str, event: str) -> list[dict]:
    payloads = []
    blocks = body.split("\n\n")
    for block in blocks:
        lines = block.splitlines()
        if f"event: {event}" not in lines:
            continue
        for line in lines:
            if line.startswith("data: "):
                payloads.append(json.loads(line[6:]))
    return payloads


def test_voice_stream_emits_stt_deltas_and_done_with_inline_audio(monkeypatch):
    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", True)
    chat = StreamingVoiceChatService(_result())
    transcription = FakeTranscriptionService()
    audio = FakeAudioService()
    audit = FakeAuditRepository()
    app = _configure(chat, transcription, audio, audit=audit, stt_enabled=True, tts_enabled=True)

    with TestClient(app) as client:
        resp = _post_stream(client)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    body = resp.text
    assert body.startswith(": stream-open")

    stt_events = _event_payloads(body, "stt")
    assert stt_events == [
        {
            "transcription": "¿Cuáles son los requisitos para matricularme?",
            "transcription_model": "fake-whisper",
            "duration": 2.5,
        }
    ]
    delta_events = _event_payloads(body, "delta")
    assert delta_events == [{"text": "Hola "}, {"text": "mundo"}]
    done_events = _event_payloads(body, "done")
    assert len(done_events) == 1
    done = done_events[0]
    assert done["response"] == "Hola mundo"
    assert done["transcription"] == "¿Cuáles son los requisitos para matricularme?"
    assert done["audio_interaction"] is None
    assert base64.b64decode(done["audio_base64"]) == b"ID3-mp3-bytes"
    assert done["audio_content_type"] == "audio/mpeg"
    assert done["audit_id"] == AUDIT_ID
    assert "event: error" not in body

    assert transcription.calls[0]["filename"] == "voice.wav"
    assert chat.calls[0]["transcription"] == "¿Cuáles son los requisitos para matricularme?"
    assert chat.calls[0]["prepared"] is True
    assert audit.actions[0]["action"] == "VOICE_EXTERNAL_PROCESSING_CONSENT"
    # La persistencia de audio corre en background con `ensure_user=False`.
    assert audio.calls and audio.calls[0]["ensure_user"] is False
    assert audio.calls[0]["response_audio_bytes"] == b"ID3-mp3-bytes"


def test_voice_stream_without_consent_rejects_before_providers(monkeypatch):
    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", True)
    chat = StreamingVoiceChatService(_result())
    transcription = FakeTranscriptionService()
    audio = FakeAudioService()
    audit = FakeAuditRepository()
    app = _configure(chat, transcription, audio, audit=audit, stt_enabled=True, tts_enabled=True)

    resp = _post_stream(TestClient(app), consent=False)

    assert resp.status_code == 400
    assert resp.json()["detail"].startswith("Se requiere consentimiento explícito")
    assert transcription.calls == []
    assert chat.calls == []
    assert audio.calls == []
    assert audit.actions == []


def test_voice_stream_consent_audit_failure_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", True)

    class FailingAudit(FakeAuditRepository):
        def log_action(self, *args, **kwargs):
            raise RuntimeError("audit unavailable")

    transcription = FakeTranscriptionService()
    app = _configure(
        StreamingVoiceChatService(_result()),
        transcription,
        FakeAudioService(),
        audit=FailingAudit(),
        stt_enabled=True,
        tts_enabled=True,
    )
    resp = _post_stream(TestClient(app))
    assert resp.status_code == 503
    assert transcription.calls == []


def test_voice_stream_stt_failure_emits_error_event(monkeypatch):
    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", False)
    failing_stt = FakeTranscriptionService(
        TranscriptionResult(text="", model="fake-whisper", duration=None, ok=False, error="down")
    )
    chat = StreamingVoiceChatService(_result())
    audio = FakeAudioService()
    app = _configure(chat, failing_stt, audio, stt_enabled=True, tts_enabled=False)

    with TestClient(app) as client:
        resp = _post_stream(client)

    assert resp.status_code == 200
    body = resp.text
    errors = _event_payloads(body, "error")
    assert errors and errors[0]["status"] == 503
    assert "No fue posible transcribir" in errors[0]["detail"]
    assert _event_payloads(body, "stt") == []
    assert _event_payloads(body, "delta") == []
    assert _event_payloads(body, "done") == []
    assert chat.calls == []
    assert audio.calls == []


def test_voice_stream_tts_failure_degrades_gracefully(monkeypatch):
    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", True)
    failing_tts = FakeSynthesisService(
        SynthesisResult(
            audio_bytes=b"",
            content_type="audio/wav",
            model="fake-tts",
            ok=False,
            error="provider down",
        )
    )
    audit = FakeAuditRepository()
    audio = FakeAudioService()
    app = _configure(
        StreamingVoiceChatService(_result()),
        FakeTranscriptionService(),
        audio,
        synthesis=failing_tts,
        audit=audit,
        stt_enabled=True,
        tts_enabled=True,
    )

    with TestClient(app) as client:
        resp = _post_stream(client)

    assert resp.status_code == 200
    body = resp.text
    assert _event_payloads(body, "delta") == [{"text": "Hola "}, {"text": "mundo"}]
    done = _event_payloads(body, "done")[0]
    assert done["audio_base64"] is None
    assert done["audio_content_type"] is None
    assert "event: error" not in body
    assert audit.updates and audit.updates[-1][1].endswith("| TTS_FAILED: provider down")
    assert audio.calls and audio.calls[0]["response_audio_bytes"] == b""


def test_voice_stream_preflight_404_before_stream_and_without_consent_audit():
    fake = StreamingVoiceChatService(_result(), owned=False)
    audit = FakeAuditRepository()
    transcription = FakeTranscriptionService()
    app = _configure(fake, transcription, FakeAudioService(), audit=audit)
    resp = _post_stream(TestClient(app), consent=True)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Conversation not found"
    assert fake.calls == []
    assert transcription.calls == []
    assert audit.actions == []


def test_voice_stream_without_deltas_emits_final_response_once(monkeypatch):
    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", False)

    class _NoDeltaChat(StreamingVoiceChatService):
        def answer_voice_query(self, *, on_delta=None, **kwargs):
            self.calls.append({"kwargs": kwargs})
            return _result()

    app = _configure(
        _NoDeltaChat(_result()),
        FakeTranscriptionService(),
        FakeAudioService(),
        stt_enabled=True,
        tts_enabled=False,
    )
    with TestClient(app) as client:
        resp = _post_stream(client)

    assert resp.status_code == 200
    body = resp.text
    assert _event_payloads(body, "delta") == [{"text": "Hola mundo"}]
    assert _event_payloads(body, "done")[0]["response"] == "Hola mundo"


class _StreamingSynthesisService(FakeSynthesisService):
    def __init__(self, chunks=(b"ID3-", b"mp3"), fail_with=None, fail_after_chunks=None):
        super().__init__()
        self.chunks = chunks
        self.fail_with = fail_with
        self.fail_after_chunks = fail_after_chunks

    def synthesize_stream(self, text, on_chunk=None):
        self.calls.append(text)
        sent = b""
        for index, chunk in enumerate(self.chunks):
            if self.fail_after_chunks is not None and index >= self.fail_after_chunks:
                return SynthesisResult(
                    audio_bytes=sent,
                    content_type="audio/mpeg",
                    model="fake-tts",
                    ok=False,
                    error=self.fail_with or "stream cut",
                    streamed=True,
                    first_chunk_ms=80.0,
                )
            sent += chunk
            if on_chunk is not None:
                on_chunk(chunk, "audio/mpeg")
        return SynthesisResult(
            audio_bytes=sent,
            content_type="audio/mpeg",
            model="fake-tts",
            ok=True,
            streamed=True,
            first_chunk_ms=80.0,
        )


def _audio_chunk_payloads(body: str) -> list[dict]:
    return _event_payloads(body, "audio_chunk")


def test_voice_stream_emits_tts_audio_chunks_and_done(monkeypatch, caplog):
    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", True)
    synthesis = _StreamingSynthesisService()
    audio = FakeAudioService()
    app = _configure(
        StreamingVoiceChatService(_result()),
        FakeTranscriptionService(),
        audio,
        synthesis=synthesis,
        audit=FakeAuditRepository(),
        stt_enabled=True,
        tts_enabled=True,
    )
    with caplog.at_level("INFO", logger="app.api.chat.routes"):
        with TestClient(app) as client:
            resp = _post_stream(client)

    assert resp.status_code == 200
    body = resp.text
    chunks = _audio_chunk_payloads(body)
    assert [base64.b64decode(c["audio"]) for c in chunks] == [b"ID3-", b"mp3"]
    assert all(c["content_type"] == "audio/mpeg" for c in chunks)
    done = _event_payloads(body, "done")[0]
    assert base64.b64decode(done["audio_base64"]) == b"ID3-mp3"
    assert synthesis.calls == ["Hola mundo"]
    assert audio.calls and audio.calls[0]["response_audio_bytes"] == b"ID3-mp3"
    assert "TTS_FAILED" not in body
    timing_logs = [r.message for r in caplog.records if "voice_stream_timing" in r.message]
    assert timing_logs
    assert "'preflight':" in timing_logs[-1]
    assert "'preflight_deps':" in timing_logs[-1]
    assert "'preflight_conversation':" in timing_logs[-1]
    assert "'preflight_consent_audio':" in timing_logs[-1]
    assert "'time_to_first_audio':" in timing_logs[-1]


def test_voice_stream_starts_tts_before_chat_persistence_finishes(monkeypatch):
    import threading

    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", True)
    tts_started = threading.Event()
    overlap: list[bool] = []

    class _OverlapChat(StreamingVoiceChatService):
        def answer_voice_query(
            self,
            *,
            auth,
            conversation_id,
            transcription,
            background_tasks=None,
            on_delta=None,
            prepared_conversation=None,
            on_answer_ready=None,
        ):
            result = super().answer_voice_query(
                auth=auth,
                conversation_id=conversation_id,
                transcription=transcription,
                background_tasks=background_tasks,
                on_delta=on_delta,
                prepared_conversation=prepared_conversation,
            )
            assert on_answer_ready is not None
            on_answer_ready("Hola mundo")
            # Simula persistencia del turno: en secuencial el TTS recién
            # arrancaría después de esto y el wait expiraría.
            overlap.append(tts_started.wait(2.0))
            return result

    class _SignalingSynthesis(_StreamingSynthesisService):
        def synthesize_stream(self, text, on_chunk=None):
            tts_started.set()
            return super().synthesize_stream(text, on_chunk)

    synthesis = _SignalingSynthesis()
    app = _configure(
        _OverlapChat(_result()),
        FakeTranscriptionService(),
        FakeAudioService(),
        synthesis=synthesis,
        audit=FakeAuditRepository(),
        stt_enabled=True,
        tts_enabled=True,
    )
    with TestClient(app) as client:
        resp = _post_stream(client)

    assert resp.status_code == 200
    assert overlap == [True]
    body = resp.text
    assert [base64.b64decode(c["audio"]) for c in _audio_chunk_payloads(body)] == [
        b"ID3-",
        b"mp3",
    ]
    assert base64.b64decode(_event_payloads(body, "done")[0]["audio_base64"]) == b"ID3-mp3"


def test_voice_stream_tts_partial_failure_keeps_chunk_and_warns(monkeypatch):
    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", True)
    synthesis = _StreamingSynthesisService(fail_with="mid cut", fail_after_chunks=1)
    audit = FakeAuditRepository()
    audio = FakeAudioService()
    app = _configure(
        StreamingVoiceChatService(_result()),
        FakeTranscriptionService(),
        audio,
        synthesis=synthesis,
        audit=audit,
        stt_enabled=True,
        tts_enabled=True,
    )
    with TestClient(app) as client:
        resp = _post_stream(client)

    assert resp.status_code == 200
    body = resp.text
    chunks = _audio_chunk_payloads(body)
    assert [base64.b64decode(c["audio"]) for c in chunks] == [b"ID3-"]
    warnings = _event_payloads(body, "warning")
    assert warnings and warnings[0]["code"] == "TTS_FAILED_PARTIAL"
    done = _event_payloads(body, "done")[0]
    assert base64.b64decode(done["audio_base64"]) == b"ID3-"
    assert audit.updates and audit.updates[-1][1].endswith("| TTS_FAILED: mid cut")
    assert audio.calls and audio.calls[0]["response_audio_bytes"] == b"ID3-"
    assert body.index("event: warning") < body.index("event: done")


class _PerTextSynthesis(FakeSynthesisService):
    """Emite chunks distinguibles por segmento y registra el texto recibido."""

    def synthesize_stream(self, text, on_chunk=None):
        self.calls.append(text)
        if text.startswith("La matrícula"):
            chunks = [b"SEG0-A", b"SEG0-B"]
        else:
            chunks = [b"SEG1-A", b"SEG1-B"]
        for chunk in chunks:
            if on_chunk is not None:
                on_chunk(chunk, "audio/mpeg")
        return SynthesisResult(
            audio_bytes=b"".join(chunks),
            content_type="audio/mpeg",
            model="fake-tts",
            ok=True,
            streamed=True,
            first_chunk_ms=40.0,
        )


def test_voice_stream_starts_tts_with_first_sentence_while_llm_generates(monkeypatch, caplog):
    import threading

    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", True)
    monkeypatch.setattr(settings, "tts_stream_enabled", True)
    monkeypatch.setattr(settings, "tts_sentence_streaming_enabled", True)
    tts_started = threading.Event()
    overlap: list[bool] = []
    first = "La matrícula requiere documentación vigente."
    full = f"{first} Debes presentar el formulario."

    class _SentenceChat(StreamingVoiceChatService):
        def answer_voice_query(
            self,
            *,
            auth,
            conversation_id,
            transcription,
            background_tasks=None,
            on_delta=None,
            prepared_conversation=None,
            on_answer_ready=None,
        ):
            result = super().answer_voice_query(
                auth=auth,
                conversation_id=conversation_id,
                transcription=transcription,
                background_tasks=background_tasks,
                on_delta=None,
                prepared_conversation=prepared_conversation,
            )
            result.response = full
            # Simula deltas del LLM: el primero termina con espacio; el segundo
            # aporta la mayúscula que confirma el fin de la primera oración.
            on_delta(first + " ")
            on_delta("Debes presentar el formulario.")
            overlap.append(tts_started.wait(2.0))
            if on_answer_ready is not None:
                on_answer_ready(full)
            return result

    class _SignalingPerText(_PerTextSynthesis):
        def synthesize_stream(self, text, on_chunk=None):
            if text.startswith("La matrícula"):
                tts_started.set()
            return super().synthesize_stream(text, on_chunk)

    synthesis = _SignalingPerText()
    app = _configure(
        _SentenceChat(_result()),
        FakeTranscriptionService(),
        FakeAudioService(),
        synthesis=synthesis,
        audit=FakeAuditRepository(),
        stt_enabled=True,
        tts_enabled=True,
    )
    with caplog.at_level("INFO", logger="app.api.chat.routes"):
        with TestClient(app) as client:
            resp = _post_stream(client)

    assert resp.status_code == 200
    assert overlap == [True]
    assert synthesis.calls == [first, "Debes presentar el formulario."]
    timing_logs = [r.message for r in caplog.records if "voice_stream_timing" in r.message]
    assert timing_logs
    assert "'tts_segments': 2.0" in timing_logs[-1]
    assert "'tts_first_start':" in timing_logs[-1]
    body = resp.text
    chunks = [base64.b64decode(c["audio"]) for c in _audio_chunk_payloads(body)]
    assert chunks == [b"SEG0-A", b"SEG0-B", b"SEG1-A", b"SEG1-B"]
    done = _event_payloads(body, "done")[0]
    assert base64.b64decode(done["audio_base64"]) == b"SEG0-ASEG0-BSEG1-ASEG1-B"
    assert done["response"] == full


def test_voice_stream_sentence_flag_off_keeps_single_tts_segment(monkeypatch):
    monkeypatch.setattr(settings, "stt_enabled", True)
    monkeypatch.setattr(settings, "tts_enabled", True)
    monkeypatch.setattr(settings, "tts_stream_enabled", True)
    monkeypatch.setattr(settings, "tts_sentence_streaming_enabled", False)
    synthesis = _PerTextSynthesis()
    first = "La matrícula requiere documentación vigente."
    full = f"{first} Debes presentar el formulario."

    class _OneShotChat(StreamingVoiceChatService):
        def answer_voice_query(self, *, on_answer_ready=None, on_delta=None, **kwargs):
            result = super().answer_voice_query(
                on_delta=on_delta, **kwargs
            )
            result.response = full
            if on_delta is not None:
                on_delta(full)
            if on_answer_ready is not None:
                on_answer_ready(full)
            return result

    app = _configure(
        _OneShotChat(_result()),
        FakeTranscriptionService(),
        FakeAudioService(),
        synthesis=synthesis,
        audit=FakeAuditRepository(),
        stt_enabled=True,
        tts_enabled=True,
    )
    with TestClient(app) as client:
        resp = _post_stream(client)

    assert resp.status_code == 200
    assert synthesis.calls == [full]
