#!/usr/bin/env python3
"""Sube una nueva versión (PDF regenerado desde demo_kb.json) de los documentos
DEMO-001, DEMO-005 y DEMO-007 al Supabase local, vía el endpoint real de
versionado. Reutiliza _make_pdf de eval.seed_demo_kb."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from eval.seed_demo_kb import _make_pdf  # noqa: E402

ROOT = Path(__file__).resolve().parent
DEMO_KB = ROOT / "demo_kb.json"
TARGETS = {"DEMO-001", "DEMO-005", "DEMO-007"}
ADMIN_EID = "seed-admin"
INSTITUCION_ID = 1


def _client():
    from fastapi.testclient import TestClient
    from app.core.security import AuthContext, get_auth_context
    from app.main import create_app

    app = create_app()

    def _override():
        return AuthContext(
            external_auth_id=ADMIN_EID,
            institucion_id=INSTITUCION_ID,
            tipo_miembro="ADMIN",
            is_platform_admin=False,
        )

    app.dependency_overrides[get_auth_context] = _override
    return TestClient(app)


def main() -> int:
    docs = {d["codigo"]: d for d in json.loads(DEMO_KB.read_text(encoding="utf-8"))["documentos"]}
    client = _client()
    listed = client.get("/api/admin/documents?limit=100&offset=0").json()["items"]
    ids = {i["codigo_documento"]: i["id"] for i in listed if i.get("codigo_documento") in TARGETS}
    if set(ids) != TARGETS:
        print(f"Faltan documentos: {TARGETS - set(ids)}")
        return 1
    for codigo, doc_id in sorted(ids.items()):
        doc = docs[codigo]
        pdf = _make_pdf(doc["titulo"], doc["parrafos"])
        resp = client.post(
            f"/api/admin/documents/{doc_id}/versions",
            files={"file": (f"{codigo}_v2.pdf", pdf, "application/pdf")},
        )
        if resp.status_code not in (200, 201):
            print(f"ERROR {codigo}: {resp.status_code} {resp.text[:200]}")
            continue
        body = resp.json()
        print(f"OK {codigo}: doc={doc_id} -> {json.dumps(body)[:180]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
