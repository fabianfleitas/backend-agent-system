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
    ):
        self.calls.append(
            {
                "conversation_id": conversation_id,
                "transcription": transcription,
                "on_delta": on_delta,
                "prepared": prepared_conversation is not None,
                "background_tasks": background_tasks is not None,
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
