"""Router agregador principal montado bajo ``settings.api_prefix`` (``/api``).

Centraliza el registro de los sub-routers por dominio con sus prefijos y tags
OpenAPI. Los guards de autenticación/rol y el aislamiento por institución viven
en cada router de dominio y se resuelven en sus dependencias, no aquí.

Mapa de montaje:
- ``/api/public``      → endpoints públicos (solicitudes de acceso, sin auth)
- ``/api/chat``        → texto, voz, regenerate, feedback, audio
- ``/api/conversations`` → historial del estudiante
- ``/api/admin``       → admin institucional, categorías, notificaciones, plantillas
- ``/api/billing``     → webhook Stripe
- ``/api/platform``    → administración global (platform admin)
"""
from fastapi import APIRouter

from app.api.admin.routes import router as admin_router
from app.api.admin.categories_routes import router as categories_router
from app.api.admin.notifications_routes import router as notifications_router
from app.api.admin.email_templates_routes import router as email_templates_router
from app.api.admin.institution_routes import router as institution_router
from app.api.billing.routes import router as billing_router
from app.api.platform.routes import router as platform_router
from app.api.public.routes import router as public_router
from app.api.chat.routes import router as chat_router
from app.api.conversations.routes import router as conversations_router


router = APIRouter()
router.include_router(public_router, prefix="/public", tags=["public"])
router.include_router(chat_router, prefix="/chat", tags=["chat"])
router.include_router(conversations_router, prefix="/conversations", tags=["conversations"])
router.include_router(admin_router, prefix="/admin", tags=["admin"])
# Categorías/notificaciones/plantillas comparten el prefijo /admin con su propio tag.
router.include_router(categories_router, prefix="/admin", tags=["categories"])
router.include_router(notifications_router, prefix="/admin", tags=["notifications"])
router.include_router(email_templates_router, prefix="/admin", tags=["email_templates"])
router.include_router(institution_router, prefix="/admin", tags=["institution"])
router.include_router(billing_router, prefix="/billing", tags=["billing"])
router.include_router(platform_router, prefix="/platform", tags=["platform"])
