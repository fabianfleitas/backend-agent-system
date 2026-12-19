from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.chat import routes as chat_routes
from app.core.security import AuthContext, get_auth_context
from app.services.chat_service import ChatResult

AUDIT_ID = "123e4567-e89b-12d3-a456-426614174000"
FECHA = "2026-08-20T00:00:00Z"


def _message(role: str, content: str, mid: int) -> dict:
    return {
        "id": mid,
        "conversacion_id": 1,
        "rol_mensaje": role,
        "contenido_texto": content,
        "proveedor_ia": "OpenRouter" if role == "ASSISTANT" else None,
        "modelo_ia": "fake-llm" if role == "ASSISTANT" else None,
        "temperatura": 0.2 if role == "ASSISTANT" else None,
        "tokens_input": 10 if role == "ASSISTANT" else None,
        "tokens_output": 2 if role == "ASSISTANT" else None,
        "tiempo_respuesta_ms": 10.0 if role == "ASSISTANT" else None,
        "fecha_envio": FECHA,
        "audit_id": AUDIT_ID if role == "ASSISTANT" else None,
    }


class _FakeStreamingChatService:
    def __init__(self, owned: bool = True) -> None:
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

    def answer_text_query(
        self,
        *,
        auth,
        conversation_id,
        message,
        background_tasks=None,
        on_delta=None,
        prepared_conversation=None,
    ):
        self.calls.append(
            {
                "conversation_id": conversation_id,
                "message": message,
                "has_background": background_tasks is not None,
                "prepared": prepared_conversation is not None,
            }
        )
        if on_delta is not None:
            on_delta("Hola ")
            on_delta("mundo")
        return ChatResult(
            conversation_id=1,
            user_message=_message("USER", message, 1),
            response="Hola mundo",
            assistant_message=_message("ASSISTANT", "Hola mundo", 2),
            audit_log={"id": AUDIT_ID, "observaciones": "LLM: OpenRouter (contexto RAG) [text]"},
            elapsed_ms=12.0,
            sources=[],
            timings_ms={"service_total": 20.0},
        )


def _app(fake: _FakeStreamingChatService) -> FastAPI:
    app = FastAPI()
    app.include_router(chat_routes.router, prefix="/api/chat")
    app.dependency_overrides[chat_routes._get_chat_service] = lambda: fake
    app.dependency_overrides[get_auth_context] = lambda: AuthContext(
        external_auth_id="student-1", institucion_id=1, tipo_miembro="ESTUDIANTE"
    )
    return app


def test_chat_query_stream_emits_delta_events_and_done_payload():
    fake = _FakeStreamingChatService()
    with TestClient(_app(fake)) as client:
        resp = client.post(
            "/api/chat/query/stream",
            json={"conversation_id": 1, "message": "¿requisitos?"},
        )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers.get("cache-control") == "no-cache"
    body = resp.text
    assert body.startswith(": stream-open")
    assert 'event: delta\ndata: {"text":"Hola "}\n\n' in body
    assert 'event: delta\ndata: {"text":"mundo"}\n\n' in body
    assert "event: done\n" in body
    assert "event: error" not in body
    assert '"response":"Hola mundo"' in body
    assert '"audit_id":"123e4567-e89b-12d3-a456-426614174000"' in body
    assert fake.calls[0]["prepared"] is True
    assert fake.calls[0]["has_background"] is True


def test_chat_query_stream_preflight_404_before_streaming():
    fake = _FakeStreamingChatService(owned=False)
    with TestClient(_app(fake)) as client:
        resp = client.post(
            "/api/chat/query/stream",
            json={"conversation_id": 99, "message": "¿requisitos?"},
        )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Conversation not found"
    assert fake.calls == []


def test_chat_query_stream_emits_final_text_when_pipeline_returns_no_deltas():
    class _NoDeltaService(_FakeStreamingChatService):
        def answer_text_query(self, *, on_delta=None, **kwargs):
            # Simula guard/mock/PII fail-closed: no llama on_delta.
            return ChatResult(
                conversation_id=1,
                user_message=_message("USER", "consulta", 1),
                response="Respuesta sin streaming.",
                assistant_message=_message("ASSISTANT", "Respuesta sin streaming.", 2),
                audit_log={"id": AUDIT_ID, "observaciones": "GUARD [text]"},
                elapsed_ms=5.0,
            )

    with TestClient(_app(_NoDeltaService())) as client:
        resp = client.post(
            "/api/chat/query/stream",
            json={"conversation_id": 1, "message": "consulta"},
        )
    assert resp.status_code == 200
    body = resp.text
    assert 'event: delta\ndata: {"text":"Respuesta sin streaming."}' in body
    assert "event: done" in body
