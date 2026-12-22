# Guia de integracion para Frontend

Este documento resume los cambios que el frontend debe contemplar para consumir correctamente las salidas actuales del backend.

El backend ya mezcla persistencia real con degradaciones controladas. El contrato HTTP expone conversaciones separadas, chat, voz, auditoria, documentos, usuarios, metricas y trazabilidad RAG; lo que cambia por flag es si la respuesta sale de retrieval + OpenRouter, de STT/TTS o de un fallback mock.

## Base URL

Por defecto, todas las rutas de negocio usan el prefijo:

```text
/api
```

Rutas globales fuera de `/api`:

```text
GET /health
GET /ready
GET /me
```

## Headers requeridos

Todos los endpoints de negocio y `/me` dependen de autenticacion con JWT de Supabase Auth (`Authorization: Bearer <jwt>`).

El frontend debe enviar siempre:

```http
Authorization: Bearer <jwt_de_supabase>
```

Headers opcionales:

```http
Authorization: Bearer <jwt>

Reglas de auth:
- `Authorization: Bearer <jwt>` obligatorio (JWT de Supabase Auth).
- `tipo_miembro` (`ESTUDIANTE`/`ADMIN`/`SECRETARIA`) resuelto desde `institucion_miembros`.
- `is_platform_admin` resuelto desde `platform_admins`.
- `app_users.role` deprecado; no se consulta.
```

Reglas importantes:

- Si falta `Authorization: Bearer <jwt>`, el backend responde `401`.
- Los endpoints administrativos (`/api/admin/*`) requieren `tipo_miembro` de `ADMIN` o `SECRETARIA` en `institucion_miembros` (o `is_platform_admin=true` para `/api/platform/*`). `app_users.role` está deprecado como fuente de autorización.
- `SECRETARIA` se devuelve al frontend como role `STAFF` en las respuestas.
- No usar JWT propio contra este backend mientras siga activa la autenticacion delegada.

## Cambios principales para el frontend

Las rutas de alumno anteriores ya no son el contrato principal. El frontend debe migrar a estos modulos:

```text
/api/conversations
/api/chat
/api/admin
```

Mapeo recomendado:

| Antes | Ahora |
| --- | --- |
| `POST /api/student/query` | `POST /api/chat/query` |
| `POST /api/student/voice-query` | `POST /api/chat/voice` |
| `GET /api/student/history` | `GET /api/conversations` |
| `PATCH /api/student/history/{id}/hide` | `DELETE /api/conversations/{conversation_id}` |
| `GET /api/health` | `GET /health` |

Nota: aunque la ruta use nombres en ingles, algunos campos de respuesta todavia conservan nombres del modelo inicial en espanol, como `conversacion_id`, `rol_mensaje` y `contenido_texto`.

## Formato de paginacion

Los listados paginados responden siempre:

```json
{
  "items": [],
  "pagination": {
    "total": 0,
    "limit": 20,
    "offset": 0
  }
}
```

El frontend debe leer datos desde `items`, no desde la raiz de la respuesta.

Endpoints paginados:

```text
GET /api/conversations
GET /api/admin/conversations
GET /api/admin/documents
GET /api/admin/audit
GET /api/admin/users
```

Query params:

```text
limit: 1..100, default 20
offset: >=0, default 0
```

## Conversaciones

### Crear conversacion

```http
POST /api/conversations
```

Respuesta `201`:

```json
{
  "id": 1,
  "title": "Conversacion 2026-06-12 15:30:00",
  "messages": []
}
```

El frontend debe crear una conversacion antes de enviar mensajes a `/api/chat/query` o `/api/chat/voice`.

### Listar conversaciones

```http
GET /api/conversations?limit=20&offset=0&include_hidden=false
```

Respuesta:

```json
{
  "items": [
    {
      "id": 1,
      "title": "Conversacion 2026-06-12 15:30:00",
      "last_interaction": "2026-06-12T18:30:00.000000Z",
      "message_count": 2
    }
  ],
  "pagination": {
    "total": 1,
    "limit": 20,
    "offset": 0
  }
}
```

### Detalle de conversaciones en lote (historial)

```http
POST /api/conversations/details
Body: { "conversation_ids": [1, 2, 3] }
Respuesta: Lista de ConversationDetailOut (`id`, `title`, `messages[]` con `sources`, `rating`, `feedback_comment`)
```

Resuelve en ~5 queries totales conversaciones + mensajes + fuentes + feedback (reemplaza el N+1 de pedir `GET /api/conversations/{id}` por cada item). Solo devuelve conversaciones propias de la institución; las ajenas/inexistentes se omiten y el orden sigue al de `conversation_ids`. El endpoint individual `GET /api/conversations/{id}` se mantiene.

### Listar conversaciones institucionales (admin)

```http
GET /api/admin/conversations?limit=20&offset=0&include_hidden=false
```

Agrega todas las conversaciones de la institucion del admin autenticado (`tipo_miembro`
`ADMIN`/`SECRETARIA` o `is_platform_admin=true` con membresia). Cada item incluye
`external_auth_id` del dueño de la conversacion.

Respuesta:

```json
{
  "items": [
    {
      "id": 2,
      "title": "Consultas de admisiones",
      "last_interaction": "2026-09-20T15:00:00.000000Z",
      "message_count": 5,
      "external_auth_id": "user-abc123"
    }
  ],
  "pagination": {
    "total": 1,
    "limit": 20,
    "offset": 0
  }
}
```

Nota: `GET /api/conversations` lista solo las del usuario autenticado; el agregado
institucional usa `GET /api/admin/conversations` (CU-22).

### Obtener detalle institucional (admin)

```http
GET /api/admin/conversations/{conversation_id}
```

Devuelve el detalle de una conversación de la institución del admin autenticado
(`ADMIN`/`SECRETARIA`). Responde `404` si la conversación no existe o pertenece a
otra institución. Incluye `external_auth_id` para que el frontend distinga las
conversaciones propias; el ocultamiento (`DELETE /api/conversations/{id}`) sigue
siendo exclusivo del dueño.

Respuesta:

```json
{
  "id": 2,
  "title": "Consultas de admisiones",
  "external_auth_id": "user-abc123",
  "messages": []
}
```

### Obtener detalle

```http
GET /api/conversations/{conversation_id}
```

Respuesta:

```json
{
  "id": 1,
  "title": "Conversacion 2026-06-12 15:30:00",
  "messages": [
    {
      "id": 1,
      "conversacion_id": 1,
      "rol_mensaje": "USER",
      "contenido_texto": "Consulta del estudiante",
      "proveedor_ia": null,
      "modelo_ia": null,
      "temperatura": null,
      "tokens_input": null,
      "tokens_output": null,
      "tiempo_respuesta_ms": null,
      "fecha_envio": "2026-06-12T18:30:00.000000Z",
      "audit_id": null,
      "sources": [],
      "rating": null,
      "feedback_comment": null
    }
  ]
}
```

Nota: `sources` (documentos recuperados: `[{document_id, document, page, similarity_score}]`),
`rating` (1-5) y `feedback_comment` se llenan en `GET /api/conversations/{id}` y
`GET /api/conversations/{id}/messages` a partir de `message_documents` y `feedback`.
Solo los mensajes `ASSISTANT` con RAG real llevan `sources`.

Roles esperados en mensajes:

```text
USER
ASSISTANT
```

Para renderizar chat:

- Usar `rol_mensaje` para decidir alineacion/estilo.
- Usar `contenido_texto` como texto visible del mensaje.
- Usar `fecha_envio` para orden temporal.
- Los metadatos IA (`proveedor_ia`, `modelo_ia`, tokens, tiempos, `audit_id`) normalmente aparecen solo en mensajes `ASSISTANT`.

### Ocultar conversacion

```http
DELETE /api/conversations/{conversation_id}
```

Esto no borra fisicamente la conversacion; solo la oculta para el usuario.

Respuesta:

```json
{
  "id": 1,
  "title": "Conversacion 2026-06-12 15:30:00",
  "last_interaction": "2026-06-12T18:35:00.000000Z",
  "message_count": 2
}
```

Para volver a listar conversaciones ocultas:

```http
GET /api/conversations?include_hidden=true
```

## Chat de texto

```http
POST /api/chat/query
Content-Type: application/json
```

Body:

```json
{
  "conversation_id": 1,
  "message": "Cuales son los requisitos para regularizar una materia?"
}
```

Respuesta:

```json
{
  "response": "Según el artículo del reglamento académico, la matrícula requiere que el estudiante cumpla con la documentación vigente. Para más detalle, ver Artículo 5 del Reglamento Académico (página 2).",
  "conversation_id": 1,
  "sources": [
    {
      "document_id": 7,
      "document": "Reglamento Academico.pdf",
      "page": 3,
      "similarity_score": 0.87
    },
    {
      "document_id": 7,
      "document": "Reglamento Academico.pdf",
      "page": 4,
      "similarity_score": 0.71
    }
  ],
  "audit_id": "6b0f9f86-8f2c-4c49-9d3d-3a9f5bb0a2d1",
  "user_message": {
    "id": 10,
    "conversacion_id": 1,
    "rol_mensaje": "USER",
    "contenido_texto": "Cuales son los requisitos para regularizar una materia?",
    "proveedor_ia": null,
    "modelo_ia": null,
    "temperatura": null,
    "tokens_input": null,
    "tokens_output": null,
    "tiempo_respuesta_ms": null,
    "fecha_envio": "2026-06-12T18:30:00.000000Z",
    "audit_id": null
  },
  "assistant_message": {
    "id": 11,
    "conversacion_id": 1,
    "rol_mensaje": "ASSISTANT",
    "contenido_texto": "Según el artículo del reglamento académico, la matrícula requiere que el estudiante cumpla con la documentación vigente.",
    "proveedor_ia": "OpenRouter",
    "modelo_ia": "openai/gpt-4o-mini",
    "temperatura": 0.2,
    "tokens_input": 310,
    "tokens_output": 120,
    "tiempo_respuesta_ms": 2100.0,
    "fecha_envio": "2026-06-12T18:30:01.000000Z",
    "audit_id": "6b0f9f86-8f2c-4c49-9d3d-3a9f5bb0a2d1"
  }
}
```

Cuando hay contexto sobre el umbral de similitud (`EMBEDDINGS_ENABLED=true` y versiones `READY`
indexadas), `sources` contiene los fragmentos recuperados del RAG: `document_id`, `document`
(titulo del documento), `page` y `similarity_score` reales. Esos mismos fragmentos se persisten
en la tabla `message_documents` (trazabilidad) y `audit_logs.embedding_model` registra el modelo
de embedding usado.

Comportamiento de la respuesta según configuracion:

- **Anonimización PII** (flag interno, sin cambio de contrato): cuando
  `PII_ANONYMIZATION_ENABLED=true`, el backend anonimiza la pregunta antes de enviarla al
  retrieval/LLM; la `response` devuelta es funcionalmente identica (misma fuente de verdad RAG).
  El frontend no necesita cambios: el contrato de `chat/query`/`chat/voice` es el mismo. Si el
  detector PII no esta disponible con la politica activa, la respuesta es el fallback controlado
  ("No fue posible generar la respuesta en este momento") con `sources` vacio.

- **`LLM_ENABLED=true` y contexto recuperado**: `response` es la respuesta real generada por
  OpenRouter (groundeada en el contexto recuperado, con citas de articulo/pagina). En `assistant_message`
  y `audit_logs` quedan `modelo_ia`, `tokens_input` y `tokens_output` reales. `proveedor_ia=OpenRouter`.
- **`LLM_ENABLED=true` y el LLM falla**: `response` es el fallback controlado y `sources` sigue
  conteniendo los fragmentos reales recuperados, que se persisten en `message_documents`. El error
  queda registrado en `audit_logs.observaciones` con prefijo `LLM_FAILED:`. `tokens_input` y
  `tokens_output` son `null` (no hubo consumo real).
- **`LLM_ENABLED=false`** (rollout controlado) y contexto recuperado: `response` es un mock que
  describe los fragmentos recuperados (`MOCK: Recuperé N fragmentos relevantes...`) con `sources`
  reales y `modelo_ia=mock-retrieval`.
- **Sin contexto recuperado**: `response` es el guard de dominio y `sources` vacio (el LLM nunca
  se invoca en este caso).

Si no se recupera ningun fragmento sobre el umbral, la respuesta es el guard de dominio y
`sources` vacio:

```json
{
  "response": "No tengo información institucional suficiente para responder esa consulta. Por favor, reformule su pregunta dentro del ámbito académico institucional.",
  "sources": []
}
```

Si `EMBEDDINGS_ENABLED=false` o el pipeline de retrieval falla, la respuesta es un mock clasico
(`MOCK: Recibi tu consulta institucional: ...`) con `sources` vacio. El fallback controlado por
fallo del LLM es:

```json
{
  "response": "No fue posible generar la respuesta en este momento. Intenta nuevamente.",
  "sources": []
}
```

> Nota: `sources` en este caso contiene los fragmentos reales recuperados (no estan vacios si los
> hubo); el bloque anterior solo ilustra el mensaje de respuesta.

Consideraciones para UI:

- Mostrar `response` como respuesta inmediata del asistente.
- Mostrar `sources` como fuentes/citas cuando existan (recuperacion RAG real).
- Si `response` es el guard de dominio y `sources` esta vacio, mostrar que no hay informacion institucional suficiente para esa consulta.
- Si `response` es el fallback controlado ("No fue posible generar la respuesta en este momento"), mostrar el mensaje y opcionalmente una accion de "reintentar".
- Guardar `audit_id` si luego se enviara feedback.
- Usar `conversation_id`, `user_message` y `assistant_message` para actualizar el store inmediatamente sin esperar un refresh del historial.
- Despues de enviar un mensaje, opcionalmente se puede refrescar `GET /api/conversations/{conversation_id}` para reconciliar historial completo.
- Si `conversation_id` no pertenece al usuario autenticado, el backend responde `404`.

#### Memoria de conversacion

Con `LLM_HISTORY_ENABLED=true` (default), el backend incluye en el prompt del LLM los turnos
previos de la conversacion (usuario y asistente) para entender referencias de seguimiento
(pronombres, "eso", "lo anterior"). La memoria:

- Esta **aislada por conversacion y por usuario** (solo usa mensajes de la conversacion que envio el usuario).
- Se recorta por presupuesto de tokens (`LLM_HISTORY_MAX_TOKENS`, default 1500) y por cantidad de mensajes (`LLM_HISTORY_MAX_MESSAGES`, default 10), conservando los mas recientes.
- Los mensajes de fallo controlado ("No fue posible generar la respuesta...") no entran en el historial.
- El contexto institucional recuperado (RAG) sigue siendo la fuente de verdad; el historial solo se usa para entender el seguimiento.

#### Regenerar respuesta (S11)

Reemplaza la última respuesta del asistente **in-place** (no agrega un turno). Requiere un turno previo.

```http
POST /api/chat/regenerate
Content-Type: application/json
```

Body: `{ "conversation_id": 1 }`

Respuesta: `{ "response", "sources", "audit_id", "conversation_id", "assistant_message" }` (el `assistant_message` actualizado; el frontend debe **reemplazar** el último mensaje del asistente en el estado local).

- `404` si no existe la conversación o no hay turno previo (USUARIO + ASISTENTE).
- Con `judge_enabled=true` se generan nuevos `score_*` en el `audit_log` correspondiente.

## Chat de texto en streaming (SSE)

```http
POST /api/chat/query/stream
Content-Type: application/json
Authorization: Bearer <jwt>
Body: { "conversation_id": 1, "message": "¿Requisitos de matrícula?" }
```

Respuesta `200` con `Content-Type: text/event-stream` (mismo auth/aislamiento/errores 403/404 que `/api/chat/query`; el preflight responde el status HTTP real antes de abrir el stream):

```text
: stream-open

event: delta
data: {"text":"Según el reglamento, "}

event: done
data: {"response":"...","sources":[...],"audit_id":"uuid","conversation_id":1,"user_message":{...},"assistant_message":{...}}

event: error
data: {"detail":"...","status":500}
```

- `delta`: texto incremental (ya desanonimizado si PII está activo); la concatenación de todos los `delta` coincide con `done.response`. Si el pipeline no usa LLM (guard/mock/PII fail-closed), se emite `done.response` como un único `delta`.
- `warning` (opcional): `{"code":"LLM_FAILED_PARTIAL","detail":"..."}` cuando el LLM se cortó tras emitir texto; el `done` conserva el parcial.
- `done`: mismo payload que `POST /api/chat/query`; la persistencia (RPC `create_assistant_turn`, auditoría, fuentes, handoff) es equivalente al flujo no-stream.
- Fallo mid-stream del LLM: se conserva el parcial emitido (`LLM_FAILED_PARTIAL` en observaciones) y se emite `error`/`done` con lo persistido.
- El frontend usa este endpoint automáticamente para consultas de texto, muestra la respuesta mientras llega y cae a `/api/chat/query` si el backend no soporta streaming (404/405/501) antes del primer delta. El endpoint JSON clásico sigue disponible sin cambios; voz/audio no usan streaming.

## Chat por voz en streaming (SSE)

```http
POST /api/chat/voice/stream?conversation_id=1
Content-Type: multipart/form-data

audio: File
consent_external_processing: true
```

Mismo consentimiento fail-closed (`400` sin consentimiento, `503` si no se puede auditar `VOICE_EXTERNAL_PROCESSING_CONSENT` antes de STT/TTS) y preflight `403/404` antes de abrir el stream. Eventos:

```text
: stream-open

event: stt
data: {"transcription":"...","transcription_model":"...","duration":3.9}

event: delta
data: {"text":"Según el reglamento, "}

event: audio_chunk
data: {"audio":"<base64 mp3>","content_type":"audio/mpeg"}   (solo si TTS streaming SSE está activo)

event: warning
data: {"code":"LLM_FAILED_PARTIAL","detail":"..."}   (solo si el LLM se cortó con parcial)

event: done
data: {"response":"...","transcription":"...","sources":[...],"audio_base64":"...","audio_content_type":"audio/mpeg","audio_interaction":null,"audit_id":"...","conversation_id":1,"user_message":{...},"assistant_message":{...}}

event: error
data: {"detail":"...","status":503}
```

- `stt` llega al terminar la transcripción; `delta` mientras el LLM responde (texto ya restaurado de PII); si `TTS_STREAM_ENABLED=true` y el modelo soporta SSE (p. ej. `elevenlabs/eleven-flash-v2.5` con `gD1IexrzCvsXPHUuT0s3`, voz nativa en español es-US), `audio_chunk` llega progresivamente durante la síntesis TTS y `done` incluye igualmente `audio_base64` completo para compatibilidad/repetición; con otros modelos hay fallback automático a síntesis normal (sin `audio_chunk`). Con `TTS_SENTENCE_STREAMING_ENABLED=true` (y `TTS_STREAM_ENABLED=true`) el primer `audio_chunk` puede llegar durante los `delta` (la primera oración se sintetiza mientras el LLM sigue generando); el resto se sintetiza como segundo segmento y los chunks/`audio_base64` se entregan siempre en orden y concatenados. El contrato SSE no cambia. `done` se emite tras TTS y programa la persistencia de audio en background.
- Si TTS falla: `done` sin `audio_base64` y `TTS_FAILED` en `observaciones` (degradación graceful).
- Si STT falla: `error` con `status=503` (HTTP ya es 200 por el stream), sin llamar al chat.
- El frontend muestra la transcripción y la respuesta incremental, y cae a `/api/chat/voice` si el endpoint no existe (404/405/501) antes del primer delta. El endpoint JSON clásico sigue disponible.

## Chat por voz

```http
POST /api/chat/voice?conversation_id=1
Content-Type: multipart/form-data
```

Form data:

```text
audio: File
consent_external_processing: true
```

El frontend debe solicitar consentimiento explícito antes de grabar/enviar voz. Este consentimiento cubre tanto el envío del audio al proveedor STT como el envío del texto de respuesta al proveedor TTS. Si falta o es `false`, el endpoint responde `400` sin invocar proveedores. La aceptación se registra en `audit_logs` como `VOICE_EXTERNAL_PROCESSING_CONSENT`; si no se puede registrar, la solicitud falla cerrada y no se invocan proveedores.

Respuesta:

```json
{
  "response": "Según el reglamento académico, para matricularse el estudiante debe cumplir con la documentación vigente. Ver Artículo 5 del Reglamento Académico (página 2).",
  "conversation_id": 1,
  "sources": [
    {
      "document_id": 7,
      "document": "Reglamento Academico.pdf",
      "page": 3,
      "similarity_score": 0.87
    }
  ],
  "transcription": "¿Cuáles son los requisitos para matricularme?",
  "audio_base64": "SUQzBAAAAA... (bytes TTS en base64; null si TTS falló/deshabilitado)",
  "audio_content_type": "audio/mpeg",
  "audio_interaction": null,
  "audit_id": "6b0f9f86-8f2c-4c49-9d3d-3a9f5bb0a2d1",
  "user_message": {
    "id": 2,
    "conversacion_id": 1,
    "rol_mensaje": "USER",
    "contenido_texto": "¿Cuáles son los requisitos para matricularme?",
    "proveedor_ia": null,
    "modelo_ia": null,
    "temperatura": null,
    "tokens_input": null,
    "tokens_output": null,
    "tiempo_respuesta_ms": null,
    "fecha_envio": "2026-06-12T18:30:00.000000Z",
    "audit_id": null
  },
  "assistant_message": {
    "id": 3,
    "conversacion_id": 1,
    "rol_mensaje": "ASSISTANT",
    "contenido_texto": "Según el reglamento académico, para matricularse el estudiante debe cumplir con la documentación vigente.",
    "proveedor_ia": "OpenRouter",
    "modelo_ia": "openai/gpt-4o-mini",
    "temperatura": 0.2,
    "tokens_input": 310,
    "tokens_output": 120,
    "tiempo_respuesta_ms": 2100.0,
    "fecha_envio": "2026-06-12T18:30:01.000000Z",
    "audit_id": "6b0f9f86-8f2c-4c49-9d3d-3a9f5bb0a2d1"
  }
}
```

Cuando `STT_ENABLED=true` (y el proveedor configurado responde), `transcription` contiene el texto real
transcrito del audio y se alimenta al mismo pipeline RAG + OpenRouter del chat de texto.
El audio TTS viaja en `audio_base64` + `audio_content_type` para que el frontend lo reproduzca
directamente (Blob) sin un segundo request; `audio_interaction` es `null` porque la persistencia de
audio (Storage + fila `audio_interactions`) se ejecuta en background después de la respuesta
(`voice_audio_persistence_timing` en logs). Una vez persistida, `GET /api/chat/audio/{id}` sigue
disponible (p. ej. tras recargar el historial).
Para voz, el pipeline acota la respuesta (`LLM_VOICE_MAX_TOKENS`, default 160) y agrega una
instrucción de brevedad para acelerar la síntesis; con `TTS_REQUEST_TIMEOUT=3` (default) si TTS
tarda más se degrada a texto con `TTS_FAILED`.
- **`LLM_ENABLED=true` y contexto recuperado**: `response` es la respuesta real generada por
  OpenRouter y `sources` contiene los fragmentos RAG recuperados (se persisten en
  `message_documents`).
- **Sin contexto recuperado**: `response` es el guard de dominio y `sources` vacio.
- **El LLM falla**: `response` es el fallback controlado y `sources` reales.
- La auditoria registra el origen con el sufijo `[voice]` en `observaciones`.

Si `STT_ENABLED=false`, la transcripcion y la respuesta son mock. Si el STT falla con
`STT_ENABLED=true`, el endpoint responde `503` con detalle "No fue posible transcribir el audio.
Intenta nuevamente."

Consideraciones para UI:

- `transcription` es el texto transcripto que puede mostrarse como mensaje del usuario.
- `response` es el texto de respuesta del asistente.
- Usar `conversation_id`, `user_message` y `assistant_message` para actualizar el store inmediatamente despues del envio.
- `ruta_audio_respuesta` apunta al audio sintetizado (mp3) en Supabase Storage cuando `TTS_ENABLED=true` y la sintesis tuvo exito; si TTS esta deshabilitado o fallo, el archivo de respuesta queda vacio y el `response` de texto sigue siendo valido.
- No asumir que `ruta_audio_original` o `ruta_audio_respuesta` son URLs publicas descargables; actualmente son rutas internas de storage.
- Si el backend responde `503`, mostrar el mensaje de que no fue posible transcribir y ofrecer reintentar.

#### Sintesis de voz (TTS)

Con `TTS_ENABLED=true`, la respuesta del asistente se sintetiza a audio (modelo `tts_model`, por
Valores por defecto del codigo: `tts_model=hexgrad/kokoro-82m` con voz `ef_dora` (español
femenino); el `.env` del proyecto usa `elevenlabs/eleven-flash-v2.5` con la voz nativa es-US
`gD1IexrzCvsXPHUuT0s3` (Sara Martin) y formato mp3, apuntando a `POST /api/v1/audio/speech` de OpenRouter y se almacena en `audio_interactions.ruta_audio_respuesta`.
Si la sintesis falla, la respuesta degrada con graceful: se devuelve el `response` de texto, el
audio de respuesta queda vacio, se registra `WARNING` y se anota `TTS_FAILED` en
`audit_logs.observaciones`.

### Diagnóstico de latencia de voz

La respuesta de `POST /api/chat/voice` incluye el header `Server-Timing` (expuesto por CORS)
con el desglose en milisegundos: `audio_read`, `stt`, `chat`, `tts`, `store` y `total`.
En el navegador se ve en DevTools > Network > respuesta > Timing de la request; el tiempo de
descarga posterior de `GET /api/chat/audio/{id}` no está incluido y debe medirse aparte.

En logs del backend cada consulta deja `voice_endpoint_timing` (stages + metadata de STT/TTS)
y `chat_timing` (sub-etapas: `retrieval_embed`, `retrieval_rpc`, `generation_llm`,
`generation_overhead`, `judge`, `persist_assistant`, `audit_insert`, etc.).
Con `SLOW_STAGE_WARN_MS` (default `2000`, `<=0` desactiva) se emite
`slow_stage operation=... stage=... elapsed_ms=...` en `WARNING` cuando una etapa supera el umbral.
`chat_endpoint_timing` (con `total_ms` y `service_timings_ms` por etapa; `persist_turn_rpc` cuando aplica el RPC `create_assistant_turn`). El endpoint `/api/chat/query` y `/api/chat/regenerate` devuelve header `Server-Timing` (`auth`, `chat`, `total`) visible en DevTools.
Resumen de percentiles desde un log: `python scripts/voice_latency_report.py backend.log`.

## Reproducción de audio (Descarga autenticada)

Para reproducir el audio de respuesta generado en `/api/chat/voice`, el frontend debe consumir el endpoint autenticado:

```http
GET /api/chat/audio/{audio_interaction_id}
Authorization: Bearer <jwt>
X-User-Type: ADMIN/SECRETARIA (deprecado; backend resuelve tipo_miembro)
X-External-Auth-Id: usr_ext_12345 (deprecado; backend usa sub del JWT)
```

Respuesta exitosa:
- `Status`: `200 OK`
- `Content-Type`: `audio/mpeg` (o `audio/wav` según el formato generado)
- `Content-Disposition`: `inline`
- `Body`: Stream binario de los bytes del audio.

Errores:
- `401 Unauthorized`: Falta `Authorization` / JWT de Supabase inválido, o `app_users.is_active=false`.
- `403 Forbidden`: Usuario sin institución activa (`institucion_miembros` faltante) o `tipo_miembro` insuficiente.
- `404 Not Found`: Recurso inexistente o pertenece a otra institución (acceso cruzado).
- `403 Forbidden`: El audio pertenece a otra conversación/usuario (aislamiento por estudiante).
- `404 Not Found`: No existe la interacción o no se generó archivo de audio.

Ejemplo de consumo en Frontend:
```ts
async function getAudioBlobUrl(audioInteractionId: number): Promise<string> {
  const response = await fetch(`/api/chat/audio/${audioInteractionId}`, {
      'Authorization': 'Bearer ' + tokenSupabase,
      // El backend resuelve tipo_miembro desde institucion_miembros; no enviar X-User-Type
    },
  });
  if (!response.ok) {
    throw new Error('Error al descargar audio');
  }
  const blob = await response.blob();
  return URL.createObjectURL(blob);
}
```

## Feedback de respuestas

```http
POST /api/chat/feedback
Content-Type: application/json
```

Body:

```json
{
  "message_id": 2,
  "rating": 5,
  "comment": "Respuesta util",
  "audit_id": "6b0f9f86-8f2c-4c49-9d3d-3a9f5bb0a2d1"
}
```

Respuesta:

```json
{
  "id": 1,
  "message_id": 2,
  "rating": 5,
  "comment": "Respuesta util",
  "audit_id": "6b0f9f86-8f2c-4c49-9d3d-3a9f5bb0a2d1",
  "created_at": "2026-06-12T18:31:00.000000Z"
}
```

Validaciones:

- `rating` debe estar entre `1` y `5`.
- `audit_id` debe ser UUID.
- El backend valida ownership del `message_id`; si no pertenece al usuario autenticado responde `404`.

## Validacion end-to-end recomendada

Secuencia sugerida para validar integracion con el modulo de estudiante:

1. Obtener JWT de Supabase Auth (`supabase.auth.signIn` / `getSession`). El backend resuelve `external_auth_id` desde `sub` del JWT (campo `auth.users.id`).
2. El backend valida `is_active` en `app_users`, luego resuelve `institucion_id` y `tipo_miembro` en `institucion_miembros` (o `is_platform_admin` en `platform_admins`). No se confía en headers del cliente.
3. Crear conversacion con `POST /api/conversations`.
4. Enviar texto con `POST /api/chat/query` y actualizar el store usando `conversation_id`, `user_message` y `assistant_message`.
5. Enviar voz con `POST /api/chat/voice?conversation_id=...` usando `multipart/form-data`.
6. Refrescar historial con `GET /api/conversations/{conversation_id}` para reconciliar mensajes persistidos.
7. Listar conversaciones con `GET /api/conversations?include_hidden=false`.
8. Enviar feedback sobre el `assistant_message.id` recibido.

Resultados esperados:

- La conversacion debe quedar persistida en Supabase.
- Los mensajes `USER` y `ASSISTANT` deben aparecer en detalle de conversacion.
- `audit_id` debe existir en respuestas del asistente.
- En voz, `audio_interaction` debe registrar rutas internas en bucket `audio`.
- Si el alumno consulta una conversacion ajena, el backend debe responder `404`.

## Usuario actual

```http
GET /me
```

Respuesta:

```json
{
  "external_auth_id": "user-123",
  "email": "usuario@institucion.edu",
  "full_name": "Usuario Ejemplo",
  "role": "STUDENT",
  "institucion_id": 1,
  "tipo_miembro": "ESTUDIANTE",
  "is_platform_admin": false,
  "nombre_institucion": "Institución Ejemplo",
  "suscripcion_estado": "ACTIVE",
  "suscripcion_vigente": true,
  "created_at": "2026-06-12T18:30:00.000000Z",
  "updated_at": "2026-06-12T18:30:00.000000Z"
}
```

- `suscripcion_estado` / `suscripcion_vigente`: estado de la suscripción más reciente de la institución del usuario (`ACTIVE`/`TRIAL` y `fecha_vencimiento` futura ⇒ `suscripcion_vigente=true`; `EXPIRED`/`CANCELLED`/`SUSPENDED`/`PENDING_PAYMENT` o sin suscripción ⇒ `false`). Sin membresía institucional: `null`/`false`.
- Lo usa **solo el admin-dashboard** para bloquear el panel cuando la suscripción está vencida (el `student-module` no consulta estos campos y sigue operativo). El backend no restringe endpoints por suscripción.

Roles devueltos:

```text
STUDENT
STAFF
ADMIN
```

### Editar perfil

```http
PUT /me
```

Request: `{ "full_name": "Nuevo nombre" }` (`UserUpdateIn`).

- Solo `full_name` es editable; `email`/`role`/membresía no se modifican por este endpoint.
- Respuesta: `UserOut` actualizado.

## Solicitud pública de acceso (sin autenticación)

Único endpoint de negocio que **no** requiere `Authorization`. Se usa desde el formulario público `/solicitar-acceso` del dashboard, cuando el solicitante todavía no tiene cuenta.

```http
POST /api/public/solicitudes-acceso
Content-Type: application/json
```

Request (`SolicitudAccesoIn`):

```json
{
  "institucion_nombre": "Universidad Ejemplo",
  "persona_contacto": "Ana Pérez",
  "email": "ana@ejemplo.edu.py",
  "telefono": "+595981000000",
  "cantidad_usuarios_estimada": 1200,
  "perfil_solicitado": "ADMINISTRACION",
  "mensaje": "Necesitamos habilitar el panel para secretaría.",
  "consentimiento": true,
  "empresa": "",
  "captcha_token": "token-de-turnstile"
}
```

Campos:

- Obligatorios: `institucion_nombre` (2–160), `persona_contacto` (2–120), `email` (formato válido), `consentimiento` (debe ser `true`).
- Opcionales: `telefono` (≤40), `cantidad_usuarios_estimada` (1–1.000.000), `perfil_solicitado` (`ADMINISTRACION` | `SECRETARIA` | `ESTUDIANTE` | `A_CONFIRMAR`), `mensaje` (≤2000), `captcha_token` (≤4096, token de Cloudflare Turnstile).
- `empresa` es un **campo trampa** (honeypot): debe enviarse siempre vacío. Si llega con contenido, el backend responde `201` igual pero **no persiste nada**, para no dar pistas al bot.
- `captcha_token` solo es obligatorio cuando el backend tiene `CAPTCHA_ENABLED=true`; en ese caso se valida antes de persistir la solicitud.

Respuesta `201` (`SolicitudAccesoOut`): `{ "id": 3, "estado": "PENDIENTE", "created_at": "..." }`. No devuelve datos personales.

Errores:

- `400`: captcha inválido o ausente (`CAPTCHA_ENABLED=true`).
- `422`: validación (falta consentimiento, correo inválido, campos fuera de rango, perfil desconocido).
- `429`: rate limit (5 solicitudes por minuto por IP). Respeta `Retry-After`.
- `503`: captcha habilitado sin `CAPTCHA_SECRET_KEY` o proveedor no disponible.

Notas de integración:

- El cliente **no debe enviar** `Authorization`; es el único endpoint del contrato sin JWT.
- No usar el cliente HTTP autenticado del dashboard (falla si no hay sesión). Usar un cliente público sin credenciales y sin cierre de sesión ante `401`.
- La solicitud queda en `solicitudes_acceso` con `estado='PENDIENTE'` y se avisa por correo a `SOLICITUDES_EMAIL` si está configurado. El fallo de correo no afecta la respuesta.

## Administracion

Todos los endpoints de esta seccion requieren:

```http
Authorization: Bearer <jwt>
# Admin institucional: tipo_miembro = ADMIN / SECRETARIA en institucion_miembros
```

o:

```http
Authorization: Bearer <jwt>
# Secretaria: tipo_miembro = SECRETARIA (STAFF) en institucion_miembros
```

### Subir documento

```http
POST /api/admin/documents
Content-Type: multipart/form-data
```

Form data:

```text
file: File
titulo: string
descripcion: string opcional
categoria_id: number opcional
codigo_documento: string opcional
```

Respuesta:

```json
{
  "document": {
    "id": 1,
    "categoria_id": null,
    "codigo_documento": "REG-001",
    "titulo": "Reglamento Academico",
    "descripcion": "Documento institucional",
    "activo": true,
    "fecha_creacion": "2026-06-12T18:30:00.000000Z",
    "version_activa": {
      "id": 1,
      "documento_id": 1,
      "numero_version": 1,
      "ruta_archivo": "storage/documents/archivo.pdf",
      "status": "PENDING",
      "es_version_activa": true,
      "total_chunks": 0,
      "embedding_model": null,
      "fecha_carga": "2026-06-12T18:30:00.000000Z",
      "indexed_at": null,
      "cargado_por_external_auth_id": "admin-123"
    }
  },
  "version": {
    "id": 1,
    "documento_id": 1,
    "numero_version": 1,
    "ruta_archivo": "storage/documents/archivo.pdf",
    "status": "PENDING",
    "es_version_activa": true,
    "total_chunks": 0,
    "embedding_model": null,
    "fecha_carga": "2026-06-12T18:30:00.000000Z",
    "indexed_at": null,
    "cargado_por_external_auth_id": "admin-123"
  }
}
```

Estados posibles de documentos:

```text
PENDING
PROCESSING
READY
FAILED
```

Hoy la subida deja la version en `PENDING`.

### Descargar PDF original

```http
GET /api/admin/documents/{documento_id}/download
```

Devuelve el binario del PDF de la **version activa** (sin exponer `ruta_archivo`), aislado por institución (404 si el documento no pertenece a la institución o no tiene version activa). Headers:

- `Content-Type`: `application/pdf` (o el MIME de la version)
- `Content-Disposition`: `attachment; filename="<original_filename>.pdf"`
- `Content-Length`

Consumo desde el frontend con `responseType: 'blob'` (ver `src/lib/download.ts` y `exportCsv`).

### Listar documentos

```http
GET /api/admin/documents?limit=20&offset=0
```

Respuesta paginada con `DocumentOut` dentro de `items`.

### Ver detalle de documento

```http
GET /api/admin/documents/{documento_id}
```

Respuesta con todas las versiones del documento:

```json
{
  "id": 1,
  "categoria_id": 1,
  "codigo_documento": "REG-001",
  "titulo": "Reglamento Academico",
  "descripcion": "Documento institucional",
  "activo": true,
  "fecha_creacion": "2026-06-12T18:30:00.000000Z",
  "versiones": [
    {
      "id": 2,
      "documento_id": 1,
      "numero_version": 2,
      "ruta_archivo": "storage/documents/abc123.pdf",
      "status": "PENDING",
      "es_version_activa": true,
      "total_chunks": 0,
      "embedding_model": null,
      "fecha_carga": "2026-06-13T10:30:00.000000Z",
      "indexed_at": null,
      "cargado_por_external_auth_id": "admin-123"
    },
    {
      "id": 1,
      "documento_id": 1,
      "numero_version": 1,
      "ruta_archivo": "storage/documents/def456.pdf",
      "status": "READY",
      "es_version_activa": false,
      "total_chunks": 0,
      "embedding_model": null,
      "fecha_carga": "2026-06-12T18:30:00.000000Z",
      "indexed_at": "2026-06-12T18:35:00.000000Z",
      "cargado_por_external_auth_id": "admin-123"
    }
  ]
}
```

El campo `versiones` lista todas las versiones del documento ordenadas por `numero_version` descendente. La version activa se identifica con `es_version_activa: true`.

### Subir nueva version de documento

```http
POST /api/admin/documents/{documento_id}/versions
Content-Type: multipart/form-data
```

Form data:

```text
file: File
```

Respuesta `201`:

```json
{
  "document": {
    "id": 1,
    "categoria_id": 1,
    "codigo_documento": "REG-001",
    "titulo": "Reglamento Academico",
    "descripcion": "Documento institucional",
    "activo": true,
    "fecha_creacion": "2026-06-12T18:30:00.000000Z",
    "version_activa": {
      "id": 2,
      "documento_id": 1,
      "numero_version": 2,
      "ruta_archivo": "storage/documents/abc123.pdf",
      "status": "PENDING",
      "es_version_activa": true,
      "total_chunks": 0,
      "embedding_model": null,
      "fecha_carga": "2026-06-13T10:30:00.000000Z",
      "indexed_at": null,
      "cargado_por_external_auth_id": "admin-123"
    }
  },
  "version": {
    "id": 2,
    "documento_id": 1,
    "numero_version": 2,
    "ruta_archivo": "storage/documents/abc123.pdf",
    "status": "PENDING",
    "es_version_activa": true,
    "total_chunks": 0,
    "embedding_model": null,
    "fecha_carga": "2026-06-13T10:30:00.000000Z",
    "indexed_at": null,
    "cargado_por_external_auth_id": "admin-123"
  }
}
```

Al subir una nueva version, el sistema automaticamente:
- Incrementa `numero_version` tomando la maxima existente + 1
- Desactiva todas las versiones anteriores (`es_version_activa = false`)
- Marca la nueva version como activa (`es_version_activa = true`)
- La nueva version queda en estado `PENDING` hasta ser indexada

### Desactivar documento

```http
DELETE /api/admin/documents/{documento_id}
```

Esto no borra fisicamente el documento ni sus versiones; solo cambia `activo` a `false`.

Respuesta:

```json
{
  "id": 1,
  "categoria_id": 1,
  "codigo_documento": "REG-001",
  "titulo": "Reglamento Academico",
  "descripcion": "Documento institucional",
  "activo": false,
  "fecha_creacion": "2026-06-12T18:30:00.000000Z",
  "version_activa": {
    "id": 2,
    "documento_id": 1,
    "numero_version": 2,
    "ruta_archivo": "storage/documents/abc123.pdf",
    "status": "READY",
    "es_version_activa": true,
    "total_chunks": 0,
    "embedding_model": null,
    "fecha_carga": "2026-06-13T10:30:00.000000Z",
    "indexed_at": "2026-06-13T10:35:00.000000Z",
    "cargado_por_external_auth_id": "admin-123"
  }
}
```

Si el documento no existe o ya esta inactivo, responde `404`.

### Reindexar documentos

```http
POST /api/admin/reindex
Content-Type: application/json
```

Body para reindexar todo:

```json
{
  "documento_id": null
}
```

Body para reindexar un documento:

```json
{
  "documento_id": 1
}
```

Respuesta:

```json
{
  "updated_versions": 1
}
```

Reindexar ejecuta `IndexingService.index_version()` sobre versiones `PENDING/FAILED`; extrae texto real, genera chunks/embeddings y actualiza `total_chunks`; no es cambio de metadata mock.

### Auditoria

```http
GET /api/admin/audit?limit=20&offset=0
```

Respuesta:

```json
{
  "items": [
    {
      "id": "6b0f9f86-8f2c-4c49-9d3d-3a9f5bb0a2d1",
      "mensaje_id": 2,
      "score_fidelidad": null,
      "score_relevancia": null,
      "score_contexto": null,
      "observaciones": "MOCK: sin evaluacion automatica",
      "fecha_evaluacion": "2026-06-12T18:31:00.000000Z"
    }
  ],
  "pagination": {
    "total": 1,
    "limit": 20,
    "offset": 0
  }
}
```

### Notificaciones / SMTP (admin institucional)

```http
GET  /api/admin/smtp
PUT  /api/admin/smtp
GET  /api/admin/notifications
POST /api/admin/notifications/send-test
```

- `GET /api/admin/smtp` → `SmtpConfigOut` (precedencia institucional > global; 404 si no hay).
- `PUT /api/admin/smtp` → `SmtpConfigIn` (sin `password` en la respuesta; si se envía `password`, se guarda en `password_secret_ref` — dev-mode, sin secret manager).
- `GET /api/admin/notifications` → paginado `NotificationOut`.
- `POST /api/admin/notifications/send-test` → `{email, asunto?, mensaje?}`; crea y envía, persistido con estados `PENDING/SENT/FAILED`.
- Envío real vía `smtplib` (STARTTLS/SSL/TLS/NONE); credencial global en env `SMTP_PASSWORD`.

### Plantillas de email (admin institucional)

```http
GET    /api/admin/email-templates
POST   /api/admin/email-templates
PUT    /api/admin/email-templates/{template_id}
DELETE /api/admin/email-templates/{template_id}
```

- `EmailTemplateIn`: `{codigo, nombre, asunto, contenido_html?, contenido_texto?, activo?}`.
- Institucional vs global: el admin institucional gestiona las de su institución; el
  platform admin (con membresía) gestiona las globales (`institucion_id = null`).
- `DELETE` = soft-deactivate (`activo=false`).

### Exportaciones CSV (admin institucional)

```http
GET /api/admin/audit/export
GET /api/admin/comprobantes/export
GET /api/admin/metrics/export
```

- Respuesta: `text/csv` con `Content-Disposition: attachment`.
- `metrics/export` incluye secciones: AGREGADOS, TOKENS POR MODELO, TOP DOCUMENTOS, DISTRIBUCION POR CATEGORIA y SERIE.
- En el frontend usar `responseType: 'blob'` y descargar (helper `exportCsv` en `app/src/lib/download.ts`).

### Feedback (moderación global)

```http
GET /api/admin/feedback?limit=20&offset=0
GET /api/admin/feedback?conversacion_id=7&rating=4
```

Parámetros opcionales: `conversacion_id`, `message_id`, `rating` (1-5).

Respuesta paginada (`AdminFeedbackOut`):

```json
{
  "items": [
    {
      "id": 1,
      "message_id": 10,
      "conversacion_id": 7,
      "rating": 5,
      "comment": "Muy útil",
      "external_auth_id": "user-123",
      "contenido_texto": "¿Cuál es el reglamento?",
      "audit_id": "6b0f9f86-8f2c-4c49-9d3d-3a9f5bb0a2d1",
      "created_at": "2026-06-12T18:31:00.000000Z"
    }
  ],
  "pagination": { "total": 1, "limit": 20, "offset": 0 }
}
```

Solo visibles los feedback de la propia institución (aislamiento por `institucion_id`).

#### Moderación (ocultar feedback)

```http
DELETE /api/admin/feedback/{feedback_id}
```

- Marca el feedback como `is_active=false` (oculto, **no** borra físicamente el registro).
- `204 No Content` si se ocultó; `404` si el feedback no existe o no pertenece a la institución del admin.
- El listado `GET /api/admin/feedback` excluye los feedback ocultos.
- Requiere `get_admin_auth` (ADMIN/SECRETARIA de la institución; 403 si es ESTUDIANTE o platform admin sin membresía).

**UI (admin-dashboard):** botón "Eliminar" (`Trash2`) por fila con modal de confirmación; al confirmar llama a `DELETE /api/admin/feedback/{id}` y refresca el listado.

### Escalamientos (derivación a operador)

Cuando `HANDOFF_ENABLED=true` y una consulta queda fuera de dominio (guard), el LLM falla o se detecta frustración, el backend crea un escalamiento (notificación `tipo='SYSTEM'`, workflow en `datos`).

```http
GET  /api/admin/escalamientos?estado=PENDING&limit=20&offset=0
POST /api/admin/escalamientos/{notification_id}/resolve
```

- `GET /api/admin/escalamientos` devuelve `PaginatedResponse<EscalamientoOut>` (filtro opcional `estado` = `PENDING`/`RESOLVED`/`CANCELLED`).
- `POST .../resolve` marca `datos.workflow_estado=RESOLVED` con `resolved_by`/`resolved_at`; `404` si no existe.
- Requiere `get_admin_auth` (ADMIN/SECRETARIA de la institución); aislado por `institucion_id`.

```json
{
  "id": 12,
  "institucion_id": 1,
  "motivo": "DOMAIN_OUT_OF_SCOPE",
  "resumen": "¿cuál es la capital de Francia?",
  "conversacion_id": 5,
  "mensaje_id": 9,
  "audit_id": "uuid",
  "external_auth_id": "student-1",
  "workflow_estado": "PENDING",
  "resolved_by": null,
  "resolved_at": null,
  "created_at": "2026-09-20T..."
}
```

**UI (admin-dashboard):** ruta `/escalamientos` (guard `staff`) con listado, filtro por estado, enlace a la conversación y botón "Resolver".

### Usuarios

```http
GET /api/admin/users?limit=20&offset=0
GET /api/admin/categories?limit=20&offset=0
```

Respuesta paginada con usuarios:

```json
{
  "items": [
    {
      "external_auth_id": "user-123",
      "email": "usuario@institucion.edu",
      "role": "STUDENT",
      "created_at": "2026-06-12T18:30:00.000000Z",
      "updated_at": "2026-06-12T18:30:00.000000Z"
    }
  ],
  "pagination": {
    "total": 1,
    "limit": 20,
    "offset": 0
  }
}
```

### Categorías — precedencia global/institucional

- `GET /api/admin/categories` para un **admin institucional** devuelve la fusión de categorías **globales + institucionales**: primero las institucionales (ordenadas por `nombre`), luego las globales que no colisionan (dedupe por `nombre` case-insensitive; si existe una categoría institucional con el mismo nombre que una global, se descarta la global). No se pueden crear/editar/eliminar entidades ajenas (404 cross-tenant).
- Para **platform admin** (`/api/platform/*` y miembros que accedan a categorías) la gestión es sobre categorías **globales** (`categorias.institucion_id` NULL).

```json
{
  "items": [
    { "id": 1, "nombre": "Matriculacion", "descripcion": null, "activo": true, "institucion_id": 1, "fecha_creacion": "2026-01-01T00:00:00Z" },
    { "id": 99, "nombre": "Normativa General", "descripcion": "Global", "activo": true, "institucion_id": null, "fecha_creacion": "2026-01-01T00:00:00Z" }
  ],
  "pagination": { "total": 2, "limit": 20, "offset": 0 }
}
```

### Metricas

```http
GET /api/admin/metrics
GET /api/platform/metrics
```

Nota: `/api/admin/subscription`, `/plan`, `/pagos`, `/comprobantes` disponibles; `/api/platform/plans`, `/subscriptions`, `/pagos`, `/comprobantes` para platform admin.

```http
GET /api/admin/metrics
```

Respuesta:

```json
{
  "total_queries": 2,
  "total_conversations": 1,
  "total_documents": 1,
  "total_feedbacks": 1,
  "avg_response_time": 0.03,
  "avg_fidelity": 0.0,
  "avg_relevance": 0.0,
  "system_status": "healthy",
  "total_llm_responses": 1,
  "total_guard": 1,
  "total_llm_failed": 0,
  "guard_rate": 0.5,
  "llm_failed_rate": 0.0,
  "total_tokens_input": 586,
  "total_tokens_output": 87,
  "tokens_by_model": {
    "openai/gpt-4o-mini": {
      "input": 586,
      "output": 87
    }
  },
  "avg_retrieval_similarity": 0.61,
  "total_voice_queries": 0,
  "total_text_queries": 2,
  "avg_response_time_voice": 0.0,
  "avg_response_time_text": 2.1,
  "series": [{"fecha":"2026-08-25","conversaciones":1,"tokens_input":586,"tokens_output":87,"llm":1,"guard":1,"llm_failed":0}],
  "top_documents": [{"documento_id": 10, "titulo": "Reglamento", "consultas": 2}],
  "documents_by_category": [{"categoria_id": 3, "nombre": "Reglamentos", "consultas": 2}],
  "desde": null,
  "hasta": null,
  "categoria_id": null,
  "modelo": null,
  "documento_id": null,
  "granularidad": "day"
}
```

Campos IA:

- `total_llm_responses`, `total_guard`, `total_llm_failed`: conteo de respuestas segun el outcome
  registrado en `audit_logs.observaciones` (`LLM`, `GUARD`, `LLM_FAILED`). Los mocks (`MOCK`/`RETRIEVAL`)
  no se cuentan aqui.
- `guard_rate` y `llm_failed_rate`: proporciones sobre el denominador
  `LLM + GUARD + LLM_FAILED` (excluye mocks).
- `total_tokens_input/output`: tokens totales consumidos por el LLM.
- `tokens_by_model`: consumo por `modelo_ia` (`{modelo: {input, output}}`).
- `avg_retrieval_similarity`: promedio de `similarity_score` en `message_documents`.
- `total_voice_queries`/`total_text_queries` y `avg_response_time_voice/text`: split por canal
- `top_documents`: documentos más consultados (dedupe por mensaje+documento, top 10) → `[{documento_id, titulo, consultas}]`.
- `documents_by_category`: distribución por categoría → `[{categoria_id, nombre, consultas}]` (categorías sin nombre = NULL → "Sin categoría").
  segun el sufijo `[voice]`/`[text]` en `observaciones`.

Nota: en el store actual `system_status` puede venir por default del schema aunque no lo devuelva explicitamente el servicio.

## Platform Admin (`/api/platform/*`)

Requiere `is_platform_admin = true` (JWT de Supabase + registro `platform_admins`).

```http
GET /api/platform/institutions
POST /api/platform/institutions
GET /api/platform/institutions/{id}
PUT /api/platform/institutions/{id}
DELETE /api/platform/institutions/{id}
GET /api/platform/institutions/{id}/members
POST /api/platform/institutions/{id}/members
DELETE /api/platform/institutions/{id}/members/{member_id}
GET /api/platform/users
POST /api/platform/users
DELETE /api/platform/users/{external_auth_id}
GET /api/platform/admins
POST /api/platform/admins
DELETE /api/platform/admins/{external_auth_id}
GET /api/platform/metrics
GET /api/platform/audit
GET /api/platform/plans
POST /api/platform/plans
PUT /api/platform/plans/{plan_id}
DELETE /api/platform/plans/{plan_id}
```

Contratos: `InstitutionOut`, `InstitutionIn`, `MemberOut`, `MemberIn`, `PlanOut`, `PlanIn`, `UserOut`, `MetricsOut`, `AuditLogOut`, `UserCreateIn`, `PlatformAdminIn`, `PlatformAdminOut` con paginación.

- CRUD de instituciones: `POST /api/platform/institutions` (body `InstitutionIn`), `PUT .../{id}`, `DELETE .../{id}` (soft-deactivate `activo=false`; no borra miembros/documentos).
- CRUD de planes: `POST /api/platform/plans` (body `PlanIn`), `PUT .../{plan_id}`, `DELETE .../{plan_id}` (soft-deactivate; para activar en checkout/change-plan, sincronizar con Stripe vía `POST /api/admin/stripe/sync-plan`).

#### Gestión de usuarios (platform)

```http
POST   /api/platform/users           → 201 UserOut
DELETE /api/platform/users/{external_auth_id}  → 204 | 404
```

- `POST /api/platform/users`: body `UserCreateIn { external_auth_id, email, full_name?, institucion_id?, tipo_miembro? }`. Crea `app_users` y, si se indica `institucion_id`, agrega la membresía en el mismo call (`tipo_miembro` default `ESTUDIANTE`). `409` si el usuario ya existe; `404` si la institución indicada no existe.
- `DELETE .../users/{external_auth_id}`: desactivación **en cascada** (soft): `app_users.is_active=false`, membresía institucional activa desactivada y rol de platform admin revocado. `404` si no existe.

*Nota: decisión de diseño — la creación de usuario incluye membresía opcional en el mismo call; revisable a futuro.*

#### Gestión de platform admins

```http
GET    /api/platform/admins                  → 200 [PlatformAdminOut]
POST   /api/platform/admins                  → 201 PlatformAdminOut | 409 | 404
DELETE /api/platform/admins/{external_auth_id} → 204 | 404
```

- `POST /api/platform/admins`: body `PlatformAdminIn { external_auth_id }`. Concede (o re-activa) admin de plataforma (`is_active=true`). `409` si ya es admin activo; `404` si el usuario no existe.
- `DELETE .../admins/{external_auth_id}`: revoca (soft, `is_active=false`). `404` si no existe.

## Billing lectura (institucional)
```http
GET /api/admin/subscription
GET /api/admin/plan
GET /api/admin/plans
GET /api/admin/pagos
GET /api/admin/comprobantes
```
Respuesta: `SubscriptionOut` (plan anidado `PlanOut`), `PlanOut`, `list[PlanOut]`, `PaginatedResponse[PagoOut/ComprobanteOut]`.
- `GET /api/admin/plans` (nuevo, 2026-09-20): lista los planes **activos y sincronizados con Stripe** (`stripe_price_id` presente) — los únicos válidos para `change-plan`. `PlanOut` incluye `stripe_product_id`/`stripe_price_id`.

## Subscription / Billing lectura
- `GET /api/admin/subscription/history` (nuevo)

## Stripe / Billing acciones (admin institucional)
- `POST /api/admin/stripe/checkout` → `CheckoutSessionOut`
- `GET /api/admin/stripe/subscription` → `StripeSubscriptionOut`
- `POST /api/admin/stripe/portal-session` → `StripePortalSessionOut`
- `POST /api/admin/stripe/change-plan` → `SubscriptionChangePlanOut`
- `POST /api/admin/stripe/sync-plan` → `StripePlanSyncOut`
- `POST /api/billing/stripe/webhook` → webhook Stripe (firma, sin auth; requiere `STRIPE_WEBHOOK_SECRET`)

### Stripe / Billing — contratos y flujos (admin institucional)

**Autenticación:** `Authorization: Bearer <jwt>` (admin institucional con `tipo_miembro` ADMIN/SECRETARIA; `is_platform_admin` no accede a `/api/admin/stripe/*`).

**Checkout Session (`POST /api/admin/stripe/checkout`)**
- Request: `{plan_id: int, success_url?: string, cancel_url?: string}` (`CheckoutSessionIn`)
- Response: `{url?: string, session_id?: string}` (`CheckoutSessionOut`)
- Flujo: cliente recibe `url`; redirige a Stripe Checkout (test/live); tras completar, Stripe envía `checkout.session.completed`; backend persiste `pagos` (PENDING) y activa `suscripciones` (ACTIVE) vía webhook; el frontend consulta `GET /api/admin/stripe/subscription` para confirmar.
- Nota: `plan_id` debe tener `stripe_price_id` sincronizado; si no, `400` / `404`.

**Suscripción Stripe (`GET /api/admin/stripe/subscription`)**
- Response: `StripeSubscriptionOut` (`subscription_id`, `customer_id`, `status`, `current_period_end`, `current_period_start`, `latest_invoice_payment_intent_id`, `latest_invoice_status`, `cancel_at_period_end`)
- Estado: retorna el valor crudo de Stripe (`incomplete/active/past_due/...`); el backend persiste `suscripciones.estado` con estados internos (`TRIAL/ACTIVE/PENDING_PAYMENT/SUSPENDED/CANCELLED/EXPIRED`).

**Crear suscripción (`POST /api/admin/stripe/create-subscription`)**
- Request: `{plan_id: int}` (`SubscriptionCreateIn`)
- Response: `{subscription_id, customer_id, status, latest_invoice_payment_intent_id, client_secret}` (`SubscriptionCreateOut`)
- Nota: `client_secret` del `payment_intent` permite confirmar pago en frontend (Stripe Elements / PaymentIntent). El status inicial es `incomplete`; tras pagar se actualiza a `active`.

**Cancelar (`POST /api/admin/stripe/cancel-subscription`)**
- Request: `{cancel_at_period_end: bool = true}` (`SubscriptionCancelIn`)
- Response: `SubscriptionActionOut` (con `subscription_id`, `status`, `cancel_at_period_end`, `canceled_at`)

**Reactivar (`POST /api/admin/stripe/reactivate-subscription`)**
- Response: `SubscriptionActionOut`

**Cambiar plan (`POST /api/admin/stripe/change-plan`)**
- Request: `{plan_id: int}` (`SubscriptionChangePlanIn`)
- Response: `SubscriptionChangePlanOut` (`subscription_id`, `customer_id`, `status`, `latest_invoice_payment_intent_id`, `client_secret`)
- Usa `proration_behavior=create_prorations` en Stripe.
- El selector de planes debe consumir `GET /api/admin/plans` (solo planes con `stripe_price_id`).

**Portal (`POST /api/admin/stripe/portal-session`)**
- Request: `{return_url: str}` (`StripePortalSessionIn`)
- Response: `{url, id, customer_id}` (`StripePortalSessionOut`)

**Sync Plan (`POST /api/admin/stripe/sync-plan`)**
- Request: `{plan_id: int}` (`StripePlanSyncIn`)
- Response: `{plan_id, stripe_product_id, stripe_price_id, stripe_product_created, stripe_price_created}` (`StripePlanSyncOut`)
- Sincroniza el `plan` de la DB con Stripe (crea/modifica Product + Price). Requiere `stripe_price_id` vacío o existente.

**Billing lectura**
- `GET /api/admin/subscription` → `SubscriptionOut` (plan anidado `PlanOut`, `estado`, fechas, refs Stripe)
- `GET /api/admin/subscription/history` → `SubscriptionHistoryOut` (historial de cambios de plan/estado)
- `GET /api/admin/plan` → `PlanOut`
- `GET /api/admin/pagos` → paginado `PagoOut`
- `GET /api/admin/comprobantes` → paginado `ComprobanteOut`

**Webhook (`POST /api/billing/stripe/webhook`)**
- Requiere header `Stripe-Signature`; valida con `STRIPE_WEBHOOK_SECRET`.
- Eventos manejados: `checkout.session.completed`, `customer.subscription.created/updated/deleted`, `invoice.payment_succeeded/failed`.
- Configuración: `stripe listen --forward-to localhost:8000/api/billing/stripe/webhook` (local dev) o endpoint HTTPS público (producción); `whsec_...` debe ir en `.env` como `STRIPE_WEBHOOK_SECRET`.

**Checklist de frontend (billing)**
- Enviar `Authorization: Bearer <jwt>` en todas las llamadas.
- Para checkout: llamar `POST /api/admin/stripe/checkout`, obtener `url`, redirigir (no abrir como iframe; debe ser navegación completa a Stripe); luego consultar `GET /api/admin/stripe/subscription` para estado.
- Si el usuario usa `create-subscription`: manejar `client_secret` para confirmar pago con Stripe Elements/PaymentIntent.
- Para cambiar/deactivar: usar `change-plan` / `cancel-subscription`; para portal: `portal-session`.
- No confiar en `X-*` headers delegados; el backend resuelve `institucion_id` y `tipo_miembro` desde el JWT de Supabase.

## Health y readiness

```http
GET /health
```

Respuesta:

```json
{
  "status": "ok"
}
```

```http
GET /ready
```

Respuesta:

```json
{
  "status": "ready",
  "services": {
    "database": true,
    "openai": true,
    "vector_store": true,
    "storage": true
  }
}
```

Importante:

- `database` y `vector_store` reflejan checks reales contra Supabase y la tabla/servicio correspondiente.
- `openai` sigue siendo un indicador de presencia de key, no una prueba de conectividad real.

## Errores esperados

Formato comun de error FastAPI:

```json
{
  "detail": "Mensaje de error"
}
```

Casos principales:

| Status | Caso |
| --- | --- |
| `401` | Falta `Authorization` / JWT de Supabase inválido / `is_active=false` |
| `403` | Sin institución activa (`institucion_miembros`) o `tipo_miembro` insuficiente; o intento de acceso cross-institution con membresía inactiva (403, sin revelar existencia) |
| `404` | Recurso inexistente o pertenece a otra institución (acceso cruzado) |
| `422` | Body invalido, query params fuera de rango o multipart incompleto |

## Checklist de cambios en frontend

- Enviar `Authorization: Bearer <jwt>` en todas las llamadas al backend.
- Enviar `Authorization: Bearer <jwt>`; el backend resuelve `tipo_miembro` desde `institucion_miembros` (no confiar en headers del cliente).
- Crear conversacion con `POST /api/conversations` antes del primer mensaje.
- Reemplazar historial plano por consumo de `GET /api/conversations` y `GET /api/conversations/{id}`.
- Leer listados desde `response.items` y paginacion desde `response.pagination`.
- Mapear mensajes usando `rol_mensaje` y `contenido_texto`, no `role` ni `content`.
- Enviar chat de texto a `POST /api/chat/query` con `conversation_id`.
- Enviar audio a `POST /api/chat/voice?conversation_id=<id>` como `multipart/form-data`.
- Mostrar fuentes desde `sources[]` cuando existan.
- Guardar `audit_id` para feedback y trazabilidad.
- Implementar feedback con `POST /api/chat/feedback`.
- Tratar `DELETE /api/conversations/{id}` como ocultar conversacion, no como borrado permanente.
- Reproducir audio de respuesta consumiendo `GET /api/chat/audio/{audio_interaction_id}` con header `Authorization: Bearer <jwt>` y generando un Object URL (`URL.createObjectURL(blob)`).
- En admin, subir documentos con `multipart/form-data` y mostrar estado de version activa (`PENDING`, `PROCESSING`, `READY`, `FAILED`).
- En admin, usar `GET /api/admin/documents/{id}` para ver el detalle y todas las versiones de un documento.
- En admin, usar `DELETE /api/admin/documents/{id}` para desactivar (soft-delete) un documento.
- En admin, moderar feedback con `DELETE /api/admin/feedback/{id}` (ocultar; no borra físicamente).
- En platform admin, gestionar usuarios con `POST/DELETE /api/platform/users` y platform admins con `GET/POST/DELETE /api/platform/admins`.
- Usar `/health`, no `/api/health`.

## Contratos TypeScript sugeridos

```ts
type UserRole = "STUDENT" | "STAFF" | "ADMIN";
type MessageRole = "USER" | "ASSISTANT";
type DocumentStatus = "PENDING" | "PROCESSING" | "READY" | "FAILED";

type PaginationMeta = {
  total: number;
  limit: number;
  offset: number;
};

type PaginatedResponse<T> = {
  items: T[];
  pagination: PaginationMeta;
};

type ConversationSummary = {
  id: number;
  title: string;
  last_interaction: string;
  message_count: number;
};

type Message = {
  id: number;
  conversacion_id: number;
  rol_mensaje: MessageRole;
  contenido_texto: string;
  proveedor_ia: string | null;
  modelo_ia: string | null;
  temperatura: number | null;
  tokens_input: number | null;
  tokens_output: number | null;
  tiempo_respuesta_ms: number | null;
  fecha_envio: string;
  audit_id: string | null;
};

type ConversationDetail = {
  id: number;
  title: string;
  messages: Message[];
};

type Source = {
  document_id: number;
  document: string;
  page: number;
  similarity_score: number;
};

type ChatQueryResponse = {
  response: string;
  sources: Source[];
  audit_id: string;
};

type AudioInteraction = {
  id: number;
  mensaje_id: number;
  ruta_audio_original: string;
  ruta_audio_respuesta: string | null;
  transcripcion: string | null;
  duracion_segundos: number | null;
  formato_audio: string | null;
  tamano_bytes: number | null;
  fecha_creacion: string;
};

type ChatVoiceResponse = ChatQueryResponse & {
  transcription: string;
  audio_interaction: AudioInteraction;
};

type DocumentVersion = {
  id: number;
  documento_id: number;
  numero_version: number;
  ruta_archivo: string;
  status: DocumentStatus;
  es_version_activa: boolean;
  total_chunks: number;
  embedding_model: string | null;
  fecha_carga: string;
  indexed_at: string | null;
  cargado_por_external_auth_id: string;
};

type DocumentOut = {
  id: number;
  categoria_id: number | null;
  codigo_documento: string | null;
  titulo: string;
  descripcion: string | null;
  activo: boolean;
  fecha_creacion: string;
  version_activa: DocumentVersion | null;
};

type DocumentDetail = {
  id: number;
  categoria_id: number | null;
  codigo_documento: string | null;
  titulo: string;
  descripcion: string | null;
  activo: boolean;
  fecha_creacion: string;
  versiones: DocumentVersion[];
};

type UploadVersionResponse = {
  document: DocumentOut;
  version: DocumentVersion;
};

type AdminFeedbackOut = {
  id: number;
  message_id: number;
  conversacion_id: number | null;
  rating: number;
  comment: string | null;
  external_auth_id: string | null;
  contenido_texto: string | null;
  audit_id: string | null;
  created_at: string | null;
};

type UserCreateIn = {
  external_auth_id: string;
  email: string;
  full_name?: string | null;
  institucion_id?: number | null;
  tipo_miembro?: string;
};

type PlatformAdminIn = {
  external_auth_id: string;
};

type PlatformAdminOut = {
  external_auth_id: string;
  email: string | null;
  full_name: string | null;
  is_active: boolean;
  created_at: string | null;
};
```

## Auditoria de acciones de gestion (migracion 017)

`GET /api/admin/audit`, `GET /api/admin/audit/export`, `GET /api/platform/audit` y
`GET /api/platform/audit/export` aceptan los filtros opcionales `accion`, `entidad`,
`entidad_id`, `solo_gestion` (`true` = solo acciones de gestion; `false` = solo IA),
`desde`, `hasta` y `modelo` (fechas `YYYY-MM-DD`).

Cada item de `AuditLogOut` incluye ademas:

```json
{
  "accion": "CONFIG_UPDATE",
  "entidad": "config_parametro",
  "entidad_id": "llm_model",
  "external_auth_id": "uuid-supabase",
  "actor_email": "admin@institucion.edu",
  "actor_nombre": "Ana Admin",
  "datos_antes": { "valor": "modelo-viejo" },
  "datos_despues": { "valor": "modelo-nuevo" },
  "ip": "203.0.113.5",
  "user_agent": "Mozilla/5.0..."
}
```

En registros de IA (`mensaje_id` no nulo) estos campos van en `null`. El CSV de export
incluye `accion`, `entidad`, `entidad_id`, `external_auth_id`, `actor_email`,
`datos_antes`, `datos_despues` e `ip`.
