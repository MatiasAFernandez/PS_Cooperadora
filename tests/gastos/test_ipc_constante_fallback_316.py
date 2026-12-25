"""Pruebas de Issue #316: valuación IPC constante por defecto con fallback total a nominales."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from gastos.models import CentroCosto, EstadoSolicitud, SolicitudGasto
from gastos.models_historicos import IndiceIPCMensual
from gastos.reportes_historicos import contexto_reporte_historico
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import asegurar_cuenta_local

SIN_DESBORDE = "document.documentElement.scrollWidth <= document.documentElement.clientWidth"


def _crear_usuario(username, grupos):
    usuario = get_user_model().objects.create_user(
        username=username, email=f"{username}@example.test"
    )
    asegurar_cuenta_local(usuario)
    usuario.groups.set([Group.objects.get_or_create(name=g)[0] for g in grupos])
    return usuario


def _crear_solicitud(usuario, centro, fecha, monto, concepto="Gasto sintético"):
    solicitud = crear_gasto_sintetico(
        solicitante=usuario,
        concepto=concepto,
        monto_estimado=Decimal(monto),
        centro_costo=centro,
        estado=EstadoSolicitud.PRESENTADA,
    )
    SolicitudGasto.objects.filter(pk=solicitud.pk).update(
        fecha_creacion=datetime(fecha.year, fecha.month, fecha.day, 12, 0, tzinfo=UTC)
    )
    return solicitud


@pytest.mark.django_db
def test_default_constante_con_ipc_completo_y_nominal_explicito():
    usuario = _crear_usuario("ipc316_full", ("gastos_lectura",))
    centro_a = CentroCosto.objects.create(codigo="CC-A316", nombre="Centro Alfa", activo=True)
    centro_b = CentroCosto.objects.create(codigo="CC-B316", nombre="Centro Beta", activo=True)
    _crear_solicitud(usuario, centro_a, date(2024, 1, 10), "100.00")
    _crear_solicitud(usuario, centro_b, date(2024, 2, 15), "200.00")
    IndiceIPCMensual.objects.create(anio=2024, mes=1, indice_nivel=Decimal("50.0000"))
    IndiceIPCMensual.objects.create(anio=2024, mes=2, indice_nivel=Decimal("100.0000"))

    # Default con IPC completo -> pesos constantes
    rep_def = contexto_reporte_historico({})
    assert rep_def["moneda"] == "constante"
    assert rep_def["moneda_solicitada"] == "constante"
    assert rep_def["fallback_nominal"] is False
    assert rep_def["moneda_por_defecto_constante"] is True
    assert rep_def["disponible"] is True
    assert rep_def["total"] == Decimal("400.00")
    assert rep_def["promedio"] == Decimal("200.00")
    assert rep_def["referencias"] == [
        (3, Decimal("600.00")),
        (6, Decimal("1200.00")),
        (12, Decimal("2400.00")),
    ]

    # ?moneda=nominal con IPC completo -> respeta nominal sin fallback
    rep_nom = contexto_reporte_historico({"moneda": "nominal"})
    assert rep_nom["moneda"] == "nominal"
    assert rep_nom["moneda_solicitada"] == "nominal"
    assert rep_nom["fallback_nominal"] is False
    assert rep_nom["moneda_por_defecto_constante"] is False
    assert rep_nom["total"] == Decimal("300.00")

    cliente = Client()
    cliente.force_login(usuario)
    url = reverse("gestion:reporte_historico")

    resp_def = cliente.get(url)
    assert resp_def.status_code == 200
    assert resp_def.context["moneda"] == "constante"
    assert resp_def.context["moneda_solicitada"] == "constante"
    assert resp_def.context["fallback_nominal"] is False
    html_def = resp_def.content.decode("utf-8")
    assert "Constante · 02/2024" in html_def
    assert "hist-notice--warning" not in html_def

    resp_nom = cliente.get(f"{url}?moneda=nominal")
    assert resp_nom.status_code == 200
    assert resp_nom.context["moneda"] == "nominal"
    assert resp_nom.context["moneda_solicitada"] == "nominal"
    assert resp_nom.context["fallback_nominal"] is False
    html_nom = resp_nom.content.decode("utf-8")
    assert "hist-notice--warning" not in html_nom
    assert '<input type="hidden" name="moneda" value="nominal">' in html_nom


@pytest.mark.django_db
def test_fallback_total_nominal_sin_mezclar_y_preservacion_al_filtrar():
    usuario = _crear_usuario("ipc316_fall", ("gastos_lectura", "gestion_configuracion"))
    centro_a = CentroCosto.objects.create(codigo="CC-F1", nombre="Laboratorio Sur", activo=True)
    centro_b = CentroCosto.objects.create(codigo="CC-F2", nombre="Taller Norte", activo=True)
    # 2023 sin IPC, 2024 con IPC completo
    _crear_solicitud(usuario, centro_a, date(2023, 5, 10), "500.00")
    _crear_solicitud(usuario, centro_b, date(2024, 1, 15), "100.00")
    IndiceIPCMensual.objects.create(anio=2024, mes=1, indice_nivel=Decimal("100.0000"))

    nominal_ref = contexto_reporte_historico({"moneda": "nominal"})
    rep_def = contexto_reporte_historico({})
    rep_const = contexto_reporte_historico({"moneda": "constante"})

    for rep in (rep_def, rep_const):
        assert rep["moneda"] == "nominal"
        assert rep["moneda_solicitada"] == "constante"
        assert rep["fallback_nominal"] is True
        assert rep["disponible"] is True
        assert rep["total"] == Decimal("600.00") == nominal_ref["total"]
        assert rep["promedio"] == nominal_ref["promedio"]
        assert rep["anual"] == nominal_ref["anual"]
        assert rep["estacionalidad_12"] == nominal_ref["estacionalidad_12"]
        assert rep["centros"] == nominal_ref["centros"]
        assert rep["centros"][0]["etiqueta"] == "Laboratorio Sur"
        assert rep["referencias"] == []
        assert rep["faltantes"] == [date(2023, 5, 1)]

    cliente = Client()
    cliente.force_login(usuario)
    url = reverse("gestion:reporte_historico")

    # Default con IPC faltante -> fallback nominal + banner de advertencia + hidden=constante
    resp = cliente.get(url)
    assert resp.status_code == 200
    assert resp.context["moneda"] == "nominal"
    assert resp.context["moneda_solicitada"] == "constante"
    assert resp.context["fallback_nominal"] is True
    html = resp.content.decode("utf-8")
    assert "hist-notice--warning" in html
    assert "05/2023" in html
    assert "pesos nominales" in html
    assert "Nominal (IPC incompleto)" in html
    assert "Cargar índices IPC" in html
    assert '<input type="hidden" name="moneda" value="constante">' in html
    assert html.index("Pesos constantes (IPC)") < html.index("Pesos nominales")

    # ?moneda=nominal con IPC faltante -> nota sutil sin banner de advertencia
    resp_nom = cliente.get(f"{url}?moneda=nominal")
    assert resp_nom.status_code == 200
    html_nom = resp_nom.content.decode("utf-8")
    assert "hist-notice--subtle" in html_nom
    assert "hist-notice--warning" not in html_nom

    # Al acotar a 2024 (IPC completo) preservando moneda=constante -> retoma constante
    resp_2024 = cliente.get(f"{url}?moneda=constante&anio_desde=2024")
    assert resp_2024.status_code == 200
    assert resp_2024.context["moneda"] == "constante"
    assert resp_2024.context["moneda_solicitada"] == "constante"
    assert resp_2024.context["fallback_nominal"] is False
    html_2024 = resp_2024.content.decode("utf-8")
    assert "Constante · 01/2024" in html_2024
    assert "hist-notice--warning" not in html_2024


@pytest.mark.django_db
def test_permisos_reporte_y_enlace_cargar_ipc_y_details_mas_de_12_faltantes():
    sin_permiso = _crear_usuario("ipc316_noperm", ())
    solo_lectura = _crear_usuario("ipc316_lectura", ("gastos_lectura",))
    con_config = _crear_usuario("ipc316_config", ("gastos_lectura", "gestion_configuracion"))
    centro = CentroCosto.objects.create(codigo="CC-P316", nombre="Centro Permisos", activo=True)

    # 13 meses sin IPC para disparar <details> (>12 faltantes)
    for mes in range(1, 13):
        _crear_solicitud(solo_lectura, centro, date(2023, mes, 5), "10.00")
    _crear_solicitud(solo_lectura, centro, date(2024, 1, 5), "10.00")

    url = reverse("gestion:reporte_historico")

    c_sin = Client()
    c_sin.force_login(sin_permiso)
    assert c_sin.get(url).status_code == 403

    c_lec = Client()
    c_lec.force_login(solo_lectura)
    resp_lec = c_lec.get(url)
    assert resp_lec.status_code == 200
    html_lec = resp_lec.content.decode("utf-8")
    assert "hist-notice--warning" in html_lec
    assert "Ver todos los meses faltantes (13)" in html_lec
    assert "Cargar índices IPC" not in html_lec

    c_cfg = Client()
    c_cfg.force_login(con_config)
    resp_cfg = c_cfg.get(url)
    assert resp_cfg.status_code == 200
    assert "Cargar índices IPC" in resp_cfg.content.decode("utf-8")


@pytest.mark.django_db(transaction=True)
def test_browser_ipc_constante_fallback_nominal_escritorio_movil_teclado_y_sin_js(live_server):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    from tests.test_ola2c_a_browser import (
        _cookie_sesion,
        _crear_contexto,
        _lanzar_navegador,
    )

    usuario = _crear_usuario("ipc316_e2e", ("gastos_lectura", "gestion_configuracion"))
    centro = CentroCosto.objects.create(codigo="CC-E2E", nombre="Centro Simulado", activo=True)
    _crear_solicitud(usuario, centro, date(2023, 4, 10), "250.00")
    _crear_solicitud(usuario, centro, date(2024, 2, 10), "150.00")
    IndiceIPCMensual.objects.create(anio=2024, mes=2, indice_nivel=Decimal("100.0000"))

    sesion = _cookie_sesion(usuario)
    url = live_server.url + reverse("gestion:reporte_historico")

    with sync_playwright() as playwright:
        browser = _lanzar_navegador(playwright)
        try:
            # 1. Escritorio 1280x800 y móvil 390x844 con JS activo
            for ancho, alto in ((1280, 800), (390, 844)):
                contexto = _crear_contexto(
                    browser, live_server, sesion, width=ancho, height=alto, color_scheme="light"
                )
                try:
                    page = contexto.new_page()
                    errores = []
                    page.on("pageerror", lambda err, lista=errores: lista.append(err))
                    resp = page.goto(url)
                    assert resp and resp.status == 200
                    assert page.evaluate(SIN_DESBORDE), ancho

                    # Orden de pills: Constante primero, Nominal segundo
                    pills = page.locator(".hist-pills-2 .pill")
                    assert pills.count() == 2
                    assert pills.nth(0).inner_text().strip() == "Pesos constantes (IPC)"
                    assert pills.nth(1).inner_text().strip() == "Pesos nominales"
                    assert pills.nth(0).get_attribute("aria-current") == "page"

                    # Ergonomía táctil / escritorio
                    for idx in (0, 1):
                        altura = pills.nth(idx).bounding_box()["height"]
                        if ancho == 390:
                            assert altura >= 44, (idx, altura)
                        else:
                            assert 32 <= altura <= 40, (idx, altura)

                    # Banner de fallback visible y KPIs con monto real (sin "—")
                    aviso = page.locator(".hist-notice--warning")
                    assert aviso.is_visible()
                    assert aviso.get_attribute("role") == "status"
                    assert "04/2023" in aviso.inner_text()
                    assert "pesos nominales" in aviso.inner_text().lower()
                    assert page.locator("#historico-total").inner_text().strip() != "—"

                    # Teclado: foco en el pill de Valuación
                    if ancho == 1280:
                        pills.nth(0).focus()
                        assert page.evaluate(
                            "document.activeElement.textContent.trim()"
                        ) == "Pesos constantes (IPC)"
                        page.keyboard.press("Tab")
                        assert page.evaluate(
                            "document.activeElement.textContent.trim()"
                        ) == "Pesos nominales"

                    assert errores == []
                finally:
                    contexto.close()

            # 2. Navegación sin JavaScript (cambio a nominal y vuelta a constante + filtro 2024)
            contexto_nojs = _crear_contexto(
                browser,
                live_server,
                sesion,
                width=390,
                height=844,
                color_scheme="light",
                java_script_enabled=False,
            )
            try:
                page = contexto_nojs.new_page()
                resp = page.goto(url)
                assert resp and resp.status == 200
                assert page.evaluate(SIN_DESBORDE)
                assert page.locator(".hist-notice--warning").is_visible()

                # Cambiar a Pesos nominales sin JS
                page.get_by_role("link", name="Pesos nominales").click()
                page.wait_for_load_state("domcontentloaded")
                assert "moneda=nominal" in page.url
                assert page.locator(".hist-notice--warning").count() == 0
                assert page.locator(".hist-notice--subtle").is_visible()
                assert page.evaluate(SIN_DESBORDE)

                # Volver a Pesos constantes sin JS
                page.get_by_role("link", name="Pesos constantes (IPC)").click()
                page.wait_for_load_state("domcontentloaded")
                assert "moneda=constante" in page.url
                assert page.locator(".hist-notice--warning").is_visible()

                # Filtrar a 2024 (IPC completo) preservando moneda=constante sin JS
                page.goto(f"{url}?moneda=constante&anio_desde=2024")
                assert page.locator(".hist-notice--warning").count() == 0
                assert "Constante · 02/2024" in page.content()
                assert page.evaluate(SIN_DESBORDE)
            finally:
                contexto_nojs.close()
        finally:
            browser.close()
