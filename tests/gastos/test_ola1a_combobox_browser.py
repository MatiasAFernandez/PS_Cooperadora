"""Pruebas E2E en Chromium real (Playwright) para UX-20 y combobox progresivo UX-06."""

import os
from typing import Any

import pytest
from django.test.client import Client
from django.urls import reverse

from gastos.models import CentroCosto, ProveedorFrecuente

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
def test_e2e_presentar_bordes_error_combobox_teclado_y_cuit(
    live_server: Any,
    actor_factory: Any,
    monkeypatch: Any,
) -> None:
    """Verifica bordes de error, especificidad CSS, typo/sinónimo/Enter sin submit y CUIT."""
    user, actor = actor_factory(
        ("gastos.presentar", "gastos.consultar_propias", "gastos.consultar_todas")
    )
    monkeypatch.setattr("gastos.views_comunes.resolve_actor", lambda request: actor)

    cc_quimica = CentroCosto.objects.create(
        codigo="lab-quimica", nombre="Lab Química", activo=True
    )
    cc_rrhh = CentroCosto.objects.create(codigo="rrhh", nombre="RRHH", activo=True)
    CentroCosto.objects.create(codigo="sacad", nombre="SACAD", activo=True)

    cbu_secreto = "CBU.SECRETO.E2E.888777"
    correo_secreto = "secreto.e2e@proveedor-sintetico.test"
    prov = ProveedorFrecuente.objects.create(
        nombre="Ferretería Norte S.R.L.",
        identificacion="30-70965354-3",
        cbu_alias=cbu_secreto,
        correo_comprobante=correo_secreto,
        activo=True,
    )

    url_presentar = f"{live_server.url}{reverse('gastos:presentar')}"
    session_id = _obtener_cookie_sesion(user)

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1. Escritorio 1280×800: bordes rojos tras POST vacío + combobox + teclado + CUIT
            context = _crear_contexto_autenticado(
                browser, live_server, session_id, width=1280, height=800
            )
            page = context.new_page()
            page.goto(url_presentar)
            page.wait_for_load_state("domcontentloaded")

            # 1a. Envío vacío con novalidate → bordes rojos (--st-danger-dot) en concepto y monto
            page.locator("button[type='submit']:has-text('Enviar solicitud')").click()
            page.wait_for_selector("#ns-error-summary")

            colores = page.evaluate(
                """() => {
                    const probe = document.createElement('div');
                    probe.style.borderTop = '1px solid var(--st-danger-dot)';
                    document.body.appendChild(probe);
                    const esperado = getComputedStyle(probe).borderTopColor;
                    probe.remove();
                    const concepto = getComputedStyle(
                        document.getElementById('id_concepto')
                    ).borderTopColor;
                    const monto = getComputedStyle(
                        document.getElementById('id_monto_estimado')
                    ).borderTopColor;
                    return { esperado, concepto, monto };
                }"""
            )
            assert colores["concepto"] == colores["esperado"]
            assert colores["monto"] == colores["esperado"]

            # 1b. Especificidad CSS en escritorio (1280×800): .gcb-native 1px×1px y paddingRight
            cc_input = page.locator("#id_centro_costo_combobox")
            assert cc_input.is_visible()

            estilos_desk_vacio = page.evaluate(
                """() => {
                    const sel = getComputedStyle(document.getElementById('id_centro_costo'));
                    const inp = getComputedStyle(
                        document.getElementById('id_centro_costo_combobox')
                    );
                    return {
                        selW: sel.width,
                        selH: sel.height,
                        padR: inp.paddingRight,
                    };
                }"""
            )
            assert estilos_desk_vacio["selW"] == "1px"
            assert estilos_desk_vacio["selH"] == "1px"
            assert estilos_desk_vacio["padR"] == "36px"

            # Registrar listener de POST y submit para comprobar que Enter no envía el form
            posts_detectados: list[str] = []
            page.on(
                "request",
                lambda req: (
                    posts_detectados.append(req.url) if req.method == "POST" else None
                ),
            )
            page.evaluate(
                """() => {
                    window.__submitCount = 0;
                    document.querySelector('form[action$="/presentar/"]')
                        .addEventListener('submit', () => { window.__submitCount += 1; });
                }"""
            )

            # 1c. Búsqueda con typo ("quimca" → "Lab Química")
            cc_input.fill("quimca")
            listbox = page.locator("#id_centro_costo_listbox")
            assert listbox.is_visible()
            primera_opcion = listbox.locator(".gcb-option").first
            assert primera_opcion.inner_text().strip() == "Lab Química"
            primera_opcion.click()
            assert page.locator("#id_centro_costo").input_value() == str(cc_quimica.pk)
            assert cc_input.input_value() == "Lab Química"
            assert (
                page.evaluate(
                    "getComputedStyle("
                    "document.getElementById('id_centro_costo_combobox')"
                    ").paddingRight"
                )
                == "64px"
            )

            # 1d. Búsqueda por sinónimo + teclado (fill → ArrowDown → Enter sin enviar el form)
            cc_input.fill("recursos humanos")
            assert listbox.is_visible()
            assert listbox.locator(".gcb-option").first.inner_text().strip() == "RRHH"
            page.keyboard.press("ArrowDown")
            page.keyboard.press("Enter")
            page.wait_for_timeout(150)

            assert posts_detectados == []
            assert page.evaluate("window.__submitCount") == 0
            assert page.locator("#id_centro_costo").input_value() == str(cc_rrhh.pk)
            assert cc_input.input_value() == "RRHH"
            assert not listbox.is_visible()
            assert cc_input.get_attribute("aria-expanded") == "false"

            # 1e. Proveedor frecuente por CUIT + solicitud_proveedor.js + SPEC-013 sin leaks
            page.locator("#ns-transfer-details > summary").click()
            prov_input = page.locator("#id_proveedor_frecuente_combobox")
            assert prov_input.is_visible()
            prov_input.fill("30709653")
            prov_list = page.locator("#id_proveedor_frecuente_listbox")
            assert prov_list.is_visible()
            assert "Ferretería Norte S.R.L." in prov_list.locator(".gcb-option").first.inner_text()
            prov_input.press("Enter")
            page.wait_for_timeout(150)

            assert posts_detectados == []
            assert page.evaluate("window.__submitCount") == 0
            assert page.locator("#id_proveedor_frecuente").input_value() == str(prov.pk)
            assert not page.locator("[data-transfer-manual]").is_visible()
            assert page.locator("[data-prov-note]").is_visible()
            panel_texto = page.locator("[data-prov-note]").inner_text()
            assert "Ferretería Norte S.R.L." in panel_texto
            assert "30-70965354-3" in panel_texto
            assert cbu_secreto in panel_texto
            assert correo_secreto in panel_texto

            # Limpiar con × restaura los campos manuales y oculta el panel de verificación
            page.locator(
                "#ns-transfer-details .ns-prov-picker .gcb-clear"
            ).click()
            assert page.locator("#id_proveedor_frecuente").input_value() == ""
            assert page.locator("[data-transfer-manual]").is_visible()
            assert not page.locator("[data-prov-note]").is_visible()
            context.close()

            # 2. Móvil 390×844: paddingRight 46px / 90px y .gcb-native 1px×1px
            ctx_mob = _crear_contexto_autenticado(
                browser, live_server, session_id, width=390, height=844
            )
            page_mob = ctx_mob.new_page()
            page_mob.goto(url_presentar)
            page_mob.wait_for_load_state("domcontentloaded")

            estilos_mob_vacio = page_mob.evaluate(
                """() => {
                    const sel = getComputedStyle(document.getElementById('id_centro_costo'));
                    const inp = getComputedStyle(
                        document.getElementById('id_centro_costo_combobox')
                    );
                    return { selW: sel.width, selH: sel.height, padR: inp.paddingRight };
                }"""
            )
            assert estilos_mob_vacio["selW"] == "1px"
            assert estilos_mob_vacio["selH"] == "1px"
            assert estilos_mob_vacio["padR"] == "46px"

            mob_input = page_mob.locator("#id_centro_costo_combobox")
            mob_input.fill("quimca")
            page_mob.locator("#id_centro_costo_listbox .gcb-option").first.click()
            assert (
                page_mob.evaluate(
                    "getComputedStyle("
                    "document.getElementById('id_centro_costo_combobox')"
                    ").paddingRight"
                )
                == "90px"
            )
            ctx_mob.close()
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
def test_e2e_mejora_progresiva_sin_javascript_selects_nativos_usables(
    live_server: Any,
    actor_factory: Any,
    monkeypatch: Any,
) -> None:
    """Con java_script_enabled=False, los <select> nativos son visibles y usables."""
    user, actor = actor_factory(
        ("gastos.presentar", "gastos.consultar_propias", "gastos.consultar_todas")
    )
    monkeypatch.setattr("gastos.views_comunes.resolve_actor", lambda request: actor)

    cc_quimica = CentroCosto.objects.create(
        codigo="lab-quimica", nombre="Lab Química", activo=True
    )
    prov = ProveedorFrecuente.objects.create(
        nombre="Proveedor Sin JS S.A.",
        identificacion="30-70112233-4",
        cbu_alias="alias.nojs.reservado",
        correo_comprobante="nojs@proveedor.test",
        activo=True,
    )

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

            # 1. /gastos/presentar/ sin JS
            page.goto(f"{live_server.url}{reverse('gastos:presentar')}")
            sel_cc = page.locator("#id_centro_costo")
            assert sel_cc.is_visible()
            assert page.locator("#id_centro_costo_combobox").count() == 0
            sel_cc.select_option(str(cc_quimica.pk))
            assert sel_cc.input_value() == str(cc_quimica.pk)

            page.locator("#ns-transfer-details > summary").click()
            sel_prov = page.locator("#id_proveedor_frecuente")
            assert sel_prov.is_visible()
            assert page.locator("#id_proveedor_frecuente_combobox").count() == 0
            sel_prov.select_option(str(prov.pk))
            assert sel_prov.input_value() == str(prov.pk)

            # 2. /gestion/reportes/gastos/ sin JS
            page.goto(f"{live_server.url}{reverse('gastos:reporte_cuatrimestral')}")
            page.locator(".rep-filters > summary").click()
            sel_rep = page.locator("#fCentroCosto")
            assert sel_rep.is_visible()
            assert page.locator("#fCentroCosto_combobox").count() == 0
            sel_rep.select_option(str(cc_quimica.pk))
            assert sel_rep.input_value() == str(cc_quimica.pk)

            ctx.close()
        finally:
            browser.close()
