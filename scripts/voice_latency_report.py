"""Resume la latencia de las consultas de voz a partir de los logs del backend.

Lee líneas `voice_endpoint_timing` y `chat_timing` (emitidas por
`app/api/chat/routes.py` y `app/services/chat_service.py`) y calcula por etapa
n, p50, p95 y máximo en milisegundos.

Uso:
    python scripts/voice_latency_report.py logs/backend.log
    docker compose logs backend | python scripts/voice_latency_report.py -
    python scripts/voice_latency_report.py logs/backend.log --conversation-id 42

No requiere dependencias externas ni conexión a Supabase.
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from collections import defaultdict
from typing import Iterable, Optional

_VOICE_RE = re.compile(
    r"voice_endpoint_timing\b.*?total_ms=(?P<total>[0-9.]+)\s+stages_ms=(?P<stages>\{[^}]*\})"
)
_CHAT_RE = re.compile(
    r"chat_timing\b.*?conversation_id=(?P<conversation_id>\S+).*?timings_ms=(?P<timings>\{[^}]*\})"
)
_CONVERSATION_RE = re.compile(r"conversation_id=(?P<conversation_id>\d+)")


def _parse_dict(raw: str) -> dict[str, float]:
    """Convierte el dict literal del log (`{'stt': 12.3}`) a `{str: float}`."""
    try:
        parsed = ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key): float(value) for key, value in parsed.items() if isinstance(value, (int, float))}


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * fraction)))
    return ordered[index]


def collect(
    lines: Iterable[str], conversation_id: Optional[int] = None
) -> tuple[dict[str, list[float]], dict[str, list[float]]]:
    """Agrupa los tiempos por etapa para `voice_endpoint_timing` y `chat_timing`."""
    voice: dict[str, list[float]] = defaultdict(list)
    chat: dict[str, list[float]] = defaultdict(list)
    for line in lines:
        match = _VOICE_RE.search(line)
        if match:
            conv = _CONVERSATION_RE.search(line)
            if conversation_id is not None and (
                not conv or int(conv.group("conversation_id")) != conversation_id
            ):
                continue
            for stage, elapsed in _parse_dict(match.group("stages")).items():
                voice[stage].append(elapsed)
            voice["total"].append(float(match.group("total")))
            continue
        match = _CHAT_RE.search(line)
        if match:
            if conversation_id is not None and (
                match.group("conversation_id") == "None"
                or int(match.group("conversation_id")) != conversation_id
            ):
                continue
            for stage, elapsed in _parse_dict(match.group("timings")).items():
                chat[stage].append(elapsed)
    return dict(voice), dict(chat)


def _format_table(title: str, stages: dict[str, list[float]]) -> str:
    lines = [f"\n== {title} =="]
    if not stages:
        lines.append("(sin datos)")
        return "\n".join(lines)
    lines.append(f"{'stage':<28}{'n':>5}{'p50 ms':>11}{'p95 ms':>11}{'max ms':>11}")
    for stage in sorted(stages, key=lambda key: -_percentile(stages[key], 0.95)):
        values = stages[stage]
        lines.append(
            f"{stage:<28}{len(values):>5}"
            f"{_percentile(values, 0.50):>11.1f}"
            f"{_percentile(values, 0.95):>11.1f}"
            f"{max(values):>11.1f}"
        )
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logfile", nargs="?", default="-", help="Archivo de log o '-' para stdin")
    parser.add_argument("--conversation-id", type=int, default=None)
    args = parser.parse_args(argv)

    if args.logfile == "-":
        lines = sys.stdin
    else:
        lines = open(args.logfile, encoding="utf-8", errors="replace")
    try:
        voice, chat = collect(lines, args.conversation_id)
    finally:
        if args.logfile != "-":
            lines.close()

    print(_format_table("voice_endpoint_timing (etapas de la ruta /voice)", voice))
    print(_format_table("chat_timing (pipeline RAG + LLM)", chat))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
