"""Pruebas de la Issue #311: pulido UX de bandeja y detalle de facturación."""

import os
from dataclasses import replace
from datetime import date
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from documentos.services import incorporar
from facturacion.atencion import acciones_inmediatas, solicitudes_atencion
from facturacion.cobros import registrar_cobro
from facturacion.comprobantes import registrar_comprobante
from facturacion.models import (
    EnvioComprobante,
    EstadoItemLoteXubio,
    ItemLoteExportacionXubio,
    LoteExportacionXubio,
    ModoLoteXubio,
    SolicitudFacturacion,
)
from facturacion.permissions import filtrar_solicitudes_visibles
from facturacion.seguimiento import actualizar_respaldo, diagnostico
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion

pytestmark = pytest.mark.django_db(transaction=True)

PDF_MINIMO = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
PDF_OTRO = b"%PDF-1.4\n1 0 obj<<>>endobj\n% otro respaldo\ntrailer<<>>\n%%EOF\n"


def _presentar(escenario, datos, *, con_comprobante=False, numero_op="OP-311-001"):
    payload = dict(datos)
    archivo = None
    if con_comprobante:
        payload.update(
            modalidad_cobro="NBCH",
            presento_comprobante_pago=True,
            fecha_operacion_declarada=timezone.localdate().isoformat(),
            numero_operacion_declarado=numero_op,
            importe_operacion_declarado="100.25",
        )
        archivo = SimpleUploadedFile(
            "respaldo-inicial.pdf", PDF_MINIMO, content_type="application/pdf"
        )
    return presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=payload,
        token_presentacion=emitir_token(escenario.actores["a"]),
        archivo_comprobante=archivo,
    )


def _registrar_factura(escenario, solicitud, *, con_pdf=True, numero="311"):
    archivo = (
        SimpleUploadedFile("factura-311.pdf", PDF_MINIMO, content_type="application/pdf")
        if con_pdf
        else None
    )
    return registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=solicitud.pk,
        archivo_pdf=archivo,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "A",
            "punto_venta": "1",
            "numero": numero,
            "fecha_emision": timezone.localdate().isoformat(),
            "importe": "100.25",
            "procedencia": "EXTERNO_XUBIO",
        },
    )


def _crear_lote_con_item(escenario, solicitud, *, estado, modo=ModoLoteXubio.EXCEL):
    lote = LoteExportacionXubio.objects.create(
        modo=modo,
        actor_id=escenario.usuarios["o"].pk,
    )
    return ItemLoteExportacionXubio.objects.create(
        lote=lote,
        solicitud=solicitud,
        numero_control=1,
        marca_conciliacion=f"[SOL-{solicitud.pk}]",
        nombre_cliente_canonico=solicitud.nombre_receptor,
        cuit_receptor=solicitud.cuit_receptor,
        condicion_iva_xubio="Responsable Inscripto",
        email_cliente=solicitud.email_envio_factura,
        producto_xubio="Análisis",
        importe_exportado=solicitud.importe_factura,
        detalle_exportado=solicitud.detalle_factura,
        estado=estado,
    )


def test_matriz_accion_bandeja_xubio_emision_y_lote_pendiente(escenario, datos, settings):
    solicitud = _presentar(escenario, datos)
    op = escenario.actores["o"]
    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])

    url_lista = reverse("facturacion:lista")
    url_emitir = reverse("facturacion:emitir_xubio", args=[solicitud.pk])
    url_vincular = reverse("facturacion:vincular_xubio", args=[solicitud.pk])
    url_manual = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])

    # 1) Ambos flags apagados -> Registrar factura externa
    settings.XUBIO_ENABLED = False
    settings.XUBIO_EMISION_ENABLED = False
    acciones = acciones_inmediatas(op, solicitud)
    assert acciones[0].texto == "Registrar factura externa"
    assert acciones[0].url == url_manual

    # 2) Sólo XUBIO_ENABLED=True -> Vincular desde Xubio
    settings.XUBIO_ENABLED = True
    settings.XUBIO_EMISION_ENABLED = False
    acciones = acciones_inmediatas(op, solicitud)
    assert acciones[0].etiqueta_fila == "Vincular desde Xubio"
    assert acciones[0].url == url_vincular

    # 3) Emisión API habilitada sin ítem PENDIENTE -> Emitir en Xubio
    settings.XUBIO_ENABLED = True
    settings.XUBIO_EMISION_ENABLED = True
    acciones = acciones_inmediatas(op, solicitud)
    assert acciones[0].etiqueta_fila == "Emitir en Xubio"
    assert acciones[0].url == url_emitir

    html_lista = cliente.get(url_lista).content.decode()
    assert "Emitir en Xubio" in html_lista
    assert f'href="{url_emitir}"' in html_lista

    # 4) Con ítem ERROR_EMISION en lote API -> ofrece Reintentar emisión en Xubio
    item = _crear_lote_con_item(
        escenario, solicitud, estado=EstadoItemLoteXubio.ERROR_EMISION, modo=ModoLoteXubio.API
    )
    acciones_err = acciones_inmediatas(op, solicitud)
    assert acciones_err[0].texto == "Reintentar emisión en Xubio"
    assert acciones_err[0].etiqueta_fila == "Reintentar en Xubio"
    assert acciones_err[0].url == url_emitir

    # 5) Con ítem PENDIENTE en lote -> mantiene Vincular desde Xubio
    item.estado = EstadoItemLoteXubio.PENDIENTE
    item.save(update_fields=["estado"])
    acciones_pend = acciones_inmediatas(op, solicitud)
    assert acciones_pend[0].etiqueta_fila == "Vincular desde Xubio"
    assert acciones_pend[0].url == url_vincular

    html_lista_pend = cliente.get(url_lista).content.decode()
    assert "Vincular desde Xubio" in html_lista_pend
    assert f'href="{url_vincular}"' in html_lista_pend


def test_bandeja_anota_lote_pendiente_sin_consultas_n_mas_1(
    escenario, datos, settings, django_assert_num_queries
):
    settings.XUBIO_ENABLED = True
    settings.XUBIO_EMISION_ENABLED = True
    op = escenario.actores["o"]

    s1 = _presentar(escenario, datos)
    s2 = _presentar(escenario, {**datos, "detalle_factura": "Servicio 2"})
    _crear_lote_con_item(escenario, s2, estado=EstadoItemLoteXubio.PENDIENTE)

    visibles = filtrar_solicitudes_visibles(op)
    tarjetas = solicitudes_atencion(op, visibles)
    por_pk = {t["solicitud"].pk: t for t in tarjetas}

    assert por_pk[s1.pk]["solicitud"].tiene_envio_lote_pendiente is False
    assert por_pk[s1.pk]["accion"].etiqueta_fila == "Emitir en Xubio"
    assert por_pk[s2.pk]["solicitud"].tiene_envio_lote_pendiente is True
    assert por_pk[s2.pk]["accion"].etiqueta_fila == "Vincular desde Xubio"

    # Al invocar acciones_inmediatas con la solicitud ya anotada y colecciones precargadas
    # no consulta ItemLoteExportacionXubio.
    with django_assert_num_queries(0):
        acciones = acciones_inmediatas(
            op,
            por_pk[s2.pk]["solicitud"],
            comprobantes=[],
            cobros=[],
            eventos=[],
        )
    assert acciones[0].etiqueta_fila == "Vincular desde Xubio"


def test_detalle_boton_registrar_manualmente_y_jerarquia_cabecera(escenario, datos, settings):
    solicitud = _presentar(escenario, datos)
    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    url = reverse("facturacion:detalle", args=[solicitud.pk])

    for xubio_on, emision_on in ((False, False), (True, False), (True, True)):
        settings.XUBIO_ENABLED = xubio_on
        settings.XUBIO_EMISION_ENABLED = emision_on
        html = cliente.get(url).content.decode()
        assert "Registrar manualmente" in html
        assert "Registrar factura o nota externa" not in html
        inicio = html.index('class="fd-head-actions"')
        fin = html.index("</div>", inicio)
        cabecera = html[inicio:fin]
        assert cabecera.count("btn-primary") <= 1


def test_detalle_bloque_unico_envio_en_todos_los_estados(escenario, datos, settings):
    solicitud = _presentar(escenario, datos)
    comprobante = _registrar_factura(escenario, solicitud, con_pdf=True, numero="311")
    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    url = reverse("facturacion:detalle", args=[solicitud.pk])

    # 1) Correo habilitado y con PDF
    settings.AVISOS_EMAIL_ENABLED = True
    html_ok = cliente.get(url).content.decode()
    assert html_ok.count('class="fd-details fd-details-compact"') == 1
    assert 'class="fd-details fd-details-compact" open' not in html_ok
    assert "Enviar comprobante por correo (con PDF adjunto)" in html_ok
    assert '<hr class="fd-divider">' in html_ok
    assert "Informar envío realizado fuera del sistema" in html_ok
    assert "Guardar envío informado" in html_ok

    # 2) Correo deshabilitado
    settings.AVISOS_EMAIL_ENABLED = False
    html_off = cliente.get(url).content.decode()
    assert html_off.count('class="fd-details fd-details-compact"') == 1
    assert "El envío de correos desde la plataforma está deshabilitado en este entorno." in html_off
    assert '<hr class="fd-divider">' in html_off
    assert "Guardar envío informado" in html_off

    # 3) Con fallo previo -> abierto por defecto y opción de reintento
    settings.AVISOS_EMAIL_ENABLED = True
    EnvioComprobante.objects.create(
        comprobante=comprobante,
        destinatario="destino@example.invalid",
        fecha_envio=date(2026, 4, 10),
        actor_id=escenario.usuarios["o"].pk,
        canal=EnvioComprobante.Canal.PLATAFORMA_EMAIL,
        estado=EnvioComprobante.Estado.FALLIDO,
        detalle_error="Error SMTP simulado.",
    )
    html_fail = cliente.get(url).content.decode()
    assert html_fail.count('class="fd-details fd-details-compact"') == 1
    assert 'class="fd-details fd-details-compact" open' in html_fail
    assert "Reintentar envío por correo" in html_fail
    assert "Guardar envío informado" in html_fail

    # 4) Sin PDF vinculado
    sol_sin_pdf = _presentar(escenario, {**datos, "detalle_factura": "Sin PDF"})
    _registrar_factura(escenario, sol_sin_pdf, con_pdf=False, numero="312")
    html_sin_pdf = cliente.get(
        reverse("facturacion:detalle", args=[sol_sin_pdf.pk])
    ).content.decode()
    assert html_sin_pdf.count('class="fd-details fd-details-compact"') == 1
    assert (
        "Para enviar este comprobante por correo desde la plataforma "
        "primero vinculá su archivo PDF."
        in html_sin_pdf
    )
    assert '<hr class="fd-divider">' in html_sin_pdf
    assert "Guardar envío informado" in html_sin_pdf

    # 5) Sin permiso de descarga documental
    grupo_descarga = Group.objects.get(name="documentos_descarga")
    escenario.usuarios["o"].groups.remove(grupo_descarga)
    html_sin_perm = cliente.get(url).content.decode()
    assert html_sin_perm.count('class="fd-details fd-details-compact"') == 1
    assert "Tu cuenta no cuenta con permiso de descarga documental" in html_sin_perm
    assert '<hr class="fd-divider">' in html_sin_perm
    escenario.usuarios["o"].groups.add(grupo_descarga)


def test_detalle_comprobante_inicial_sin_duplicar_y_con_fallback(escenario, datos):
    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])

    # Caso 1: presentar con comprobante crea el CobroExterno inicial automáticamente (#284)
    # -> no duplica los botones en «Datos de la solicitud».
    sol_auto = _presentar(escenario, datos, con_comprobante=True, numero_op="OP-311-001")
    assert sol_auto.documento_comprobante_inicial_id is not None
    assert sol_auto.cobros.filter(documento_id=sol_auto.documento_comprobante_inicial_id).exists()
    html_auto = cliente.get(reverse("facturacion:detalle", args=[sol_auto.pk])).content.decode()
    assert "Ver comprobante inicial" not in html_auto
    assert "Descargar documento de respaldo vigente" not in html_auto

    # Caso 2: fallback en trámite histórico con documento_comprobante_inicial pero sin cobro listado
    sol_fallback = _presentar(escenario, {**datos, "detalle_factura": "Histórica sin cobro"})
    doc_inicial_hist = incorporar(
        actor=escenario.actores["a"],
        referencia=f"facturacion:{sol_fallback.pk}",
        archivo=SimpleUploadedFile("inicial-hist.pdf", PDF_MINIMO, content_type="application/pdf"),
        tipo="COMPROBANTE_COBRO",
        procedencia="SOLICITANTE",
    )
    SolicitudFacturacion.objects.filter(pk=sol_fallback.pk).update(
        documento_comprobante_inicial=doc_inicial_hist
    )
    html_fallback = cliente.get(
        reverse("facturacion:detalle", args=[sol_fallback.pk])
    ).content.decode()
    assert "Ver comprobante inicial" in html_fallback
    assert "Descargar documento de respaldo vigente" in html_fallback

    # Caso 3: cobro registrado con otro PDF y actualizado luego vía ActualizacionRespaldo
    # a un nuevo documento que coincide con documento_comprobante_inicial -> no duplica
    otro_pdf = SimpleUploadedFile("otro.pdf", PDF_OTRO, content_type="application/pdf")
    cobro = registrar_cobro(
        actor=escenario.actores["o"],
        numero=sol_fallback.pk,
        datos={
            "fecha_operacion": timezone.localdate().isoformat(),
            "medio": "NBCH",
            "numero_operacion": "OP-311-002",
            "importe": "100.25",
        },
        archivo=otro_pdf,
    )
    actor_act = replace(
        escenario.actores["o"],
        capabilities=escenario.actores["o"].capabilities | {"facturacion.actualizar_respaldo"},
    )
    actualizacion = actualizar_respaldo(
        actor=actor_act,
        numero=sol_fallback.pk,
        clase="cobro",
        objeto_id=cobro.pk,
        archivo=SimpleUploadedFile("respaldo-v2.pdf", PDF_MINIMO, content_type="application/pdf"),
        motivo="Actualización de respaldo de prueba",
        revision_esperada=diagnostico(sol_fallback)["revision"],
    )
    SolicitudFacturacion.objects.filter(pk=sol_fallback.pk).update(
        documento_comprobante_inicial=actualizacion.nuevo
    )
    assert cobro.documento_id != actualizacion.nuevo_id
    html_act = cliente.get(
        reverse("facturacion:detalle", args=[sol_fallback.pk])
    ).content.decode()
    assert "Ver comprobante inicial" not in html_act
    assert "Descargar documento de respaldo vigente" not in html_act


def test_e2e_pulido_ux_311_espaciado_movil_teclado_y_sin_js(
    live_server, escenario, datos, settings
):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    settings.XUBIO_ENABLED = True
    settings.XUBIO_EMISION_ENABLED = True
    settings.AVISOS_EMAIL_ENABLED = True

    solicitud = _presentar(escenario, datos)
    _registrar_factura(escenario, solicitud, con_pdf=True, numero="313")

    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    sesion = cliente.cookies["sessionid"].value
    url_detalle = f"{live_server.url}{reverse('facturacion:detalle', args=[solicitud.pk])}"

    def _lanzar(p: Any) -> Any:
        ejecutable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", "").strip()
        if ejecutable:
            return p.chromium.launch(executable_path=ejecutable, headless=True)
        try:
            return p.chromium.launch(headless=True)
        except Exception:
            for canal in ("chrome", "msedge"):
                try:
                    return p.chromium.launch(channel=canal, headless=True)
                except Exception:
                    continue
            raise

    with sync_playwright() as p:
        browser = _lanzar(p)
        try:
            # 1) Escritorio 1280x800 + teclado
            ctx_desk = browser.new_context(
                viewport={"width": 1280, "height": 800},
                color_scheme="light",
            )
            ctx_desk.add_cookies([{"name": "sessionid", "value": sesion, "url": live_server.url}])
            page = ctx_desk.new_page()
            page.goto(url_detalle)

            overflow_desk = page.evaluate(
                "() => document.documentElement.scrollWidth - window.innerWidth"
            )
            assert overflow_desk == 0

            # Separación exacta de 16 px entre tarjetas consecutivas en .fd-main y .fd-side
            gaps = page.evaluate(
                """() => {
                    const medir = (sel) => {
                        const cards = Array.from(document.querySelectorAll(sel));
                        const diffs = [];
                        for (let i = 1; i < cards.length; i++) {
                            const prev = cards[i - 1].getBoundingClientRect();
                            const curr = cards[i].getBoundingClientRect();
                            diffs.push(Math.round(curr.top - prev.bottom));
                        }
                        return diffs;
                    };
                    return {
                        main: medir('.fd-main > .card'),
                        side: medir('.fd-side > .card'),
                    };
                }"""
            )
            assert gaps["main"] and all(g == 16 for g in gaps["main"]), gaps
            assert gaps["side"] and all(g == 16 for g in gaps["side"]), gaps

            # Bloque único de envío operable por teclado
            detalles_envio = page.locator("#comprobantes-externos details.fd-details-compact")
            assert detalles_envio.count() == 1
            summary_envio = detalles_envio.locator("> summary")
            summary_envio.focus()
            page.keyboard.press("Enter")
            assert detalles_envio.get_attribute("open") is not None
            assert detalles_envio.get_by_role(
                "button", name="Guardar envío informado"
            ).is_visible()

            # Tarjeta Devolver con observación abre por teclado sin JS extra
            detalles_obs = page.locator("#observar-solicitud")
            detalles_obs.locator("> summary").focus()
            page.keyboard.press("Enter")
            assert detalles_obs.get_attribute("open") is not None
            ctx_desk.close()

            # 2) Móvil 390x844 (has_touch=True): 0 overflow y controles táctiles >= 44 px
            ctx_mob = browser.new_context(
                viewport={"width": 390, "height": 844},
                has_touch=True,
                is_mobile=True,
                color_scheme="light",
            )
            ctx_mob.add_cookies([{"name": "sessionid", "value": sesion, "url": live_server.url}])
            page_mob = ctx_mob.new_page()
            page_mob.goto(url_detalle)

            overflow_mob = page_mob.evaluate(
                "() => document.documentElement.scrollWidth - window.innerWidth"
            )
            assert overflow_mob == 0

            alturas_mob = page_mob.evaluate(
                """() => {
                    const targets = Array.from(document.querySelectorAll(
                        '#comprobantes-externos .fd-head-actions .btn, ' +
                        '#comprobantes-externos details.fd-details-compact > summary, ' +
                        '#observar-solicitud > summary'
                    ));
                    return targets.map(el => ({
                        text: (el.innerText || '').trim().slice(0, 40),
                        h: Math.round(el.getBoundingClientRect().height),
                    }));
                }"""
            )
            assert alturas_mob and all(item["h"] >= 44 for item in alturas_mob), alturas_mob
            ctx_mob.close()

            # 3) Sin JS: abrir bloque unificado de envío y guardar envío informado
            ctx_nojs = browser.new_context(
                viewport={"width": 1280, "height": 800},
                java_script_enabled=False,
            )
            ctx_nojs.add_cookies([{"name": "sessionid", "value": sesion, "url": live_server.url}])
            page_nojs = ctx_nojs.new_page()
            page_nojs.goto(url_detalle)
            bloque_nojs = page_nojs.locator("#comprobantes-externos details.fd-details-compact")
            assert bloque_nojs.count() == 1
            bloque_nojs.locator("> summary").click()
            assert bloque_nojs.get_attribute("open") is not None
            bloque_nojs.get_by_role("button", name="Guardar envío informado").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert "Envío informado:" in page_nojs.content()
            ctx_nojs.close()
        finally:
            browser.close()
