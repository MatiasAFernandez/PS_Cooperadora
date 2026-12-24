"""Permite autor nulo en Documento sólo para participantes externos de eventos (#290)."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

SQL_FORWARD = r"""
CREATE OR REPLACE FUNCTION documentos_validar_version() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    base comunes_tramitebase%ROWTYPE;
    anterior documentos_documento%ROWTYPE;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Version documental inmutable' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF NEW IS DISTINCT FROM OLD THEN
            RAISE EXCEPTION 'Version documental inmutable' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    SELECT * INTO base FROM comunes_tramitebase WHERE id = NEW.tramite_base_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Cabecera inexistente' USING ERRCODE = '23503';
    END IF;
    IF base.circuito = 'GASTO' THEN
        IF NEW.solicitud_gasto_id IS DISTINCT FROM base.numero_publico OR NOT EXISTS (
            SELECT 1 FROM gastos_solicitudgasto WHERE id = NEW.solicitud_gasto_id
                AND solicitante_id::text = base.solicitante_actor_id
        ) OR NEW.tipo NOT IN ('ANEXO_SOLICITUD', 'PRESUPUESTO_PROFORMA', 'FACTURA_PROVEEDOR',
            'TICKET_NO_FISCAL', 'COMPROBANTE_PAGO', 'CONSTANCIA_RETENCION_ATP') THEN
            RAISE EXCEPTION 'Documento de gastos incompatible' USING ERRCODE = '23514';
        END IF;
    ELSE
        IF NEW.solicitud_gasto_id IS NOT NULL OR NOT EXISTS (
            SELECT 1 FROM facturacion_solicitudfacturacion
                WHERE tramite_base_id = base.id AND id = base.numero_publico
        ) OR NEW.tipo NOT IN ('ANEXO_SOLICITUD', 'FACTURA_EMITIDA_XUBIO', 'NOTA_CREDITO_XUBIO',
            'NOTA_DEBITO_XUBIO', 'COMPROBANTE_COBRO') THEN
            RAISE EXCEPTION 'Documento de facturacion incompatible' USING ERRCODE = '23514';
        END IF;
    END IF;
    IF NEW.autor_id IS NULL THEN
        IF base.circuito <> 'FACTURACION'
            OR base.solicitante_actor_id NOT LIKE 'evento:%'
            OR length(base.solicitante_actor_id) <= 7
            OR NEW.procedencia <> 'SOLICITANTE'
            OR NEW.tipo NOT IN ('COMPROBANTE_COBRO', 'ANEXO_SOLICITUD') THEN
            RAISE EXCEPTION 'Autor nulo solo permitido para participante externo de evento'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    IF NEW.reemplaza_id IS NULL THEN
        IF NEW.version <> 1 THEN
            RAISE EXCEPTION 'Version inicial invalida' USING ERRCODE = '23514';
        END IF;
    ELSE
        -- Un bloqueo sobre la raíz serializa todos los reemplazos y
        -- la verificación C01, incluso si se escribe mediante SQL.
        PERFORM 1 FROM documentos_documento WHERE serie = NEW.serie AND version = 1
            FOR UPDATE;
        SELECT * INTO anterior FROM documentos_documento WHERE id = NEW.reemplaza_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Version previa inexistente' USING ERRCODE = '23503';
        END IF;
        IF (NEW.serie, NEW.tramite_base_id, NEW.tipo, NEW.version)
            IS DISTINCT FROM
           (anterior.serie, anterior.tramite_base_id, anterior.tipo, anterior.version + 1)
        THEN
            RAISE EXCEPTION 'Cadena de versiones incompatible' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END; $$;
"""

SQL_REVERSE = r"""
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM documentos_documento WHERE autor_id IS NULL) THEN
        RAISE EXCEPTION 'Hay documentos de participante externo con autor nulo: migrar hacia adelante';
    END IF;
END; $$;

CREATE OR REPLACE FUNCTION documentos_validar_version() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    base comunes_tramitebase%ROWTYPE;
    anterior documentos_documento%ROWTYPE;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Version documental inmutable' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF NEW IS DISTINCT FROM OLD THEN
            RAISE EXCEPTION 'Version documental inmutable' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    SELECT * INTO base FROM comunes_tramitebase WHERE id = NEW.tramite_base_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Cabecera inexistente' USING ERRCODE = '23503';
    END IF;
    IF base.circuito = 'GASTO' THEN
        IF NEW.solicitud_gasto_id IS DISTINCT FROM base.numero_publico OR NOT EXISTS (
            SELECT 1 FROM gastos_solicitudgasto WHERE id = NEW.solicitud_gasto_id
                AND solicitante_id::text = base.solicitante_actor_id
        ) OR NEW.tipo NOT IN ('ANEXO_SOLICITUD', 'PRESUPUESTO_PROFORMA', 'FACTURA_PROVEEDOR',
            'TICKET_NO_FISCAL', 'COMPROBANTE_PAGO', 'CONSTANCIA_RETENCION_ATP') THEN
            RAISE EXCEPTION 'Documento de gastos incompatible' USING ERRCODE = '23514';
        END IF;
    ELSE
        IF NEW.solicitud_gasto_id IS NOT NULL OR NOT EXISTS (
            SELECT 1 FROM facturacion_solicitudfacturacion
                WHERE tramite_base_id = base.id AND id = base.numero_publico
        ) OR NEW.tipo NOT IN ('ANEXO_SOLICITUD', 'FACTURA_EMITIDA_XUBIO', 'NOTA_CREDITO_XUBIO',
            'NOTA_DEBITO_XUBIO', 'COMPROBANTE_COBRO') THEN
            RAISE EXCEPTION 'Documento de facturacion incompatible' USING ERRCODE = '23514';
        END IF;
    END IF;
    IF NEW.reemplaza_id IS NULL THEN
        IF NEW.version <> 1 THEN
            RAISE EXCEPTION 'Version inicial invalida' USING ERRCODE = '23514';
        END IF;
    ELSE
        -- Un bloqueo sobre la raíz serializa todos los reemplazos y
        -- la verificación C01, incluso si se escribe mediante SQL.
        PERFORM 1 FROM documentos_documento WHERE serie = NEW.serie AND version = 1
            FOR UPDATE;
        SELECT * INTO anterior FROM documentos_documento WHERE id = NEW.reemplaza_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Version previa inexistente' USING ERRCODE = '23503';
        END IF;
        IF (NEW.serie, NEW.tramite_base_id, NEW.tipo, NEW.version)
            IS DISTINCT FROM
           (anterior.serie, anterior.tramite_base_id, anterior.tipo, anterior.version + 1)
        THEN
            RAISE EXCEPTION 'Cadena de versiones incompatible' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END; $$;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("documentos", "0013_indice_documento_sha256"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="documento",
            name="autor",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="documentos_incorporados",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunSQL(sql=SQL_FORWARD, reverse_sql=SQL_REVERSE),
    ]
