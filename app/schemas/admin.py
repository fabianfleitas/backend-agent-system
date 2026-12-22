"""Schemas de entrada/salida para la administración institucional y de plataforma.

Cubren los endpoints de `/api/admin/*` (usuarios, documentos, categorías, configuración,
plantillas de correo, SMTP, notificaciones, feedback, escalamientos, suscripciones y
billing/Stripe) y el CRUD global de `/api/platform/*` (instituciones, miembros, usuarios,
admins de plataforma, planes, suscripciones, pagos y comprobantes).
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field, field_validator

from app.schemas.common import DocumentOut, DocumentVersionOut


class MemberIn(BaseModel):
    """Alta de miembro institucional (`POST /api/platform/institutions/{id}/members`)."""

    external_auth_id: str
    # Tipo de miembro dentro de la institución: ADMIN, SECRETARIA o ESTUDIANTE.
    tipo_miembro: str = "ESTUDIANTE"


class UserCreateIn(BaseModel):
    """Creación de usuario desde plataforma (`POST /api/platform/users`).

    Permite incluir opcionalmente la membresía institucional en el mismo request.
    """

    external_auth_id: str
    email: str
    full_name: Optional[str] = None
    # Membresía opcional: si se indican, se crea la membresía junto con el usuario.
    institucion_id: Optional[int] = None
    tipo_miembro: str = "ESTUDIANTE"


class PlatformAdminIn(BaseModel):
    """Concesión de rol de administrador global (`POST /api/platform/admins`)."""

    external_auth_id: str


class PlatformAdminOut(BaseModel):
    """Representación de un administrador de plataforma en `GET /api/platform/admins`."""

    external_auth_id: str
    email: Optional[str] = None
    full_name: Optional[str] = None
    is_active: bool = True
    created_at: Optional[str] = None

class InstitutionIn(BaseModel):
    """Payload de creación/actualización de institución (`POST/PUT /api/platform/institutions`)."""

    codigo: Optional[str] = None
    nombre: str
    nombre_comercial: Optional[str] = None
    ciudad: Optional[str] = None
    pais: Optional[str] = None
    direccion: Optional[str] = None
    email_contacto: Optional[str] = None
    telefono_contacto: Optional[str] = None

# Validación local de correo (misma regla que el formulario público).
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")


class InstitutionProfileIn(BaseModel):
    """Payload de la institución propia (`PUT /api/admin/institution`).

    Solo se actualizan los campos enviados; `null` (o cadena vacía) limpia un
    campo opcional. `nombre` no puede quedar vacío ni ser null.
    """

    nombre: Optional[str] = Field(default=None, max_length=120)
    codigo: Optional[str] = Field(default=None, max_length=20)
    nombre_comercial: Optional[str] = Field(default=None, max_length=120)
    email_contacto: Optional[str] = Field(default=None, max_length=200)
    telefono_contacto: Optional[str] = Field(default=None, max_length=40)
    direccion: Optional[str] = Field(default=None, max_length=200)
    ciudad: Optional[str] = Field(default=None, max_length=80)
    pais: Optional[str] = Field(default=None, max_length=80)

    @field_validator("nombre")
    @classmethod
    def _nombre_valido(cls, valor: Optional[str]) -> str:
        limpio = (valor or "").strip()
        if not limpio:
            raise ValueError("El nombre es obligatorio")
        return limpio

    @field_validator("codigo", "nombre_comercial", "email_contacto", "telefono_contacto", "direccion", "ciudad", "pais")
    @classmethod
    def _opcional_limpio(cls, valor: Optional[str]) -> Optional[str]:
        if valor is None:
            return None
        limpio = valor.strip()
        return limpio or None

    @field_validator("email_contacto")
    @classmethod
    def _email_valido(cls, valor: Optional[str]) -> Optional[str]:
        if valor is not None and not _EMAIL_RE.match(valor):
            raise ValueError("Correo electrónico inválido")
        return valor


class InstitutionProfileOut(BaseModel):
    """Institución propia tal como la expone `GET/PUT /api/admin/institution`."""

    id: int
    codigo: Optional[str] = None
    nombre: str
    nombre_comercial: Optional[str] = None
    email_contacto: Optional[str] = None
    telefono_contacto: Optional[str] = None
    direccion: Optional[str] = None
    ciudad: Optional[str] = None
    pais: Optional[str] = None
    activo: bool = True
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class MemberOut(BaseModel):
    """Miembro de una institución devuelto por los endpoints de membresías de plataforma."""

    id: int
    external_auth_id: str
    tipo_miembro: str
    activo: bool = True
    fecha_ingreso: Optional[str] = None
    email: Optional[str] = None
    full_name: Optional[str] = None

class InstitutionOut(BaseModel):
    """Institución tal como la exponen los endpoints de plataforma y `/api/admin/*`."""

    id: int
    codigo: Optional[str] = None
    nombre: str
    nombre_comercial: Optional[str] = None
    ciudad: Optional[str] = None
    pais: Optional[str] = None
    direccion: Optional[str] = None
    email_contacto: Optional[str] = None
    telefono_contacto: Optional[str] = None
    activo: bool = True
    stripe_customer_id: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

class PlanOut(BaseModel):
    """Plan comercial de suscripción (`GET /api/admin/plans`, `GET /api/platform/plans`)."""

    id: int
    codigo: Optional[str] = None
    nombre: str
    descripcion: Optional[str] = None
    precio: Optional[float] = None
    moneda: Optional[str] = None
    intervalo: Optional[str] = None
    max_documentos: Optional[int] = None
    max_usuarios: Optional[int] = None
    max_estudiantes: Optional[int] = None
    # Límites/características adicionales en formato libre.
    features: Optional[dict] = None
    activo: bool = True
    stripe_product_id: Optional[str] = None
    stripe_price_id: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class PlanIn(BaseModel):
    """Payload de creación/actualización de plan (`POST/PUT /api/platform/plans`)."""

    codigo: Optional[str] = None
    nombre: str
    descripcion: Optional[str] = None
    precio: Optional[float] = None
    moneda: Optional[str] = None
    intervalo: Optional[str] = None
    max_documentos: Optional[int] = None
    max_usuarios: Optional[int] = None
    max_estudiantes: Optional[int] = None
    features: Optional[dict] = None


class StripePlanSyncIn(BaseModel):
    """Solicitud de sincronización de un plan local con Stripe (`POST /api/admin/stripe/sync-plan`)."""

    plan_id: int


class StripePlanSyncOut(BaseModel):
    """Resultado de la sincronización del plan con Stripe."""

    plan_id: int
    stripe_product_id: Optional[str] = None
    stripe_price_id: Optional[str] = None
    stripe_product_created: bool = False
    stripe_price_created: bool = False


class SubscriptionCreateIn(BaseModel):
    """Solicitud de creación de suscripción en Stripe (`POST /api/admin/stripe/create-subscription`)."""

    plan_id: int


class SubscriptionCreateOut(BaseModel):
    """Datos de la suscripción recién creada en Stripe."""

    subscription_id: str
    customer_id: str
    status: Optional[str] = None
    latest_invoice_payment_intent_id: Optional[str] = None
    client_secret: Optional[str] = None


class SubscriptionCancelIn(BaseModel):
    """Solicitud de cancelación de suscripción (`POST /api/admin/stripe/cancel-subscription`)."""

    # Por defecto la cancelación se programa al final del período vigente.
    cancel_at_period_end: bool = True


class SubscriptionActionOut(BaseModel):
    """Estado de la suscripción tras una acción (cancelar, reactivar, cambiar plan)."""

    subscription_id: str
    customer_id: Optional[str] = None
    status: Optional[str] = None
    cancel_at_period_end: bool = False
    canceled_at: Optional[str] = None


class CheckoutSessionIn(BaseModel):
    """Solicitud de sesión de checkout hospedado por Stripe (`POST /api/admin/stripe/checkout`)."""

    plan_id: int
    success_url: str = "https://example.com/success"
    cancel_url: str = "https://example.com/cancel"

class CheckoutSessionOut(BaseModel):
    """URL e identificador de la sesión de checkout de Stripe."""

    url: Optional[str] = None
    session_id: Optional[str] = None

class StripeSubscriptionOut(BaseModel):
    """Estado de la suscripción sincronizada desde Stripe (`GET /api/admin/stripe/subscription`)."""

    subscription_id: str
    customer_id: Optional[str] = None
    status: Optional[str] = None
    cancel_at_period_end: bool = False
    current_period_end: Optional[str] = None
    current_period_start: Optional[str] = None
    latest_invoice_payment_intent_id: Optional[str] = None
    latest_invoice_status: Optional[str] = None


class StripePortalSessionIn(BaseModel):
    """Solicitud de sesión del portal de cliente de Stripe (`POST /api/admin/stripe/portal-session`)."""

    return_url: str


class StripePortalSessionOut(BaseModel):
    """URL e identificadores de la sesión del portal de Stripe."""

    url: str
    id: Optional[str] = None
    customer_id: Optional[str] = None


class SubscriptionChangePlanIn(BaseModel):
    """Solicitud de cambio de plan de la suscripción (`POST /api/admin/stripe/change-plan`)."""

    plan_id: int


class SubscriptionChangePlanOut(BaseModel):
    """Resultado del cambio de plan en Stripe."""

    subscription_id: str
    customer_id: Optional[str] = None
    status: Optional[str] = None
    latest_invoice_payment_intent_id: Optional[str] = None
    client_secret: Optional[str] = None

class SubscriptionOut(BaseModel):
    """Suscripción institucional persistida en Supabase (`GET /api/admin/subscription`)."""

    id: int
    institucion_id: Optional[int] = None
    plan_id: int
    estado: Optional[str] = None
    fecha_inicio: Optional[str] = None
    fecha_vencimiento: Optional[str] = None
    fecha_cancelacion: Optional[str] = None
    cancelacion_programada: bool = False
    auto_renovacion: bool = False
    periodo_prueba_inicio: Optional[str] = None
    periodo_prueba_fin: Optional[str] = None
    stripe_subscription_id: Optional[str] = None
    stripe_customer_id: Optional[str] = None
    plan: Optional[PlanOut] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

class PagoOut(BaseModel):
    """Pago registrado para una institución (`GET /api/admin/pagos`, `/api/platform/pagos`)."""

    id: int
    institucion_id: Optional[int] = None
    suscripcion_id: Optional[int] = None
    importe: Optional[float] = None
    moneda: Optional[str] = None
    estado: Optional[str] = None
    proveedor: Optional[str] = None
    descripcion: Optional[str] = None
    fecha_pago: Optional[str] = None
    created_at: Optional[str] = None

class SubscriptionHistoryOut(BaseModel):
    """Evento del historial de una suscripción (`GET /api/admin/subscription/history`)."""

    id: int
    suscripcion_id: int
    tipo_evento: Optional[str] = None
    estado_anterior: Optional[str] = None
    estado_nuevo: Optional[str] = None
    plan_anterior_id: Optional[int] = None
    plan_nuevo_id: Optional[int] = None
    descripcion: Optional[str] = None
    external_auth_id: Optional[str] = None
    created_at: Optional[str] = None

class ComprobanteOut(BaseModel):
    """Comprobante de pago (`GET /api/admin/comprobantes`, `/api/platform/comprobantes`)."""

    id: int
    institucion_id: Optional[int] = None
    pago_id: Optional[int] = None
    tipo_comprobante: Optional[str] = None
    numero: Optional[str] = None
    estado: Optional[str] = None
    importe: Optional[float] = None
    moneda: Optional[str] = None
    archivo_path: Optional[str] = None
    proveedor: Optional[str] = None
    referencia_externa: Optional[str] = None
    fecha_emision: Optional[str] = None
    created_at: Optional[str] = None

class ConfigParamIn(BaseModel):
    """Parámetro de configuración a crear/actualizar (`PUT /api/admin/config/{clave}`).

    En la ruta la `clave` viene del path; el body aporta valor, tipo y descripción.
    """

    clave: str
    valor: str
    # Tipo del valor (p. ej. string, int, bool, float) para parseo en configuración.
    tipo: str = "string"
    descripcion: Optional[str] = None


class EmailTemplateOut(BaseModel):
    """Plantilla de correo institucional o global (`GET /api/admin/email-templates`)."""

    id: int
    institucion_id: Optional[int] = None
    codigo: str
    nombre: str
    asunto: str
    contenido_html: Optional[str] = None
    contenido_texto: Optional[str] = None
    activo: bool = True
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class EmailTemplateIn(BaseModel):
    """Payload de creación/actualización de plantilla de correo."""

    codigo: str
    nombre: str
    asunto: str
    contenido_html: Optional[str] = None
    contenido_texto: Optional[str] = None
    activo: bool = True


class SmtpConfigOut(BaseModel):
    """Configuración SMTP institucional expuesta al admin.

    No incluye la contraseña por seguridad.
    """

    institucion_id: Optional[int] = None
    servidor: str
    puerto: int = 587
    cifrado: str = "STARTTLS"
    usuario: Optional[str] = None
    correo_remitente: str
    nombre_remitente: Optional[str] = None
    timeout_segundos: int = 30
    activo: bool = True


class SmtpConfigIn(BaseModel):
    """Payload de guardado de configuración SMTP (`PUT /api/admin/smtp`)."""

    servidor: str
    puerto: int = 587
    cifrado: str = "STARTTLS"
    usuario: Optional[str] = None
    # La contraseña solo se recibe en escritura; nunca se devuelve en SmtpConfigOut.
    password: Optional[str] = None
    correo_remitente: str
    nombre_remitente: Optional[str] = None
    timeout_segundos: int = 30
    activo: bool = True


class NotificationOut(BaseModel):
    """Notificación del sistema (`GET /api/admin/notifications`).

    También se reutiliza como contenedor de escalamientos a operador humano.
    """

    id: int
    institucion_id: Optional[int] = None
    tipo: str = "SYSTEM"
    canal: str = "EMAIL"
    destinatario: str
    asunto: Optional[str] = None
    contenido: Optional[str] = None
    estado: str = "PENDING"
    fecha_programada: Optional[str] = None
    fecha_envio: Optional[str] = None
    error: Optional[str] = None
    created_at: Optional[str] = None


class SendTestIn(BaseModel):
    """Payload de envío de correo de prueba (`POST /api/admin/notifications/send-test`)."""

    email: str
    asunto: Optional[str] = None
    mensaje: Optional[str] = None


class AdminFeedbackOut(BaseModel):
    """Feedback de usuario visto por el administrador (`GET /api/admin/feedback`)."""

    id: int
    message_id: int
    conversacion_id: Optional[int] = None
    rating: int
    comment: Optional[str] = None
    external_auth_id: Optional[str] = None
    contenido_texto: Optional[str] = None
    audit_id: Optional[str] = None
    created_at: Optional[str] = None

class ConfigParamOut(BaseModel):
    """Parámetro de configuración operativa (`GET /api/admin/config`).

    Los campos aparecen sin valor por defecto (siempre presentes en la respuesta).
    """

    id: int
    institucion_id: Optional[int]
    clave: str
    valor: str
    tipo: str
    descripcion: Optional[str]
    # Indica si el admin institucional puede modificar el parámetro desde el dashboard.
    editable_desde_dashboard: bool
    activo: bool
    created_at: Optional[str]
    updated_at: Optional[str]

class AdminUploadDocumentOut(BaseModel):
    """Respuesta de carga de documento (`POST /api/admin/documents`)."""

    document: DocumentOut
    version: DocumentVersionOut


class AdminUploadVersionOut(BaseModel):
    """Respuesta de carga de nueva versión (`POST /api/admin/documents/{id}/versions`)."""

    document: DocumentOut
    version: DocumentVersionOut


class DocumentDetailOut(BaseModel):
    """Detalle administrativo de un documento con su lista de versiones."""

    id: int
    categoria_id: Optional[int] = None
    codigo_documento: Optional[str] = None
    titulo: str
    descripcion: Optional[str] = None
    activo: bool = True
    fecha_creacion: str
    versiones: List[DocumentVersionOut] = []


class CategoryOut(BaseModel):
    """Categoría documental global o institucional (`GET /api/admin/categories`)."""

    id: int
    nombre: str
    descripcion: Optional[str] = None
    activo: bool = True
    # institucion_id NULL indica categoría global.
    institucion_id: Optional[int] = None
    fecha_creacion: datetime


class CategoryIn(BaseModel):
    """Payload de creación/actualización de categoría (`POST/PUT /api/admin/categories`)."""

    nombre: str
    descripcion: Optional[str] = None

class AdminReindexIn(BaseModel):
    """Solicitud de reindexación (`POST /api/admin/reindex`).

    Si `documento_id` es None se reindexan las versiones activas de la institución.
    """

    documento_id: Optional[int] = Field(default=None)


class AdminReindexOut(BaseModel):
    """Resultado de la reindexación: cantidad de versiones actualizadas."""

    updated_versions: int


class EscalamientoOut(BaseModel):
    """Escalamiento a operador humano (`GET /api/admin/escalamientos`).

    Se materializa sobre una notificación tipo SYSTEM/IN_APP con workflow PENDING/RESOLVED.
    """

    id: int
    institucion_id: Optional[int] = None
    motivo: str
    resumen: Optional[str] = None
    conversacion_id: Optional[int] = None
    mensaje_id: Optional[int] = None
    audit_id: Optional[str] = None
    external_auth_id: Optional[str] = None
    workflow_estado: str = "PENDING"
    resolved_by: Optional[str] = None
    resolved_at: Optional[str] = None
    created_at: Optional[str] = None
