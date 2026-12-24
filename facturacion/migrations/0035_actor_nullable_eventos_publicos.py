"""Permite actor nulo en EventoFacturacion y CobroExterno sólo para eventos públicos (#290)."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

SQL_FORWARD = r"""
CREATE OR REPLACE FUNCTION facturacion_validar_evento_actor() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.actor_id IS NULL THEN
        IF NEW.tipo_evento NOT IN ('PRESENTACION', 'CORRECCION')
            OR NOT EXISTS (
                SELECT 1
                FROM facturacion_solicitudfacturacion s
                JOIN comunes_tramitebase b ON b.id = s.tramite_base_id
                WHERE s.id = NEW.solicitud_id
                  AND b.circuito = 'FACTURACION'
                  AND b.solicitante_actor_id LIKE 'evento:%'
                  AND length(b.solicitante_actor_id) > 7
            ) THEN
            RAISE EXCEPTION 'Actor nulo solo permitido para presentacion o correccion de evento'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END; $$;

CREATE TRIGGER facturacion_evento_actor
    BEFORE INSERT ON facturacion_eventofacturacion
    FOR EACH ROW EXECUTE FUNCTION facturacion_validar_evento_actor();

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
        IF NEW.actor_id IS NULL THEN
            IF NEW.procedencia <> 'SOLICITANTE' OR NOT EXISTS (
                SELECT 1
                FROM facturacion_solicitudfacturacion s
                JOIN comunes_tramitebase b ON b.id = s.tramite_base_id
                WHERE s.id = NEW.solicitud_id
                  AND b.circuito = 'FACTURACION'
                  AND b.solicitante_actor_id LIKE 'evento:%'
                  AND length(b.solicitante_actor_id) > 7
            ) THEN
                RAISE EXCEPTION 'Actor nulo en cobro solo permitido para participante externo de evento'
                    USING ERRCODE='23514';
            END IF;
        END IF;
        IF NEW.sustituido OR NEW.retirado OR (NEW.reemplaza_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM facturacion_cobroexterno c
            JOIN facturacion_solicitudfacturacion s ON s.id=c.solicitud_id
            JOIN comunes_tramitebase b ON b.id=s.tramite_base_id
            WHERE c.id=NEW.reemplaza_id AND c.sustituido AND NOT c.retirado
            AND c.solicitud_id=NEW.solicitud_id
            AND length(btrim(NEW.motivo_correccion,blancos)) BETWEEN 1 AND 2000
            AND (NEW.procedencia='INTERNO_COOPERADORA' OR (
                NEW.procedencia='SOLICITANTE'
                AND (
                    (
                        NEW.actor_id IS NOT NULL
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
                    )
                    OR (
                        NEW.actor_id IS NULL
                        AND b.circuito='FACTURACION'
                        AND b.solicitante_actor_id LIKE 'evento:%'
                        AND length(b.solicitante_actor_id) > 7
                        AND EXISTS (
                            WITH RECURSIVE cadena AS (
                                SELECT c.actor_id, c.procedencia, c.reemplaza_id
                                UNION ALL
                                SELECT a.actor_id, a.procedencia, a.reemplaza_id
                                FROM facturacion_cobroexterno a
                                JOIN cadena h ON a.id=h.reemplaza_id
                            )
                            SELECT 1 FROM cadena WHERE reemplaza_id IS NULL
                            AND actor_id IS NULL AND procedencia='SOLICITANTE'
                        )
                    )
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
"""

SQL_REVERSE = r"""
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM facturacion_eventofacturacion WHERE actor_id IS NULL)
        OR EXISTS (SELECT 1 FROM facturacion_cobroexterno WHERE actor_id IS NULL) THEN
        RAISE EXCEPTION 'Hay hechos de participante externo con actor nulo: migrar hacia adelante';
    END IF;
END; $$;

DROP TRIGGER facturacion_evento_actor ON facturacion_eventofacturacion;
DROP FUNCTION facturacion_validar_evento_actor();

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
"""


class Migration(migrations.Migration):
    dependencies = [
        ("documentos", "0014_documento_autor_externo_evento"),
        ("facturacion", "0034_eventos_publicos_facturacion"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="eventofacturacion",
            name="actor",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="cobroexterno",
            name="actor",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunSQL(sql=SQL_FORWARD, reverse_sql=SQL_REVERSE),
    ]
