"""Pruebas integrales de Issue #267: Rendición contable documental (ZIP + XLSX) y ZIP individual."""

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
from openpyxl import load_workbook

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


def _guardar_doc(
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
    ruta = almacenamiento().save(f"test_267/{uuid4().hex}.pdf", ContentFile(contenido))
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
        sha256="b" * 64,
        autor=autor,
        serie=serie_valor,
        version=(reemplaza.version + 1) if reemplaza else 1,
        reemplaza=reemplaza,
    )


def _escenario_completo(settings, tmp_path):
    settings.DOCUMENT_STORAGE_ROOT = tmp_path

    operario = _usuario(
        "contadora_267",
        "gastos_operacion",
        "gastos_pago",
        "documentos_metadatos",
        "documentos_descarga",
    )
    solicitante = _usuario(
        "solicitante_267",
        "gastos_solicitante",
        "documentos_aporte",
        "documentos_descarga",
    )
    solo_lectura = _usuario("lectura_267", "gastos_lectura")

    cc_a = CentroCosto.objects.get_or_create(
        codigo="cc-quimica", defaults={"nombre": "Lab Química"}
    )[0]
    cc_b = CentroCosto.objects.get_or_create(
        codigo="cc-sistemas", defaults={"nombre": "Dpto Sistemas"}
    )[0]

    # Pago 1 (octubre): completo, con retención ATP, factura + anexo, proveedor con fórmula
    sol_1 = crear_gasto_sintetico(
        solicitante=solicitante,
        centro_costo=cc_a,
        concepto="=HYPERLINK(\"http://bad\") Reactivos",
        monto_estimado=Decimal("200000.00"),
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    RevisionDatosTransferencia.objects.create(
        solicitud=sol_1,
        numero_revision=1,
        titular_nombre="+Proveedor Alfa S.A.",
        identificacion="30-70111222-3",
        cbu_alias="2850590940090418999999",
        correo_comprobante="secreto.alfa@example.test",
        centro_costo="Lab Química",
        actor=operario,
    )
    doc_fact_1 = _guardar_doc(
        solicitud=sol_1,
        autor=solicitante,
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="factura_alfa.pdf",
    )
    rev_f1 = RevisionDocumento.objects.create(
        documento=doc_fact_1,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        actor=operario,
    )
    _guardar_doc(
        solicitud=sol_1,
        autor=solicitante,
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="presupuesto_alfa.pdf",
    )
    doc_banco_1 = _guardar_doc(
        solicitud=sol_1,
        autor=operario,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
        nombre="banco_alfa.pdf",
    )
    rev_b1 = RevisionDocumento.objects.create(
        documento=doc_banco_1,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        actor=operario,
    )
    doc_atp_1 = _guardar_doc(
        solicitud=sol_1,
        autor=operario,
        tipo=Documento.Tipo.CONSTANCIA_RETENCION_ATP,
        procedencia=Documento.Procedencia.EXTERNO_ATP,
        nombre="atp_alfa.pdf",
    )
    rev_a1 = RevisionDocumento.objects.create(
        documento=doc_atp_1,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        actor=operario,
    )
    PagoExterno.objects.create(
        solicitud=sol_1,
        fecha_pago=date(2026, 10, 10),
        importe=Decimal("190000.00"),
        moneda="ARS",
        referencia_externa="TRF-9001",
        referencia_atp="CERT-ATP-77",
        referencia_documental="ref-267-1",
        huella_idempotencia="h-267-1",
        monto_bruto=Decimal("200000.00"),
        monto_retencion_atp=Decimal("10000.00"),
        comprobante_bancario=doc_banco_1,
        constancia_atp=doc_atp_1,
    )
    CierreGasto.objects.create(
        solicitud=sol_1,
        actor=operario,
        pago_version=1,
        documento_fiscal=doc_fact_1,
        revision_fiscal=rev_f1,
        documento_comprobante_pago=doc_banco_1,
        revision_comprobante_pago=rev_b1,
        documento_constancia_atp=doc_atp_1,
        revision_constancia_atp=rev_a1,
    )

    # Pago 2 (noviembre): incompleto (sin factura y con retención ATP pero sin constancia ATP)
    sol_2 = crear_gasto_sintetico(
        solicitante=operario,
        centro_costo=cc_b,
        concepto="Servicio hosting anual",
        monto_estimado=Decimal("80000.00"),
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )
    doc_banco_2 = _guardar_doc(
        solicitud=sol_2,
        autor=operario,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
        nombre="../trampa\\banco_beta.pdf",
    )
    _guardar_doc(
        solicitud=sol_2,
        autor=operario,
        tipo=Documento.Tipo.TICKET_NO_FISCAL,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="ticket_beta.pdf",
    )
    PagoExterno.objects.create(
        solicitud=sol_2,
        fecha_pago=date(2026, 11, 5),
        importe=Decimal("76000.00"),
        moneda="ARS",
        referencia_externa="TRF-9002",
        referencia_atp="",
        referencia_documental="ref-267-2",
        huella_idempotencia="h-267-2",
        monto_bruto=Decimal("80000.00"),
        monto_retencion_atp=Decimal("4000.00"),
        comprobante_bancario=doc_banco_2,
        constancia_atp=None,
    )

    # Pago 3 (noviembre): sin ATP (0.00 -> No aplica), con factura y banco -> completo
    sol_3 = crear_gasto_sintetico(
        solicitante=operario,
        centro_costo=cc_b,
        concepto="Librería oficina",
        monto_estimado=Decimal("25000.00"),
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )
    _guardar_doc(
        solicitud=sol_3,
        autor=operario,
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="factura_gamma.pdf",
    )
    doc_banco_3 = _guardar_doc(
        solicitud=sol_3,
        autor=operario,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
        nombre="banco_gamma.pdf",
    )
    PagoExterno.objects.create(
        solicitud=sol_3,
        fecha_pago=date(2026, 11, 18),
        importe=Decimal("25000.00"),
        moneda="ARS",
        referencia_externa="TRF-9003",
        referencia_atp="",
        referencia_documental="ref-267-3",
        huella_idempotencia="h-267-3",
        monto_bruto=Decimal("25000.00"),
        monto_retencion_atp=Decimal("0.00"),
        comprobante_bancario=doc_banco_3,
    )

    return {
        "operario": operario,
        "solicitante": solicitante,
        "solo_lectura": solo_lectura,
        "cc_a": cc_a,
        "cc_b": cc_b,
        "sol_1": sol_1,
        "sol_2": sol_2,
        "sol_3": sol_3,
    }


def test_acceso_visible_bandeja_y_volver_contextual(settings, tmp_path):
    esc = _escenario_completo(settings, tmp_path)
    url_bandeja = reverse("gastos:lista")
    url_rend = reverse("gastos:rendicion_mensual")
    url_rep = reverse("gestion:reporte_gastos")

    # Operario autorizado ve botón en /gastos/ y al ingresar con ?desde=bandeja vuelve a /gastos/
    c_op = Client()
    c_op.force_login(esc["operario"])
    r_bandeja = c_op.get(url_bandeja)
    assert r_bandeja.status_code == 200
    html_bandeja = r_bandeja.content.decode("utf-8")
    assert "Rendición contable (ZIP)" in html_bandeja
    assert f'href="{url_rend}?desde=bandeja"' in html_bandeja

    r_desde_bandeja = c_op.get(url_rend, {"desde": "bandeja", "anio": 2026, "mes": 10})
    assert r_desde_bandeja.status_code == 200
    html_rb = r_desde_bandeja.content.decode("utf-8")
    assert f'href="{url_bandeja}"' in html_rb
    assert "Volver a Solicitudes de gasto" in html_rb

    # Sin ?desde=bandeja vuelve a Reportes de gastos
    r_desde_rep = c_op.get(url_rend, {"anio": 2026, "mes": 10})
    assert r_desde_rep.status_code == 200
    html_rr = r_desde_rep.content.decode("utf-8")
    assert f'href="{url_rep}"' in html_rr
    assert "Volver a Reportes de gastos" in html_rr

    # Usuarios sin ambos permisos no ven el botón y reciben 403 en la ruta
    for actor in (esc["solo_lectura"], esc["solicitante"]):
        c = Client()
        c.force_login(actor)
        rb = c.get(url_bandeja)
        assert rb.status_code == 200
        assert "Rendición contable (ZIP)" not in rb.content.decode("utf-8")
        assert c.get(url_rend).status_code == 403


def test_semaforo_documental_kpis_y_filtros_contables(settings, tmp_path):
    esc = _escenario_completo(settings, tmp_path)
    url_rend = reverse("gastos:rendicion_mensual")
    c = Client()
    c.force_login(esc["operario"])

    # Rango de fechas abarca los 3 pagos (octubre y noviembre)
    r_rango = c.get(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2026-10-01",
            "fecha_hasta": "2026-11-30",
            "incluir": ["banco", "atp", "factura_proveedor", "otros_respaldos"],
        },
    )
    assert r_rango.status_code == 200
    resumen = r_rango.context["resumen"]
    assert resumen["cantidad_pagos"] == 3
    assert resumen["cantidad_completos"] == 2
    assert resumen["cantidad_con_faltantes"] == 1
    html = r_rango.content.decode("utf-8")
    assert "ATP: No aplica" in html
    assert "Sin factura" in html
    assert "Sin ATP" in html

    # Rango inválido (desde > hasta) -> 400
    r_invalido = c.get(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2026-11-30",
            "fecha_hasta": "2026-10-01",
            "incluir": ["banco"],
        },
    )
    assert r_invalido.status_code == 400

    # Filtro centro_costo
    r_cc = c.get(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2026-10-01",
            "fecha_hasta": "2026-11-30",
            "centro_costo": str(esc["cc_a"].pk),
            "incluir": ["banco"],
        },
    )
    assert r_cc.status_code == 200
    assert [f["solicitud_id"] for f in r_cc.context["resumen"]["filas"]] == [esc["sol_1"].pk]

    # Filtro modalidad (REINTEGRO)
    r_mod = c.get(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2026-10-01",
            "fecha_hasta": "2026-11-30",
            "modalidad": TipoFlujoGasto.REINTEGRO,
            "incluir": ["banco"],
        },
    )
    assert r_mod.status_code == 200
    assert [f["solicitud_id"] for f in r_mod.context["resumen"]["filas"]] == [
        esc["sol_2"].pk,
        esc["sol_3"].pk,
    ]

    # Filtro solo_atp=1
    r_atp = c.get(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2026-10-01",
            "fecha_hasta": "2026-11-30",
            "solo_atp": "1",
            "incluir": ["banco"],
        },
    )
    assert r_atp.status_code == 200
    assert [f["solicitud_id"] for f in r_atp.context["resumen"]["filas"]] == [
        esc["sol_1"].pk,
        esc["sol_2"].pk,
    ]

    # Filtro estado_documental=con_faltantes y completos
    r_falt = c.get(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2026-10-01",
            "fecha_hasta": "2026-11-30",
            "estado_documental": "con_faltantes",
            "incluir": ["banco"],
        },
    )
    assert r_falt.status_code == 200
    assert [f["solicitud_id"] for f in r_falt.context["resumen"]["filas"]] == [esc["sol_2"].pk]

    r_comp = c.get(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2026-10-01",
            "fecha_hasta": "2026-11-30",
            "estado_documental": "completos",
            "incluir": ["banco"],
        },
    )
    assert r_comp.status_code == 200
    assert [f["solicitud_id"] for f in r_comp.context["resumen"]["filas"]] == [
        esc["sol_1"].pk,
        esc["sol_3"].pk,
    ]


def test_separacion_categorias_retrocompatibilidad_y_zip_xlsx_enriquecido(settings, tmp_path):
    esc = _escenario_completo(settings, tmp_path)
    url_rend = reverse("gastos:rendicion_mensual")
    c = Client()
    c.force_login(esc["operario"])

    # Solo factura_proveedor en organizacion=tipo_documento
    r_fact = c.post(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2026-10-01",
            "fecha_hasta": "2026-11-30",
            "organizacion": "tipo_documento",
            "incluir": ["factura_proveedor"],
        },
    )
    assert r_fact.status_code == 200
    assert "rendicion_gastos_20261001_20261130.zip" in r_fact["Content-Disposition"]
    with ZipFile(io.BytesIO(b"".join(r_fact.streaming_content))) as zf:
        nombres = zf.namelist()
        assert any(n.startswith("facturas_proveedor/") for n in nombres)
        assert not any(n.startswith("otros_respaldos/") for n in nombres)
        assert not any("presupuesto_alfa" in n for n in nombres)
        assert not any("ticket_beta" in n for n in nombres)

    # Retrocompatibilidad: incluir=respaldos incluye tanto factura_proveedor como otros_respaldos
    r_legacy = c.post(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2026-10-01",
            "fecha_hasta": "2026-11-30",
            "organizacion": "tipo_documento",
            "incluir": ["respaldos"],
        },
    )
    assert r_legacy.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_legacy.streaming_content))) as zf:
        nombres = zf.namelist()
        assert any(n.startswith("facturas_proveedor/") for n in nombres)
        assert any(n.startswith("otros_respaldos/") for n in nombres)

        # Verificar indice.csv enriquecido + SPEC-013 + anti-Formula Injection
        csv_txt = zf.read("indice.csv").decode("utf-8-sig")
        assert "2850590940090418999999" not in csv_txt
        assert "secreto.alfa@example.test" not in csv_txt
        filas = list(csv.DictReader(io.StringIO(csv_txt), delimiter=";"))
        assert len(filas) == 3
        f1, f2, f3 = filas
        assert f1["proveedor"] == "'+Proveedor Alfa S.A."
        assert f1["cuit_proveedor"] == "30-70111222-3"
        assert f1["referencia_bancaria"] == "TRF-9001"
        assert f1["referencia_atp"] == "CERT-ATP-77"
        assert f1["tiene_comprobante_bancario"] == "Sí"
        assert f1["tiene_factura_proveedor"] == "Sí"
        assert f1["tiene_constancia_atp"] == "Sí"
        assert f1["faltantes_documentales"] == ""
        assert f1["concepto"].startswith("'=HYPERLINK")

        assert f2["tiene_factura_proveedor"] == "No"
        assert f2["tiene_constancia_atp"] == "No"
        assert "Factura de proveedor" in f2["faltantes_documentales"]
        assert "Constancia ATP" in f2["faltantes_documentales"]

        assert f3["tiene_constancia_atp"] == "No aplica"
        assert f3["faltantes_documentales"] == ""

        # Verificar resumen_rendicion.xlsx: totales ARS, anti-Formula Injection y sin CBU/correo
        wb = load_workbook(io.BytesIO(zf.read("resumen_rendicion.xlsx")))
        ws = wb.active
        todo_texto_xlsx = " ".join(
            str(celda.value)
            for fila in ws.iter_rows()
            for celda in fila
            if celda.value is not None
        )
        assert "2850590940090418999999" not in todo_texto_xlsx
        assert "secreto.alfa@example.test" not in todo_texto_xlsx

        # Fila 2 es sol_1
        assert ws.cell(row=2, column=8).value == "'+Proveedor Alfa S.A."
        assert ws.cell(row=2, column=10).value.startswith("'=HYPERLINK")
        assert ws.cell(row=2, column=13).number_format == "$ #,##0.00"

        # Fila de totales (fila 5: 1 header + 3 pagos + 1 totales)
        assert str(ws.cell(row=5, column=1).value).startswith("Totales")
        assert Decimal(str(ws.cell(row=5, column=13).value)) == Decimal("305000")
        assert Decimal(str(ws.cell(row=5, column=14).value)) == Decimal("14000")
        assert Decimal(str(ws.cell(row=5, column=15).value)) == Decimal("291000")


def test_descarga_zip_individual_permisos_csrf_y_contenido(settings, tmp_path):
    esc = _escenario_completo(settings, tmp_path)
    sol_1 = esc["sol_1"]
    sol_2 = esc["sol_2"]
    url_zip_1 = reverse("gastos:documentos_zip", kwargs={"pk": sol_1.pk})
    url_zip_2 = reverse("gastos:documentos_zip", kwargs={"pk": sol_2.pk})
    url_det_1 = reverse("gastos:detalle", kwargs={"pk": sol_1.pk})

    # Agregar documento rechazado y versión reemplazada para comprobar que no entran al ZIP
    doc_v1 = _guardar_doc(
        solicitud=sol_1,
        autor=esc["solicitante"],
        tipo=Documento.Tipo.ANEXO_SOLICITUD,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="anexo_v1.pdf",
    )
    _guardar_doc(
        solicitud=sol_1,
        autor=esc["solicitante"],
        tipo=Documento.Tipo.ANEXO_SOLICITUD,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="../trampa\\anexo_v2.pdf",
        reemplaza=doc_v1,
    )
    doc_rech = _guardar_doc(
        solicitud=sol_1,
        autor=esc["solicitante"],
        tipo=Documento.Tipo.TICKET_NO_FISCAL,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="ticket_rechazado.pdf",
    )
    RevisionDocumento.objects.create(
        documento=doc_rech,
        resultado=RevisionDocumento.Resultado.RECHAZADO,
        motivo="Borroso",
        actor=esc["operario"],
    )

    # 1. Sin documentos.recuperar_contenido (gastos_lectura): no ve botón y recibe 403 en POST
    c_lect = Client()
    c_lect.force_login(esc["solo_lectura"])
    r_det_lect = c_lect.get(url_det_1)
    assert r_det_lect.status_code == 200
    assert "Descargar documentos (ZIP)" not in r_det_lect.content.decode("utf-8")
    assert c_lect.post(url_zip_1).status_code == 403

    # 2. Actor sin visibilidad sobre sol_2 (solicitante ajeno): recibe 404
    c_sol = Client()
    c_sol.force_login(esc["solicitante"])
    assert c_sol.post(url_zip_2).status_code == 404

    # 3. Operario con CSRF habilitado: GET -> 405, POST sin CSRF -> 403, POST con CSRF -> 200 ZIP
    c_op = Client(enforce_csrf_checks=True)
    c_op.force_login(esc["operario"])
    r_det_op = c_op.get(url_det_1)
    assert r_det_op.status_code == 200
    assert "Descargar documentos (ZIP)" in r_det_op.content.decode("utf-8")
    assert c_op.get(url_zip_1).status_code == 405
    assert c_op.post(url_zip_1).status_code == 403

    token = c_op.cookies["csrftoken"].value
    r_zip = c_op.post(url_zip_1, HTTP_X_CSRFTOKEN=token)
    assert r_zip.status_code == 200
    assert r_zip["Content-Type"] == "application/zip"
    assert r_zip["X-Content-Type-Options"] == "nosniff"
    assert "private" in r_zip["Cache-Control"] and "no-store" in r_zip["Cache-Control"]
    assert f"gasto_{sol_1.pk}_documentos.zip" in r_zip["Content-Disposition"]

    with ZipFile(io.BytesIO(b"".join(r_zip.streaming_content))) as zf:
        nombres = zf.namelist()
        assert "indice.csv" in nombres
        # 5 vigentes no rechazados (banco + atp + factura + presupuesto + anexo_v2) + indice.csv
        assert len(nombres) == 6
        assert not any("anexo_v1" in n for n in nombres)
        assert not any("ticket_rechazado" in n for n in nombres)
        assert not any(".." in n or "\\" in n for n in nombres)

        csv_txt = zf.read("indice.csv").decode("utf-8-sig")
        assert "2850590940090418999999" not in csv_txt
        assert "secreto.alfa@example.test" not in csv_txt
        filas = list(csv.DictReader(io.StringIO(csv_txt), delimiter=";"))
        assert len(filas) == 5
        assert filas[0]["solicitud_id"] == str(sol_1.pk)

    # 4. Solicitud sin documentos vigentes: no muestra botón y POST redirige con aviso
    sol_vacia = crear_gasto_sintetico(
        solicitante=esc["operario"],
        centro_costo=esc["cc_a"],
        concepto="Sin archivos",
        monto_estimado=Decimal("1000.00"),
        estado=EstadoSolicitud.PRESENTADA,
    )
    r_det_vacia = c_op.get(reverse("gastos:detalle", kwargs={"pk": sol_vacia.pk}))
    assert r_det_vacia.status_code == 200
    assert "Descargar documentos (ZIP)" not in r_det_vacia.content.decode("utf-8")
    r_zip_vacia = c_op.post(
        reverse("gastos:documentos_zip", kwargs={"pk": sol_vacia.pk}),
        HTTP_X_CSRFTOKEN=token,
    )
    assert r_zip_vacia.status_code == 302


def test_modo_rango_ignora_anio_mes_inactivos_y_descarga_desde_anio_sin_pagos(settings, tmp_path):
    esc = _escenario_completo(settings, tmp_path)
    url_rend = reverse("gastos:rendicion_mensual")
    c = Client(enforce_csrf_checks=True)
    c.force_login(esc["operario"])

    # Rango que empieza en 2025 (año sin pagos) e incluye pagos de 2026, incluso con anio/mes ajenos
    r_get = c.get(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2025-11-01",
            "fecha_hasta": "2026-10-31",
            "anio": "2025",
            "mes": "99",
            "incluir": ["banco", "atp", "factura_proveedor", "otros_respaldos"],
        },
    )
    assert r_get.status_code == 200
    assert r_get.context["resumen"]["cantidad_pagos"] == 1
    html = r_get.content.decode("utf-8")
    assert 'name="fecha_desde" value="2025-11-01"' in html
    assert 'name="fecha_hasta" value="2026-10-31"' in html
    assert '<input type="hidden" name="anio"' not in html

    # Descarga POST posterior del mismo rango (aun si llegan anio/mes inactivos)
    token = c.cookies["csrftoken"].value
    r_post = c.post(
        url_rend,
        {
            "aplicar_filtros": "1",
            "modo_periodo": "rango",
            "fecha_desde": "2025-11-01",
            "fecha_hasta": "2026-10-31",
            "anio": "2025",
            "mes": "13",
            "incluir": ["banco", "atp", "factura_proveedor", "otros_respaldos"],
        },
        HTTP_X_CSRFTOKEN=token,
    )
    assert r_post.status_code == 200
    assert "rendicion_gastos_20251101_20261031.zip" in r_post["Content-Disposition"]
    with ZipFile(io.BytesIO(b"".join(r_post.streaming_content))) as zf:
        filas = list(
            csv.DictReader(io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";")
        )
        assert [f["solicitud_id"] for f in filas] == [str(esc["sol_1"].pk)]


def test_banco_y_atp_rechazados_reemplazados_y_fallo_recuperacion_coherente(settings, tmp_path):
    esc = _escenario_completo(settings, tmp_path)
    sol_1 = esc["sol_1"]
    pago_1 = PagoExterno.objects.get(solicitud=sol_1)
    operario = esc["operario"]

    # 1. Comprobante bancario con última revisión RECHAZADO (luego de un ACEPTADO previo)
    RevisionDocumento.objects.create(
        documento=pago_1.comprobante_bancario,
        resultado=RevisionDocumento.Resultado.RECHAZADO,
        motivo="Comprobante adulterado",
        actor=operario,
    )
    # 2. Constancia ATP reemplazada por fuera del pago (ya no es vigente)
    _guardar_doc(
        solicitud=sol_1,
        autor=operario,
        tipo=Documento.Tipo.CONSTANCIA_RETENCION_ATP,
        procedencia=Documento.Procedencia.EXTERNO_ATP,
        nombre="atp_alfa_v2.pdf",
        reemplaza=pago_1.constancia_atp,
    )

    c = Client()
    c.force_login(operario)
    url_rend = reverse("gastos:rendicion_mensual")
    url_zip_1 = reverse("gastos:documentos_zip", kwargs={"pk": sol_1.pk})

    # Vista previa marca banco y ATP como faltantes
    r_prev = c.get(url_rend, {"anio": 2026, "mes": 10})
    assert r_prev.status_code == 200
    fila_1 = r_prev.context["resumen"]["filas"][0]
    assert fila_1["tiene_comprobante_bancario"] is False
    assert fila_1["tiene_constancia_atp"] is False
    assert fila_1["estado_atp"] == "faltante"
    assert "Comprobante bancario" in fila_1["faltantes_documentales"]
    assert "Constancia ATP" in fila_1["faltantes_documentales"]

    # ZIP de rendición excluye banco rechazado y ATP reemplazada
    r_zip = c.post(url_rend, {"anio": 2026, "mes": 10})
    assert r_zip.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_zip.streaming_content))) as zf:
        nombres = zf.namelist()
        assert not any("banco_alfa" in n for n in nombres)
        assert not any("atp_alfa" in n for n in nombres)
        filas_csv = list(
            csv.DictReader(io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";")
        )
        assert filas_csv[0]["tiene_comprobante_bancario"] == "No"
        assert filas_csv[0]["tiene_constancia_atp"] == "No"
        assert "Comprobante bancario" in filas_csv[0]["faltantes_documentales"]
        assert "Constancia ATP" in filas_csv[0]["faltantes_documentales"]

    # ZIP individual también excluye banco rechazado y ATP reemplazada
    r_ind = c.post(url_zip_1)
    assert r_ind.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_ind.streaming_content))) as zf:
        nombres = zf.namelist()
        assert not any("banco_alfa" in n for n in nombres)
        assert not any("atp_alfa" in n for n in nombres)
        assert any("factura_alfa" in n for n in nombres)

    # 3. Fallo de recuperación en disco (sol_3): CSV y XLSX reflejan el faltante coherentemente
    sol_3 = esc["sol_3"]
    pago_3 = PagoExterno.objects.get(solicitud=sol_3)
    almacenamiento().delete(pago_3.comprobante_bancario.archivo)
    r_fail = c.post(
        url_rend,
        {
            "aplicar_filtros": "1",
            "anio": 2026,
            "mes": 11,
            "estado_documental": "completos",
            "incluir": ["banco", "atp", "factura_proveedor", "otros_respaldos"],
        },
    )
    assert r_fail.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_fail.streaming_content))) as zf:
        filas_csv = list(
            csv.DictReader(io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";")
        )
        assert len(filas_csv) == 1
        assert filas_csv[0]["solicitud_id"] == str(sol_3.pk)
        assert "No disponible:" in filas_csv[0]["observaciones"]
        assert filas_csv[0]["tiene_comprobante_bancario"] == "No"
        assert "Comprobante bancario" in filas_csv[0]["faltantes_documentales"]

        wb = load_workbook(io.BytesIO(zf.read("resumen_rendicion.xlsx")))
        ws = wb.active
        assert ws.cell(row=2, column=16).value == "No"
        assert "Comprobante bancario" in str(ws.cell(row=2, column=19).value)
        assert "No disponible:" in str(ws.cell(row=2, column=21).value)


def test_zip_individual_spec013_sin_pago_y_permiso_independiente_metadatos(settings, tmp_path):
    esc = _escenario_completo(settings, tmp_path)
    titular = esc["solicitante"]  # gastos_solicitante + documentos_aporte + documentos_descarga
    cooperadora_sin_meta = _usuario(
        "coop_sin_meta_267",
        "gastos_lectura",
        "documentos_descarga",
    )
    cooperadora_con_meta = _usuario(
        "coop_con_meta_267",
        "gastos_lectura",
        "documentos_descarga",
        "documentos_metadatos",
    )

    # Solicitud SIN pago registrado, con RevisionDatosTransferencia y documento revisado
    sol_sin_pago = crear_gasto_sintetico(
        solicitante=titular,
        centro_costo=esc["cc_a"],
        concepto="Equipamiento sin pago",
        monto_estimado=Decimal("45000.00"),
        estado=EstadoSolicitud.PRESENTADA,
    )
    RevisionDatosTransferencia.objects.create(
        solicitud=sol_sin_pago,
        numero_revision=1,
        titular_nombre="Proveedor Delta S.R.L.",
        identificacion="30-71999888-4",
        cbu_alias="2850590940090418777777",
        correo_comprobante="privado.delta@example.test",
        centro_costo="Lab Química",
        actor=titular,
    )
    doc_pres = _guardar_doc(
        solicitud=sol_sin_pago,
        autor=titular,
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="presupuesto_delta.pdf",
    )
    RevisionDocumento.objects.create(
        documento=doc_pres,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        actor=esc["operario"],
    )
    url_zip = reverse("gastos:documentos_zip", kwargs={"pk": sol_sin_pago.pk})

    # 1. Titular propio (sin pago y sin documentos_metadatos): ve proveedor/CUIT, NO CBU/correo,
    #    y NO recibe metadatos de revisión documental.
    c_tit = Client()
    c_tit.force_login(titular)
    r_tit = c_tit.post(url_zip)
    assert r_tit.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_tit.streaming_content))) as zf:
        csv_txt = zf.read("indice.csv").decode("utf-8-sig")
        assert "2850590940090418777777" not in csv_txt
        assert "privado.delta@example.test" not in csv_txt
        assert "Aceptado" not in csv_txt
        assert "Sin revisión" not in csv_txt
        filas = list(csv.DictReader(io.StringIO(csv_txt), delimiter=";"))
        assert len(filas) == 1
        assert filas[0]["proveedor"] == "Proveedor Delta S.R.L."
        assert filas[0]["cuit_proveedor"] == "30-71999888-4"
        assert filas[0]["fecha_pago"] == ""
        assert filas[0]["estado_revision"] == ""

    # 2. Cooperadora con consultar_todas + recuperar_contenido (sin registrar_pago ni metadatos):
    #    ve proveedor/CUIT incluso sin pago, nunca CBU/correo, y NO ve estado_revision.
    c_coop = Client()
    c_coop.force_login(cooperadora_sin_meta)
    r_coop = c_coop.post(url_zip)
    assert r_coop.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_coop.streaming_content))) as zf:
        csv_txt = zf.read("indice.csv").decode("utf-8-sig")
        assert "2850590940090418777777" not in csv_txt
        assert "privado.delta@example.test" not in csv_txt
        assert "Aceptado" not in csv_txt
        filas = list(csv.DictReader(io.StringIO(csv_txt), delimiter=";"))
        assert filas[0]["proveedor"] == "Proveedor Delta S.R.L."
        assert filas[0]["cuit_proveedor"] == "30-71999888-4"
        assert filas[0]["estado_revision"] == ""

    # 3. Cooperadora con documentos_metadatos: sí recibe estado_revision en indice.csv
    c_meta = Client()
    c_meta.force_login(cooperadora_con_meta)
    r_meta = c_meta.post(url_zip)
    assert r_meta.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_meta.streaming_content))) as zf:
        filas = list(
            csv.DictReader(io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";")
        )
        assert filas[0]["proveedor"] == "Proveedor Delta S.R.L."
        assert filas[0]["estado_revision"] == "Aceptado"


@pytest.mark.django_db(transaction=True)
def test_issue267_auditoria_visual_tres_vistas_y_sin_js(live_server, settings, tmp_path):
    from tests.test_ola2c_a_browser import (
        _cookie_sesion,
        _crear_contexto,
        _lanzar_navegador,
        sync_playwright,
    )

    esc = _escenario_completo(settings, tmp_path)
    sesion = _cookie_sesion(esc["operario"])
    url_bandeja = live_server.url + reverse("gastos:lista")
    url_rend = (
        live_server.url
        + reverse("gastos:rendicion_mensual")
        + "?desde=bandeja&modo_periodo=rango&fecha_desde=2026-10-01&fecha_hasta=2026-11-30"
    )
    url_det = live_server.url + reverse("gastos:detalle", kwargs={"pk": esc["sol_1"].pk})

    with sync_playwright() as playwright:
        browser = _lanzar_navegador(playwright)
        sin_desborde = (
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        )
        for ancho, alto in ((1280, 800), (390, 844)):
            ctx = _crear_contexto(
                browser,
                live_server,
                sesion,
                width=ancho,
                height=alto,
                color_scheme="light",
            )
            try:
                page = ctx.new_page()
                errores = []
                page.on("pageerror", lambda err, lista=errores: lista.append(err))

                # 1. /gastos/
                resp = page.goto(url_bandeja)
                assert resp and resp.status == 200
                assert page.evaluate(sin_desborde), ("bandeja", ancho)
                assert page.get_by_role("link", name="Rendición contable (ZIP)").is_visible()

                # 2. /gastos/reportes/rendicion-mensual/
                resp = page.goto(url_rend)
                assert resp and resp.status == 200
                assert page.evaluate(sin_desborde), ("rendicion", ancho)
                assert page.get_by_role("link", name="Volver a Solicitudes de gasto").is_visible()
                assert page.locator("#rendicion-cantidad-completos").inner_text() == "2"
                assert page.locator("#rendicion-cantidad-faltantes").inner_text() == "1"

                # 3. /gastos/<id>/
                resp = page.goto(url_det)
                assert resp and resp.status == 200
                assert page.evaluate(sin_desborde), ("detalle", ancho)
                assert page.get_by_role("button", name="Descargar documentos (ZIP)").is_visible()
                assert errores == []
            finally:
                ctx.close()

        # Chequeo rápido sin JS de rendicion_mensual (rango + filtro faltantes)
        ctx_nojs = _crear_contexto(
            browser,
            live_server,
            sesion,
            width=1280,
            height=800,
            color_scheme="light",
            java_script_enabled=False,
        )
        try:
            page = ctx_nojs.new_page()
            page.goto(url_bandeja)
            page.get_by_role("link", name="Rendición contable (ZIP)").click()
            assert page.evaluate(sin_desborde)
            page.get_by_label("Tipo de período").select_option("rango")
            page.get_by_label("Desde").fill("2026-10-01")
            page.get_by_label("Hasta").fill("2026-11-30")
            page.get_by_text("Filtros contables y opciones del paquete").click()
            page.get_by_label("Estado documental").select_option("con_faltantes")
            page.get_by_role("button", name="Consultar período").click()
            assert page.locator("#rendicion-cantidad-pagos").inner_text() == "1"
            assert page.locator("#rendicion-cantidad-faltantes").inner_text() == "1"
            assert page.get_by_role("link", name="Volver a Solicitudes de gasto").is_visible()
        finally:
            ctx_nojs.close()
            browser.close()
