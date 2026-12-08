"""Pruebas E2E en Chromium real (Playwright) para Bloque 2B: Inicio, claro/oscuro y sin JS."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test.client import Client
from django.urls import reverse

from gastos.models import EstadoSolicitud
from identidad.models import CuentaLocal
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


def _cookie_sesion(user: Any) -> str:
    client = Client()
    client.force_login(user)
    return client.cookies["sessionid"].value


def _contexto_auth(
    browser: Any,
    live_server: Any,
    session_cookie: str,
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
                "value": session_cookie,
                "domain": host,
                "path": "/",
            }
        ]
    )
    return context


def _crear_cuenta(
    username: str,
    nombre: str,
    *,
    area: str = "",
    grupos: tuple[str, ...] = (),
    estado: str = CuentaLocal.Estado.APROBADA,
) -> CuentaLocal:
    user = get_user_model().objects.create_user(
        username=username,
        email=f"{username}@example.invalid",
        password="ClaveSinteticaBrowser2B!",
        first_name=nombre,
        is_active=True,
    )
    for nombre_grupo in grupos:
        user.groups.add(Group.objects.get_or_create(name=nombre_grupo)[0])
    return CuentaLocal.objects.create(
        user=user,
        email=user.email,
        nombre_completo=nombre,
        area_habitual=area,
        estado=estado,
        email_verificado_en=datetime(2026, 11, 20, tzinfo=UTC),
    )


@pytest.mark.django_db(transaction=True)
def test_e2e_ola2b_inicio_responsive_temas_teclado_y_sin_js(
    live_server: Any,
    settings: Any,
) -> None:
    """Valida Inicio en 1920/1280/960/390, Claro/Oscuro, grillas 1/2/3/4/6/9, teclado y sin JS."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = True

    sol = _crear_cuenta(
        "sol_e2e_2b",
        "Ing. Ana Browser",
        area="Departamento Sistemas",
        grupos=("local_solicitante",),
    )
    coop = _crear_cuenta(
        "coop_e2e_2b",
        "Cdor. Lucas Tesorería",
        area="Tesorería",
        grupos=(
            "demo_operadora",
            "demo_gastos_pago",
            "demo_facturacion_operadora",
            "demo_documentos_metadatos",
            "demo_documentos_aporte",
        ),
    )
    solo_cfg = _crear_cuenta(
        "cfg_e2e_2b",
        "Ing. Pablo Config",
        grupos=("demo_administracion",),
    )
    admin = _crear_cuenta(
        "admin_puro_e2e_2b",
        "Lic. Clara Cuentas",
        grupos=("local_administracion",),
    )
    admin_full = _crear_cuenta(
        "admin_e2e_2b",
        "Mg. Sofía Completa",
        area="Dirección",
        grupos=(
            "local_administracion",
            "demo_administracion",
            "demo_operadora",
            "demo_gastos_pago",
            "demo_facturacion_operadora",
            "demo_documentos_metadatos",
            "demo_documentos_aporte",
        ),
    )
    sin_circ = _crear_cuenta(
        "sin_circ_e2e_2b",
        "Téc. Bruno Inicial",
        grupos=(),
    )
    demo_dos = get_user_model().objects.create_user(
        username="demo_dos_2b",
        email="demo.dos.2b@example.invalid",
        password="ClaveSinteticaBrowser2B!",
        first_name="Demo Dos Tarjetas",
        is_active=True,
    )
    demo_dos.groups.add(Group.objects.get_or_create(name="demo_solicitante")[0])

    # Datos operativos reales: 1 gasto pendiente de decisión + 1 alta pendiente
    crear_gasto_sintetico(
        solicitante=sol.user,
        concepto="Compra browser 2B",
        estado=EstadoSolicitud.PRESENTADA,
    )
    _crear_cuenta(
        "pend_e2e_2b",
        "Alta Pendiente Browser",
        estado=CuentaLocal.Estado.PENDIENTE,
    )

    sesiones = {
        "admin": _cookie_sesion(admin.user),
        "admin_full": _cookie_sesion(admin_full.user),
        "coop": _cookie_sesion(coop.user),
        "sol": _cookie_sesion(sol.user),
        "solo_cfg": _cookie_sesion(solo_cfg.user),
        "demo_dos": _cookie_sesion(demo_dos),
        "sin_circ": _cookie_sesion(sin_circ.user),
    }
    url_inicio = f"{live_server.url}{reverse('cuentas:inicio')}"
    url_demo = f"{live_server.url}{reverse('identidad:inicio')}"
    acciones_encabezado = ".inicio-header :is(a, button, [role='button'])"

    js_metricas = """() => {
        const doc = document.documentElement;
        const kpis = Array.from(document.querySelectorAll('a.inicio-kpi'));
        const cards = Array.from(document.querySelectorAll('a.inicio-card'));
        const svgs = cards.map(c => {
            const svg = c.querySelector('svg.inicio-ic');
            if (!svg) return null;
            const r = svg.getBoundingClientRect();
            return { w: r.width, h: r.height };
        });
        const grid = document.querySelector('.inicio-grid');
        const activeCols = getComputedStyle(grid)
            .gridTemplateColumns.split(' ')
            .filter(v => parseFloat(v) > 0).length;
        return {
            overflow: doc.scrollWidth > doc.clientWidth,
            kpiCount: kpis.length,
            kpiWarnCount: document.querySelectorAll('a.inicio-kpi.inicio-kpi--warn').length,
            kpiNeutralCount: document.querySelectorAll('a.inicio-kpi.inicio-kpi--neutral').length,
            cardCount: cards.length,
            allSvgsRendered: svgs.every(s => s && s.w >= 16 && s.h >= 16),
            allCardsMin44: cards.every(c => c.getBoundingClientRect().height >= 44),
            allKpisMin44: kpis.every(k => k.getBoundingClientRect().height >= 44),
            maxCardWidth: Math.max(...cards.map(c => c.getBoundingClientRect().width), 0),
            cols: activeCols,
        };
    }"""

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1. Admin completo (9 tarjetas, 4 KPIs) en 1920/1280/960/390 y Claro/Oscuro
            combinaciones = (
                (1920, 1080, "light"),
                (1280, 800, "light"),
                (1280, 800, "dark"),
                (960, 800, "light"),
                (390, 844, "light"),
                (390, 844, "dark"),
            )
            for ancho, alto, esquema in combinaciones:
                ctx = _contexto_auth(
                    browser,
                    live_server,
                    sesiones["admin_full"],
                    width=ancho,
                    height=alto,
                    color_scheme=esquema,
                )
                page = ctx.new_page()
                errores: list[Any] = []
                page.on("pageerror", lambda err, errs=errores: errs.append(err))
                page.goto(url_inicio)
                page.wait_for_load_state("domcontentloaded")

                assert page.locator(acciones_encabezado).count() == 0
                metricas = page.evaluate(js_metricas)
                assert metricas["overflow"] is False, (ancho, alto, esquema, metricas)
                assert metricas["kpiCount"] == 4, metricas
                # 2 pendientes reales (Gastos por decidir + Altas por aprobar) y 2 neutros en 0
                assert metricas["kpiWarnCount"] == 2, metricas
                assert metricas["kpiNeutralCount"] == 2, metricas
                assert metricas["cardCount"] == 9, metricas
                assert metricas["allSvgsRendered"] is True, metricas
                assert metricas["allCardsMin44"] is True, metricas
                assert metricas["allKpisMin44"] is True, metricas
                if ancho >= 960:
                    assert metricas["cols"] == 3, (ancho, metricas)
                elif ancho <= 640:
                    assert metricas["cols"] == 1, (ancho, metricas)
                assert errores == []
                ctx.close()

            # 2. Grillas balanceadas en 1280×800 para 1, 2, 3, 4 y 6 tarjetas
            perfiles_grilla = (
                ("sin_circ", url_inicio, 1, 1, 0),
                ("demo_dos", url_demo, 2, 2, 4),
                ("solo_cfg", url_inicio, 3, 3, 0),
                ("admin", url_inicio, 4, 2, 2),
                ("sol", url_inicio, 4, 2, 4),
                ("coop", url_inicio, 6, 3, 4),
            )
            for perfil, url_obj, tarjetas_esp, cols_esp, kpis_esp in perfiles_grilla:
                ctx = _contexto_auth(
                    browser, live_server, sesiones[perfil], width=1280, height=800
                )
                page = ctx.new_page()
                errores_p: list[Any] = []
                page.on("pageerror", lambda err, errs=errores_p: errs.append(err))
                page.goto(url_obj)
                page.wait_for_load_state("domcontentloaded")
                assert page.locator(acciones_encabezado).count() == 0
                info = page.evaluate(js_metricas)
                assert info["overflow"] is False, (perfil, info)
                assert info["cardCount"] == tarjetas_esp, (perfil, info)
                assert info["cols"] == cols_esp, (perfil, info)
                assert info["kpiCount"] == kpis_esp, (perfil, info)
                assert info["allSvgsRendered"] is True, (perfil, info)
                if tarjetas_esp <= 2:
                    assert info["maxCardWidth"] <= 360.0, (perfil, info)
                if perfil == "admin":
                    tarjeta_altas = page.locator(f'.inicio-card[href="{reverse("cuentas:altas")}"]')
                    assert tarjeta_altas.is_visible()
                    page.set_viewport_size({"width": 390, "height": 844})
                    assert page.locator(acciones_encabezado).count() == 0
                    assert page.evaluate(js_metricas)["overflow"] is False
                    assert tarjeta_altas.is_visible()
                assert errores_p == []
                ctx.close()

            # 3. Foco por teclado y navegación al activar un KPI real
            ctx_kb = _contexto_auth(
                browser, live_server, sesiones["admin_full"], width=1280, height=800
            )
            p_kb = ctx_kb.new_page()
            kb_errors: list[Any] = []
            p_kb.on("pageerror", lambda err: kb_errors.append(err))
            p_kb.goto(url_inicio)
            p_kb.wait_for_load_state("domcontentloaded")

            primer_kpi = p_kb.locator('a.inicio-kpi[data-kpi-key="gastos_por_decidir"]')
            primer_kpi.focus()
            focused_key = p_kb.evaluate("() => document.activeElement?.dataset?.kpiKey || ''")
            assert focused_key == "gastos_por_decidir"
            primer_kpi.press("Enter")
            p_kb.wait_for_load_state("domcontentloaded")
            assert "pendiente=decision" in p_kb.url
            assert "Compra browser 2B" in p_kb.content()
            assert kb_errors == []
            ctx_kb.close()

            # 4. Degradación total con java_script_enabled=False (1280×800 y 390×844)
            for ancho, alto in ((1280, 800), (390, 844)):
                ctx_nojs = _contexto_auth(
                    browser,
                    live_server,
                    sesiones["sol"],
                    width=ancho,
                    height=alto,
                    java_script_enabled=False,
                )
                p_nojs = ctx_nojs.new_page()
                p_nojs.goto(url_inicio)
                p_nojs.wait_for_load_state("domcontentloaded")

                assert p_nojs.locator(acciones_encabezado).count() == 0
                assert p_nojs.locator("a.inicio-kpi").count() == 4
                assert p_nojs.locator("a.inicio-card").count() == 4
                overflow_nojs = p_nojs.evaluate(
                    "() => document.documentElement.scrollWidth "
                    "> document.documentElement.clientWidth"
                )
                assert overflow_nojs is False

                # Clic real en KPI sin JS navega al listado de gastos
                p_nojs.locator('a.inicio-kpi[data-kpi-key="gastos_en_curso"]').click()
                p_nojs.wait_for_load_state("domcontentloaded")
                assert reverse("gastos:lista") in p_nojs.url
                assert "Compra browser 2B" in p_nojs.content()
                assert p_nojs.get_by_role("link", name="Nueva solicitud", exact=True).is_visible()

                p_nojs.goto(url_inicio)
                p_nojs.locator(f'a.inicio-card[href="{reverse("facturacion:lista")}"]').click()
                assert p_nojs.get_by_role("link", name="Nueva solicitud", exact=True).is_visible()
                ctx_nojs.close()
        finally:
            browser.close()
