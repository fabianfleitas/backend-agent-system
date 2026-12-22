from __future__ import annotations

import threading
from typing import List

from app.services.synthesis_service import SynthesisResult
from app.services.voice_tts_session import VoiceTtsSession, _find_first_sentence


class _StreamService:
    def __init__(self, handler, model: str = "fake-tts") -> None:
        self.handler = handler
        self.model = model
        self.calls: List[str] = []

    def synthesize_stream(self, text, on_chunk=None):
        self.calls.append(text)
        return self.handler(text, on_chunk)


def _ok(audio: bytes, streamed: bool = True) -> SynthesisResult:
    return SynthesisResult(
        audio_bytes=audio,
        content_type="audio/mpeg",
        model="fake-tts",
        ok=True,
        streamed=streamed,
    )


def test_first_sentence_splitter_rules():
    sentence, end = _find_first_sentence(
        "El plazo es 10.5 días para completar el trámite. Luego debes firmar.",
        min_chars=30,
        max_chars=350,
    )
    assert sentence == "El plazo es 10.5 días para completar el trámite."
    assert end is not None

    sentence, _ = _find_first_sentence(
        "Según el Art. 10 de la norma, debes presentar el formulario. Luego firma.",
        min_chars=30,
        max_chars=350,
    )
    assert sentence == "Según el Art. 10 de la norma, debes presentar el formulario."

    # Oración demasiado corta: no se parte; se espera a la siguiente.
    assert _find_first_sentence(
        "Sí. Esta es una respuesta completa.", min_chars=30, max_chars=350
    ) == (None, None)

    # Fin de buffer todavía sin carácter siguiente: espera para no cortar abreviaturas.
    assert _find_first_sentence(
        "La matrícula requiere documentación vigente. ", min_chars=10, max_chars=350
    ) == (None, None)


def test_session_splits_first_sentence_and_remainder():
    first_started = threading.Event()

    def handler(text, on_chunk):
        if text.startswith("La"):
            first_started.set()
        on_chunk(f"<{text}>".encode(), "audio/mpeg")
        return _ok(f"<{text}>".encode())

    service = _StreamService(handler)
    emitted: List[bytes] = []
    session = VoiceTtsSession(
        service,
        lambda chunk, _ctype: emitted.append(chunk),
        sentence_streaming_enabled=True,
        first_sentence_min_chars=30,
        segment_max_chars=350,
    )
    first = "La matrícula requiere documentación vigente."
    full = f"{first} Debes presentar el formulario."
    session.feed_text(first + " ")
    session.feed_text("Debes presentar el formulario.")
    assert first_started.wait(1.0)
    assert service.calls == [first]
    session.finish(full)
    result = session.finalize()

    assert service.calls == [first, "Debes presentar el formulario."]
    assert session.segment_count == 2
    assert result.ok is True
    assert result.audio_bytes == f"<{first}><Debes presentar el formulario.>".encode()
    assert emitted == [f"<{first}>".encode(), b"<Debes presentar el formulario.>"]


def test_sentence_streaming_disabled_uses_single_segment():
    service = _StreamService(
        lambda text, on_chunk: _ok(b"FULL", streamed=False)
    )
    emitted: List[bytes] = []
    session = VoiceTtsSession(
        service,
        lambda chunk, _ctype: emitted.append(chunk),
        sentence_streaming_enabled=False,
    )
    text = "La matrícula requiere documentación vigente. Debes presentar el formulario."
    session.feed_text(text)
    assert service.calls == []
    session.finish(text)
    result = session.finalize()
    assert service.calls == [text]
    assert session.segment_count == 1
    assert result.ok is True
    # Sin chunks del proveedor: el fallback entrega el audio como chunk único.
    assert emitted == [b"FULL"]


def test_session_short_sentence_not_fragmented():
    service = _StreamService(lambda text, on_chunk: _ok(f"<{text}>".encode()))
    emitted: List[bytes] = []
    session = VoiceTtsSession(
        service,
        lambda chunk, _ctype: emitted.append(chunk),
        sentence_streaming_enabled=True,
        first_sentence_min_chars=30,
    )
    text = "Sí. Esta es una respuesta completa."
    session.feed_text(text)
    assert service.calls == []
    session.finish(text)
    result = session.finalize()
    assert service.calls == [text]
    assert session.segment_count == 1
    assert result.audio_bytes == f"<{text}>".encode()
    assert emitted == [f"<{text}>".encode()]


def test_session_emits_segments_in_order_even_if_second_finishes_first():
    release_first = threading.Event()
    second_done = threading.Event()
    first_chunk_emitted = threading.Event()

    def handler(text, on_chunk):
        if text.startswith("Primera"):
            on_chunk(b"A1", "audio/mpeg")
            assert release_first.wait(2.0)
            on_chunk(b"A2", "audio/mpeg")
            return _ok(b"A1A2")
        on_chunk(b"B1", "audio/mpeg")
        on_chunk(b"B2", "audio/mpeg")
        second_done.set()
        return _ok(b"B1B2")

    service = _StreamService(handler)
    emitted: List[bytes] = []

    def on_chunk(chunk, _ctype):
        emitted.append(chunk)
        if chunk == b"A1":
            first_chunk_emitted.set()

    session = VoiceTtsSession(
        service,
        on_chunk,
        sentence_streaming_enabled=True,
        first_sentence_min_chars=10,
    )
    first = "Primera oración completa para probar."
    full = f"{first} Segunda parte final."
    session.feed_text(first + " ")
    session.feed_text("Segunda parte final.")
    assert first_chunk_emitted.wait(1.0)
    session.finish(full)
    assert second_done.wait(1.0)
    # El segundo segmento ya terminó pero debe esperar al primero.
    assert emitted == [b"A1"]
    release_first.set()
    result = session.finalize()

    assert emitted == [b"A1", b"A2", b"B1", b"B2"]
    assert result.ok is True
    assert result.audio_bytes == b"A1A2B1B2"
    assert service.calls == [first, "Segunda parte final."]


def test_session_strips_id3_header_from_second_segment():
    first_started = threading.Event()

    def handler(text, on_chunk):
        if text.startswith("Primera"):
            first_started.set()
            on_chunk(b"RAW0", "audio/mpeg")
            return _ok(b"RAW0")
        id3_header = b"ID3\x04\x00\x00\x00\x00\x00\x04"
        on_chunk(id3_header[:8], "audio/mpeg")
        on_chunk(id3_header[8:] + b"abcd" + b"\xff\xfbFRAME", "audio/mpeg")
        return _ok(id3_header + b"abcd\xff\xfbFRAME")

    service = _StreamService(handler)
    emitted: List[bytes] = []
    session = VoiceTtsSession(
        service,
        lambda chunk, _ctype: emitted.append(chunk),
        sentence_streaming_enabled=True,
        first_sentence_min_chars=10,
    )
    first = "Primera oración completa para probar."
    full = f"{first} Segunda parte final."
    session.feed_text(first + " ")
    session.feed_text("Segunda parte final.")
    assert first_started.wait(1.0)
    session.finish(full)
    result = session.finalize()

    assert emitted == [b"RAW0", b"\xff\xfbFRAME"]
    assert result.audio_bytes == b"RAW0\xff\xfbFRAME"
    assert b"ID3" not in result.audio_bytes
    assert result.ok is True


def test_session_partial_segment_failure_keeps_other_audio():
    first_started = threading.Event()

    def handler(text, on_chunk):
        if text.startswith("Primera"):
            first_started.set()
            on_chunk(b"A", "audio/mpeg")
            return _ok(b"A")
        return SynthesisResult(
            audio_bytes=b"",
            content_type="audio/wav",
            model="fake-tts",
            ok=False,
            error="provider down",
        )

    service = _StreamService(handler)
    emitted: List[bytes] = []
    session = VoiceTtsSession(
        service,
        lambda chunk, _ctype: emitted.append(chunk),
        sentence_streaming_enabled=True,
        first_sentence_min_chars=10,
    )
    first = "Primera oración completa para probar."
    session.feed_text(first + " ")
    session.feed_text("Segunda parte final.")
    assert first_started.wait(1.0)
    session.finish(f"{first} Segunda parte final.")
    result = session.finalize()

    assert emitted == [b"A"]
    assert result.ok is False
    assert result.audio_bytes == b"A"
    assert "provider down" in (result.error or "")


def test_session_first_segment_failure_keeps_second_audio_ordered():
    def handler(text, on_chunk):
        if text.startswith("Primera"):
            return SynthesisResult(
                audio_bytes=b"",
                content_type="audio/wav",
                model="fake-tts",
                ok=False,
                error="first failed",
            )
        on_chunk(b"B", "audio/mpeg")
        return _ok(b"B")

    service = _StreamService(handler)
    emitted: List[bytes] = []
    session = VoiceTtsSession(
        service,
        lambda chunk, _ctype: emitted.append(chunk),
        sentence_streaming_enabled=True,
        first_sentence_min_chars=10,
    )
    full = "Primera oración completa para probar. Segunda parte final."
    session.feed_text(full)
    session.finish(full)
    result = session.finalize()

    assert emitted == [b"B"]
    assert result.ok is False
    assert result.audio_bytes == b"B"
    assert "first failed" in (result.error or "")
