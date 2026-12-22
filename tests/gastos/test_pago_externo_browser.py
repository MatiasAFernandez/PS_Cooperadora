"""Pruebas end-to-end en navegador aislado para los ajustes de UX de pago documentado #15."""

import os
from decimal import Decimal
from typing import Any

import pytest
from django.test.client import Client
from django.urls import reverse

from gastos.contracts import OpcionDocumental
from gastos.models import EstadoSolicitud, PagoExterno
from tests.soporte_pagos import jpg_comprobante, pdf_comprobante, pdf_constancia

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

CAPS_PAGO_UI = (
    "gastos.consultar_todas",
    "gastos.registrar_pago",
    "documentos.ver_metadatos",
    "documentos.consultar_metadatos",
    "documentos.incorporar",
)


@pytest.fixture
def actor_pago(actor_factory: Any, monkeypatch: Any) -> Any:
    user, actor = actor_factory(CAPS_PAGO_UI)
    monkeypatch.setattr("gastos.views_comunes.resolve_actor", lambda request: actor)
    return user, actor


@pytest.fixture
def opcion_pago() -> OpcionDocumental:
    return OpcionDocumental(
        referencia_documental="doc-opaco-1",
        tipo_documento="factura",
        etiqueta="Factura B 0001-00000123 (Vigente)",
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("ancho", [1280, 390])
def test_recorrido_1_detalle_y_alta_sin_respaldo(
    live_server: Any,
    ancho: int,
    solicitud_factory: Any,
    actor_pago: Any,
    settings: Any,
    fake_document_provider: Any,
    capacidad_registrar_pago: Any,
) -> None:
    """Recorrido 1: Detalle y alta sin opciones documentales vigentes."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[])
    user, actor = actor_pago
    solicitud = solicitud_factory(estado=EstadoSolicitud.ACEPTADA, solicitante=user)

    client = Client()
    client.force_login(user)
    session_cookie = client.cookies["sessionid"]

    host = live_server.url.split("://")[1].split(":")[0]

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        context = browser.new_context(viewport={"width": ancho, "height": 900})
        context.add_cookies([
            {
                "name": "sessionid",
                "value": session_cookie.value,
                "domain": host,
                "path": "/",
            }
        ])
        page = context.new_page()

        # 1. Visitar detalle
        page.goto(f"{live_server.url}{reverse('gastos:detalle', kwargs={'pk': solicitud.pk})}")
        page.wait_for_load_state("domcontentloaded")

        pago_section = page.locator("#pago-externo")
        assert pago_section.locator("text=Sin respaldo comercial elegible").is_visible()
        assert not pago_section.locator("a:has-text('Registrar pago externo')").is_visible()
        link_doc = pago_section.locator("a[data-abrir-respaldo]")
        assert link_doc.is_visible()
        link_doc.click()
        assert page.locator("#cargar-respaldo").get_attribute("open") is not None

        # Comprobar también el acceso directo al formulario sin respaldo.
        page.goto(f"{live_server.url}{reverse('gastos:pagar', kwargs={'pk': solicitud.pk})}")

        # Verificar resumen lateral con fila Respaldo comercial y chip ámbar Falta cargar
        sum_respaldo = page.locator("#rp-sum-respaldo")
        assert sum_respaldo.is_visible()
        assert "Falta cargar" in sum_respaldo.inner_text()

        # Verificar select vacío y label ocultos
        assert not page.locator("select[name='referencia_documental']").is_visible()
        assert not page.locator("label[for='id_referencia_documental']").is_visible()

        # Verificar aviso arriba del submit deshabilitado
        aviso_faltante = page.locator("#rp-aviso-respaldo-faltante")
        assert aviso_faltante.is_visible()
        assert "Se necesita un respaldo comercial vigente" in aviso_faltante.inner_text()

        # Botón submit deshabilitado
        submit_btn = page.locator("button[type='submit']:has-text('Registrar pago externo')")
        assert submit_btn.is_disabled()

        # CTA unificado a documentos con estilo azul
        cta_doc = page.locator(
            ".rp-section:has-text('Respaldo comercial') "
            "a:has-text('Cargar o reemplazar respaldo comercial')"
        )
        assert cta_doc.is_visible()
        assert "btn" in (cta_doc.get_attribute("class") or "")

        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("ancho", [1280, 390])
def test_recorrido_2_alta_interactiva_novalidate_y_correcciones(
    live_server: Any,
    ancho: int,
    solicitud_factory: Any,
    actor_pago: Any,
    settings: Any,
    fake_document_provider: Any,
    opcion_pago: OpcionDocumental,
    capacidad_registrar_pago: Any,
    tmp_path: Any,
) -> None:
    """Recorrido 2: Alta interactiva con novalidate, errores en tarjeta, foco y corrección."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[opcion_pago])
    user, actor = actor_pago
    solicitud = solicitud_factory(estado=EstadoSolicitud.ACEPTADA, solicitante=user)

    client = Client()
    client.force_login(user)
    session_cookie = client.cookies["sessionid"]

    host = live_server.url.split("://")[1].split(":")[0]

    # Archivo PDF temporal sintético
    pdf_path = tmp_path / "comprobante_bancario.pdf"
    pdf_path.write_bytes(pdf_comprobante().read())

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        context = browser.new_context(viewport={"width": ancho, "height": 900})
        context.add_cookies([
            {
                "name": "sessionid",
                "value": session_cookie.value,
                "domain": host,
                "path": "/",
            }
        ])
        page = context.new_page()

        page.goto(f"{live_server.url}{reverse('gastos:pagar', kwargs={'pk': solicitud.pk})}")
        page.wait_for_load_state("domcontentloaded")

        # 1. Verificar select visible y resumen lateral reflejando la opción
        select_doc = page.locator("select[name='referencia_documental']")
        assert select_doc.is_visible()
        sum_respaldo = page.locator("#rp-sum-respaldo")
        assert sum_respaldo.is_visible()
        assert opcion_pago.etiqueta in sum_respaldo.inner_text()

        # Fecha precargada automáticamente con la fecha actual
        assert page.locator("#id_fecha_pago").input_value() != ""

        # 2. Submit inválido: sin comprobante bancario
        submit_btn = page.locator("button[type='submit']:has-text('Registrar pago externo')")
        submit_btn.click()

        # Verificar error visible en tarjeta vía setEstadoDocumento
        banco_status = page.locator("#rp-banco-status")
        assert banco_status.is_visible()
        assert "rp-error" in (banco_status.get_attribute("class") or "")
        assert "Seleccioná el comprobante bancario" in banco_status.inner_text()

        # Verificar aviso junto al botón submit
        submit_notice = page.locator("#rp-submit-error-notice")
        assert submit_notice.is_visible()
        assert "Seleccioná el comprobante bancario" in submit_notice.inner_text()

        # Verificar que el foco está en el botón/label accesible, no en el input oculto
        focused_tag = page.evaluate(
            "() => document.activeElement ? document.activeElement.tagName.toLowerCase() : ''"
        )
        focused_id = page.evaluate(
            "() => document.activeElement ? document.activeElement.id : ''"
        )
        assert focused_tag in ("label", "button")
        assert focused_id == "rp-banco-label"

        # 3. Corregir archivo bancario sin otro submit
        file_input = page.locator("#id_comprobante_bancario")
        file_input.set_input_files(str(pdf_path))
        page.wait_for_timeout(300)

        # El estado de error de la tarjeta debe haberse limpiado
        assert not banco_status.is_visible()

        # El aviso junto al botón submit debe haberse ocultado sin otro submit
        assert not submit_notice.is_visible()

        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("ancho", "alto"), [(1280, 800), (390, 844)])
def test_recorrido_3_atp_opcional_con_js_escritorio_movil_y_teclado(
    live_server: Any,
    ancho: int,
    alto: int,
    solicitud_factory: Any,
    actor_pago: Any,
    settings: Any,
    fake_document_provider: Any,
    opcion_pago: OpcionDocumental,
    capacidad_registrar_pago: Any,
    tmp_path: Any,
) -> None:
    """#246: con JS en 1280x800 y 390x844, teclado, sin PDF con referencia, con PDF y ret=0."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[opcion_pago])
    user, _ = actor_pago
    sol_sin_pdf = solicitud_factory(
        estado=EstadoSolicitud.ACEPTADA, solicitante=user, monto="150000.00"
    )
    sol_con_pdf = solicitud_factory(
        estado=EstadoSolicitud.ACEPTADA, solicitante=user, monto="150000.00"
    )
    sol_ret_cero = solicitud_factory(
        estado=EstadoSolicitud.ACEPTADA, solicitante=user, monto="150000.00"
    )

    client = Client()
    client.force_login(user)
    session_cookie = client.cookies["sessionid"]
    host = live_server.url.split("://")[1].split(":")[0]

    banco_pdf = tmp_path / "banco_246.pdf"
    banco_pdf.write_bytes(pdf_comprobante().read())
    atp_pdf = tmp_path / "atp_246.pdf"
    atp_pdf.write_bytes(pdf_constancia().read())
    atp_jpg = tmp_path / "atp_invalido.jpg"
    atp_jpg.write_bytes(jpg_comprobante().read())

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        context = browser.new_context(viewport={"width": ancho, "height": alto})
        context.add_cookies(
            [
                {
                    "name": "sessionid",
                    "value": session_cookie.value,
                    "domain": host,
                    "path": "/",
                }
            ]
        )
        page = context.new_page()

        # 1. Retención > 0 sin PDF pero con referencia ATP (D4-A) + teclado + cero overflow
        page.goto(f"{live_server.url}{reverse('gastos:pagar', kwargs={'pk': sol_sin_pdf.pk})}")
        page.wait_for_load_state("domcontentloaded")

        overflow = page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert overflow <= 0
        assert page.locator('input[name="atp_decision"]').count() == 0
        assert page.locator('[role="radiogroup"]').count() == 0
        assert page.locator("a.btn:has-text('Cancelar')").is_visible()

        atp_card = page.locator("#rp-atp-card")
        assert not atp_card.is_visible()
        assert page.locator("#id_referencia_atp").is_disabled()
        assert page.locator("#id_constancia_atp").is_disabled()
        assert page.locator("#rp-sum-atp").inner_text().strip() == "No aplica"

        # Recorrido por teclado: enfocar retención, ingresar 5250 y tabular
        ret_input = page.locator("#id_monto_retencion_atp")
        ret_input.focus()
        page.keyboard.press("Control+A")
        page.keyboard.type("5250")
        page.keyboard.press("Tab")

        assert atp_card.is_visible()
        assert not page.locator("#id_referencia_atp").is_disabled()
        assert not page.locator("#id_constancia_atp").is_disabled()
        assert page.locator("#rp-atp-pending").is_visible()
        assert "Pendiente de aporte" in page.locator("#rp-sum-atp").inner_text()

        page.locator("#id_referencia_atp").fill("CERT-246-BROWSER")
        page.locator("#id_comprobante_bancario").set_input_files(str(banco_pdf))
        page.wait_for_timeout(200)

        page.locator("button[type='submit']:has-text('Registrar pago externo')").click()
        page.wait_for_url(f"**{reverse('gastos:detalle', kwargs={'pk': sol_sin_pdf.pk})}**")

        # 2. En escritorio: archivo ATP inválido bloquea, PDF válido muestra "Seleccionada" y guarda
        if ancho == 1280:
            page.goto(f"{live_server.url}{reverse('gastos:pagar', kwargs={'pk': sol_con_pdf.pk})}")
            page.wait_for_load_state("domcontentloaded")
            page.locator("#id_monto_retencion_atp").fill("5250")
            page.locator("#id_referencia_atp").fill("CERT-246-CON-PDF")
            page.locator("#id_comprobante_bancario").set_input_files(str(banco_pdf))
            page.locator("#id_constancia_atp").set_input_files(str(atp_jpg))
            page.wait_for_timeout(250)

            assert page.locator("#rp-atp-status").is_visible()
            assert "pdf" in page.locator("#rp-atp-status").inner_text().lower()
            page.locator("button[type='submit']:has-text('Registrar pago externo')").click()
            assert "/pagar/" in page.url
            assert page.locator("#rp-submit-error-notice").is_visible()

            page.locator("#id_constancia_atp").set_input_files(str(atp_pdf))
            page.wait_for_timeout(250)
            assert "Seleccionada" in page.locator("#rp-sum-atp").inner_text()
            assert not page.locator("#rp-atp-pending").is_visible()

            page.locator("button[type='submit']:has-text('Registrar pago externo')").click()
            page.wait_for_url(f"**{reverse('gastos:detalle', kwargs={'pk': sol_con_pdf.pk})}**")

            # 3. Retención > 0 -> carga referencia -> vuelve a 0: oculta/deshabilita y no envía ref
            page.goto(f"{live_server.url}{reverse('gastos:pagar', kwargs={'pk': sol_ret_cero.pk})}")
            page.wait_for_load_state("domcontentloaded")
            page.locator("#id_monto_retencion_atp").fill("5250")
            page.locator("#id_referencia_atp").fill("CERT-RESIDUAL")
            page.locator("#id_monto_retencion_atp").fill("0")
            assert not page.locator("#rp-atp-card").is_visible()
            assert page.locator("#id_referencia_atp").is_disabled()
            assert page.locator("#rp-sum-atp").inner_text().strip() == "No aplica"

            page.locator("#id_comprobante_bancario").set_input_files(str(banco_pdf))
            page.wait_for_timeout(200)
            page.locator("button[type='submit']:has-text('Registrar pago externo')").click()
            page.wait_for_url(f"**{reverse('gastos:detalle', kwargs={'pk': sol_ret_cero.pk})}**")

        browser.close()

    pago_sin_pdf = PagoExterno.objects.get(solicitud=sol_sin_pdf)
    assert pago_sin_pdf.monto_retencion_atp == Decimal("5250.00")
    assert pago_sin_pdf.referencia_atp == "CERT-246-BROWSER"
    assert pago_sin_pdf.constancia_atp is None
    assert pago_sin_pdf.constancia_atp_pendiente is True

    if ancho == 1280:
        pago_con_pdf = PagoExterno.objects.get(solicitud=sol_con_pdf)
        assert pago_con_pdf.constancia_atp is not None
        assert pago_con_pdf.constancia_atp_pendiente is False
        assert pago_con_pdf.referencia_atp == "CERT-246-CON-PDF"

        pago_cero = PagoExterno.objects.get(solicitud=sol_ret_cero)
        assert pago_cero.monto_retencion_atp == Decimal("0.00")
        assert pago_cero.referencia_atp == ""
        assert pago_cero.constancia_atp is None


@pytest.mark.django_db(transaction=True)
def test_recorrido_4_atp_opcional_sin_js(
    live_server: Any,
    solicitud_factory: Any,
    actor_pago: Any,
    settings: Any,
    fake_document_provider: Any,
    opcion_pago: OpcionDocumental,
    capacidad_registrar_pago: Any,
    tmp_path: Any,
) -> None:
    """#246 sin JS: #rp-atp-card accesible, guarda con retención > 0 sin PDF y con retención 0."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[opcion_pago])
    user, _ = actor_pago
    sol_con_ret = solicitud_factory(
        estado=EstadoSolicitud.ACEPTADA, solicitante=user, monto="150000.00"
    )
    sol_sin_ret = solicitud_factory(
        estado=EstadoSolicitud.ACEPTADA, solicitante=user, monto="150000.00"
    )

    client = Client()
    client.force_login(user)
    session_cookie = client.cookies["sessionid"]
    host = live_server.url.split("://")[1].split(":")[0]

    banco_pdf = tmp_path / "banco_nojs.pdf"
    banco_pdf.write_bytes(pdf_comprobante().read())

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            java_script_enabled=False,
        )
        context.add_cookies(
            [
                {
                    "name": "sessionid",
                    "value": session_cookie.value,
                    "domain": host,
                    "path": "/",
                }
            ]
        )
        page = context.new_page()

        # 1. Sin JS con retención > 0 sin PDF y con referencia ATP
        page.goto(f"{live_server.url}{reverse('gastos:pagar', kwargs={'pk': sol_con_ret.pk})}")
        assert page.locator("#rp-atp-card").is_visible()
        assert page.locator("#id_referencia_atp").is_visible()
        assert page.locator("#id_constancia_atp").is_visible()
        assert page.locator('input[name="atp_decision"]').count() == 0

        page.locator("#id_monto_retencion_atp").fill("5.250,00")
        page.locator("#id_referencia_atp").fill("CERT-246-NOJS")
        page.locator("#id_comprobante_bancario").set_input_files(str(banco_pdf))
        page.locator("button[type='submit']:has-text('Registrar pago externo')").click()
        page.wait_for_url(f"**{reverse('gastos:detalle', kwargs={'pk': sol_con_ret.pk})}**")

        # 2. Sin JS con retención == 0 (sin constancia ni referencia)
        page.goto(f"{live_server.url}{reverse('gastos:pagar', kwargs={'pk': sol_sin_ret.pk})}")
        page.locator("#id_comprobante_bancario").set_input_files(str(banco_pdf))
        page.locator("button[type='submit']:has-text('Registrar pago externo')").click()
        page.wait_for_url(f"**{reverse('gastos:detalle', kwargs={'pk': sol_sin_ret.pk})}**")

        browser.close()

    pago_ret = PagoExterno.objects.get(solicitud=sol_con_ret)
    assert pago_ret.monto_retencion_atp == Decimal("5250.00")
    assert pago_ret.referencia_atp == "CERT-246-NOJS"
    assert pago_ret.constancia_atp is None
    assert pago_ret.constancia_atp_pendiente is True

    pago_cero = PagoExterno.objects.get(solicitud=sol_sin_ret)
    assert pago_cero.monto_retencion_atp == Decimal("0.00")
    assert pago_cero.referencia_atp == ""
    assert pago_cero.constancia_atp is None
