"""Pruebas E2E en Chromium real (Playwright) para Sub-paso 2C-A: Hub de Configuración y Editor."""

from __future__ import annotations

import os
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test.client import Client
from django.urls import reverse

from gastos.models import CentroCosto, ProveedorFrecuente
from gastos.services import limite_mora_gastos
from gestion.formularios import esquema_editor
from tests.soporte_identidad import activar_identidad_local, asegurar_cuenta_local

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright


def _lanzar_navegador(p: Any) -> Any:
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


def _cookie_sesion(user: Any) -> str:
    client = Client()
    client.force_login(user)
    return client.cookies["sessionid"].value


def _crear_contexto(
    browser: Any,
    live_server: Any,
    session_id: str,
    *,
    width: int,
    height: int,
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
                "value": session_id,
                "domain": host,
                "path": "/",
            }
        ]
    )
    return context


@pytest.mark.django_db(transaction=True)
def test_e2e_ola2c_a_hub_configuracion_editor_claro_oscuro_y_sin_js(
    live_server: Any,
    settings: Any,
) -> None:
    """Recorre las 4 secciones del Hub + editor en 1920/1280/390, Claro/Oscuro y sin JS."""
    activar_identidad_local(settings)

    user = get_user_model().objects.create_user(
        username="admin_e2e_2ca",
        email="admin.2ca@example.invalid",
        password="ClaveSintetica2CA!",
        first_name="Sofía",
        last_name="Configuradora",
    )
    asegurar_cuenta_local(user)
    for grp in ("demo_administracion", "demo_gastos_pago"):
        user.groups.add(Group.objects.get_or_create(name=grp)[0])

    CentroCosto.objects.create(codigo="lab-2ca", nombre="Laboratorio 2C-A", activo=True)
    ProveedorFrecuente.objects.create(
        nombre="Insumos E2E 2C-A S.R.L.",
        identificacion="30-70965354-3",
        cbu_alias="insumos.e2e.2ca",
        correo_comprobante="pagos@insumos2ca.test",
        activo=True,
    )

    session_id = _cookie_sesion(user)
    url_gasto = f"{live_server.url}{reverse('gestion:configuracion', args=['GASTO'])}"
    url_fac = f"{live_server.url}{reverse('gestion:configuracion', args=['FACTURACION'])}"
    url_nuevo = f"{live_server.url}{reverse('gestion:campo_nuevo', args=['GASTO'])}"
    url_editar_base = f"{live_server.url}{reverse('gestion:campo', args=['GASTO', 'concepto'])}"

    rutas_hub = (
        f"{url_gasto}?seccion=centros",
        f"{url_gasto}?seccion=proveedores",
        f"{url_gasto}?seccion=parametros",
        f"{url_gasto}?seccion=formularios",
        url_fac,
        url_nuevo,
        url_editar_base,
    )

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1. Viewports 1920×1080, 1280×800 y 390×844 en Claro y Oscuro: 0 overflow y 0 errores
            for ancho, alto, esquema in (
                (1920, 1080, "light"),
                (1280, 800, "light"),
                (1280, 800, "dark"),
                (390, 844, "light"),
                (390, 844, "dark"),
            ):
                ctx = _crear_contexto(
                    browser,
                    live_server,
                    session_id,
                    width=ancho,
                    height=alto,
                    color_scheme=esquema,
                )
                page = ctx.new_page()
                errores: list[Any] = []
                page.on("pageerror", lambda err, bag=errores: bag.append(err))

                for ruta in rutas_hub:
                    resp = page.goto(ruta)
                    assert resp is not None and resp.status == 200, (ruta, ancho, esquema)
                    page.wait_for_load_state("domcontentloaded")
                    overflow = page.evaluate(
                        "() => document.documentElement.scrollWidth"
                        " > document.documentElement.clientWidth"
                    )
                    assert overflow is False, (ruta, ancho, alto, esquema)

                # En escritorio 1280×800 verificar vista previa en vivo en campo_nuevo
                if ancho == 1280 and esquema == "light":
                    page.goto(url_nuevo)
                    page.wait_for_load_state("domcontentloaded")
                    assert page.locator("[data-campo-opciones-group]").is_hidden()

                    page.locator("#id_etiqueta").fill("Número de expediente")
                    page.locator("#id_ayuda").fill("Dato de seguimiento interno.")
                    page.locator("#id_tipo").select_option("seleccion")
                    assert page.locator("[data-campo-opciones-group]").is_visible()
                    page.locator("#id_opciones").fill("EXP_A | Expediente A\nEXP_B | Expediente B")

                    preview_text = page.locator("[data-campo-preview]").inner_text()
                    assert "Número de expediente" in preview_text
                    assert "Dato de seguimiento interno." in preview_text
                    assert "Expediente A" in preview_text

                    # Cambiar a tipo sección oculta «Obligatorio» y actualiza vista previa
                    page.locator("#id_tipo").select_option("seccion")
                    assert page.locator("[data-campo-requerido-group]").is_hidden()
                    assert page.locator("[data-campo-opciones-group]").is_hidden()

                    # Desmarcar visible en nuevas solicitudes muestra estado Retirado en preview
                    page.locator("#id_activo").uncheck()
                    assert page.locator("[data-preview-retired]").is_visible()

                # En móvil 390×844 comprobar targets >= 44px en sub-navegación del Hub
                if ancho == 390 and esquema == "light":
                    page.goto(f"{url_gasto}?seccion=centros")
                    page.wait_for_load_state("domcontentloaded")
                    min_h = page.evaluate(
                        """() => {
                            const sel = '.gestion-subnav-link';
                            const links = Array.from(document.querySelectorAll(sel));
                            return Math.min(...links.map(el => el.getBoundingClientRect().height));
                        }"""
                    )
                    assert min_h >= 44.0, min_h

                assert errores == [], (ancho, alto, esquema, errores)
                ctx.close()

            # 2. Degradación sin JavaScript: navegar las 4 secciones por <a>, abrir Campos base,
            #    guardar parámetro de mora y crear un campo adicional sin JS.
            ctx_nojs = _crear_contexto(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                java_script_enabled=False,
            )
            page_nojs = ctx_nojs.new_page()

            page_nojs.goto(url_gasto)
            activa = page_nojs.locator(".gestion-subnav-link[aria-current='page']")
            assert activa.inner_text().strip() == "Centros de costo"

            page_nojs.locator(".gestion-subnav a:has-text('Proveedores frecuentes')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert "Insumos E2E 2C-A S.R.L." in page_nojs.content()

            page_nojs.locator(".gestion-subnav a:has-text('Parámetros y bloqueos')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            page_nojs.locator("#id_max_tramites_vencidos").fill("1")
            page_nojs.locator("button:has-text('Guardar límite de Gastos')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert "Guardaste el límite de trámites vencidos de Gastos." in page_nojs.content()

            page_nojs.locator(".gestion-subnav a:has-text('Formularios')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            details_base = page_nojs.locator(".gestion-base-details")
            assert details_base.get_attribute("open") is None
            page_nojs.locator(".gestion-base-summary").click()
            assert details_base.get_attribute("open") is not None

            page_nojs.locator("a:has-text('Agregar campo')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            page_nojs.locator("#id_etiqueta").fill("Referencia sin JS")
            page_nojs.locator("#id_ayuda").fill("Creado con JS desactivado.")
            page_nojs.locator("button[type='submit']:has-text('Agregar campo')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert "seccion=formularios" in page_nojs.url
            assert "Referencia sin JS" in page_nojs.content()

            ctx_nojs.close()
        finally:
            browser.close()

    assert limite_mora_gastos() == 1
    _, campos_guardados = esquema_editor("GASTO")
    assert any(c["etiqueta"] == "Referencia sin JS" for c in campos_guardados)
