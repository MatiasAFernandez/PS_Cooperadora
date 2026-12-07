"""Pruebas E2E en Chromium real (Playwright) para Sub-paso 2C-B: Permisos y Usuarios."""

from __future__ import annotations

import os
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from comunes.models import Circuito
from identidad.models import CambioBloqueoPresentacion, CuentaLocal
from identidad.models import TipoCambioPermiso as Tipo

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


def _crear_cuenta_local(
    username: str,
    nombre: str,
    *,
    grupos: tuple[str, ...],
    area: str = "Administración",
) -> CuentaLocal:
    email = f"{username}@example.invalid"
    user = get_user_model().objects.create_user(
        username=username,
        email=email,
        password="ClaveSintetica2CB!",
    )
    for grp in grupos:
        user.groups.add(Group.objects.get_or_create(name=grp)[0])
    return CuentaLocal.objects.create(
        user=user,
        email=email,
        nombre_completo=nombre,
        area_habitual=area,
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=timezone.now(),
    )


@pytest.mark.django_db(transaction=True)
def test_e2e_ola2c_b_permisos_usuarios_ux_vivo_y_sin_js(
    live_server: Any,
    settings: Any,
) -> None:
    """Verifica 1920/1280/390 Claro/Oscuro, UX-09/16/17, búsqueda en vivo y modo sin JS."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    admin = _crear_cuenta_local(
        "admin_e2e_2cb",
        "Camila Administradora",
        grupos=("local_administracion", "demo_administracion"),
    )
    sol_dos = _crear_cuenta_local(
        "sol_dos_2cb",
        "Lucía Dos Circuitos",
        grupos=("local_solicitante",),
        area="Laboratorio",
    )
    sol_uno = _crear_cuenta_local(
        "sol_uno_2cb",
        "Martín Un Circuito",
        grupos=("demo_solicitante",),
        area="Biblioteca",
    )
    CambioBloqueoPresentacion.objects.create(
        titular=sol_uno.user,
        autor=admin.user,
        alcance=Circuito.GASTO,
        tipo=Tipo.BLOQUEO,
        motivo="Bloqueo inicial E2E",
    )

    session_id = _cookie_sesion(admin.user)
    url_permisos = f"{live_server.url}{reverse('gestion:permisos')}"
    url_perm_dos = f"{live_server.url}{reverse('gestion:permisos_solicitante', args=[sol_dos.pk])}"
    url_perm_uno = f"{live_server.url}{reverse('gestion:permisos_solicitante', args=[sol_uno.pk])}"
    url_usuarios = f"{live_server.url}{reverse('cuentas:usuarios')}"
    url_ficha_dos = f"{live_server.url}{reverse('cuentas:usuario_detalle', args=[sol_dos.pk])}"

    rutas = (url_permisos, url_perm_dos, url_perm_uno, url_usuarios, url_ficha_dos)

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1. Viewports 1920×1080, 1280×800 y 390×844 en Claro y Oscuro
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

                for ruta in rutas:
                    resp = page.goto(ruta)
                    assert resp is not None and resp.status == 200, (ruta, ancho, esquema)
                    page.wait_for_load_state("domcontentloaded")
                    overflow = page.evaluate(
                        "() => document.documentElement.scrollWidth"
                        " > document.documentElement.clientWidth"
                    )
                    assert overflow is False, (ruta, ancho, alto, esquema)

                # UX-09: con 1 solo circuito en 1280×800, la tarjeta queda alineada a la izquierda
                if ancho == 1280 and esquema == "light":
                    page.goto(url_perm_uno)
                    page.wait_for_load_state("domcontentloaded")
                    geometria = page.evaluate(
                        """() => {
                            const grid = document.querySelector('.permisos-circuitos-grid');
                            const card = document.querySelector('.permiso-circuito-card');
                            const g = grid.getBoundingClientRect();
                            const c = card.getBoundingClientRect();
                            return {
                                offsetIzq: c.left - g.left,
                                anchoGrid: g.width,
                                anchoCard: c.width,
                            };
                        }"""
                    )
                    assert geometria["offsetIzq"] <= 4.0, geometria
                    assert geometria["anchoCard"] <= 565.0, geometria

                    # Búsqueda dinámica en vivo en /gestion/permisos/
                    page.goto(url_permisos)
                    page.wait_for_load_state("domcontentloaded")
                    page.evaluate("() => { window.__marcaVivo = 'permisos'; }")
                    buscador = page.locator("#id_q")
                    buscador.click()
                    buscador.fill("Martín")
                    page.wait_for_function(
                        "() => document.querySelector('#permisos-resultados')"
                        ".innerText.includes('1 solicitante')"
                    )
                    assert page.evaluate("() => window.__marcaVivo") == "permisos"
                    assert page.evaluate("() => document.activeElement.id") == "id_q"
                    assert "Martín Un Circuito" in page.locator("#permisos-resultados").inner_text()
                    assert "Lucía Dos Circuitos" not in page.locator(
                        "#permisos-resultados"
                    ).inner_text()

                    # Cambio de select estado en vivo sin recarga completa
                    buscador.fill("")
                    page.locator("#id_estado").select_option("bloqueado")
                    page.wait_for_function(
                        "() => document.querySelector('#permisos-resultados')"
                        ".innerText.includes('Martín Un Circuito')"
                        " && !document.querySelector('#permisos-resultados')"
                        ".innerText.includes('Lucía Dos Circuitos')"
                    )
                    assert page.evaluate("() => window.__marcaVivo") == "permisos"

                    # Búsqueda dinámica en vivo en /cuentas/administracion/usuarios/
                    page.goto(url_usuarios)
                    page.wait_for_load_state("domcontentloaded")
                    assert "Presentación bloqueada" in page.locator(
                        "#usuarios-resultados"
                    ).inner_text()
                    page.evaluate("() => { window.__marcaVivo = 'usuarios'; }")
                    buscador_u = page.locator("#id_q")
                    buscador_u.click()
                    buscador_u.fill("Lucía")
                    page.wait_for_function(
                        "() => document.querySelector('#usuarios-resultados')"
                        ".innerText.includes('1 cuenta local')"
                    )
                    assert page.evaluate("() => window.__marcaVivo") == "usuarios"
                    assert page.evaluate("() => document.activeElement.id") == "id_q"
                    assert "Lucía Dos Circuitos" in page.locator(
                        "#usuarios-resultados"
                    ).inner_text()

                # UX-16 y UX-17 en 390×844 sobre /gestion/permisos/<id>/ (2 circuitos)
                if ancho == 390 and esquema == "light":
                    page.goto(url_perm_dos)
                    page.wait_for_load_state("domcontentloaded")
                    medidas = page.evaluate(
                        """() => {
                            const cards = Array.from(
                                document.querySelectorAll('.permiso-circuito-card')
                            ).map(el => el.getBoundingClientRect());
                            const titulos = Array.from(
                                document.querySelectorAll('.permiso-card-titulo')
                            ).map(el => el.getBoundingClientRect());
                            const controles = Array.from(
                                document.querySelectorAll('.permiso-accion-control')
                            ).map(el => {
                                const box = el.getBoundingClientRect();
                                const chk = el.querySelector('input[type="checkbox"]')
                                    .getBoundingClientRect();
                                const copy = el.querySelector('.permiso-accion-copy')
                                    .getBoundingClientRect();
                                return {
                                    height: box.height,
                                    gap: copy.left - chk.right,
                                };
                            });
                            return { cards, titulos, controles };
                        }"""
                    )
                    assert len(medidas["cards"]) == 2
                    # UX-16: tarjetas y títulos separados verticalmente, cero solapamiento
                    assert medidas["cards"][0]["bottom"] <= medidas["cards"][1]["top"], medidas
                    assert (
                        medidas["titulos"][0]["bottom"] < medidas["titulos"][1]["top"]
                    ), medidas
                    # UX-17: target >= 44px y separación limpia entre checkbox y texto
                    for ctrl in medidas["controles"]:
                        assert ctrl["height"] >= 44.0, ctrl
                        assert ctrl["gap"] >= 8.0, ctrl

                assert errores == [], (ancho, alto, esquema, errores)
                ctx.close()

            # 2. Degradación sin JavaScript (java_script_enabled=False)
            ctx_nojs = _crear_contexto(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                java_script_enabled=False,
            )
            page_nojs = ctx_nojs.new_page()

            # Filtrar /gestion/permisos/ con botón Filtrar sin JS
            page_nojs.goto(url_permisos)
            page_nojs.locator("#id_q").fill("Lucía")
            page_nojs.locator("button[type='submit']:has-text('Filtrar')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert "Lucía Dos Circuitos" in page_nojs.locator("#permisos-resultados").inner_text()
            assert "Martín Un Circuito" not in page_nojs.locator(
                "#permisos-resultados"
            ).inner_text()

            # Filtrar /cuentas/administracion/usuarios/ con botón Filtrar sin JS
            page_nojs.goto(url_usuarios)
            page_nojs.locator("#id_q").fill("Martín")
            page_nojs.locator("button[type='submit']:has-text('Filtrar')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert "Martín Un Circuito" in page_nojs.locator("#usuarios-resultados").inner_text()
            assert "Presentación bloqueada" in page_nojs.locator(
                "#usuarios-resultados"
            ).inner_text()

            # Ir desde ficha de usuario -> Gestionar permisos (?volver=usuario) y guardar sin JS
            page_nojs.goto(url_ficha_dos)
            page_nojs.locator("a:has-text('Gestionar permisos')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert "volver=usuario" in page_nojs.url
            assert "Volver a la ficha del usuario" in page_nojs.content()

            # Bloquear Gastos sin JS
            page_nojs.locator("input[name='gasto-accion']").check()
            page_nojs.locator("textarea[name='gasto-motivo']").fill("Bloqueo sin JS E2E")
            page_nojs.locator("button[type='submit']:has-text('Guardar permisos')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert "Actualizaste los permisos de presentación." in page_nojs.content()
            assert "Bloqueo sin JS E2E" in page_nojs.content()

            # Volver a habilitar Gastos sin JS
            page_nojs.locator("input[name='gasto-accion']").check()
            page_nojs.locator("textarea[name='gasto-motivo']").fill("Habilitación sin JS E2E")
            page_nojs.locator("button[type='submit']:has-text('Guardar permisos')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert "Actualizaste los permisos de presentación." in page_nojs.content()
            assert "Habilitación sin JS E2E" in page_nojs.content()

            # Retornar a la ficha del usuario usando el enlace contextual
            page_nojs.locator("a:has-text('Volver a la ficha del usuario')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert page_nojs.url.rstrip("/") == url_ficha_dos.rstrip("/")

            ctx_nojs.close()
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
def test_e2e_ola2c_b_filtro_vivo_foco_quitar_filtros_y_errores_403_500(
    live_server: Any,
    settings: Any,
) -> None:
    """Valida DM-1 (contraste checked) y DM-2 (botón Filtrar con foco y fallbacks 500/403)."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    admin = _crear_cuenta_local(
        "admin_dm2_2cb",
        "Admin DM2",
        grupos=("local_administracion", "demo_administracion"),
    )
    sol_a = _crear_cuenta_local("sol_dm2_a", "Elena Alfa", grupos=("local_solicitante",))
    _crear_cuenta_local("sol_dm2_b", "Nicolás Beta", grupos=("local_solicitante",))

    session_id = _cookie_sesion(admin.user)
    url_permisos = f"{live_server.url}{reverse('gestion:permisos')}"
    url_detalle = f"{live_server.url}{reverse('gestion:permisos_solicitante', args=[sol_a.pk])}"

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            ctx = _crear_contexto(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                color_scheme="light",
            )
            page = ctx.new_page()
            errores: list[Any] = []
            page.on("pageerror", lambda err, bag=errores: bag.append(err))

            # 1. DM-1: marcar checkbox actualiza color de .permiso-accion-desc a --ink-primary
            page.goto(url_detalle)
            page.wait_for_load_state("domcontentloaded")
            color_antes = page.evaluate(
                "() => getComputedStyle(document.querySelector('.permiso-accion-desc')).color"
            )
            page.locator("input[name='gasto-accion']").check()
            color_despues = page.evaluate(
                "() => getComputedStyle(document.querySelector('.permiso-accion-desc')).color"
            )
            color_primario = page.evaluate(
                """() => {
                    const tmp = document.createElement('span');
                    tmp.style.color = 'var(--ink-primary)';
                    document.body.appendChild(tmp);
                    const c = getComputedStyle(tmp).color;
                    tmp.remove();
                    return c;
                }"""
            )
            assert color_antes != color_despues
            assert color_despues == color_primario

            # 2. DM-2: pulsar Filtrar conserva foco en el botón y sincroniza «Quitar filtros»
            page.goto(url_permisos)
            page.wait_for_load_state("domcontentloaded")
            page.evaluate("() => { window.__marcaDm2 = 'vivo'; }")
            assert page.locator("[data-live-actions] a:has-text('Quitar filtros')").count() == 0

            # Cambiar valor vía JS sin esperar debounce para probar el submit manual por botón
            page.evaluate("() => { document.querySelector('#id_q').value = 'Elena'; }")
            btn_filtrar = page.locator("[data-live-actions] button[type='submit']")
            btn_filtrar.click()
            page.wait_for_function(
                "() => document.querySelector('#permisos-resultados')"
                ".innerText.includes('1 solicitante')"
                " && document.querySelector('[data-live-actions] a') !== null"
            )
            assert page.evaluate("() => window.__marcaDm2") == "vivo"
            assert page.evaluate("() => document.activeElement.tagName") == "BUTTON"
            assert "Quitar filtros" in page.locator("[data-live-actions]").inner_text()

            # Vaciar filtro y pulsar Filtrar de nuevo retira «Quitar filtros» manteniendo foco
            page.evaluate("() => { document.querySelector('#id_q').value = ''; }")
            btn_filtrar.click()
            page.wait_for_function(
                "() => document.querySelector('#permisos-resultados')"
                ".innerText.includes('2 solicitantes')"
                " && document.querySelector('[data-live-actions] a') === null"
            )
            assert page.evaluate("() => window.__marcaDm2") == "vivo"
            assert page.evaluate("() => document.activeElement.tagName") == "BUTTON"

            # 3. DM-2: error 500 en búsqueda automática anuncia aviso; en Filtrar manual navega
            def responder_500(route: Any) -> None:
                route.fulfill(
                    status=500,
                    content_type="text/html; charset=utf-8",
                    body="<html><body><h1>Error interno 500</h1></body></html>",
                )

            page.route("**/gestion/permisos/?*", responder_500)
            page.locator("#id_q").fill("fallo500")
            page.wait_for_function(
                "() => document.querySelector('[data-live-status]')"
                ".textContent.includes('No se pudo actualizar el listado')"
            )
            assert page.evaluate("() => window.__marcaDm2") == "vivo"

            with page.expect_navigation():
                btn_filtrar.click()
            assert "Error interno 500" in page.content()
            page.unroute("**/gestion/permisos/?*", responder_500)

            # 4. DM-2: error 403 en búsqueda automática degrada navegando (no deja datos viejos)
            page.goto(url_permisos)
            page.wait_for_load_state("domcontentloaded")

            def responder_403(route: Any) -> None:
                route.fulfill(
                    status=403,
                    content_type="text/html; charset=utf-8",
                    body="<html><body><h1>Acceso denegado 403</h1></body></html>",
                )

            page.route("**/gestion/permisos/?*", responder_403)
            with page.expect_navigation():
                page.locator("#id_q").fill("prohibido403")
            assert "Acceso denegado 403" in page.content()
            assert "Elena Alfa" not in page.content()
            page.unroute("**/gestion/permisos/?*", responder_403)

            assert errores == []
            ctx.close()
        finally:
            browser.close()
