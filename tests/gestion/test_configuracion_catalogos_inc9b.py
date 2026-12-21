"""Pruebas UX/UI y flujo del Hub de Configuración y Catálogos (evolución 9B → Ola 2C-A)."""

import re
from decimal import Decimal
from pathlib import Path

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse

from gastos.models import CentroCosto
from gastos.services import obtener_base_imponible_atp

pytestmark = pytest.mark.django_db(transaction=True)


def test_configuracion_gasto_hub_secciones_switches_atp_y_sin_details_catalogos(administrador):
    CentroCosto.objects.create(codigo="lab-01", nombre="Laboratorio 01", activo=True)
    cliente = Client()
    cliente.force_login(administrador.user)
    url = reverse("gestion:configuracion", args=["GASTO"])

    # Por defecto abre Centros de costo (sin <details> contenedor heredado de catálogos)
    resp_centros = cliente.get(url)
    assert resp_centros.status_code == 200
    html_centros = resp_centros.content.decode()
    assert 'class="gestion-subnav"' in html_centros
    assert html_centros.count('class="gestion-subnav-group"') == 3
    assert ">Reglas y formularios</p>" in html_centros
    assert ">Datos históricos</p>" in html_centros
    assert "gestion-catalogos-details" not in html_centros
    assert '<span class="badge">' not in html_centros
    assert 'role="switch"' in html_centros
    assert 'aria-checked="true"' in html_centros
    assert 'class="catalog-th-actions"' in html_centros
    assert "ui-details--btn" not in html_centros
    assert 'id="catalog-action-dialog"' in html_centros
    assert 'data-catalog-modal-source="editar"' in html_centros
    assert '<th scope="col">Código</th>' not in html_centros

    # Parámetros y bloqueos expone ATP limpio (sin alícuota retirada) y ambos límites de mora
    resp_params = cliente.get(url, {"seccion": "parametros"})
    assert resp_params.status_code == 200
    html_params = resp_params.content.decode()
    assert "Parámetro de retención ATP" in html_params
    assert 'name="base_imponible_atp"' in html_params
    assert 'name="alicuota_atp"' not in html_params
    assert "Alícuota de referencia ATP (%)" not in html_params
    assert "se carga manualmente" in html_params
    assert "aplicado por defecto" not in html_params
    assert "Bloqueo por mora — Gastos" in html_params
    assert "Bloqueo por mora — Facturación" in html_params

    # Formularios separa campos adicionales y colapsa los campos base por defecto
    resp_form = cliente.get(url, {"seccion": "formularios"})
    assert resp_form.status_code == 200
    html_form = resp_form.content.decode()
    assert 'class="ui-tabs-segmented"' in html_form
    assert "Campos adicionales de Cooperadora" in html_form
    assert '<details class="ui-details gestion-base-details">' in html_form
    assert '<details class="ui-details gestion-base-details" open>' not in html_form
    assert "status-pill status-info" in html_form


def test_catalogos_desde_configuracion_guarda_preservando_seccion_activa(administrador):
    cliente = Client()
    cliente.force_login(administrador.user)
    url_config = reverse("gestion:configuracion", args=["GASTO"])
    url_centros = f"{url_config}?seccion=centros"
    url_parametros = f"{url_config}?seccion=parametros"
    url_catalogos = reverse("gastos:gestion_catalogos")

    # 1. Crear centro desde Hub → redirige a ?seccion=centros y muestra flash
    resp = cliente.post(
        url_catalogos,
        {
            "action": "crear_centro",
            "next": url_centros,
            "codigo": "lab-inc9b",
            "nombre": "Laboratorio Inc 9B",
            "activo": "on",
        },
    )
    assert resp.status_code == 302
    assert resp.url == url_centros
    html_tras_guardar = cliente.get(resp.url).content.decode()
    assert "Laboratorio Inc 9B" in html_tras_guardar
    assert "flash-messages" in html_tras_guardar

    # 2. Toggle activo desde Hub → vuelve a ?seccion=centros
    centro = CentroCosto.objects.get(codigo="lab-inc9b")
    resp_toggle = cliente.post(
        reverse("gastos:centro_costo_toggle", kwargs={"pk": centro.pk}),
        {"next": url_centros, "activo": "0"},
    )
    assert resp_toggle.status_code == 302
    assert resp_toggle.url == url_centros
    centro.refresh_from_db()
    assert centro.activo is False

    # 3. Actualizar ATP desde Hub → vuelve a ?seccion=parametros
    resp_atp = cliente.post(
        url_catalogos,
        {
            "action": "actualizar_atp",
            "next": url_parametros,
            "base_imponible_atp": "125000.00",
        },
    )
    assert resp_atp.status_code == 302
    assert resp_atp.url == url_parametros
    assert obtener_base_imponible_atp() == Decimal("125000.00")


def test_catalogos_post_invalido_desde_configuracion_rerenderiza_seccion_400(administrador):
    cliente = Client()
    cliente.force_login(administrador.user)
    url_config = reverse("gestion:configuracion", args=["GASTO"])
    url_next = f"{url_config}?seccion=parametros"
    url_catalogos = reverse("gastos:gestion_catalogos")

    resp = cliente.post(
        url_catalogos,
        {
            "action": "actualizar_atp",
            "next": url_next,
            "base_imponible_atp": "-50",
        },
    )
    assert resp.status_code == 400
    html = resp.content.decode()
    assert 'class="gestion-subnav"' in html
    assert "Parámetro de retención ATP" in html
    assert "Bloqueo por mora — Gastos" in html
    assert "errorlist" in html
    assert "Ingresá un valor mayor o igual a 0." in html
    assert "Asegúrese" not in html

    # Un next externo malicioso se descarta y cae al listado directo de catálogos
    resp_externo = cliente.post(
        url_catalogos,
        {
            "action": "actualizar_atp",
            "next": "https://externo.invalid/robar",
            "base_imponible_atp": "95000.00",
        },
    )
    assert resp_externo.status_code == 302
    assert resp_externo.url == url_catalogos


def test_campo_y_catalogos_directo_incluyen_page_back_y_sin_boton_duplicado(
    escenario, administrador
):
    cliente = Client()
    cliente.force_login(administrador.user)

    html_campo = cliente.get(reverse("gestion:campo_nuevo", args=["GASTO"])).content.decode()
    assert 'class="page-back"' in html_campo
    assert 'class="page-back-ic"' in html_campo
    assert "page-back--arrow" not in html_campo
    assert "(Opcional)" in html_campo
    assert 'class="gestion-tabs"' not in html_campo

    html_fact = cliente.get(
        reverse("gestion:configuracion", args=["FACTURACION"])
    ).content.decode()
    assert 'class="ui-tabs-segmented"' in html_fact
    assert "Formulario de facturación" in html_fact

    cliente.force_login(escenario.usuarios["o"])
    html_cat = cliente.get(reverse("gastos:gestion_catalogos")).content.decode()
    assert "Ir al listado de gastos" not in html_cat
    # Operadora sin gestion.configurar no ve pestañas vacías
    assert 'class="gestion-tabs"' not in html_cat


def test_css_gestion_y_catalogos_limpios_sin_legacy_ni_important():
    for rel in ("gestion/gestion.css", "gastos/css/gestion_catalogos.css"):
        ruta = Path(settings.BASE_DIR) / "static" / rel
        contenido = re.sub(r"/\*.*?\*/", "", ruta.read_text(encoding="utf-8"), flags=re.S)
        assert ":root" not in contenido, rel
        assert "!important" not in contenido, rel
        assert "--ref-" not in contenido, rel
        assert "#090979" not in contenido, rel
        assert "#084298" not in contenido, rel
        assert "Montserrat" not in contenido, rel

    css_cat = (
        Path(settings.BASE_DIR) / "static" / "gastos" / "css" / "gestion_catalogos.css"
    ).read_text(encoding="utf-8")
    assert ".catalog-actions > form" in css_cat
    assert ".catalog-actions form" not in css_cat

    css_base = (Path(settings.BASE_DIR) / "static" / "css" / "base.css").read_text(encoding="utf-8")
    assert ".ui-details--btn" not in css_base


def test_configuracion_parametros_tarjeta_xubio_sin_secretos(administrador, settings):
    settings.XUBIO_ENABLED = True
    settings.XUBIO_PERMITIR_SIN_CAE = False
    settings.XUBIO_CLIENT_ID = "cid-sintetico-no-mostrar"
    settings.XUBIO_CLIENT_SECRET = "csec-sintetico-no-mostrar"
    settings.XUBIO_EMPRESA_ID = "EMP-PRIV-263"
    settings.XUBIO_CUIT_EMISOR = "30700000997"
    settings.XUBIO_EXPORT_LETRA_DEFAULT = "B"
    settings.XUBIO_EXPORT_PUNTO_VENTA_DEFAULT = "00005"
    settings.XUBIO_EXPORT_MODO_IVA_DEFAULT = "GRAVADO_PRECIO_FINAL"
    settings.XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT = "21"
    settings.XUBIO_EXPORT_CUENTA_CONTABLE_CLIENTES = "Deudores por Venta"
    settings.XUBIO_EXPORT_PRODUCTO_DEFAULT = "Servicios Cooperadora"
    settings.XUBIO_MAPEO_PRODUCTOS_JSON = {"ANALISIS": "Ensayos Lab"}
    settings.XUBIO_MAPEO_CENTROS_COSTO_JSON = {"GISTAQ": "CC GISTAQ"}
    settings.XUBIO_MAPEO_CONDICION_IVA_JSON = {}

    cliente = Client()
    cliente.force_login(administrador.user)
    url = reverse("gestion:configuracion", args=["GASTO"])
    resp = cliente.get(url, {"seccion": "parametros"})
    assert resp.status_code == 200
    html = resp.content.decode()

    assert "Integración con Xubio (parámetros institucionales por entorno)" in html
    assert "API habilitada" in html
    assert "30-70000099-7" in html
    assert "Factura B · PV 00005" in html
    assert "Deudores por Venta" in html
    assert "Servicios Cooperadora" in html
    assert "variables de entorno" in html
    assert "cid-sintetico-no-mostrar" not in html
    assert "csec-sintetico-no-mostrar" not in html
    assert "EMP-PRIV-263" not in html
