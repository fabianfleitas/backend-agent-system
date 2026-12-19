"""Benchmark de TTS (OpenRouter `/audio/speech`) por longitud de texto y modelo.

Mide la latencia real del proveedor para textos de ~50, ~120 y ~200 caracteres,
repetidas N veces, y muestra p50/p95 por combinación modelo/voz/longitud. Sirve
para decidir si conviene partir respuestas en frases/chunks (si el costo es
proporcional al texto) o si hay un costo fijo alto por llamada (en cuyo caso
conviene cambiar de modelo/proveedor).

Uso:
    python scripts/tts_benchmark.py
    python scripts/tts_benchmark.py --repeat 3 --lengths 50,120,200
    python scripts/tts_benchmark.py --models "hexgrad/kokoro-82m:ef_dora,otro/modelo:voz"

Lee `OPENROUTER_API_KEY` y `OPENROUTER_BASE_URL` desde `.env`/entorno (settings).
No imprime la API key. Genera llamadas reales con costo mínimo.
"""
from __future__ import annotations

import argparse
import os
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

TEXTS = {
    50: "La matrícula requiere presentar el documento de identidad vigente.",
    120: (
        "Para matricularse, el estudiante debe presentar el documento de identidad vigente "
        "y completar el formulario académico en Secretaría."
    ),
    200: (
        "Para matricularse, el estudiante debe presentar el documento de identidad vigente, "
        "completar el formulario académico en Secretaría y abonar la tasa correspondiente "
        "dentro del plazo establecido por el calendario institucional."
    ),
}


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * 0.95)))
    return ordered[index]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=3, help="Repeticiones por longitud")
    parser.add_argument("--lengths", default="50,120,200", help="Longitudes de texto (chars)")
    parser.add_argument(
        "--models",
        default="",
        help='Lista coma-separada "modelo:voz"; vacío usa TTS_MODEL/TTS_VOICE actuales',
    )
    parser.add_argument("--response-format", default=settings.tts_response_format)
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args(argv)

    api_key = settings.openrouter_api_key
    if not api_key:
        print("Falta OPENROUTER_API_KEY en .env/entorno", file=sys.stderr)
        return 2
    base_url = (settings.openrouter_base_url or "https://openrouter.ai/api/v1").rstrip("/")

    if args.models.strip():
        models: list[tuple[str, str]] = []
        for entry in args.models.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" in entry:
                model, voice = entry.split(":", 1)
            else:
                model, voice = entry, settings.tts_voice
            models.append((model.strip(), voice.strip()))
    else:
        models = [(settings.tts_model, settings.tts_voice)]

    lengths = [int(x) for x in args.lengths.split(",") if x.strip()]
    invalid = [n for n in lengths if n not in TEXTS]
    if invalid:
        print(f"Longitudes no soportadas: {invalid}. Usar: {sorted(TEXTS)}", file=sys.stderr)
        return 2

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    print(f"TTS endpoint={base_url}/audio/speech format={args.response_format}")
    print(f"{'model:voice':<42}{'chars':>6}{'n':>4}{'p50 ms':>10}{'p95 ms':>10}{'max ms':>10}{'bytes':>10}")
    failures = 0
    with httpx.Client(timeout=args.timeout) as client:
        for model, voice in models:
            for length in lengths:
                text = TEXTS[length]
                samples: list[float] = []
                sizes: list[int] = []
                for _ in range(args.repeat):
                    started = time.perf_counter()
                    try:
                        resp = client.post(
                            f"{base_url}/audio/speech",
                            headers=headers,
                            json={
                                "model": model,
                                "input": text,
                                "voice": voice,
                                "response_format": args.response_format,
                            },
                        )
                        elapsed = (time.perf_counter() - started) * 1000.0
                        if resp.status_code == 200 and resp.content:
                            samples.append(elapsed)
                            sizes.append(len(resp.content))
                        else:
                            failures += 1
                            print(
                                f"  error model={model} voice={voice} chars={length} "
                                f"status={resp.status_code} body={resp.text[:160]}",
                                file=sys.stderr,
                            )
                    except Exception as exc:  # noqa: BLE001
                        failures += 1
                        elapsed = (time.perf_counter() - started) * 1000.0
                        print(
                            f"  error model={model} voice={voice} chars={length} "
                            f"{type(exc).__name__}: {exc}",
                            file=sys.stderr,
                        )
                if samples:
                    print(
                        f"{model + ':' + voice:<42}{length:>6}{len(samples):>4}"
                        f"{statistics.median(samples):>10.1f}{_p95(samples):>10.1f}"
                        f"{max(samples):>10.1f}{round(statistics.mean(sizes)):>10}"
                    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
