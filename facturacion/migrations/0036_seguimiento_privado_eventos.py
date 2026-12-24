"""Enlaces privados de seguimiento y trazabilidad de correos para eventos (#291)."""

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

SQL_FORWARD = r"""
CREATE OR REPLACE FUNCTION facturacion_validar_enlace_externo() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM facturacion_solicitudfacturacion s
        JOIN comunes_tramitebase b ON b.id = s.tramite_base_id
        WHERE s.id = NEW.solicitud_id
          AND b.circuito = 'FACTURACION'
          AND b.solicitante_actor_id LIKE 'evento:%'
          AND length(b.solicitante_actor_id) > 7
    ) THEN
        RAISE EXCEPTION 'Enlace de seguimiento solo permitido para solicitudes externas de evento'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END; $$;

CREATE TRIGGER facturacion_enlace_externo
    BEFORE INSERT OR UPDATE OF solicitud_id ON facturacion_enlaceseguimientoevento
    FOR EACH ROW EXECUTE FUNCTION facturacion_validar_enlace_externo();
"""

SQL_REVERSE = r"""
DROP TRIGGER IF EXISTS facturacion_enlace_externo ON facturacion_enlaceseguimientoevento;
DROP FUNCTION IF EXISTS facturacion_validar_enlace_externo();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("facturacion", "0035_actor_nullable_eventos_publicos"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="EnlaceSeguimientoEvento",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("token_hash", models.CharField(db_index=True, max_length=64, unique=True)),
                (
                    "creado_en",
                    models.DateTimeField(default=django.utils.timezone.now, editable=False),
                ),
                ("vence_en", models.DateTimeField()),
                ("revocado_en", models.DateTimeField(blank=True, null=True)),
                (
                    "motivo_emision",
                    models.CharField(
                        choices=[
                            ("PRESENTACION", "Presentación"),
                            ("OBSERVACION", "Observación de solicitud"),
                            ("RECHAZO_COBRO", "Rechazo u observación de cobro"),
                            ("REENVIO_MANUAL", "Reenvío manual"),
                        ],
                        max_length=24,
                    ),
                ),
                ("ultimo_acceso_en", models.DateTimeField(blank=True, null=True)),
                (
                    "emitido_por",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="enlaces_seguimiento_emitidos",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "solicitud",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="enlaces_seguimiento",
                        to="facturacion.solicitudfacturacion",
                    ),
                ),
            ],
            options={
                "ordering": ["-creado_en", "-id"],
            },
        ),
        migrations.CreateModel(
            name="EnvioCorreoSeguimientoEvento",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("destinatario", models.EmailField(max_length=254)),
                (
                    "tipo",
                    models.CharField(
                        choices=[
                            ("PRESENTACION", "Presentación"),
                            ("OBSERVACION", "Observación de solicitud"),
                            ("RECHAZO_COBRO", "Rechazo u observación de cobro"),
                            ("REENVIO_MANUAL", "Reenvío manual"),
                        ],
                        max_length=24,
                    ),
                ),
                (
                    "estado",
                    models.CharField(
                        choices=[
                            ("ENVIADO", "Enviado"),
                            ("FALLIDO", "Fallido"),
                            ("OMITIDO_DESHABILITADO", "Omitido (correo deshabilitado)"),
                        ],
                        max_length=24,
                    ),
                ),
                ("detalle_error", models.CharField(blank=True, default="", max_length=255)),
                ("creado_en", models.DateTimeField(auto_now_add=True)),
                (
                    "actor",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="envios_correo_seguimiento_emitidos",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "enlace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="envios_correo",
                        to="facturacion.enlaceseguimientoevento",
                    ),
                ),
                (
                    "solicitud",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="envios_correo_seguimiento",
                        to="facturacion.solicitudfacturacion",
                    ),
                ),
            ],
            options={
                "ordering": ["-creado_en", "-id"],
            },
        ),
        migrations.AddIndex(
            model_name="enlaceseguimientoevento",
            index=models.Index(
                fields=["solicitud", "-creado_en"], name="fac_enlace_sol_creado_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="enlaceseguimientoevento",
            constraint=models.CheckConstraint(
                condition=models.Q(("token_hash__regex", "^[0-9a-f]{64}$")),
                name="ck_fac_enlace_token_hash_sha256",
            ),
        ),
        migrations.AddConstraint(
            model_name="enlaceseguimientoevento",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "motivo_emision__in",
                        ["PRESENTACION", "OBSERVACION", "RECHAZO_COBRO", "REENVIO_MANUAL"],
                    )
                ),
                name="ck_fac_enlace_motivo_valido",
            ),
        ),
        migrations.AddConstraint(
            model_name="enlaceseguimientoevento",
            constraint=models.CheckConstraint(
                condition=models.Q(("vence_en__gt", models.F("creado_en"))),
                name="ck_fac_enlace_vigencia_coherente",
            ),
        ),
        migrations.AddConstraint(
            model_name="enlaceseguimientoevento",
            constraint=models.UniqueConstraint(
                condition=models.Q(("revocado_en__isnull", True)),
                fields=("solicitud",),
                name="uq_fac_enlace_activo_por_solicitud",
            ),
        ),
        migrations.AddIndex(
            model_name="enviocorreoseguimientoevento",
            index=models.Index(
                fields=["solicitud", "-creado_en"], name="fac_envio_seg_sol_fecha_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="enviocorreoseguimientoevento",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "tipo__in",
                        ["PRESENTACION", "OBSERVACION", "RECHAZO_COBRO", "REENVIO_MANUAL"],
                    )
                ),
                name="ck_fac_envio_seg_tipo_valido",
            ),
        ),
        migrations.AddConstraint(
            model_name="enviocorreoseguimientoevento",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("estado__in", ["ENVIADO", "FALLIDO", "OMITIDO_DESHABILITADO"])
                ),
                name="ck_fac_envio_seg_estado_valido",
            ),
        ),
        migrations.RunSQL(sql=SQL_FORWARD, reverse_sql=SQL_REVERSE),
    ]
