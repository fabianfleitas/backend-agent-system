from __future__ import annotations

"""Auditoría de acciones de gestión: campos nuevos, filtros, actores y cobertura."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.audit_context import AuditRequestContext, _current_request_context
from app.core.security import AuthContext, get_auth_context
from app.repositories.audit_repository import AuditRepository
from app.services.audit_service import attach_actors, filter_audit_logs, record_action


class _FakeTable:
    def __init__(self) -> None:
        self.insert_payload = None

    def insert(self, payload: dict):
        self.insert_payload = payload
        return self

    def execute(self):
        return type("R", (), {"data": [dict(self.insert_payload, id="audit-x")]})


class _FakeClient:
    def __init__(self) -> None:
        self.table_inst = _FakeTable()

    def table(self, name: str):
        return self.table_inst


def _admin() -> AuthContext:
    return AuthContext(external_auth_id="adm-1", institucion_id=3, tipo_miembro="ADMIN")


# --- Repositorio / contexto -------------------------------------------------


def test_log_action_escribe_campos_nuevos_y_contexto() -> None:
    client = _FakeClient()
    repo = AuditRepository(client=client)  # type: ignore[arg-type]
    token = _current_request_context.set(AuditRequestContext(ip="10.0.0.1", user_agent="pytest-ua"))
    try:
        repo.log_action(
            "CONFIG_UPDATE",
            external_auth_id="adm-1",
            institucion_id=3,
            detalle="clave=llm_model",
            entidad="config_parametro",
            entidad_id=7,
            datos_antes={"valor": "a"},
            datos_despues={"valor": "b"},
        )
    finally:
        _current_request_context.reset(token)
    payload = client.table_inst.insert_payload
    assert payload["accion"] == "CONFIG_UPDATE"
    assert payload["respuesta_texto"] == "CONFIG_UPDATE"
    assert payload["entidad"] == "config_parametro"
    assert payload["entidad_id"] == "7"
    assert payload["datos_antes"] == {"valor": "a"}
    assert payload["datos_despues"] == {"valor": "b"}
    assert payload["ip"] == "10.0.0.1"
    assert payload["user_agent"] == "pytest-ua"


def test_record_action_deriva_auth_y_normaliza_json(monkeypatch) -> None:
    calls: list[dict] = []

    class _FakeAudit:
        def log_action(self, action, **kwargs):
            calls.append({"action": action, **kwargs})
            return {"id": "x"}

    monkeypatch.setattr("app.services.audit_service.AuditRepository", lambda: _FakeAudit())
    record_action(
        "CATEGORY_UPDATE",
        _admin(),
        entidad="categoria",
        entidad_id=5,
        antes={"activo": True},
        despues={"valor": object()},
        detalle="categoria_id=5",
    )
    assert len(calls) == 1
    assert calls[0]["action"] == "CATEGORY_UPDATE"
    assert calls[0]["external_auth_id"] == "adm-1"
    assert calls[0]["institucion_id"] == 3
    assert calls[0]["entidad"] == "categoria"
    assert calls[0]["entidad_id"] == 5
    # El objeto no serializable se normaliza a string
    assert isinstance(calls[0]["datos_despues"]["valor"], str)


def test_record_action_best_effort_no_propaga(monkeypatch) -> None:
    class _Boom:
        def log_action(self, action, **kwargs):
            raise RuntimeError("db down")

    monkeypatch.setattr("app.services.audit_service.AuditRepository", lambda: _Boom())
    record_action("DOC_UPLOAD", _admin())  # no debe lanzar


def test_record_action_fail_closed_propaga(monkeypatch) -> None:
    import pytest

    class _Boom:
        def log_action(self, action, **kwargs):
            raise RuntimeError("db down")

    monkeypatch.setattr("app.services.audit_service.AuditRepository", lambda: _Boom())
    with pytest.raises(RuntimeError):
        record_action("BANK_ACTION", _admin(), fail_closed=True)


# --- Filtros y actores ------------------------------------------------------


def _logs() -> list[dict]:
    return [
        {
            "id": "1",
            "mensaje_id": None,
            "conversacion_id": None,
            "accion": "CONFIG_UPDATE",
            "entidad": "config_parametro",
            "entidad_id": "llm_model",
            "external_auth_id": "adm-1",
            "fecha_evaluacion": "2026-10-01T10:00:00Z",
            "observaciones": "clave=llm_model",
        },
        {
            "id": "2",
            "mensaje_id": 9,
            "conversacion_id": 4,
            "accion": None,
            "entidad": None,
            "entidad_id": None,
            "external_auth_id": "stu-1",
            "modelo_ia": "openai/gpt-4o-mini",
            "fecha_evaluacion": "2026-10-05T10:00:00Z",
            "observaciones": "LLM:ok",
        },
    ]


def test_filter_audit_logs_por_accion_entidad_y_tipo() -> None:
    logs = _logs()
    assert [l["id"] for l in filter_audit_logs(logs, accion="config_update")] == ["1"]
    assert [l["id"] for l in filter_audit_logs(logs, entidad="config_parametro")] == ["1"]
    assert [l["id"] for l in filter_audit_logs(logs, entidad_id="llm_model")] == ["1"]
    assert [l["id"] for l in filter_audit_logs(logs, solo_gestion=True)] == ["1"]
    assert [l["id"] for l in filter_audit_logs(logs, solo_gestion=False)] == ["2"]
    assert [l["id"] for l in filter_audit_logs(logs, desde="2026-10-03")] == ["2"]
    assert [l["id"] for l in filter_audit_logs(logs, hasta="2026-10-03")] == ["1"]
    assert [l["id"] for l in filter_audit_logs(logs, modelo="gpt-4o")] == ["2"]
    assert [l["id"] for l in filter_audit_logs(logs, accion="NO_EXISTE")] == []


def test_attach_actors_resuelve_email_y_nombre() -> None:
    class _FakeUsers:
        def list_users(self, institucion_id=None):
            return [{"external_auth_id": "adm-1", "email": "adm@inst.edu", "full_name": "Ana Admin"}]

    enriched = attach_actors(_logs(), users_repository=_FakeUsers())
    assert enriched[0]["actor_email"] == "adm@inst.edu"
    assert enriched[0]["actor_nombre"] == "Ana Admin"
    assert enriched[1]["actor_email"] is None


# --- API --------------------------------------------------------------------


def _make_admin_app(auth: AuthContext, monkeypatch, service) -> FastAPI:
    from app.api.admin.routes import router as admin_router

    app = FastAPI()
    app.include_router(admin_router, prefix="/api/admin")
    app.dependency_overrides[get_auth_context] = lambda: auth
    monkeypatch.setattr("app.api.admin.routes.AuditService", lambda: service)
    return app


class _FakeAuditService:
    def __init__(self, rows):
        self.rows = rows
        self.filters: dict | None = None

    def list_audit_logs(self, auth=None, **filters):
        self.filters = filters
        return filter_audit_logs(self.rows, **filters)


def test_get_audit_pasa_filtros_y_expone_campos_nuevos(monkeypatch) -> None:
    rows = [
        {
            "id": "00000000-0000-0000-0000-000000000001",
            "mensaje_id": None,
            "score_fidelidad": None,
            "score_relevancia": None,
            "score_contexto": None,
            "observaciones": "clave=llm_model",
            "fecha_evaluacion": "2026-10-01T10:00:00Z",
            "accion": "CONFIG_UPDATE",
            "entidad": "config_parametro",
            "entidad_id": "llm_model",
            "external_auth_id": None,
            "datos_antes": {"valor": "a"},
            "datos_despues": {"valor": "b"},
            "ip": "10.0.0.1",
        },
        {
            "id": "00000000-0000-0000-0000-000000000002",
            "mensaje_id": 9,
            "score_fidelidad": 0.9,
            "score_relevancia": 0.9,
            "score_contexto": 0.9,
            "observaciones": "LLM:ok",
            "fecha_evaluacion": "2026-10-05T10:00:00Z",
        },
    ]
    service = _FakeAuditService(rows)
    app = _make_admin_app(_admin(), monkeypatch, service)
    resp = TestClient(app).get("/api/admin/audit?accion=CONFIG_UPDATE&entidad=config_parametro")
    assert resp.status_code == 200
    body = resp.json()
    assert body["pagination"]["total"] == 1
    item = body["items"][0]
    assert item["accion"] == "CONFIG_UPDATE"
    assert item["entidad"] == "config_parametro"
    assert item["entidad_id"] == "llm_model"
    assert item["datos_antes"] == {"valor": "a"}
    assert item["datos_despues"] == {"valor": "b"}
    assert item["ip"] == "10.0.0.1"
    assert service.filters["accion"] == "CONFIG_UPDATE"
    assert service.filters["entidad"] == "config_parametro"


def test_export_audit_incluye_columnas_nuevas(monkeypatch) -> None:
    service = _FakeAuditService(_logs())
    app = _make_admin_app(_admin(), monkeypatch, service)
    resp = TestClient(app).get("/api/admin/audit/export?solo_gestion=true")
    assert resp.status_code == 200
    body = resp.text
    assert "accion" in body
    assert "entidad_id" in body
    assert "CONFIG_UPDATE" in body
    assert "LLM:ok" not in body


# --- Cobertura de acciones que antes no auditaban ---------------------------


def _capture_record_action(monkeypatch, module_path: str) -> list[dict]:
    calls: list[dict] = []

    def fake(action, auth=None, **kwargs):
        calls.append({"action": action, "auth": auth, **kwargs})

    monkeypatch.setattr(module_path, fake)
    return calls


def test_update_config_audita_antes_y_despues(monkeypatch) -> None:
    from app.api.admin.routes import update_config
    from app.schemas.admin import ConfigParamIn

    existing = {
        "id": 1,
        "institucion_id": 3,
        "clave": "llm_model",
        "valor": "modelo-viejo",
        "tipo": "string",
        "editable_desde_dashboard": True,
        "activo": True,
    }

    class FakeConfigRepo:
        def __init__(self, *args, **kwargs):
            pass

        def get_param(self, clave, institucion_id=None):
            return dict(existing)

        def set_param(self, clave, valor, tipo="string", institucion_id=None, descripcion=None):
            return {**existing, "valor": str(valor), "tipo": tipo}

    monkeypatch.setattr("app.repositories.config_repository.ConfigParametersRepository", FakeConfigRepo)
    calls = _capture_record_action(monkeypatch, "app.api.admin.routes.record_action")

    update_config(
        "llm_model",
        ConfigParamIn(clave="llm_model", valor="modelo-nuevo", tipo="string"),
        auth=_admin(),
    )
    assert len(calls) == 1
    call = calls[0]
    assert call["action"] == "CONFIG_UPDATE"
    assert call["entidad"] == "config_parametro"
    assert call["entidad_id"] == "llm_model"
    assert call["antes"]["valor"] == "modelo-viejo"
    assert call["despues"]["valor"] == "modelo-nuevo"


def test_update_smtp_y_send_test_auditan(monkeypatch) -> None:
    from app.api.admin import notifications_routes as nr

    class FakeSvc:
        def update_smtp_config(self, auth, payload):
            return {
                "institucion_id": auth.institucion_id,
                "servidor": payload.servidor,
                "puerto": payload.puerto,
                "cifrado": payload.cifrado,
                "usuario": payload.usuario,
                "correo_remitente": payload.correo_remitente,
                "nombre_remitente": payload.nombre_remitente,
                "timeout_segundos": payload.timeout_segundos,
                "activo": payload.activo,
            }

        def send_test(self, auth, email, asunto, mensaje):
            return {"id": 42, "institucion_id": auth.institucion_id, "tipo": "SYSTEM", "canal": "EMAIL",
                    "destinatario": email, "estado": "SENT"}

    monkeypatch.setattr(nr, "NotificationService", lambda: FakeSvc())
    calls = _capture_record_action(monkeypatch, "app.api.admin.notifications_routes.record_action")
    app = FastAPI()
    app.include_router(nr.router, prefix="/api/admin")
    app.dependency_overrides[get_auth_context] = lambda: _admin()
    client = TestClient(app)

    resp = client.put(
        "/api/admin/smtp",
        json={
            "servidor": "smtp.inst.edu",
            "puerto": 587,
            "cifrado": "STARTTLS",
            "usuario": "u",
            "password": "secreto",
            "correo_remitente": "no-reply@inst.edu",
        },
    )
    assert resp.status_code == 200
    smtp_call = calls[-1]
    assert smtp_call["action"] == "SMTP_UPDATE"
    assert smtp_call["despues"]["password_actualizado"] is True
    assert "secreto" not in str(smtp_call)

    resp = client.post("/api/admin/notifications/send-test", json={"email": "x@inst.edu"})
    assert resp.status_code == 200
    assert calls[-1]["action"] == "NOTIFICATION_SEND_TEST"
    assert calls[-1]["entidad_id"] == 42


def test_email_templates_auditan_create_update_deactivate(monkeypatch) -> None:
    from app.api.admin import email_templates_routes as er

    row = {"id": 1, "institucion_id": 3, "codigo": "WELCOME", "nombre": "Bienvenida",
           "asunto": "Hola", "activo": True}

    class FakeRepo:
        def get_by_id(self, template_id):
            return dict(row)

    class FakeSvc:
        repository = FakeRepo()

        def create(self, auth, payload):
            return {**row, "codigo": payload.codigo}

        def update(self, auth, template_id, payload):
            return {**row, "nombre": payload.nombre}

        def deactivate(self, auth, template_id):
            return {**row, "activo": False}

    monkeypatch.setattr(er, "EmailTemplateService", lambda: FakeSvc())
    calls = _capture_record_action(monkeypatch, "app.api.admin.email_templates_routes.record_action")
    app = FastAPI()
    app.include_router(er.router, prefix="/api/admin")
    app.dependency_overrides[get_auth_context] = lambda: _admin()
    client = TestClient(app)
    payload = {"codigo": "WELCOME", "nombre": "Nueva", "asunto": "Hola"}

    assert client.post("/api/admin/email-templates", json=payload).status_code == 201
    assert client.put("/api/admin/email-templates/1", json=payload).status_code == 200
    assert client.delete("/api/admin/email-templates/1").status_code == 204
    assert [c["action"] for c in calls] == [
        "EMAIL_TEMPLATE_CREATE",
        "EMAIL_TEMPLATE_UPDATE",
        "EMAIL_TEMPLATE_DEACTIVATE",
    ]
    assert calls[1]["antes"]["nombre"] == "Bienvenida"
    assert calls[1]["despues"]["nombre"] == "Nueva"


def test_resolve_escalamiento_audita(monkeypatch) -> None:
    from app.api.admin.routes import router as admin_router
    from app.api.admin import routes as admin_routes

    class FakeHandoff:
        def resolve_escalation(self, notification_id, resolved_by):
            return {
                "id": notification_id,
                "institucion_id": 3,
                "datos": {
                    "motivo": "GUARD",
                    "workflow_estado": "RESOLVED",
                    "resolved_by": resolved_by,
                    "resolved_at": "2026-10-01T00:00:00Z",
                },
                "created_at": "2026-10-01T00:00:00Z",
            }

    monkeypatch.setattr("app.services.handoff_service.HandoffService", lambda: FakeHandoff())
    calls = _capture_record_action(monkeypatch, "app.api.admin.routes.record_action")
    app = FastAPI()
    app.include_router(admin_router, prefix="/api/admin")
    app.dependency_overrides[get_auth_context] = lambda: _admin()
    resp = TestClient(app).post("/api/admin/escalamientos/7/resolve")
    assert resp.status_code == 200
    assert calls[-1]["action"] == "ESCALAMIENTO_RESOLVE"
    assert calls[-1]["entidad_id"] == 7
    assert calls[-1]["despues"]["resolved_by"] == "adm-1"
    assert admin_routes is not None


def test_conversation_hide_audita(monkeypatch) -> None:
    from app.api.conversations import routes as cr

    class FakeSvc:
        def hide_conversation(self, external_auth_id, conversation_id, institucion_id):
            return {"id": conversation_id, "title": "t", "last_interaction": "2026-10-01T00:00:00Z",
                    "fecha_creacion": "2026-10-01T00:00:00Z"}

        def count_messages(self, conversation_id):
            return 2

    monkeypatch.setattr(cr, "ConversationsService", lambda: FakeSvc())
    calls = _capture_record_action(monkeypatch, "app.api.conversations.routes.record_action")
    student = AuthContext(external_auth_id="stu-1", institucion_id=3, tipo_miembro="ESTUDIANTE")
    app = FastAPI()
    app.include_router(cr.router, prefix="/api/conversations")
    app.dependency_overrides[get_auth_context] = lambda: student
    resp = TestClient(app).delete("/api/conversations/11")
    assert resp.status_code == 200
    assert calls[-1]["action"] == "CONVERSATION_HIDE"
    assert calls[-1]["entidad_id"] == 11


def test_put_me_audita(monkeypatch) -> None:
    from app.main import create_app

    class FakeUsersService:
        def update_current_user(self, auth, full_name=None):
            return {
                "external_auth_id": auth.external_auth_id,
                "email": "a@t",
                "full_name": full_name,
                "role": "ADMIN",
                "institucion_id": 3,
                "tipo_miembro": "ADMIN",
                "is_platform_admin": False,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-02T00:00:00Z",
            }

    monkeypatch.setattr("app.main.UsersService", lambda: FakeUsersService())
    calls: list[dict] = []
    monkeypatch.setattr(
        "app.services.audit_service.record_action",
        lambda action, auth=None, **kw: calls.append({"action": action, **kw}),
    )
    app = create_app()
    app.dependency_overrides[get_auth_context] = lambda: _admin()
    resp = TestClient(app).put("/me", json={"full_name": "Nuevo nombre"})
    assert resp.status_code == 200
    assert calls[-1]["action"] == "USER_PROFILE_UPDATE"
    assert calls[-1]["entidad_id"] == "adm-1"


def test_solicitud_acceso_audita(monkeypatch) -> None:
    from app.api.public import routes as pr

    class FakeSolicitudService:
        def crear(self, payload, origen=None):
            return {"id": 5, "estado": "PENDIENTE", "created_at": "2026-10-01T00:00:00Z"}

    monkeypatch.setattr(pr, "SolicitudAccesoService", lambda: FakeSolicitudService())
    monkeypatch.setattr(pr, "_verificar_captcha", lambda payload, request: None)
    calls: list[dict] = []
    monkeypatch.setattr(
        "app.services.audit_service.record_action",
        lambda action, auth=None, **kw: calls.append({"action": action, **kw}),
    )
    app = FastAPI()
    app.include_router(pr.router, prefix="/api/public")
    resp = TestClient(app).post(
        "/api/public/solicitudes-acceso",
        json={
            "institucion_nombre": "Instituto X",
            "persona_contacto": "Nicolás",
            "email": "n@x.edu",
            "consentimiento": True,
        },
    )
    assert resp.status_code == 201
    assert calls[-1]["action"] == "ACCESS_REQUEST_CREATE"
    assert calls[-1]["entidad_id"] == 5
    assert calls[-1]["despues"]["origen"] == "desconocido"
