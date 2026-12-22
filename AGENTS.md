# AGENTS.md

## Proposito

Este repositorio implementa el backend de un asistente academico institucional.
El objetivo no es solo exponer APIs REST, sino evolucionar hacia una arquitectura
modular con RAG, voz, historial permanente, auditoria, versionado documental e
integracion con proveedores externos de IA.

> Pendientes vigentes: [`../PENDIENTES.md`](../PENDIENTES.md). Plan de pruebas: [`../PRUEBAS_PENDIENTES.md`](../PRUEBAS_PENDIENTES.md). No crear listas paralelas en este repo.

Al trabajar en este proyecto, distinguir siempre entre:

- **estado actual implementado**
- **arquitectura objetivo requerida**

No asumir que los mocks actuales satisfacen los requisitos funcionales.

## Estado actual implementado

- **Framework:** FastAPI (Python 3.10+)
- **Entrypoint:** `app/main.py:create_app()`
- **Configuracion:** `pydantic-settings`, lee `.env` desde la raiz del proyecto
- **Auth:** implementado con JWT de Supabase Auth; `get_auth_context()` valida JWT de Supabase (`external_auth_id` = `auth.users.id`), luego `is_active` en `app_users`, luego `institucion_miembros` (`tipo_miembro`, `institucion_id`) y `platform_admins` (`is_platform_admin`); `app_users.role` deprecado; headers delegados (`X-*`) obsoletos; cliente debe enviar `Authorization: Bearer <jwt>`.
- **Configuración institucional (Nivel 2):** `GET/PUT /api/admin/institution` (guard `get_institution_admin_only_auth`, solo ADMIN institucional) permite al admin leer y actualizar los datos de su propia institución (`nombre`, `codigo`, `nombre_comercial`, `email_contacto`, `telefono_contacto`, `direccion`, `ciudad`, `pais`); `null`/cadena vacía limpia campos opcionales, `codigo` duplicado devuelve 409 y cada cambio se audita como `INSTITUTION_UPDATE`. El detalle del alta/edición de instituciones cualesquiera sigue siendo del platform admin vía `/api/platform/institutions`.
- **Persistencia parcial real:** `/me` usa Supabase mediante `UsersService` y `UsersRepository`; tras transición, `get_auth_context()` valida JWT de Supabase (`external_auth_id` = `auth.users.id`) y resuelve membresía institucional.
- **Suscripción en `/me` (bloqueo del panel):** `UserOut` incluye `suscripcion_estado` y `suscripcion_vigente` (helper `app/services/subscription_access.py`: `ACTIVE`/`TRIAL` y `fecha_vencimiento` futura). Solo lo consume el `admin-dashboard` para mostrar `/suscripcion-vencida` (el ADMIN puede pasar a `/billing` a renovar; el `student-module` no se bloquea y el backend no restringe endpoints por suscripción). Campos aditivos en OpenAPI.
- **Stripe / moneda cero-decimal (PYG):** `app/services/stripe_money.py` centraliza `to_stripe_amount`/`from_stripe_amount` (PYG no se multiplica ni divide por 100). `sync-plan`, snapshots de pago y webhooks lo usan. El webhook normaliza `Decimal`/fechas del payload antes de registrar el evento (`_json_safe`), toma el período de suscripción de `items.data[0]` cuando la API no lo trae en el nivel superior, empareja la factura con el pago del checkout cuando no hay `payment_intent`, y escribe historial con el vocabulario válido del CHECK (`ACTIVATED/RENEWED/PLAN_CHANGED/CANCELED/EXPIRED/PAYMENT_FAILED`).
- **Protección de cruzado:** acceso a recurso de otra institución devuelve 404; `app_users.role` no determina acceso institucional.
- **Readiness parcial real:** `/ready` consulta Supabase mediante `SystemService` y `SystemRepository`
- **Persistencia real:** conversaciones, mensajes, documentos, versiones, audio metadata, auditoria, `message_documents` y feedback persisten en Supabase mediante repositories
- **Storage real (Supabase Storage):** archivos subidos guardados en `SUPABASE_STORAGE_BUCKET_DOCUMENTS` y `SUPABASE_STORAGE_BUCKET_AUDIO` con prefijo institucional (`{institucion_id}/documents/`, `{institucion_id}/audio/`), no solo `storage/` local. Metadatos y trazabilidad en Supabase.
- **Billing / Stripe:** endpoints administrativos (`/api/admin/stripe/*`) y webhook (`/api/billing/stripe/webhook`) implementados con integración real a Stripe; persistencia real en Supabase (`suscripciones`, `pagos`, `comprobantes`, `stripe_eventos`); `subscription_data` con metadata institucional; alignment de checks DB (`003_billing_estado_checks.sql`). Al completarse un pago (`invoice.payment_succeeded` o `checkout.session.completed` pagado) se crea el comprobante y se envía un correo de comprobante al `email_contacto` institucional, con idempotencia por comprobante (`payment-receipt-{id}`); si existe una plantilla activa `PAYMENT_RECEIPT` (institucional > global) se usa, si no hay un HTML integrado con importe, moneda, fecha, plan y enlaces de Stripe.
- **Gestión documental:** carga de PDFs, versionado, descarga del PDF original y reindexacion con extraccion/indexacion local o embeddings reales segun `EMBEDDINGS_ENABLED`; categorías con precedencia global/institucional (`categorias.institucion_id` NULL = global; merge para admin institucional, precedencia institucional por nombre case-insensitive; platform admin gestiona solo globales); validación de categoría al crear documento.
- **FASE A-H implementadas:** B (Auth Supabase + RBAC), A (aislamiento multi-institución), D (RAG aislado por institución), E (conversaciones/voz), C (documental con categorías), F (audit/PII) implementada (ver PII/anonimización más abajo), G (billing/Stripe: checkout, suscripción, webhook, persistencia real) completada; H (dashboard) productiva: el Admin Dashboard SPA opera sobre el contrato real; además de los agregados institucionales (`/api/admin/conversations`, 2026-09-20), sin marcado de fase.
- **Modelo SQL objetivo:** `migrations/001_multi_institution.sql`; esquema completo en `all_tables.json`; `tables.sql` (esquema de referencia en la raíz).
- **RAG parcial real:** recuperacion de contexto real en `chat/query` (retrieval de chunks + trazabilidad en `message_documents`); embeddings mediante `OpenAIEmbeddingsClient` y OpenAI directo; generacion/juez via OpenRouter cuando están habilitados; `chat/voice` transcribe con STT OpenRouter y alimenta esa transcripcion al pipeline RAG+LLM (tag `[voice]` en audit); sintetiza respuesta via TTS OpenRouter con degradacion graceful si falla. El upstream de OpenRouter depende del modelo/ruta configurados y no se asume que cambie automáticamente.
- **Gestion documental real parcial:** carga de PDFs, versionado y reindexacion con extraccion/indexacion local o embeddings reales segun `EMBEDDINGS_ENABLED`
- **Procesamiento asincrono:** no implementado; `Celery`/`Redis` aun no existen en el codigo (**fuera de alcance MVP**, decision 2026-09-20m; indexacion/reindex y scripts manuales cubren el flujo)
- **Testing:** existe `tests/` con cobertura en desarrollo para servicios e integraciones criticas

## Arquitectura objetivo

Segun `migrations/001_multi_institution.sql` y `all_tables.json`, el sistema debe evolucionar hacia:

- **RAG desde el inicio:** indexacion documental, embeddings, recuperacion de contexto y prompts contextualizados
- **Persistencia real:** historial permanente, audios, documentos, auditoria, feedback y embeddings
- **Voz real:** almacenamiento de audio, transcripcion STT y respuesta sintetizada TTS
- **Gestion documental:** carga de PDFs, versionado, documento activo y reindexacion
- **IA externa:** integracion con OpenRouter con capacidad de cambiar modelo/proveedor
- **Procesamiento asincrono:** tareas pesadas desacopladas para indexacion, embeddings y voz (**fuera de alcance MVP**, decision 2026-09-20m)
- **Preparacion futura:** evolucion a tiempo real mediante WebSockets/WebRTC

## Invariantes funcionales

Estas reglas deben preservarse aunque la implementacion actual sea parcial:

- Responder solo con informacion institucional y reglamentos academicos
- No responder fuera del dominio academico institucional
- Mantener aislamiento por estudiante; no permitir acceso cruzado entre usuarios
- Conservar historial permanente; ocultar conversaciones no debe borrar registros fisicamente
- Proteger endpoints administrativos con autenticacion delegada y validacion de rol
- Mantener trazabilidad y auditoria de respuestas generadas por IA
- Mantener modulos desacoplados: RAG, voz, IA, historial, usuarios y documentos

## Entrypoint

`app/main.py:create_app()` es el factory principal; no reemplazarlo por una instancia plana de `FastAPI()`.

Run:

```bash
uvicorn app.main:app --reload
```

## Auth (plan multi-institución)

Estado objetivo: autenticación con JWT de Supabase Auth.

- `get_auth_context()` resuelve `external_auth_id` desde `auth.users.id` (campo `sub` del JWT de Supabase), luego valida `is_active` en `app_users`, luego resuelve membresía activa en `institucion_miembros` (`tipo_miembro`, `institucion_id`) y `platform_admins` (`is_platform_admin`).
- `app_users.role` está deprecado como fuente de autorización; no se consulta para permisos institucionales.
- Headers delegados (`X-External-Auth-Id`, `X-User-Type`, etc.) quedan obsoletos; el cliente debe enviar `Authorization: Bearer <jwt>`.
- Separación clara:
  - `institucion_miembros` → administración de la institución (`/api/admin/*`)
  - `platform_admins` → administración global (`/api/platform/*`) implementada; guard `get_platform_admin_auth()`/`require_platform_admin()`; sin bypass
- Regla de acceso cruzado: 404 si el recurso no pertenece a `auth.institucion_id`; el único bypass es `is_platform_admin` para `/platform/*`.

### Deprecación de `app_users.role` (política)

- **Estado:** `app_users.role` está **deprecado**. NO es fuente de autorización (ni institucional ni de plataforma).
- **Reemplazo:** `institucion_miembros.tipo_miembro` (`ADMIN | SECRETARIA | ESTUDIANTE`) para permisos institucionales; `platform_admins.is_platform_admin` para permisos de plataforma.
- **En código:** se sigue escribiendo `role='STUDENT'` al crear un usuario (`users_repository.create_user`, `security.py`) solo por compatibilidad de esquema; no se lee para decidir accesos.
- **En API:** `UserOut.role` se expone mapeado (`_role_out`) por compatibilidad con el frontend; no debe usarse para ocultar/mostrar capacidades.
- **Timeline:** se eliminará de `UserOut`/OpenAPI en una versión futura; no crear dependencias nuevas sobre él.

## Supabase

Configuracion:

- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY` o `SUPABASE_SECRET_KEY`
- `SUPABASE_STORAGE_BUCKET_DOCUMENTS`, default `documents`
- `SUPABASE_STORAGE_BUCKET_AUDIO`, default `audio`

Reglas:

- `app/core/supabase.py:get_supabase_client()` debe seguir siendo el punto central para crear el cliente.
- No instanciar clientes Supabase sueltos en rutas.
- Usar repositories para acceso a Supabase y services para orquestacion.
- Si Supabase no esta configurado, `/ready` devuelve `not_ready`.
- Si Supabase no esta configurado, `/me` puede devolver `503`.

## API actual

Rutas globales:

```text
GET /health
GET /ready
GET /me
PUT /me
```

Rutas expuestas bajo `/api`:

```text
POST   /api/public/solicitudes-acceso
POST   /api/conversations/
GET    /api/conversations/
GET    /api/conversations/{conversation_id}
DELETE /api/conversations/{conversation_id}
GET    /api/conversations/{conversation_id}/messages

POST   /api/chat/query
POST   /api/chat/query/stream
POST   /api/chat/voice
POST   /api/chat/voice/stream
GET    /api/chat/audio/{audio_interaction_id}
POST   /api/chat/feedback

POST   /api/admin/documents
GET    /api/admin/documents
GET    /api/admin/documents/{documento_id}
GET    /api/admin/documents/{documento_id}/download
POST   /api/admin/documents/{documento_id}/versions
DELETE /api/admin/documents/{documento_id}
POST   /api/admin/reindex
GET    /api/admin/audit
GET    /api/admin/audit/export
GET    /api/admin/users
GET    /api/admin/feedback
DELETE /api/admin/feedback/{feedback_id}
GET    /api/admin/metrics
GET    /api/admin/metrics/export
GET    /api/admin/conversations
GET    /api/admin/conversations/{conversation_id}
GET    /api/admin/escalamientos
POST   /api/admin/escalamientos/{notification_id}/resolve

GET    /api/admin/categories
POST   /api/admin/categories
PUT    /api/admin/categories/{categoria_id}
DELETE /api/admin/categories/{categoria_id}

GET    /api/admin/config
PUT    /api/admin/config/{clave}
GET    /api/admin/institution
PUT    /api/admin/institution
GET    /api/admin/smtp
PUT    /api/admin/smtp
GET    /api/admin/notifications
POST   /api/admin/notifications/send-test
GET    /api/admin/email-templates
POST   /api/admin/email-templates
PUT    /api/admin/email-templates/{template_id}
DELETE /api/admin/email-templates/{template_id}

GET    /api/admin/subscription
GET    /api/admin/subscription/history
GET    /api/admin/plan
GET    /api/admin/plans
GET    /api/admin/pagos
GET    /api/admin/comprobantes
GET    /api/admin/comprobantes/export
POST   /api/admin/stripe/checkout
POST   /api/admin/stripe/portal-session
POST   /api/admin/stripe/create-subscription
POST   /api/admin/stripe/cancel-subscription
POST   /api/admin/stripe/reactivate-subscription
POST   /api/admin/stripe/change-plan
POST   /api/admin/stripe/sync-plan
GET    /api/admin/stripe/subscription

POST   /api/billing/stripe/webhook

GET    /api/platform/institutions
GET    /api/platform/institutions/{institucion_id}
POST   /api/platform/institutions
PUT    /api/platform/institutions/{institucion_id}
DELETE /api/platform/institutions/{institucion_id}
GET    /api/platform/institutions/{institucion_id}/members
POST   /api/platform/institutions/{institucion_id}/members
DELETE /api/platform/institutions/{institucion_id}/members/{member_id}
GET    /api/platform/users
POST   /api/platform/users
DELETE /api/platform/users/{external_auth_id}
GET    /api/platform/admins
POST   /api/platform/admins
DELETE /api/platform/admins/{external_auth_id}
GET    /api/platform/metrics
GET    /api/platform/metrics/export
GET    /api/platform/audit
GET    /api/platform/audit/export
GET    /api/platform/plans
POST   /api/platform/plans
PUT    /api/platform/plans/{plan_id}
DELETE /api/platform/plans/{plan_id}
GET    /api/platform/subscriptions
GET    /api/platform/pagos
GET    /api/platform/comprobantes
GET    /api/platform/comprobantes/export
```

Notas:

- La ruta de salud actual es `/health`, no `/api/health`.
- **Endpoint público:** `POST /api/public/solicitudes-acceso` es el único endpoint de negocio sin `Authorization` (formulario público `/solicitar-acceso` del dashboard). Valida consentimiento y correo, usa honeypot (`empresa`) y persiste en `solicitudes_acceso` (estado `PENDIENTE`); avisa por correo a `SOLICITUDES_EMAIL` si está configurado, con fallo suave (la persistencia no depende del envío). Rate limit propio (`/api/public/solicitudes-acceso:5:60`). **Captcha opcional:** con `CAPTCHA_ENABLED=true` valida `captcha_token` contra Cloudflare Turnstile (`CAPTCHA_SECRET_KEY`, `CAPTCHA_VERIFY_URL`) antes de persistir; un token inválido devuelve `400` y la falta de secret `503`. El frontend muestra el widget solo si `VITE_TURNSTILE_SITE_KEY` está configurada. El esquema global de OpenAPI fija `security: [{bearerAuth: []}]`, por eso la ruta lo sobrescribe con `openapi_extra={"security": []}` al no usar dependencia de auth.
- Las rutas antiguas `/api/student/*` ya no son el contrato actual.
- `chat/query` recupera contexto real via RAG (`sources`, `message_documents`, `embedding_model` en audit) cuando `EMBEDDINGS_ENABLED=true` y hay versiones `READY`; cuando `LLM_ENABLED=true` la respuesta es generada por OpenRouter sobre el contexto (fallback controlado si el LLM falla, con sources reales y error en `observaciones`); con `LLM_ENABLED=false` la respuesta text es mock. Con `LLM_HISTORY_ENABLED=true` (default) el prompt incluye los turnos previos de la conversacion (aislados por conversacion/usuario, recortados por token budget), pero el contexto RAG sigue siendo la fuente de verdad. Con `JUDGE_ENABLED=true` (o `config_parametros.judge_enabled`, precedencia institucional > global) cada respuesta generada por el LLM es evaluada con LLM-as-a-Judge (`JudgeService`, `score_fidelidad/relevancia/contexto` 0-1 en `audit_logs`, nota `JUDGE:ok|JUDGE_FAILED`); con `false` no hay llamada extra. El muestreo se controla con `judge_sample_rate` (`config_parametros`, 0.0 interactivo / 1.0 evaluación); si la consulta no cae en la muestra, se registra `JUDGE:skipped_sample`. Los modelos se resuelven por institución: `llm_model` para generación y `judge_model` para el juez (`config_parametros`, precedencia institucional > global > `settings`/.env); el admin institucional puede crear su propio override desde `PUT /api/admin/config/{clave}`. `llm_max_tokens`, temperatura e historial siguen siendo globales.
- `POST /api/chat/regenerate` (S11): regenera la última respuesta del asistente **reemplazándola in-place** (no agrega turno); re-ejecuta RAG+LLM+judge, crea un nuevo `audit_log` y actualiza `message_documents`. Requiere un turno previo (404 si no existe).
- `chat/voice` transcribe real el audio via STT cuando `STT_ENABLED=true` (cliente compatible OpenAI apuntando a `OPENROUTER_BASE_URL` con `OPENROUTER_API_KEY`; endpoint `POST /audio/transcriptions`; modelo configurable `stt_model` (default en `.env`: `openai/whisper-large-v3-turbo` forzado a Groq con `STT_PROVIDER_ONLY=groq`, `STT_PROVIDER_ALLOW_FALLBACKS=false`; `stt_response_format=verbose_json` configurable; el default de config.py sigue siendo `x-ai/grok-stt-1.0` como fallback). El `provider` se envía en `extra_body` como JSON string (multipart OpenRouter). Si `STT_ENABLED=false` la transcripcion es mock. Con `STT_ENABLED=true` la transcripcion se alimenta al mismo pipeline RAG+OpenRouter de `chat/query` (respuesta real, guard de dominio o fallback; tag `[voice]` en `observaciones`); con `STT_ENABLED=false` la respuesta queda mock. Con `TTS_ENABLED=true` la respuesta se sintetiza a audio via `/audio/speech` de OpenRouter (modelo `tts_model` default `hexgrad/kokoro-82m`, voz `tts_voice` default `ef_dora`, formato `tts_response_format`) guardado en `ruta_audio_respuesta`; si TTS falla, degradacion graceful con nota `TTS_FAILED` en `observaciones`.
- `admin/documents` persiste archivos en disco y metadatos en Supabase; si `EMBEDDINGS_ENABLED=false` extrae texto localmente y si esta activo indexa chunks y embeddings.
- `admin/reindex` reindexa versiones activas con `IndexingService`; no es solo un cambio de estado mock.
- `GET /api/admin/config`, `PUT /api/admin/config/{clave}` (configuración operativa institucional + global; `editable_desde_dashboard`; precedencia institucional > global)
- `GET /api/admin/subscription`, `GET /api/admin/plan`, `GET /api/admin/pagos`, `GET /api/admin/comprobantes` (billing lectura, aislamiento por institución)
- `GET /api/platform/institutions`, `GET /api/platform/institutions/{id}`, `GET/POST /api/platform/institutions/{id}/members`, `DELETE /api/platform/institutions/{id}/members/{member_id}`, `GET /api/platform/users`, `GET /api/platform/metrics`, `GET /api/platform/audit`, `GET /api/platform/plans`, `GET /api/platform/subscriptions`, `GET /api/platform/pagos`, `GET /api/platform/comprobantes` (administración global con `require_platform_admin()`)
- `POST/PUT/DELETE /api/platform/institutions[/{id}]` y `POST/PUT/DELETE /api/platform/plans[/{id}]` (CRUD platform admin; delete = soft-deactivate `activo=false`; planes sincronizados con Stripe vía `sync-plan`)
- **Gestión de usuarios y platform admins (`/api/platform`):** `POST /api/platform/users` crea `app_users` (409 si ya existe) con membresía institucional opcional en un solo call (`institucion_id`/`tipo_miembro`); `DELETE /api/platform/users/{external_auth_id}` = desactivación en cascada (soft): `app_users.is_active=false` + membresía activa + `platform_admins`. `GET/POST /api/platform/admins` lista y concede admins de plataforma (upsert soft en `platform_admins`); `DELETE /api/platform/admins/{external_auth_id}` revoca (soft, `is_active=false`). Todos protegidos con `get_platform_admin_auth()`. *Decisión a revisar en el futuro: la creación de usuario incluye la membresía en el mismo call.*
- **Moderación de feedback:** `DELETE /api/admin/feedback/{feedback_id}` oculta (soft) un feedback de la institución del admin (`feedback.is_active=false`, no borrado físico; 404 si no existe o no pertenece a la institución). El listado `GET /api/admin/feedback` excluye inactivos salvo `include_inactive=true` (repo). Migración `migrations/008_feedback_is_active.sql`.
- `admin/users` lista usuarios de Supabase mediante `UsersRepository` (ahora con `institucion_id`, `tipo_miembro`, `is_platform_admin`, `nombre_institucion`).
- `admin/metrics` expone metricas IA agregadas desde `audit_logs` y `message_documents` (outcomes LLM/GUARD/LLM_FAILED, rates, tokens por modelo, avg similarity de retrieval, split voice/text).
- **Granularidad ADMIN vs SECRETARIA (S8):** los endpoints reservados de `/api/admin/*` (billing/Stripe, `/config`, `/users`, `/feedback`) usan `get_institution_admin_only_auth` (`require_institution_admin_strict`: exige rol ADMIN). Los operativos (documentos, categorías, auditoría, métricas, conversaciones, escalamientos) siguen con `get_admin_auth` (ADMIN|SECRETARIA).
- **Auditoría de acciones de gestión (S9):** `AuditRepository.log_action(action, external_auth_id, institucion_id, detalle)` registra en `audit_logs` (con `conversacion_id`/`mensaje_id` NULL) las acciones de gestión: `DOC_UPLOAD/DOC_VERSION/DOC_DEACTIVATE/DOC_REINDEX` (documents_service), `CATEGORY_CREATE/UPDATE/DEACTIVATE` (categories_service), `FEEDBACK_HIDE` (admin_service), `PLATFORM_INSTITUTION_*`, `PLATFORM_MEMBER_*`, `PLATFORM_USER_*`, `PLATFORM_ADMIN_*`, `PLATFORM_PLAN_*` (platform routes), y `BILLING_*` (billing_service: CHECKOUT, CREATE_SUBSCRIPTION, CANCEL, REACTIVATE, CHANGE_PLAN, PORTAL; y BILLING_SYNC_PLAN en la ruta admin). El dashboard muestra la acción (`accion`) cuando `mensaje_id` es NULL. **Migración 017 (`migrations/017_audit_actions.sql`):** `audit_logs` agrega `accion`, `entidad`, `entidad_id`, `datos_antes`/`datos_despues` (jsonb), `ip`, `user_agent`; `AuditRepository.log_action` y `record_action` (audit_service) los completan (IP/UA vía middleware `AuditContextMiddleware`). También auditan `CONFIG_UPDATE` (con antes/después), `SMTP_UPDATE`, `NOTIFICATION_SEND_TEST`, `EMAIL_TEMPLATE_*`, `ESCALAMIENTO_RESOLVE`, `CONVERSATION_CREATE/HIDE`, `USER_PROFILE_UPDATE`, `ACCESS_REQUEST_CREATE`. `GET /api/{admin,platform}/audit` acepta filtros `accion`, `entidad`, `entidad_id`, `solo_gestion`, `desde`, `hasta`, `modelo` y resuelve `actor_email`/`actor_nombre`.
- **Evaluación (S12):** `eval/` incluye los harnesses de Gold Dataset, k6, WER y PII. El 2026-11-08 se ejecutó un A/B real con 25 preguntas emparejadas y Supabase local sintético: juez OFF P50 2.176 ms/P95 3.936 ms; juez ON P50 4.189 ms/P95 7.090 ms, fidelidad 0.996, relevancia 1.0, contexto 1.0. El WER de los 6 audios TTS existentes se completó tras cargar créditos: macro 1.52 % y corpus 1.75 %. La carga local mock cubrió 1/8/50/100 VUs y una corrida sostenida de 240 solicitudes; no demuestra producción. Sigue sin revisión humana ni encuesta de validación. Evidencia versionada: `docs/evidencias/2026-11-08/`; estado y protocolo: `docs/PLAN_VALIDACION_TECNICA.md` y `eval/README.md`.
- **Despliegue (S13):** `Dockerfile` (python:3.12-slim), `.dockerignore`, `docker-compose.yml` (backend + `admin-dashboard`), `.github/workflows/deploy.yml` (publica imagen en GHCR). Archivos en Supabase Storage (sin volumen persistente; el startup crea `storage/`). CORS por env (`CORS_ALLOW_ORIGINS`); rate limit en memoria es por proceso (con varios workers no es global).
- **Backups (S6):** `scripts/backup_db.py` hace `pg_dump` de `DATABASE_URL` a `BACKUP_DIR` (default `backups/`) con retención `BACKUP_RETENTION_DAYS` (default 7). Programar cron diario (ver `docs/BACKUP.md`). Alternativa: backups gestionados/PITR de Supabase.
- `admin/conversations` lista todas las conversaciones de la institución del admin (CU-22, agregado institucional) con paginación (`limit`/`offset`), filtro `include_hidden` y `message_count`/`external_auth_id` por conversación; protegido con `get_admin_auth` (aislamiento por `institucion_id`). `GET /api/admin/conversations/{conversation_id}` devuelve el detalle institucional (mensajes, fuentes y feedback) con el mismo guard; 404 si la conversación pertenece a otra institución.
- **PII/anonimización:** con `PII_ANONYMIZATION_ENABLED=true` (o `config_parametros.pii_anonymization_enabled`, precedencia institucional > global), `chat/query` y `chat/voice` anonimizan la pregunta antes de retrieval/LLM (Presidio NER `pii_nlp_model` default `es_core_news_md` + formatos locales cédula/teléfono + self-PII del perfil; tokens `[PII_TIPO_N]`; mappings en `pii_mappings` con `audit_id` y `expires_at` TTL). La regla de falso positivo `Necesito` está acotada al span exacto y a entidades NER `LOCATION`/`PERSON` en español; no cambia el umbral global. Los formatos locales de cédula cubren tanto el patrón **uruguayo** (`X.XXX.XXX-X`) como el **paraguayo** (6–9 dígitos, con o sin puntos). El texto anonimizado llega al proveedor; el original queda en `contenido_anonimizado`/`pregunta_anonimizada` y en `pii_mappings`. Cuando la política está activa, la respuesta generada se **desanonimiza localmente** (`PiiService.restore`) antes de persistir el mensaje y el audit (nota `DEANON:<n>`; `respuesta_texto` queda restaurada, coherente con `pregunta_original`). Si el detector no esta disponible y la politica esta ON, el flujo falla cerrado (`LLM_UNAVAILABLE_MESSAGE`, observaciones `PII_UNAVAILABLE`, sin llamadas externas). Config: `PII_MAPPING_RETENTION_DAYS` (default 90), `PII_NLP_MODEL`, `PII_LANGUAGE`; purga TTL con `scripts/purge_pii_mappings.py`. Caché de configuración operativa: `CONFIG_CACHE_TTL_SECONDS` (default 300).
- **Derivación a operador humano (escalamiento):** con `HANDOFF_ENABLED=true` (o `config_parametros.handoff_enabled`), cuando la consulta queda fuera de dominio (guard), el LLM falla o se detecta frustración, el sistema crea un escalamiento reutilizando `notificaciones` (`tipo='SYSTEM'`, `canal='IN_APP'`, `destinatario='SECRETARIA'`, `clave_idempotencia='handoff:{audit_id}'`, workflow en `datos` jsonb: `escalamiento`, `motivo`, `resumen`, `conversacion_id`, `mensaje_id`, `audit_id`, `workflow_estado` PENDING/RESOLVED, `resolved_by`, `resolved_at`). Triggers configurables: `handoff_trigger_on_guard` (true), `handoff_trigger_on_llm_failure` (true), `handoff_frustration_enabled` (false, palabras clave). Nota en audit `HANDOFF:<motivo>`. Endpoints admin (staff): `GET /api/admin/escalamientos` (paginado, filtro `estado`) y `POST /api/admin/escalamientos/{notification_id}/resolve`. Migración `migrations/009_judge_handoff_config.sql` (parámetros globales, sin cambios de esquema).
- **Optimización de latencia chat/voz:** `chat/voice` devuelve el audio TTS inline (`audio_base64`/`audio_content_type`) y difiere la persistencia de audio (`audio_interactions` + Storage, secuencial) y escrituras no críticas de chat (`message_documents`, `touch_conversation`) a `BackgroundTasks` (`audio_interaction=null` en la respuesta inicial); en voz el LLM se acota con `LLM_VOICE_MAX_TOKENS` (default 160) e instrucción de brevedad de `LLM_VOICE_MAX_WORDS` (default 40 palabras, primera oración corta) y `TTS_REQUEST_TIMEOUT` default 4.5 s; `ConfigService` comparte caché por proceso (TTL `CONFIG_CACHE_TTL_SECONDS`, default 300 s; invalidación explícita en `PUT /api/admin/config/{clave}`) y carga todas las claves del scope en **una sola query** (`ConfigParametersRepository.list_effective`) la primera vez; los clientes `openai.OpenAI` se reutilizan por proceso vía `app/integrations/openai_pool.py` (keep-alive/TLS); el historial se prefetchea en paralelo con el retrieval. Las subidas de audio (`AudioService`) siguen siendo **secuenciales** (el cliente Supabase/storage3 síncrono compartido no tolera escrituras concurrentes desde threads: `httpx.ReadError Errno 35`), con `ensure_user=False` desde la ruta (el pipeline ya resolvió el usuario) y persistencia fuera del event loop (`run_in_threadpool`). `PII_WARMUP_ON_STARTUP=true` (default) precarga Presidio en startup (~0.5 s) para sacar la carga de la primera consulta.
- **Optimización de latencia de chat (texto):** `migrations/018_create_assistant_turn.sql` crea el RPC `create_assistant_turn` que inserta mensaje ASSISTANT + `audit_logs` + link `audit_id` en una sola ida y vuelta (`MessagesRepository.create_assistant_turn`; si la RPC no existe/falla hay fallback a los 3 inserts secuenciales). `get_auth_context` cachea por proceso la resolución local (app_users activo + membresía + platform_admin + perfil `profile_email`/`profile_full_name`) con `AUTH_CONTEXT_CACHE_TTL_SECONDS` (default 90 s; el JWT se valida en cada request y `/api/platform` invalida el usuario afectado). Verificación local opcional del JWT: si `SUPABASE_JWT_SECRET` (HS256) o `SUPABASE_JWKS_URL` (RS256/ES256 con JWKS cacheado) están definidos se valida sin llamar a Supabase Auth; si no, se mantiene `auth.get_user`. `ChatService._answer_query` ya no repite `users_repository.get_or_create_user` (`user_lookup=0`, usa el perfil de `AuthContext`). `/api/chat/query` y `/api/chat/regenerate` devuelven `Server-Timing` (`auth`, `chat`, `total`). `get_supabase_client()` es **un cliente por thread** (`threading.local`): el cliente Supabase/httpx síncrono HTTP/2 no tolera peticiones concurrentes sobre la misma conexión (`PROTOCOL_ERROR` / `Errno 35`). `ChatService._answer_query` persiste el mensaje USER en paralelo con el retrieval y el historial espera esa persistencia dentro del mismo pool; en voz (`on_answer_ready`) el TTS arranca apenas termina el LLM/desanonimización, solapado con `create_assistant_turn`/auditoría. Voz con modelo propio opcional: `LLM_VOICE_MODEL` (institución > global > `.env`; vacío = usa `llm_model`) y `LLM_VOICE_REASONING_EFFORT` (default `""` sin razonamiento) permiten override solo para `origin="voice"`; actual `.env` lo deja vacío (usa `openai/gpt-oss-20b`). Para reducir el prefill/TTFT de voz (el prompt RAG ronda 700–800 tokens) se acota: `LLM_VOICE_COMPACT_PROMPT=true` usa un system prompt compacto (`VOICE_SYSTEM_PROMPT`), `LLM_VOICE_MAX_CONTEXT_CHUNKS=2` (top chunks usados en fuentes y prompt), `LLM_VOICE_MAX_CHUNK_CHARS=700`, `LLM_VOICE_HISTORY_MAX_TOKENS=300` y `LLM_VOICE_HISTORY_MAX_MESSAGES=2`; el chat de texto mantiene prompt/contexto/historial generales. Fase 2 (`TTS_SENTENCE_STREAMING_ENABLED=true`, requiere `TTS_STREAM_ENABLED=true`): `VoiceTtsSession` detecta la primera oración en los `delta` ya restaurados de PII y la sintetiza mientras el LLM sigue generando; al llegar la respuesta final sintetiza el resto como segundo segmento, emite chunks ordenados y concatena `done.audio_base64` (elimina cabeceras ID3v2 de segmentos posteriores al primero). `TTS_FIRST_SENTENCE_MIN_CHARS` (default 30) evita fragmentar oraciones cortas y `TTS_SEGMENT_MAX_CHARS` (default 350) acota la espera. Con el flag OFF vuelve al segmento único. Caché LRU por proceso de embeddings de consulta (`EMBEDDING_QUERY_CACHE_ENABLED`, TTL `EMBEDDING_QUERY_CACHE_TTL_SECONDS` default 86400, `EMBEDDING_QUERY_CACHE_MAX_ENTRIES` default 500) con clave hash modelo/dimensiones/texto normalizado (sin texto crudo); el retrieval sigue filtrando por institución en cada request y reporta `retrieval_embed_cache_hit`. El historial reduce carga: `POST /api/conversations/details` devuelve en lote conversaciones propias + mensajes + fuentes + feedback (~5 queries fijas); el frontend lo usa con fallback al detalle individual, limita concurrencia y deduplica `loadHistory`; el conteo del listado usa `count_messages_by_conversation_ids`. `handoff` (creación de escalamiento + update audit) también se difiere a background. Timeouts/retries acotados para p95: `LLM_REQUEST_TIMEOUT=20`, `EMBEDDING_REQUEST_TIMEOUT=12` (1 retry), `STT_REQUEST_TIMEOUT=20`, `TTS_REQUEST_TIMEOUT=4.5` (0 retries). Scripts: `scripts/text_latency_report.py`, `scripts/latency_baseline.py`, `scripts/cleanup_orphan_messages.py` (dry-run por defecto), `scripts/tts_benchmark.py` (TTS por longitud/modelo: medido 2026-12-19: `hexgrad/kokoro-82m` ~1,5–2,1 s p50 casi independiente de 50 vs 200 chars -> costo fijo dominante; no conviene partir por frases), `scripts/stt_benchmark.py` (STT por modelo; medición 2026-12-19 sobre 6 audios: `openai/whisper-large-v3-turbo` vía Groq 0 % WER p50 ~0,97 s ~$0,00011; `assemblyai/universal-3-6-pro` 0 % WER ~0,96 s ~$0,00028; `cohere/transcribe-2-nano` 1,75 % WER ~1,0 s ~$0,000028; `qwen/qwen-audio-3.1-asr-flash` 0 % WER ~2,2 s ~$0,000014; actual `.env` usa Whisper Turbo vía Groq). JWKS: si `SUPABASE_JWKS_URL` está set y el token es asimétrico se verifica local; HS256 solo local con `SUPABASE_JWT_SECRET`, si no cae al camino remoto.
- **Streaming de texto y voz (SSE):**
  - `POST /api/chat/query/stream`: eventos `delta`, `warning` (fallo parcial del LLM con `LLM_FAILED_PARTIAL`), `done` (`ChatQueryOut`) y `error`.
  - `POST /api/chat/voice/stream` (multipart igual que `/voice`): mismo consentimiento fail-closed auditable antes de STT/TTS (`400`/`503`); preflight 403/404 antes del stream; eventos `stt` (`transcription`, `transcription_model`, `duration`), `delta` (texto incremental restaurado de PII), `audio_chunk` (`audio` base64 + `content_type`, si TTS SSE está activo), `warning`, `done` (`ChatVoiceOut` con `audio_base64` completo si TTS funcionó) y `error`. TTS: `TTS_MODEL=elevenlabs/eleven-flash-v2.5`, `TTS_VOICE=gD1IexrzCvsXPHUuT0s3` (Sara Martin, voz nativa en español es-US), `TTS_RESPONSE_FORMAT=mp3`, `TTS_STREAM_ENABLED=true`; `OpenAICompatibleTTSClient.synthesize_stream` consume SSE de OpenRouter (`stream_format: "sse"`, eventos `speech.audio.delta/done/error`) con fallback a síntesis no-stream si el modelo no soporta SSE o falla antes del primer chunk; fallo TTS con parcial conserva el audio (`TTS_FAILED_PARTIAL` warning + `TTS_FAILED` audit). Persistencia en background. `voice_stream_timing` agrega `preflight` (total antes de STT) con desglose `preflight_deps` (auth + parseo multipart antes del handler), `preflight_conversation` y `preflight_consent_audio`, además de `total_client`, `time_to_first_audio` (inicio real hasta primer `audio_chunk`), `tts_first_start`, `tts_segments` y `answer_ready_callback`; `chat_timing` agrega `generation_ttft` (primer delta del LLM) y `retrieval_embed_cache_hit`.
  - `ChatService._answer_query` acepta `on_delta`/`prepared_conversation`; `_StreamingPiiRestorer` retiene tokens partidos y restaura antes de emitir. Fallo mid-stream conserva el parcial (`LLM_FAILED_PARTIAL` + `partial=True`, sin retry mid-stream) y se emite `warning` antes de `done`; sin `on_delta` el comportamiento es idéntico al clásico.
  - `OpenRouterLLMClient.chat_completion_stream` usa `stream=true` + `stream_options.include_usage=true`. El frontend consume SSE (`apiStreamRequest`/`askQuestionStream`/`askVoiceStream`), muestra `streamingAnswer`/`streamingTranscription` y `warning` en el mensaje; para audio usa `StreamingAudioQueue` (MediaSource) con los `audio_chunk` recibidos (reproduce progresivamente y suprime el autoplay duplicado del reproductor final; si MediaSource no está soportado o falla, reproduce al completar con `audio_base64`); fallback a `/api/chat/query` o `/api/chat/voice` solo si el endpoint no existe (404/405/501) antes de recibir deltas. Los endpoints JSON clásicos quedan intactos.
- **Diagnóstico de latencia de voz/chat:** `chat/voice` emite `voice_endpoint_timing` (`stages_ms`: `audio_read`, `stt`, `stt_provider`, `chat_pipeline`, `tts`, `tts_provider`, `audio_persistence` con `audio_upload_original`/`audio_upload_response`/`audio_db_insert`, y `meta` de modelos/tamaños/duración), devuelve header `Server-Timing` (expuesto por CORS) y `ChatService` emite `chat_timing` con sub-etapas (`retrieval_embed`, `retrieval_params`, `retrieval_rpc`, `retrieval_post`, `history_build`, `generation_llm`, `generation_overhead`, `pii_engine_load_once`, `pii_restore`, `persist_assistant`, `audit_insert`, `audit_link_and_pii`, `message_documents`, `handoff`, `touch_conversation`). Con `SLOW_STAGE_WARN_MS` (default 2000, `<=0` desactiva) se loguea `WARNING slow_stage operation=... stage=...`; `scripts/voice_latency_report.py` resume p50/p95 por etapa desde los logs.
- **Rate limiting:** token bucket in-memory (`app/core/rate_limit.py`, middleware en `main.py`), exentos `/health` `/ready` y el webhook de Stripe. Configurable vía `RATE_LIMIT_ENABLED`, `RATE_LIMIT_DEFAULT_LIMIT`, `RATE_LIMIT_DEFAULT_WINDOW_SECONDS`, `RATE_LIMIT_RULES` (ver `.env.example`). **Nota:** el bucket es por proceso; con múltiples workers no es un límite global distribuido.
- El contrato para frontend esta documentado en `FRONTEND_API_INTEGRATION.md`.

## Persistencia actual vs objetivo

### Actual

- `/me` lee/crea usuario en Supabase si esta configurado.
- `/ready` verifica parcialmente Supabase, storage y tabla de embeddings.
- Conversaciones, mensajes, audio metadata, documentos, versiones, feedback, auditoria y trazabilidad RAG viven en Supabase.
- Si el proceso reinicia, se conserva el historial persistido; no depende de un `store` en memoria para el dominio principal.
- Los archivos subidos se guardan en Supabase Storage (`documents`/`audio`); `storage/` queda como respaldo local de desarrollo.

### Objetivo

El modelo esperado incluye al menos estas entidades conceptuales:

- usuario
- conversacion
- mensaje
- audio_interaccion
- documento
- documento_version
- document_chunk
- embedding
- mensaje_documento
- feedback
- log_auditoria
- pii_mapping

Usar `migrations/001_multi_institution.sql` y `all_tables.json` como guia funcional (documentos antiguos `requisitos.md`, `modelo_inicial_datos.md` archivados; `borrar/` no existe).

## Estructura relevante

- `app/main.py`: factory FastAPI, rutas globales y startup
- `app/api/router.py`: router principal `/api`
- `app/api/chat/routes.py`: endpoints de chat texto, voz y feedback
- `app/api/conversations/routes.py`: endpoints de conversaciones e historial
- `app/api/admin/routes.py`: endpoints administrativos
- `app/core/config.py`: settings
- `app/core/security.py`: autenticación JWT de Supabase y control de roles
- `app/core/supabase.py`: cliente Supabase centralizado
- `app/repositories/users_repository.py`: acceso a `app_users`
- `app/repositories/system_repository.py`: checks de readiness
- `app/services/users_service.py`: caso de uso de usuario actual
- `app/services/system_service.py`: readiness de sistema
- `app/utils/files.py`: helpers seguros para escritura y rutas
- `FRONTEND_API_INTEGRATION.md`: guia para consumo desde frontend

## Convenciones

- Preferir `from __future__ import annotations` en archivos Python nuevos o modificados.
- Modelos de dominio temporales actuales: `@dataclass`.
- Schemas de entrada/salida: `pydantic.BaseModel`.
- Para escritura de archivos usar `app/utils/files.py`.
- `safe_join()` ya NO existe; los paths se validan con `_validate_bucket_path` en `storage_repository.py` y se generan con `uuid4().hex`.
- Ejecutar `ensure_dir()` antes de escribir en disco.
- El startup crea `storage/`, `storage/audio/` y `storage/documents/`.
- Mantener rutas delgadas; mover orquestacion a services y acceso externo a repositories.
- No mezclar codigo mock con integraciones reales sin marcar claramente la frontera.

## Dependencias

### Actuales

- `fastapi`
- `uvicorn[standard]`
- `python-multipart`
- `pydantic-settings`
- `supabase`
- `openai` (embeddings, STT, TTS y cliente OpenRouter)
- `presidio-analyzer` (detección NER PII) — requiere modelo spaCy: `python -m spacy download es_core_news_md`

### Objetivo futuro

Agregar dependencias solo cuando se implemente realmente la capacidad asociada:

- Celery / Redis (**fuera de alcance MVP**, decision 2026-09-20m)
- observabilidad y metricas ampliadas
- otras librerias de embeddings (hoy `openai` cubre el modelo configurado)

## Prioridades de implementacion

Si vas a extender el sistema, prioriza en este orden:

1. Persistencia real de historial, documentos, auditoria, feedback y audio metadata
2. Gestion documental con versionado real y Supabase Storage
3. Pipeline RAG real con trazabilidad por documentos/chunks usados
4. Integracion real con OpenRouter
5. STT/TTS real para consultas de voz
6. Workers asincronos para tareas pesadas (**fuera de alcance MVP**, decision 2026-09-20m)
7. Observabilidad, metricas y pruebas automatizadas

## Notas para agentes

- No asumir que "funciona" porque exista un endpoint; varios flujos son mocks.
- No introducir una base de datos o librerias grandes sin actualizar dependencias y conectar la capacidad real.
- No romper el aislamiento por `external_auth_id`.
- No convertir el ocultamiento de historial en borrado fisico.
- No responder preguntas fuera del dominio institucional una vez se implemente el flujo IA real.
- No exponer archivos de storage como publicos sin requerimiento explicito.
- No tratar paths de `ruta_audio_original`, `ruta_audio_respuesta` o `ruta_archivo` como URLs descargables.
- Al actualizar contratos de API, mantener sincronizado `FRONTEND_API_INTEGRATION.md`.
