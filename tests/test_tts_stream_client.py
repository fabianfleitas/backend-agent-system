from __future__ import annotations

import base64
import json
from typing import Any, List, Optional

from app.integrations.tts_client import OpenAICompatibleTTSClient, TTSResponse
from app.services.synthesis_service import SynthesisService


class _FakeStreamResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: Optional[dict] = None,
        lines: Optional[List[str]] = None,
        raw_chunks: Optional[List[bytes]] = None,
        body: bytes = b"",
    ) -> None:
        self.status_code = status
        self.headers = headers or {"content-type": "text/event-stream"}
        self._lines = lines or []
        self._raw_chunks = raw_chunks or []
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self) -> bytes:
        return self._body

    def iter_lines(self):
        yield from self._lines

    def iter_raw(self):
        yield from self._raw_chunks


class _FakeHttpClient:
    def __init__(self, response: _FakeStreamResponse) -> None:
        self.response = response
        self.calls: List[dict] = []

    def stream(self, method: str, url: str, *, headers: dict, json: dict):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json})
        return self.response


def _sse_line(event: dict) -> str:
    return f"data: {json.dumps(event)}"


def _make_client(response: _FakeStreamResponse) -> tuple[OpenAICompatibleTTSClient, _FakeHttpClient]:
    fake_http = _FakeHttpClient(response)
    client = OpenAICompatibleTTSClient(
        api_key="k",
        model="elevenlabs/eleven-flash-v2.5",
        base_url="https://openrouter.ai/api/v1",
        voice="gD1IexrzCvsXPHUuT0s3",
        response_format="mp3",
        http_client=fake_http,
    )
    return client, fake_http


def test_rejects_sse_audio_deltas_and_done():
    chunk1 = b"\xff\xfbAUDIO1"
    chunk2 = b"\xff\xfbAUDIO2"
    response = _FakeStreamResponse(
        lines=[
            ": comment",
            _sse_line({"type": "speech.audio.delta", "audio": base64.b64encode(chunk1).decode()}),
            "",
            _sse_line({"type": "speech.audio.delta", "audio": base64.b64encode(chunk2).decode()}),
            _sse_line({"type": "speech.audio.done", "media_type": "audio/mpeg", "usage": {"input_characters": 20}}),
        ]
    )
    client, fake_http = _make_client(response)
    received: List[tuple[bytes, str]] = []

    result = client.synthesize_stream("Hola mundo", lambda data, ctype: received.append((data, ctype)))

    assert result.ok is True
    assert result.streamed is True
    assert result.audio_bytes == chunk1 + chunk2
    assert result.content_type == "audio/mpeg"
    assert result.first_chunk_ms >= 0
    assert received == [(chunk1, "audio/mpeg"), (chunk2, "audio/mpeg")]
    call = fake_http.calls[0]
    assert call["url"] == "https://openrouter.ai/api/v1/audio/speech"
    assert call["json"]["stream_format"] == "sse"
    assert call["json"]["model"] == "elevenlabs/eleven-flash-v2.5"
    assert call["json"]["voice"] == "gD1IexrzCvsXPHUuT0s3"
    assert call["json"]["response_format"] == "mp3"
    assert call["headers"]["Authorization"] == "Bearer k"


def test_sse_midstream_error_keeps_partial_audio():
    chunk = b"PARTIAL"
    response = _FakeStreamResponse(
        lines=[
            _sse_line({"type": "speech.audio.delta", "audio": base64.b64encode(chunk).decode()}),
            _sse_line({"type": "error", "error": {"message": "upstream cut"}}),
        ]
    )
    client, _ = _make_client(response)
    received: List[bytes] = []

    result = client.synthesize_stream("Hola", lambda data, _ctype: received.append(data))

    assert result.ok is False
    assert result.streamed is True
    assert result.audio_bytes == chunk
    assert "upstream cut" in (result.error or "")
    assert received == [chunk]


def test_sse_unsupported_flags_unsupported_stream():
    response = _FakeStreamResponse(
        status=404,
        headers={"content-type": "application/json"},
        body=b'{"error":"No endpoints found that support stream_format sse"}',
    )
    client, _ = _make_client(response)
    called: List[bytes] = []
    result = client.synthesize_stream("Hola", lambda data, _c: called.append(data))
    assert result.ok is False
    assert result.unsupported_stream is True
    assert called == []


def test_raw_audio_fallback_when_provider_returns_stream_bytes():
    response = _FakeStreamResponse(
        headers={"content-type": "audio/mpeg"},
        raw_chunks=[b"abc", b"def"],
    )
    client, _ = _make_client(response)
    received: List[bytes] = []
    result = client.synthesize_stream("Hola", lambda data, _c: received.append(data))
    assert result.ok is True
    assert result.streamed is True
    assert result.audio_bytes == b"abcdef"
    assert received == [b"abc", b"def"]


class _UnsupportedStreamClient:
    def synthesize_stream(self, text, on_chunk):
        return TTSResponse(
            audio_bytes=b"",
            model="fake-tts",
            content_type="audio/mpeg",
            ok=False,
            error="HTTP 404 unsupported",
            unsupported_stream=True,
        )

    def synthesize(self, text):
        return TTSResponse(
            audio_bytes=b"FULL-AUDIO",
            model="fake-tts",
            content_type="audio/mpeg",
            ok=True,
        )


def test_synthesis_service_falls_back_when_sse_unsupported(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "tts_stream_enabled", True)
    service = SynthesisService(client=_UnsupportedStreamClient(), model="fake-tts")  # type: ignore[arg-type]
    chunks: List[bytes] = []
    result = service.synthesize_stream("Hola", on_chunk=lambda data, _c: chunks.append(data))
    assert result.ok is True
    assert result.streamed is False
    assert result.audio_bytes == b"FULL-AUDIO"
    assert chunks == []


def test_synthesis_service_returns_streamed_result_and_partial():
    class _StreamClient:
        def synthesize_stream(self, text, on_chunk):
            on_chunk(b"A", "audio/mpeg")
            on_chunk(b"B", "audio/mpeg")
            return TTSResponse(
                audio_bytes=b"AB",
                model="fake-tts",
                content_type="audio/mpeg",
                ok=True,
                streamed=True,
                first_chunk_ms=123.0,
            )

        def synthesize(self, text):  # pragma: no cover - no debería usarse
            raise AssertionError("no fallback")

    from app.core.config import settings

    original = settings.tts_stream_enabled
    settings.tts_stream_enabled = True
    try:
        service = SynthesisService(client=_StreamClient(), model="fake-tts")  # type: ignore[arg-type]
        chunks: List[bytes] = []
        result = service.synthesize_stream("Hola", on_chunk=lambda data, _c: chunks.append(data))
        assert result.ok is True
        assert result.streamed is True
        assert result.first_chunk_ms == 123.0
        assert result.audio_bytes == b"AB"
        assert chunks == [b"A", b"B"]
    finally:
        settings.tts_stream_enabled = original
