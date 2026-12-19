"""Benchmark de STT (OpenRouter `/audio/transcriptions`) por modelo.

Envía el mismo audio real a uno o más modelos STT y mide latencia p50/p95 y
longitud de transcripción. Sirve para comparar `STT_MODEL` actual contra
candidatos antes de cambiarlo en `.env`.

Uso:
    python scripts/stt_benchmark.py
    python scripts/stt_benchmark.py --repeat 3 --audio eval/audios/g01.mp3
    python scripts/stt_benchmark.py --models "x-ai/grok-stt-2.0,otro/modelo"

Lee `OPENROUTER_API_KEY` y `OPENROUTER_BASE_URL` desde `.env`/entorno. No
imprime la API key. Genera llamadas reales con costo mínimo.
"""
from __future__ import annotations

import argparse
import base64
import mimetypes
import statistics
import sys
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import httpx
except ImportError:  # pragma: no cover
    print("Falta httpx", file=sys.stderr)
    raise SystemExit(2)

from app.core.config import settings  # noqa: E402


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * 0.95)))
    return ordered[index]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--audio", default="eval/audios/g01.mp3")
    parser.add_argument("--models", default="", help="Lista coma-separada; vacío usa STT_MODEL actual")
    parser.add_argument("--response-format", default=settings.stt_response_format)
    parser.add_argument(
        "--provider-only",
        default=getattr(settings, "stt_provider_only", ""),
        help="Proveedores permitidos coma-separados (vacío = ruteo automático)",
    )
    parser.add_argument(
        "--allow-fallbacks",
        action="store_true",
        default=getattr(settings, "stt_provider_allow_fallbacks", True),
        help="Permitir fallback a otros proveedores si los permitidos fallan",
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)

    api_key = settings.openrouter_api_key
    if not api_key:
        print("Falta OPENROUTER_API_KEY en .env/entorno", file=sys.stderr)
        return 2
    base_url = (settings.openrouter_base_url or "https://openrouter.ai/api/v1").rstrip("/")
    models = [m.strip() for m in args.models.split(",") if m.strip()] or [settings.stt_model]

    audio_path = Path(args.audio)
    if not audio_path.is_file():
        print(f"Audio no encontrado: {audio_path}", file=sys.stderr)
        return 2
    audio_bytes = audio_path.read_bytes()
    content_type = mimetypes.guess_type(audio_path.name)[0] or "application/octet-stream"

    headers = {"Authorization": f"Bearer {api_key}"}
    print(f"STT endpoint={base_url}/audio/transcriptions audio={audio_path} bytes={len(audio_bytes)}")
    print(f"{'model':<42}{'n':>4}{'p50 ms':>10}{'p95 ms':>10}{'max ms':>10}{'text_len':>10}")
    failures = 0
    with httpx.Client(timeout=args.timeout) as client:
        for model in models:
            samples: list[float] = []
            text_lengths: list[int] = []
            for _ in range(args.repeat):
                started = time.perf_counter()
                try:
                    payload: dict = {"model": model, "response_format": args.response_format}
                    providers = [p.strip() for p in (args.provider_only or "").split(",") if p.strip()]
                    if providers:
                        payload["provider"] = {
                            "only": providers,
                            "allow_fallbacks": bool(args.allow_fallbacks),
                        }
                    resp = client.post(
                        f"{base_url}/audio/transcriptions",
                        headers=headers,
                        json={**payload, "input_audio": {"data": base64.b64encode(audio_bytes).decode(), "format": "mp3"}},
                    )
                    elapsed = (time.perf_counter() - started) * 1000.0
                    if resp.status_code == 200:
                        data = resp.json()
                        text = (data.get("text") or "").strip()
                        samples.append(elapsed)
                        text_lengths.append(len(text))
                    else:
                        failures += 1
                        print(
                            f"  error model={model} status={resp.status_code} body={resp.text[:160]}",
                            file=sys.stderr,
                        )
                except Exception as exc:  # noqa: BLE001
                    failures += 1
                    print(f"  error model={model} {type(exc).__name__}: {exc}", file=sys.stderr)
            if samples:
                print(
                    f"{model:<42}{len(samples):>4}{statistics.median(samples):>10.1f}"
                    f"{_p95(samples):>10.1f}{max(samples):>10.1f}"
                    f"{round(statistics.mean(text_lengths)):>10}"
                )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
