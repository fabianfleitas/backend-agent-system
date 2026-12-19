from __future__ import annotations

import pytest

from typing import Optional

from app.core.security import AuthContext
from app.services.audio_service import AudioService


class FakeAudioRepository:
    def __init__(self, interaction=None) -> None:
        self.interaction = interaction
        self.created = []

    def create_audio_interaction(self, **kwargs):
        self.created.append(kwargs)
        return {"id": 1, **kwargs}

    def get_audio_interaction(self, audio_interaction_id: int, institucion_id: Optional[int] = None):
        if self.interaction and self.interaction.get("id") == audio_interaction_id:
            if institucion_id is not None and self.interaction.get("institucion_id") != institucion_id:
                return None
            return self.interaction
        return None


class FakeStorageRepository:
    def __init__(self, files=None) -> None:
        self.files = files or {}
        self.uploaded = []

    def upload_audio(self, path: str, content: bytes, content_type=None, upsert=False):
        self.uploaded.append((path, content, content_type))
        self.files[path] = content
        return path

    def download_audio(self, path: str) -> bytes:
        return self.files.get(path, b"")


class FakeUsersRepository:
    def get_or_create_user(self, auth: AuthContext):
        return {"id": 1, "external_auth_id": auth.external_auth_id}


def test_audio_service_get_response_audio_success() -> None:
    interaction = {
        "id": 1,
        "external_auth_id": "student-1",
        "institucion_id": 1,
        "ruta_audio_respuesta": "audio/resp.mp3",
    }
    storage = FakeStorageRepository({"audio/resp.mp3": b"MP3-DATA"})
    repo = FakeAudioRepository(interaction)
    service = AudioService(audio_repository=repo, storage_repository=storage, users_repository=FakeUsersRepository())

    auth = AuthContext(external_auth_id="student-1", institucion_id=1, tipo_miembro="ESTUDIANTE", is_platform_admin=False)
    result = service.get_response_audio(1, auth)
    assert result is not None
    data, content_type = result
    assert data == b"MP3-DATA"
    assert content_type == "audio/mpeg"


def test_audio_service_get_response_audio_admin_access() -> None:
    interaction = {
        "id": 1,
        "external_auth_id": "student-1",
        "institucion_id": 1,
        "ruta_audio_respuesta": "audio/resp.wav",
    }
    storage = FakeStorageRepository({"audio/resp.wav": b"WAV-DATA"})
    repo = FakeAudioRepository(interaction)
    service = AudioService(audio_repository=repo, storage_repository=storage, users_repository=FakeUsersRepository())

    admin_auth = AuthContext(external_auth_id="admin-9", institucion_id=1, tipo_miembro="ADMIN", is_platform_admin=False)
    result = service.get_response_audio(1, admin_auth)
    assert result is not None
    data, content_type = result
    assert data == b"WAV-DATA"
    assert content_type == "audio/wav"


def test_audio_service_get_response_audio_isolation_forbidden() -> None:
    interaction = {
        "id": 1,
        "external_auth_id": "student-1",
        "institucion_id": 1,
        "ruta_audio_respuesta": "audio/resp.mp3",
    }
    storage = FakeStorageRepository({"audio/resp.mp3": b"MP3-DATA"})
    repo = FakeAudioRepository(interaction)
    service = AudioService(audio_repository=repo, storage_repository=storage, users_repository=FakeUsersRepository())

    other_auth = AuthContext(external_auth_id="student-2", institucion_id=1, tipo_miembro="ESTUDIANTE", is_platform_admin=False)
    with pytest.raises(PermissionError):
        service.get_response_audio(1, other_auth)


def test_audio_service_get_response_audio_not_found() -> None:
    repo = FakeAudioRepository(None)
    service = AudioService(audio_repository=repo, storage_repository=FakeStorageRepository(), users_repository=FakeUsersRepository())

    auth = AuthContext(external_auth_id="student-1", institucion_id=1, tipo_miembro="ESTUDIANTE", is_platform_admin=False)
    assert service.get_response_audio(999, auth) is None


def _create_interaction(storage, repo, response_audio_bytes: bytes) -> dict:
    service = AudioService(audio_repository=repo, storage_repository=storage, users_repository=FakeUsersRepository())
    auth = AuthContext(external_auth_id="student-1", institucion_id=1, tipo_miembro="ESTUDIANTE", is_platform_admin=False)
    return service.create_audio_interaction(
        auth=auth,
        conversation_id=1,
        message_id=2,
        audio_bytes=b"ORIGINAL",
        source_filename="voice.webm",
        source_content_type="audio/webm",
        transcription="hola",
        response_audio_bytes=response_audio_bytes,
        response_content_type="audio/wav",
    )


def test_audio_service_skips_empty_response_upload() -> None:
    storage = FakeStorageRepository()
    repo = FakeAudioRepository()
    result = _create_interaction(storage, repo, b"")

    assert len(storage.uploaded) == 1
    assert storage.uploaded[0][1] == b"ORIGINAL"
    assert result["ruta_audio_respuesta"] is None


def test_audio_service_uploads_response_when_available() -> None:
    storage = FakeStorageRepository()
    repo = FakeAudioRepository()
    result = _create_interaction(storage, repo, b"MP3-DATA")

    assert len(storage.uploaded) == 2
    assert storage.uploaded[1][1] == b"MP3-DATA"
    assert result["ruta_audio_respuesta"] is not None


def test_audio_service_uploads_sequentially_and_records_timings() -> None:
    order: list[str] = []

    class OrderStorage(FakeStorageRepository):
        def upload_audio(self, path: str, content: bytes, content_type=None, upsert=False):
            order.append(path)
            return super().upload_audio(path, content, content_type, upsert)

    storage = OrderStorage()
    repo = FakeAudioRepository()
    service = AudioService(audio_repository=repo, storage_repository=storage, users_repository=FakeUsersRepository())
    auth = AuthContext(external_auth_id="student-1", institucion_id=1, tipo_miembro="ESTUDIANTE", is_platform_admin=False)
    timings: dict = {}
    service.create_audio_interaction(
        auth=auth,
        conversation_id=1,
        message_id=2,
        audio_bytes=b"ORIGINAL",
        source_filename="voice.webm",
        source_content_type="audio/webm",
        transcription="hola",
        response_audio_bytes=b"RESPONSE",
        response_content_type="audio/mpeg",
        timings=timings,
    )
    assert len(order) == 2
    assert "audio_upload_original" in timings
    assert "audio_upload_response" in timings
    assert "audio_db_insert" in timings


def test_audio_service_skips_user_lookup_when_ensure_user_false() -> None:
    class FailingUsers:
        def get_or_create_user(self, auth):
            raise AssertionError("no debe consultar usuarios")

    service = AudioService(
        audio_repository=FakeAudioRepository(),
        storage_repository=FakeStorageRepository(),
        users_repository=FailingUsers(),  # type: ignore[arg-type]
    )
    auth = AuthContext(external_auth_id="student-1", institucion_id=1, tipo_miembro="ESTUDIANTE", is_platform_admin=False)
    result = service.create_audio_interaction(
        auth=auth,
        conversation_id=1,
        message_id=2,
        audio_bytes=b"ORIGINAL",
        source_filename="voice.webm",
        source_content_type="audio/webm",
        transcription="hola",
        ensure_user=False,
    )
    assert result["id"] == 1
