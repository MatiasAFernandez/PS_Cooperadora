"""Permite múltiples enlaces privados vigentes por solicitud de evento (#310)."""

from django.db import migrations

SQL_REVOCAR_EXCEDENTES_REVERSA = r"""
WITH ranqueados AS (
    SELECT
        id,
        ROW_NUMBER() OVER (
            PARTITION BY solicitud_id
            ORDER BY creado_en DESC, id DESC
        ) AS rn
    FROM facturacion_enlaceseguimientoevento
    WHERE revocado_en IS NULL
)
UPDATE facturacion_enlaceseguimientoevento AS e
SET revocado_en = NOW()
FROM ranqueados AS r
WHERE e.id = r.id
  AND r.rn > 1;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("facturacion", "0036_seguimiento_privado_eventos"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="enlaceseguimientoevento",
            name="uq_fac_enlace_activo_por_solicitud",
        ),
        migrations.RunSQL(
            sql=migrations.RunSQL.noop,
            reverse_sql=SQL_REVOCAR_EXCEDENTES_REVERSA,
        ),
    ]
