"""Pruebas de precarga editable de nombre y sugerencia de fecha de pago (#245)."""

from __future__ import annotations

import os
from datetime import date
from typing import Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from facturacion.models import SolicitudFacturacion
from facturacion.models_cobros import CobroExterno
from facturacion.workflow import (
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)

pytestmark = pytest.mark.django_db(transaction=True)


def _cliente(user) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _pdf() -> SimpleUploadedFile:
    return SimpleUploadedFile("pago.pdf", b"%PDF-1.7\nPago ficticio\n%%EOF", "application/pdf")


def test_get_nueva_precarga_nombre_desde_cuenta_local_y_expone_fecha_hoy_sin_precargar_fecha(
    escenario,
):
    usuario = escenario.usuarios["a"]
    usuario.cuenta_local.nombre_completo = "María Laura Gómez"
    usuario.cuenta_local.save(update_fields=["nombre_completo"])

    resp = _cliente(usuario).get(reverse("facturacion:presentar"))

    assert resp.status_code == 200
    assert resp.context["form"].initial["nombre_solicitante"] == "María Laura Gómez"
    assert resp.context["form"]["nombre_solicitante"].value() == "María Laura Gómez"
    assert resp.context["form"]["fecha_operacion_declarada"].value() in (None, "")
    hoy = timezone.localdate().isoformat()
    assert resp.context["fecha_hoy_local"] == hoy
    html = resp.content.decode("utf-8")
    assert f'data-fecha-hoy="{hoy}"' in html
    assert 'value="María Laura Gómez"' in html
    assert 'id="id_fecha_operacion_declarada"' in html
    assert f'name="fecha_operacion_declarada" value="{hoy}"' not in html


def test_get_nueva_respaldo_nombre_get_full_name_y_username(escenario):
    usuario = escenario.usuarios["a"]
    usuario.cuenta_local.nombre_completo = "   "
    usuario.cuenta_local.save(update_fields=["nombre_completo"])
    usuario.first_name = "Carlos"
    usuario.last_name = "Méndez"
    usuario.save(update_fields=["first_name", "last_name"])

    resp_full = _cliente(usuario).get(reverse("facturacion:presentar"))
    assert resp_full.status_code == 200
    assert resp_full.context["form"]["nombre_solicitante"].value() == "Carlos Méndez"

    usuario.first_name = ""
    usuario.last_name = ""
    usuario.save(update_fields=["first_name", "last_name"])

    resp_user = _cliente(usuario).get(reverse("facturacion:presentar"))
    assert resp_user.status_code == 200
    assert resp_user.context["form"]["nombre_solicitante"].value() == usuario.get_username()


def test_get_nueva_resuelve_usuario_por_actor_subject_id_si_request_user_difiere(
    escenario, monkeypatch
):
    usuario_a = escenario.usuarios["a"]
    usuario_a.cuenta_local.nombre_completo = "Titular Por Cabecera"
    usuario_a.cuenta_local.save(update_fields=["nombre_completo"])

    monkeypatch.setattr("facturacion.views.resolve_actor", lambda _req: escenario.actores["a"])
    resp = _cliente(escenario.usuarios["b"]).get(reverse("facturacion:presentar"))

    assert resp.status_code == 200
    assert resp.context["form"]["nombre_solicitante"].value() == "Titular Por Cabecera"


def test_post_nueva_permite_editar_nombre_sin_cambiar_titularidad_ni_crear_cobros(
    escenario, datos
):
    usuario = escenario.usuarios["a"]
    usuario.cuenta_local.nombre_completo = "Nombre De Cuenta"
    usuario.cuenta_local.save(update_fields=["nombre_completo"])

    client = _cliente(usuario)
    resp_get = client.get(reverse("facturacion:presentar"))
    token = resp_get.context["token"]

    payload = {
        **datos,
        "presento_comprobante_pago": "False",
        "nombre_solicitante": "Nombre Editado Para Factura",
        "token_presentacion": token,
    }
    resp_post = client.post(reverse("facturacion:presentar"), data=payload)

    assert resp_post.status_code == 302
    solicitud = SolicitudFacturacion.objects.get()
    assert solicitud.nombre_solicitante == "Nombre Editado Para Factura"
    assert solicitud.tramite_base.solicitante_actor_id == str(usuario.pk)
    assert solicitud.correo_solicitante == usuario.email
    assert solicitud.fecha_operacion_declarada is None
    assert CobroExterno.todos.count() == 0


def test_post_nueva_con_errores_conserva_nombre_editado_o_vacio_y_fecha_vacia(escenario, datos):
    usuario = escenario.usuarios["a"]
    usuario.cuenta_local.nombre_completo = "Nombre De Cuenta"
    usuario.cuenta_local.save(update_fields=["nombre_completo"])

    client = _cliente(usuario)
    token = emitir_token(escenario.actores["a"])

    # Caso 1: nombre editado + pago declarado sin fecha -> conserva nombre editado y fecha vacía.
    resp_edit = client.post(
        reverse("facturacion:presentar"),
        data={
            **datos,
            "presento_comprobante_pago": "True",
            "nombre_solicitante": "Otro Nombre Enviado",
            "fecha_operacion_declarada": "",
            "numero_operacion_declarado": "OP-100",
            "token_presentacion": token,
        },
    )
    assert resp_edit.status_code == 400
    assert resp_edit.context["form"]["nombre_solicitante"].value() == "Otro Nombre Enviado"
    assert resp_edit.context["form"]["fecha_operacion_declarada"].value() in (None, "")
    assert "fecha_operacion_declarada" in resp_edit.context["form"].errors
    assert 'data-tiene-errores="1"' in resp_edit.content.decode("utf-8")

    # Caso 2: nombre vaciado intencionalmente -> conserva vacío y muestra error.
    resp_vacio = client.post(
        reverse("facturacion:presentar"),
        data={
            **datos,
            "presento_comprobante_pago": "False",
            "nombre_solicitante": "",
            "token_presentacion": token,
        },
    )
    assert resp_vacio.status_code == 400
    assert resp_vacio.context["form"]["nombre_solicitante"].value() == ""
    assert "nombre_solicitante" in resp_vacio.context["form"].errors


def test_corregir_conserva_nombre_y_fecha_observada_sin_pisar_con_cuenta_ni_hoy(escenario, datos):
    usuario = escenario.usuarios["a"]
    usuario.cuenta_local.nombre_completo = "Nombre Nuevo De Cuenta"
    usuario.cuenta_local.save(update_fields=["nombre_completo"])

    solicitud = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos={
            **datos,
            "presento_comprobante_pago": True,
            "modalidad_cobro": "BNA_COMUN",
            "nombre_solicitante": "Nombre Original De Solicitud",
            "fecha_operacion_declarada": "2026-10-15",
            "numero_operacion_declarado": "OP-999",
            "importe_operacion_declarado": "100.25",
        },
        token_presentacion=emitir_token(escenario.actores["a"]),
        archivo_comprobante=_pdf(),
    )
    observar_solicitud_facturacion(
        actor=escenario.actores["o"],
        numero_publico=solicitud.pk,
        motivo="Revisar detalle",
        version_esperada=solicitud.version_concurrencia,
    )
    solicitud.refresh_from_db()

    client = _cliente(usuario)
    url = reverse("facturacion:corregir", kwargs={"numero": solicitud.pk})

    resp_get = client.get(url)
    assert resp_get.status_code == 200
    assert resp_get.context["form"]["nombre_solicitante"].value() == "Nombre Original De Solicitud"
    assert resp_get.context["form"]["fecha_operacion_declarada"].value() == date(2026, 10, 15)
    assert resp_get.context["fecha_hoy_local"] == timezone.localdate().isoformat()

    resp_post = client.post(
        url,
        data={
            **datos,
            "presento_comprobante_pago": "True",
            "modalidad_cobro": "BNA_COMUN",
            "nombre_solicitante": "Nombre Corregido Por Usuario",
            "fecha_operacion_declarada": "2026-10-18",
            "numero_operacion_declarado": "",
            "importe_operacion_declarado": "100,25",
            "version_esperada": str(solicitud.version_concurrencia),
        },
    )
    assert resp_post.status_code == 400
    assert resp_post.context["form"]["nombre_solicitante"].value() == "Nombre Corregido Por Usuario"
    assert resp_post.context["form"]["fecha_operacion_declarada"].value() == "2026-10-18"
    assert "numero_operacion_declarado" in resp_post.context["form"].errors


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


def test_browser_precarga_nombre_fecha_js_teclado_viewports_y_sin_js(escenario, live_server):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    usuario = escenario.usuarios["a"]
    usuario.cuenta_local.nombre_completo = "Sofía Fernández"
    usuario.cuenta_local.save(update_fields=["nombre_completo"])

    client = _cliente(usuario)
    session_cookie = client.cookies["sessionid"].value
    host = live_server.url.split("://")[1].split(":")[0]
    url_nueva = f"{live_server.url}{reverse('facturacion:presentar')}"
    hoy = timezone.localdate().isoformat()

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1. Escritorio 1280x800 con JS: precarga, fecha, conservación, teclado y error.
            ctx_desktop = browser.new_context(viewport={"width": 1280, "height": 800})
            ctx_desktop.add_cookies(
                [{"name": "sessionid", "value": session_cookie, "domain": host, "path": "/"}]
            )
            page = ctx_desktop.new_page()
            page.goto(url_nueva, wait_until="networkidle")

            # Sin overflow horizontal en 1280x800
            assert page.evaluate(
                "document.documentElement.scrollWidth <= window.innerWidth"
            )

            # Nombre precargado y editable
            campo_nombre = page.locator("#id_nombre_solicitante")
            assert campo_nombre.input_value() == "Sofía Fernández"
            campo_nombre.focus()
            assert page.evaluate("document.activeElement.id") == "id_nombre_solicitante"

            # Al inicio no se declaró pago: fecha oculta/deshabilitada y vacía
            campo_fecha = page.locator("#id_fecha_operacion_declarada")
            assert campo_fecha.is_disabled()
            assert campo_fecha.input_value() == ""

            # Cambiar selector por teclado/select a Sí -> sugiere fecha local de hoy
            selector_pago = page.locator("#id_presento_comprobante_pago")
            selector_pago.focus()
            assert page.evaluate("document.activeElement.id") == "id_presento_comprobante_pago"
            selector_pago.select_option("True")
            assert not campo_fecha.is_disabled()
            assert campo_fecha.input_value() == hoy

            # Editar fecha manualmente, pasar a No y volver a Sí -> conserva fecha manual
            campo_fecha.fill("2026-10-12")
            selector_pago.select_option("False")
            assert campo_fecha.is_disabled()
            selector_pago.select_option("True")
            assert campo_fecha.input_value() == "2026-10-12"

            # Error con fecha vacía: desactivar validación HTML5 para probar respuesta 400.
            campo_fecha.fill("")
            page.evaluate("document.querySelector('.fac-form').noValidate = true")
            page.locator(".fac-form button[type='submit']").click()
            page.wait_for_load_state("networkidle")
            assert page.locator(".fac-field-error#id_fecha_operacion_declarada_error").is_visible()
            assert page.locator("#id_fecha_operacion_declarada").input_value() == ""
            ctx_desktop.close()

            # 2. Móvil 390x844 con JS: sin overflow horizontal y precarga operativa
            ctx_mobile = browser.new_context(viewport={"width": 390, "height": 844})
            ctx_mobile.add_cookies(
                [{"name": "sessionid", "value": session_cookie, "domain": host, "path": "/"}]
            )
            page_m = ctx_mobile.new_page()
            page_m.goto(url_nueva, wait_until="networkidle")
            assert page_m.evaluate(
                "document.documentElement.scrollWidth <= window.innerWidth"
            )
            assert page_m.locator("#id_nombre_solicitante").input_value() == "Sofía Fernández"
            page_m.locator("#id_presento_comprobante_pago").select_option("True")
            assert page_m.locator("#id_fecha_operacion_declarada").input_value() == hoy
            ctx_mobile.close()

            # 3. Sin JS: nombre precargado en HTML, fecha vacía y no obligatoria al elegir No
            ctx_nojs = browser.new_context(
                viewport={"width": 1280, "height": 800}, java_script_enabled=False
            )
            ctx_nojs.add_cookies(
                [{"name": "sessionid", "value": session_cookie, "domain": host, "path": "/"}]
            )
            page_nojs = ctx_nojs.new_page()
            page_nojs.goto(url_nueva, wait_until="domcontentloaded")
            assert page_nojs.locator("#id_nombre_solicitante").input_value() == "Sofía Fernández"
            fecha_nojs = page_nojs.locator("#id_fecha_operacion_declarada")
            assert fecha_nojs.input_value() == ""
            assert fecha_nojs.get_attribute("required") is None
            ctx_nojs.close()
        finally:
            browser.close()
