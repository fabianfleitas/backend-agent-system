"""Schemas del formulario público de solicitud de acceso.

Se usan en `POST /api/public/solicitudes-acceso`, el único endpoint de negocio sin
autenticación, que persiste solicitudes en `solicitudes_acceso`.
"""
from __future__ import annotations

import re
from typing import Optional

from pydantic import BaseModel, Field, field_validator

# Validación local de correo: evita depender de `email-validator`.
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")

PERFILES_SOLICITADOS = ("ADMINISTRACION", "SECRETARIA", "ESTUDIANTE", "A_CONFIRMAR")


class SolicitudAccesoIn(BaseModel):
    """Payload público de solicitud de acceso.

    Valida obligatoriedad, longitudes, formato de email, perfil permitido,
    consentimiento de datos y honeypot anti-bots.
    """

    institucion_nombre: str = Field(min_length=2, max_length=160)
    persona_contacto: str = Field(min_length=2, max_length=120)
    email: str = Field(max_length=200)
    telefono: Optional[str] = Field(default=None, max_length=40)
    cantidad_usuarios_estimada: Optional[int] = Field(default=None, ge=1, le=1_000_000)
    perfil_solicitado: Optional[str] = Field(default=None, max_length=30)
    mensaje: Optional[str] = Field(default=None, max_length=2000)
    # Consentimiento de tratamiento de datos: debe ser True.
    consentimiento: bool
    # Token de captcha (Turnstile). Obligatorio solo si el backend lo exige.
    captcha_token: Optional[str] = Field(default=None, max_length=4096)
    # Campo trampa: debe llegar vacío. Los bots suelen completarlo.
    empresa: Optional[str] = Field(default="", max_length=200)

    @field_validator("institucion_nombre", "persona_contacto", "email")
    @classmethod
    def _requerido_sin_espacios(cls, valor: str) -> str:
        """Recorta espacios y rechaza campos obligatorios vacíos."""
        limpio = (valor or "").strip()
        if not limpio:
            raise ValueError("Campo obligatorio")
        return limpio

    @field_validator("telefono", "perfil_solicitado", "mensaje", "empresa", "captcha_token")
    @classmethod
    def _opcional_sin_espacios(cls, valor: Optional[str]) -> Optional[str]:
        """Recorta espacios en campos opcionales y convierte vacío en None."""
        if valor is None:
            return None
        limpio = valor.strip()
        return limpio or None

    @field_validator("email")
    @classmethod
    def _email_valido(cls, valor: str) -> str:
        """Valida el formato del correo con la regex local."""
        if not EMAIL_RE.match(valor):
            raise ValueError("Correo electrónico inválido")
        return valor

    @field_validator("perfil_solicitado")
    @classmethod
    def _perfil_valido(cls, valor: Optional[str]) -> Optional[str]:
        """Verifica que el perfil solicitado esté en la lista permitida."""
        if valor is None:
            return None
        if valor not in PERFILES_SOLICITADOS:
            raise ValueError("Perfil solicitado inválido")
        return valor

    @field_validator("consentimiento")
    @classmethod
    def _consentimiento_obligatorio(cls, valor: bool) -> bool:
        """Exige consentimiento explícito para tratar los datos."""
        if not valor:
            raise ValueError("Se requiere el consentimiento para el tratamiento de datos")
        return valor


class SolicitudAccesoOut(BaseModel):
    """Confirmación de la solicitud registrada (`POST /api/public/solicitudes-acceso`)."""

    id: int
    estado: str
    created_at: Optional[str] = None
