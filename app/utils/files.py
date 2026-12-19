"""Helpers de sistema de archivos para creación de directorios y escritura.

Propósito:
- ``ensure_dir`` crea directorios (incluidos padres) de forma idempotente.
- ``write_bytes`` garantiza el directorio padre antes de escribir bytes.

Reglas del proyecto:
- Para escritura de archivos locales preferir estos helpers; los paths de
  storage se validan/generan en ``storage_repository`` (``uuid4().hex``), no
  aquí. En producción los archivos viven en Supabase Storage y ``storage/`` es
  respaldo local de desarrollo.
"""
from __future__ import annotations

import os
from pathlib import Path


def ensure_dir(path: str) -> None:
    """Crea ``path`` y sus padres si no existen (``exist_ok=True``)."""
    Path(path).mkdir(parents=True, exist_ok=True)


def write_bytes(path: str, data: bytes) -> None:
    """Escribe ``data`` en ``path`` en modo binario, creando el directorio padre.

    Sobrescribe el archivo si ya existe. Propaga ``OSError`` si la escritura
    falla.
    """
    parent = os.path.dirname(path)
    if parent:
        ensure_dir(parent)
    with open(path, "wb") as f:
        f.write(data)
