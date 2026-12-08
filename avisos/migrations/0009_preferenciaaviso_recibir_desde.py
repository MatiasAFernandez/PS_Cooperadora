from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("avisos", "0008_preferencias_por_cuenta")]

    operations = [
        migrations.AddField(
            model_name="preferenciaaviso",
            name="recibir_desde",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
