# Guía de lectura del código

Esta guía acompaña a los comentarios agregados en `app/` y sirve para entender,
navegar y modificar el backend sin ayuda. Complementa a `AGENTS.md` (estado
funcional y contrato) y a `FRONTEND_API_INTEGRATION.md` (contrato HTTP).

## Comandos útiles

```bash
# Levantar la API en local
uvicorn app.main:app --reload

# Correr toda la suite (rápida, no requiere servicios externos: usa mocks/fakes)
python -m pytest

# Correr un módulo de tests puntual
python -m pytest tests/test_cross_tenant_routes.py -q

# Verificar que todo compila
python -m compileall -q app

# Regenerar el snapshot OpenAPI (si cambió el contrato)
python scripts/generate_openapi.py
```

## Arquitectura en una vista

```
HTTP request
   │
   ▼
app/main.py  (middlewares: CORS, rate limit, AuditContext)
   │
   ▼
app/api/**/routes.py   ← ruta delgada: valida entrada, aplica guard de auth, delega
   │                     guards: get_auth_context / get_admin_auth /
   │                             get_institution_admin_only_auth / require_platform_admin
   ▼
app/services/*.py      ← orquestación: reglas de negocio, RAG, IA, billing, auditoría
   │
   ├──▶ app/repositories/*.py  ← único lugar que habla con Supabase/Postgres/Storage
   └──▶ app/integrations/*.py  ← clientes externos: OpenRouter, OpenAI embeddings,
                                  Stripe, PDF (PyMuPDF), STT/TTS
```

Capas de apoyo:

- `app/core/` — configuración (`config.py`), auth y RBAC (`security.py`), cliente
  Supabase central (`supabase.py`), rate limit (`rate_limit.py`), contexto de
  auditoría (`audit_context.py`), logging (`logging.py`).
- `app/schemas/` — modelos Pydantic de entrada/salida (contrato HTTP).
- `app/utils/` — utilidades puras: tokens (`tiktoken`), CSV, archivos.
- `migrations/` — cambios de esquema SQL versionados (`001`…`017`).
- `tests/` — suite con fakes/mocks por servicio; `helpers_cross_tenant.py` para
  probar aislamiento entre instituciones.

Regla de oro de capas: las rutas no acceden a Supabase ni a clientes externos;
los services no conocen detalles de HTTP salvo `AuthContext`; los repositories
no contienen reglas de negocio.

## Orden de lectura recomendado

1. `app/main.py` — factory `create_app()`, middlewares, startup, rutas globales.
2. `app/core/config.py` — todas las variables de entorno y defaults.
3. `app/core/security.py` — `AuthContext`, verificación del JWT de Supabase,
   resolución de membresía y de `platform_admin`, guards de rol.
4. `app/core/supabase.py` y `app/core/rate_limit.py`.
5. `app/api/router.py` y `app/api/chat/routes.py` — ejemplo de ruta delgada.
6. Un repository simple: `app/repositories/users_repository.py`, y su service
   `app/services/users_service.py`.
7. El pipeline central: `app/services/chat_service.py`.
8. Flujo documental: `documents_service.py` → `indexing_service.py` →
   `chunking_service.py` → `embedding_service.py` → `storage_repository.py`.
9. Billing: `billing_service.py` → `stripe_webhook_service.py`.
10. Plataforma: `app/api/platform/routes.py` → `platform_service.py` →
    `institutions_repository.py`.
11. `tables.sql` y `migrations/*.sql` para consolidar el modelo de datos.

## Flujos clave

### 1. Autenticación y autorización

1. El cliente envía `Authorization: Bearer <jwt de Supabase>`.
2. `get_auth_context()` en `app/core/security.py` valida el JWT con Supabase Auth,
   obtiene `external_auth_id = auth.users.id` (`sub`) y resuelve:
   - `app_users.is_active` (si no está activo → 403);
   - membresía activa en `institucion_miembros` → `institucion_id`, `tipo_miembro`;
   - `platform_admins.is_platform_admin`.
3. Guards:
   - `get_auth_context` → cualquier usuario autenticado y activo.
   - `get_admin_auth` → `ADMIN` o `SECRETARIA` de la institución (rutas
     operativas: documentos, categorías, auditoría, métricas, conversaciones,
     escalamientos).
   - `get_institution_admin_only_auth` → solo `ADMIN` (billing/Stripe, config,
     users, feedback).
   - `require_platform_admin` → solo `/api/platform/*`.
4. `app_users.role` está deprecado: se escribe por compatibilidad, no se usa para
   autorizar.

### 2. Consulta de chat con RAG (`POST /api/chat/query`)

`app/api/chat/routes.py` → `ChatService` (`app/services/chat_service.py`):

1. Resuelve/crea conversación (aislada por usuario e institución).
2. Guard de dominio: si la pregunta está fuera del ámbito académico institucional
   responde con `DOMAIN_GUARD_MESSAGE` y, si `handoff` está habilitado, crea un
   escalamiento.
3. PII (si `pii_anonymization_enabled`): `PiiService` anonimiza la pregunta antes
   de retrieval/LLM (`[PII_TIPO_N]`) y guarda mappings con TTL. Si el detector no
   está disponible, el flujo **falla cerrado** (`PII_UNAVAILABLE`, sin llamadas
   externas).
4. Retrieval: `RetrievalService` embebe la consulta y busca chunks con
   `match_document_chunks` filtrando por institución, solo de versiones `READY`.
5. Historial: si `llm_history_enabled`, incluye turnos previos de la conversación
   recortados por token budget (`app/utils/tokens.py`).
6. Generación: `GenerationService` + `OpenRouterClient`. Si el LLM falla, hay
   fallback controlado (respuesta de error, fuentes reales, nota en
   `observaciones`).
7. Judge (`judge_service.py`): evalúa fidelidad/relevancia/contexto según config
   y muestreo (`judge_sample_rate`); deja `JUDGE:ok`, `JUDGE_FAILED` o
   `JUDGE:skipped_sample` en `observaciones`.
8. Desanonimización local antes de persistir (nota `DEANON:<n>`).
9. Persistencia: mensaje, `message_documents` (trazabilidad de fuentes) y
   `audit_logs`. Escalamiento si corresponde (`HANDOFF:<motivo>`).

`POST /api/chat/regenerate` reemplaza la última respuesta in-place reejecutando
el pipeline sobre el mismo turno.

### 3. Voz (`POST /api/chat/voice`)

`transcription_service.py` (STT real si `stt_enabled`, mock si no) alimenta la
misma lógica RAG+LLM que texto (tag `[voice]`). `synthesis_service.py` (TTS si
`tts_enabled`) guarda el audio de respuesta en Supabase Storage; si falla,
degradación graceful con `TTS_FAILED`. Requiere consentimiento explícito.

### 4. Gestión documental

- `POST /api/admin/documents`: sube PDF a Supabase Storage
  (`{institucion_id}/documents/...`), crea `documentos` + `documento_versiones` y
  lanza indexación (`IndexingService`).
- Indexación: `pdf_extractor.py` (PyMuPDF) → `text_cleaner.py` →
  `chunking_service.py` → `embedding_service.py` (real si `embeddings_enabled`,
  local si no) → `chunks_repository` / `embeddings_repository`, estado `READY`.
- `versions`: nueva versión y reindexación; `DELETE` desactiva (soft-delete).
- Cada acción registra auditoría `DOC_UPLOAD`, `DOC_VERSION`,
  `DOC_DEACTIVATE`, `DOC_REINDEX`.

### 5. Billing con Stripe

- `billing_service.py`: checkout, portal, crear/cancelar/reactivar/change-plan,
  sync-plan. Registra `BILLING_*` en auditoría.
- `stripe_webhook_service.py`: valida el evento (la ruta no tiene rate limit ni
  auth de usuario), deduplica en `stripe_eventos` y procesa
  `invoice.payment_succeeded`, `checkout.session.completed`,
  `customer.subscription.*`, etc. Actualiza `suscripciones`, `pagos` y crea
  `comprobantes`. El recibo se envía una sola vez (idempotencia
  `payment-receipt-{id}`) usando plantilla `PAYMENT_RECEIPT` si existe o un HTML
  integrado.

### 6. Configuración operativa

`config_service.py` + `config_repository.py`: cada parámetro puede ser global
(`institucion_id` NULL) o por institución; la precedencia es **institución >
global > `.env` (`settings`)**. El admin institucional puede crear overrides
propios vía `PUT /api/admin/config/{clave}`; los globales los gestiona el
platform admin. Cambios auditados como `CONFIG_UPDATE` con antes/después.

### 7. Plataforma (`/api/platform/*`)

Solo `platform_admin`. CRUD de instituciones, miembros, usuarios, admins de
plataforma, planes (sincronizados con Stripe), lectura de suscripciones, pagos,
comprobantes, métricas y auditoría global. Todas las acciones de gestión se
registran con `PLATFORM_*`.

## Invariantes que no se deben romper

1. **Aislamiento multi-institución:** todo recurso se filtra por
   `institucion_id`; acceder a un recurso de otra institución devuelve **404**.
2. **No borrado físico:** ocultar conversaciones o feedback es soft-delete
   (`is_active=false`); los registros se conservan.
3. **Auth por JWT de Supabase:** no reintroducir headers delegados `X-*` ni usar
   `app_users.role` para permisos.
4. **Rutas delgadas:** lógica de negocio en services, acceso a datos en
   repositories, clientes externos en integrations.
5. **Trazabilidad IA:** toda respuesta generada deja auditoría y
   `message_documents` cuando hubo RAG.
6. **PII fail-closed:** con la política activa, si el detector no está
   disponible no se llama a proveedores externos.
7. **Idempotencia:** webhooks Stripe (por evento), comprobantes
   (`payment-receipt-{id}`), notificaciones y handoff (`clave_idempotencia`).
8. **Contrato sincronizado:** al cambiar endpoints o schemas, actualizar
   `openapi.current.json` y `FRONTEND_API_INTEGRATION.md`.

## Recetario: dónde tocar según lo que quieras hacer

| Quiero… | Archivos a mirar/modificar |
|---|---|
| Agregar un endpoint | `app/api/**/routes.py` (ruta + guard + docstring), schema en `app/schemas/`, orquestación en `app/services/`, acceso en `app/repositories/`, test en `tests/` |
| Agregar un parámetro de configuración | `app/core/config.py`, `config_service.py` / `config_repository.py`, migración seed si aplica, `tests/` |
| Agregar una tabla o columna | nueva `migrations/0NN_*.sql`, `tables.sql`/`all_tables.json` como referencia, repository correspondiente |
| Cambiar el modelo LLM o juez | `config_parametros` (`llm_model`, `judge_model`) vía `/api/admin/config/{clave}` o migración; resolución en `generation_service.py` / `judge_service.py` |
| Cambiar el prompt RAG | `app/services/generation_service.py` (armado de mensajes/contexto) |
| Tocar chunking o retrieval | `chunking_service.py`, `embedding_service.py`, `retrieval_service.py`, `retrieval_repository.py` |
| Cambiar reglas de anonimización PII | `pii_service.py`, `pii_repository.py`; tests `test_pii_*` |
| Agregar un evento/estado de Stripe | `stripe_webhook_service.py`, `billing_repository.py`, `stripe_events_repository.py`, tests `test_stripe_*` |
| Cambiar emails/plantillas | `email_template_service.py`, `notification_service.py`, repositorios asociados |
| Cambiar permisos de un endpoint | guard en `app/core/security.py` y en la ruta; tests `test_roles.py`, `test_admin_role_granularity.py` |
| Probar aislamiento entre instituciones | `tests/helpers_cross_tenant.py` + `tests/test_cross_tenant_*.py` |

## Convenciones de código y comentarios

- `from __future__ import annotations` al inicio de cada módulo (el docstring de
  módulo va antes).
- Schemas con Pydantic; modelos internos con `@dataclass`.
- Escritura de archivos con `app/utils/files.py`; paths de Storage validados en
  `storage_repository.py`.
- Comentarios: el docstring de módulo explica propósito e invariantes; el de
  función, contrato y efectos secundarios; los comentarios inline explican el
  **por qué** (seguridad, fallbacks, idempotencia, precedencia), no el qué.
- Para cambios en el contrato público, actualizar `FRONTEND_API_INTEGRATION.md`
  y `openapi.current.json`.

## Verificación de cambios

- `python -m pytest` (suite completa, ~432 tests, no necesita red).
- `tests/test_openapi_contract.py` valida el contrato expuesto.
- `eval/` contiene harnesses de evaluación (Gold Dataset, k6, WER, PII) y
  `docs/PLAN_VALIDACION_TECNICA.md` el protocolo y últimas evidencias.
