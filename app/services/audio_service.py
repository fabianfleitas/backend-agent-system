"""Servicio de audios de interacciones de voz (original y respuesta TTS).

Responsabilidades:
- Persistir los archivos de audio en Supabase Storage bajo el prefijo
  institucional `{institucion_id}/audio/` y los metadatos en `audio_interaccion`.
- Servir el audio de respuesta TTS descargándolo del storage con controles de
  acceso.

Invariantes:
- Aislamiento por institución: las rutas de storage llevan el prefijo de la
  institución del auth; un acceso a audio de otra institución retorna `None`
  (la ruta responde 404, no se filtra la existencia).
- Dentro de la misma institución, solo el dueño del audio, un platform admin o
  staff de la institución (ADMIN/SECRETARIA) puede descargarlo; otro usuario
  produce `PermissionError` (403).
- Si TTS falló/está desactivado (`response_audio_bytes` vacío), no se sube un
  archivo vacío y `ruta_audio_respuesta` queda `None`; la descarga devuelve
  `None` en ese caso.
- Los paths no son URLs públicas: se descargan vía repositorio de storage.
"""
from __future__ import annotations

import os
import time
import uuid
from typing import Optional

from app.core.security import AuthContext
from app.repositories.audio_repository import AudioRepository
from app.repositories.storage_repository import StorageRepository
from app.repositories.users_repository import UsersRepository


class AudioService:
    """Orquesta almacenamiento y acceso a audios de interacciones de voz."""

    def __init__(
        self,
        audio_repository: Optional[AudioRepository] = None,
        storage_repository: Optional[StorageRepository] = None,
        users_repository: Optional[UsersRepository] = None,
    ) -> None:
        # Repositorios inyectables para pruebas.
        self.audio_repository = audio_repository or AudioRepository()
        self.storage_repository = storage_repository or StorageRepository()
        self.users_repository = users_repository or UsersRepository()

    def create_audio_interaction(
        self,
        auth: AuthContext,
        conversation_id: int,
        message_id: int,
        audio_bytes: bytes,
        source_filename: Optional[str],
        source_content_type: Optional[str],
        transcription: Optional[str],
        response_audio_bytes: bytes = b"",
        response_content_type: str = "audio/wav",
        transcription_model: Optional[str] = None,
        duracion_segundos: Optional[float] = None,
        timings: Optional[dict] = None,
        ensure_user: bool = True,
    ) -> dict:
        """Sube audios (original y opcionalmente respuesta TTS) y guarda metadata.

        Efectos secundarios:
        - Asegura el usuario en `app_users`.
        - Sube el audio original a Supabase Storage con nombre UUID y extensión
          original, bajo `{institucion_id}/audio/`.
        - Si hay `response_audio_bytes` sube también el audio sintetizado.
        - Inserta la fila de interacción en `audio_interaccion`.

        Retorna:
            La fila creada en `audio_interaccion` (incluye rutas de storage).

        Nota:
            `ruta_audio_original`/`ruta_audio_respuesta` son paths de storage, no
            URLs descargables directamente.
        """
        if ensure_user:
            self.users_repository.get_or_create_user(auth)
        source_ext = os.path.splitext(source_filename or "")[1] or ".bin"
        # Prefijo institucional + UUID evita colisiones y mantiene aislamiento.
        original_path = f"{auth.institucion_id}/audio/{uuid.uuid4().hex}{source_ext}"
        response_ext = _audio_extension(response_content_type)
        response_path = None
        # Las subidas deben ser secuenciales: el cliente Supabase/storage3
        # síncrono compartido no es seguro para escrituras concurrentes desde
        # threads (httpx ReadError / Errno 35 en producción).
        phase_started = time.perf_counter()
        self.storage_repository.upload_audio(
            path=original_path,
            content=audio_bytes,
            content_type=source_content_type,
        )
        if timings is not None:
            timings["audio_upload_original"] = (time.perf_counter() - phase_started) * 1000.0
        # Si TTS falló o está desactivado no subimos un archivo vacío: la ruta de
        # respuesta queda NULL para que GET /chat/audio no devuelva audio roto.
        phase_started = time.perf_counter()
        if response_audio_bytes:
            response_path = f"{auth.institucion_id}/audio/{uuid.uuid4().hex}{response_ext}"
            self.storage_repository.upload_audio(
                path=response_path,
                content=response_audio_bytes,
                content_type=response_content_type,
            )
        if timings is not None:
            timings["audio_upload_response"] = (time.perf_counter() - phase_started) * 1000.0
        phase_started = time.perf_counter()
        created = self.audio_repository.create_audio_interaction(
            conversation_id=conversation_id,
            message_id=message_id,
            external_auth_id=auth.external_auth_id,
            ruta_audio_original=original_path,
            ruta_audio_respuesta=response_path,
            transcripcion=transcription,
            transcription_model=transcription_model,
            formato_audio=source_content_type,
            tamano_bytes=len(audio_bytes),
            duracion_segundos=duracion_segundos,
            institucion_id=auth.institucion_id,
        )
        if timings is not None:
            timings["audio_db_insert"] = (time.perf_counter() - phase_started) * 1000.0
        return created

    def get_audio_interaction(self, audio_interaction_id: int) -> Optional[dict]:
        """Obtiene la metadata de una interacción de audio por id."""
        return self.audio_repository.get_audio_interaction(audio_interaction_id)

    def get_response_audio(
        self,
        audio_interaction_id: int,
        auth: AuthContext,
    ) -> Optional[tuple[bytes, str]]:
        """Descarga el audio de respuesta TTS de una interacción si está autorizado.

        Controles de acceso:
        - Si la interacción no existe para la institución del auth, retorna
          `None` (404 por regla de acceso cruzado).
        - Si la institución no coincide y no es platform admin, retorna `None`
          (404).
        - Si pertenece a otro usuario de la misma institución y el actor no es
          platform admin ni staff (ADMIN/SECRETARIA), lanza `PermissionError`
          (403).
        - Si no hay audio de respuesta (TTS falló) o la descarga falla, retorna
          `None`.

        Retorna:
            Tupla `(audio_bytes, content_type)` o `None`.
        """
        interaction = self.audio_repository.get_audio_interaction(
            audio_interaction_id, institucion_id=auth.institucion_id
        )
        if not interaction:
            # Intento de acceso a recurso de otra institución → 404
            # Verificar si existe con cualquier institución para distinguir 404 vs 403 es opcional;
            # aquí simplificamos: si no aparece con la institución del auth, es 404 (regla cruzado)
            return None
        # Regla 404/403: si institución no coincide y no es superadmin → 404
        # Si institución coincide pero otro usuario → 403 (PermissionError)
        if auth.institucion_id is not None and interaction.get("institucion_id") != auth.institucion_id and not auth.is_platform_admin:
            return None  # 404 acceso cruzado
        # Staff de la misma institución puede revisar audios de usuarios (soporte).
        is_admin_same_inst = (
            auth.tipo_miembro in ("ADMIN", "SECRETARIA")
            and auth.institucion_id is not None
            and interaction.get("institucion_id") == auth.institucion_id
        )
        if interaction.get("external_auth_id") != auth.external_auth_id and not auth.is_platform_admin and not is_admin_same_inst:
            raise PermissionError("No autorizado para acceder a este audio")
        response_path = interaction.get("ruta_audio_respuesta")
        if not response_path:
            # Sin audio TTS (fallo/desactivado): no hay archivo que descargar.
            return None
        try:
            audio_bytes = self.storage_repository.download_audio(response_path)
        except Exception:
            # Fallo de storage se trata como "audio no disponible" (404).
            return None
        if not audio_bytes:
            return None
        content_type = _content_type_from_path(response_path)
        return audio_bytes, content_type


def _content_type_from_path(path: str) -> str:
    """Infiere el MIME de audio a partir de la extensión del path de storage.

    Extensión desconocida cae a `audio/mpeg` por compatibilidad con el formato
    de salida por defecto.
    """
    ext = os.path.splitext(path)[1].lower()
    mapping = {
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".pcm": "audio/pcm",
        ".ogg": "audio/ogg",
        ".aac": "audio/aac",
    }
    return mapping.get(ext, "audio/mpeg")


def _audio_extension(content_type: Optional[str]) -> str:
    """Mapea un MIME de audio a su extensión de archivo (default `.wav`)."""
    mapping = {
        "audio/mpeg": ".mp3",
        "audio/pcm": ".pcm",
        "audio/wav": ".wav",
        "audio/ogg": ".ogg",
        "audio/aac": ".aac",
    }
    return mapping.get(content_type or "", ".wav")
