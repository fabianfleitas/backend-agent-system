"""Configuración y cliente singleton de Stripe (billing).

Propósito:
- Exponer ``get_stripe_runtime_config()`` con las credenciales/versión API
  tomadas de ``settings`` y ``get_stripe_client()`` que configura el módulo
  global ``stripe`` y lo retorna.
- ``is_stripe_configured()`` permite a rutas/servicios degradar si no hay
  ``STRIPE_SECRET_KEY``.

Invariantes:
- El cliente es singleton por proceso vía ``lru_cache``; se configura una sola
  vez ``stripe.api_key``, ``stripe.api_version`` y opcionalmente
  ``stripe.account`` (cuenta conectada).
- La secret key/webhook secret solo viven en backend; nunca se exponen.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Optional

from app.core.config import settings


@dataclass(frozen=True)
class StripeRuntimeConfig:
    """Credenciales y ajustes efectivos de Stripe (inmutable)."""

    secret_key: str
    webhook_secret: Optional[str] = None
    api_version: str = "2024-06-20"
    account_id: Optional[str] = None


def get_stripe_runtime_config() -> Optional[StripeRuntimeConfig]:
    """Retorna la configuración de Stripe o ``None`` si falta la secret key."""
    if not settings.stripe_secret_key:
        return None
    return StripeRuntimeConfig(
        secret_key=settings.stripe_secret_key,
        webhook_secret=settings.stripe_webhook_secret,
        api_version=settings.stripe_api_version,
        account_id=settings.stripe_account_id,
    )


@lru_cache
def get_stripe_client() -> Any:
    """Devuelve el módulo ``stripe`` configurado globalmente.

    Raises:
        RuntimeError: si Stripe no está configurado o falta el paquete
            ``stripe`` instalado.

    Returns:
        Módulo ``stripe`` listo para llamar a la API (con api_key/version/account
        ya fijados).
    """
    runtime = get_stripe_runtime_config()
    if runtime is None:
        raise RuntimeError("Stripe is not configured. Set STRIPE_SECRET_KEY.")

    try:
        import stripe
    except ImportError as exc:
        raise RuntimeError("The 'stripe' package is not installed. Run `pip install -r requirements.txt`.") from exc

    stripe.api_key = runtime.secret_key
    stripe.api_version = runtime.api_version
    if runtime.account_id:
        stripe.account = runtime.account_id
    return stripe


def is_stripe_configured() -> bool:
    """True si hay ``STRIPE_SECRET_KEY`` configurada (no valida contra la API)."""
    return get_stripe_runtime_config() is not None
