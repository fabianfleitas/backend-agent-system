from __future__ import annotations

"""Tests de vigencia de suscripción usada por `GET /me` (bloqueo del dashboard)."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.core.security import AuthContext, get_auth_context
from app.main import create_app
from app.schemas.common import UserOut
from app.services.subscription_access import is_subscription_current
from app.services.users_service import UsersService

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def test_active_sin_vencimiento_esta_vigente():
    assert is_subscription_current("ACTIVE", None, now=NOW) is True


def test_active_con_vencimiento_futuro_esta_vigente():
    assert is_subscription_current("ACTIVE", (NOW + timedelta(days=30)).isoformat(), now=NOW) is True


def test_active_con_vencimiento_pasado_no_esta_vigente():
    assert is_subscription_current("ACTIVE", (NOW - timedelta(seconds=1)).isoformat(), now=NOW) is False


def test_trial_vigente():
    assert is_subscription_current("TRIAL", (NOW + timedelta(days=1)).isoformat(), now=NOW) is True


def test_estados_no_vigentes():
    future = (NOW + timedelta(days=30)).isoformat()
    for estado in ("EXPIRED", "CANCELLED", "SUSPENDED", "PENDING_PAYMENT", None, ""):
        assert is_subscription_current(estado, future, now=NOW) is False


def test_fecha_invalida_o_formato_z():
    assert is_subscription_current("ACTIVE", "no-es-fecha", now=NOW) is False
    assert is_subscription_current("ACTIVE", "2027-01-21T23:55:27Z", now=NOW) is True
    assert is_subscription_current("ACTIVE", "2026-11-20T12:00:00Z", now=NOW) is False


def test_fecha_naive_se_interpreta_como_utc():
    assert is_subscription_current("ACTIVE", "2027-01-01T00:00:00", now=NOW) is True


def _fake_user():
    return {
        "external_auth_id": "a",
        "email": "a@t",
        "full_name": "Admin",
        "role": "ADMIN",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z",
    }


class _FakeUsersRepo:
    def get_or_create_user(self, auth):
        return _fake_user()


class _FakeInstRepo:
    def get_active_membership(self, eid):
        return {"institucion_id": 2, "tipo_miembro": "ADMIN"}

    def is_platform_admin(self, eid):
        return False


def test_user_out_incluye_suscripcion_vencida(monkeypatch):
    monkeypatch.setattr("app.repositories.institutions_repository.InstitutionsRepository", lambda: _FakeInstRepo())
    monkeypatch.setattr(
        "app.services.subscription_access.get_institution_subscription_access",
        lambda inst_id: ("EXPIRED", False),
    )
    svc = UsersService(repository=_FakeUsersRepo())
    out = svc.get_or_create_current_user(AuthContext(external_auth_id="a", email="a@t", institucion_id=2, tipo_miembro="ADMIN"))
    assert out.suscripcion_estado == "EXPIRED"
    assert out.suscripcion_vigente is False


def test_user_out_incluye_suscripcion_activa(monkeypatch):
    monkeypatch.setattr("app.repositories.institutions_repository.InstitutionsRepository", lambda: _FakeInstRepo())
    monkeypatch.setattr(
        "app.services.subscription_access.get_institution_subscription_access",
        lambda inst_id: ("ACTIVE", True),
    )
    svc = UsersService(repository=_FakeUsersRepo())
    out = svc.get_or_create_current_user(AuthContext(external_auth_id="a", email="a@t", institucion_id=2, tipo_miembro="ADMIN"))
    assert out.suscripcion_estado == "ACTIVE"
    assert out.suscripcion_vigente is True


def test_user_out_sin_membresia_no_tiene_suscripcion(monkeypatch):
    class _NoMembershipRepo(_FakeInstRepo):
        def get_active_membership(self, eid):
            return None

    monkeypatch.setattr("app.repositories.institutions_repository.InstitutionsRepository", lambda: _NoMembershipRepo())
    svc = UsersService(repository=_FakeUsersRepo())
    out = svc.get_or_create_current_user(AuthContext(external_auth_id="a", email="a@t"))
    assert out.suscripcion_estado is None
    assert out.suscripcion_vigente is False


def test_me_expone_campos_de_suscripcion(monkeypatch):
    app = create_app()
    auth = AuthContext(external_auth_id="a", email="a@t", institucion_id=2, tipo_miembro="ADMIN")
    app.dependency_overrides[get_auth_context] = lambda: auth

    class FakeUsersService:
        def get_or_create_current_user(self, _auth):
            return UserOut(
                external_auth_id="a",
                email="a@t",
                full_name="Admin",
                role="ADMIN",
                institucion_id=2,
                tipo_miembro="ADMIN",
                is_platform_admin=False,
                nombre_institucion="Instituto Superior Meridiano",
                suscripcion_estado="EXPIRED",
                suscripcion_vigente=False,
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-02T00:00:00Z",
            )

    monkeypatch.setattr("app.main.UsersService", lambda: FakeUsersService())
    resp = TestClient(app).get("/me")
    assert resp.status_code == 200
    body = resp.json()
    assert body["suscripcion_estado"] == "EXPIRED"
    assert body["suscripcion_vigente"] is False
