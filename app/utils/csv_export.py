"""Utilidades de exportación CSV para audit/metrics/comprobantes.

Propósito:
- Serializar filas a CSV (``to_csv``), construir la ``Response`` de descarga
  (``csv_response``) y generar el CSV específico de métricas institucionales/
  globales (``metrics_to_csv``).

Notas:
- ``to_csv`` convierte valores a ``str`` y trata ``None``/vacíos como ``""``.
- ``csv_response`` responde ``text/csv; charset=utf-8`` con
  ``Content-Disposition: attachment`` para forzar descarga en el navegador.
- ``metrics_to_csv`` omite del bloque de agregados las estructuras anidadas
  (series, tokens_by_model, top_documents, documents_by_category) porque se
  escriben luego como secciones propias.
"""
from __future__ import annotations

import csv
import io

from fastapi import Response


def to_csv(rows: list[dict], columns: list[str]) -> str:
    """Serializa ``rows`` a CSV usando ``columns`` como encabezado y orden.

    Args:
        rows: Lista de diccionarios (cada uno una fila).
        columns: Nombres de columna a incluir (también cabecera).

    Returns:
        Contenido CSV como string (line endings según ``csv.writer``).
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    for r in rows:
        # Valores ausentes/None/falsy se exportan como cadena vacía.
        writer.writerow([str(r.get(c) or "") for c in columns])
    return buf.getvalue()


def csv_response(content: str, filename: str) -> Response:
    """Envuelve contenido CSV en una respuesta HTTP de descarga."""
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def metrics_to_csv(m) -> str:
    """Genera CSV multi-sección a partir del modelo de métricas (``m``).

    Secciones: agregados planos, tokens por modelo, top documentos,
    distribución por categoría y serie temporal. Espera un objeto con
    ``model_dump()`` y atributos ``tokens_by_model``, ``top_documents``,
    ``documents_by_category`` y ``series``.

    Returns:
        Contenido CSV completo como string.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["AGREGADOS", ""])
    # Los campos estructurados se excluyen aquí porque van en secciones propias.
    for k, v in m.model_dump().items():
        if k in ("series", "tokens_by_model", "top_documents", "documents_by_category"):
            continue
        writer.writerow([k, v])
    writer.writerow([])
    writer.writerow(["TOKENS POR MODELO", "input", "output"])
    for modelo, t in (m.tokens_by_model or {}).items():
        writer.writerow([modelo, t.get("input"), t.get("output")])
    writer.writerow([])
    writer.writerow(["TOP DOCUMENTOS", "documento_id", "titulo", "consultas"])
    for d in m.top_documents:
        writer.writerow(["", d.documento_id, d.titulo, d.consultas])
    writer.writerow([])
    writer.writerow(["DISTRIBUCION POR CATEGORIA", "categoria_id", "nombre", "consultas"])
    for c in m.documents_by_category:
        writer.writerow(["", c.categoria_id, c.nombre, c.consultas])
    writer.writerow([])
    writer.writerow(["SERIE", "fecha", "conversaciones", "tokens_input", "tokens_output", "llm", "guard", "llm_failed"])
    for s in m.series:
        writer.writerow(["", s.fecha, s.conversaciones, s.tokens_input, s.tokens_output, s.llm, s.guard, s.llm_failed])
    return buf.getvalue()
