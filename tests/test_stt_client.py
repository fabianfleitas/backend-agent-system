from __future__ import annotations

import json

from app.integrations.stt_client import OpenAICompatibleSTTClient


class _FakeTranscriptions:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)

        class _Resp:
            text = " hola mundo "
            model = "openai/whisper-large-v3-turbo"
            duration = 3.5

        return _Resp()


class _FakeOpenAIClient:
    def __init__(self) -> None:
        self.audio = type("Audio", (), {"transcriptions": _FakeTranscriptions()})()


def test_stt_client_sends_provider_extra_body_as_json_string():
    client = OpenAICompatibleSTTClient(
        api_key="k",
        model="openai/whisper-large-v3-turbo",
        base_url="https://example.test/v1",
        provider_only="groq",
        provider_allow_fallbacks=False,
    )
    fake = _FakeOpenAIClient()
    client._client = fake

    result = client.transcribe(b"audio", "voice.webm", "audio/webm")

    assert result.ok
    assert result.text == "hola mundo"
    assert result.duration == 3.5
    kwargs = fake.audio.transcriptions.calls[0]
    assert kwargs["model"] == "openai/whisper-large-v3-turbo"
    assert kwargs["response_format"] == "verbose_json"
    assert kwargs["extra_body"] == {
        "provider": json.dumps({"only": ["groq"], "allow_fallbacks": False})
    }


def test_stt_client_omits_provider_when_not_configured():
    client = OpenAICompatibleSTTClient(
        api_key="k",
        model="x-ai/grok-stt-2.0",
        base_url="https://example.test/v1",
    )
    fake = _FakeOpenAIClient()
    client._client = fake

    result = client.transcribe(b"audio", "voice.webm", "audio/webm")

    assert result.ok
    assert "extra_body" not in fake.audio.transcriptions.calls[0]
