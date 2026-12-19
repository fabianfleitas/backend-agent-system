"""Repositorio de interacciones de audio (tabla `audio_interactions`).

Persiste y recupera los metadatos de las consultas de voz: rutas de los
archivos original/respuesta en Supabase Storage, transcripción, modelo STT,
duración, formato y tamaño. No almacena el binario del audio, solo la
trazabilidad y la referencia institucional.

Regla de aislamiento: toda lectura debe poder filtrar por `institucion_id`
para impedir acceso cruzado entre instituciones (404 en capas superiores).
"""
from __future__ import annotations

from typing import Any, Optional

from app.core.supabase import get_supabase_client


class AudioRepository:
    """Acceso a la tabla `audio_interactions` vía cliente Supabase."""

    def __init__(self, client: Optional[Any] = None) -> None:
        # Permite inyectar un cliente falso en tests; en producción usa el centralizado.
        self.client = client or get_supabase_client()

    def create_audio_interaction(
        self,
        conversation_id: int,
        message_id: int,
        external_auth_id: str,
        ruta_audio_original: str,
        ruta_audio_respuesta: Optional[str],
        transcripcion: Optional[str],
        formato_audio: Optional[str],
        tamano_bytes: Optional[int],
        duracion_segundos: Optional[float] = None,
        transcription_model: Optional[str] = None,
        institucion_id: int = None,
    ) -> dict:
        """Crea un registro de interacción de voz y devuelve la fila insertada.

        Persiste las rutas de Storage (no URLs públicas), la transcripción STT
        y el modelo usado, más `institucion_id` para el aislamiento posterior.
        Lanza excepción de Supabase si el insert falla.
        """
        response = (
            self.client.table("audio_interactions")
            .insert({
                "conversacion_id": conversation_id,
                "mensaje_id": message_id,
                "external_auth_id": external_auth_id,
                "ruta_audio_original": ruta_audio_original,
                "ruta_audio_respuesta": ruta_audio_respuesta,
                "transcripcion": transcripcion,
                "transcription_model": transcription_model,
                "duracion_segundos": duracion_segundos,
                "formato_audio": formato_audio,
                "tamano_bytes": tamano_bytes,
                "institucion_id": institucion_id,
            })
            .execute()
        )
        return response.data[0]

    def get_audio_interaction(self, audio_interaction_id: int, institucion_id: Optional[int] = None) -> Optional[dict]:
        """Obtiene una interacción de audio por id.

        Si se pasa `institucion_id`, aplica filtro de aislamiento institucional
        (una fila de otra institución se comporta como inexistente).
        Retorna la fila o `None` si no existe.
        """
        query = self.client.table("audio_interactions").select("*").eq("id", audio_interaction_id).limit(1)
        # Filtro de aislamiento multi-institución cuando el caller lo exige.
        if institucion_id is not None:
            query = query.eq("institucion_id", institucion_id)
        response = query.execute()
        if response.data:
            return response.data[0]
        return None
