"""Verificación server-side de captcha Cloudflare Turnstile.

Responsabilidades:
- Cuando `CAPTCHA_ENABLED=true`, validar el token enviado por el frontend
  (`captcha_token`) contra el endpoint de Turnstile haciendo un POST de
  formulario con el secret configurado.

Invariantes / manejo de errores:
- Captcha deshabilitado (`enabled=False`): `verify` devuelve `True` sin llamada
  externa.
- Habilitado sin `CAPTCHA_SECRET_KEY`: se lanza `CaptchaConfigurationError`
  (la ruta responde 503, falla cerrado).
- Token vacío o rechazado por el proveedor: devuelve `False` (la ruta responde
  400).
- Falla de red/timeout o respuesta no JSON del proveedor: se lanza
  `CaptchaVerificationError` (no se aprueba el token).
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)


class CaptchaConfigurationError(RuntimeError):
    """El captcha está habilitado pero falta configuración del servidor."""


class CaptchaVerificationError(RuntimeError):
    """No se pudo completar la verificación contra el proveedor."""


class CaptchaService:
    """Verifica tokens de Cloudflare Turnstile en el servidor.

    Turnstile expone un endpoint compatible con un POST de formulario:

        secret=<secret_key>&response=<token>&remoteip=<ip opcional>

    La respuesta es JSON con `success: true|false`.
    """

    def __init__(
        self,
        *,
        enabled: Optional[bool] = None,
        secret_key: Optional[str] = None,
        verify_url: Optional[str] = None,
        timeout: Optional[float] = None,
        opener: Optional[Callable[..., object]] = None,
    ) -> None:
        # Todos los parámetros son opcionales: por defecto se toman de settings
        # (.env); se permiten overrides explícitos y un `opener` para pruebas.
        self.enabled = settings.captcha_enabled if enabled is None else enabled
        self.secret_key = secret_key if secret_key is not None else settings.captcha_secret_key
        self.verify_url = verify_url or settings.captcha_verify_url
        self.timeout = settings.captcha_timeout_seconds if timeout is None else timeout
        self._opener = opener or urllib.request.urlopen

    def verify(self, token: Optional[str], remote_ip: Optional[str] = None) -> bool:
        """Valida un token de Turnstile contra el proveedor.

        Parámetros:
            token: token generado por el widget en el cliente.
            remote_ip: IP del cliente, opcional, se envía como `remoteip`.

        Retorna:
            `True` si el captcha está deshabilitado o el proveedor lo aprueba;
            `False` si el token está vacío o el proveedor lo rechaza.

        Excepciones:
            `CaptchaConfigurationError` si está habilitado sin secret key.
            `CaptchaVerificationError` si falla la llamada HTTP o la respuesta no
            es JSON válido.
        """
        if not self.enabled:
            # Sin captcha activo no se bloquea el flujo público.
            return True

        if not (self.secret_key or "").strip():
            # Falla cerrado: no se puede verificar sin secret del servidor.
            raise CaptchaConfigurationError(
                "CAPTCHA_SECRET_KEY no está configurada y CAPTCHA_ENABLED=true"
            )

        limitado = (token or "").strip()
        if not limitado:
            # Token ausente/vacío se considera verificación fallida (no excepción).
            return False

        payload = {"secret": self.secret_key, "response": limitado}
        if remote_ip:
            payload["remoteip"] = remote_ip
        data = urllib.parse.urlencode(payload).encode("utf-8")
        request = urllib.request.Request(
            self.verify_url,
            data=data,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

        try:
            # Llamada HTTP síncrona al proveedor externo (Turnstile).
            with self._opener(request, timeout=self.timeout) as response:
                body = response.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.warning("No se pudo verificar el captcha contra %s: %s", self.verify_url, exc)
            raise CaptchaVerificationError("No se pudo verificar el captcha") from exc

        try:
            result = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            logger.warning("Respuesta inválida del proveedor de captcha: %s", exc)
            raise CaptchaVerificationError("Respuesta inválida del captcha") from exc

        if not result.get("success"):
            # Rechazo legítimo del proveedor (token inválido/expirado).
            logger.info(
                "Captcha rechazado: %s",
                ", ".join(result.get("error-codes") or []) or "sin detalle",
            )
            return False
        return True
