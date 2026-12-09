from django.db import migrations

RENOMBRES_GRUPOS = (
    ("demo_administracion", "gestion_configuracion"),
    ("demo_solicitante", "gastos_solicitante"),
    ("demo_operadora", "gastos_operacion"),
    ("demo_lectura", "gastos_lectura"),
    ("demo_gastos_excepciones", "gastos_excepciones"),
    ("demo_gastos_pago", "gastos_pago"),
    ("demo_gastos_cierre", "gastos_cierre"),
    ("demo_facturacion_solicitante", "facturacion_solicitante"),
    ("demo_facturacion_lectura", "facturacion_lectura"),
    ("demo_facturacion_operadora", "facturacion_operacion"),
    ("demo_verificacion_cobros", "facturacion_verificacion_cobros"),
    ("demo_resolucion_facturacion", "facturacion_resolucion"),
    ("demo_documentos_aporte", "documentos_aporte"),
    ("demo_documentos_revision", "documentos_revision"),
    ("demo_documentos_metadatos", "documentos_metadatos"),
    ("demo_documentos_descarga", "documentos_descarga"),
)


def _renombrar_grupos(apps, schema_editor, renombres):
    Group = apps.get_model("auth", "Group")
    grupos = Group.objects.using(schema_editor.connection.alias)

    for nombre_origen, nombre_destino in renombres:
        origen = grupos.filter(name=nombre_origen).first()
        if origen is None:
            continue

        destino = grupos.filter(name=nombre_destino).first()
        if destino is None:
            origen.name = nombre_destino
            origen.save(update_fields=["name"])
        else:
            destino.user_set.add(*origen.user_set.all())
            destino.permissions.add(*origen.permissions.all())
            origen.delete()


def forwards(apps, schema_editor):
    _renombrar_grupos(apps, schema_editor, RENOMBRES_GRUPOS)


def backwards(apps, schema_editor):
    _renombrar_grupos(
        apps, schema_editor, ((nuevo, anterior) for anterior, nuevo in RENOMBRES_GRUPOS)
    )


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("identidad", "0009_indice_cambio_bloqueo_presentacion"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
