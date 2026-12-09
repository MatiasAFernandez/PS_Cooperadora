"""Cuentas y solicitudes enteramente sintéticas del recorrido #21/#23."""

from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group

from identidad.services import GROUP_CAPABILITIES, actor_para_usuario
from tests.soporte_identidad import activar_identidad_local, asegurar_cuenta_local


@pytest.fixture
def escenario(db, settings, tmp_path):
    activar_identidad_local(settings)
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "privado"
    grupos = {nombre: Group.objects.get_or_create(name=nombre)[0] for nombre in GROUP_CAPABILITIES}
    documentos = ("demo_documentos_aporte", "demo_documentos_metadatos", "demo_documentos_descarga")
    cuentas = {
        "a": ("solicitante.a", "demo_solicitante", "demo_facturacion_solicitante"),
        "b": ("solicitante.b", "demo_solicitante", "demo_facturacion_solicitante"),
        "o": ("operador.o", "demo_operadora", "demo_facturacion_operadora"),
        "l": ("lectura.l", "demo_lectura", "demo_facturacion_lectura"),
    }
    usuarios, actores = {}, {}
    for sufijo, (correo, grupo, grupo_facturacion) in cuentas.items():
        user = get_user_model().objects.create_user(
            username=f"demo_{sufijo}", email=f"{correo}@example.invalid",
        )
        user.groups.add(grupos[grupo], grupos[grupo_facturacion])
        if sufijo != "l":
            user.groups.add(*(grupos[nombre] for nombre in documentos))
        asegurar_cuenta_local(user)
        usuarios[sufijo] = user
        actores[sufijo] = actor_para_usuario(user)
    return SimpleNamespace(
        usuarios=usuarios,
        actores=actores,
        raiz=settings.DOCUMENT_STORAGE_ROOT,
    )


@pytest.fixture
def datos():
    return dict(
        presento_comprobante_pago=False,
        nombre_solicitante="Solicitante ficticio",
        cuit_receptor="30712345671",
        nombre_receptor="Receptor ficticio",
        condicion_iva="IVA_RESPONSABLE_INSCRIPTO",
        email_envio_factura="destino@example.invalid",
        detalle_factura="Servicio ficticio",
        importe_factura="100.25",
        producto_servicio="ANALISIS",
        centro_costo="GISTAQ",
        modalidad_cobro="CUENTA_CORRIENTE",
        observaciones="Observaciones de prueba",
    )
