-- 017_audit_actions.sql
-- Auditoría de acciones de gestión: acción explícita, entidad afectada,
-- valores antes/después y contexto de la petición (IP / user-agent).

ALTER TABLE public.audit_logs
  ADD COLUMN IF NOT EXISTS accion        text,
  ADD COLUMN IF NOT EXISTS entidad       text,
  ADD COLUMN IF NOT EXISTS entidad_id    text,
  ADD COLUMN IF NOT EXISTS datos_antes   jsonb,
  ADD COLUMN IF NOT EXISTS datos_despues jsonb,
  ADD COLUMN IF NOT EXISTS ip            text,
  ADD COLUMN IF NOT EXISTS user_agent    text;

-- Backfill: las acciones de gestión previas guardaban el código en respuesta_texto
-- (con conversacion_id y mensaje_id en NULL).
UPDATE public.audit_logs
SET accion = respuesta_texto
WHERE accion IS NULL
  AND mensaje_id IS NULL
  AND conversacion_id IS NULL
  AND respuesta_texto IS NOT NULL;

-- Índices para los filtros nuevos (§4 del plan)
CREATE INDEX IF NOT EXISTS idx_audit_logs_accion
  ON public.audit_logs (accion);

CREATE INDEX IF NOT EXISTS idx_audit_logs_inst_fecha
  ON public.audit_logs (institucion_id, fecha_evaluacion DESC);
