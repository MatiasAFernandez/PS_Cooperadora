"""Recorridos de Avisos en Chromium real con y sin JavaScript."""

import os
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse

from avisos.models import Aviso, TipoAviso
from tests.avisos.test_http import _crear_solicitud, _crear_usuario
from tests.soporte_identidad import activar_identidad_local

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect
pytestmark = pytest.mark.django_db(transaction=True)


def _lanzar_navegador(p: Any) -> Any:
    ejecutable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", "").strip()
    if ejecutable:
        return p.chromium.launch(executable_path=ejecutable, headless=True)
    try:
        return p.chromium.launch(headless=True)
    except playwright.Error:
        for canal in ("chrome", "msedge"):
            try:
                return p.chromium.launch(channel=canal, headless=True)
            except playwright.Error:
                continue
        raise


def _crear_contexto_autenticado(browser: Any, servidor: str, sesion: str, **opciones: Any) -> Any:
    contexto = browser.new_context(**opciones)
    contexto.add_cookies([{"name": "sessionid", "value": sesion, "url": servidor}])
    return contexto


@pytest.fixture
def bandeja_autenticada(settings):
    activar_identidad_local(settings)
    usuario = _crear_usuario(
        "op_browser_avisos", grupos=["gastos_operacion"], con_cuenta_local=True
    )
    solicitante = _crear_usuario("sol_browser_avisos", grupos=["gastos_solicitante"])
    avisos = [
        Aviso.objects.create(
            destinatario=usuario,
            tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
            solicitud_id=_crear_solicitud(solicitante, numero).pk,
        )
        for numero in (1301, 1302, 1303)
    ]
    cliente = Client()
    cliente.force_login(usuario)
    return cliente.cookies["sessionid"].value, avisos


def _fila(page: Any, aviso: Aviso) -> Any:
    titulo = page.get_by_role("heading", name=f"Nueva solicitud de gasto #{aviso.solicitud_id}")
    return page.locator(".avisos-fila").filter(has=titulo)


def test_e2e_avisos_preferencias_lectura_y_navegacion(live_server, bandeja_autenticada):
    sesion, (aviso_individual, aviso_abrir, aviso_masivo) = bandeja_autenticada
    url_bandeja = f"{live_server.url}{reverse('avisos:lista')}"
    url_leer = f"{live_server.url}{reverse('avisos:leer', args=[aviso_abrir.pk])}"
    url_detalle = f"{live_server.url}{aviso_abrir.get_absolute_url()}"

    with playwright.sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            escritorio = _crear_contexto_autenticado(
                browser, live_server.url, sesion, viewport={"width": 1280, "height": 800},
                color_scheme="light",
            )
            page = escritorio.new_page()
            page.goto(url_bandeja)
            disparador = page.locator("#avisos-preferencias > summary")
            dialogo = page.locator("#avisos-preferencias-dialog")

            disparador.press("Enter")
            expect(dialogo).to_be_visible()
            expect(dialogo.get_by_role("button", name="Cerrar preferencias")).to_be_focused()
            page.keyboard.press("Escape")
            expect(dialogo).to_be_hidden()
            expect(disparador).to_be_focused()
            expect(page.locator("#avisos-preferencias > form")).to_have_count(1)

            disparador.click()
            dialogo.get_by_role("heading").hover()
            page.mouse.down()
            page.mouse.move(4, 4)
            page.mouse.up()
            expect(dialogo).to_be_visible()
            page.mouse.click(4, 4)
            expect(dialogo).to_be_hidden()
            expect(disparador).to_be_focused()

            disparador.click()
            dialogo.get_by_role("button", name="Guardar preferencias").click()
            expect(page.locator(".message-success")).to_have_text(
                "Guardaste tus preferencias de avisos."
            )
            expect(dialogo).to_be_hidden()
            expect(page.locator("#avisos-preferencias[open]")).to_have_count(0)

            badge = page.locator("#app-nav [data-avisos-contador]")
            contador = page.locator(".avisos-tab-count")
            expect(badge).to_have_text("3")
            page.evaluate("window.__noReload = true")
            fila = _fila(page, aviso_individual)
            fila.get_by_role("button", name="Marcar como leído").press("Enter")
            expect(fila.locator(".status-pill.status-neutral")).to_have_text("Leído")
            expect(fila.get_by_role("button", name="Marcar como leído")).to_have_count(0)
            expect(fila.locator("[data-aviso-abrir-url]")).to_have_count(0)
            expect(fila.get_by_role("link", name="Ver solicitud")).to_be_focused()
            expect(contador).to_have_text("2")
            expect(badge).to_have_text("2")
            assert page.evaluate("window.__noReload") is True

            with page.expect_response(url_leer) as lectura:
                _fila(page, aviso_abrir).get_by_role("link", name="Ver solicitud").click()
            assert lectura.value.request.method == "POST"
            assert lectura.value.ok
            expect(page).to_have_url(url_detalle)

            page.goto(f"{url_bandeja}?estado=no_leidos")
            expect(contador).to_have_text("1")
            page.evaluate("window.__noReload = true")
            marcar_todos = page.get_by_role("button", name="Marcar todos como leídos")
            marcar_todos.click()
            expect(page.get_by_role("heading", name="No tenés avisos sin leer")).to_be_visible()
            expect(page.locator(".avisos-resumen")).to_have_text("0 avisos sin leer")
            expect(page.locator(".avisos-lista")).to_be_hidden()
            expect(marcar_todos).to_be_hidden()
            expect(contador).to_be_hidden()
            expect(badge).to_be_hidden()
            assert page.evaluate("window.__noReload") is True

            movil = _crear_contexto_autenticado(
                browser, live_server.url, sesion, viewport={"width": 390, "height": 844},
                color_scheme="dark", has_touch=True,
            )
            page_movil = movil.new_page()
            page_movil.goto(url_bandeja)
            assert page_movil.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page_movil.locator("#avisos-preferencias > summary").tap()
            contenido_dialogo = page_movil.locator(".avisos-dialog[open] .avisos-dialog-contenido")
            expect(contenido_dialogo).to_be_visible()
            assert contenido_dialogo.evaluate("(panel) => panel.scrollWidth === panel.clientWidth")
        finally:
            browser.close()

    for aviso in (aviso_individual, aviso_abrir, aviso_masivo):
        aviso.refresh_from_db()
        assert aviso.leida_en is not None


def test_e2e_avisos_post_sin_javascript_en_movil(live_server, bandeja_autenticada):
    sesion, avisos = bandeja_autenticada
    url_no_leidos = f"{live_server.url}{reverse('avisos:lista')}?estado=no_leidos"

    with playwright.sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            contexto = _crear_contexto_autenticado(
                browser, live_server.url, sesion, viewport={"width": 390, "height": 844},
                java_script_enabled=False, color_scheme="light",
            )
            page = contexto.new_page()
            page.goto(url_no_leidos)
            detalles = page.locator("#avisos-preferencias")
            detalles.locator("summary").click()
            expect(detalles).to_have_attribute("open", "")
            expect(detalles.locator(".avisos-preferencias-panel")).to_be_visible()
            expect(detalles.locator("[data-avisos-cancelar]")).to_be_hidden()
            expect(page.locator("#avisos-preferencias-dialog")).to_be_hidden()

            detalles.get_by_role("checkbox").first.uncheck()
            detalles.get_by_role("button", name="Guardar preferencias").click()
            expect(page).to_have_url(f"{url_no_leidos}&seccion=preferencias#avisos-preferencias")
            expect(detalles).to_have_attribute("open", "")
            expect(detalles.get_by_role("checkbox").first).not_to_be_checked()

            _fila(page, avisos[0]).get_by_role("button", name="Marcar como leído").click()
            expect(page).to_have_url(url_no_leidos)
            expect(page.locator(".avisos-resumen")).to_have_text("2 avisos sin leer")
            expect(_fila(page, avisos[0])).to_have_count(0)

            page.get_by_role("button", name="Marcar todos como leídos").click()
            expect(page.locator(".message-success")).to_have_text("Marcaste 2 avisos como leídos.")
            expect(page.get_by_role("heading", name="No tenés avisos sin leer")).to_be_visible()
        finally:
            browser.close()

    for aviso in avisos:
        aviso.refresh_from_db()
        assert aviso.leida_en is not None


@pytest.mark.parametrize("ancho,alto,con_js", [(1280, 800, True), (390, 844, False)])
def test_e2e_seis_avisos_visibles_y_desplazamiento(
    live_server, bandeja_autenticada, ancho, alto, con_js,
):
    sesion, avisos = bandeja_autenticada
    Aviso.objects.bulk_create([
        Aviso(
            destinatario=avisos[0].destinatario,
            tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
            solicitud_id=numero,
        )
        for numero in range(1304, 1309)
    ])
    url = f"{live_server.url}{reverse('avisos:lista')}?estado=no_leidos"

    with playwright.sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            contexto = _crear_contexto_autenticado(
                browser, live_server.url, sesion,
                viewport={"width": ancho, "height": alto},
                java_script_enabled=con_js, has_touch=ancho == 390, reduced_motion="reduce",
            )
            page = contexto.new_page()
            page.goto(url)
            lista = page.get_by_role("region", name="Listado de avisos")
            visibles = lista.locator(".avisos-lista-inicial > li")
            restantes = lista.locator(".avisos-lista-resto > li")
            expect(lista).to_have_attribute("tabindex", "0")
            expect(visibles).to_have_count(6)
            expect(restantes).to_have_count(2)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert lista.evaluate("""(el, separacion) => {
                const borde = el.getBoundingClientRect().bottom;
                const sexto = el.querySelector('.avisos-lista-inicial > li:last-child');
                const septimo = el.querySelector('.avisos-lista-resto > li:first-child');
                const derecha = el.getBoundingClientRect().left + el.clientWidth;
                const bordeSexto = sexto.getBoundingClientRect().right;
                return getComputedStyle(el).overflowY === "auto"
                    && el.scrollWidth === el.clientWidth && el.scrollHeight > el.clientHeight
                    && sexto.getBoundingClientRect().bottom <= borde + 1
                    && septimo.getBoundingClientRect().top >= borde - 1
                    && Math.abs(derecha - bordeSexto - separacion) <= 1
                    && Math.abs(septimo.getBoundingClientRect().right - bordeSexto) <= 1;
            }""", 8 if ancho == 390 else 12)
            if con_js:
                lista.press("End")
                page.wait_for_function(
                    "(el) => Math.abs(el.scrollHeight - el.clientHeight - el.scrollTop) <= 1",
                    arg=lista.element_handle(),
                )
                lista.press("Home")
                for cantidad_restantes in (1, 0):
                    visibles.first.get_by_role("button", name="Marcar como leído").press("Enter")
                    expect(restantes).to_have_count(cantidad_restantes)
                    expect(visibles).to_have_count(6)
                expect(page.locator(".avisos-lista[tabindex]")).to_have_count(0)
                assert lista.evaluate("(el) => el.scrollHeight === el.clientHeight")
                assert lista.evaluate(
                    "(el) => getComputedStyle(el.firstElementChild).paddingInlineEnd === '0px'"
                )
            else:
                enlace = restantes.last.get_by_role("link", name="Ver solicitud")
                enlace.focus()
                expect(enlace).to_be_in_viewport()
                assert lista.evaluate("(el) => el.scrollTop > 0")
        finally:
            browser.close()
