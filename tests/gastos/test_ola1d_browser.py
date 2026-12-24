"""Pruebas E2E en Chromium real (Playwright) para Bloque 1D (UX/UI, Opción A y sin JS)."""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.test.client import Client
from django.urls import reverse

from gastos.models import (
    CentroCosto,
    EstadoSolicitud,
    ProveedorFrecuente,
    RevisionDatosTransferencia,
)
from tests.soporte_gastos import crear_gasto_sintetico

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright


def _lanzar_navegador(p: Any) -> Any:
    """Lanza Chromium de Playwright, opcionalmente vía env, o canales Chrome/Edge."""
    exe = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", "").strip()
    if exe:
        return p.chromium.launch(executable_path=exe, headless=True)
    for kwargs in (
        {"headless": True},
        {"channel": "chrome", "headless": True},
        {"channel": "msedge", "headless": True},
    ):
        try:
            return p.chromium.launch(**kwargs)
        except Exception:
            continue
    return p.chromium.launch(headless=True)


def _obtener_cookie_sesion(user: Any) -> str:
    client = Client()
    client.force_login(user)
    return client.cookies["sessionid"].value


def _crear_contexto(
    browser: Any,
    live_server: Any,
    session_cookie_value: str,
    *,
    width: int = 1280,
    height: int = 800,
    color_scheme: str = "light",
    java_script_enabled: bool = True,
) -> Any:
    host = live_server.url.split("://")[1].split(":")[0]
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=color_scheme,
        java_script_enabled=java_script_enabled,
    )
    context.add_cookies(
        [
            {
                "name": "sessionid",
                "value": session_cookie_value,
                "domain": host,
                "path": "/",
            }
        ]
    )
    return context


def _grupos(usuario: Any, *nombres: str) -> None:
    for nombre in nombres:
        usuario.groups.add(Group.objects.get_or_create(name=nombre)[0])


@pytest.mark.django_db(transaction=True)
def test_e2e_ola1d_flujos_visuales_claro_oscuro_y_movil(
    live_server: Any,
    create_actor: Any,
    settings: Any,
    tmp_path: Path,
) -> None:
    """Verifica error summary moderno (claro/oscuro), proveedor en detalle, pago y catálogos."""
    settings.DOCUMENTOS_STORAGE_ROOT = str(tmp_path / "storage_1d_e2e")
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = "documentos.c01.ProveedorDocumentalGastos"

    sol, _ = create_actor("sol_e2e_1d", ["gastos.presentar"])
    _grupos(sol, "documentos_aporte")

    tes, _ = create_actor("tes_e2e_1d", ["gastos.decidir"])
    _grupos(
        tes,
        "gastos_pago",
        "documentos_metadatos",
        "documentos_aporte",
    )

    cc = CentroCosto.objects.create(codigo="lab-e2e-1d", nombre="Lab E2E 1D", activo=True)
    cbu_secreto = "CBU.SECRETO.E2E.1D.9988"
    correo_secreto = "privado.e2e.1d@proveedor.test"
    ProveedorFrecuente.objects.create(
        nombre="Distribuidora E2E 1D S.A.",
        identificacion="30-70965354-3",
        cbu_alias=cbu_secreto,
        correo_comprobante=correo_secreto,
        activo=True,
    )

    gasto_sol = crear_gasto_sintetico(
        solicitante=sol,
        concepto="Compra E2E Bloque 1D",
        monto_estimado=Decimal("42000.00"),
        centro_costo=cc,
        estado=EstadoSolicitud.PRESENTADA,
    )
    gasto_pago = crear_gasto_sintetico(
        solicitante=sol,
        concepto="Compra aceptada pago E2E 1D",
        monto_estimado=Decimal("55000.00"),
        centro_costo=cc,
        estado=EstadoSolicitud.ACEPTADA,
    )

    url_presentar = f"{live_server.url}{reverse('gastos:presentar')}"
    url_transfer = (
        f"{live_server.url}{reverse('gastos:datos-transferencia', kwargs={'pk': gasto_sol.pk})}"
    )
    url_docs = f"{live_server.url}{reverse('gastos:documentos', kwargs={'pk': gasto_sol.pk})}"
    url_pagar = f"{live_server.url}{reverse('gastos:pagar', kwargs={'pk': gasto_pago.pk})}"
    url_catalogos = f"{live_server.url}{reverse('gastos:gestion_catalogos')}?seccion=proveedores"

    sol_session = _obtener_cookie_sesion(sol)
    tes_session = _obtener_cookie_sesion(tes)

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1. Escritorio 1280×800 en tema claro y oscuro: .form-error-summary moderno
            for esquema in ("light", "dark"):
                ctx = _crear_contexto(
                    browser, live_server, sol_session, width=1280, height=800, color_scheme=esquema
                )
                page = ctx.new_page()
                pageerrors: list[Any] = []
                page.on("pageerror", lambda err, errs=pageerrors: errs.append(err))

                page.goto(url_presentar)
                page.wait_for_load_state("domcontentloaded")
                page.locator("button[type='submit']:has-text('Enviar solicitud')").click()
                page.wait_for_selector("#ns-error-summary")

                estilos_err = page.evaluate(
                    """() => {
                        const box = document.getElementById('ns-error-summary');
                        const ul = box.querySelector('ul');
                        const a = box.querySelector('a');
                        const csBox = getComputedStyle(box);
                        const csUl = getComputedStyle(ul);
                        const csA = getComputedStyle(a);
                        return {
                            borderLeftWidth: csBox.borderLeftWidth,
                            listStyleType: csUl.listStyleType,
                            textDecorationLine: csA.textDecorationLine,
                            bg: csBox.backgroundColor,
                            linkColor: csA.color,
                        };
                    }"""
                )
                assert estilos_err["borderLeftWidth"] == "3px", esquema
                assert estilos_err["listStyleType"] == "none", esquema
                assert estilos_err["textDecorationLine"] == "none", esquema
                assert estilos_err["bg"] != estilos_err["linkColor"], esquema
                assert pageerrors == []
                ctx.close()

            # 2. Flujo de solicitante en 1280×800: presentar, consolidación y proveedor en detalle
            ctx_sol = _crear_contexto(browser, live_server, sol_session, width=1280, height=800)
            page = ctx_sol.new_page()
            sol_errors: list[Any] = []
            page.on("pageerror", lambda err: sol_errors.append(err))

            # 2a. Copy limpio en /gastos/presentar/
            page.goto(url_presentar)
            page.wait_for_load_state("domcontentloaded")
            page.locator("#ns-transfer-details > summary").click()
            page.locator("#id_proveedor_frecuente_combobox").fill("30709653")
            page.locator("#id_proveedor_frecuente_combobox").press("Enter")
            note_ns = page.locator("#ns-transfer-details [data-prov-note]")
            note_ns.wait_for(state="visible")
            texto_ns = note_ns.inner_text()
            assert "Se usarán los datos bancarios registrados para este proveedor." in texto_ns
            assert "Distribuidora E2E 1D S.A." in texto_ns
            assert cbu_secreto in texto_ns
            assert correo_secreto in texto_ns
            assert "no se expone en el selector" not in page.content()

            # 2b. GET /datos-transferencia/ redirige 302 y abre #editar-datos-transferencia
            page.goto(url_transfer)
            page.wait_for_load_state("domcontentloaded")
            assert f"/gastos/{gasto_sol.pk}/?abrir=transferencia#datos-transferencia" in page.url
            assert page.locator("#editar-datos-transferencia").get_attribute("open") is not None
            assert "Cada guardado fija el actor" not in page.content()

            # Seleccionar Proveedor frecuente en el combobox inline del detalle y guardar
            prov_input = page.locator(
                "#editar-datos-transferencia #id_proveedor_frecuente_combobox"
            )
            assert prov_input.is_visible()
            prov_input.fill("Distribuidora E2E")
            page.locator("#id_proveedor_frecuente_listbox .gcb-option").first.click()
            manual_box = page.locator("#editar-datos-transferencia [data-transfer-manual]")
            assert not manual_box.is_visible()
            note_sd = page.locator("#editar-datos-transferencia [data-prov-note]")
            assert note_sd.is_visible()
            texto_sd = note_sd.inner_text()
            assert "Se usarán los datos bancarios registrados para este proveedor." in texto_sd
            assert "Distribuidora E2E 1D S.A." in texto_sd
            assert cbu_secreto in texto_sd
            assert correo_secreto in texto_sd
            page.locator("#editar-datos-transferencia button[type='submit']").click()
            page.wait_for_load_state("domcontentloaded")

            html_tras_guardar = page.content()
            assert "Distribuidora E2E 1D S.A." in html_tras_guardar
            assert cbu_secreto in html_tras_guardar
            assert correo_secreto in html_tras_guardar
            assert "Resguardado en el catálogo de Cooperadora" not in html_tras_guardar

            # 2c. GET /documentos/ redirige 302 y abre #cargar-respaldo
            page.goto(url_docs)
            page.wait_for_load_state("domcontentloaded")
            assert f"/gastos/{gasto_sol.pk}/?abrir=respaldo#cargar-respaldo" in page.url
            assert page.locator("#cargar-respaldo").get_attribute("open") is not None
            assert sol_errors == []
            ctx_sol.close()

            # 3. Tesorería en 1280×800: alineación de pago_form y pulido de Catálogos
            ctx_tes = _crear_contexto(browser, live_server, tes_session, width=1280, height=800)
            page_tes = ctx_tes.new_page()
            tes_errors: list[Any] = []
            page_tes.on("pageerror", lambda err: tes_errors.append(err))

            page_tes.goto(url_pagar)
            page_tes.wait_for_load_state("domcontentloaded")
            assert page_tes.locator('[popovertarget="id_monto_bruto_helptext"]').count() == 0
            assert (
                page_tes.locator('[popovertarget="id_monto_retencion_atp_helptext"]').count()
                == 1
            )
            assert page_tes.locator(".rp-chips").count() == 0
            alineacion = page_tes.evaluate(
                """() => {
                    const f = document.getElementById('id_fecha_pago').getBoundingClientRect().top;
                    const b = document.getElementById('id_monto_bruto').getBoundingClientRect().top;
                    return Math.abs(f - b);
                }"""
            )
            assert alineacion <= 1.0

            page_tes.goto(url_catalogos)
            page_tes.wait_for_load_state("domcontentloaded")
            btn_prov = page_tes.locator(
                '[data-catalog-section="proveedores"] details.catalog-add > summary'
            )
            assert btn_prov.inner_text().strip() == "Nuevo proveedor"
            assert (
                page_tes.locator(
                    'svg.catalog-ic path[d^="M12 3H5a2 2 0 0 0-2 2v14"]'
                ).count()
                == 1
            )
            assert tes_errors == []
            ctx_tes.close()

            # 4. Móvil 390×844 sin overflow horizontal ni pageerrors
            ctx_mob_sol = _crear_contexto(browser, live_server, sol_session, width=390, height=844)
            page_mob_sol = ctx_mob_sol.new_page()
            mob_sol_errors: list[Any] = []
            page_mob_sol.on("pageerror", lambda err: mob_sol_errors.append(err))
            for url in (url_presentar, url_transfer, url_docs):
                page_mob_sol.goto(url)
                page_mob_sol.wait_for_load_state("domcontentloaded")
                overflow = page_mob_sol.evaluate(
                    "() => document.documentElement.scrollWidth > window.innerWidth"
                )
                assert overflow is False, url
            assert mob_sol_errors == []
            ctx_mob_sol.close()

            ctx_mob_tes = _crear_contexto(browser, live_server, tes_session, width=390, height=844)
            page_mob_tes = ctx_mob_tes.new_page()
            mob_tes_errors: list[Any] = []
            page_mob_tes.on("pageerror", lambda err: mob_tes_errors.append(err))
            for url in (url_pagar, url_catalogos):
                page_mob_tes.goto(url)
                page_mob_tes.wait_for_load_state("domcontentloaded")
                overflow = page_mob_tes.evaluate(
                    "() => document.documentElement.scrollWidth > window.innerWidth"
                )
                assert overflow is False, url
            assert mob_tes_errors == []
            ctx_mob_tes.close()
        finally:
            browser.close()

    rev = RevisionDatosTransferencia.objects.get(solicitud=gasto_sol, numero_revision=1)
    assert rev.origen_proveedor_frecuente is True
    assert rev.cbu_alias == cbu_secreto


@pytest.mark.django_db(transaction=True)
def test_e2e_ola1d_mejora_progresiva_sin_javascript(
    live_server: Any,
    create_actor: Any,
    settings: Any,
    tmp_path: Path,
) -> None:
    """Con java_script_enabled=False, los redirects abren paneles SSR y el select nativo guarda."""
    settings.DOCUMENTOS_STORAGE_ROOT = str(tmp_path / "storage_1d_nojs")
    sol, _ = create_actor("sol_nojs_1d", ["gastos.presentar"])
    _grupos(sol, "documentos_aporte")

    prov = ProveedorFrecuente.objects.create(
        nombre="Proveedor Sin JS 1D S.R.L.",
        identificacion="30-70111222-3",
        cbu_alias="CBU.NOJS.1D.7788",
        correo_comprobante="nojs.1d@proveedor.test",
        activo=True,
    )
    gasto = crear_gasto_sintetico(
        solicitante=sol,
        concepto="Compra sin JS Bloque 1D",
        monto_estimado=Decimal("19500.00"),
        estado=EstadoSolicitud.PRESENTADA,
    )

    url_transfer = (
        f"{live_server.url}{reverse('gastos:datos-transferencia', kwargs={'pk': gasto.pk})}"
    )
    url_docs = f"{live_server.url}{reverse('gastos:documentos', kwargs={'pk': gasto.pk})}"
    session_id = _obtener_cookie_sesion(sol)

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            ctx = _crear_contexto(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                java_script_enabled=False,
            )
            page = ctx.new_page()

            # 1. GET /documentos/ abre #cargar-respaldo en SSR sin JS
            page.goto(url_docs)
            assert f"/gastos/{gasto.pk}/?abrir=respaldo#cargar-respaldo" in page.url
            assert page.locator("#cargar-respaldo").get_attribute("open") is not None
            assert page.locator('#sd-respaldo-selector input[type="file"]').is_visible()

            # 2. GET /datos-transferencia/ abre #editar-datos-transferencia en SSR sin JS
            page.goto(url_transfer)
            assert f"/gastos/{gasto.pk}/?abrir=transferencia#datos-transferencia" in page.url
            assert page.locator("#editar-datos-transferencia").get_attribute("open") is not None
            sel_prov = page.locator(
                "#editar-datos-transferencia select[name='proveedor_frecuente']"
            )
            assert sel_prov.is_visible()

            # 2a. Conflicto sin JS (proveedor + manual) devuelve error y mantiene panel abierto
            sel_prov.select_option(str(prov.pk))
            page.locator("#editar-datos-transferencia input[name='titular_nombre']").fill(
                "Conflicto Manual Sin JS"
            )
            page.locator("#editar-datos-transferencia button[type='submit']").click()
            assert page.locator("#editar-datos-transferencia").get_attribute("open") is not None
            html_conflicto = page.content()
            assert "no ambas opciones a la vez" in html_conflicto
            assert "No hay datos de transferencia informados." in html_conflicto

            # 2b. Limpiar manual y guardar solo proveedor frecuente funciona 100% sin JS
            page.locator("#editar-datos-transferencia input[name='titular_nombre']").fill("")
            page.locator("#editar-datos-transferencia button[type='submit']").click()
            html_final_nojs = page.content()
            assert "Proveedor Sin JS 1D S.R.L." in html_final_nojs
            assert prov.cbu_alias in html_final_nojs
            assert prov.correo_comprobante in html_final_nojs
            ctx.close()
        finally:
            browser.close()

    rev = RevisionDatosTransferencia.objects.get(solicitud=gasto, numero_revision=1)
    assert rev.origen_proveedor_frecuente is True
    assert rev.cbu_alias == prov.cbu_alias
