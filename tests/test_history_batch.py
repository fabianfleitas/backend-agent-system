from __future__ import annotations

from app.core.security import AuthContext
from app.services.conversations_service import ConversationsService


class FakeConvRepo:
    def __init__(self):
        self.calls = []

    def get_conversations_by_ids(self, ids, external_auth_id, institucion_id=None):
        self.calls.append((list(ids), external_auth_id, institucion_id))
        rows = [
            {"id": 1, "title": "Uno", "external_auth_id": external_auth_id, "institucion_id": institucion_id},
            {"id": 2, "title": "Dos", "external_auth_id": external_auth_id, "institucion_id": institucion_id},
            {"id": 3, "title": "Ajeno", "external_auth_id": "otro", "institucion_id": institucion_id},
        ]
        return [r for r in rows if r["id"] in ids and r["external_auth_id"] == external_auth_id]


class FakeMsgRepo:
    def __init__(self):
        self.calls = []

    def get_messages_by_conversation_ids(self, ids):
        self.calls.append(list(ids))
        return {
            1: [
                {"id": 10, "conversacion_id": 1, "rol_mensaje": "USER", "contenido_texto": "p1"},
                {"id": 11, "conversacion_id": 1, "rol_mensaje": "ASSISTANT", "contenido_texto": "r1"},
            ],
            2: [{"id": 20, "conversacion_id": 2, "rol_mensaje": "USER", "contenido_texto": "p2"}],
        }


class FakeMdRepo:
    def __init__(self):
        self.source_calls = []
        self.title_calls = []

    def get_sources_by_message_ids(self, ids):
        self.source_calls.append(list(ids))
        return [{"mensaje_id": 11, "documento_id": 7, "page_number": 2, "similarity_score": 0.9}]

    def get_document_titles(self, ids):
        self.title_calls.append(list(ids))
        return {7: "Reglamento.pdf"}


class FakeFbRepo:
    def __init__(self):
        self.calls = []

    def get_feedback_by_message_ids(self, ids):
        self.calls.append(list(ids))
        return [{"message_id": 11, "rating": 5, "comment": "ok"}]


def test_get_conversations_details_batch_queries_and_filters_foreign():
    conv_repo = FakeConvRepo()
    msg_repo = FakeMsgRepo()
    md_repo = FakeMdRepo()
    fb_repo = FakeFbRepo()
    service = ConversationsService(
        conversations_repository=conv_repo,
        messages_repository=msg_repo,
        message_documents_repository=md_repo,
        feedback_repository=fb_repo,
    )
    auth = AuthContext(external_auth_id="student-1", institucion_id=1, tipo_miembro="ESTUDIANTE")

    result = service.get_conversations_details(auth, [2, 3, 1])

    # Solo devuelve conversaciones propias, respetando el orden pedido.
    assert [item["conversation"]["id"] for item in result] == [2, 1]
    assert len(conv_repo.calls) == 1
    assert len(msg_repo.calls) == 1
    assert len(md_repo.source_calls) == 1
    assert len(fb_repo.calls) == 1
    assert set(md_repo.source_calls[0]) == {10, 11, 20}

    conv1_msgs = result[1]["messages"]
    assert [m["id"] for m in conv1_msgs] == [10, 11]
    assert conv1_msgs[1]["_sources"] == [
        {"document_id": 7, "document": "Reglamento.pdf", "page": 2, "similarity_score": 0.9}
    ]
    assert conv1_msgs[1]["_rating"] == 5
    assert conv1_msgs[1]["_feedback_comment"] == "ok"
