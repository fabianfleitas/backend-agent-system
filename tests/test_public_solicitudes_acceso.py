from __future__ import annotations

"""Tests de POST /api/public/solicitudes-acceso (formulario público de acceso)."""

from typing import Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.public.routes import router as public_router
from app.core.config import settings
from app.schemas.solicitudes import SolicitudAccesoIn
from app.services.solicitudes_acceso_service import SolicitudAccesoService

_SIN_DEFINIR = object()

VALIDO = {
    "institucion_nombre": "Universidad Ejemplo",
    "persona_contacto": "Ana Pérez",
    "email": "ana@ejemplo.edu.py",
    "telefono": "+595981000000",
    "cantidad_usuarios_estimada": 1200,
    "perfil_solicitado": "ADMINISTRACION",
    "mensaje": "Necesitamos habilitar el panel para secretaría.",
    "consentimiento": True,
    "empresa": "",
}


class FakeService:
    def __init__(self, resultado=_SIN_DEFINIR) -> None:
        self.creadas: list = []
        self.resultado = (
            {
                "id": 7,
                "estado": "PENDIENTE",
                "created_at": "2026-10-04T00:00:00+00:00",
            }
            if resultado is _SIN_DEFINIR
            else resultado
        )

    def crear(self, payload, origen: str = "desconocido"):
        self.creadas.append((payload, origen))
        return self.resultado


def _client(monkeypatch, fake: FakeService) -> TestClient:
    monkeypatch.setattr("app.api.public.routes.SolicitudAccesoService", lambda: fake)
    app = FastAPI()
    app.include_router(public_router, prefix="/api/public")
    return TestClient(app)


def test_crea_solicitud_valida(monkeypatch):
    fake = FakeService()
    res = _client(monkeypatch, fake).post("/api/public/solicitudes-acceso", json=VALIDO)

    assert res.status_code == 201
    body = res.json()
    assert body["id"] == 7
    assert body["estado"] == "PENDIENTE"
    assert len(fake.creadas) == 1


def test_no_expone_datos_personales(monkeypatch):
    fake = FakeService()
    res = _client(monkeypatch, fake).post("/api/public/solicitudes-acceso", json=VALIDO)

    body = res.json()
    assert "email" not in body
    assert "telefono" not in body
    assert body["created_at"] is not None


@pytest.mark.parametrize(
    "cambio",
    [
        {"consentimiento": False},
        {"email": "no-es-un-correo"},
        {"institucion_nombre": "X"},
        {"persona_contacto": ""},
        {"perfil_solicitado": "OTRO"},
        {"cantidad_usuarios_estimada": 0},
    ],
)
def test_rechaza_payload_invalido(monkeypatch, cambio):
    fake = FakeService()
    res = _client(monkeypatch, fake).post(
        "/api/public/solicitudes-acceso", json={**VALIDO, **cambio}
    )

    assert res.status_code == 422
    assert fake.creadas == []


def test_honeypot_responde_como_exito(monkeypatch):
    fake = FakeService(resultado=None)
    res = _client(monkeypatch, fake).post("/api/public/solicitudes-acceso", json=VALIDO)

    assert res.status_code == 201
    assert res.json()["id"] == 0


def test_captcha_invalido_no_persiste(monkeypatch):
    monkeypatch.setattr(settings, "captcha_enabled", True)
    monkeypatch.setattr(settings, "captcha_secret_key", "secreto")
    monkeypatch.setattr(
        "app.api.public.routes.CaptchaService.verify",
        lambda self, token, remote_ip=None: False,
    )
    fake = FakeService()

    res = _client(monkeypatch, fake).post("/api/public/solicitudes-acceso", json=VALIDO)

    assert res.status_code == 400
    assert fake.creadas == []


def test_captcha_valido_crea_solicitud(monkeypatch):
    monkeypatch.setattr(settings, "captcha_enabled", True)
    monkeypatch.setattr(settings, "captcha_secret_key", "secreto")
    monkeypatch.setattr(
        "app.api.public.routes.CaptchaService.verify",
        lambda self, token, remote_ip=None: True,
    )
    fake = FakeService()

    res = _client(monkeypatch, fake).post(
        "/api/public/solicitudes-acceso", json={**VALIDO, "captcha_token": "tok_123"}
    )

    assert res.status_code == 201
    assert len(fake.creadas) == 1


def test_captcha_deshabilitado_crea_solicitud(monkeypatch):
    monkeypatch.setattr(settings, "captcha_enabled", False)
    fake = FakeService()

    res = _client(monkeypatch, fake).post("/api/public/solicitudes-acceso", json=VALIDO)

    assert res.status_code == 201
    assert len(fake.creadas) == 1


def test_captcha_habilitado_sin_secret_devuelve_503(monkeypatch):
    monkeypatch.setattr(settings, "captcha_enabled", True)
    monkeypatch.setattr(settings, "captcha_secret_key", "")
    fake = FakeService()

    res = _client(monkeypatch, fake).post(
        "/api/public/solicitudes-acceso", json={**VALIDO, "captcha_token": "tok_123"}
    )

    assert res.status_code == 503
    assert fake.creadas == []


class FakeCaptchaResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self) -> bytes:
        return self.body


def test_captcha_service_valida_token():
    from app.services.captcha_service import CaptchaService

    svc = CaptchaService(
        enabled=True,
        secret_key="secreto",
        opener=lambda request, timeout: FakeCaptchaResponse(b'{"success": true}'),
    )

    assert svc.verify("tok_123") is True


def test_captcha_service_rechaza_token():
    from app.services.captcha_service import CaptchaService

    svc = CaptchaService(
        enabled=True,
        secret_key="secreto",
        opener=lambda request, timeout: FakeCaptchaResponse(
            b'{"success": false, "error-codes": ["invalid-input-response"]}'
        ),
    )

    assert svc.verify("token-invalido") is False


def test_captcha_service_deshabilitado_no_llama_al_proveedor():
    from app.services.captcha_service import CaptchaService

    svc = CaptchaService(
        enabled=False,
        secret_key=None,
        opener=lambda request, timeout: (_ for _ in ()).throw(
            AssertionError("no debe llamar al proveedor")
        ),
    )

    assert svc.verify(None) is True


class FakeRepo:
    def __init__(self) -> None:
        self.payloads: list = []

    def create(self, payload: dict) -> dict:
        self.payloads.append(payload)
        return {"id": 42, **payload, "created_at": "2026-10-04T00:00:00+00:00"}


class FakeNotifier:
    def __init__(self, raises: bool = False) -> None:
        self.calls: list = []
        self.raises = raises

    def send_automated(self, institucion_id, **kwargs):
        if self.raises:
            raise RuntimeError("SMTP caído")
        self.calls.append((institucion_id, kwargs))
        return {"id": 1}


def _payload(**over) -> SolicitudAccesoIn:
    return SolicitudAccesoIn(**{**VALIDO, **over})


def test_servicio_detecta_honeypot(monkeypatch):
    repo, notifier = FakeRepo(), FakeNotifier()
    svc = SolicitudAccesoService(repo=repo, notifier=notifier)

    assert svc.crear(_payload(empresa="http://spam.example")) is None
    assert repo.payloads == []
    assert notifier.calls == []


def test_servicio_persiste_y_avisa(monkeypatch):
    monkeypatch.setattr(settings, "platform_notifications_email", "")
    monkeypatch.setattr(settings, "solicitudes_email", "equipo@voxia.py")
    repo, notifier = FakeRepo(), FakeNotifier()
    svc = SolicitudAccesoService(repo=repo, notifier=notifier)

    solicitud = svc.crear(_payload(), origen="https://landing.example")

    assert solicitud["id"] == 42
    assert repo.payloads[0]["estado"] == "PENDIENTE"
    assert repo.payloads[0]["origen"] == "https://landing.example"
    assert repo.payloads[0]["email"] == "ana@ejemplo.edu.py"
    assert len(notifier.calls) == 1
    assert notifier.calls[0][1]["destinatario"] == "equipo@voxia.py"


def test_servicio_prioriza_casilla_plataforma(monkeypatch):
    monkeypatch.setattr(settings, "platform_notifications_email", "plataforma@voxia.py")
    monkeypatch.setattr(settings, "solicitudes_email", "equipo@voxia.py")
    repo, notifier = FakeRepo(), FakeNotifier()
    svc = SolicitudAccesoService(repo=repo, notifier=notifier)

    svc.crear(_payload())

    assert notifier.calls[0][1]["destinatario"] == "plataforma@voxia.py"


def test_servicio_sin_correo_configurado_no_avisa(monkeypatch):
    monkeypatch.setattr(settings, "platform_notifications_email", "")
    monkeypatch.setattr(settings, "solicitudes_email", "")
    repo, notifier = FakeRepo(), FakeNotifier()
    svc = SolicitudAccesoService(repo=repo, notifier=notifier)

    solicitud = svc.crear(_payload())

    assert solicitud["id"] == 42
    assert len(repo.payloads) == 1
    assert notifier.calls == []


def test_aviso_falla_suave(monkeypatch):
    monkeypatch.setattr(settings, "platform_notifications_email", "")
    monkeypatch.setattr(settings, "solicitudes_email", "equipo@voxia.py")
    repo, notifier = FakeRepo(), FakeNotifier(raises=True)
    svc = SolicitudAccesoService(repo=repo, notifier=notifier)

    solicitud = svc.crear(_payload())

    assert solicitud["id"] == 42
    assert len(repo.payloads) == 1


def _unico_aviso(monkeypatch, payload: SolicitudAccesoIn) -> dict:
    """Crea una solicitud con un notifier falso y devuelve los kwargs del aviso."""
    monkeypatch.setattr(settings, "platform_notifications_email", "")
    monkeypatch.setattr(settings, "solicitudes_email", "equipo@voxia.py")
    notifier = FakeNotifier()
    svc = SolicitudAccesoService(repo=FakeRepo(), notifier=notifier)
    svc.crear(payload, origen="https://landing.example")
    assert len(notifier.calls) == 1
    return notifier.calls[0][1]


def test_aviso_no_muestra_origen(monkeypatch):
    aviso = _unico_aviso(monkeypatch, _payload())

    # El origen se persiste, pero no debe aparecer en ninguna versión del correo.
    assert "Origen" not in aviso["contenido_texto"]
    assert "landing.example" not in aviso["contenido_texto"]
    assert "Origen" not in aviso["contenido"]
    assert "landing.example" not in aviso["contenido"]


def test_aviso_html_es_una_tarjeta_con_los_datos(monkeypatch):
    aviso = _unico_aviso(monkeypatch, _payload())

    html_correo = aviso["contenido"]
    assert "Universidad Ejemplo" in html_correo
    assert "Ana Pérez" in html_correo
    assert 'href="mailto:ana@ejemplo.edu.py"' in html_correo
    assert 'href="tel:+595981000000"' in html_correo
    assert "1200" in html_correo
    assert "Necesitamos habilitar el panel para secretaría." in html_correo
    # `created_at` viene en UTC desde Supabase y se muestra tal cual.
    assert "04/10/2026 00:00 UTC" in html_correo
    assert "<pre>" not in html_correo


def test_aviso_html_escapa_campos_del_formulario(monkeypatch):
    aviso = _unico_aviso(
        monkeypatch,
        _payload(
            institucion_nombre='<script>alert("x")</script>',
            telefono='+595981"onmouseover="alert(1)',
            mensaje="<b>Hola</b>\nSegunda línea",
        ),
    )

    html_correo = aviso["contenido"]
    assert "<script>alert" not in html_correo
    assert "<b>Hola</b>" not in html_correo
    assert "&lt;b&gt;Hola&lt;/b&gt;" in html_correo
    # El salto de línea del mensaje se conserva en el texto plano.
    assert "Mensaje: <b>Hola</b>\nSegunda línea" in aviso["contenido_texto"]


def test_aviso_omite_campos_vacios(monkeypatch):
    aviso = _unico_aviso(monkeypatch, _payload(telefono=None, mensaje=None))

    assert "Teléfono" not in aviso["contenido_texto"]
    assert "Teléfono" not in aviso["contenido"]
    assert "Mensaje" not in aviso["contenido_texto"]
    assert "Mensaje del solicitante" not in aviso["contenido"]
