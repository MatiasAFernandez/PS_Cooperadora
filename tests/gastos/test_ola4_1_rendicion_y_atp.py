"""Pruebas de Etapa 4.1: Rendición mensual ZIP + indice.csv y Asistencia ATP."""

import csv
import io
from datetime import date
from decimal import Decimal
from uuid import uuid4
from zipfile import ZipFile

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.test import Client
from django.urls import reverse

from comunes.services import registrar_cabecera_gasto
from documentos.models import Documento, RevisionDocumento
from documentos.services import almacenamiento
from gastos.models import (
    CentroCosto,
    CierreGasto,
    EstadoSolicitud,
    PagoExterno,
    RevisionDatosTransferencia,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.rendicion_mensual import sanitizar_celda_csv
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import asegurar_cuenta_local

pytestmark = pytest.mark.django_db

PDF_MINIMO = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def _usuario(nombre: str, *grupos: str):
    usuario = get_user_model().objects.create_user(
        username=nombre,
        email=f"{nombre}@example.test",
    )
    asegurar_cuenta_local(usuario)
    usuario.groups.set([Group.objects.get_or_create(name=g)[0] for g in grupos])
    return usuario


def _guardar_documento(
    *,
    solicitud: SolicitudGasto,
    autor,
    tipo: str,
    procedencia: str,
    nombre: str,
    contenido: bytes = PDF_MINIMO,
    reemplaza: Documento | None = None,
) -> Documento:
    base = registrar_cabecera_gasto(solicitud)
    ruta = almacenamiento().save(f"test_ola4_1/{uuid4().hex}.pdf", ContentFile(contenido))
    serie_valor = reemplaza.serie if reemplaza else Documento._meta.get_field("serie").default()
    return Documento.objects.create(
        solicitud_gasto=solicitud,
        tramite_base=base,
        tipo=tipo,
        procedencia=procedencia,
        archivo=ruta,
        nombre_original=nombre,
        formato="application/pdf",
        tamano=len(contenido),
        sha256="a" * 64,
        autor=autor,
        serie=serie_valor,
        version=(reemplaza.version + 1) if reemplaza else 1,
        reemplaza=reemplaza,
    )


def _crear_escenario_rendicion(settings, tmp_path):
    settings.DOCUMENT_STORAGE_ROOT = tmp_path

    operario = _usuario(
        "tesorero_rendicion",
        "gastos_operacion",
        "gastos_pago",
        "documentos_metadatos",
        "documentos_descarga",
    )
    solo_lectura = _usuario("lectura_sin_docs", "gastos_lectura")
    centro = CentroCosto.objects.get_or_create(
        codigo="lab-fisica", defaults={"nombre": "Lab Física"}
    )[0]

    # Pago 1: cerrado, con factura vigente (v2 reemplaza v1), comprobante banco, constancia ATP
    # y concepto malicioso para probar anti-CSV-injection + CBU/correo en solicitud (SPEC-013)
    sol_cerrada = crear_gasto_sintetico(
        solicitante=operario,
        centro_costo=centro,
        concepto="=SUM(A1:A2) Insumos laboratorio",
        monto_estimado=Decimal("150000.00"),
        estado=EstadoSolicitud.ACEPTADA,
    )
    RevisionDatosTransferencia.objects.create(
        solicitud=sol_cerrada,
        numero_revision=1,
        titular_nombre="Proveedor Sintético S.R.L.",
        identificacion="30-71234567-8",
        cbu_alias="2850590940090418135201",
        correo_comprobante="tesoreria.secreto@example.test",
        centro_costo="Lab Física",
        actor=operario,
    )
    doc_fact_v1 = _guardar_documento(
        solicitud=sol_cerrada,
        autor=operario,
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="factura_vieja.pdf",
        contenido=b"%PDF-1.4\nvieja\n%%EOF\n",
    )
    doc_fact_v2 = _guardar_documento(
        solicitud=sol_cerrada,
        autor=operario,
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="factura_final.pdf",
        contenido=b"%PDF-1.4\nfinal\n%%EOF\n",
        reemplaza=doc_fact_v1,
    )
    rev_fiscal = RevisionDocumento.objects.create(
        documento=doc_fact_v2,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        actor=operario,
    )
    doc_rechazado = _guardar_documento(
        solicitud=sol_cerrada,
        autor=operario,
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="proforma_rechazada.pdf",
    )
    RevisionDocumento.objects.create(
        documento=doc_rechazado,
        resultado=RevisionDocumento.Resultado.RECHAZADO,
        motivo="Ilegible",
        actor=operario,
    )
    doc_banco = _guardar_documento(
        solicitud=sol_cerrada,
        autor=operario,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
        nombre="transferencia_01.pdf",
        contenido=b"%PDF-1.4\nbanco\n%%EOF\n",
    )
    rev_banco = RevisionDocumento.objects.create(
        documento=doc_banco,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        actor=operario,
    )
    doc_atp = _guardar_documento(
        solicitud=sol_cerrada,
        autor=operario,
        tipo=Documento.Tipo.CONSTANCIA_RETENCION_ATP,
        procedencia=Documento.Procedencia.EXTERNO_ATP,
        nombre="constancia_atp.pdf",
        contenido=b"%PDF-1.4\natp\n%%EOF\n",
    )
    rev_atp = RevisionDocumento.objects.create(
        documento=doc_atp,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        actor=operario,
    )
    PagoExterno.objects.create(
        solicitud=sol_cerrada,
        fecha_pago=date(2026, 10, 14),
        importe=Decimal("145000.00"),
        moneda="ARS",
        referencia_externa="OP-1001",
        referencia_documental="ref-doc-1",
        huella_idempotencia="h-rend-1",
        monto_bruto=Decimal("150000.00"),
        monto_retencion_atp=Decimal("5000.00"),
        comprobante_bancario=doc_banco,
        constancia_atp=doc_atp,
    )
    CierreGasto.objects.create(
        solicitud=sol_cerrada,
        actor=operario,
        pago_version=1,
        documento_fiscal=doc_fact_v2,
        revision_fiscal=rev_fiscal,
        documento_comprobante_pago=doc_banco,
        revision_comprobante_pago=rev_banco,
        documento_constancia_atp=doc_atp,
        revision_constancia_atp=rev_atp,
    )

    # Pago 2: pagado en el mismo mes pero aún abierto (sin CierreGasto)
    sol_abierta = crear_gasto_sintetico(
        solicitante=operario,
        centro_costo=centro,
        concepto="Compra insumos abiertos",
        monto_estimado=Decimal("30000.00"),
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )
    doc_banco_2 = _guardar_documento(
        solicitud=sol_abierta,
        autor=operario,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
        nombre="../trampa\\banco2.pdf",
    )
    PagoExterno.objects.create(
        solicitud=sol_abierta,
        fecha_pago=date(2026, 10, 22),
        importe=Decimal("30000.00"),
        moneda="ARS",
        referencia_externa="OP-1002",
        referencia_documental="ref-doc-2",
        huella_idempotencia="h-rend-2",
        monto_bruto=Decimal("30000.00"),
        monto_retencion_atp=Decimal("0.00"),
        comprobante_bancario=doc_banco_2,
    )
    return operario, solo_lectura, sol_cerrada, sol_abierta


def test_sanitizar_celda_csv_neutraliza_formulas():
    assert sanitizar_celda_csv("=1+1") == "'=1+1"
    assert sanitizar_celda_csv("  +CMD|'/C calc'") == "'+CMD|'/C calc'"
    assert sanitizar_celda_csv("-100") == "'-100"
    assert sanitizar_celda_csv("@SUM(A1)") == "'@SUM(A1)"
    assert sanitizar_celda_csv("Compra\nnormal") == "Compra normal"


def test_rendicion_permisos_csrf_headers_y_contenido_zip(settings, tmp_path):
    operario, solo_lectura, sol_cerrada, sol_abierta = _crear_escenario_rendicion(
        settings, tmp_path
    )
    url = reverse("gastos:rendicion_mensual")
    url_rep = reverse("gestion:reporte_gastos")

    # Sin documentos.recuperar_contenido (gastos_lectura): 403 y sin botón en reporte_gastos
    c_lectura = Client()
    c_lectura.force_login(solo_lectura)
    assert c_lectura.get(url).status_code == 403
    assert c_lectura.post(url, {"anio": 2026, "mes": 10, "alcance": "pagados"}).status_code == 403
    rep_lectura = c_lectura.get(url_rep)
    assert rep_lectura.status_code == 200
    assert b"Rendici\xc3\xb3n mensual (ZIP)" not in rep_lectura.content

    # Sin gastos.consultar_todas (solo documentos.recuperar_contenido): 403
    solo_docs = _usuario("docs_sin_gastos", "documentos_descarga")
    c_docs = Client()
    c_docs.force_login(solo_docs)
    assert c_docs.get(url).status_code == 403
    assert c_docs.post(url, {"anio": 2026, "mes": 10, "alcance": "pagados"}).status_code == 403

    # Con gastos.consultar_todas + documentos.recuperar_contenido (gastos_operacion)
    cliente = Client(enforce_csrf_checks=True)
    cliente.force_login(operario)
    rep_ok = cliente.get(url_rep)
    assert rep_ok.status_code == 200
    assert b"Rendici\xc3\xb3n mensual (ZIP)" in rep_ok.content

    vista = cliente.get(url, {"anio": 2026, "mes": 10, "alcance": "pagados"})
    assert vista.status_code == 200
    assert "private" in vista["Cache-Control"] and "no-store" in vista["Cache-Control"]
    html_vista = vista.content.decode("utf-8")
    assert f'href="{url_rep}"' in html_vista
    assert "Volver a Reportes de gastos" in html_vista
    assert "<select" in html_vista and 'name="anio"' in html_vista
    assert "<datalist" not in html_vista
    assert vista.context["resumen"]["cantidad_pagos"] == 2
    assert vista.context["resumen"]["cantidad_cerrados"] == 1
    # 3 docs de sol_cerrada (banco + atp + factura v2; excluye v1 y rechazada) + 1 doc sol_abierta
    assert vista.context["resumen"]["cantidad_documentos"] == 4

    # POST sin token CSRF -> 403
    assert (
        cliente.post(url, {"anio": 2026, "mes": 10, "alcance": "pagados"}).status_code == 403
    )

    # POST válido (todos los pagados) -> ZIP con indice.csv y 4 archivos
    token = cliente.cookies["csrftoken"].value
    descarga = cliente.post(
        url,
        {"anio": 2026, "mes": 10, "alcance": "pagados"},
        HTTP_X_CSRFTOKEN=token,
    )
    assert descarga.status_code == 200
    assert descarga["Content-Type"] == "application/zip"
    assert descarga["X-Content-Type-Options"] == "nosniff"
    assert "rendicion_gastos_2026_10.zip" in descarga["Content-Disposition"]
    assert "private" in descarga["Cache-Control"] and "no-store" in descarga["Cache-Control"]

    datos_zip = b"".join(descarga.streaming_content)
    with ZipFile(io.BytesIO(datos_zip)) as zf:
        nombres = zf.namelist()
        assert "indice.csv" in nombres
        assert "resumen_rendicion.xlsx" in nombres
        assert len(nombres) == 6  # indice.csv + resumen_rendicion.xlsx + 4 documentos
        assert any(n.startswith(f"2026-10-14_gasto_{sol_cerrada.pk:04d}/") for n in nombres)
        assert any(n.startswith(f"2026-10-22_gasto_{sol_abierta.pk:04d}/") for n in nombres)
        assert not any("factura_vieja" in n for n in nombres)
        assert not any("proforma_rechazada" in n for n in nombres)
        assert not any(".." in n or "\\" in n for n in nombres)

        csv_texto = zf.read("indice.csv").decode("utf-8-sig")
        # SPEC-013: cero CBU ni correo de comprobante en indice.csv
        assert "2850590940090418135201" not in csv_texto
        assert "tesoreria.secreto@example.test" not in csv_texto
        filas = list(csv.DictReader(io.StringIO(csv_texto), delimiter=";"))
        assert len(filas) == 2
        assert filas[0]["solicitud_id"] == str(sol_cerrada.pk)
        assert filas[0]["solicitante"] == "tesorero_rendicion"
        assert filas[0]["concepto"].startswith("'=SUM(A1:A2)")
        assert filas[0]["cerrada"] == "Sí"
        assert filas[0]["monto_bruto_ars"] == "150000,00"
        assert filas[0]["retencion_atp_ars"] == "5000,00"
        assert filas[0]["neto_transferido_ars"] == "145000,00"
        assert filas[1]["solicitud_id"] == str(sol_abierta.pk)
        assert filas[1]["cerrada"] == "No"

    # Alcance "cerrados": incluye solo el trámite cerrado
    descarga_cerrados = cliente.post(
        url,
        {"anio": 2026, "mes": 10, "alcance": "cerrados"},
        HTTP_X_CSRFTOKEN=token,
    )
    assert descarga_cerrados.status_code == 200
    assert "rendicion_gastos_2026_10_cerrados.zip" in descarga_cerrados["Content-Disposition"]
    with ZipFile(io.BytesIO(b"".join(descarga_cerrados.streaming_content))) as zf:
        filas_c = list(
            csv.DictReader(io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";")
        )
        assert [f["solicitud_id"] for f in filas_c] == [str(sol_cerrada.pk)]

    # Mes vacío: redirige con aviso en vez de devolver ZIP vacío
    vacio = cliente.post(
        url,
        {"anio": 2026, "mes": 1, "alcance": "pagados"},
        HTTP_X_CSRFTOKEN=token,
    )
    assert vacio.status_code == 302


def test_rendicion_organizacion_carpetas_y_filtro_documentos(settings, tmp_path):
    operario, _, sol_cerrada, sol_abierta = _crear_escenario_rendicion(settings, tmp_path)
    url = reverse("gastos:rendicion_mensual")
    cliente = Client()
    cliente.force_login(operario)

    # 1. Organización por centro de costo
    r_centro = cliente.post(
        url,
        {
            "aplicar_filtros": "1",
            "anio": 2026,
            "mes": 10,
            "alcance": "pagados",
            "organizacion": "centro_costo",
            "incluir": ["banco", "atp", "respaldos"],
        },
    )
    assert r_centro.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_centro.streaming_content))) as zf:
        nombres = zf.namelist()
        assert any(
            n.startswith(f"Lab_Fisica/2026-10-14_gasto_{sol_cerrada.pk:04d}/")
            for n in nombres
        )

    # 2. Organización por solicitante
    r_sol = cliente.post(
        url,
        {
            "aplicar_filtros": "1",
            "anio": 2026,
            "mes": 10,
            "alcance": "pagados",
            "organizacion": "solicitante",
            "incluir": ["banco", "atp", "respaldos"],
        },
    )
    assert r_sol.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_sol.streaming_content))) as zf:
        nombres = zf.namelist()
        assert any(
            n.startswith(f"tesorero_rendicion/2026-10-14_gasto_{sol_cerrada.pk:04d}/")
            for n in nombres
        )

    # 3. Organización por tipo de documento + solo constancias ATP
    r_atp = cliente.post(
        url,
        {
            "aplicar_filtros": "1",
            "anio": 2026,
            "mes": 10,
            "alcance": "pagados",
            "organizacion": "tipo_documento",
            "incluir": ["atp"],
        },
    )
    assert r_atp.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_atp.streaming_content))) as zf:
        nombres = zf.namelist()
        assert len(nombres) == 3  # indice.csv + resumen_rendicion.xlsx + 1 constancia ATP
        assert any(
            n.startswith(f"constancias_atp/2026-10-14_gasto_{sol_cerrada.pk:04d}_")
            for n in nombres
        )
        assert not any("comprobantes_bancarios/" in n for n in nombres)
        assert not any("facturas_proveedor/" in n for n in nombres)
        assert not any("otros_respaldos/" in n for n in nombres)

    # 4. Sin ningún tipo de documento marcado al aplicar filtros -> 400
    r_sin_tipos = cliente.get(
        url,
        {"aplicar_filtros": "1", "anio": 2026, "mes": 10, "alcance": "pagados"},
    )
    assert r_sin_tipos.status_code == 400
    assert "Seleccioná al menos un tipo de documento" in r_sin_tipos.content.decode("utf-8")
    # Vista previa filtrada solo por banco devuelve exactamente 2 comprobantes bancarios
    r_solo_banco = cliente.get(
        url,
        {
            "aplicar_filtros": "1",
            "anio": 2026,
            "mes": 10,
            "alcance": "pagados",
            "organizacion": "tipo_documento",
            "incluir": ["banco"],
        },
    )
    assert r_solo_banco.status_code == 200
    assert r_solo_banco.context["resumen"]["cantidad_documentos"] == 2
    assert r_solo_banco.context["opciones_abiertas"] is True
    assert sol_abierta.pk > 0


def test_rendicion_bordes_archivo_faltante_y_limite_bytes(settings, tmp_path, monkeypatch):
    from gastos import rendicion_mensual

    operario, _, sol_cerrada, _ = _crear_escenario_rendicion(settings, tmp_path)
    # Borrar físicamente el comprobante bancario del disco para simular OSError sin romper ZIP
    pago = PagoExterno.objects.get(solicitud=sol_cerrada)
    almacenamiento().delete(pago.comprobante_bancario.archivo)

    cliente = Client()
    cliente.force_login(operario)
    resp = cliente.post(
        reverse("gastos:rendicion_mensual"),
        {"anio": 2026, "mes": 10, "alcance": "cerrados"},
    )
    assert resp.status_code == 200
    with ZipFile(io.BytesIO(b"".join(resp.streaming_content))) as zf:
        csv_texto = zf.read("indice.csv").decode("utf-8-sig")
        assert "No disponible:" in csv_texto
        assert str(tmp_path) not in csv_texto

    # Límite de bytes real al copiar por bloques
    monkeypatch.setattr(rendicion_mensual, "MAX_BYTES_RENDICION", 10)
    resp_tope = cliente.post(
        reverse("gastos:rendicion_mensual"),
        {"anio": 2026, "mes": 10, "alcance": "cerrados"},
    )
    assert resp_tope.status_code == 302


def test_pago_form_sin_atp_ni_referencia_y_fecha_precargada(
    settings, tmp_path, fake_document_provider
):
    from django.utils import timezone

    operario, _, _, _ = _crear_escenario_rendicion(settings, tmp_path)
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[])
    sol_compra = crear_gasto_sintetico(
        solicitante=operario,
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    cliente = Client()
    cliente.force_login(operario)

    r_compra = cliente.get(reverse("gastos:pagar", kwargs={"pk": sol_compra.pk}))
    assert r_compra.status_code == 200
    html_c = r_compra.content.decode("utf-8")
    hoy_iso = timezone.localdate().isoformat()
    assert f'value="{hoy_iso}"' in html_c
    assert 'id="btn-fecha-hoy"' not in html_c
    assert "Consultar ATP Chaco" not in html_c
    assert 'name="referencia_externa"' not in html_c

    # En detalle sin respaldo elegible, Cierre administrativo no usa enlaces rotos
    r_det = cliente.get(reverse("gastos:detalle", kwargs={"pk": sol_compra.pk}))
    assert r_det.status_code == 200
    html_det = r_det.content.decode("utf-8")
    assert 'href="#pago-externo">Ver sección</a>' not in html_det
    assert 'href="#cargar-respaldo">Ver sección</a>' not in html_det

    # Con permiso de presentar y aportar, en nueva solicitud se aclara obligatoriedad tras aprobar
    solicitante = _usuario("solicitante_ux_4_1", "gastos_solicitante", "documentos_aporte")
    c_sol = Client()
    c_sol.force_login(solicitante)
    r_nueva = c_sol.get(reverse("gastos:presentar"))
    assert r_nueva.status_code == 200
    html_nueva = r_nueva.content.decode("utf-8")
    assert "(Opcional al solicitar)" in html_nueva
    assert (
        "si se aprueba la solicitud, será obligatorio contar con respaldo para emitir el pago"
        in html_nueva
    )
    assert "Presentar la solicitud no implica pago inmediato." in html_nueva
    assert 'class="sr-only"' in html_nueva


@pytest.mark.django_db(transaction=True)
def test_ola4_1_rendicion_y_pago_browser_escritorio_movil_y_sin_js(
    live_server, settings, tmp_path, fake_document_provider
):
    from tests.test_ola2c_a_browser import (
        _cookie_sesion,
        _crear_contexto,
        _lanzar_navegador,
        sync_playwright,
    )

    operario, _, _, _ = _crear_escenario_rendicion(settings, tmp_path)
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[])
    sol_aceptada = crear_gasto_sintetico(
        solicitante=operario,
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )
    sesion = _cookie_sesion(operario)
    url_rend = live_server.url + reverse("gastos:rendicion_mensual") + "?anio=2026&mes=10"
    url_pagar = live_server.url + reverse("gastos:pagar", kwargs={"pk": sol_aceptada.pk})

    with sync_playwright() as playwright:
        browser = _lanzar_navegador(playwright)
        for ancho, alto in ((1280, 800), (390, 844)):
            for tema in ("light", "dark"):
                ctx = _crear_contexto(
                    browser,
                    live_server,
                    sesion,
                    width=ancho,
                    height=alto,
                    color_scheme=tema,
                )
                try:
                    page = ctx.new_page()
                    errores = []
                    page.on("pageerror", lambda err, lista=errores: lista.append(err))
                    sin_desborde = (
                        "document.documentElement.scrollWidth "
                        "<= document.documentElement.clientWidth"
                    )
                    for ruta in (url_rend, url_pagar):
                        resp = page.goto(ruta)
                        assert resp and resp.status == 200
                        assert page.evaluate(sin_desborde), (ruta, ancho, tema)
                    # Fecha precargada automáticamente en /pagar/ y sin botón Hoy ni bloque ATP
                    assert page.locator("#id_fecha_pago").input_value() != ""
                    assert page.locator("#btn-fecha-hoy").count() == 0
                    assert errores == []
                finally:
                    ctx.close()

        # Flujo móvil sin JS: consultar mes y filtrar cerrados en Rendición mensual
        ctx_nojs = _crear_contexto(
            browser,
            live_server,
            sesion,
            width=390,
            height=844,
            color_scheme="light",
            java_script_enabled=False,
        )
        try:
            page = ctx_nojs.new_page()
            page.goto(live_server.url + reverse("gestion:reporte_gastos"))
            page.get_by_role("link", name="Rendición mensual (ZIP)").click()
            assert page.locator("#rendicion-cantidad-pagos").inner_text() == "2"
            assert page.locator("#rendicion-cantidad-docs").inner_text() == "4"
            page.get_by_text("Filtros contables y opciones del paquete").click()
            page.get_by_label("Organización de carpetas").select_option("tipo_documento")
            page.get_by_label("Comprobantes bancarios").uncheck()
            page.get_by_label("Facturas de proveedor").uncheck()
            page.get_by_label("Presupuestos, tickets y anexos").uncheck()
            page.get_by_label("Alcance").select_option("cerrados")
            page.get_by_role("button", name="Consultar período").click()
            assert page.locator("#rendicion-cantidad-pagos").inner_text() == "1"
            assert page.locator("#rendicion-cantidad-docs").inner_text() == "1"
            assert page.get_by_role("button", name="Descargar paquete ZIP").is_visible()
        finally:
            ctx_nojs.close()
            browser.close()
