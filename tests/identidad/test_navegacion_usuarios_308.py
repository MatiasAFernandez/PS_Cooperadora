"""Pruebas de Issue #308: agrupación de Usuarios, Solicitudes de cuenta y Permisos."""

from __future__ import annotations

import os
import re
from types import SimpleNamespace
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.urls import resolve, reverse
from django.utils import timezone

from identidad.models import CuentaLocal
from identidad.services import Actor
from tests.soporte_identidad import activar_identidad_local

pytestmark = pytest.mark.django_db

ASIDE_RE = re.compile(r"<aside\b[^>]*id=\"app-nav\"[^>]*>.*?</aside>", re.S)
TABS_USUARIOS_RE = re.compile(
    r"<nav\b[^>]*aria-label=\"Secciones de usuarios\"[^>]*>.*?</nav>", re.S
)


def _crear_cuenta_local(
    username: str,
    nombre: str,
    *,
    grupos: tuple[str, ...] = ("local_solicitante",),
    estado: str = CuentaLocal.Estado.APROBADA,
    verificado: bool = True,
) -> CuentaLocal:
    email = f"{username}@example.invalid"
    user = get_user_model().objects.create_user(
        username=username,
        email=email,
        password="ClaveSintetica308!",
    )
    for nombre_grupo in grupos:
        grupo, _ = Group.objects.get_or_create(name=nombre_grupo)
        user.groups.add(grupo)
    return CuentaLocal.objects.create(
        user=user,
        email=email,
        nombre_completo=nombre,
        area_habitual="Administración",
        estado=estado,
        email_verificado_en=timezone.now() if verificado else None,
    )


def _cliente(user: Any) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _extraer_aside(html: str) -> str:
    match = ASIDE_RE.search(html)
    assert match is not None, "No se encontró <aside id='app-nav'> en la respuesta."
    return match.group(0)


def _extraer_tabs_usuarios(html: str) -> str | None:
    match = TABS_USUARIOS_RE.search(html)
    return match.group(0) if match is not None else None


# ---------------------------------------------------------------------------
# a) Sidebar con identidad.administrar_cuentas
# ---------------------------------------------------------------------------


def test_sidebar_admin_cuentas_agrupa_usuarios_y_mantiene_configuracion(settings: Any) -> None:
    activar_identidad_local(settings)
    admin = _crear_cuenta_local(
        "admin_308_sidebar",
        "Admin Sidebar 308",
        grupos=("local_administracion", "gestion_configuracion"),
    )
    solicitante = _crear_cuenta_local("sol_308_sidebar", "Solicitante Sidebar 308")
    client = _cliente(admin.user)

    url_usuarios = reverse("cuentas:usuarios")
    url_altas = reverse("cuentas:altas")
    url_permisos = reverse("gestion:permisos")
    url_config = reverse("gestion:configuracion", args=["GASTO"])

    rutas_agrupadas = (
        url_usuarios,
        reverse("cuentas:usuario_detalle", args=[solicitante.pk]),
        reverse("cuentas:usuario_editar", args=[solicitante.pk]),
        url_altas,
        url_permisos,
        reverse("gestion:permisos_solicitante", args=[solicitante.pk]),
    )

    for ruta in rutas_agrupadas:
        resp = client.get(ruta)
        assert resp.status_code == 200, ruta
        aside = _extraer_aside(resp.content.decode("utf-8"))

        # Único enlace Usuarios en el sidebar; sin ítems separados Altas / Permisos
        assert f'<a href="{url_usuarios}" title="Usuarios" aria-current="page">' in aside, ruta
        assert f'href="{url_altas}"' not in aside, ruta
        assert 'title="Solicitudes de cuenta"' not in aside, ruta
        assert f'href="{url_permisos}"' not in aside, ruta
        assert 'title="Permisos"' not in aside, ruta

        # Configuración permanece independiente y sin marcar como activa en rutas de Usuarios
        assert f'<a href="{url_config}" title="Configuración">' in aside, ruta

    # En Configuración, sólo Configuración queda marcada como activa
    resp_cfg = client.get(url_config)
    assert resp_cfg.status_code == 200
    aside_cfg = _extraer_aside(resp_cfg.content.decode("utf-8"))
    assert f'<a href="{url_config}" title="Configuración" aria-current="page">' in aside_cfg
    assert f'<a href="{url_usuarios}" title="Usuarios">' in aside_cfg


# ---------------------------------------------------------------------------
# b) Perfil con sólo gestion.configurar
# ---------------------------------------------------------------------------


def test_sidebar_y_autorizacion_solo_gestion_configurar(settings: Any) -> None:
    activar_identidad_local(settings)
    solo_cfg = _crear_cuenta_local(
        "solo_cfg_308",
        "Solo Configurador 308",
        grupos=("gestion_configuracion",),
    )
    client = _cliente(solo_cfg.user)

    url_usuarios = reverse("cuentas:usuarios")
    url_altas = reverse("cuentas:altas")
    url_permisos = reverse("gestion:permisos")
    url_config = reverse("gestion:configuracion", args=["GASTO"])

    resp_cfg = client.get(url_config)
    assert resp_cfg.status_code == 200
    aside = _extraer_aside(resp_cfg.content.decode("utf-8"))
    assert f'href="{url_usuarios}"' not in aside
    assert f'href="{url_altas}"' not in aside
    assert 'title="Usuarios"' not in aside
    assert 'title="Solicitudes de cuenta"' not in aside
    assert f'<a href="{url_permisos}" title="Permisos">' in aside
    assert f'<a href="{url_config}" title="Configuración" aria-current="page">' in aside

    # Bloqueo 403 en Usuarios y Solicitudes de cuenta; 302 desde Permisos a Parámetros
    assert client.get(url_usuarios).status_code == 403
    assert client.get(url_altas).status_code == 403
    resp_perm = client.get(url_permisos)
    assert resp_perm.status_code == 302
    assert resp_perm.url == f"{url_config}?seccion=parametros"


# ---------------------------------------------------------------------------
# c) Solicitante sin capacidades administrativas
# ---------------------------------------------------------------------------


def test_solicitante_sin_entradas_administrativas_y_403_en_las_tres_rutas(settings: Any) -> None:
    activar_identidad_local(settings)
    solicitante = _crear_cuenta_local("sol_sin_admin_308", "Solicitante Común 308")
    client = _cliente(solicitante.user)

    resp_inicio = client.get(reverse("cuentas:inicio"))
    assert resp_inicio.status_code == 200
    aside = _extraer_aside(resp_inicio.content.decode("utf-8"))
    assert "Gestión" not in aside
    assert f'href="{reverse("cuentas:usuarios")}"' not in aside
    assert f'href="{reverse("cuentas:altas")}"' not in aside
    assert f'href="{reverse("gestion:permisos")}"' not in aside
    assert 'title="Configuración"' not in aside

    assert client.get(reverse("cuentas:usuarios")).status_code == 403
    assert client.get(reverse("cuentas:altas")).status_code == 403
    assert client.get(reverse("gestion:permisos")).status_code == 403


# ---------------------------------------------------------------------------
# d) Subnavegación _tabs_usuarios.html
# ---------------------------------------------------------------------------


def test_tabs_usuarios_visibles_en_primer_nivel_y_ausentes_en_segundo_nivel(
    settings: Any,
) -> None:
    activar_identidad_local(settings)
    admin = _crear_cuenta_local(
        "admin_tabs_308",
        "Admin Tabs 308",
        grupos=("local_administracion", "gestion_configuracion"),
    )
    solicitante = _crear_cuenta_local("sol_tabs_308", "Solicitante Tabs 308")
    client = _cliente(admin.user)

    url_usuarios = reverse("cuentas:usuarios")
    url_altas = reverse("cuentas:altas")
    url_permisos = reverse("gestion:permisos")

    casos_primer_nivel = (
        (url_usuarios, url_usuarios, "Usuarios"),
        (url_altas, url_altas, "Solicitudes de cuenta"),
        (url_permisos, url_permisos, "Permisos"),
    )
    for ruta, href_activo, texto_activo in casos_primer_nivel:
        resp = client.get(ruta)
        assert resp.status_code == 200, ruta
        tabs = _extraer_tabs_usuarios(resp.content.decode("utf-8"))
        assert tabs is not None, ruta
        assert 'class="ui-tabs-underline"' in tabs
        assert f'<a href="{href_activo}" aria-current="page">{texto_activo}</a>' in tabs
        assert tabs.count('aria-current="page"') == 1
        assert f'href="{url_usuarios}"' in tabs
        assert f'href="{url_altas}"' in tabs
        assert f'href="{url_permisos}"' in tabs

    # Ausente en pantallas de 2.º nivel/detalle
    rutas_segundo_nivel = (
        reverse("cuentas:usuario_detalle", args=[solicitante.pk]),
        reverse("gestion:permisos_solicitante", args=[solicitante.pk]),
    )
    for ruta in rutas_segundo_nivel:
        resp = client.get(ruta)
        assert resp.status_code == 200, ruta
        assert _extraer_tabs_usuarios(resp.content.decode("utf-8")) is None, ruta


def test_tabs_usuarios_oculta_si_actor_no_tiene_dos_o_mas_subsecciones() -> None:
    for caps in ((), ("gestion.configurar",), ("gastos.consultar_todas",)):
        actor = Actor(subject_id=99, capabilities=frozenset(caps))
        html = render_to_string(
            "comunes/_tabs_usuarios.html",
            {"actor": actor, "subseccion_usuarios": "permisos"},
        )
        assert html.strip() == ""
        assert "<nav" not in html


# ---------------------------------------------------------------------------
# e) Acceso usuario_detalle -> permisos_solicitante?volver=usuario y retorno
# ---------------------------------------------------------------------------


def test_flujo_ficha_usuario_gestionar_permisos_y_defensa_en_profundidad(
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    activar_identidad_local(settings)
    admin = _crear_cuenta_local(
        "admin_flujo_308",
        "Admin Flujo 308",
        grupos=("local_administracion",),
    )
    solicitante = _crear_cuenta_local("sol_flujo_308", "Solicitante Flujo 308")
    client = _cliente(admin.user)

    url_ficha = reverse("cuentas:usuario_detalle", args=[solicitante.pk])
    url_permisos_sol = reverse("gestion:permisos_solicitante", args=[solicitante.pk])

    resp_ficha = client.get(url_ficha)
    assert resp_ficha.status_code == 200
    assert f'href="{url_permisos_sol}?volver=usuario"' in resp_ficha.content.decode("utf-8")

    resp_perm = client.get(f"{url_permisos_sol}?volver=usuario")
    assert resp_perm.status_code == 200
    html_perm = resp_perm.content.decode("utf-8")
    assert resp_perm.context["url_ficha_usuario"] == url_ficha
    assert resp_perm.context["listado"] == url_ficha
    assert resp_perm.context["texto_volver"] == "Volver a la ficha del usuario"
    assert f'href="{url_ficha}"' in html_perm

    # Defensa en profundidad: si un actor sin identidad.administrar_cuentas accede,
    # url_ficha_usuario queda vacío y volver=usuario no expone la ficha.
    solo_cfg = _crear_cuenta_local(
        "solo_cfg_defensa_308",
        "Solo Config Defensa 308",
        grupos=("gestion_configuracion",),
    )
    monkeypatch.setattr("gestion.views_permisos.puede_gestionar_permisos", lambda _actor: True)
    monkeypatch.setattr("gestion.permisos.puede_gestionar_permisos", lambda _actor: True)
    resp_defensa = _cliente(solo_cfg.user).get(f"{url_permisos_sol}?volver=usuario")
    assert resp_defensa.status_code == 200
    assert resp_defensa.context["url_ficha_usuario"] == ""
    assert resp_defensa.context["listado"] == reverse("gestion:permisos")
    assert "Ver ficha de usuario" not in resp_defensa.content.decode("utf-8")


def test_sidebar_template_compara_explicitamente_subrutas_sin_falsos_positivos() -> None:
    actor = Actor(
        subject_id=7,
        capabilities=frozenset({"identidad.administrar_cuentas", "gestion.configurar"}),
    )
    request = RequestFactory().get(reverse("cuentas:estado"))
    request.resolver_match = resolve(reverse("cuentas:estado"))
    request.user = SimpleNamespace(
        get_full_name=lambda: "Admin Estado",
        get_username=lambda: "admin_estado",
    )
    html = render_to_string(
        "comunes/navegacion_tramites.html",
        {"actor": actor},
        request=request,
    )
    assert f'<a href="{reverse("cuentas:usuarios")}" title="Usuarios">' in html
    assert (
        f'<a href="{reverse("cuentas:usuarios")}" title="Usuarios" aria-current="page">'
        not in html
    )


# ---------------------------------------------------------------------------
# f) E2E Playwright Chromium headless
# ---------------------------------------------------------------------------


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


def _crear_contexto_playwright(
    browser: Any,
    live_server: Any,
    session_id: str,
    *,
    width: int,
    height: int,
    color_scheme: str = "light",
    has_touch: bool = False,
    is_mobile: bool = False,
    java_script_enabled: bool = True,
) -> Any:
    host = live_server.url.split("://")[1].split(":")[0]
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=color_scheme,
        has_touch=has_touch,
        is_mobile=is_mobile,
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
def test_e2e_navegacion_usuarios_308_escritorio_movil_teclado_y_sin_js(
    live_server: Any,
    settings: Any,
) -> None:
    """E2E Chromium: 1280×800 claro, 390×844 oscuro/táctil, teclado (Tab/Enter) y sin JS."""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    activar_identidad_local(settings)

    admin = _crear_cuenta_local(
        "admin_e2e_308",
        "Camila Administradora 308",
        grupos=("local_administracion", "gestion_configuracion"),
    )
    solicitante = _crear_cuenta_local(
        "sol_e2e_308",
        "Lucía Solicitante 308",
        grupos=("local_solicitante",),
    )
    _crear_cuenta_local(
        "pendiente_e2e_308",
        "Mateo Pendiente 308",
        grupos=("local_solicitante",),
        estado=CuentaLocal.Estado.PENDIENTE,
    )

    client = Client()
    client.force_login(admin.user)
    session_id = client.cookies["sessionid"].value

    url_usuarios = f"{live_server.url}{reverse('cuentas:usuarios')}"
    url_altas = f"{live_server.url}{reverse('cuentas:altas')}"
    url_permisos = f"{live_server.url}{reverse('gestion:permisos')}"
    url_ficha = f"{live_server.url}{reverse('cuentas:usuario_detalle', args=[solicitante.pk])}"

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1. Escritorio 1280×800 (claro): recorrido + ergonomía 32–36 px + teclado (Tab/Enter)
            ctx_desk = _crear_contexto_playwright(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                color_scheme="light",
            )
            page = ctx_desk.new_page()
            errores_desk: list[Any] = []
            page.on("pageerror", lambda err: errores_desk.append(err))

            page.goto(url_usuarios)
            page.wait_for_load_state("domcontentloaded")

            # Overflow horizontal 0 px y controles de pestañas 32–36 px en escritorio
            metricas_desk = page.evaluate(
                """() => {
                    const overflow = document.documentElement.scrollWidth
                        - document.documentElement.clientWidth;
                    const tabs = Array.from(
                        document.querySelectorAll('nav[aria-label="Secciones de usuarios"] a')
                    ).map(a => ({
                        texto: a.textContent.trim(),
                        h: a.getBoundingClientRect().height,
                        current: a.getAttribute('aria-current'),
                    }));
                    const asideLinks = Array.from(
                        document.querySelectorAll('#app-nav .app-nav-body a .app-nl')
                    ).map(el => el.textContent.trim());
                    return { overflow, tabs, asideLinks };
                }"""
            )
            assert metricas_desk["overflow"] <= 0, metricas_desk
            assert "Usuarios" in metricas_desk["asideLinks"]
            assert "Solicitudes de cuenta" not in metricas_desk["asideLinks"]
            assert "Permisos" not in metricas_desk["asideLinks"]
            assert "Configuración" in metricas_desk["asideLinks"]
            assert len(metricas_desk["tabs"]) == 3
            for tab in metricas_desk["tabs"]:
                assert 32.0 <= tab["h"] <= 36.5, tab

            # Navegación por teclado (Tab + Enter): Usuarios -> Solicitudes de cuenta -> Permisos
            page.locator('nav[aria-label="Secciones de usuarios"] a').first.focus()
            page.keyboard.press("Tab")
            assert page.evaluate(
                "() => document.activeElement.textContent.trim()"
            ) == "Solicitudes de cuenta"
            with page.expect_navigation():
                page.keyboard.press("Enter")
            page.wait_for_load_state("domcontentloaded")
            assert page.url.rstrip("/") == url_altas.rstrip("/")
            assert (
                page.locator(
                    'nav[aria-label="Secciones de usuarios"] a[aria-current="page"]'
                ).inner_text().strip()
                == "Solicitudes de cuenta"
            )
            assert (
                page.evaluate(
                    "() => document.documentElement.scrollWidth"
                    " - document.documentElement.clientWidth"
                )
                <= 0
            )

            page.locator(
                'nav[aria-label="Secciones de usuarios"] a[aria-current="page"]'
            ).focus()
            page.keyboard.press("Tab")
            assert page.evaluate("() => document.activeElement.textContent.trim()") == "Permisos"
            with page.expect_navigation():
                page.keyboard.press("Enter")
            page.wait_for_load_state("domcontentloaded")
            assert page.url.rstrip("/") == url_permisos.rstrip("/")
            assert (
                page.locator(
                    'nav[aria-label="Secciones de usuarios"] a[aria-current="page"]'
                ).inner_text().strip()
                == "Permisos"
            )
            assert (
                page.evaluate(
                    "() => document.documentElement.scrollWidth"
                    " - document.documentElement.clientWidth"
                )
                <= 0
            )

            # Ir a Ficha -> Gestionar permisos -> Volver a la ficha
            page.goto(url_ficha)
            page.wait_for_load_state("domcontentloaded")
            assert page.locator('nav[aria-label="Secciones de usuarios"]').count() == 0
            page.locator("a:has-text('Gestionar permisos')").click()
            page.wait_for_load_state("domcontentloaded")
            assert "volver=usuario" in page.url
            assert page.locator('nav[aria-label="Secciones de usuarios"]').count() == 0
            assert errores_desk == []
            ctx_desk.close()

            # 2. Móvil 390×844 (oscuro y táctil): overflow 0 px y controles >= 44 px
            ctx_mob = _crear_contexto_playwright(
                browser,
                live_server,
                session_id,
                width=390,
                height=844,
                color_scheme="dark",
                has_touch=True,
                is_mobile=True,
            )
            page_mob = ctx_mob.new_page()
            errores_mob: list[Any] = []
            page_mob.on("pageerror", lambda err: errores_mob.append(err))

            for ruta in (url_usuarios, url_altas, url_permisos):
                resp = page_mob.goto(ruta)
                assert resp is not None and resp.status == 200, ruta
                page_mob.wait_for_load_state("domcontentloaded")
                metricas_mob = page_mob.evaluate(
                    """() => {
                        const overflow = document.documentElement.scrollWidth
                            - document.documentElement.clientWidth;
                        const tabs = Array.from(
                            document.querySelectorAll(
                                'nav[aria-label="Secciones de usuarios"] a'
                            )
                        ).map(a => ({
                            texto: a.textContent.trim(),
                            h: a.getBoundingClientRect().height,
                        }));
                        return { overflow, tabs };
                    }"""
                )
                assert metricas_mob["overflow"] <= 0, (ruta, metricas_mob)
                assert len(metricas_mob["tabs"]) == 3
                for tab in metricas_mob["tabs"]:
                    assert tab["h"] >= 44.0, (ruta, tab)

            assert errores_mob == []
            ctx_mob.close()

            # 3. Sin JavaScript (java_script_enabled=False): recorrido completo
            ctx_nojs = _crear_contexto_playwright(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                color_scheme="light",
                java_script_enabled=False,
            )
            page_nojs = ctx_nojs.new_page()

            page_nojs.goto(url_usuarios)
            page_nojs.locator(
                'nav[aria-label="Secciones de usuarios"] a:has-text("Solicitudes de cuenta")'
            ).click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert page_nojs.url.rstrip("/") == url_altas.rstrip("/")

            page_nojs.locator(
                'nav[aria-label="Secciones de usuarios"] a:has-text("Permisos")'
            ).click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert page_nojs.url.rstrip("/") == url_permisos.rstrip("/")

            page_nojs.locator(
                'nav[aria-label="Secciones de usuarios"] a:has-text("Usuarios")'
            ).click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert page_nojs.url.rstrip("/") == url_usuarios.rstrip("/")

            page_nojs.locator("a:has-text('Lucía Solicitante 308')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert page_nojs.url.rstrip("/") == url_ficha.rstrip("/")

            page_nojs.locator("a:has-text('Gestionar permisos')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert "volver=usuario" in page_nojs.url

            page_nojs.locator("a:has-text('Volver a la ficha del usuario')").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert page_nojs.url.rstrip("/") == url_ficha.rstrip("/")

            ctx_nojs.close()
        finally:
            browser.close()
