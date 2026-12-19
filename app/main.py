"""Factory de la aplicación FastAPI del asistente académico institucional.

Responsabilidades:
- Construir la instancia FastAPI mediante ``create_app()`` (entrypoint oficial;
  no debe reemplazarse por una instancia plana de ``FastAPI()``).
- Registrar CORS, rate limiting in-memory, middleware de contexto de auditoría
  (IP/user-agent) y el router principal bajo ``settings.api_prefix`` (``/api``).
- Exponer las rutas globales ``/health``, ``/ready``, ``GET/PUT /me``.
- Personalizar el esquema OpenAPI con seguridad Bearer (JWT de Supabase) global.

Invariantes que no deben romperse:
- ``/ready`` devuelve ``not_ready`` si Supabase no está configurado; nunca debe
  asumirse ready sin verificar persistencia.
- Los errores 500 nunca exponen detalles internos.
- La persistencia de usuarios en ``/me`` puede devolver 503 si Supabase falla.
- El rate limiter es por proceso (token bucket en memoria); no es un límite
  global distribuido entre múltiples workers.
- ``/health`` y ``/ready`` y el webhook de Stripe quedan exentos del rate limit.
"""
from __future__ import annotations

import logging
import os

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.router import router as api_router
from app.core.audit_context import AuditContextMiddleware
from app.core.config import settings
from app.core.logging import configure_logging
from app.core.security import AuthContext, get_auth_context
from app.schemas.common import UserOut, UserUpdateIn
from app.schemas.system import ReadyOut
from app.services.system_service import SystemService
from app.services.users_service import UsersService
from app.utils.files import ensure_dir
from app.core.rate_limit import RateLimiter, RateLimitMiddleware, RateLimitRule

logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    """Crea y configura la aplicación FastAPI completa.

    Configura logging, CORS, rate limiting, middleware de contexto de auditoría,
    incluye el router ``/api`` y registra rutas globales y handlers.

    Returns:
        Instancia FastAPI lista para servir con uvicorn (``app.main:app``).
    """
    configure_logging()

    app = FastAPI(
        title=settings.app_name,
        openapi_url="/openapi.json",
        docs_url="/docs",
    )

    def _custom_openapi() -> dict:
        """Genera (y cachea) el esquema OpenAPI con metadatos y security scheme.

        El esquema global fija ``security: [{"bearerAuth": []}]`` para todas las
        rutas; las rutas públicas lo sobrescriben con ``security: []``. El
        resultado se guarda en ``app.openapi_schema`` para no recalcularlo.
        """
        from fastapi.openapi.utils import get_openapi
        if app.openapi_schema:
            return app.openapi_schema
        openapi_schema = get_openapi(
            title=settings.app_name + " — Backend Multiinstitución",
            version="1.0.0",
            description=(
                "API institucional con RAG, voz, historial, auditoría y billing de lectura. "
                "Aislamiento por institución. Auth: JWT Supabase. "
                "Errores comunes: 401 (JWT faltante/inválido), 403 (permiso institucional), 404 (recurso no encontrado o cross-tenant), "
                "409 (conflicto / membresía duplicada), 422 (validación de entrada), 500 (error interno). "
                "Paginación: limit/offset; filtros por institución, documento, modelo, categoría, período."
            ),
            routes=app.routes,
            # Security scheme for Supabase JWT Bearer
            openapi_version="3.1.0",
        )
        openapi_schema["info"]["contact"] = {"name": "Soporte institucional", "url": "https://example.org"}
        openapi_schema["servers"] = [{"url": "/api", "description": "API local"}]
        openapi_schema["tags"] = [
            {"name": "global", "description": "Health, ready, me"},
            {"name": "public", "description": "Endpoints públicos sin autenticación (solicitudes de acceso)"},
            {"name": "chat", "description": "Texto, voz, feedback"},
            {"name": "conversations", "description": "Historial e interacciones"},
            {"name": "admin", "description": "Administración institucional (docs, audit, metrics, config, billing)"},
            {"name": "categories", "description": "Categorías institucionales"},
            {"name": "platform", "description": "Administración global / platform admin (instituciones, usuarios globales, metrics, audit, billing)"},
        ]
        # Security scheme (Supabase JWT Bearer)
        if "components" not in openapi_schema:
            openapi_schema["components"] = {}
        openapi_schema["components"]["securitySchemes"] = {
            "bearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT (Supabase Auth)",
            }
        }
        # Seguridad global por defecto: toda ruta exige Bearer salvo override explícito.
        openapi_schema["security"] = [{"bearerAuth": []}]
        app.openapi_schema = openapi_schema
        return openapi_schema

    app.openapi = _custom_openapi

    def _split(value: str) -> list[str]:
        """Parsea una lista separada por comas, descartando elementos vacíos."""
        return [v.strip() for v in value.split(",") if v.strip()]

    allow_origins = ["*"] if settings.cors_allow_origins == "*" else _split(settings.cors_allow_origins)
    allow_methods = ["*"] if settings.cors_allow_methods == "*" else _split(settings.cors_allow_methods)
    allow_headers = ["*"] if settings.cors_allow_headers == "*" else _split(settings.cors_allow_headers)
    # El navegador rechaza credentials con wildcard en Access-Control-Allow-Origin;
    # si se permite cualquier origen, forzamos credentials=False por seguridad.
    if allow_origins == ["*"]:
        allow_credentials = False
    else:
        allow_credentials = settings.cors_allow_credentials

    app.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins,
        allow_methods=allow_methods,
        allow_headers=allow_headers,
        allow_credentials=allow_credentials,
        # Permite que el navegador lea el desglose de latencias por etapa
        # (`Server-Timing`) de /api/chat/voice en DevTools > Network.
        expose_headers=["Server-Timing"],
    )

    # Rate limiting middleware (in-memory token bucket; per-process)
    limiter = RateLimiter()
    rules = []
    # Formato de RATE_LIMIT_RULES: "prefijo:limite:ventana_segundos,prefijo:..."
    # Las entradas mal formadas se ignoran silenciosamente para no tumbar el arranque.
    for part in (settings.rate_limit_rules or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            prefix, limit, window = part.split(":")
            rules.append(RateLimitRule(prefix=prefix, limit=int(limit), window_seconds=int(window)))
        except Exception:
            pass
    app.add_middleware(
        RateLimitMiddleware,
        limiter=limiter,
        rules=rules,
    )

    # Contexto de auditoría (IP / user-agent) para acciones de gestión
    app.add_middleware(AuditContextMiddleware)

    # Monta todas las rutas de negocio bajo el prefijo configurable (default /api).
    app.include_router(api_router, prefix=settings.api_prefix)

    @app.exception_handler(Exception)
    async def _internal_error_handler(request, exc: Exception):
        """Captura excepciones no controladas y responde 500 genérico."""
        # No exponer detalles internos; los 500 devuelven un JSON limpio.
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Internal server error"},
        )

    @app.get("/health")
    def health() -> dict:
        """Liveness probe: responde ok sin consultar dependencias externas."""
        return {"status": "ok"}

    @app.get("/ready", response_model=ReadyOut)
    def ready() -> ReadyOut:
        """Readiness probe: verifica Supabase, storage y servicios críticos.

        Si Supabase no está configurado devuelve ``not_ready`` con el detalle
        de cada servicio (sin intentar conexiones). Si está configurado delega
        en ``SystemService.get_readiness()``.
        """
        if not settings.supabase_configured:
            storage_ok = os.path.isdir(settings.storage_root)
            return ReadyOut(
                status="not_ready",
                services={
                    "database": False,
                    "openai": bool(settings.openai_api_key),
                    "vector_store": False,
                    "storage": storage_ok,
                },
            )
        return SystemService().get_readiness()

    @app.get("/me", response_model=UserOut)
    def me(auth: AuthContext = Depends(get_auth_context)) -> UserOut:
        """Devuelve el usuario local vinculado al JWT de Supabase.

        ``get_auth_context`` valida JWT, usuario activo y membresía. Si la
        persistencia en Supabase falla se responde 503.
        """
        try:
            return UsersService().get_or_create_current_user(auth)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Supabase user persistence is not available",
            ) from exc

    @app.put("/me", response_model=UserOut)
    def update_me(
        payload: UserUpdateIn,
        auth: AuthContext = Depends(get_auth_context),
    ) -> UserOut:
        """Actualiza el perfil del usuario autenticado y registra auditoría.

        Persiste ``full_name`` vía ``UsersService`` y audita la acción
        ``USER_PROFILE_UPDATE`` (acción de gestión, sin conversación/mensaje).
        503 si Supabase no está disponible.
        """
        try:
            user = UsersService().update_current_user(auth, full_name=payload.full_name)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Supabase user persistence is not available",
            ) from exc
        # Import diferido para evitar ciclos de importación en el arranque.
        from app.services.audit_service import record_action

        record_action(
            "USER_PROFILE_UPDATE",
            auth,
            entidad="usuario",
            entidad_id=auth.external_auth_id,
            despues={"full_name": payload.full_name},
            detalle="PUT /me",
        )
        return user

    @app.on_event("startup")
    def _startup() -> None:
        """Crea los directorios locales de respaldo de storage al iniciar."""
        ensure_dir(settings.storage_root)
        ensure_dir(settings.storage_audio_dir)
        ensure_dir(settings.storage_documents_dir)
        # Precarga perezosa del detector PII (spaCy/Presidio): mueve ~0.5 s de la
        # primera consulta al arranque. Un fallo no impide levantar la app.
        if settings.pii_warmup_on_startup:
            try:
                from app.services.pii_service import get_presidio_detector

                detector = get_presidio_detector()
                logger.info(
                    "pii_detector_warmup available=%s load_ms=%.1f",
                    detector.available,
                    detector.load_ms,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("pii_detector_warmup_failed error=%s", exc)

    return app


# Instancia ASGI consumida por uvicorn (``app.main:app``).
app = create_app()
