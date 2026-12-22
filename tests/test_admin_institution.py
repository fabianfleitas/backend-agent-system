"""Tests de configuración de la institución propia (`/api/admin/institution`)."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.admin import institution_routes as ir
from app.core.security import AuthContext, get_auth_context
from app.repositories.institutions_repository import (
    InstitutionCodeConflictError,
    InstitutionsRepository,
)

INSTITUTION = {
    "id": 1,
    "codigo": "UNI",
    "nombre": "Universidad X",
    "nombre_comercial": "UNI",
    "ciudad": "Lima",
    "pais": "PE",
    "direccion": None,
    "email_contacto": "a@uni.pe",
    "telefono_contacto": None,
    "activo": True,
    "stripe_customer_id": "cus_123",
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
}


def _admin() -> AuthContext:
    return AuthContext(external_auth_id="ia", institucion_id=1, tipo_miembro="ADMIN")


class FakeInstitutionService:
    def __init__(self, row=None):
        self.row = dict(INSTITUTION) if row is None else row
        self.calls = []

    def get_profile(self, auth):
        self.calls.append("get_profile")
        return dict(self.row) if self.row else None

    def update_profile(self, auth, **campos):
        self.calls.append(("update_profile", campos))
        if self.row is None:
            return None
        if campos.get("codigo") == "DUP":
            raise InstitutionCodeConflictError("Ya existe una institución con ese código")
        self.row.update(campos)
        return dict(self.row)


def _make_app(monkeypatch, auth: AuthContext, svc: FakeInstitutionService):
    monkeypatch.setattr(ir, "InstitutionService", lambda: svc)
    app = FastAPI()
    app.include_router(ir.router, prefix="/api/admin")
    app.dependency_overrides[get_auth_context] = lambda: auth
    return app


# --- Guards ---

def test_institution_profile_requires_institutional_admin(monkeypatch):
    monkeypatch.setattr(ir, "record_action", lambda *a, **k: None)
    secretaria = AuthContext(external_auth_id="s", institucion_id=1, tipo_miembro="SECRETARIA")
    platform = AuthContext(external_auth_id="pa", institucion_id=None, is_platform_admin=True)
    for auth in (secretaria, platform):
        client = TestClient(_make_app(monkeypatch, auth, FakeInstitutionService()))
        assert client.get("/api/admin/institution").status_code == 403
        assert client.put("/api/admin/institution", json={"nombre": "X"}).status_code == 403


# --- GET ---

def test_get_institution_profile(monkeypatch):
    svc = FakeInstitutionService()
    resp = TestClient(_make_app(monkeypatch, _admin(), svc)).get("/api/admin/institution")
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == 1
    assert body["nombre"] == "Universidad X"
    assert body["email_contacto"] == "a@uni.pe"
    # No se exponen columnas de billing/plataforma.
    assert "stripe_customer_id" not in body


def test_get_institution_profile_404(monkeypatch):
    svc = FakeInstitutionService(row={})
    assert TestClient(_make_app(monkeypatch, _admin(), svc)).get("/api/admin/institution").status_code == 404


# --- PUT ---

def test_put_institution_profile_updates_and_audits(monkeypatch):
    svc = FakeInstitutionService()
    audit = []
    monkeypatch.setattr(ir, "record_action", lambda *a, **k: audit.append((a, k)))
    client = TestClient(_make_app(monkeypatch, _admin(), svc))

    resp = client.put(
        "/api/admin/institution",
        json={"nombre": "  Universidad Y  ", "email_contacto": "nuevo@uni.pe", "ciudad": ""},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["nombre"] == "Universidad Y"
    assert body["email_contacto"] == "nuevo@uni.pe"
    # Cadena vacía limpia el campo opcional; lo no enviado no se toca.
    assert body["ciudad"] is None
    assert body["pais"] == "PE"

    # Solo se mandan al servicio los campos enviados.
    assert svc.calls[-1] == (
        "update_profile",
        {"nombre": "Universidad Y", "email_contacto": "nuevo@uni.pe", "ciudad": None},
    )
    action, kwargs = audit[-1]
    assert action[0] == "INSTITUTION_UPDATE"
    assert kwargs["antes"]["email_contacto"] == "a@uni.pe"
    assert kwargs["despues"]["email_contacto"] == "nuevo@uni.pe"


def test_put_institution_profile_duplicate_code_409(monkeypatch):
    monkeypatch.setattr(ir, "record_action", lambda *a, **k: None)
    client = TestClient(_make_app(monkeypatch, _admin(), FakeInstitutionService()))
    resp = client.put("/api/admin/institution", json={"codigo": "DUP"})
    assert resp.status_code == 409
    assert "código" in resp.json()["detail"]


def test_put_institution_profile_validates(monkeypatch):
    monkeypatch.setattr(ir, "record_action", lambda *a, **k: None)
    client = TestClient(_make_app(monkeypatch, _admin(), FakeInstitutionService()))
    assert client.put("/api/admin/institution", json={"email_contacto": "no-es-email"}).status_code == 422
    assert client.put("/api/admin/institution", json={"nombre": "   "}).status_code == 422
    assert client.put("/api/admin/institution", json={"nombre": None}).status_code == 422


# --- Repositorio ---

def test_repo_update_institucion_limpia_con_none_y_no_toca_omitidos():
    sent = {}

    class FakeQuery:
        def update(self, payload):
            sent.update(payload)
            return self

        def eq(self, *_):
            return self

        def execute(self):
            class R:
                data = [dict(INSTITUTION, **sent)]
            return R()

    class FakeClient:
        def table(self, name):
            assert name == "instituciones"
            return FakeQuery()

    repo = InstitutionsRepository(client=FakeClient())
    row = repo.update_institucion(1, email_contacto=None, nombre="Nueva")
    assert sent["email_contacto"] is None
    assert sent["nombre"] == "Nueva"
    assert "pais" not in sent
    assert "updated_at" in sent
    assert row["email_contacto"] is None


def test_repo_update_institucion_codigo_duplicado_lanza_conflicto():
    class DuplicateError(Exception):
        code = "23505"

    class FakeQuery:
        def update(self, payload):
            return self

        def eq(self, *_):
            return self

        def execute(self):
            raise DuplicateError("duplicate key value violates unique constraint")

    class FakeClient:
        def table(self, name):
            return FakeQuery()

    repo = InstitutionsRepository(client=FakeClient())
    try:
        repo.update_institucion(1, codigo="UNI")
    except InstitutionCodeConflictError as exc:
        assert "código" in str(exc)
    else:
        raise AssertionError("se esperaba InstitutionCodeConflictError")
