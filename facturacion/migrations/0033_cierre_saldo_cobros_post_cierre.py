"""Permitir cierre con saldo pendiente y cobros posteriores en CERRADA (Issue #285)."""

from django.db import migrations

SQL_FORWARD = r"""
CREATE OR REPLACE FUNCTION facturacion_bloquear_anulada(base bigint) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM comunes_tramitebase WHERE id=base FOR UPDATE;
    IF EXISTS (SELECT 1 FROM facturacion_solicitudfacturacion
        WHERE tramite_base_id=base AND estado='ANULADA') THEN
        RAISE EXCEPTION 'Tramite anulado' USING ERRCODE='23514';
    END IF;
END; $$;

CREATE OR REPLACE FUNCTION facturacion_validar_resolucion() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE neto numeric; confirmado numeric; hay_factura boolean; doc bigint;
BEGIN
    IF OLD.estado IN ('CERRADA','ANULADA') THEN
        RAISE EXCEPTION 'Tramite terminal inmutable' USING ERRCODE='23514';
    END IF;
    IF NEW.estado NOT IN ('CERRADA','ANULADA') THEN RETURN NEW; END IF;
    IF NEW.version_concurrencia <> OLD.version_concurrencia+1 THEN
        RAISE EXCEPTION 'Revision de resolucion invalida' USING ERRCODE='23514';
    END IF;
    PERFORM 1 FROM comunes_tramitebase WHERE id=NEW.tramite_base_id FOR UPDATE;
    SELECT COALESCE(SUM(CASE WHEN tipo='NOTA_CREDITO' THEN -importe ELSE importe END),0),
        COALESCE(bool_or(tipo='FACTURA'),false) INTO neto,hay_factura
        FROM facturacion_comprobanteexterno WHERE solicitud_id=NEW.id AND NOT sustituido;
    SELECT COALESCE(SUM(c.importe),0) INTO confirmado FROM facturacion_cobroexterno c
        JOIN facturacion_verificacioncobro v ON v.cobro_id=c.id
        WHERE NOT c.sustituido AND c.solicitud_id=NEW.id AND v.resultado='CONFIRMADO'
            AND NOT EXISTS (SELECT 1 FROM facturacion_rectificacioncobro r WHERE r.verificacion_id=v.id);
    IF NEW.presento_comprobante_pago AND NEW.modalidad_cobro IN ('MERCADO_PAGO','BNA_COMUN','BNA_UVT','NBCH')
        AND NOT EXISTS (SELECT 1 FROM facturacion_cobroexterno WHERE solicitud_id=NEW.id
            AND medio=NEW.modalidad_cobro AND numero_operacion=btrim(NEW.numero_operacion_declarado)) THEN
        RAISE EXCEPTION 'Operacion declarada sin registrar y verificar' USING ERRCODE='23514';
    END IF;
    IF EXISTS (SELECT 1 FROM facturacion_cobroexterno c
        WHERE NOT c.sustituido AND c.solicitud_id=NEW.id AND NOT EXISTS (
            SELECT 1 FROM facturacion_verificacioncobro WHERE cobro_id=c.id)) OR
        (NEW.estado='CERRADA' AND (NOT hay_factura OR neto<=0
            OR OLD.estado='OBSERVADA')) THEN
        RAISE EXCEPTION 'Resolucion con pendientes' USING ERRCODE='23514';
    END IF;
    FOR doc IN
        SELECT facturacion_respaldo_actual('comprobante',id,documento_id)
            FROM facturacion_comprobanteexterno WHERE solicitud_id=NEW.id AND NOT sustituido
                AND documento_id IS NOT NULL
        UNION ALL
        SELECT facturacion_respaldo_actual('cobro',c.id,c.documento_id)
            FROM facturacion_cobroexterno c JOIN facturacion_verificacioncobro v ON v.cobro_id=c.id
            WHERE NOT c.sustituido AND c.solicitud_id=NEW.id AND v.resultado='CONFIRMADO'
            AND NOT EXISTS (SELECT 1 FROM facturacion_rectificacioncobro r WHERE r.verificacion_id=v.id) AND NEW.estado='CERRADA'
    LOOP
        IF NOT facturacion_documento_aceptado(doc) THEN
            RAISE EXCEPTION 'Respaldo pendiente de aceptacion vigente' USING ERRCODE='23514';
        END IF;
    END LOOP;
    RETURN NEW;
END; $$;

CREATE OR REPLACE FUNCTION facturacion_guardar_operacion_abierta() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    base bigint;
    sol bigint;
    original bigint;
    previo bigint;
    doc_tipo text;
    permite_cerrada boolean := false;
    blancos text := U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0'
        || U&'\1680\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'
        || U&'\2028\2029\202F\205F\3000';
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Actualizacion documental inmutable' USING ERRCODE='23514';
    END IF;
    IF TG_TABLE_NAME='documentos_documento' THEN
        base := NEW.tramite_base_id;
        permite_cerrada := COALESCE(NEW.tipo = 'COMPROBANTE_COBRO', false);
    ELSIF TG_TABLE_NAME='documentos_revisiondocumento' THEN
        SELECT tramite_base_id, tipo INTO base, doc_tipo FROM documentos_documento WHERE id=NEW.documento_id;
        permite_cerrada := COALESCE(doc_tipo = 'COMPROBANTE_COBRO', false);
    ELSIF TG_TABLE_NAME='facturacion_verificacioncobro' THEN
        SELECT s.tramite_base_id INTO base FROM facturacion_cobroexterno c
            JOIN facturacion_solicitudfacturacion s ON s.id=c.solicitud_id WHERE c.id=NEW.cobro_id;
        permite_cerrada := true;
    ELSIF TG_TABLE_NAME='facturacion_actualizacionrespaldo' THEN
        IF NEW.comprobante_id IS NOT NULL THEN
            SELECT solicitud_id, documento_id INTO sol,original
                FROM facturacion_comprobanteexterno WHERE id=NEW.comprobante_id;
        ELSE
            SELECT solicitud_id, documento_id INTO sol,original
                FROM facturacion_cobroexterno WHERE id=NEW.cobro_id;
            permite_cerrada := (NEW.cobro_id IS NOT NULL);
        END IF;
        SELECT tramite_base_id INTO base FROM facturacion_solicitudfacturacion WHERE id=sol;
    ELSIF TG_TABLE_NAME='facturacion_cobroexterno' THEN
        SELECT tramite_base_id INTO base FROM facturacion_solicitudfacturacion
            WHERE id=NEW.solicitud_id;
        permite_cerrada := true;
    ELSE
        SELECT tramite_base_id INTO base FROM facturacion_solicitudfacturacion
            WHERE id=NEW.solicitud_id;
    END IF;
    IF EXISTS (SELECT 1 FROM comunes_tramitebase WHERE id=base AND circuito='FACTURACION') THEN
        IF permite_cerrada THEN
            PERFORM facturacion_bloquear_anulada(base);
        ELSE
            PERFORM facturacion_bloquear_abierta(base);
        END IF;
    END IF;
    IF TG_TABLE_NAME='facturacion_actualizacionrespaldo' THEN
        IF NEW.comprobante_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM documentos_documento d
            JOIN facturacion_comprobanteexterno c ON c.id=NEW.comprobante_id
            WHERE d.id=NEW.nuevo_id AND d.procedencia=c.procedencia
        ) THEN
            RAISE EXCEPTION 'Origen del respaldo incompatible' USING ERRCODE='23514';
        END IF;
        previo := facturacion_respaldo_actual(
            CASE WHEN NEW.comprobante_id IS NOT NULL THEN 'comprobante' ELSE 'cobro' END,
            COALESCE(NEW.comprobante_id,NEW.cobro_id),original);
        IF length(NEW.motivo)>2000 OR length(btrim(NEW.motivo,blancos))=0 OR
           EXISTS (SELECT 1 FROM facturacion_actualizacionrespaldo WHERE nuevo_id=NEW.nuevo_id) OR
           EXISTS (SELECT 1 FROM facturacion_comprobanteexterno
               WHERE documento_id=NEW.nuevo_id AND id IS DISTINCT FROM NEW.comprobante_id) OR
           EXISTS (SELECT 1 FROM facturacion_cobroexterno
               WHERE documento_id=NEW.nuevo_id AND id IS DISTINCT FROM NEW.cobro_id) OR
           NEW.anterior_id <> previo OR NOT EXISTS (
            SELECT 1 FROM documentos_documento a JOIN documentos_documento n
                ON n.serie=a.serie AND n.tipo=a.tipo AND n.tramite_base_id=a.tramite_base_id
            WHERE a.id=previo AND n.id=NEW.nuevo_id AND n.version>a.version
                AND n.tramite_base_id=base
                AND (NEW.comprobante_id IS NULL OR n.formato='application/pdf')
                AND NOT EXISTS (SELECT 1 FROM documentos_documento WHERE reemplaza_id=n.id)
        ) THEN
            RAISE EXCEPTION 'Actualizacion de respaldo invalida' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END; $$;

CREATE OR REPLACE FUNCTION facturacion_proteger_cobro() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    blancos text := U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0'
        || U&'\1680\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'
        || U&'\2028\2029\202F\205F\3000';
BEGIN
    IF TG_OP='UPDATE' AND TG_TABLE_NAME='facturacion_cobroexterno' THEN
        PERFORM facturacion_bloquear_anulada(
            (SELECT tramite_base_id FROM facturacion_solicitudfacturacion
             WHERE id=OLD.solicitud_id));
        IF NOT OLD.sustituido AND NEW.sustituido
            AND NOT OLD.retirado AND NOT NEW.retirado
            AND (to_jsonb(NEW)-'sustituido')=(to_jsonb(OLD)-'sustituido')
            AND NOT EXISTS (
                SELECT 1 FROM facturacion_verificacioncobro v
                LEFT JOIN facturacion_rectificacioncobro r ON r.verificacion_id=v.id
                WHERE v.cobro_id=OLD.id AND v.resultado='CONFIRMADO' AND r.id IS NULL
            ) THEN
            RETURN NEW;
        END IF;
        IF NOT OLD.sustituido AND NEW.sustituido
            AND NOT OLD.retirado AND NEW.retirado
            AND (to_jsonb(NEW)-'sustituido'-'retirado')=(to_jsonb(OLD)-'sustituido'-'retirado')
            AND NOT EXISTS (
                SELECT 1 FROM facturacion_verificacioncobro WHERE cobro_id=OLD.id
            ) THEN
            RETURN NEW;
        END IF;
    END IF;
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Hecho de cobro inmutable' USING ERRCODE='23514';
    END IF;

    IF TG_TABLE_NAME = 'facturacion_cobroexterno' THEN
        IF NEW.sustituido OR NEW.retirado OR (NEW.reemplaza_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM facturacion_cobroexterno c
            JOIN facturacion_solicitudfacturacion s ON s.id=c.solicitud_id
            JOIN comunes_tramitebase b ON b.id=s.tramite_base_id
            WHERE c.id=NEW.reemplaza_id AND c.sustituido AND NOT c.retirado
            AND c.solicitud_id=NEW.solicitud_id
            AND length(btrim(NEW.motivo_correccion,blancos)) BETWEEN 1 AND 2000
            AND (NEW.procedencia='INTERNO_COOPERADORA' OR (
                NEW.procedencia='SOLICITANTE'
                AND b.solicitante_actor_id=NEW.actor_id::text
                AND EXISTS (
                    WITH RECURSIVE cadena AS (
                        SELECT c.actor_id, c.procedencia, c.reemplaza_id
                        UNION ALL
                        SELECT a.actor_id, a.procedencia, a.reemplaza_id
                        FROM facturacion_cobroexterno a
                        JOIN cadena h ON a.id=h.reemplaza_id
                    )
                    SELECT 1 FROM cadena WHERE reemplaza_id IS NULL
                    AND actor_id=NEW.actor_id AND procedencia='SOLICITANTE'
                )
            ))
        )) THEN
            RAISE EXCEPTION 'Correccion de cobro incompatible' USING ERRCODE='23514';
        END IF;
        IF length(btrim(NEW.numero_operacion, blancos)) = 0 OR
           NEW.numero_operacion <> btrim(NEW.numero_operacion, blancos) OR NOT EXISTS (
            SELECT 1 FROM facturacion_solicitudfacturacion s
            JOIN documentos_documento d ON d.tramite_base_id = s.tramite_base_id
            WHERE s.id = NEW.solicitud_id AND s.estado <> 'BORRADOR_TECNICO'
            AND d.id = NEW.documento_id AND d.tipo = 'COMPROBANTE_COBRO'
            AND d.procedencia IN ('SOLICITANTE', 'EXTERNO_BANCO')
        ) THEN
            RAISE EXCEPTION 'Operacion o respaldo de cobro incompatible' USING ERRCODE='23514';
        END IF;
    ELSE
        IF NOT EXISTS (SELECT 1 FROM facturacion_cobroexterno
            WHERE id=NEW.cobro_id AND NOT sustituido) THEN
            RAISE EXCEPTION 'Cobro sustituido no verificable' USING ERRCODE='23514';
        END IF;
        IF length(NEW.motivo) > 2000 OR
           (NEW.resultado = 'RECHAZADO' AND length(btrim(NEW.motivo, blancos)) = 0) THEN
            RAISE EXCEPTION 'Motivo de verificacion invalido' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END; $$;

CREATE OR REPLACE FUNCTION facturacion_validar_rectificacion_cobro() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    base bigint;
    blancos text := U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0'
        || U&'\1680\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'
        || U&'\2028\2029\202F\205F\3000';
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Rectificacion inmutable' USING ERRCODE='23514';
    END IF;
    SELECT s.tramite_base_id INTO base
        FROM facturacion_verificacioncobro v
        JOIN facturacion_cobroexterno c ON c.id=v.cobro_id
        JOIN facturacion_solicitudfacturacion s ON s.id=c.solicitud_id
        WHERE v.id=NEW.verificacion_id;
    PERFORM facturacion_bloquear_anulada(base);
    IF length(NEW.motivo)>2000 OR length(btrim(NEW.motivo,blancos))=0 OR NOT EXISTS (
        SELECT 1 FROM facturacion_verificacioncobro v
        JOIN facturacion_cobroexterno c ON c.id=v.cobro_id
        WHERE v.id=NEW.verificacion_id AND v.resultado='CONFIRMADO' AND NOT c.sustituido
    ) THEN
        RAISE EXCEPTION 'Rectificacion de cobro invalida' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END; $$;
"""

SQL_REVERSE = r"""
CREATE OR REPLACE FUNCTION facturacion_validar_resolucion() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE neto numeric; confirmado numeric; hay_factura boolean; doc bigint;
BEGIN
    IF OLD.estado IN ('CERRADA','ANULADA') THEN
        RAISE EXCEPTION 'Tramite terminal inmutable' USING ERRCODE='23514';
    END IF;
    IF NEW.estado NOT IN ('CERRADA','ANULADA') THEN RETURN NEW; END IF;
    IF NEW.version_concurrencia <> OLD.version_concurrencia+1 THEN
        RAISE EXCEPTION 'Revision de resolucion invalida' USING ERRCODE='23514';
    END IF;
    PERFORM 1 FROM comunes_tramitebase WHERE id=NEW.tramite_base_id FOR UPDATE;
    SELECT COALESCE(SUM(CASE WHEN tipo='NOTA_CREDITO' THEN -importe ELSE importe END),0),
        COALESCE(bool_or(tipo='FACTURA'),false) INTO neto,hay_factura
        FROM facturacion_comprobanteexterno WHERE solicitud_id=NEW.id AND NOT sustituido;
    SELECT COALESCE(SUM(c.importe),0) INTO confirmado FROM facturacion_cobroexterno c
        JOIN facturacion_verificacioncobro v ON v.cobro_id=c.id
        WHERE NOT c.sustituido AND c.solicitud_id=NEW.id AND v.resultado='CONFIRMADO'
            AND NOT EXISTS (SELECT 1 FROM facturacion_rectificacioncobro r WHERE r.verificacion_id=v.id);
    IF NEW.presento_comprobante_pago AND NEW.modalidad_cobro IN ('MERCADO_PAGO','BNA_COMUN','BNA_UVT','NBCH')
        AND NOT EXISTS (SELECT 1 FROM facturacion_cobroexterno WHERE solicitud_id=NEW.id
            AND medio=NEW.modalidad_cobro AND numero_operacion=btrim(NEW.numero_operacion_declarado)) THEN
        RAISE EXCEPTION 'Operacion declarada sin registrar y verificar' USING ERRCODE='23514';
    END IF;
    IF EXISTS (SELECT 1 FROM facturacion_cobroexterno c
        WHERE NOT c.sustituido AND c.solicitud_id=NEW.id AND NOT EXISTS (
            SELECT 1 FROM facturacion_verificacioncobro WHERE cobro_id=c.id)) OR
        (NEW.estado='CERRADA' AND (NOT hay_factura OR neto<=0 OR confirmado<neto
            OR OLD.estado='OBSERVADA')) THEN
        RAISE EXCEPTION 'Resolucion con pendientes' USING ERRCODE='23514';
    END IF;
    FOR doc IN
        SELECT facturacion_respaldo_actual('comprobante',id,documento_id)
            FROM facturacion_comprobanteexterno WHERE solicitud_id=NEW.id AND NOT sustituido
                AND documento_id IS NOT NULL
        UNION ALL
        SELECT facturacion_respaldo_actual('cobro',c.id,c.documento_id)
            FROM facturacion_cobroexterno c JOIN facturacion_verificacioncobro v ON v.cobro_id=c.id
            WHERE NOT c.sustituido AND c.solicitud_id=NEW.id AND v.resultado='CONFIRMADO'
            AND NOT EXISTS (SELECT 1 FROM facturacion_rectificacioncobro r WHERE r.verificacion_id=v.id) AND NEW.estado='CERRADA'
    LOOP
        IF NOT facturacion_documento_aceptado(doc) THEN
            RAISE EXCEPTION 'Respaldo pendiente de aceptacion vigente' USING ERRCODE='23514';
        END IF;
    END LOOP;
    RETURN NEW;
END; $$;

CREATE OR REPLACE FUNCTION facturacion_guardar_operacion_abierta() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    base bigint;
    sol bigint;
    original bigint;
    previo bigint;
    blancos text := U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0'
        || U&'\1680\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'
        || U&'\2028\2029\202F\205F\3000';
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Actualizacion documental inmutable' USING ERRCODE='23514';
    END IF;
    IF TG_TABLE_NAME='documentos_documento' THEN
        base := NEW.tramite_base_id;
    ELSIF TG_TABLE_NAME='documentos_revisiondocumento' THEN
        SELECT tramite_base_id INTO base FROM documentos_documento WHERE id=NEW.documento_id;
    ELSIF TG_TABLE_NAME='facturacion_verificacioncobro' THEN
        SELECT s.tramite_base_id INTO base FROM facturacion_cobroexterno c
            JOIN facturacion_solicitudfacturacion s ON s.id=c.solicitud_id WHERE c.id=NEW.cobro_id;
    ELSIF TG_TABLE_NAME='facturacion_actualizacionrespaldo' THEN
        IF NEW.comprobante_id IS NOT NULL THEN
            SELECT solicitud_id, documento_id INTO sol,original
                FROM facturacion_comprobanteexterno WHERE id=NEW.comprobante_id;
        ELSE
            SELECT solicitud_id, documento_id INTO sol,original
                FROM facturacion_cobroexterno WHERE id=NEW.cobro_id;
        END IF;
        SELECT tramite_base_id INTO base FROM facturacion_solicitudfacturacion WHERE id=sol;
    ELSE
        SELECT tramite_base_id INTO base FROM facturacion_solicitudfacturacion
            WHERE id=NEW.solicitud_id;
    END IF;
    IF EXISTS (SELECT 1 FROM comunes_tramitebase WHERE id=base AND circuito='FACTURACION') THEN
        PERFORM facturacion_bloquear_abierta(base);
    END IF;
    IF TG_TABLE_NAME='facturacion_actualizacionrespaldo' THEN
        IF NEW.comprobante_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM documentos_documento d
            JOIN facturacion_comprobanteexterno c ON c.id=NEW.comprobante_id
            WHERE d.id=NEW.nuevo_id AND d.procedencia=c.procedencia
        ) THEN
            RAISE EXCEPTION 'Origen del respaldo incompatible' USING ERRCODE='23514';
        END IF;
        previo := facturacion_respaldo_actual(
            CASE WHEN NEW.comprobante_id IS NOT NULL THEN 'comprobante' ELSE 'cobro' END,
            COALESCE(NEW.comprobante_id,NEW.cobro_id),original);
        IF length(NEW.motivo)>2000 OR length(btrim(NEW.motivo,blancos))=0 OR
           EXISTS (SELECT 1 FROM facturacion_actualizacionrespaldo WHERE nuevo_id=NEW.nuevo_id) OR
           EXISTS (SELECT 1 FROM facturacion_comprobanteexterno
               WHERE documento_id=NEW.nuevo_id AND id IS DISTINCT FROM NEW.comprobante_id) OR
           EXISTS (SELECT 1 FROM facturacion_cobroexterno
               WHERE documento_id=NEW.nuevo_id AND id IS DISTINCT FROM NEW.cobro_id) OR
           NEW.anterior_id <> previo OR NOT EXISTS (
            SELECT 1 FROM documentos_documento a JOIN documentos_documento n
                ON n.serie=a.serie AND n.tipo=a.tipo AND n.tramite_base_id=a.tramite_base_id
            WHERE a.id=previo AND n.id=NEW.nuevo_id AND n.version>a.version
                AND n.tramite_base_id=base
                AND (NEW.comprobante_id IS NULL OR n.formato='application/pdf')
                AND NOT EXISTS (SELECT 1 FROM documentos_documento WHERE reemplaza_id=n.id)
        ) THEN
            RAISE EXCEPTION 'Actualizacion de respaldo invalida' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END; $$;

CREATE OR REPLACE FUNCTION facturacion_proteger_cobro() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    blancos text := U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0'
        || U&'\1680\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'
        || U&'\2028\2029\202F\205F\3000';
BEGIN
    IF TG_OP='UPDATE' AND TG_TABLE_NAME='facturacion_cobroexterno' THEN
        PERFORM facturacion_bloquear_abierta(
            (SELECT tramite_base_id FROM facturacion_solicitudfacturacion
             WHERE id=OLD.solicitud_id));
        IF NOT OLD.sustituido AND NEW.sustituido
            AND NOT OLD.retirado AND NOT NEW.retirado
            AND (to_jsonb(NEW)-'sustituido')=(to_jsonb(OLD)-'sustituido')
            AND NOT EXISTS (
                SELECT 1 FROM facturacion_verificacioncobro v
                LEFT JOIN facturacion_rectificacioncobro r ON r.verificacion_id=v.id
                WHERE v.cobro_id=OLD.id AND v.resultado='CONFIRMADO' AND r.id IS NULL
            ) THEN
            RETURN NEW;
        END IF;
        IF NOT OLD.sustituido AND NEW.sustituido
            AND NOT OLD.retirado AND NEW.retirado
            AND (to_jsonb(NEW)-'sustituido'-'retirado')=(to_jsonb(OLD)-'sustituido'-'retirado')
            AND NOT EXISTS (
                SELECT 1 FROM facturacion_verificacioncobro WHERE cobro_id=OLD.id
            ) THEN
            RETURN NEW;
        END IF;
    END IF;
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Hecho de cobro inmutable' USING ERRCODE='23514';
    END IF;

    IF TG_TABLE_NAME = 'facturacion_cobroexterno' THEN
        IF NEW.sustituido OR NEW.retirado OR (NEW.reemplaza_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM facturacion_cobroexterno c
            JOIN facturacion_solicitudfacturacion s ON s.id=c.solicitud_id
            JOIN comunes_tramitebase b ON b.id=s.tramite_base_id
            WHERE c.id=NEW.reemplaza_id AND c.sustituido AND NOT c.retirado
            AND c.solicitud_id=NEW.solicitud_id
            AND length(btrim(NEW.motivo_correccion,blancos)) BETWEEN 1 AND 2000
            AND (NEW.procedencia='INTERNO_COOPERADORA' OR (
                NEW.procedencia='SOLICITANTE'
                AND b.solicitante_actor_id=NEW.actor_id::text
                AND EXISTS (
                    WITH RECURSIVE cadena AS (
                        SELECT c.actor_id, c.procedencia, c.reemplaza_id
                        UNION ALL
                        SELECT a.actor_id, a.procedencia, a.reemplaza_id
                        FROM facturacion_cobroexterno a
                        JOIN cadena h ON a.id=h.reemplaza_id
                    )
                    SELECT 1 FROM cadena WHERE reemplaza_id IS NULL
                    AND actor_id=NEW.actor_id AND procedencia='SOLICITANTE'
                )
            ))
        )) THEN
            RAISE EXCEPTION 'Correccion de cobro incompatible' USING ERRCODE='23514';
        END IF;
        IF length(btrim(NEW.numero_operacion, blancos)) = 0 OR
           NEW.numero_operacion <> btrim(NEW.numero_operacion, blancos) OR NOT EXISTS (
            SELECT 1 FROM facturacion_solicitudfacturacion s
            JOIN documentos_documento d ON d.tramite_base_id = s.tramite_base_id
            WHERE s.id = NEW.solicitud_id AND s.estado <> 'BORRADOR_TECNICO'
            AND d.id = NEW.documento_id AND d.tipo = 'COMPROBANTE_COBRO'
            AND d.procedencia IN ('SOLICITANTE', 'EXTERNO_BANCO')
        ) THEN
            RAISE EXCEPTION 'Operacion o respaldo de cobro incompatible' USING ERRCODE='23514';
        END IF;
    ELSE
        IF NOT EXISTS (SELECT 1 FROM facturacion_cobroexterno
            WHERE id=NEW.cobro_id AND NOT sustituido) THEN
            RAISE EXCEPTION 'Cobro sustituido no verificable' USING ERRCODE='23514';
        END IF;
        IF length(NEW.motivo) > 2000 OR
           (NEW.resultado = 'RECHAZADO' AND length(btrim(NEW.motivo, blancos)) = 0) THEN
            RAISE EXCEPTION 'Motivo de verificacion invalido' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END; $$;

CREATE OR REPLACE FUNCTION facturacion_validar_rectificacion_cobro() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    base bigint;
    blancos text := U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0'
        || U&'\1680\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'
        || U&'\2028\2029\202F\205F\3000';
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Rectificacion inmutable' USING ERRCODE='23514';
    END IF;
    SELECT s.tramite_base_id INTO base
        FROM facturacion_verificacioncobro v
        JOIN facturacion_cobroexterno c ON c.id=v.cobro_id
        JOIN facturacion_solicitudfacturacion s ON s.id=c.solicitud_id
        WHERE v.id=NEW.verificacion_id;
    PERFORM facturacion_bloquear_abierta(base);
    IF length(NEW.motivo)>2000 OR length(btrim(NEW.motivo,blancos))=0 OR NOT EXISTS (
        SELECT 1 FROM facturacion_verificacioncobro v
        JOIN facturacion_cobroexterno c ON c.id=v.cobro_id
        WHERE v.id=NEW.verificacion_id AND v.resultado='CONFIRMADO' AND NOT c.sustituido
    ) THEN
        RAISE EXCEPTION 'Rectificacion de cobro invalida' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END; $$;

DROP FUNCTION facturacion_bloquear_anulada(bigint);
"""


class Migration(migrations.Migration):
    dependencies = [
        ("facturacion", "0032_cobro_automatico_declaracion"),
    ]

    operations = [
        migrations.RunSQL(sql=SQL_FORWARD, reverse_sql=SQL_REVERSE),
    ]
