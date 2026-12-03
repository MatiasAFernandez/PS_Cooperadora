"""Pruebas de alineación del alta de Gastos, centros de costo oficiales y proveedores frecuentes."""

from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.urls import reverse

from gastos.catalogos_oficiales import CENTROS_COSTO_OFICIALES
from gastos.datos_transferencia import MENSAJE_CBU_ALIAS_FRECUENTE
from gastos.models import (
    CentroCosto,
    ProveedorFrecuente,
    RevisionDatosTransferencia,
    SolicitudGasto,
)


@pytest.mark.django_db
def test_comando_precargar_centros_costo_es_idempotente_y_excluye_opcion_35() -> None:
    out1 = StringIO()
    call_command("precargar_centros_costo", stdout=out1)
    assert CentroCosto.objects.count() == len(CENTROS_COSTO_OFICIALES) == 34
    assert not CentroCosto.objects.filter(nombre__icontains="Opción 35").exists()
    assert not CentroCosto.objects.filter(nombre__icontains="Opcion 35").exists()
    assert CentroCosto.objects.filter(codigo="cooperadora", activo=True).exists()
    assert CentroCosto.objects.filter(codigo="sau-deportes", activo=True).exists()

    out2 = StringIO()
    call_command("precargar_centros_costo", stdout=out2)
    assert CentroCosto.objects.count() == 34
    assert "0 creados" in out2.getvalue()


@pytest.mark.django_db
def test_alta_sin_unidad_requirente_y_sin_campo_visible_en_html(
    create_actor: Any, auth_client: Any
) -> None:
    user, actor = create_actor(
        "solicitante_tramo5", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    centro = CentroCosto.objects.create(codigo="LAB_QUIMICA", nombre="LAB QUIMICA", activo=True)

    get_resp = client.get(reverse("gastos:presentar"))
    assert get_resp.status_code == 200
    html = get_resp.content.decode("utf-8")
    assert "Concepto / observaciones" in html
    assert '<label for="id_unidad_requirente">' not in html

    post_resp = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Reactivos para práctica de química orgánica",
            "monto_estimado": "18500,50",
            "tipo_flujo": "COMPRA_DIRECTA",
            "centro_costo": str(centro.pk),
        },
    )
    assert post_resp.status_code == 302
    solicitud = SolicitudGasto.objects.get(concepto="Reactivos para práctica de química orgánica")
    assert solicitud.unidad_requirente == ""
    assert solicitud.centro_costo_id == centro.pk


@pytest.mark.django_db
def test_selector_proveedor_frecuente_no_expone_cbu_ni_correo_en_html_spec_013(
    create_actor: Any, auth_client: Any
) -> None:
    user, actor = create_actor(
        "solicitante_prov_priv", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    prov_activo = ProveedorFrecuente.objects.create(
        nombre="Librería Técnica Sintética S.R.L.",
        identificacion="30-70999888-1",
        cbu_alias="CBU.SECRETO.NO.EXPONER.9999",
        correo_comprobante="tesoreria.secreta@proveedor.test",
        activo=True,
    )
    ProveedorFrecuente.objects.create(
        nombre="Proveedor Inactivo Sintético",
        identificacion="30-70111222-3",
        cbu_alias="CBU.INACTIVO.0000",
        correo_comprobante="inactivo@proveedor.test",
        activo=False,
    )

    resp = client.get(reverse("gastos:presentar"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert prov_activo.nombre in html
    assert prov_activo.identificacion in html
    assert "Proveedor Inactivo Sintético" not in html
    # Garantía SPEC-013: jamás exponer CBU/alias ni correo bancario en el selector del solicitante
    assert "CBU.SECRETO.NO.EXPONER.9999" not in html
    assert "tesoreria.secreta@proveedor.test" not in html


@pytest.mark.django_db
def test_alta_con_proveedor_frecuente_crea_instantanea_inmutable_en_servidor(
    create_actor: Any, auth_client: Any
) -> None:
    user, actor = create_actor(
        "solicitante_prov_ok", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    centro = CentroCosto.objects.create(codigo="MANTENIMIENTO", nombre="MANTENIMIENTO", activo=True)
    prov = ProveedorFrecuente.objects.create(
        nombre="Ferretería Industrial Sintética",
        identificacion="30-71234567-8",
        cbu_alias="ferreteria.sintetica.cbu",
        correo_comprobante="cobros@ferreteria.test",
        activo=True,
    )

    resp = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Insumos eléctricos para aula 12",
            "monto_estimado": "42000.00",
            "tipo_flujo": "COMPRA_DIRECTA",
            "centro_costo": str(centro.pk),
            "proveedor_frecuente": str(prov.pk),
        },
    )
    assert resp.status_code == 302
    solicitud = SolicitudGasto.objects.get(concepto="Insumos eléctricos para aula 12")
    rev = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=1)
    assert rev.titular_nombre == "Ferretería Industrial Sintética"
    assert rev.identificacion == "30-71234567-8"
    assert rev.cbu_alias == "ferreteria.sintetica.cbu"
    assert rev.correo_comprobante == "cobros@ferreteria.test"
    assert rev.centro_costo == "MANTENIMIENTO"

    # Si luego se edita o desactiva el proveedor, la instantánea del trámite no cambia
    prov.cbu_alias = "nuevo.alias.despues"
    prov.activo = False
    prov.save()
    rev.refresh_from_db()
    assert rev.cbu_alias == "ferreteria.sintetica.cbu"


@pytest.mark.django_db
def test_alta_rechaza_proveedor_frecuente_simultaneo_con_datos_manuales_o_inactivo(
    create_actor: Any, auth_client: Any
) -> None:
    user, actor = create_actor(
        "solicitante_prov_err", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    prov_activo = ProveedorFrecuente.objects.create(
        nombre="Proveedor Activo Conflicto",
        identificacion="30-70000111-2",
        cbu_alias="alias.activo.111",
        correo_comprobante="activo@proveedor.test",
        activo=True,
    )
    prov_inactivo = ProveedorFrecuente.objects.create(
        nombre="Proveedor Dado De Baja",
        identificacion="30-70000222-3",
        cbu_alias="alias.baja.222",
        correo_comprobante="baja@proveedor.test",
        activo=False,
    )

    resp_conflicto = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Compra ambigua",
            "monto_estimado": "1000.00",
            "proveedor_frecuente": str(prov_activo.pk),
            "titular_nombre": "Otro Titular Manual",
            "identificacion": "20-12345678-9",
            "cbu_alias": "alias.manual.otro",
            "correo_comprobante": "manual@ejemplo.test",
        },
    )
    assert resp_conflicto.status_code == 200
    assert "proveedor_frecuente" in resp_conflicto.context["form"].errors
    assert SolicitudGasto.objects.count() == 0

    resp_inactivo = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Compra con proveedor inactivo",
            "monto_estimado": "1000.00",
            "proveedor_frecuente": str(prov_inactivo.pk),
        },
    )
    assert resp_inactivo.status_code == 200
    assert "proveedor_frecuente" in resp_inactivo.context["form"].errors
    assert SolicitudGasto.objects.count() == 0


@pytest.mark.django_db
def test_crud_proveedores_frecuentes_autorizacion_validacion_y_toggle(
    create_actor: Any, auth_client: Any
) -> None:
    sol_user, sol_actor = create_actor("sol_sin_perm", ["gastos.presentar"])
    sol_client = auth_client(sol_user, sol_actor)
    url_gestion = reverse("gastos:proveedores_frecuentes_gestion")

    resp_denied = sol_client.post(
        url_gestion,
        {
            "action": "crear_proveedor",
            "nombre": "No Permitido",
            "identificacion": "30-70000001-1",
            "cbu_alias": "alias.no.permitido",
            "correo_comprobante": "no@ejemplo.test",
        },
    )
    assert resp_denied.status_code == 403

    adm_user, adm_actor = create_actor(
        "tesorero_prov", ["gastos.decidir", "gastos.registrar_pago"]
    )
    adm_client = auth_client(adm_user, adm_actor)

    # Rechaza el literal "frecuente" como CBU/alias
    resp_frecuente = adm_client.post(
        url_gestion,
        {
            "action": "crear_proveedor",
            "nombre": "Proveedor Sin CBU Real",
            "identificacion": "30-70000002-2",
            "cbu_alias": "frecuente",
            "correo_comprobante": "sin-cbu@ejemplo.test",
            "activo": "on",
        },
    )
    assert resp_frecuente.status_code == 400
    assert MENSAJE_CBU_ALIAS_FRECUENTE in resp_frecuente.content.decode("utf-8")

    # Alta válida
    resp_ok = adm_client.post(
        url_gestion,
        {
            "action": "crear_proveedor",
            "nombre": "Insumos Químicos del Litoral",
            "identificacion": "30-70555444-9",
            "cbu_alias": "insumos.litoral.banco",
            "correo_comprobante": "pagos@litoral.test",
            "activo": "on",
        },
    )
    assert resp_ok.status_code == 302
    prov = ProveedorFrecuente.objects.get(nombre="Insumos Químicos del Litoral")
    assert prov.activo is True

    # Edición válida
    resp_edit = adm_client.post(
        url_gestion,
        {
            "action": "editar_proveedor",
            "proveedor_id": str(prov.pk),
            "nombre": "Insumos Químicos del Litoral S.A.",
            "identificacion": "30-70555444-9",
            "cbu_alias": "insumos.litoral.nuevo",
            "correo_comprobante": "cobros@litoral.test",
        },
    )
    assert resp_edit.status_code == 302
    prov.refresh_from_db()
    assert prov.nombre == "Insumos Químicos del Litoral S.A."
    assert prov.cbu_alias == "insumos.litoral.nuevo"

    # Toggle desactivar y reactivar
    url_toggle = reverse("gastos:proveedor_frecuente_toggle", kwargs={"pk": prov.pk})
    assert adm_client.post(url_toggle).status_code == 302
    prov.refresh_from_db()
    assert prov.activo is False
    assert adm_client.post(url_toggle).status_code == 302
    prov.refresh_from_db()
    assert prov.activo is True
