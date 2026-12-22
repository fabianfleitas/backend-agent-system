"""Servicio de anonimización/desanonimización de PII (Presidio + patrones locales).

Responsabilidades:
- Detectar PII en la pregunta del usuario antes de enviarla al proveedor LLM:
  NER con Presidio (spaCy español), patrones locales (cédula UY/PY, teléfono
  E.164, email) y datos del propio perfil del usuario (self-PII).
- Reemplazar cada span por tokens deterministas `[PII_TIPO_N]` y devolver los
  mappings token -> valor original para poder restaurar la respuesta.
- Persistir mappings en `pii_mappings` con TTL (`pii_mapping_retention_days`).
- Restaurar localmente los tokens en la respuesta del LLM antes de persistirla.

Invariantes críticas:
- Fail-closed: si la política PII está activa y el detector Presidio no está
  disponible (o falla en runtime), `anonymize` devuelve `available=False` con
  `error`; el flujo de chat debe abstenerse de llamar al proveedor externo.
- Los tokens deben ser únicos y secuenciales por posición de aparición para
  que la restauración sea determinista; el tipo se normaliza a mayúsculas con
  `_normalize_type` (p. ej. `PERSON`, `EMAIL_ADDRESS`, `CI`).
- Se excluye el falso positivo conocido de spaCy ("Necesito" etiquetado como
  LOCATION/PERSON) sin alterar el umbral global de confianza.
"""
from __future__ import annotations

import logging
import re
import unicodedata

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.core.config import settings
from app.repositories.pii_repository import PiiRepository

logger = logging.getLogger(__name__)


@dataclass
class AnonymizeResult:
    """Resultado de anonimizar un texto: texto con tokens, mappings y disponibilidad."""

    text: str
    mappings: List[dict] = field(default_factory=list)
    detected_count: int = 0
    available: bool = True
    error: Optional[str] = None


def _normalize_type(entity_type: str) -> str:
    """Normaliza un tipo de entidad a `UPPER_SNAKE_CASE` para usarlo en tokens."""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", entity_type or "UNKNOWN").strip("_")
    return cleaned.upper() or "UNKNOWN"


# spaCy es_core_news_md occasionally labels the standalone Spanish verb
# "Necesito" as a LOCATION or PERSON when it starts a sentence (often after
# synthetic PII). This exact-span, entity-specific exception avoids changing the
# global confidence threshold or suppressing other recognizers (e.g. local
# ID/email patterns).
_KNOWN_NER_FALSE_POSITIVES = {
    ("es", "LOCATION", "necesito"),
    ("es", "PERSON", "necesito"),
}


class PresidioPiiDetector:
    """Detector NER via Presidio (spaCy es). available=False si el modelo falta."""

    def __init__(self, model: Optional[str] = None, language: Optional[str] = None) -> None:
        """Carga el engine de Presidio con el modelo spaCy configurado.

        No lanza si el modelo/paquetes faltan: marca `available=False` y guarda
        el error en `self.error` para que el llamador aplique fail-closed.
        """
        self.model = model or settings.pii_nlp_model
        self.language = language or settings.pii_language
        self._engine: Any = None
        self.error: Optional[str] = None
        self.available = False
        # Tiempo de carga única del modelo spaCy (diagnóstico de picos iniciales).
        self.load_ms: float = 0.0
        self._load()

    def _load(self) -> None:
        """Inicializa AnalyzerEngine con NlpEngineProvider (spaCy) y umbral 0.5.

        Captura cualquier excepción de importación/carga del modelo y deja el
        detector no disponible en lugar de propagar el error.
        """
        try:
            import time

            from presidio_analyzer import AnalyzerEngine
            from presidio_analyzer.nlp_engine import NlpEngineProvider

            load_started = time.perf_counter()
            configuration = {
                "nlp_engine_name": "spacy",
                "models": [{"lang_code": self.language, "model_name": self.model}],
            }
            provider = NlpEngineProvider(nlp_configuration=configuration)
            nlp_engine = provider.create_engine()
            self._engine = AnalyzerEngine(nlp_engine=nlp_engine, default_score_threshold=0.5)
            self.available = True
            self.load_ms = (time.perf_counter() - load_started) * 1000.0
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            logger.warning("PII detector unavailable model=%s: %s", self.model, self.error)

    def analyze(self, text: str, language: Optional[str] = None) -> List[dict]:
        """Ejecuta NER de Presidio y devuelve detecciones `{start, end, pii_type}`.

        Si el detector no está disponible retorna []. Descarta los falsos
        positivos exactos listados en `_KNOWN_NER_FALSE_POSITIVES`.
        """
        if not self._engine or not self.available:
            return []
        effective_language = language or self.language
        results = self._engine.analyze(text=text, language=effective_language)
        detections = []
        for result in results:
            start, end = int(result.start), int(result.end)
            entity_type = _normalize_type(result.entity_type)
            detected_text = text[start:end].strip().casefold()
            if (effective_language, entity_type, detected_text) in _KNOWN_NER_FALSE_POSITIVES:
                continue
            detections.append(
                {"start": start, "end": end, "pii_type": entity_type}
            )
        return detections


_presidio_detector: Optional[PresidioPiiDetector] = None


def get_presidio_detector() -> PresidioPiiDetector:
    """Singleton perezoso del detector Presidio (evita recargar el modelo spaCy)."""
    global _presidio_detector
    if _presidio_detector is None:
        _presidio_detector = PresidioPiiDetector()
    return _presidio_detector


_LOCAL_PATTERNS: List[dict] = [
    # Cédula uruguaya: X.XXX.XXX-X / XXXXXXX-X
    {
        "pii_type": "CI",
        "regex": re.compile(r"\b\d{1,2}\.\d{3}\.\d{3}-[\dA-Z]\b|\b\d{6,7}-[\dA-Z]\b"),
    },
    # Cédula paraguaya: 6–9 dígitos, con o sin puntos como separador de miles
    # (ej. 1.234.567, 12.345.678, 12345678). Sin dígito verificador.
    {
        "pii_type": "CI",
        "regex": re.compile(r"\b\d{1,3}(?:\.\d{3}){1,2}\b|\b\d{6,9}\b"),
    },
    # Teléfonos LATAM/internacionales en formato E.164 con agrupación variable:
    # +595 981 234 567 (3-3-3) / +598 99 123 456 (2-3-3) / +595-981-234-567,
    # admitiendo también el número sin separadores (+595981234567).
    {
        "pii_type": "PHONE_NUMBER",
        "regex": re.compile(r"\+\d{1,3}(?:[\s\-]?\d{2,4}){2,5}\b"),
    },
    # Correos electrónicos. El reconocedor NER a veces los clasifica como
    # PERSON/LOCATION o los omite, por lo que se detectan con patrón local.
    {
        "pii_type": "EMAIL_ADDRESS",
        "regex": re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
    },
]


def _analyze_local_formats(text: str) -> List[dict]:
    """Detecta PII con regex locales (cédula UY/PY, teléfono, email)."""
    detections: List[dict] = []
    for pattern in _LOCAL_PATTERNS:
        for match in pattern["regex"].finditer(text):
            detections.append(
                {"start": match.start(), "end": match.end(), "pii_type": pattern["pii_type"]}
            )
    return detections


def _normalize_with_offsets(text: str) -> tuple[str, List[int]]:
    """Normaliza `text` a minúsculas sin diacríticos y mapea cada índice al original.

    Devuelve `(texto_normalizado, index_map)` donde `index_map[i]` es el índice
    del carácter original que produjo el carácter normalizado `i`. Permite
    buscar de forma case/acento-insensible y recuperar los offsets originales.
    """
    normalized_chars: List[str] = []
    index_map: List[int] = []
    for index, char in enumerate(text):
        decomposed = unicodedata.normalize("NFKD", char)
        base = "".join(c for c in decomposed if not unicodedata.combining(c)).lower()
        for out_char in base:
            normalized_chars.append(out_char)
            index_map.append(index)
    return "".join(normalized_chars), index_map


def _analyze_self_pii(text: str, user_profile: Optional[dict]) -> List[dict]:
    """Detecta apariciones literales del email/nombre del propio usuario.

    Email con flag case-insensitive. El nombre completo se detecta de forma
    insensible a mayúsculas/tildes y respetando límites de palabra; solo se
    considera dato sensible si el perfil tiene al menos dos palabras (un nombre
    de pila suelto no se anonimiza). Se marca como `EMAIL_ADDRESS` o `PERSON`.
    """
    detections: List[dict] = []
    if not user_profile:
        return detections
    email = user_profile.get("email")
    full_name = user_profile.get("full_name")
    if email:
        for match in re.finditer(re.escape(email), text, flags=re.IGNORECASE):
            detections.append(
                {"start": match.start(), "end": match.end(), "pii_type": "EMAIL_ADDRESS"}
            )
    if full_name:
        normalized_name, _ = _normalize_with_offsets(full_name.strip())
        normalized_name = normalized_name.strip()
        # Un solo nombre (sin apellido) no se considera dato sensible.
        if len(normalized_name.split()) >= 2:
            normalized_text, index_map = _normalize_with_offsets(text)
            pattern = re.compile(
                r"(?<!\w)" + re.escape(normalized_name) + r"(?!\w)"
            )
            for match in pattern.finditer(normalized_text):
                start = index_map[match.start()]
                end = index_map[match.end() - 1] + 1
                detections.append({"start": start, "end": end, "pii_type": "PERSON"})
    return detections


def _merge_detections(detections: List[dict]) -> List[dict]:
    """Elimina spans solapados conservando el más largo (y el primero en empate)."""
    ordered = sorted(detections, key=lambda d: (d["start"], -(d["end"] - d["start"])))
    merged: List[dict] = []
    for detection in ordered:
        if merged and detection["start"] < merged[-1]["end"]:
            previous = merged[-1]
            if (detection["end"] - detection["start"]) > (previous["end"] - previous["start"]):
                merged[-1] = detection
            continue
        merged.append(detection)
    return merged


def _apply_tokens(text: str, detections: List[dict]) -> tuple[str, List[dict]]:
    """Reemplaza cada detección por un token `[PII_TIPO_N]` y devuelve mappings.

    Los tokens usan un índice secuencial global por posición de aparición
    (determinista para trazabilidad). Los reemplazos se aplican de atrás hacia
    adelante para no invalidar offsets aún no procesados.
    Retorna `(texto_anonimizado, mappings)` donde cada mapping tiene `token`,
    `pii_type` y `original_value`.
    """
    if not detections:
        return text, []
    ordered = sorted(detections, key=lambda d: d["start"])
    # Tokens secuenciales globales por posición de aparición (determinista para
    # trazabilidad): [PII_NUMERO_CEDULA_1], [PII_EMAIL_ADDRESS_2], ...
    index_by_span: Dict[tuple[int, int], int] = {}
    for sequence, detection in enumerate(ordered, start=1):
        index_by_span[(detection["start"], detection["end"])] = sequence

    # Mappings en orden posicional (misma posición que en el texto original).
    mappings: List[dict] = []
    for detection in ordered:
        start, end = detection["start"], detection["end"]
        pii_type = detection["pii_type"]
        token = f"[PII_{pii_type}_{index_by_span[(start, end)]}]"
        mappings.append(
            {"token": token, "pii_type": pii_type, "original_value": text[start:end]}
        )

    # Reemplazo de atrás hacia adelante para no invalidar offsets previos: las
    # sustituciones más a la derecha no desplazan los índices de las de la
    # izquierda.
    result = text
    for detection in reversed(ordered):
        start, end = detection["start"], detection["end"]
        token = f"[PII_{detection['pii_type']}_{index_by_span[(start, end)]}]"
        result = result[:start] + token + result[end:]
    return result, mappings


class PiiService:
    """Fachada de anonimización/desanonimización y persistencia de mappings PII."""

    def __init__(
        self,
        detector: Optional[PresidioPiiDetector] = None,
        repository: Optional[PiiRepository] = None,
        retention_days: Optional[int] = None,
    ) -> None:
        """Usa el detector singleton por defecto, repositorio PII y TTL configurado."""
        self.detector = detector or get_presidio_detector()
        self.repository = repository or PiiRepository()
        self.retention_days = (
            retention_days if retention_days is not None else settings.pii_mapping_retention_days
        )

    @property
    def available(self) -> bool:
        """True si el detector NER subyacente está cargado y disponible."""
        return bool(self.detector and self.detector.available)

    @property
    def detector_load_ms(self) -> float:
        """Tiempo (ms) que tardó cargar el modelo NER la primera vez."""
        return float(getattr(self.detector, "load_ms", 0.0) or 0.0)

    def anonymize(
        self,
        text: str,
        user_profile: Optional[dict] = None,
        language: Optional[str] = None,
    ) -> AnonymizeResult:
        """Anonimiza `text` combinando NER, self-PII y patrones locales.

        - Texto vacío retorna resultado vacío con `available` actual.
        - Ejecuta Presidio si está disponible; si lanza excepción marca
          `available=False` (fail-closed) y registra el error.
        - Fusiona detecciones (resolviendo solapamientos) y aplica tokens.
        - NO persiste mappings (eso lo hace `persist_mappings` por separado).

        Retorna `AnonymizeResult` con el texto tokenizado, mappings, conteo,
        disponibilidad del detector y error (si lo hubo).
        """
        if not text:
            return AnonymizeResult(text=text, available=self.available)

        available = self.available
        error: Optional[str] = None
        detections: List[dict] = []
        if available:
            try:
                detections = self.detector.analyze(text, language=language or settings.pii_language)
            except Exception as exc:  # noqa: BLE001
                # Fail-closed: detector caído en runtime => available=False para
                # que chat/voice no envíe la pregunta al proveedor externo.
                available = False
                error = f"{type(exc).__name__}: {exc}"
                logger.error("PII detection failed: %s", error)
        else:
            error = getattr(self.detector, "error", None) or "presidio detector unavailable"

        # Se combinan las tres fuentes aunque el NER no esté disponible: los
        # patrones locales y self-PII siguen detectando; `available=False`
        # fuerza igualmente el fail-closed en el flujo de chat.
        detections = _merge_detections(
            detections + _analyze_self_pii(text, user_profile) + _analyze_local_formats(text)
        )
        anonymized, mappings = _apply_tokens(text, detections)
        return AnonymizeResult(
            text=anonymized,
            mappings=mappings,
            detected_count=len(mappings),
            available=available,
            error=error,
        )

    @staticmethod
    def restore(text: str, mappings: List[dict]) -> str:
        """Restaura los tokens `[PII_TIPO_N]` con sus valores originales.

        Los tokens son únicos por tipo+orden, por lo que un reemplazo directo
        es determinista. Se procesan los más largos primero para evitar
        reemplazos parciales si un token fuera prefijo de otro.
        """
        if not text or not mappings:
            return text
        result = text
        for m in sorted(mappings, key=lambda m: len(m.get("token", "")), reverse=True):
            token = m.get("token")
            original = m.get("original_value")
            if token and original:
                result = result.replace(token, original)
        return result

    def persist_mappings(
        self,
        mappings: List[dict],
        audit_id: str,
        external_auth_id: str,
        institucion_id: Optional[int],
        expires_at: Optional[datetime] = None,
    ) -> List[dict]:
        """Persiste mappings PII en `pii_mappings` con expiración TTL.

        `expires_at` se toma explícito o se calcula como ahora + `retention_days`.
        Efecto secundario: insert en Supabase vía `PiiRepository`. Best-effort:
        si falla el insert loguea warning y retorna [] (no interrumpe el chat).
        Retorna las filas insertadas.
        """
        if not mappings:
            return []
        cutoff = expires_at or datetime.now(timezone.utc) + timedelta(days=self.retention_days)
        rows = [
            {
                "audit_id": audit_id,
                "external_auth_id": external_auth_id,
                "token": m["token"],
                "pii_type": m["pii_type"],
                "original_value": m["original_value"],
                "institucion_id": institucion_id,
                "expires_at": cutoff.isoformat(),
            }
            for m in mappings
        ]
        try:
            return self.repository.insert_mappings(rows)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "PII mappings persist failed external_auth_id=%s error=%s",
                external_auth_id,
                exc,
            )
            return []
