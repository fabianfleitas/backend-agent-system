"""Autenticación (JWT Supabase) y autorización por rol/institución.

Propósito:
- Validar el JWT Bearer emitido por Supabase Auth y construir ``AuthContext``
  con el ``external_auth_id`` (=``auth.users.id``/``sub``), datos de perfil,
  membresía institucional activa y flag de platform admin.
- Proveer dependencias FastAPI de autorización: institución admin (ADMIN/
  SECRETARIA), institución admin estricto (solo ADMIN) y platform admin.

Invariantes de seguridad:
- El único oráculo de identidad es el JWT de Supabase validado con el servicio
  Auth; no se confía en headers delegados (``X-External-Auth-Id``, etc., están
  obsoletos).
- ``app_users.role`` está deprecado y no decide acceso; la fuente autoritativa
  es ``institucion_miembros.tipo_miembro`` (ADMIN|SECRETARIA|ESTUDIANTE) y
  ``platform_admins.is_platform_admin``.
- Un usuario inactivo (``is_active=false``) recibe 401.
- Un platform admin SIN membresía institucional no puede usar ``/admin/*``
  (debe usar ``/platform/*``); devuelve 403.
- El aislamiento cross-tenant se complementa en los repositorios/rutas: un
  recurso de otra institución se responde 404, no 403.
- La creación on-demand de ``app_users`` usa role='STUDENT' solo por esquema.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Literal, Optional

from fastapi import Header, HTTPException, status, Depends

from app.core.config import settings
from app.repositories.institutions_repository import InstitutionsRepository
from app.repositories.users_repository import UsersRepository


# Roles institucionales válidos en institucion_miembros.tipo_miembro.
UserType = Literal["ADMIN", "SECRETARIA", "ESTUDIANTE"]


@dataclass(frozen=True)
class AuthContext:
    """Contexto de autenticación autoritativo derivado del JWT de Supabase.

    Attributes:
        external_auth_id: ``auth.users.id`` de Supabase (claim ``sub``).
        email: Email del usuario según Supabase Auth.
        full_name: Nombre tomado de ``user_metadata.full_name``/``name``.
        institucion_id: Institución de la membresía activa (None si no es miembro).
        tipo_miembro: Rol institucional (ADMIN/SECRETARIA/ESTUDIANTE).
        is_platform_admin: True si está en ``platform_admins`` activo.
        auth_provider: Proveedor de autenticación (siempre ``supabase``).
    """

    external_auth_id: str
    email: Optional[str] = None
    full_name: Optional[str] = None
    institucion_id: Optional[int] = None
    tipo_miembro: Optional[str] = None  # ESTUDIANTE / ADMIN / SECRETARIA
    is_platform_admin: bool = False
    auth_provider: str = "supabase"
    # Perfil persistido en `app_users` (cacheado junto a la resolución local)
    # para evitar una consulta extra en el pipeline de chat.
    profile_email: Optional[str] = None
    profile_full_name: Optional[str] = None


# Caché por proceso de la resolución local (app_users activo + membresía +
# platform_admin) por external_auth_id. Evita 3 consultas REST secuenciales a
# Supabase por request; el JWT se sigue validando contra Supabase Auth siempre.
# TTL configurable con `AUTH_CONTEXT_CACHE_TTL_SECONDS` (<=0 desactiva).
_auth_resolution_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_auth_cache_lock = threading.Lock()


def clear_auth_context_cache(external_auth_id: Optional[str] = None) -> None:
    """Limpia la caché de resolución de identidad (toda o de un usuario)."""
    with _auth_cache_lock:
        if external_auth_id is None:
            _auth_resolution_cache.clear()
        else:
            _auth_resolution_cache.pop(external_auth_id, None)


def _get_cached_resolution(external_auth_id: str) -> Optional[dict[str, Any]]:
    ttl = float(getattr(settings, "auth_context_cache_ttl_seconds", 0.0) or 0.0)
    if ttl <= 0:
        return None
    with _auth_cache_lock:
        entry = _auth_resolution_cache.get(external_auth_id)
        if entry is None:
            return None
        cached_at, value = entry
        if (time.time() - cached_at) > ttl:
            _auth_resolution_cache.pop(external_auth_id, None)
            return None
        return dict(value)


def _cache_resolution(external_auth_id: str, value: dict[str, Any]) -> None:
    ttl = float(getattr(settings, "auth_context_cache_ttl_seconds", 0.0) or 0.0)
    if ttl <= 0:
        return
    with _auth_cache_lock:
        _auth_resolution_cache[external_auth_id] = (time.time(), dict(value))


# Caché de clientes JWKS (PyJWKClient cachea las claves internamente).
_jwks_clients: dict[str, Any] = {}
_jwks_lock = threading.Lock()


def _get_jwks_client(url: str) -> Any:
    """Devuelve un `PyJWKClient` cacheado por URL (claves cacheadas con TTL)."""
    client = _jwks_clients.get(url)
    if client is not None:
        return client
    with _jwks_lock:
        client = _jwks_clients.get(url)
        if client is None:
            import jwt as pyjwt

            client = pyjwt.PyJWKClient(
                url,
                cache_keys=True,
                lifespan=float(settings.supabase_jwks_cache_ttl_seconds),
                timeout=float(settings.supabase_jwks_timeout_seconds),
            )
            _jwks_clients[url] = client
    return client


def clear_jwks_cache() -> None:
    """Limpia clientes JWKS cacheados (tests o rotación forzada)."""
    with _jwks_lock:
        _jwks_clients.clear()


def _should_use_local_jwt(token: str) -> bool:
    """Decide si el token debe verificarse localmente según algoritmo/config.

    - HS256 requiere `SUPABASE_JWT_SECRET`; si solo hay JWKS configurado, se usa
      el camino remoto de Supabase Auth.
    - Algoritmos asimétricos (RS256/ES256/...) requieren `SUPABASE_JWKS_URL`.
    - Token malformado: devuelve True para que el fallo local dé 401 uniforme.
    """
    secret = settings.supabase_jwt_secret
    jwks_url = settings.supabase_jwks_url
    if not secret and not jwks_url:
        return False
    try:
        import jwt as pyjwt

        alg = (pyjwt.get_unverified_header(token).get("alg") or "").upper()
    except Exception:
        # Token malformado: se deja al camino remoto para conservar su manejo de error.
        return False
    if alg.startswith("HS"):
        return bool(secret)
    return bool(jwks_url)


def _verify_remote_identity(token: str) -> tuple[str, Optional[str], Optional[str]]:
    """Valida el JWT contra Supabase Auth (`auth.get_user`) como fallback."""
    from app.core.supabase import get_supabase_client

    supabase_client = get_supabase_client()
    auth_response = supabase_client.auth.get_user(token)
    supabase_user = auth_response.user
    if not supabase_user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired JWT",
        )
    external_auth_id = supabase_user.id  # auth.users.id = sub del JWT
    email = supabase_user.email
    full_name = (supabase_user.user_metadata or {}).get("full_name") or (supabase_user.user_metadata or {}).get("name")
    return external_auth_id, email, full_name


def _verify_jwt_local(token: str) -> tuple[str, Optional[str], Optional[str]]:
    """Valida el JWT localmente (HS256 con secret o RS/ES vía JWKS).

    Returns:
        `(external_auth_id, email, full_name)` extraídos de los claims.
    Raises:
        Exception: cualquier error de firma/exp/audiencia/claims (el caller lo
        traduce a 401).
    """
    import jwt as pyjwt

    secret = settings.supabase_jwt_secret
    jwks_url = settings.supabase_jwks_url
    header = pyjwt.get_unverified_header(token)
    alg = header.get("alg") or ""
    audience = settings.supabase_jwt_audience or "authenticated"
    if alg == "HS256" and secret:
        key = secret
        algorithms = ["HS256"]
    elif jwks_url:
        jwk_client = _get_jwks_client(jwks_url)
        with _jwks_lock:
            signing_key = jwk_client.get_signing_key_from_jwt(token)
        key = signing_key.key
        algorithms = [alg]
    else:
        raise pyjwt.InvalidTokenError(
            "Local JWT verification requires SUPABASE_JWT_SECRET (HS256) or SUPABASE_JWKS_URL"
        )
    payload = pyjwt.decode(
        token,
        key,
        algorithms=algorithms,
        audience=audience,
        options={"require": ["exp", "sub"]},
    )
    external_auth_id = payload.get("sub")
    if not external_auth_id:
        raise pyjwt.InvalidTokenError("JWT missing sub")
    metadata = payload.get("user_metadata") or {}
    full_name = metadata.get("full_name") or metadata.get("name")
    return str(external_auth_id), payload.get("email"), full_name


def get_auth_context(
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> AuthContext:
    """Valida el JWT Bearer de Supabase y resuelve el contexto local del actor.

    Pasos:
    1. Exige header ``Authorization: Bearer <jwt>`` (401 si falta/mal formado).
    2. Verifica el JWT contra Supabase Auth (``auth.get_user``); cualquier error
       de verificación se traduce a 401 sin confiar en los claims localmente.
    3. Busca ``app_users`` por ``external_auth_id``; si no existe, lo crea
       mínimamente (con manejo de race) y si sigue fallando devuelve 503.
       Si el usuario existe y está inactivo, devuelve 401.
    4. Resuelve membresía activa y flag de platform admin vía
       ``InstitutionsRepository``.

    Nota: no exige pertenencia a una institución; eso lo define cada endpoint
    (``require_member``/``require_institution_admin``), permitiendo que ``/me``
    funcione sin membresía.

    Raises:
        HTTPException: 401 (header/JWT inválido, usuario inactivo) o
            503 (persistencia de usuario caída).

    Returns:
        ``AuthContext`` con identidad y permisos resueltos.
    """
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header (expected Bearer <jwt>)",
        )
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization format (expected Bearer <jwt>)",
        )
    token = parts[1]

    # Verificación de JWT: local (si hay secret/JWKS configurado y compatible con
    # el algoritmo del token) o vía Supabase Auth. Si falla la descarga de JWKS
    # (red) se cae al camino remoto; una firma/exp/aud inválida da 401.
    try:
        if _should_use_local_jwt(token):
            try:
                external_auth_id, email, full_name = _verify_jwt_local(token)
            except Exception as local_exc:
                if type(local_exc).__name__.startswith("PyJWKClient"):
                    import logging

                    logging.getLogger(__name__).warning(
                        "JWKS fetch failed; falling back to Supabase Auth: %s", local_exc
                    )
                    external_auth_id, email, full_name = _verify_remote_identity(token)
                else:
                    raise
        else:
            external_auth_id, email, full_name = _verify_remote_identity(token)
    except HTTPException:
        raise
    except Exception as exc:
        # Cualquier fallo de Supabase Auth se trata como credencial inválida.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"JWT verification failed: {exc}",
        )

    resolution = _get_cached_resolution(external_auth_id)
    if resolution is None:
        # Resolver usuario local y validar activo (no confiar en header)
        users_repo = UsersRepository()
        user_row = users_repo.get_user_by_external_auth_id(external_auth_id)
        if not user_row:
            # Creación mínima on-demand para usuario que nunca ha usado el backend
            # El rol no se deriva del JWT; se asigna luego por membresía institucional
            try:
                user_row = users_repo.create_user(
                    external_auth_id=external_auth_id,
                    email=email or f"{external_auth_id}@supabase.local",
                    role="STUDENT",  # deprecado; no determina acceso institucional
                    full_name=full_name,
                )
            except Exception:
                # Si falla la creación (race), intentar leer de nuevo
                user_row = users_repo.get_user_by_external_auth_id(external_auth_id)
                if not user_row:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="User persistence unavailable",
                    )
        elif user_row.get("is_active") is False:
            # Usuario desactivado explícitamente: no puede operar aunque el JWT sea válido.
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Inactive user",
            )

        # Resolver membresía institucional (fuente autoritativa para institución)
        institutions_repo = InstitutionsRepository()
        membership = institutions_repo.get_active_membership(external_auth_id)
        is_platform_admin = institutions_repo.is_platform_admin(external_auth_id)
        resolution = {
            "institucion_id": membership.get("institucion_id") if membership else None,
            "tipo_miembro": membership.get("tipo_miembro") if membership else None,
            "is_platform_admin": is_platform_admin,
            "profile_email": (user_row or {}).get("email"),
            "profile_full_name": (user_row or {}).get("full_name"),
        }
        _cache_resolution(external_auth_id, resolution)

    return AuthContext(
        external_auth_id=external_auth_id,
        email=email,
        full_name=full_name,
        institucion_id=resolution.get("institucion_id"),
        tipo_miembro=resolution.get("tipo_miembro"),
        is_platform_admin=bool(resolution.get("is_platform_admin")),
        auth_provider="supabase",
        profile_email=resolution.get("profile_email"),
        profile_full_name=resolution.get("profile_full_name"),
    )


def require_member(auth: AuthContext) -> AuthContext:
    """Exige que el actor tenga membresía institucional (o sea platform admin).

    Raises:
        HTTPException: 403 si no hay institución asociada.
    """
    if auth.is_platform_admin:
        # SUPERADMIN bypass para /platform/*; para /admin/* debe validar también
        return auth
    if not auth.institucion_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Institution membership required",
        )
    return auth


def require_institution_admin(auth: AuthContext) -> AuthContext:
    """Autoriza a miembros con rol ADMIN o SECRETARIA de una institución.

    Un platform admin sin membresía institucional NO puede acceder a
    ``/admin/*`` (solo ``/platform/*``); si además tiene membresía, se rige por
    su rol institucional.

    Raises:
        HTTPException: 403 si falta membresía o el rol no es ADMIN/SECRETARIA.
    """
    # Platform admin sin membresía institucional NO debe acceder a /admin/*
    # (solo /platform/*). Si tiene membresía, funciona normalmente.
    if not auth.institucion_id:
        if auth.is_platform_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Platform admin must have institution membership for /admin/*; use /platform/* instead",
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Institution membership required",
        )
    if auth.tipo_miembro not in ("ADMIN", "SECRETARIA"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required for institution",
        )
    return auth


def get_admin_auth(auth: AuthContext = Depends(get_auth_context)) -> AuthContext:
    """Dependencia FastAPI: acceso administrativo operativo (ADMIN|SECRETARIA)."""
    return require_institution_admin(auth)


def require_institution_admin_strict(auth: AuthContext) -> AuthContext:
    """Autoriza únicamente a un miembro institucional con rol ADMIN.

    SECRETARIA recibe 403 en operaciones reservadas al administrador
    (billing, configuración, usuarios y moderación de feedback). Un platform
    admin sin membresía institucional también queda bloqueado (debe usar
    /platform/*).
    """
    if not auth.institucion_id:
        if auth.is_platform_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Platform admin must have institution membership for /admin/*; use /platform/* instead",
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Institution membership required",
        )
    if auth.tipo_miembro != "ADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator access required for institution",
        )
    return auth


def get_smtp_admin_auth(auth: AuthContext = Depends(get_auth_context)) -> AuthContext:
    """Dependencia FastAPI: configuración SMTP y correo de prueba.

    Admite al platform admin (configura la configuración global, aunque no
    tenga membresía institucional) y al staff institucional ADMIN|SECRETARIA
    (configura la de su institución).
    """
    if auth.is_platform_admin:
        return auth
    return require_institution_admin(auth)


def get_institution_admin_only_auth(auth: AuthContext = Depends(get_auth_context)) -> AuthContext:
    """Dependencia FastAPI: exige ADMIN institucional estricto (sin SECRETARIA)."""
    return require_institution_admin_strict(auth)


def get_platform_admin_auth(auth: AuthContext = Depends(get_auth_context)) -> AuthContext:
    """Dependencia FastAPI: exige platform admin (``/api/platform/*``)."""
    return require_platform_admin(auth)


def require_platform_admin(auth: AuthContext) -> AuthContext:
    """Verifica ``is_platform_admin``; devuelve 403 si el actor no lo es.

    No existe bypass por ``app_users.role`` ni por membresía institucional.
    """
    if not auth.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Platform admin access required",
        )
    return auth
