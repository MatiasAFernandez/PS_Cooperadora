"""Pruebas E2E en Chromium real (Playwright) para Bloque 1C: UX-12, UX-13 y UX-19."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test.client import Client
from django.urls import reverse

from documentos.models import Documento, RevisionDocumento
from documentos.revision import revisar
from documentos.services import incorporar
from gastos.models import (
    CentroCosto,
    EstadoSolicitud,
    PagoExterno,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gestion.models import ConfiguracionFormulario
from identidad.services import Actor
from tests.soporte_gastos import crear_gasto_sintetico

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

PDF_MINIMO = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<<>>\n%%EOF\n"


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


def _grupos(usuario: Any, *nombres: str) -> None:
    for nombre in nombres:
        usuario.groups.add(Group.objects.get_or_create(name=nombre)[0])


@pytest.mark.django_db(transaction=True)
def test_e2e_ux12_selector_comprobante_en_presentar_detalle_y_documentos(
    live_server: Any,
    create_actor: Any,
    tmp_path: Path,
    settings: Any,
) -> None:
    """Verifica selector compartido, visor modal, filtro de reemplazo, cancelar y móvil 390px."""
    settings.DOCUMENTOS_STORAGE_ROOT = str(tmp_path / "storage")
    pdf_local = tmp_path / "respaldo-sintetico-1c.pdf"
    pdf_local.write_bytes(PDF_MINIMO)

    usuario, _ = create_actor(
        "op_e2e_1c",
        ["gastos.presentar"],
    )
    _grupos(
        usuario,
        "documentos_aporte",
        "documentos_metadatos",
        "documentos_descarga",
    )

    gasto = crear_gasto_sintetico(
        solicitante=usuario,
        concepto="Compra E2E Bloque 1C",
        monto_estimado=Decimal("45000.00"),
        estado=EstadoSolicitud.PRESENTADA,
    )
    actor_sol = Actor(
        subject_id=usuario.pk,
        capabilities=frozenset(
            {
                "gastos.consultar_propias",
                "documentos.incorporar",
                "documentos.consultar_metadatos",
            }
        ),
    )
    factura_v1 = incorporar(
        actor=actor_sol,
        referencia=f"gastos:{gasto.pk}",
        archivo=SimpleUploadedFile("factura-v1.pdf", PDF_MINIMO, "application/pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    revisor_user, _ = create_actor("rev_e2e_1c", ["gastos.consultar_todas"])
    actor_rev = Actor(
        subject_id=revisor_user.pk,
        capabilities=frozenset(
            {
                "gastos.consultar_todas",
                "documentos.consultar_metadatos",
                "documentos.revisar",
            }
        ),
    )
    revisar(
        actor=actor_rev,
        documento_id=factura_v1.pk,
        resultado=RevisionDocumento.Resultado.OBSERVADO,
        motivo="Subir comprobante legible",
        revision_esperada=0,
    )

    url_presentar = f"{live_server.url}{reverse('gastos:presentar')}"
    url_detalle = f"{live_server.url}{reverse('gastos:detalle', kwargs={'pk': gasto.pk})}"
    url_documentos = f"{live_server.url}{reverse('gastos:documentos', kwargs={'pk': gasto.pk})}"
    session_id = _obtener_cookie_sesion(usuario)

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            ctx = _crear_contexto_autenticado(
                browser, live_server, session_id, width=1280, height=800
            )
            page = ctx.new_page()
            pageerrors: list[Any] = []
            page.on("pageerror", lambda err: pageerrors.append(err))

            # 1. /gastos/presentar/
            page.goto(url_presentar)
            page.wait_for_load_state("domcontentloaded")
            assert page.locator(".sd-dropzone").count() == 0
            assert page.locator(".file-drop").count() == 0
            assert page.locator("#ns-respaldo-selector[data-selector-comprobante]").count() == 1

            page.locator("#ns-respaldo-details > summary").click()
            page.locator('#ns-respaldo-selector input[type="file"]').set_input_files(str(pdf_local))

            card_ns = page.locator("#ns-respaldo-file")
            card_ns.wait_for(state="visible")
            assert "respaldo-sintetico-1c.pdf" in card_ns.inner_text()
            assert "Listo para guardar" in card_ns.inner_text()

            # Abrir vista previa local en <dialog> y cerrar con Escape
            page.locator("#ns-respaldo-ver").click()
            visor = page.locator("#visor-documento-dialogo")
            assert visor.is_visible()
            assert "respaldo-sintetico-1c.pdf" in visor.inner_text()
            page.keyboard.press("Escape")
            assert not visor.is_visible()

            # Cambiar modalidad limpia el archivo y anuncia reselección vía solicitud_respaldo.js
            page.locator("#id_tipo_flujo").select_option(TipoFlujoGasto.REINTEGRO)
            assert card_ns.is_hidden()
            status_ns = page.locator("#ns-respaldo-status")
            status_ns.wait_for(state="visible")
            assert "Cambiaste la modalidad" in status_ns.inner_text()

            # Volver a cambiar modalidad sin archivo seleccionado limpia el aviso previo
            page.locator("#id_tipo_flujo").select_option(TipoFlujoGasto.COMPRA_DIRECTA)
            assert status_ns.is_hidden()
            assert status_ns.inner_text().strip() == ""

            # 2. /gastos/<id>/
            page.goto(url_detalle)
            page.wait_for_load_state("domcontentloaded")
            assert page.locator(".sd-dropzone").count() == 0
            assert page.locator(".file-drop").count() == 0
            assert page.locator("#sd-respaldo-selector[data-selector-comprobante]").count() == 1
            assert page.locator("#visor-documento-dialogo").count() == 1

            page.locator("#cargar-respaldo > summary").click()
            assert page.locator("#cargar-respaldo").get_attribute("open") is not None

            # Filtro de reemplazo: muestra reemplaza_id con FACTURA_PROVEEDOR y lo oculta con otro
            page.locator("#cargar-respaldo select[name='tipo']").select_option(
                Documento.Tipo.FACTURA_PROVEEDOR
            )
            grupo_reemplazo = page.locator("#cargar-respaldo [data-aporte-reemplazo]")
            assert grupo_reemplazo.is_visible()
            page.locator("#cargar-respaldo select[name='tipo']").select_option(
                Documento.Tipo.PRESUPUESTO_PROFORMA
            )
            assert grupo_reemplazo.is_hidden()

            # Seleccionar PDF sintético -> tarjeta + visor modal + Quitar
            page.locator('#sd-respaldo-selector input[type="file"]').set_input_files(str(pdf_local))
            card_sd = page.locator("#sd-respaldo-file")
            card_sd.wait_for(state="visible")
            assert "respaldo-sintetico-1c.pdf" in card_sd.inner_text()
            page.locator("#sd-respaldo-ver").click()
            assert page.locator("#visor-documento-dialogo").is_visible()
            page.keyboard.press("Escape")
            assert not page.locator("#visor-documento-dialogo").is_visible()
            page.locator("#sd-respaldo-quitar").click()
            assert card_sd.is_hidden()

            # Botón Cancelar inline ([data-aporte-cancelar]) pliega el details y devuelve el foco
            page.locator("#cargar-respaldo [data-aporte-cancelar]").click()
            assert page.locator("#cargar-respaldo").get_attribute("open") is None
            assert page.locator("#cargar-respaldo > summary").evaluate(
                "el => el === document.activeElement"
            )

            # 3. /gastos/<id>/documentos/ consolida al detalle con #cargar-respaldo abierto
            page.goto(url_documentos)
            page.wait_for_load_state("domcontentloaded")
            assert f"/gastos/{gasto.pk}/?abrir=respaldo#cargar-respaldo" in page.url
            assert page.locator("#cargar-respaldo").get_attribute("open") is not None
            page.wait_for_function(
                "document.activeElement === document.querySelector('#cargar-respaldo > summary')"
            )
            assert page.locator(".sd-dropzone").count() == 0
            assert page.locator(".file-drop").count() == 0
            assert page.locator("#sd-respaldo-selector[data-selector-comprobante]").count() == 1
            assert page.locator("#visor-documento-dialogo").count() == 1

            page.locator('#sd-respaldo-selector input[type="file"]').set_input_files(str(pdf_local))
            page.locator("#sd-respaldo-file").wait_for(state="visible")
            page.locator("#sd-respaldo-ver").click()
            assert page.locator("#visor-documento-dialogo").is_visible()
            page.keyboard.press("Escape")
            assert pageerrors == []
            ctx.close()

            # 4. Móvil 390×844 sin desborde horizontal
            ctx_mob = _crear_contexto_autenticado(
                browser, live_server, session_id, width=390, height=844
            )
            page_mob = ctx_mob.new_page()
            mob_errors: list[Any] = []
            page_mob.on("pageerror", lambda err: mob_errors.append(err))
            for url in (url_presentar, url_detalle, url_documentos):
                page_mob.goto(url)
                page_mob.wait_for_load_state("domcontentloaded")
                overflow = page_mob.evaluate(
                    "() => document.documentElement.scrollWidth > window.innerWidth"
                )
                assert overflow is False, url
            assert mob_errors == []
            ctx_mob.close()
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
def test_e2e_ux12_ux13_ux19_sin_javascript_y_reportes_visuales(
    live_server: Any,
    create_actor: Any,
    tmp_path: Path,
    settings: Any,
) -> None:
    """Verifica fallback sin JS en cargas/reporte y estilos de UX-13 y UX-19 en Chromium real."""
    settings.DOCUMENTOS_STORAGE_ROOT = str(tmp_path / "storage_nojs")
    pdf_local = tmp_path / "respaldo-nojs-1c.pdf"
    pdf_local.write_bytes(PDF_MINIMO)

    usuario, _ = create_actor(
        "dir_nojs_1c",
        ["gastos.presentar"],
    )
    _grupos(usuario, "gastos_lectura", "documentos_aporte")

    cc = CentroCosto.objects.create(codigo="lab-e2e-1c", nombre="Lab E2E 1C")
    gasto = crear_gasto_sintetico(
        solicitante=usuario,
        concepto="Compra reporte visual 1C",
        monto_estimado=Decimal("80000.00"),
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=cc,
    )
    SolicitudGasto.objects.filter(pk=gasto.pk).update(
        fecha_creacion=datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    )
    PagoExterno.objects.create(
        solicitud=gasto,
        importe=Decimal("80000.00"),
        monto_bruto=Decimal("80000.00"),
        monto_retencion_atp=Decimal("0.00"),
        moneda="ARS",
        fecha_pago=date(2026, 3, 15),
        referencia_externa="TRF-E2E-1C",
        referencia_documental="doc-e2e-1c",
        huella_idempotencia="huella-e2e-1c",
    )

    url_presentar = f"{live_server.url}{reverse('gastos:presentar')}"
    url_documentos = f"{live_server.url}{reverse('gastos:documentos', kwargs={'pk': gasto.pk})}"
    url_reporte = f"{live_server.url}{reverse('gastos:reporte_cuatrimestral')}?anio=2026"
    session_id = _obtener_cookie_sesion(usuario)

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1. Sin JS: input file nativo visible y subida real; Imprimir A4 oculto en reporte
            ctx_nojs = _crear_contexto_autenticado(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                java_script_enabled=False,
            )
            page_nojs = ctx_nojs.new_page()

            page_nojs.goto(url_presentar)
            page_nojs.locator("#ns-respaldo-details > summary").click()
            input_ns = page_nojs.locator('#ns-respaldo-selector input[type="file"]')
            assert input_ns.is_visible()
            assert page_nojs.locator("#ns-respaldo-label").is_hidden()

            page_nojs.goto(url_documentos)
            assert f"/gastos/{gasto.pk}/?abrir=respaldo#cargar-respaldo" in page_nojs.url
            assert page_nojs.locator("#cargar-respaldo").get_attribute("open") is not None
            page_nojs.locator("#cargar-respaldo [data-aporte-cancelar]").press("Enter")
            page_nojs.wait_for_url(lambda url: url.endswith("#cargar-respaldo-titulo"))
            assert page_nojs.locator("#cargar-respaldo").get_attribute("open") is None
            cabecera = page_nojs.locator("#cargar-respaldo > summary")
            assert cabecera.evaluate("el => el === document.activeElement")
            page_nojs.keyboard.press("Space")
            input_doc = page_nojs.locator('#sd-respaldo-selector input[type="file"]')
            assert input_doc.is_visible()
            assert page_nojs.locator("#sd-respaldo-label").is_hidden()
            page_nojs.locator("#cargar-respaldo select[name='tipo']").select_option(
                Documento.Tipo.FACTURA_PROVEEDOR
            )
            input_doc.set_input_files(str(pdf_local))
            page_nojs.locator(
                '#cargar-respaldo button[type="submit"]:has-text("Guardar documento")'
            ).click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert f"/gastos/{gasto.pk}/" in page_nojs.url

            resp_rep_nojs = page_nojs.goto(url_reporte)
            assert resp_rep_nojs is not None and resp_rep_nojs.status == 200
            assert page_nojs.locator(".rep-wrap .top-acts").is_hidden()
            ctx_nojs.close()

            # 2. Con JS en reporte: Imprimir A4 visible, PENDIENTES HOY neutro, hbar sans, móvil OK
            ctx_js = _crear_contexto_autenticado(
                browser, live_server, session_id, width=1280, height=800
            )
            page_js = ctx_js.new_page()
            pageerrors_js: list[Any] = []
            page_js.on("pageerror", lambda err: pageerrors_js.append(err))
            resp_rep_js = page_js.goto(url_reporte)
            assert resp_rep_js is not None and resp_rep_js.status == 200
            page_js.wait_for_load_state("domcontentloaded")

            assert page_js.locator(".rep-wrap .top-acts").is_visible()
            estilos = page_js.evaluate(
                """() => {
                    const card = document.getElementById('kpiPendCard');
                    const count = document.getElementById('kpiPendMain');
                    const hbar = document.querySelector('.hbar-label b');
                    const probeDanger = document.createElement('span');
                    probeDanger.style.color = 'var(--st-danger-fg)';
                    const probeInk = document.createElement('span');
                    probeInk.style.color = 'var(--ink-strong)';
                    document.body.append(probeDanger, probeInk);
                    const dangerColor = getComputedStyle(probeDanger).color;
                    const inkColor = getComputedStyle(probeInk).color;
                    probeDanger.remove();
                    probeInk.remove();
                    return {
                        cardClasses: card ? card.className : '',
                        countColor: count ? getComputedStyle(count).color : '',
                        dangerColor,
                        inkColor,
                        hbarFont: hbar ? getComputedStyle(hbar).fontFamily : '',
                    };
                }"""
            )
            assert "alert-card" not in estilos["cardClasses"]
            assert "is-err" not in estilos["cardClasses"]
            assert estilos["countColor"] == estilos["inkColor"]
            assert estilos["countColor"] != estilos["dangerColor"]
            assert "mono" not in estilos["hbarFont"].lower()
            assert pageerrors_js == []
            ctx_js.close()

            ctx_mob = _crear_contexto_autenticado(
                browser, live_server, session_id, width=390, height=844
            )
            page_mob = ctx_mob.new_page()
            mob_errors: list[Any] = []
            page_mob.on("pageerror", lambda err: mob_errors.append(err))
            page_mob.goto(url_reporte)
            page_mob.wait_for_load_state("domcontentloaded")
            assert (
                page_mob.evaluate(
                    "() => document.documentElement.scrollWidth > window.innerWidth"
                )
                is False
            )
            assert mob_errors == []
            ctx_mob.close()
        finally:
            browser.close()

    assert Documento.objects.filter(
        solicitud_gasto=gasto, nombre_original="respaldo-nojs-1c.pdf"
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_e2e_ux12_presentar_con_campo_documento_dinamico_sin_doble_dropzone(
    live_server: Any,
    create_actor: Any,
) -> None:
    """Un campo documento dinámico recibe .file-drop sin duplicar #ns-respaldo-selector."""
    ConfiguracionFormulario.objects.update_or_create(
        circuito="GASTO",
        defaults={
            "revision": 1,
            "campos": [
                {
                    "clave": "anexo_tecnico",
                    "etiqueta": "Anexo técnico sintético",
                    "ayuda": "Documentación complementaria.",
                    "requerido": False,
                    "activo": True,
                    "tipo": "documento",
                    "opciones": [],
                    "orden": 0,
                }
            ],
        },
    )
    usuario, _ = create_actor("sol_dinamico_1c", ["gastos.presentar"])
    _grupos(usuario, "documentos_aporte")
    url_presentar = f"{live_server.url}{reverse('gastos:presentar')}"
    session_id = _obtener_cookie_sesion(usuario)

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            ctx = _crear_contexto_autenticado(
                browser, live_server, session_id, width=1280, height=800
            )
            page = ctx.new_page()
            pageerrors: list[Any] = []
            page.on("pageerror", lambda err: pageerrors.append(err))

            resp = page.goto(url_presentar)
            assert resp is not None and resp.status == 200
            page.wait_for_load_state("domcontentloaded")

            assert page.locator(".gestion-extra-card .file-drop").count() == 1
            assert page.locator("#ns-respaldo-selector[data-selector-comprobante]").count() == 1
            assert page.locator("#ns-respaldo-selector .file-drop").count() == 0
            assert page.locator(".sd-dropzone").count() == 0
            assert pageerrors == []
            ctx.close()
        finally:
            browser.close()
