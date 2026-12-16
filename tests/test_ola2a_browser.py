"""Pruebas E2E en Chromium para el Bloque 2A: tema, portada, acceso local y CSS."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test.client import Client
from django.urls import reverse

from identidad.models import CuentaLocal
from tests.soporte_gastos import asegurar_centro_costo_activo
from tests.soporte_identidad import activar_identidad_local, asegurar_cuenta_local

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


def _crear_contexto_auth(
    browser: Any,
    live_server: Any,
    session_cookie_value: str,
    *,
    width: int = 1280,
    height: int = 800,
    color_scheme: str = "light",
) -> Any:
    host = live_server.url.split("://")[1].split(":")[0]
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=color_scheme,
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


def _esperar_icono_activo(page: Any, esperado: str) -> None:
    """Espera a que el ícono esperado alcance opacity 1 y los demás opacity 0."""
    page.wait_for_function(
        """(activo) => {
            const modos = ['light', 'dark', 'system'];
            return modos.every(modo => {
                const el = document.querySelector(`.theme-icon--${modo}`);
                if (!el) return false;
                const op = getComputedStyle(el).opacity;
                return modo === activo ? op === '1' : op === '0';
            });
        }""",
        arg=esperado,
        timeout=3000,
    )


@pytest.mark.django_db(transaction=True)
def test_e2e_ola2a_tema_portada_login_local_errores_y_sin_js(
    live_server: Any,
    settings: Any,
) -> None:
    """Verifica tema, portada en 1920/1280/390, /cuentas/acceso/, errores y sin JS."""
    activar_identidad_local(settings)

    user_model = get_user_model()
    sol = user_model.objects.create_user(
        username="sol_e2e_2a",
        password="ClaveSintetica2A!",
        email="sol.2a@example.invalid",
        first_name="Laura",
        last_name="Sintética",
    )
    for nombre in ("gastos_solicitante", "facturacion_solicitante"):
        sol.groups.add(Group.objects.get_or_create(name=nombre)[0])
    asegurar_cuenta_local(sol)
    sol_session = _obtener_cookie_sesion(sol)

    admin = user_model.objects.create_user(
        username="admin_e2e_2a",
        password="ClaveSinteticaAdmin2A!",
        email="admin.2a@example.invalid",
        first_name="Admin",
        last_name="Sintético",
    )
    admin.groups.add(Group.objects.get_or_create(name="local_administracion")[0])
    CuentaLocal.objects.create(
        user=admin,
        email="admin.2a@example.invalid",
        nombre_completo="Admin Sintético",
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=datetime(2026, 11, 20, tzinfo=UTC),
    )
    objetivo_user = user_model.objects.create_user(
        username="obj_e2e_2a",
        password="ClaveSinteticaObj2A!",
        email="obj.2a@example.invalid",
    )
    cuenta_obj = CuentaLocal.objects.create(
        user=objetivo_user,
        email="obj.2a@example.invalid",
        nombre_completo="Titular Sintético 2A",
        area_habitual="Área Inicial",
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=datetime(2026, 11, 20, tzinfo=UTC),
    )
    admin_session = _obtener_cookie_sesion(admin)
    asegurar_centro_costo_activo()

    url_portada = f"{live_server.url}{reverse('portada')}"
    url_login = f"{live_server.url}{reverse('cuentas:login')}"
    url_presentar = f"{live_server.url}{reverse('gastos:presentar')}"
    url_fac_nueva = f"{live_server.url}{reverse('facturacion:presentar')}"
    url_fac_lista = f"{live_server.url}{reverse('facturacion:lista')}"
    url_editar = f"{live_server.url}{reverse('cuentas:usuario_editar', args=[cuenta_obj.pk])}"

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1. Portada en 1920×1080: proporciones UX-10 + cambio dinámico de ícono de tema
            ctx_1920 = browser.new_context(viewport={"width": 1920, "height": 1080})
            page = ctx_1920.new_page()
            errors_1920: list[Any] = []
            page.on("pageerror", lambda err: errors_1920.append(err))

            page.goto(url_portada)
            page.wait_for_load_state("domcontentloaded")

            # Estado inicial: modo Sistema
            _esperar_icono_activo(page, "system")
            summary = page.locator("[data-theme-panel] > summary")
            assert summary.is_visible()
            assert summary.get_attribute("aria-label") == "Apariencia: Sistema"
            assert summary.get_attribute("title") == "Apariencia: Sistema"

            # Cambiar a Claro -> Oscuro (con reload) -> Sistema y validar ícono + aria-label
            for modo, etiqueta in (
                ("light", "Apariencia: Claro"),
                ("dark", "Apariencia: Oscuro"),
                ("system", "Apariencia: Sistema"),
            ):
                summary.click()
                page.locator(f'[data-theme-choice="{modo}"]').click()
                _esperar_icono_activo(page, modo)
                assert summary.get_attribute("aria-label") == etiqueta
                assert summary.get_attribute("title") == etiqueta
                tema_root = page.evaluate("() => document.documentElement.dataset.theme ?? null")
                assert tema_root == (None if modo == "system" else modo)
                if modo == "dark":
                    page.reload()
                    page.wait_for_load_state("domcontentloaded")
                    _esperar_icono_activo(page, "dark")
                    assert summary.get_attribute("aria-label") == "Apariencia: Oscuro"
                    assert summary.get_attribute("title") == "Apariencia: Oscuro"
                    assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"

            # Proporciones UX-10 en 1920×1080 (layout 100dvh centrado con pie anclado)
            metricas_1920 = page.evaluate(
                """() => {
                    const h1 = document.querySelector('.portada-intro h1');
                    const rect = h1.getBoundingClientRect();
                    return {
                        fontSize: parseFloat(getComputedStyle(h1).fontSize),
                        top: rect.top,
                        bottom: rect.bottom,
                        overflow: document.documentElement.scrollWidth > window.innerWidth,
                    };
                }"""
            )
            assert metricas_1920["fontSize"] <= 50.0, metricas_1920
            assert 80.0 <= metricas_1920["top"] <= 460.0, metricas_1920
            assert metricas_1920["bottom"] < 600.0, metricas_1920
            assert metricas_1920["overflow"] is False
            assert errors_1920 == []
            ctx_1920.close()

            # 1b. prefers-reduced-motion: reduce desactiva transiciones del ícono de tema
            ctx_rm = browser.new_context(
                viewport={"width": 1280, "height": 800},
                reduced_motion="reduce",
            )
            p_rm = ctx_rm.new_page()
            rm_errors: list[Any] = []
            p_rm.on("pageerror", lambda err: rm_errors.append(err))
            p_rm.goto(url_portada)
            p_rm.wait_for_load_state("domcontentloaded")
            dur = p_rm.evaluate(
                """() => {
                    const el = document.querySelector('.theme-icon--system');
                    return getComputedStyle(el).transitionDuration;
                }"""
            )
            assert dur == "0s"
            assert rm_errors == []
            ctx_rm.close()

            # 2. Portada en 1280×800 y 390×844 (cero overflow y cero pageerrors)
            for ancho, alto in ((1280, 800), (390, 844)):
                ctx_vp = browser.new_context(viewport={"width": ancho, "height": alto})
                p_vp = ctx_vp.new_page()
                vp_errors: list[Any] = []
                p_vp.on("pageerror", lambda err, errs=vp_errors: errs.append(err))
                p_vp.goto(url_portada)
                p_vp.wait_for_load_state("domcontentloaded")
                overflow = p_vp.evaluate(
                    "() => document.documentElement.scrollWidth > window.innerWidth"
                )
                assert overflow is False, (ancho, alto)
                assert vp_errors == []
                ctx_vp.close()

            # 3. Acceso local en 1280×800 y 390×844 (claro y oscuro)
            for ancho, alto, esquema in ((1280, 800, "light"), (390, 844, "dark")):
                ctx_login = browser.new_context(
                    viewport={"width": ancho, "height": alto},
                    color_scheme=esquema,
                )
                p_login = ctx_login.new_page()
                login_errors: list[Any] = []
                p_login.on("pageerror", lambda err, errs=login_errors: errs.append(err))

                p_login.goto(url_login)
                p_login.wait_for_load_state("domcontentloaded")

                assert p_login.locator(".cuentas-card").is_visible()
                assert p_login.locator(".brand-lockup-full").is_visible()
                assert p_login.locator("[data-theme-panel] > summary").is_visible()
                _esperar_icono_activo(p_login, "system")

                datos_login = p_login.evaluate(
                    """() => {
                        const card = document.querySelector('.cuentas-card');
                        const cs = getComputedStyle(card);
                        return {
                            borderRadius: parseFloat(cs.borderRadius),
                            borderWidth: parseFloat(cs.borderTopWidth),
                            overflow: document.documentElement.scrollWidth > window.innerWidth,
                        };
                    }"""
                )
                assert datos_login["borderRadius"] >= 8.0
                assert datos_login["borderWidth"] >= 1.0
                assert datos_login["overflow"] is False, (ancho, alto, esquema)

                # Enviar vacío para verificar .form-error-summary moderno
                p_login.locator("button[type='submit']").click()
                p_login.wait_for_selector("#cuentas-errores")
                borde_err = p_login.evaluate(
                    """() => {
                        const el = document.getElementById('cuentas-errores');
                        return getComputedStyle(el).borderLeftWidth;
                    }"""
                )
                assert borde_err == "3px"
                assert login_errors == []
                ctx_login.close()

            # 4. Global .form-error-summary (Gastos y Facturación) + select option con Inter
            for esquema in ("light", "dark"):
                ctx_auth = _crear_contexto_auth(
                    browser, live_server, sol_session, width=1280, height=800, color_scheme=esquema
                )
                p_auth = ctx_auth.new_page()
                auth_errors: list[Any] = []
                p_auth.on("pageerror", lambda err, errs=auth_errors: errs.append(err))

                # Gastos presentar
                p_auth.goto(url_presentar)
                p_auth.wait_for_load_state("domcontentloaded")

                fuente_opt = p_auth.evaluate(
                    """() => {
                        const opt = document.querySelector('select option');
                        return opt ? getComputedStyle(opt).fontFamily : '';
                    }"""
                )
                assert "Inter" in fuente_opt, (esquema, fuente_opt)

                p_auth.locator("button[type='submit']:has-text('Enviar solicitud')").click()
                p_auth.wait_for_selector("#ns-error-summary")
                estilos_err = p_auth.evaluate(
                    """() => {
                        const box = document.getElementById('ns-error-summary');
                        const ul = box.querySelector('ul');
                        const a = box.querySelector('a');
                        return {
                            borderLeftWidth: getComputedStyle(box).borderLeftWidth,
                            listStyleType: getComputedStyle(ul).listStyleType,
                            textDecorationLine: getComputedStyle(a).textDecorationLine,
                            beforeContent: getComputedStyle(a, '::before').content,
                            marginLeft: getComputedStyle(a).marginLeft,
                        };
                    }"""
                )
                assert estilos_err["borderLeftWidth"] == "3px", esquema
                assert estilos_err["listStyleType"] == "none", esquema
                assert estilos_err["textDecorationLine"] == "none", esquema
                assert "→" in estilos_err["beforeContent"], esquema
                assert estilos_err["marginLeft"] == "-6px", esquema

                # Facturación nueva: verifica promoción global en > strong + ul + a
                p_auth.goto(url_fac_nueva)
                p_auth.wait_for_load_state("domcontentloaded")
                p_auth.evaluate(
                    "() => { document.querySelector('form.fac-form').noValidate = true; }"
                )
                p_auth.locator("main button[type='submit']").click()
                p_auth.wait_for_selector(".form-error-summary")
                estilos_fac = p_auth.evaluate(
                    """() => {
                        const box = document.querySelector('.form-error-summary');
                        const ul = box.querySelector('ul');
                        const a = box.querySelector('a');
                        return {
                            borderLeftWidth: getComputedStyle(box).borderLeftWidth,
                            listStyleType: getComputedStyle(ul).listStyleType,
                            textDecorationLine: getComputedStyle(a).textDecorationLine,
                        };
                    }"""
                )
                assert estilos_fac["borderLeftWidth"] == "3px", esquema
                assert estilos_fac["listStyleType"] == "none", esquema
                assert estilos_fac["textDecorationLine"] == "none", esquema
                assert auth_errors == []
                ctx_auth.close()

            # 4b. Verificación cruzada en Facturación móvil 390×844 (0 px overflow)
            ctx_fac_mob = _crear_contexto_auth(
                browser, live_server, sol_session, width=390, height=844
            )
            p_fac_mob = ctx_fac_mob.new_page()
            fac_mob_errors: list[Any] = []
            p_fac_mob.on("pageerror", lambda err: fac_mob_errors.append(err))
            p_fac_mob.goto(url_fac_lista)
            p_fac_mob.wait_for_load_state("domcontentloaded")
            assert (
                p_fac_mob.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )
            assert fac_mob_errors == []
            ctx_fac_mob.close()

            # 4c. DM-1: <a class="btn btn-secondary"> dentro de .form-error-summary (vista real)
            ctx_dm1 = _crear_contexto_auth(
                browser, live_server, admin_session, width=1280, height=800, color_scheme="light"
            )
            p_dm1 = ctx_dm1.new_page()
            p_dm1_b = ctx_dm1.new_page()
            dm1_errors: list[Any] = []
            p_dm1.on("pageerror", lambda err: dm1_errors.append(err))
            p_dm1_b.on("pageerror", lambda err: dm1_errors.append(err))

            p_dm1.goto(url_editar)
            p_dm1.wait_for_load_state("domcontentloaded")
            p_dm1_b.goto(url_editar)
            p_dm1_b.wait_for_load_state("domcontentloaded")

            # Segunda pestaña guarda cambios primero; primera pestaña recibe 409 con Recargar
            p_dm1_b.locator('input[name="area_habitual"]').fill("Área Modificada Concurrente")
            p_dm1_b.locator("main button[type='submit']").click()
            p_dm1_b.wait_for_load_state("domcontentloaded")

            p_dm1.locator("main button[type='submit']").click()
            p_dm1.wait_for_selector(".form-error-summary a.btn.btn-secondary")

            btn_recarga = p_dm1.locator(".form-error-summary a.btn.btn-secondary")
            estilos_btn = p_dm1.evaluate(
                """() => {
                    const btn = document.querySelector('.form-error-summary a.btn.btn-secondary');
                    const cs = getComputedStyle(btn);
                    const before = getComputedStyle(btn, '::before');
                    return {
                        beforeContent: before.content,
                        marginLeft: cs.marginLeft,
                        alignItems: cs.alignItems,
                        minHeight: parseFloat(cs.minHeight),
                        borderTopWidth: parseFloat(cs.borderTopWidth),
                    };
                }"""
            )
            assert estilos_btn["beforeContent"] == "none", estilos_btn
            assert estilos_btn["marginLeft"] == "0px", estilos_btn
            assert estilos_btn["alignItems"] == "center", estilos_btn
            assert estilos_btn["minHeight"] >= 36.0, estilos_btn
            assert estilos_btn["borderTopWidth"] >= 1.0, estilos_btn

            btn_recarga.hover()
            hover_colors = p_dm1.evaluate(
                """() => {
                    const btn = document.querySelector('.form-error-summary a.btn.btn-secondary');
                    const cs = getComputedStyle(btn);
                    return { bg: cs.backgroundColor, color: cs.color };
                }"""
            )
            assert hover_colors["bg"] != "rgb(254, 242, 242)", hover_colors
            assert hover_colors["color"] != "rgb(185, 28, 28)", hover_colors
            assert dm1_errors == []
            ctx_dm1.close()

            # 5. Portada y acceso local sin JavaScript (1280×800 y 390×844)
            for ancho, alto in ((1280, 800), (390, 844)):
                ctx_nojs = browser.new_context(
                    viewport={"width": ancho, "height": alto},
                    java_script_enabled=False,
                )
                p_nojs = ctx_nojs.new_page()
                for url in (url_portada, url_login):
                    p_nojs.goto(url)
                    p_nojs.wait_for_load_state("domcontentloaded")
                    assert not p_nojs.locator("[data-theme-panel]").is_visible()
                    overflow = p_nojs.evaluate(
                        "() => document.documentElement.scrollWidth > window.innerWidth"
                    )
                    assert overflow is False, (url, ancho, alto)
                ctx_nojs.close()
        finally:
            browser.close()
