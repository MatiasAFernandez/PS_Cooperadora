"""Datos sintéticos para contratos comunes; sin modificar el recorrido de Franco."""

from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group

from facturacion.services import crear_solicitud_tecnica
from identidad.services import actor_para_usuario
from tests.facturacion.conftest import escenario as escenario_facturacion  # noqa: F401
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import activar_identidad_local, asegurar_cuenta_local


@pytest.fixture
def escenario_comun(db, settings, tmp_path):
    activar_identidad_local(settings)
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "privado"

    def usuario(nombre, grupos):
        user = get_user_model().objects.create_user(username=nombre, password="demo")
        for grupo in grupos:
            user.groups.add(Group.objects.get_or_create(name=grupo)[0])
        asegurar_cuenta_local(user)
        return user, actor_para_usuario(user)

    docs = ["documentos_aporte", "documentos_metadatos", "documentos_descarga"]
    a, actor_a = usuario("a_comun", ["gastos_solicitante", "facturacion_solicitante", *docs])
    b, actor_b = usuario("b_comun", ["gastos_solicitante", "facturacion_solicitante", *docs])
    staff, actor_staff = usuario(
        "operadora_comun",
        ["gastos_operacion", "facturacion_operacion", "gastos_pago", *docs],
    )
    factura = crear_solicitud_tecnica(actor=actor_b)
    # Forzar la colisión pública demuestra que los circuitos permanecen distintos.
    gasto = crear_gasto_sintetico(
        pk=factura.pk,
        concepto="Prueba",
        monto_estimado="1.00",
        unidad_requirente="Unidad ficticia",
        solicitante=a,
        estado="aceptada",
    )
    return SimpleNamespace(
        a=a,
        b=b,
        staff=staff,
        actor_a=actor_a,
        actor_b=actor_b,
        actor_staff=actor_staff,
        gasto=gasto,
        factura=factura,
        raiz=settings.DOCUMENT_STORAGE_ROOT,
    )
