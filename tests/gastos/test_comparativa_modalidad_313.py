"""Comparativa de modalidades en el reporte directivo de gastos (#313)."""

import re
from datetime import date, datetime
from decimal import Decimal
from html import unescape
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from django.urls import reverse
from django.utils import timezone

from gastos.models import CentroCosto, EstadoSolicitud, PagoExterno, SolicitudGasto, TipoFlujoGasto
from gastos.reports import obtener_reporte_cuatrimestral_gastos
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db
COMPRA = TipoFlujoGasto.COMPRA_DIRECTA
REINTEGRO = TipoFlujoGasto.REINTEGRO


@pytest.fixture
def movimiento(create_actor):
    solicitante, _ = create_actor("sol_313", ["gastos.presentar"])

    def crear(centro, flujo, monto, mes=4, *, pago=None, atp="0.00"):
        gasto = crear_gasto_sintetico(
            concepto=f"Prueba de modalidad {flujo}",
            monto_estimado=Decimal(monto),
            unidad_requirente="",
            solicitante=solicitante,
            estado=EstadoSolicitud.ACEPTADA,
            centro_costo=centro,
            tipo_flujo=flujo,
        )
        SolicitudGasto.objects.filter(pk=gasto.pk).update(
            fecha_creacion=timezone.make_aware(datetime(2024, mes, 1, 12))
        )
        if pago:
            PagoExterno.objects.create(
                solicitud=gasto,
                monto_bruto=Decimal(monto),
                monto_retencion_atp=Decimal(atp),
                importe=Decimal(monto) - Decimal(atp),
                fecha_pago=date(2024, pago, 15),
                referencia_documental=f"respaldo-sintetico-{gasto.pk}",
                huella_idempotencia=f"{gasto.pk:064x}",
            )

    return crear


@pytest.fixture
def centro_mixto(movimiento):
    centro = CentroCosto.objects.create(codigo="M313", nombre="Centro mixto")
    movimiento(centro, COMPRA, "120000.00", pago=4, atp="3600.00")
    movimiento(centro, REINTEGRO, "40000.00", pago=4)
    movimiento(centro, COMPRA, "1350.10")
    movimiento(centro, REINTEGRO, "2150.15")
    return centro


@pytest.fixture
def lector(create_actor, auth_client):
    usuario, _ = create_actor("lector_313", ["gastos.consultar_todas"])
    return auth_client(usuario)


def _comprobar_sumas(reporte):
    assert [(m.codigo, m.nombre) for m in reporte.modalidades] == [
        (COMPRA, "Compra directa"),
        (REINTEGRO, "Reintegro"),
    ]
    for campo in (
        "cantidad_solicitudes",
        "monto_solicitado",
        "cantidad_comprometida",
        "monto_comprometido",
        "cantidad_pagos",
        "monto_erogado_bruto",
        "monto_retencion_atp",
        "monto_neto_transferido",
        "porcentaje_gasto",
    ):
        total = getattr(reporte.totales, campo)
        assert sum(getattr(m, campo) for m in reporte.modalidades) == total, campo
        if campo != "porcentaje_gasto":
            assert sum(getattr(c, campo) for c in reporte.centros_costo) == total, campo
    for m in reporte.modalidades:
        assert m.monto_erogado_bruto == m.monto_retencion_atp + m.monto_neto_transferido


def test_modalidades_por_corte_y_centro(
    centro_mixto, movimiento, monkeypatch, django_assert_max_num_queries
):
    otro = CentroCosto.objects.create(codigo="S313", nombre="Segundo centro")
    movimiento(otro, COMPRA, "10001.00", 5, pago=5)
    movimiento(otro, REINTEGRO, "9999.00", 5, pago=5)
    # Solicitud del C2 pagada en C3. No es un compromiso pendiente.
    movimiento(otro, REINTEGRO, "60000.80", 8, pago=12, atp="1800.02")
    monkeypatch.setattr(timezone, "localdate", lambda: date(2025, 1, 10))

    with django_assert_max_num_queries(9):
        anual = obtener_reporte_cuatrimestral_gastos(2024)
    _comprobar_sumas(anual)
    compra, reintegro = anual.modalidades
    assert compra.cantidad_solicitudes == 3
    assert compra.monto_solicitado == Decimal("131351.10")
    assert compra.monto_comprometido == Decimal("1350.10")
    assert compra.monto_erogado_bruto == Decimal("130001.00")
    assert compra.monto_retencion_atp == Decimal("3600.00")
    assert reintegro.cantidad_solicitudes == 4
    assert reintegro.monto_comprometido == Decimal("2150.15")
    assert reintegro.monto_erogado_bruto == Decimal("109999.80")
    assert reintegro.monto_retencion_atp == Decimal("1800.02")

    c1 = obtener_reporte_cuatrimestral_gastos(2024, corte="C1")
    centro = obtener_reporte_cuatrimestral_gastos(2024, centro_costo_id=centro_mixto.pk)
    _comprobar_sumas(c1)
    _comprobar_sumas(centro)
    assert c1.modalidades == centro.modalidades
    compra, reintegro = c1.modalidades
    assert compra.porcentaje_gasto == Decimal("75.00")
    assert reintegro.porcentaje_gasto == Decimal("25.00")
    assert compra.porcentaje_bruto_grafico == Decimal("100.00")
    assert reintegro.porcentaje_bruto_grafico == Decimal("33.33")
    assert compra.porcentaje_atp_grafico == Decimal("3.00")
    assert reintegro.porcentaje_atp_grafico == 0

    c2 = obtener_reporte_cuatrimestral_gastos(2024, corte="C2")
    _comprobar_sumas(c2)
    assert c2.modalidades[1].cantidad_solicitudes == 2
    assert c2.modalidades[1].cantidad_comprometida == 0
    assert c2.modalidades[1].cantidad_pagos == 1
    assert c2.modalidades[0].porcentaje_gasto == Decimal("50.01")
    assert c2.modalidades[1].porcentaje_gasto == Decimal("49.99")

    c3 = obtener_reporte_cuatrimestral_gastos(2024, corte="C3")
    mes = obtener_reporte_cuatrimestral_gastos(2025, corte="MES_ANT")
    _comprobar_sumas(c3)
    _comprobar_sumas(mes)
    assert mes.modalidades == c3.modalidades
    assert mes.modalidades[1].cantidad_solicitudes == 0
    assert mes.modalidades[1].monto_neto_transferido == Decimal("58200.78")
    assert mes.modalidades[1].porcentaje_gasto == Decimal("100.00")


@pytest.mark.parametrize("flujo, bruto", [(COMPRA, "120000.00"), (REINTEGRO, "40000.00")])
def test_filtro_modalidad_conserva_ambas_filas(centro_mixto, flujo, bruto):
    reporte = obtener_reporte_cuatrimestral_gastos(
        2024, corte="C1", centro_costo_id=centro_mixto.pk, modalidad=flujo
    )
    _comprobar_sumas(reporte)
    assert reporte.totales.monto_erogado_bruto == Decimal(bruto)
    for fila in reporte.modalidades:
        if fila.codigo == flujo:
            assert fila.cantidad_solicitudes == 2
            assert fila.cantidad_comprometida == fila.cantidad_pagos == 1
            assert fila.porcentaje_gasto == Decimal("100.00")
        else:
            assert all(v == 0 for k, v in vars(fila).items() if k not in ("codigo", "nombre"))


def test_periodo_vacio_y_compromiso_sin_pagos(movimiento):
    centro = CentroCosto.objects.create(codigo="V313", nombre="Centro sin pagos")
    movimiento(centro, COMPRA, "0.15")
    for anio, cantidad in [(2023, 0), (2024, 1)]:
        reporte = obtener_reporte_cuatrimestral_gastos(anio)
        _comprobar_sumas(reporte)
        assert reporte.modalidades[0].cantidad_comprometida == cantidad
        for fila in reporte.modalidades:
            assert fila.porcentaje_gasto == Decimal("0.00")
            assert fila.porcentaje_bruto_grafico == fila.porcentaje_atp_grafico == 0


def test_acceso_requiere_consultar_todas(create_actor, auth_client, client):
    url = reverse("gastos:reporte_cuatrimestral")
    assert client.get(url).status_code == 302
    usuario, _ = create_actor("sin_permiso_313", ["gastos.presentar"])
    denegada = auth_client(usuario).get(url, {"modalidad": REINTEGRO})
    assert denegada.status_code == 403
    assert b"comparativa-modalidad" not in denegada.content


def _comparativa(respuesta):
    assert respuesta.status_code == 200
    bloque = (
        respuesta.content.decode().split('id="comparativa-modalidad"', 1)[1].split("</section>")[0]
    )
    enlaces = re.findall(r'href="([^"]+)"', bloque)
    assert len(enlaces) == 2
    return bloque, [dict(parse_qsl(urlsplit(unescape(e)).query)) for e in enlaces]


@pytest.fixture
def filtros(centro_mixto):
    return {
        "anio": "2024",
        "corte": "C1",
        "centro_costo": str(centro_mixto.pk),
        "sin_actividad": "1",
    }


def test_html_y_enlaces_de_modalidad(filtros, lector):
    url = reverse("gastos:reporte_cuatrimestral")
    bloque, enlaces = _comparativa(lector.get(url, filtros))
    assert "Comparativa por modalidad" in bloque
    assert bloque.count('<th scope="row">') == 2
    assert "75,00 %" in bloque and "25,00 %" in bloque
    assert "$ 116.400,00" in bloque and "$ 2.150,15" in bloque
    for indice, flujo in enumerate((COMPRA, REINTEGRO)):
        assert enlaces[indice] == {**filtros, "modalidad": flujo}
        filtrada = lector.get(url, enlaces[indice])
        bloque, acciones = _comparativa(filtrada)
        assert filtrada.context["modalidad"] == flujo
        assert "Quitar filtro" in bloque and "$ 0,00" in bloque
        assert ">100,00 %<" in bloque and ">0,00 %<" in bloque
        assert acciones[indice] == filtros
        assert acciones[1 - indice] == enlaces[1 - indice]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("ancho, alto", [(1280, 800), (390, 844)])
def test_comparativa_chromium_sin_js(live_server, settings, filtros, lector, ancho, alto):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    url = live_server.url + reverse("gastos:reporte_cuatrimestral") + "?" + urlencode(filtros)
    sesion = settings.SESSION_COOKIE_NAME
    cookie = {"name": sesion, "value": lector.cookies[sesion].value, "url": live_server.url}
    with sync_playwright() as playwright:
        navegador = playwright.chromium.launch()
        pagina = navegador.new_page(
            viewport={"width": ancho, "height": alto},
            has_touch=ancho == 390,
            java_script_enabled=False,
        )
        pagina.context.add_cookies([cookie])
        assert pagina.goto(url).status == 200
        bloque = pagina.locator("#comparativa-modalidad")
        tabla = bloque.get_by_role("table", name="Comparativa por modalidad")
        assert tabla.is_visible()
        assert tabla.get_by_role("columnheader").count() == 7
        assert pagina.evaluate("document.documentElement.scrollWidth - innerWidth") == 0
        assert bloque.evaluate("el => el.scrollWidth === el.clientWidth")
        barra = bloque.locator(".rep-modalidades-barra")
        compra = barra.locator("span").first.bounding_box()["width"]
        assert compra / barra.bounding_box()["width"] == pytest.approx(0.75, abs=0.001)

        pagina.get_by_role("link", name="Ver desglose por centro").focus()
        for nombre in ("Compra directa", "Reintegro"):
            pagina.keyboard.press("Tab")
            enlace = bloque.get_by_role("link", name=f"Filtrar por {nombre}")
            assert enlace.evaluate("el => el.matches(':focus-visible')")
            assert enlace.evaluate("el => getComputedStyle(el).outlineStyle !== 'none'")
            altura = enlace.bounding_box()["height"]
            assert altura >= 44 if ancho == 390 else 32 <= altura <= 36

        pagina.keyboard.press("Enter")
        pagina.wait_for_url("**/*modalidad=REINTEGRO*")
        parametros = dict(parse_qsl(urlsplit(pagina.url).query))
        assert parametros == {**filtros, "modalidad": REINTEGRO}
        assert "100,00 %" in bloque.inner_text()
        assert pagina.evaluate("document.documentElement.scrollWidth - innerWidth") == 0
        bloque.get_by_role("link", name="Quitar filtro de Reintegro").press("Enter")
        pagina.wait_for_url(url + "#comparativa-modalidad")
        assert "75,00 %" in bloque.inner_text()

        # A4 con márgenes de 12 mm a 96 ppp.
        pagina.set_viewport_size({"width": 703, "height": 1032})
        pagina.emulate_media(media="print")
        assert tabla.locator("thead").is_visible()
        assert bloque.get_by_role("link").count() == 0
        assert bloque.evaluate("el => getComputedStyle(el).breakInside === 'avoid'")
        assert bloque.evaluate("el => el.scrollWidth === el.clientWidth")
        assert pagina.pdf(format="A4", prefer_css_page_size=True).startswith(b"%PDF")
        navegador.close()
