import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import Exists, OuterRef, Subquery


def migrar_a_titular(apps, schema_editor):
    cuenta = apps.get_model("identidad", "CuentaLocal")
    cambio = apps.get_model("identidad", "CambioBloqueoPresentacion")
    alias = schema_editor.connection.alias
    titulares = cuenta.objects.using(alias).filter(pk=OuterRef("cuenta_id")).values("user_id")
    cambio.objects.using(alias).update(titular_id=Subquery(titulares))
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def restaurar_cuenta_local(apps, schema_editor):
    cuenta = apps.get_model("identidad", "CuentaLocal")
    cambio = apps.get_model("identidad", "CambioBloqueoPresentacion")
    alias = schema_editor.connection.alias
    cuentas = cuenta.objects.using(alias).filter(user_id=OuterRef("titular_id"))
    cambios = cambio.objects.using(alias)
    if cambios.filter(~Exists(cuentas)).exists():
        raise RuntimeError(
            "Hay eventos de solicitantes de demo que el esquema anterior no puede conservar."
        )
    cambios.update(cuenta_id=Subquery(cuentas.values("pk")))
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


class Migration(migrations.Migration):
    dependencies = [
        ("identidad", "0007_cambiobloqueopresentacion_cupo_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="cambiobloqueopresentacion",
            name="cuenta",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="identidad.cuentalocal",
            ),
        ),
        migrations.AddField(
            model_name="cambiobloqueopresentacion",
            name="titular",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT,
                related_name="cambios_de_presentacion", to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(migrar_a_titular, restaurar_cuenta_local),
        migrations.AlterField(
            model_name="cambiobloqueopresentacion",
            name="titular",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="cambios_de_presentacion", to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RemoveField(model_name="cambiobloqueopresentacion", name="cuenta"),
    ]
