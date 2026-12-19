"""Utilidades de medición de latencias y alertas de etapas lentas.

Responsabilidad única: centralizar el aviso (`slow_stage`) cuando una etapa del
pipeline supera `settings.slow_stage_warn_ms`. Las mediciones se hacen en cada
servicio/ruta con `time.perf_counter()`; este módulo solo decide si se emite un
WARNING fácil de grepear en logs.

Uso típico::

    warn_slow_stages(
        {"stt": 1200.0, "chat_pipeline": 4100.0},
        operation="voice_endpoint",
        context={"conversation_id": 1, "audit_id": "..."},
    )
"""
from __future__ import annotations

import logging
from typing import Iterable, Mapping, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

# Claves agregadas que repiten tiempo de sub-etapas ya medidas; no se alertan
# por separado para no duplicar warnings.
_DEFAULT_IGNORE = (
    "total",
    "service_total",
    "persistence_and_handoff",
    "audio_persistence",
    "pii_engine_load_once",
    "pipeline_ms",
    # Agregados con sub-etapas medidas: se alerta la hoja, no el total.
    "retrieval",
    "generation",
    "stt_provider",
    "tts_provider",
)


def warn_slow_stages(
    timings_ms: Mapping[str, float],
    *,
    operation: str,
    context: Optional[Mapping[str, object]] = None,
    ignore: Iterable[str] = _DEFAULT_IGNORE,
    threshold_ms: Optional[float] = None,
) -> None:
    """Emite un WARNING por cada etapa que supere el umbral configurado.

    Args:
        timings_ms: mapa etapa -> milisegundos.
        operation: identificador del flujo (`voice_endpoint`, `chat_pipeline`...).
        context: datos de correlación (conversation_id, audit_id, origin).
        ignore: claves agregadas que no deben alertarse por separado.
        threshold_ms: umbral explícito; si es None usa `settings.slow_stage_warn_ms`.
            Un valor <= 0 desactiva la alerta.

    Efectos secundarios: escribe en el logger de este módulo (WARNING).
    """
    limit = settings.slow_stage_warn_ms if threshold_ms is None else threshold_ms
    if limit is None or limit <= 0:
        return
    ignored = set(ignore)
    ctx = dict(context or {})
    for stage, elapsed in timings_ms.items():
        if stage in ignored:
            continue
        if elapsed is not None and elapsed >= limit:
            logger.warning(
                "slow_stage operation=%s stage=%s elapsed_ms=%.1f threshold_ms=%.1f context=%s",
                operation,
                stage,
                elapsed,
                limit,
                ctx,
            )
