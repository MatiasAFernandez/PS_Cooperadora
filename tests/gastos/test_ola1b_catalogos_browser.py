"""Pruebas E2E en Chromium real (Playwright) para Bloque 1B: switches AJAX, modales y buscador."""

import os
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.test.client import Client
from django.urls import reverse

from gastos.models import CentroCosto, ProveedorFrecuente

playwright = pytest.importorskip("playwright.sync_api")
sync_playwright = playwright.sync_playwright
expect = playwright.expect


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


def _crear_contexto_autenticado(
    browser: Any,
    live_server: Any,
    session_cookie_value: str,
    *,
    width: int = 1280,
    height: int = 800,
    java_script_enabled: bool = True,
) -> Any:
    host = live_server.url.split("://")[1].split(":")[0]
    context = browser.new_context(
        viewport={"width": width, "height": height},
        java_script_enabled=java_script_enabled,
        color_scheme="light",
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


@pytest.mark.django_db(transaction=True)
def test_e2e_catalogos_switches_ajax_rollback_modales_y_buscador_proveedores(
    live_server: Any,
    create_actor: Any,
) -> None:
    """Verifica switches AJAX sin recarga, rollback, modales <dialog>, buscador CUIT y móvil."""
    user, _ = create_actor("tes_e2e_1b", ["gastos.decidir", "gastos.consultar_todas"])
    g_pago, _ = Group.objects.get_or_create(name="demo_gastos_pago")
    user.groups.add(g_pago)

    for i in range(1, 9):
        CentroCosto.objects.create(
            codigo=f"area-sintetica-{i:02d}",
            nombre=f"Área Sintética {i:02d}",
            activo=True,
        )
    cc_biblio = CentroCosto.objects.create(codigo="biblioteca", nombre="Biblioteca", activo=True)
    cc_quimica = CentroCosto.objects.create(
        codigo="lab-quimica", nombre="Lab Química", activo=True
    )
    prov_norte = ProveedorFrecuente.objects.create(
        nombre="Ferretería Norte S.R.L.",
        identificacion="30-70965354-3",
        cbu_alias="ferreteria.norte.coop",
        correo_comprobante="pagos@ferreteria.test",
        activo=True,
    )
    ProveedorFrecuente.objects.create(
        nombre="Librería Sur S.A.",
        identificacion="30-70112233-9",
        cbu_alias="libreria.sur.coop",
        correo_comprobante="cobros@libreria.test",
        activo=False,
    )

    url_catalogos = f"{live_server.url}{reverse('gastos:gestion_catalogos')}"
    session_id = _obtener_cookie_sesion(user)

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1. Escritorio 1280×800
            ctx = _crear_contexto_autenticado(
                browser, live_server, session_id, width=1280, height=800
            )
            page = ctx.new_page()
            page.goto(url_catalogos)
            page.wait_for_load_state("domcontentloaded")

            # Marca en window para garantizar que los switches NO recargan la página
            page.evaluate("() => { window.__noReload = 'ok-1b'; }")

            # 1a. Nuevo centro abre el diálogo nativo
            dialog = page.locator("#catalog-action-dialog")
            centros_sec = page.locator('[data-catalog-section="centros"]')
            provs_sec = page.locator('[data-catalog-section="proveedores"]')

            centros_sec.locator("details.catalog-add > summary").click()
            assert dialog.is_visible()
            assert page.locator("#catalog-dialog-title").inner_text().strip() == (
                "Nuevo centro de costo"
            )
            page.keyboard.press("Escape")
            assert not dialog.is_visible()
            expect(centros_sec.locator("[data-catalog-pagination]")).to_be_hidden()

            # 1b. Switch AJAX de centro sin recarga, conservando filtro, foco y contador
            centros_count = centros_sec.locator("[data-catalog-count]")
            assert centros_count.inner_text().strip() == "10 centros · 10 activos"

            centros_sec.locator("#catalog-search").fill("quimica")
            assert centros_count.inner_text().strip() == "Mostrando 1 de 10 centros"

            row_quimica = centros_sec.locator('tr[data-catalog-code="lab-quimica"]')
            sw_quimica = row_quimica.locator("button.catalog-switch")
            assert sw_quimica.get_attribute("aria-checked") == "true"

            sw_quimica.focus()
            with page.expect_response(
                lambda r: f"/centros-costo/{cc_quimica.pk}/toggle/" in r.url and r.status == 200
            ):
                page.keyboard.press("Enter")

            assert page.evaluate("() => window.__noReload") == "ok-1b"
            assert centros_sec.locator("#catalog-search").input_value() == "quimica"
            expect(row_quimica).to_have_attribute("data-status", "inactivo")
            expect(sw_quimica).to_have_attribute("aria-checked", "false")
            expect(sw_quimica).to_be_focused()
            assert row_quimica.locator(".catalog-switch-label").inner_text().strip() == "Inactivo"
            assert "desactivado" in centros_sec.locator("[data-catalog-live]").inner_text()

            centros_sec.locator("#catalog-search").fill("")
            assert centros_count.inner_text().strip() == "10 centros · 9 activos"

            # 1c. Rollback limpio ante error HTTP 500 simulado en toggle de Biblioteca
            row_biblio = centros_sec.locator('tr[data-catalog-code="biblioteca"]')
            sw_biblio = row_biblio.locator("button.catalog-switch")
            assert sw_biblio.get_attribute("aria-checked") == "true"

            page.route(
                f"**/centros-costo/{cc_biblio.pk}/toggle/",
                lambda route: route.fulfill(
                    status=500,
                    content_type="application/json",
                    body='{"ok": false, "error": "Error simulado de prueba."}',
                ),
            )
            sw_biblio.click()
            err_box = centros_sec.locator("[data-catalog-error]")
            err_box.wait_for(state="visible")
            assert "Error simulado de prueba." in err_box.inner_text()
            assert sw_biblio.get_attribute("aria-checked") == "true"
            assert row_biblio.get_attribute("data-status") == "activo"
            assert centros_count.inner_text().strip() == "10 centros · 9 activos"
            page.unroute(f"**/centros-costo/{cc_biblio.pk}/toggle/")

            # 1d. El hub abre la sección Proveedores de forma independiente.
            subnav = page.locator(".gestion-subnav")
            subnav.get_by_role("link", name="Proveedores frecuentes").click()
            expect(page).to_have_url(f"{url_catalogos}?seccion=proveedores")
            expect(centros_sec).to_have_count(0)
            page.evaluate("() => { window.__noReload = 'ok-1b'; }")

            provs_sec.locator("details.catalog-add > summary").click()
            expect(dialog).to_be_visible()
            expect(page.locator("#catalog-dialog-title")).to_have_text("Nuevo proveedor frecuente")
            chk_prov = dialog.locator("#id_proveedor_activo")
            expect(chk_prov).to_be_checked()
            dialog.locator('label[for="id_proveedor_activo"]').click()
            expect(chk_prov).not_to_be_checked()
            page.mouse.click(5, 5)
            expect(dialog).to_be_hidden()

            # Buscador por CUIT sin guiones y switch AJAX con conservación de scroll.
            provs_count = provs_sec.locator("[data-catalog-count]")
            assert provs_count.inner_text().strip() == "2 proveedores · 1 activo"

            prov_search = provs_sec.locator("#catalog-proveedores-search")
            prov_search.fill("30709653")
            assert provs_count.inner_text().strip() == "Mostrando 1 de 2 proveedores"
            row_norte = provs_sec.locator('tr[data-catalog-cuit="30-70965354-3"]')
            row_sur = provs_sec.locator('tr[data-catalog-cuit="30-70112233-9"]')
            assert row_norte.is_visible()
            assert not row_sur.is_visible()

            sw_norte = row_norte.locator("button.catalog-switch")
            sw_norte.scroll_into_view_if_needed()
            scroll_antes = page.evaluate("() => window.scrollY")

            with page.expect_response(
                lambda r: f"/proveedores-frecuentes/{prov_norte.pk}/toggle/" in r.url
                and r.status == 200
            ):
                sw_norte.click()

            expect(row_norte).to_have_attribute("data-status", "inactivo")
            assert page.evaluate("() => window.__noReload") == "ok-1b"
            assert page.evaluate("() => window.scrollY") == scroll_antes
            prov_search.fill("")
            assert provs_count.inner_text().strip() == "2 proveedores · 0 activos"

            # 1e. Error de servidor al crear centro vacío reabre <dialog> con borde rojo
            subnav.get_by_role("link", name="Centros de costo").click()
            centros_sec.locator("details.catalog-add > summary").click()
            dialog.locator('button[type="submit"]:has-text("Crear centro")').click()
            page.wait_for_selector('#catalog-action-dialog[open]')
            colores = page.evaluate(
                """() => {
                    const probe = document.createElement('div');
                    probe.style.borderTop = '1px solid var(--st-danger-dot)';
                    document.body.appendChild(probe);
                    const esperado = getComputedStyle(probe).borderTopColor;
                    probe.remove();
                    const inp = document.querySelector(
                        '#catalog-action-dialog input[aria-invalid="true"]'
                    );
                    return {
                        esperado,
                        actual: inp ? getComputedStyle(inp).borderTopColor : null,
                    };
                }"""
            )
            assert colores["actual"] == colores["esperado"]
            ctx.close()

            # 2. Móvil 390×844: sin desborde horizontal
            ctx_mob = _crear_contexto_autenticado(
                browser, live_server, session_id, width=390, height=844
            )
            page_mob = ctx_mob.new_page()
            for url in (url_catalogos, f"{url_catalogos}?seccion=proveedores"):
                page_mob.goto(url)
                expect(page_mob.locator(".gestion-subnav-heading").first).to_be_hidden()
                overflow = page_mob.evaluate(
                    "() => document.documentElement.scrollWidth > window.innerWidth"
                )
                assert overflow is False
            ctx_mob.close()
        finally:
            browser.close()

    cc_quimica.refresh_from_db()
    assert cc_quimica.activo is False
    prov_norte.refresh_from_db()
    assert prov_norte.activo is False


@pytest.mark.django_db(transaction=True)
def test_e2e_catalogos_paginacion_y_filtros(live_server: Any, create_actor: Any) -> None:
    user, _ = create_actor("op_catalogo_paginado", ["gastos.decidir"])
    CentroCosto.objects.bulk_create(
        [
            CentroCosto(codigo=f"centro-{i:02d}", nombre=f"Centro {i:02d}", activo=True)
            for i in range(1, 15)
        ]
    )
    url_catalogos = f"{live_server.url}{reverse('gastos:gestion_catalogos')}"
    session_id = _obtener_cookie_sesion(user)

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            context = _crear_contexto_autenticado(browser, live_server, session_id)
            page = context.new_page()
            page.goto(url_catalogos)
            visible_rows = page.locator("[data-catalog-row]:visible")
            pagination = page.locator("[data-catalog-pagination]")
            page_info = pagination.locator("[data-catalog-page-info]")
            anterior = pagination.get_by_role("button", name="Anterior")
            siguiente = pagination.get_by_role("button", name="Siguiente")
            expect(visible_rows).to_have_count(12)
            expect(page_info).to_have_text("Mostrando 1–12 de 14 · Página 1 de 2")
            expect(anterior).to_be_disabled()

            buscador = page.locator("#catalog-search")
            buscador.fill("Centro 14")
            expect(visible_rows).to_have_count(1)
            expect(visible_rows).to_have_attribute("data-catalog-code", "centro-14")
            expect(pagination).to_be_hidden()
            buscador.fill("")
            siguiente.click()
            expect(page_info).to_have_text("Mostrando 13–14 de 14 · Página 2 de 2")
            expect(siguiente).to_be_disabled()

            switch = visible_rows.first.get_by_role("switch")
            switch.focus()
            scroll_antes = page.evaluate("() => window.scrollY")
            page.keyboard.press("Space")
            expect(visible_rows.first).to_have_attribute("data-status", "inactivo")
            expect(switch).to_be_focused()
            expect(page_info).to_have_text("Mostrando 13–14 de 14 · Página 2 de 2")
            assert page.evaluate("() => window.scrollY") == scroll_antes

            estado = page.locator("#catalog-status")
            estado.select_option("activo")
            expect(page_info).to_have_text("Mostrando 1–12 de 13 · Página 1 de 2")
            siguiente.click()
            expect(visible_rows).to_have_count(1)
            visible_rows.get_by_role("switch").click()
            expect(visible_rows).to_have_count(12)
            expect(pagination).to_be_hidden()

            estado.select_option("")
            pagination.get_by_role("button", name="Ver todos").click()
            expect(visible_rows).to_have_count(14)
            expect(page_info).to_have_text("Mostrando los 14 centros")
            expect(pagination.locator("[data-catalog-next]")).to_be_hidden()
            pagination.get_by_role("button", name="Paginar").click()
            expect(visible_rows).to_have_count(12)

            siguiente.click()
            editar = visible_rows.last.get_by_label("Editar Centro 14")
            editar.click()
            dialog = page.locator("#catalog-action-dialog")
            dialog.locator('input[name="nombre"]').fill("")
            dialog.get_by_role("button", name="Guardar cambios").click()
            expect(dialog.locator('[aria-invalid="true"]')).to_be_focused()
            expect(page_info).to_have_text("Mostrando 13–14 de 14 · Página 2 de 2")
            page.keyboard.press("Escape")
            expect(editar).to_be_focused()
            context.close()
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
def test_e2e_catalogos_degradacion_sin_javascript(
    live_server: Any,
    create_actor: Any,
) -> None:
    """Con java_script_enabled=False, alta en <details> y switch POST funcionan sin JS."""
    user, _ = create_actor("tes_nojs_1b", ["gastos.decidir", "gastos.consultar_todas"])
    g_pago, _ = Group.objects.get_or_create(name="demo_gastos_pago")
    user.groups.add(g_pago)

    cc = CentroCosto.objects.create(codigo="lab-nojs", nombre="Lab Sin JS", activo=True)
    CentroCosto.objects.bulk_create(
        [CentroCosto(codigo=f"area-{i}", nombre=f"Área {i}", activo=True) for i in range(12)]
    )
    url_catalogos = f"{live_server.url}{reverse('gastos:gestion_catalogos')}"
    session_id = _obtener_cookie_sesion(user)

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            ctx = _crear_contexto_autenticado(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                java_script_enabled=False,
            )
            page = ctx.new_page()
            page.goto(url_catalogos)

            # Sin JS, las 13 filas siguen visibles y los controles progresivos quedan ocultos.
            assert page.locator('[data-catalog-section="centros"] [data-catalog-tools]').is_hidden()
            expect(page.locator("[data-catalog-pagination]")).to_be_hidden()
            expect(page.locator("[data-catalog-row]:visible")).to_have_count(13)

            # Alta inline dentro de <details class="catalog-add"> sin JS
            add_details = page.locator('[data-catalog-section="centros"] details.catalog-add')
            add_details.locator("> summary").click()
            assert add_details.get_attribute("open") is not None
            add_details.locator('input[name="nombre"]').fill("Centro Creado Sin JS")
            add_details.locator('button[type="submit"]').click()
            page.wait_for_load_state("domcontentloaded")
            expect(page).to_have_url(f"{url_catalogos}?seccion=centros")
            assert "Centro Creado Sin JS" in page.content()

            # Switch POST estándar sin JS (302 + persistencia)
            row = page.locator('tr[data-catalog-code="lab-nojs"]')
            row.locator("button.catalog-switch").click()
            page.wait_for_load_state("domcontentloaded")

            sw_nojs = page.locator('tr[data-catalog-code="lab-nojs"] button.catalog-switch')
            assert sw_nojs.get_attribute("aria-checked") == "false"
            ctx.close()
        finally:
            browser.close()

    assert CentroCosto.objects.filter(nombre="Centro Creado Sin JS").exists()
    cc.refresh_from_db()
    assert cc.activo is False
