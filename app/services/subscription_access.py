"""Vigencia de la suscripción institucional para el bloqueo del panel admin.

El `admin-dashboard` usa `suscripcion_estado`/`suscripcion_vigente` de `GET /me`
para mostrar la pantalla de renovación cuando la institución tiene la
suscripción vencida. El módulo del estudiante no consulta esta vigencia: los
alumnos siguen usando el asistente aunque la suscripción esté vencida.

Regla: una suscripción está vigente si su estado es `ACTIVE` o `TRIAL` y su
`fecha_vencimiento` (si existe) es posterior al momento actual.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional, Tuple

ACTIVE_SUBSCRIPTION_STATES = frozenset({"ACTIVE", "TRIAL"})


def is_subscription_current(
    estado: Optional[str],
    fecha_vencimiento,
    now: Optional[datetime] = None,
) -> bool:
    """Indica si una suscripción con `estado` y `fecha_vencimiento` está vigente.

    - `estado` fuera de `ACTIVE`/`TRIAL` (EXPIRED, CANCELLED, SUSPENDED,
      PENDING_PAYMENT o ausente) no está vigente.
    - `fecha_vencimiento` nula se considera sin vencimiento (vigente si el estado
      es activo); una fecha inválida se trata como no vigente.
    """
    if not estado or str(estado).upper() not in ACTIVE_SUBSCRIPTION_STATES:
        return False
    if not fecha_vencimiento:
        return True
    try:
        if isinstance(fecha_vencimiento, datetime):
            expires = fecha_vencimiento
        else:
            expires = datetime.fromisoformat(str(fecha_vencimiento).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return expires > now


def get_institution_subscription_access(institucion_id: int) -> Tuple[Optional[str], bool]:
    """Devuelve `(estado, vigente)` de la suscripción más reciente de la institución.

    Sin suscripción registrada devuelve `(None, False)`. La consulta usa el mismo
    criterio de "más reciente" que `BillingService.get_subscription`.
    """
    from app.repositories.billing_repository import BillingRepository

    subscription = BillingRepository().get_subscription_by_institution(institucion_id)
    if not subscription:
        return None, False
    estado = subscription.get("estado")
    return estado, is_subscription_current(estado, subscription.get("fecha_vencimiento"))
