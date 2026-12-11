"""Crea un corte sintético mediante los servicios de Gastos y Documentos."""

import json
import os
from decimal import Decimal
from hashlib import sha256
from io import BytesIO

import django
from reportlab.pdfgen.canvas import Canvas


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cooperadora.settings")
    django.setup()

    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Group
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.urls import reverse
    from django.utils import timezone

    from documentos.models import Documento
    from documentos.services import incorporar
    from documentos.storage import almacenamiento
    from gastos.models import CentroCosto
    from gastos.services import crear_solicitud_gasto
    from identidad.models import CuentaLocal
    from identidad.services import actor_para_usuario

    email = "restauracion-164@example.test"
    usuario = get_user_model().objects.create_user(
        username=email, email=email, password=os.environ["REHEARSAL_PASSWORD"]
    )
    grupo, _ = Group.objects.get_or_create(name="local_solicitante")
    usuario.groups.add(grupo)
    CuentaLocal.objects.create(
        user=usuario,
        email=email,
        nombre_completo="Cuenta sintética de restauración",
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=timezone.now(),
    )
    actor = actor_para_usuario(usuario)
    if actor is None:
        raise RuntimeError("La cuenta sintética debe resolver un actor local.")

    concepto = "Compra sintetica de materiales para taller 164"
    centro = CentroCosto.objects.create(codigo="ENSAYO-164", nombre="Taller sintético")
    gasto = crear_solicitud_gasto(
        actor=actor,
        concepto=concepto,
        monto_estimado=Decimal("1250.00"),
        centro_costo=centro,
    )
    contenido = BytesIO()
    pdf = Canvas(contenido)
    pdf.drawString(72, 760, concepto)
    pdf.save()
    documento = incorporar(
        actor=actor,
        referencia=f"gastos:{gasto.pk}",
        archivo=SimpleUploadedFile("respaldo-164.pdf", contenido.getvalue(), "application/pdf"),
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    with almacenamiento().open(documento.archivo, "rb") as archivo:
        sha_origen = sha256(archivo.read()).hexdigest()
    if sha_origen != documento.sha256:
        raise RuntimeError("El PDF de origen difiere de su huella documental.")

    print(
        json.dumps(
            {
                "email": email,
                "concepto": concepto,
                "login": reverse("cuentas:login"),
                "gasto": reverse("gastos:detalle", args=[gasto.pk]),
                "archivo": reverse("documentos:archivo", args=[documento.pk]),
                "sha256": sha_origen,
            }
        )
    )


if __name__ == "__main__":
    main()
