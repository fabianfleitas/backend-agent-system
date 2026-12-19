from __future__ import annotations

"""Tests de seguridad: validación de PDF (magic bytes) y handler global de 500."""

import pytest
from fastapi.testclient import TestClient

from app.services.documents_service import _validate_pdf
from app.main import create_app
from app.core.security import get_auth_context
from types import SimpleNamespace
from fastapi import HTTPException


def test_validate_pdf_rejects_wrong_content_type():
    with pytest.raises(Exception) as exc:
        _validate_pdf(b"%PDF-1.7 ...", "text/html")
    assert exc.value.status_code == 400


def test_validate_pdf_rejects_bad_magic_bytes():
    with pytest.raises(Exception) as exc:
        _validate_pdf(b"NOTAPDF......", "application/pdf")
    assert exc.value.status_code == 400


def test_validate_pdf_accepts_valid():
    _validate_pdf(b"%PDF-1.7\n...", "application/pdf")


def test_inactive_user_rejected(monkeypatch):

    class FakeAuth:
        def get_user(self, token):
            return SimpleNamespace(user=SimpleNamespace(id="u1", email="a@t", user_metadata={}))

    class FakeSupabase:
        auth = FakeAuth()

    class FakeUsersRepo:
        def get_user_by_external_auth_id(self, eid):
            return {"is_active": False}

    monkeypatch.setattr("app.core.supabase.get_supabase_client", lambda: FakeSupabase())
    monkeypatch.setattr("app.core.security.UsersRepository", lambda: FakeUsersRepo())
    try:
        get_auth_context(authorization="Bearer some.jwt.token")
        raise AssertionError("debería haber lanzado 401")
    except HTTPException as exc:
        assert exc.status_code == 401
        assert "Inactive" in exc.detail


def test_global_500_handler_returns_clean_json():
    app = create_app()

    @app.get("/_boom")
    def boom():
        raise RuntimeError("secret detail")

    resp = TestClient(app, raise_server_exceptions=False).get("/_boom")
    assert resp.status_code == 500
    assert resp.json() == {"detail": "Internal server error"}
    assert "secret" not in resp.text

def test_auth_context_cache_reuses_resolution_but_validates_jwt_each_time(monkeypatch):
    from app.core import security as security_module
    from app.core.config import settings

    security_module.clear_auth_context_cache()
    monkeypatch.setattr(settings, "auth_context_cache_ttl_seconds", 30.0)
    get_user_calls = []
    user_lookup_calls = []
    membership_calls = []

    class FakeAuth:
        def get_user(self, token):
            get_user_calls.append(token)
            return SimpleNamespace(user=SimpleNamespace(id="u-cache", email="c@t", user_metadata={}))

    class FakeSupabase:
        auth = FakeAuth()

    class FakeUsersRepo:
        def get_user_by_external_auth_id(self, eid):
            user_lookup_calls.append(eid)
            return {"is_active": True}

    class FakeInstitutionsRepo:
        def get_active_membership(self, eid):
            membership_calls.append(eid)
            return {"institucion_id": 5, "tipo_miembro": "ESTUDIANTE"}

        def is_platform_admin(self, eid):
            return False

    monkeypatch.setattr("app.core.supabase.get_supabase_client", lambda: FakeSupabase())
    monkeypatch.setattr(security_module, "UsersRepository", lambda: FakeUsersRepo())
    monkeypatch.setattr(security_module, "InstitutionsRepository", lambda: FakeInstitutionsRepo())

    first = get_auth_context(authorization="Bearer jwt-1")
    second = get_auth_context(authorization="Bearer jwt-2")
    assert first.institucion_id == 5 and second.institucion_id == 5 and second.tipo_miembro == "ESTUDIANTE"
    # JWT verificado siempre; resolución local (3 consultas) cacheada.
    assert len(get_user_calls) == 2
    assert user_lookup_calls == ["u-cache"]
    assert membership_calls == ["u-cache"]

    # Invalidación explícita (baja/cambio de rol) fuerza relectura.
    security_module.clear_auth_context_cache("u-cache")
    get_auth_context(authorization="Bearer jwt-3")
    assert user_lookup_calls == ["u-cache", "u-cache"]
    security_module.clear_auth_context_cache()


def _hs256_token(secret: str, *, sub: str = "u-jwt", aud: str = "authenticated", exp_delta: int = 3600, email: str = "jwt@t", name: str = "JWT User"):
    import time
    import jwt

    now = int(time.time())
    return jwt.encode(
        {
            "sub": sub,
            "aud": aud,
            "email": email,
            "user_metadata": {"full_name": name},
            "iat": now,
            "exp": now + exp_delta,
        },
        secret,
        algorithm="HS256",
    )


def _patch_local_auth_repos(monkeypatch, security_module):
    class FakeUsersRepo:
        def get_user_by_external_auth_id(self, eid):
            return {"is_active": True, "email": "db@t", "full_name": "DB User"}

    class FakeInstitutionsRepo:
        def get_active_membership(self, eid):
            return {"institucion_id": 3, "tipo_miembro": "ADMIN"}

        def is_platform_admin(self, eid):
            return False

    monkeypatch.setattr(security_module, "UsersRepository", lambda: FakeUsersRepo())
    monkeypatch.setattr(security_module, "InstitutionsRepository", lambda: FakeInstitutionsRepo())


def test_local_jwt_hs256_valid_without_remote_auth_call(monkeypatch):
    from app.core import security as security_module
    from app.core.config import settings

    security_module.clear_auth_context_cache()
    monkeypatch.setattr(settings, "supabase_jwt_secret", "test-secret-123")
    monkeypatch.setattr(settings, "supabase_jwks_url", None)
    monkeypatch.setattr(settings, "supabase_jwt_audience", "authenticated")
    _patch_local_auth_repos(monkeypatch, security_module)
    monkeypatch.setattr(
        "app.core.supabase.get_supabase_client",
        lambda: (_ for _ in ()).throw(AssertionError("no debe llamar a Supabase Auth")),
    )
    token = _hs256_token("test-secret-123")
    auth = get_auth_context(authorization=f"Bearer {token}")
    assert auth.external_auth_id == "u-jwt"
    assert auth.email == "jwt@t"
    assert auth.full_name == "JWT User"
    assert auth.institucion_id == 3 and auth.tipo_miembro == "ADMIN"
    assert auth.profile_email == "db@t"
    assert auth.profile_full_name == "DB User"
    security_module.clear_auth_context_cache()


def test_local_jwt_rejects_expired_wrong_audience_and_bad_signature(monkeypatch):
    from app.core import security as security_module
    from app.core.config import settings

    security_module.clear_auth_context_cache()
    monkeypatch.setattr(settings, "supabase_jwt_secret", "test-secret-123")
    monkeypatch.setattr(settings, "supabase_jwks_url", None)
    monkeypatch.setattr(settings, "supabase_jwt_audience", "authenticated")
    _patch_local_auth_repos(monkeypatch, security_module)

    expired = _hs256_token("test-secret-123", exp_delta=-10)
    wrong_aud = _hs256_token("test-secret-123", aud="other")
    bad_sig = _hs256_token("other-secret")
    for token in (expired, wrong_aud, bad_sig):
        with pytest.raises(HTTPException) as exc:
            get_auth_context(authorization=f"Bearer {token}")
        assert exc.value.status_code == 401


def test_jwks_only_falls_back_to_remote_for_hs256_tokens(monkeypatch):
    """Con solo JWKS configurado, un token HS256 no se verifica local: usa Supabase Auth."""
    from app.core import security as security_module
    from app.core.config import settings

    security_module.clear_auth_context_cache()
    monkeypatch.setattr(settings, "supabase_jwt_secret", None)
    monkeypatch.setattr(settings, "supabase_jwks_url", "https://example.test/jwks.json")
    _patch_local_auth_repos(monkeypatch, security_module)

    class FakeAuth:
        def get_user(self, token):
            return SimpleNamespace(user=SimpleNamespace(id="u-remote-hs", email="r@t", user_metadata={}))

    class FakeSupabase:
        auth = FakeAuth()

    monkeypatch.setattr("app.core.supabase.get_supabase_client", lambda: FakeSupabase())
    token = _hs256_token("whatever-secret")
    auth = get_auth_context(authorization=f"Bearer {token}")
    assert auth.external_auth_id == "u-remote-hs"
    security_module.clear_auth_context_cache()
