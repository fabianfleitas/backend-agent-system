-- RPC para persistir un turno ASSISTANT completo en una sola ida y vuelta:
-- inserta el mensaje del asistente, inserta el audit_log y enlaza
-- mensajes.audit_id. Reemplaza 3 llamadas REST secuenciales de chat_service.
-- Si la función no existe, el backend hace fallback al camino de 3 inserts.

CREATE OR REPLACE FUNCTION create_assistant_turn(
    p_conversation_id bigint,
    p_external_auth_id text,
    p_contenido text,
    p_proveedor_ia text,
    p_modelo_ia text,
    p_temperatura double precision,
    p_tokens_input integer,
    p_tokens_output integer,
    p_tiempo_respuesta_ms integer,
    p_pregunta_original text,
    p_pregunta_anonimizada text,
    p_respuesta_texto text,
    p_observaciones text,
    p_embedding_model text,
    p_institucion_id bigint,
    p_score_fidelidad double precision,
    p_score_relevancia double precision,
    p_score_contexto double precision
) RETURNS jsonb
LANGUAGE plpgsql
AS $$
DECLARE
    v_message_id bigint;
    v_audit_id uuid;
    v_message jsonb;
    v_audit jsonb;
BEGIN
    INSERT INTO mensajes (
        conversacion_id,
        external_auth_id,
        rol_mensaje,
        contenido_texto,
        proveedor_ia,
        modelo_ia,
        temperatura,
        tokens_input,
        tokens_output,
        tiempo_respuesta_ms
    ) VALUES (
        p_conversation_id,
        p_external_auth_id,
        'ASSISTANT',
        p_contenido,
        p_proveedor_ia,
        p_modelo_ia,
        p_temperatura,
        p_tokens_input,
        p_tokens_output,
        p_tiempo_respuesta_ms
    ) RETURNING id INTO v_message_id;

    INSERT INTO audit_logs (
        conversacion_id,
        mensaje_id,
        external_auth_id,
        pregunta_original,
        pregunta_anonimizada,
        respuesta_texto,
        proveedor_ia,
        modelo_ia,
        tokens_input,
        tokens_output,
        tiempo_respuesta_ms,
        observaciones,
        embedding_model,
        institucion_id,
        score_fidelidad,
        score_relevancia,
        score_contexto
    ) VALUES (
        p_conversation_id,
        v_message_id,
        p_external_auth_id,
        p_pregunta_original,
        p_pregunta_anonimizada,
        p_respuesta_texto,
        p_proveedor_ia,
        p_modelo_ia,
        p_tokens_input,
        p_tokens_output,
        p_tiempo_respuesta_ms,
        p_observaciones,
        p_embedding_model,
        p_institucion_id,
        p_score_fidelidad,
        p_score_relevancia,
        p_score_contexto
    ) RETURNING id INTO v_audit_id;

    UPDATE mensajes SET audit_id = v_audit_id WHERE id = v_message_id;

    SELECT to_jsonb(m) INTO v_message FROM mensajes m WHERE m.id = v_message_id;
    SELECT to_jsonb(a) INTO v_audit FROM audit_logs a WHERE a.id = v_audit_id;

    RETURN jsonb_build_object(
        'assistant_message', v_message,
        'audit_log', v_audit
    );
END;
$$;
