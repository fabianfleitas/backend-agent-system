"""Sesión de TTS en streaming por oraciones para `/api/chat/voice/stream`.

Responsabilidades:
- Recibir los deltas de texto ya restaurados de PII mientras el LLM genera.
- Detectar la primera oración (con mínimo/máximo de caracteres) y sintetizarla
  de inmediato vía `SynthesisService.synthesize_stream`, en paralelo con el
  resto de la generación y la persistencia del turno.
- Al llegar la respuesta final (`finish`), sintetizar el resto del texto como
  segundo segmento (también en paralelo con la persistencia).
- Emitir los chunks de audio en orden estricto de segmento aunque las síntesis
  terminen desordenadas, y devolver un `SynthesisResult` agregado con el audio
  concatenado para `done.audio_base64`.

Invariantes:
- Con `sentence_streaming_enabled=False` no parte el texto: `finish` sintetiza
  el texto completo en un único segmento (comportamiento Fase 1).
- El texto recibido ya pasó por la restauración PII del `ChatService`; nunca se
  segmentan tokens `[PII_*]` sin restaurar.
- En segmentos posteriores al primero se elimina la cabecera ID3v2 del MP3
  (si existe) para que la concatenación en un mismo `SourceBuffer` no tenga
  tags intermedios.
- Los fallos son controlados: un segmento fallido no tumba a los demás; se
  conserva el audio disponible y se reporta `ok=False` con el detalle.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, List, Optional, Tuple

from app.services.synthesis_service import SynthesisResult

logger = logging.getLogger(__name__)

# Fin de oración: signo(s) de puntuación + comillas/paréntesis de cierre. El
# lookahead exige espacio o fin de texto (evita decimales tipo 10.5).
_SENTENCE_END_RE = re.compile(r"[.!?…]+[»”\"')\]]*(?=\s|$)")
_ID3_MAX_HEADER_BYTES = 1_000_000


def _find_first_sentence(
    text: str,
    *,
    min_chars: int,
    max_chars: int,
) -> Tuple[Optional[str], Optional[int]]:
    """Devuelve `(oración, índice_fin)` para la primera oración lista, o `(None, None)`.

    Requiere que después del signo haya otro carácter (espacio + mayúscula/¿/¡)
    para no cortar en abreviaturas antes de recibir el siguiente delta. Si el
    texto supera `max_chars` sin oración válida, corta en el último espacio
    dentro del tope para no postergar el TTS indefinidamente.
    """
    for match in _SENTENCE_END_RE.finditer(text):
        end = match.end()
        sentence = text[:end].strip()
        if len(sentence) < min_chars:
            continue
        next_pos = end
        while next_pos < len(text) and text[next_pos].isspace():
            next_pos += 1
        if next_pos >= len(text):
            # Aún no llegó el carácter siguiente: esperar (puede ser abreviatura).
            continue
        nxt = text[next_pos]
        if nxt.isupper() or nxt in "¿¡":
            return sentence, end
    if len(text) >= max_chars:
        cut = text.rfind(" ", min_chars, max_chars + 1)
        if cut == -1:
            cut = max_chars
        sentence = text[:cut].strip()
        if len(sentence) >= min_chars:
            return sentence, cut
    return None, None


@dataclass
class _SegmentState:
    """Estado y cola de chunks de un segmento TTS (en orden de emisión)."""

    index: int
    text: str
    strip_id3: bool
    chunks: Deque[Tuple[bytes, str]] = field(default_factory=deque)
    finished: bool = False
    result: Optional[SynthesisResult] = None
    header_checked: bool = True
    header_buffer: bytearray = field(default_factory=bytearray)
    last_content_type: str = "audio/mpeg"


class VoiceTtsSession:
    """Orquesta la síntesis TTS de hasta dos segmentos con emisión ordenada."""

    def __init__(
        self,
        synthesis_service,
        on_chunk: Callable[[bytes, str], None],
        *,
        sentence_streaming_enabled: bool = False,
        first_sentence_min_chars: int = 30,
        segment_max_chars: int = 350,
        max_workers: int = 2,
    ) -> None:
        self._synthesis_service = synthesis_service
        self._on_chunk = on_chunk
        self._sentence_streaming_enabled = bool(sentence_streaming_enabled)
        self._first_sentence_min_chars = max(1, int(first_sentence_min_chars or 30))
        self._segment_max_chars = max(
            self._first_sentence_min_chars, int(segment_max_chars or 350)
        )
        self._max_workers = max(1, int(max_workers or 2))

        self._cond = threading.Condition(threading.Lock())
        self._segments: List[_SegmentState] = []
        self._results: Dict[int, SynthesisResult] = {}
        self._audio_parts: List[bytes] = []
        self._first_content_type: Optional[str] = None
        self._futures: List[Future] = []
        self._executor: Optional[ThreadPoolExecutor] = None
        self._emitter_thread: Optional[threading.Thread] = None
        self._emitter_done = False
        self._aborted = False
        self._finished = False
        self._finalized = False
        self._first_started = False
        self._split_end: Optional[int] = None
        self._streamed_text = ""
        self._started_at: Optional[float] = None
        self._first_submit_at: Optional[float] = None

    # ------------------------------------------------------------------ API
    @property
    def segment_count(self) -> int:
        with self._cond:
            return len(self._segments)

    @property
    def first_submit_at(self) -> Optional[float]:
        return self._first_submit_at

    def feed_text(self, delta: str) -> None:
        """Recibe un delta de texto ya restaurado y detecta la primera oración."""
        if not delta:
            return
        with self._cond:
            if self._aborted or self._finished:
                return
            self._streamed_text += delta
            if not self._sentence_streaming_enabled or self._first_started:
                return
            sentence, end = _find_first_sentence(
                self._streamed_text,
                min_chars=self._first_sentence_min_chars,
                max_chars=self._segment_max_chars,
            )
            if sentence and end is not None:
                self._first_started = True
                self._split_end = end
                self._submit_segment_locked(sentence)

    def finish(self, final_answer: str) -> None:
        """Cierra la entrada de texto y dispara el resto (o el texto completo)."""
        with self._cond:
            if self._aborted or self._finished:
                return
            self._finished = True
            answer = final_answer or ""
            if not self._first_started:
                segment = answer.strip()
                if segment:
                    self._submit_segment_locked(segment)
                return
            remainder = self._extract_remainder_locked(answer)
            if remainder:
                self._submit_segment_locked(remainder)

    def finalize(self) -> SynthesisResult:
        """Espera todas las síntesis/emisiones y devuelve el resultado agregado."""
        with self._cond:
            self._finalized = True
            self._cond.notify_all()
            executor = self._executor
            emitter = self._emitter_thread
        if executor is not None:
            executor.shutdown(wait=True)
        if emitter is not None:
            with self._cond:
                while not self._emitter_done and not self._aborted:
                    self._cond.wait(timeout=0.05)
        emitter_thread = emitter
        if emitter_thread is not None and emitter_thread.is_alive():
            emitter_thread.join(timeout=2.0)
        return self._build_aggregate_result()

    def abort(self) -> None:
        """Cancela/descarta la sesión ante error o retorno temprano."""
        with self._cond:
            self._aborted = True
            self._finished = True
            self._cond.notify_all()
            executor = self._executor
            futures = list(self._futures)
        if executor is not None:
            for future in futures:
                future.cancel()
            executor.shutdown(wait=False)

    # ------------------------------------------------------------ internals
    def _extract_remainder_locked(self, final_answer: str) -> str:
        if not final_answer:
            return ""
        if self._split_end is not None and final_answer == self._streamed_text:
            return final_answer[self._split_end :].strip()
        first_text = self._segments[0].text if self._segments else ""
        if first_text and final_answer.startswith(first_text):
            return final_answer[len(first_text) :].strip()
        if first_text:
            found = final_answer.find(first_text)
            if found != -1:
                return final_answer[found + len(first_text) :].strip()
        if self._split_end is not None and self._streamed_text:
            logger.warning(
                "TTS sentence remainder mismatch final_len=%s streamed_len=%s; using streamed tail",
                len(final_answer),
                len(self._streamed_text),
            )
            return self._streamed_text[self._split_end :].strip()
        return final_answer.strip()

    def _submit_segment_locked(self, text: str) -> None:
        index = len(self._segments)
        state = _SegmentState(
            index=index,
            text=text,
            strip_id3=index > 0,
            header_checked=index == 0,
        )
        self._segments.append(state)
        now = time.perf_counter()
        if self._first_submit_at is None:
            self._first_submit_at = now
            self._started_at = now
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_workers,
                thread_name_prefix="voice-tts-seg",
            )
        if self._emitter_thread is None:
            self._emitter_thread = threading.Thread(
                target=self._emitter_loop,
                name="voice-tts-emitter",
                daemon=True,
            )
            self._emitter_thread.start()
        self._futures.append(self._executor.submit(self._run_segment, state))
        self._cond.notify_all()

    def _append_chunk_locked(
        self, state: _SegmentState, data: bytes, content_type: str
    ) -> None:
        if not data:
            return
        state.chunks.append((data, content_type))
        self._cond.notify_all()

    def _process_segment_chunk_locked(
        self, state: _SegmentState, data: bytes, content_type: str
    ) -> None:
        if not data:
            return
        state.last_content_type = content_type
        if not state.strip_id3 or state.header_checked:
            self._append_chunk_locked(state, data, content_type)
            return
        state.header_buffer.extend(data)
        buf = state.header_buffer
        if len(buf) < 3:
            if b"ID3".startswith(bytes(buf)):
                return
        if bytes(buf[:3]) != b"ID3":
            state.header_checked = True
            payload = bytes(buf)
            buf.clear()
            self._append_chunk_locked(state, payload, content_type)
            return
        if len(buf) < 10:
            return
        flags = buf[5]
        size = (
            ((buf[6] & 0x7F) << 21)
            | ((buf[7] & 0x7F) << 14)
            | ((buf[8] & 0x7F) << 7)
            | (buf[9] & 0x7F)
        )
        total = 10 + size + (10 if (flags & 0x10) else 0)
        if total < 10 or total > _ID3_MAX_HEADER_BYTES:
            state.header_checked = True
            payload = bytes(buf)
            buf.clear()
            self._append_chunk_locked(state, payload, content_type)
            return
        if len(buf) < total:
            return
        payload = bytes(buf[total:])
        buf.clear()
        state.header_checked = True
        if payload:
            self._append_chunk_locked(state, payload, content_type)

    def _flush_header_locked(self, state: _SegmentState) -> None:
        if state.header_checked:
            return
        pending = bytes(state.header_buffer)
        state.header_buffer.clear()
        state.header_checked = True
        if pending:
            self._append_chunk_locked(state, pending, state.last_content_type)

    def _run_segment(self, state: _SegmentState) -> None:
        emitted_local = 0
        stream_fn = getattr(self._synthesis_service, "synthesize_stream", None)

        def _on_chunk(chunk: bytes, content_type: str) -> None:
            nonlocal emitted_local
            if not chunk:
                return
            emitted_local += 1
            with self._cond:
                if self._aborted:
                    return
                self._process_segment_chunk_locked(
                    state, bytes(chunk), content_type or "audio/mpeg"
                )

        try:
            if callable(stream_fn):
                result = stream_fn(state.text, _on_chunk)
            else:
                result = self._synthesis_service.synthesize(state.text)
        except Exception as exc:  # noqa: BLE001 - degradación graceful
            logger.warning(
                "TTS segment failed segment_index=%s error=%s", state.index, exc
            )
            result = SynthesisResult(
                audio_bytes=b"",
                content_type="audio/wav",
                model=getattr(self._synthesis_service, "model", "tts"),
                ok=False,
                error=str(exc),
            )
        if result is None:
            result = SynthesisResult(
                audio_bytes=b"",
                content_type="audio/wav",
                model=getattr(self._synthesis_service, "model", "tts"),
                ok=False,
                error="empty synthesis result",
            )
        try:
            raw = getattr(result, "audio_bytes", b"") or b""
            if emitted_local == 0 and raw:
                # Fallback no-stream (p. ej. SSE no soportado): entregar el
                # audio completo como un único chunk para respetar el orden.
                _on_chunk(raw, getattr(result, "content_type", "audio/mpeg") or "audio/mpeg")
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "TTS segment audio emit failed segment_index=%s error=%s",
                state.index,
                exc,
            )
        with self._cond:
            if not self._aborted:
                self._flush_header_locked(state)
                state.result = result
                state.finished = True
            self._cond.notify_all()

    def _emitter_loop(self) -> None:
        idx = 0
        while True:
            item: Optional[Tuple[bytes, str]] = None
            with self._cond:
                while True:
                    if self._aborted:
                        return
                    state = self._segments[idx] if idx < len(self._segments) else None
                    if state is not None:
                        if state.chunks:
                            item = state.chunks.popleft()
                            break
                        if state.finished:
                            if state.result is not None:
                                self._results[idx] = state.result
                            idx += 1
                            continue
                    if self._finalized and idx >= len(self._segments):
                        self._emitter_done = True
                        self._cond.notify_all()
                        return
                    self._cond.wait()
            if item is None:
                continue
            chunk, content_type = item
            with self._cond:
                if self._first_content_type is None:
                    self._first_content_type = content_type
                self._audio_parts.append(chunk)
            try:
                self._on_chunk(chunk, content_type)
            except Exception as exc:  # noqa: BLE001
                logger.warning("TTS emitted chunk callback failed: %s", exc)

    def _build_aggregate_result(self) -> SynthesisResult:
        with self._cond:
            states = list(self._segments)
            results = [self._results.get(i) for i in range(len(states))]
            audio = b"".join(self._audio_parts)
            content_type = self._first_content_type
            started_at = self._started_at
        valid_results = [r for r in results if r is not None]
        if not valid_results:
            model = getattr(self._synthesis_service, "model", "tts")
            return SynthesisResult(
                audio_bytes=audio,
                content_type=content_type or "audio/wav",
                model=model,
                elapsed_ms=(
                    (time.perf_counter() - started_at) * 1000.0 if started_at else 0.0
                ),
                ok=False,
                error="empty text",
            )
        errors: List[str] = []
        for idx, result in enumerate(results):
            if result is None:
                errors.append(
                    f"segment {idx}: missing result" if len(states) > 1 else "tts failed"
                )
            elif not result.ok:
                err = result.error or "tts failed"
                errors.append(
                    f"segment {idx}: {err}" if len(states) > 1 else err
                )
        all_ok = all(r is not None and r.ok for r in results)
        error_msg = None if all_ok else "; ".join(errors) or "tts failed"
        first = next((r for r in valid_results if r is not None), None)
        first_chunk_ms = next(
            (
                float(r.first_chunk_ms)
                for r in valid_results
                if r is not None and float(getattr(r, "first_chunk_ms", 0.0) or 0.0) > 0
            ),
            0.0,
        )
        return SynthesisResult(
            audio_bytes=audio,
            content_type=content_type
            or (first.content_type if first is not None else "audio/wav"),
            model=first.model if first is not None else getattr(self._synthesis_service, "model", "tts"),
            elapsed_ms=(
                (time.perf_counter() - started_at) * 1000.0 if started_at else 0.0
            ),
            ok=all_ok,
            error=error_msg,
            streamed=any(bool(getattr(r, "streamed", False)) for r in valid_results),
            first_chunk_ms=first_chunk_ms,
        )
