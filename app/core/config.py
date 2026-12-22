"""Configuración centralizada de la aplicación (pydantic-settings).

Propósito:
- Definir ``Settings`` con todos los parámetros operativos (Supabase, OpenRouter,
  embeddings, STT/TTS, Stripe, SMTP/captcha, rate limiting, RAG, PII, handoff).
- Leer valores desde variables de entorno y desde ``.env`` en la raíz del
  proyecto (``extra="ignore"`` para tolerar variables no declaradas).
- Exponer la instancia global ``settings`` usada por todo el backend.

Reglas/invariantes:
- ``supabase_service_role_key`` acepta ``SUPABASE_SERVICE_ROLE_KEY`` o el alias
  ``SUPABASE_SECRET_KEY``.
- ``supabase_project_url`` normaliza la URL quitando ``/rest/v1`` y ``/`` final;
  ``supabase_configured`` exige URL + service role key.
- Los flags ``*_enabled`` (LLM, embeddings, STT, TTS, judge, handoff, PII,
  captcha, rate limit) son ``False`` por defecto: el sistema degrada a modo
  local/mock si no se habilitan explícitamente.
- Los modelos de LLM/judge pueden sobrescribirse por institución en
  ``config_parametros`` (precedencia institución > global > ``settings``/.env),
  pero los timeouts, reintentos, tokens y temperatura siguen siendo globales.
- ``judge_sample_rate`` protege el SLO de latencia: 0.0 interactivo, 1.0 eval.
"""
from __future__ import annotations

from typing import Optional

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Esquema de configuración tipada cargado de entorno/``.env``."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "backend-agent-system"
    environment: str = "local"
    api_prefix: str = "/api"

    # Umbral (ms) para loggear WARNING `slow_stage` cuando una etapa del
    # pipeline (chat/voz) supera este valor. <= 0 desactiva el aviso.
    slow_stage_warn_ms: float = 2000.0

    # TTL de la caché en memoria de `config_parametros`. Los cambios hechos vía
    # `PUT /api/admin/config/{clave}` invalidan la caché de inmediato; cambios
    # directos en DB tardan hasta este TTL en reflejarse.
    config_cache_ttl_seconds: float = 300.0

    # Verificación local del JWT de Supabase (opcional):
    # - HS256: definir SUPABASE_JWT_SECRET (Project Settings > API > JWT secret).
    # - RS256/ES256: definir SUPABASE_JWKS_URL
    #   (https://<proyecto>.supabase.co/auth/v1/.well-known/jwks.json).
    # Si ninguno está configurado se valida remotamente con auth.get_user.
    supabase_jwt_secret: Optional[str] = None
    supabase_jwks_url: Optional[str] = None
    supabase_jwt_audience: str = "authenticated"
    supabase_jwks_cache_ttl_seconds: float = 3600.0
    supabase_jwks_timeout_seconds: float = 10.0

    # TTL (s) de la resolución de identidad/permisos por `external_auth_id`
    # (app_users + membresía + platform admin). El JWT se sigue validando en
    # Supabase Auth en cada request; este caché evita 3 consultas REST por
    # request. <= 0 desactiva el caché. Bajas/roles tardan hasta este TTL.
    # 90 s cubre sesiones de voz con pausas entre audios (~30 s) sin repetir las 3 queries.
    auth_context_cache_ttl_seconds: float = 90.0

    # CORS (el navegador puede leer Server-Timing para diagnosticar latencia).
    cors_allow_origins: str = "*"
    cors_allow_methods: str = "*"
    cors_allow_headers: str = "*"
    cors_allow_credentials: bool = False

    storage_root: str = "storage"
    storage_audio_dir: str = "storage/audio"
    storage_documents_dir: str = "storage/documents"

    supabase_url: Optional[str] = None
    supabase_service_role_key: Optional[str] = Field(
        default=None,
        # Acepta el nombre nuevo y el legado para compatibilidad de entornos.
        validation_alias=AliasChoices("SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_SECRET_KEY"),
    )
    supabase_jwt_secret: Optional[str] = Field(
        default=None, alias="SUPABASE_JWT_SECRET"
    )
    supabase_storage_bucket_documents: str = "documents"
    supabase_storage_bucket_audio: str = "audio"

    openai_api_key: Optional[str] = None

    stripe_secret_key: Optional[str] = None
    stripe_webhook_secret: Optional[str] = None
    stripe_api_version: str = "2024-06-20"
    stripe_account_id: Optional[str] = None

    openrouter_api_key: Optional[str] = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    llm_model: str = "openai/gpt-oss-20b"
    # Modelo específico para respuestas de voz (vacío = usa llm_model). Permite
    # usar un modelo con streaming incremental real sin cambiar el chat de texto.
    llm_voice_model: str = ""
    # Esfuerzo de razonamiento para el modelo de voz ("" = deshabilitado).
    # Solo se aplica cuando llm_voice_model está definido.
    llm_voice_reasoning_effort: str = ""
    llm_enabled: bool = False
    llm_temperature: float = 0.2
    llm_max_tokens: int = 384
    # Limite de tokens de salida para consultas de voz: respuestas breves se
    # sintetizan mas rapido y son mejores para escuchar.
    llm_voice_max_tokens: int = 160
    # Palabras maximas pedidas al LLM en modo voz (instruccion de brevedad).
    llm_voice_max_words: int = 40
    # Prefill acotado para voz: menos tokens de contexto/historial reducen el
    # TTFT del LLM (el prompt de texto sigue con los valores generales).
    llm_voice_compact_prompt: bool = True
    llm_voice_max_context_chunks: int = 2
    llm_voice_max_chunk_chars: int = 700
    llm_voice_history_max_tokens: int = 300
    llm_voice_history_max_messages: int = 2
    llm_request_timeout: float = 20.0
    llm_max_retries: int = 1
    # Enrutamiento opcional de OpenRouter para generación (coma-separado).
    # Ej.: "Groq" o "Groq,DeepInfra". Vacío = enrutamiento automático.
    llm_provider_order: str = ""
    llm_provider_allow_fallbacks: bool = True
    # Nivel de razonamiento para modelos que lo soportan: low|medium|high.
    llm_reasoning_effort: str = ""

    # Historial conversacional enviado al prompt; acotado por tokens y mensajes
    # para no exceder el presupuesto del modelo.
    llm_history_enabled: bool = True
    llm_history_max_tokens: int = 1500
    llm_history_max_messages: int = 10

    judge_enabled: bool = False
    judge_model: str = "openai/gpt-4o-mini"
    judge_temperature: float = 0.0
    judge_max_tokens: int = 256
    judge_request_timeout: float = 45.0
    # Fracción de consultas interactivas que se evalúan con el juez cuando
    # judge_enabled=true. 0.0 = ninguna (protege el SLO de latencia RNF-05);
    # 1.0 = todas (usar en corridas de evaluación, no en interactivo).
    judge_sample_rate: float = 0.0

    # Derivación a operador humano (escalamientos en notificaciones IN_APP).
    handoff_enabled: bool = False
    handoff_trigger_on_guard: bool = True
    handoff_trigger_on_llm_failure: bool = True
    handoff_frustration_enabled: bool = False
    handoff_frustration_keywords: str = (
        "no me sirve,no entiendo,inútil,mala atención,quej,hablar con alguien,"
        "persona real,operador,secretaría,reclamo"
    )

    # STT (voz → texto) vía cliente compatible OpenAI apuntando a OpenRouter.
    stt_enabled: bool = False
    stt_model: str = "x-ai/grok-stt-1.0"
    stt_response_format: str = "verbose_json"
    # Ruteo OpenRouter para STT: proveedores permitidos (coma-separado, slug
    # p. ej. "groq") y si se permite fallback a otros. Vacío = ruteo automático.
    stt_provider_only: str = ""
    stt_provider_allow_fallbacks: bool = True
    stt_request_timeout: float = 20.0
    stt_max_retries: int = 1

    # TTS (texto → audio) vía endpoint /audio/speech compatible OpenAI.
    tts_enabled: bool = False
    tts_model: str = "hexgrad/kokoro-82m"
    tts_voice: str = "ef_dora"
    tts_response_format: str = "mp3"
    tts_max_input_chars: int = 4000
    tts_request_timeout: float = 4.5
    tts_max_retries: int = 1
    # Si True, `/voice/stream` intenta SSE de TTS (modelos que lo soportan,
    # p. ej. elevenlabs/eleven-flash-v2.5) con fallback a síntesis normal.
    tts_stream_enabled: bool = False
    # Fase 2: arranca TTS con la primera oración mientras el LLM sigue
    # generando; el resto se sintetiza en paralelo. Requiere tts_stream_enabled.
    tts_sentence_streaming_enabled: bool = False
    tts_first_sentence_min_chars: int = 30
    tts_segment_max_chars: int = 350

    # Embeddings OpenAI directos (no vía OpenRouter) para indexación RAG.
    embedding_model: str = "text-embedding-3-small"
    embedding_dimensions: int = 1536
    embeddings_enabled: bool = False
    embedding_batch_size: int = 64
    embedding_max_tokens_per_chunk: int = 8191
    embedding_request_timeout: float = 12.0
    embedding_max_retries: int = 1
    # Caché LRU por proceso de vectores de consulta (clave hash; nunca texto).
    embedding_query_cache_enabled: bool = True
    embedding_query_cache_max_entries: int = 500
    embedding_query_cache_ttl_seconds: float = 86400.0

    # Tamaño de lote al insertar chunks/embeddings en Supabase.
    indexing_insert_batch_size: int = 100

    # Rate limiting en memoria (por proceso). RATE_LIMIT_RULES: "prefijo:limite:ventana".
    rate_limit_enabled: bool = True
    rate_limit_default_limit: int = 300
    rate_limit_default_window_seconds: int = 60
    rate_limit_rules: str = "/api/chat/query:20:60,/api/chat/voice:10:60,/api/chat/feedback:30:60,/api/admin/documents:30:60,/api/admin/reindex:10:60,/api/admin/stripe:10:60,/api/public/solicitudes-acceso:5:60"

    smtp_password: Optional[str] = None

    # Casilla de plataforma que recibe los avisos de solicitudes de acceso y una
    # copia de las notificaciones de pagos (Stripe). Si está vacía se usa
    # `SOLICITUDES_EMAIL` como fallback.
    platform_notifications_email: Optional[str] = None

    # Casilla de plataforma que recibe el aviso de cada solicitud de acceso.
    solicitudes_email: Optional[str] = None

    # Captcha (Cloudflare Turnstile) para el formulario público de solicitudes.
    captcha_enabled: bool = False
    captcha_secret_key: Optional[str] = None
    captcha_verify_url: str = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    captcha_timeout_seconds: float = 5.0

    # Parámetros de retrieval RAG (umbral de similitud y top-k de chunks).
    retrieval_similarity_threshold: float = 0.30
    retrieval_match_count: int = 4

    # Anonimización PII (Presidio NER + formatos locales + self-PII).
    pii_anonymization_enabled: bool = False
    # Calienta el modelo spaCy/Presidio al arrancar para que la primera consulta
    # con PII no pague la carga (~0.5 s). Desactivable para entornos sin memoria.
    pii_warmup_on_startup: bool = True
    pii_mapping_retention_days: int = 90
    pii_nlp_model: str = "es_core_news_md"
    pii_language: str = "es"

    @property
    def supabase_project_url(self) -> Optional[str]:
        """URL base del proyecto Supabase normalizada.

        Recorta espacios, ``/`` finales y el sufijo ``/rest/v1`` que algunos
        entornos incluyen al copiar la URL de la API REST. Retorna ``None`` si
        ``supabase_url`` no está definida.
        """
        if not self.supabase_url:
            return None
        url = self.supabase_url.strip().rstrip("/")
        if url.endswith("/rest/v1"):
            url = url[: -len("/rest/v1")]
        return url

    @property
    def supabase_configured(self) -> bool:
        """True si hay URL de proyecto y service role key para usar Supabase."""
        return bool(self.supabase_project_url and self.supabase_service_role_key)


# Instancia única consumida por módulos del backend; se evalúa al importar.
settings = Settings()
