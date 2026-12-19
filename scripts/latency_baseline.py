"""Línea base de latencia y prueba de concurrencia contra un backend corriendo.

Envía N consultas de texto, M de voz (si hay archivo de audio) y una ráfaga
concurrente de historial (lista + detalles) para verificar que no aparezcan
errores de concurrencia (500/401/PROTOCOL_ERROR) y medir p50/p95.

Uso:
    python scripts/latency_baseline.py --token "$JWT" --api-url http://127.0.0.1:8000
    python scripts/latency_baseline.py --token "$JWT" --text-count 10 --voice-count 5 \
        --audio eval/audios/g01.mp3 --history-concurrency 8
    API_TOKEN="$JWT" python scripts/latency_baseline.py

Requiere `httpx` (ya instalado como dependencia de la app). No imprime el token.
Sale con código 1 si alguna respuesta no es 2xx.
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

try:
    import httpx
except ImportError:  # pragma: no cover - script operativo
    print("Falta httpx: instalalo con `pip install httpx`", file=sys.stderr)
    raise SystemExit(2)

QUESTION = "¿Cuáles son los requisitos para matricularme?"


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * 0.95)))
    return ordered[index]


def _summary(name: str, samples: list[float], failures: int) -> None:
    if not samples:
        print(f"{name:<20} sin muestras (fallos={failures})")
        return
    print(
        f"{name:<20} n={len(samples):<3} p50={statistics.median(samples):7.1f} ms "
        f"p95={_p95(samples):7.1f} ms max={max(samples):7.1f} ms fallos={failures}"
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", default=os.environ.get("API_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--token", default=os.environ.get("API_TOKEN", ""))
    parser.add_argument("--conversation-id", type=int, default=None)
    parser.add_argument("--text-count", type=int, default=10)
    parser.add_argument("--voice-count", type=int, default=5)
    parser.add_argument("--audio", default="eval/audios/g01.mp3")
    parser.add_argument("--history-concurrency", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)

    if not args.token:
        print("Falta --token (o API_TOKEN).", file=sys.stderr)
        return 2
    base = args.api_url.rstrip("/")
    headers = {"Authorization": f"Bearer {args.token}"}
    client = httpx.Client(base_url=base, headers=headers, timeout=args.timeout)
    failures = 0

    # Conversación de trabajo: la indicada o una nueva.
    conversation_id = args.conversation_id
    if conversation_id is None:
        resp = client.post("/api/conversations/")
        if resp.status_code != 201:
            print(f"No se pudo crear conversación: {resp.status_code} {resp.text[:200]}", file=sys.stderr)
            return 1
        conversation_id = resp.json()["id"]
    print(f"API={base} conversación={conversation_id}")

    # 1) Consultas de texto
    text_samples: list[float] = []
    for i in range(args.text_count):
        started = time.perf_counter()
        resp = client.post(
            "/api/chat/query",
            json={"conversation_id": conversation_id, "message": f"{QUESTION} (baseline {i + 1})"},
        )
        elapsed = (time.perf_counter() - started) * 1000.0
        if 200 <= resp.status_code < 300:
            text_samples.append(elapsed)
        else:
            failures += 1
            print(f"texto #{i + 1} -> {resp.status_code} {resp.text[:200]}", file=sys.stderr)
    _summary("texto", text_samples, args.text_count - len(text_samples))

    # 2) Consultas de voz (si el audio existe)
    audio_path = Path(args.audio)
    if args.voice_count > 0 and audio_path.is_file():
        audio_bytes = audio_path.read_bytes()
        voice_samples: list[float] = []
        for i in range(args.voice_count):
            started = time.perf_counter()
            resp = client.post(
                "/api/chat/voice",
                params={"conversation_id": conversation_id},
                files={"audio": (audio_path.name, audio_bytes, "audio/mpeg")},
                data={"consent_external_processing": "true"},
            )
            elapsed = (time.perf_counter() - started) * 1000.0
            if 200 <= resp.status_code < 300:
                voice_samples.append(elapsed)
            else:
                failures += 1
                print(f"voz #{i + 1} -> {resp.status_code} {resp.text[:200]}", file=sys.stderr)
        _summary("voz", voice_samples, args.voice_count - len(voice_samples))
    else:
        print(f"voz omitida (audio no encontrado: {audio_path})")

    # 3) Ráfaga concurrente de historial: lista + detalles
    hist_samples: list[float] = []
    hist_failures = 0

    def _history_worker(_index: int) -> tuple[bool, float]:
        started = time.perf_counter()
        try:
            listing = client.get("/api/conversations/", params={"limit": 20, "offset": 0})
            if listing.status_code != 200:
                return False, (time.perf_counter() - started) * 1000.0
            items = listing.json().get("items") or []
            ids = [item["id"] for item in items]
            if ids:
                batch = client.post("/api/conversations/details", json={"conversation_ids": ids})
                if batch.status_code != 200:
                    return False, (time.perf_counter() - started) * 1000.0
            return True, (time.perf_counter() - started) * 1000.0
        except Exception as exc:  # noqa: BLE001
            print(f"historial error: {type(exc).__name__}: {exc}", file=sys.stderr)
            return False, (time.perf_counter() - started) * 1000.0

    with ThreadPoolExecutor(max_workers=max(1, args.history_concurrency)) as pool:
        for ok, elapsed in pool.map(_history_worker, range(args.history_concurrency)):
            if ok:
                hist_samples.append(elapsed)
            else:
                hist_failures += 1
    failures += hist_failures
    _summary("historial(carga)", hist_samples, hist_failures)

    client.close()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
