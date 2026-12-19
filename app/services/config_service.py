"""Resolución de parámetros de configuración operativa con precedencia.

Responsabilidades:
- Resolver claves de configuración (`config_parametros`) por institución con la
  precedencia: valor institucional > valor global > `.env`/settings > default.
- Cachear valores en memoria con TTL (60 s) para evitar golpear Supabase en cada
  request, e invalidar entradas selectivamente al actualizar.
- Ofrecer helpers tipados (`get_str`, `get_float`, `get_int`, `get_bool`) y
  escritura (`set`) con invalidación de caché.

Invariantes:
- `institucion_id` identifica el scope de búsqueda; `None` corresponde a la
  configuración global. El repositorio aplica la precedencia
  institucional > global.
- Un error de base de datos en la lectura no debe romper el flujo: se hace
  fallback a `.env`/default (degradación graceful).
- La caché es por proceso y por clave `(institucion_id, clave)`; `set()` debe
  invalidar la entrada correspondiente para que el cambio se refleje de inmediato.
"""
from __future__ import annotations

import threading
import time
from typing import Optional, Any

from app.core.config import settings
from app.repositories.config_repository import ConfigParametersRepository


class ConfigService:
    """Resolucion de parametros con fallback .env → DB global → DB institucional."""

    # Caché compartida por proceso para instancias sin repo inyectado (producción):
    # cada request crea un `ConfigService()`, así que la caché debe vivir en la
    # clase para evitar reconsultar Supabase en cada clave. En tests con repo
    # inyectado se usa una caché privada por instancia (aislamiento entre tests).
    _shared_cache: dict[tuple[Optional[int], str], tuple[Any, float]] = {}
    # Scopes ya cargados en bloque desde DB: institucion_id -> timestamp.
    _shared_loaded_scopes: dict[Optional[int], float] = {}
    _shared_lock = threading.Lock()

    def __init__(self, repo: Optional[ConfigParametersRepository] = None) -> None:
        self.repo = repo  # lazy init below
        if repo is None:
            # Caché en memoria compartida: (institucion_id, clave) -> (valor, timestamp).
            self._cache = ConfigService._shared_cache
            self._loaded_scopes = ConfigService._shared_loaded_scopes
            self._lock = ConfigService._shared_lock
        else:
            self._cache = {}
            self._loaded_scopes = {}
            self._lock = threading.Lock()
        self._ttl_seconds = float(getattr(settings, "config_cache_ttl_seconds", 300.0) or 300.0)

    @classmethod
    def clear_shared_cache(cls) -> None:
        """Limpia la caché compartida (útil en tests o tras cambios masivos)."""
        with cls._shared_lock:
            cls._shared_cache.clear()
            cls._shared_loaded_scopes.clear()

    def _get_repo(self) -> ConfigParametersRepository:
        """Crea el repositorio de forma perezosa para no conectar Supabase al instanciar."""
        if self.repo is None:
            self.repo = ConfigParametersRepository()
        return self.repo

    def _cache_key(self, institucion_id: Optional[int], clave: str) -> tuple[Optional[int], str]:
        """Arma la clave de caché combinando el scope institucional y la clave."""
        return (institucion_id, clave)

    def _get_cached(self, institucion_id: Optional[int], clave: str) -> Optional[Any]:
        """Devuelve el valor cacheado vigente, o `None` si no existe o expiró."""
        key = self._cache_key(institucion_id, clave)
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            value, ts = entry
            if (time.time() - ts) > self._ttl_seconds:
                # Entrada vencida: se elimina para liberar memoria y forzar relectura.
                self._cache.pop(key, None)
                return None
            return value

    def _set_cached(self, institucion_id: Optional[int], clave: str, valor: Any) -> None:
        """Guarda un valor en caché con su marca de tiempo."""
        with self._lock:
            self._cache[self._cache_key(institucion_id, clave)] = (valor, time.time())

    def invalidate(self, clave: Optional[str] = None, institucion_id: Optional[int] = None) -> None:
        """Invalida entradas de caché por clave y/o institución.

        Sin argumentos limpia toda la caché; con `clave` solo las de esa clave;
        con `institucion_id` solo las de ese scope (o global con None).
        """
        with self._lock:
            keys_to_remove = [
                k for k in self._cache
                if (clave is None or k[1] == clave) and (institucion_id is None or k[0] == institucion_id)
            ]
            for k in keys_to_remove:
                self._cache.pop(k, None)
            # Fuerza recarga en bloque del/los scopes afectados en la próxima lectura.
            if institucion_id is None:
                self._loaded_scopes.clear()
            else:
                self._loaded_scopes.pop(institucion_id, None)

    def _ensure_scope_loaded(self, institucion_id: Optional[int]) -> bool:
        """Carga en una sola query todos los parámetros del scope si expiró.

        Retorna True si el repositorio soporta carga en bloque (`list_effective`)
        y la carga se realizó/está vigente; False si debe usarse `get_param`.
        """
        now = time.time()
        with self._lock:
            loaded_at = self._loaded_scopes.get(institucion_id)
            if loaded_at is not None and (now - loaded_at) <= self._ttl_seconds:
                return True
        repo = self._get_repo()
        bulk = getattr(repo, "list_effective", None)
        if bulk is None:
            return False
        try:
            rows = bulk(institucion_id)
        except Exception:
            # Degradación graceful: se intentará la lectura por clave.
            return False
        now = time.time()
        with self._lock:
            for row in rows or []:
                key = row.get("clave")
                if key:
                    self._cache[(institucion_id, str(key))] = (row.get("valor"), now)
            self._loaded_scopes[institucion_id] = now
        return True

    def _resolve(self, clave: str, institucion_id: Optional[int], default: str) -> str:
        """Resuelve el valor crudo de una clave aplicando precedencia y caché.

        Orden: caché → carga en bloque del scope (1 query) → `.env` (`settings`)
        → `default`. Si la lectura de DB falla se ignora y se sigue al fallback,
        preservando la disponibilidad del servicio.
        """
        cached = self._get_cached(institucion_id, clave)
        if cached is not None:
            return str(cached)
        if not self._ensure_scope_loaded(institucion_id):
            try:
                row = self._get_repo().get_param(clave, institucion_id)
            except Exception:
                # Degradación graceful: sin DB se usa .env/default.
                row = None
            if row is not None:
                value = row.get("valor")
                self._set_cached(institucion_id, clave, value)
                return str(value)
        else:
            # La carga en bloque pudo populate esta clave.
            cached = self._get_cached(institucion_id, clave)
            if cached is not None:
                return str(cached)
        # Fallback a .env (settings)
        env_value = getattr(settings, clave, None)
        if env_value is not None:
            # Cache fallback tambien para evitar repetida DB query
            self._set_cached(institucion_id, clave, env_value)
            return str(env_value)
        return str(default)

    def get_str(self, clave: str, institucion_id: Optional[int] = None, default: str = "") -> str:
        """Devuelve el parámetro como cadena, usando `default` si no se resuelve."""
        return self._resolve(clave, institucion_id, default)

    def get_float(self, clave: str, institucion_id: Optional[int] = None, default: float = 0.0) -> float:
        """Devuelve el parámetro como float; ante valor inválido retorna `default`."""
        try:
            raw = self._resolve(clave, institucion_id, str(default))
            return float(raw)
        except Exception:
            # Parseo defensivo: configuración corrupta no debe romper el flujo.
            return float(default)

    def get_int(self, clave: str, institucion_id: Optional[int] = None, default: int = 0) -> int:
        """Devuelve el parámetro como int (vía float para tolerar '10.0')."""
        try:
            raw = self._resolve(clave, institucion_id, str(default))
            return int(float(raw))
        except Exception:
            return int(default)

    def get_bool(self, clave: str, institucion_id: Optional[int] = None, default: bool = False) -> bool:
        """Devuelve el parámetro como bool aceptando `true/1/yes/t/y` (case-insensitive)."""
        try:
            raw = self._resolve(clave, institucion_id, str(default)).lower()
            return raw in ("true", "1", "yes", "t", "y")
        except Exception:
            return bool(default)

    def set(self, clave: str, valor: Any, tipo: str = "string", institucion_id: Optional[int] = None, descripcion: Optional[str] = None) -> dict:
        """Persiste un parámetro en DB y invalida la caché de esa clave/scope.

        Parámetros:
            clave: nombre del parámetro.
            valor: valor a guardar (se serializa a `str`).
            tipo: tipo lógico (`string`, `int`, `float`, `bool`, etc.).
            institucion_id: scope; `None` = global.
            descripcion: descripción opcional.

        Retorna:
            La fila resultante del repositorio. Efecto secundario: escritura DB y
            limpieza de caché para que la siguiente lectura devuelva el nuevo valor.
        """
        result = self._get_repo().set_param(clave, str(valor), tipo, institucion_id, descripcion)
        self.invalidate(clave, institucion_id)
        return result
