"""Pruebas de integración PostgreSQL para Centro de Lotes Xubio y exportación Excel (#255)."""

from __future__ import annotations

import io
import zipfile
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import openpyxl
import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connections
from django.test import Client
from django.urls import reverse

from facturacion.choices import CondicionIVA
from facturacion.comprobantes import registrar_comprobante
from facturacion.lotes_xubio import (
    cancelar_lote_xubio,
    crear_lote_excel,
    previsualizar_lote_excel,
    solicitudes_aptas_exportacion,
)
from facturacion.models import (
    EstadoItemLoteXubio,
    EstadoLoteXubio,
    ItemLoteExportacionXubio,
    LoteExportacionXubio,
)
from facturacion.workflow import (
    ConflictoConcurrenciaError,
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from facturacion.xubio_excel import ENCABEZADOS_CLIENTES
from tests.facturacion.test_cierre import cobro

pytestmark = pytest.mark.django_db(transaction=True)

CUIT_EMISOR = "30700000997"
CUIT_A = "30712345671"
CUIT_B = "30700000016"
PDF_BYTES = b"%PDF-1.7\nRespaldo sintetico\n%%EOF"


def _presentar(escenario, datos, **overrides):
    payload = {**datos, **overrides}
    archivo = None
    if payload.get("presento_comprobante_pago"):
        if "modalidad_cobro" not in overrides:
            payload["modalidad_cobro"] = "BNA_COMUN"
        payload.setdefault("fecha_operacion_declarada", "2026-12-18")
        payload.setdefault("numero_operacion_declarado", "OP-DEC-01")
        payload.setdefault("importe_operacion_declarado", payload["importe_factura"])
        archivo = SimpleUploadedFile("pago.pdf", PDF_BYTES, content_type="application/pdf")
    return presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=payload,
        token_presentacion=emitir_token(escenario.actores["a"]),
        archivo_comprobante=archivo,
    )


def _params_base(**overrides):
    base = {
        "etiqueta": "Lote Integración",
        "fecha_comprobante": "2026-12-20",
        "fecha_vencimiento": "2026-12-20",
        "letra": "C",
        "punto_venta": "00001",
        "numero_inicial": "",
        "producto_default": "Servicios Cooperadora",
        "modo_iva": "EXENTO_SIN_IVA",
        "alicuota_iva": "21",
        "cuenta_contable_clientes": "Deudores por Venta",
        "incluir_centro_costo": "on",
    }
    base.update(overrides)
    return base


def test_cola_elegibles_filtros_y_pago_inicial_sin_confirmar(escenario, datos, settings):
    settings.XUBIO_ENABLED = False
    sol_normal = _presentar(
        escenario, datos, cuit_receptor=CUIT_A, nombre_receptor="Alpha SA", centro_costo="GISTAQ"
    )
    sol_con_pago_declarado = _presentar(
        escenario,
        datos,
        cuit_receptor=CUIT_B,
        nombre_receptor="Beta SRL",
        centro_costo="SEU",
        producto_servicio="HONORARIOS",
        presento_comprobante_pago=True,
    )
    sol_observada = _presentar(escenario, datos, nombre_receptor="Gamma Obs")
    observar_solicitud_facturacion(
        actor=escenario.actores["o"],
        numero_publico=sol_observada.pk,
        motivo="Corregir detalle.",
        version_esperada=sol_observada.version_concurrencia,
    )
    sol_facturada = _presentar(escenario, datos, nombre_receptor="Delta Facturada")
    registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=sol_facturada.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": 1,
            "numero": 100,
            "fecha_emision": "2026-12-19",
            "importe": "100.25",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=None,
    )

    cola = list(solicitudes_aptas_exportacion(escenario.actores["o"]))
    ids_cola = {s.pk for s in cola}
    assert ids_cola == {sol_normal.pk, sol_con_pago_declarado.pk}

    por_pk = {s.pk: s for s in cola}
    assert por_pk[sol_normal.pk].pago_inicial_sin_confirmar is False
    assert por_pk[sol_con_pago_declarado.pk].pago_inicial_sin_confirmar is True

    # Filtros por centro de costo, producto, búsqueda y solo_cobro_confirmado
    assert [
        s.pk
        for s in solicitudes_aptas_exportacion(escenario.actores["o"], {"centro_costo": "SEU"})
    ] == [sol_con_pago_declarado.pk]
    assert [
        s.pk
        for s in solicitudes_aptas_exportacion(
            escenario.actores["o"], {"producto_servicio": "HONORARIOS"}
        )
    ] == [sol_con_pago_declarado.pk]
    assert [
        s.pk
        for s in solicitudes_aptas_exportacion(
            escenario.actores["o"], {"q": f"#{sol_normal.pk}"}
        )
    ] == [sol_normal.pk]
    assert (
        list(
            solicitudes_aptas_exportacion(
                escenario.actores["o"], {"solo_cobro_confirmado": True}
            )
        )
        == []
    )

    # Confirmar cobro sobre sol_con_pago_declarado limpia pago_inicial_sin_confirmar
    cobro(escenario, sol_con_pago_declarado, importe="100.25", operacion="COB-CONF-1")
    filtradas_cobro = list(
        solicitudes_aptas_exportacion(escenario.actores["o"], {"solo_cobro_confirmado": True})
    )
    assert [s.pk for s in filtradas_cobro] == [sol_con_pago_declarado.pk]
    assert filtradas_cobro[0].pago_inicial_sin_confirmar is False


def test_creacion_atomica_constraint_antiduplicado_redescarga_y_cancelacion(
    escenario, datos, settings
):
    settings.XUBIO_ENABLED = False
    settings.XUBIO_MAPEO_CENTROS_COSTO_JSON = {"GISTAQ": "CC GISTAQ"}

    sol_1 = _presentar(
        escenario,
        datos,
        cuit_receptor=CUIT_A,
        nombre_receptor="Organización Uno S.A.",
        importe_factura="1500.00",
    )
    sol_2 = _presentar(
        escenario,
        datos,
        cuit_receptor=CUIT_A,
        nombre_receptor="ORGANIZACION UNO SA",
        importe_factura="2500.00",
    )
    sol_3 = _presentar(
        escenario,
        datos,
        cuit_receptor=CUIT_B,
        nombre_receptor="Cliente Dos SRL",
        condicion_iva=CondicionIVA.IVA_SUJETO_EXENTO,
        importe_factura="3000.00",
    )

    prev = previsualizar_lote_excel(
        escenario.actores["o"], [sol_1.pk, sol_2.pk, sol_3.pk], _params_base()
    )
    assert prev.puede_confirmar is True
    assert prev.clientes_unicos == 2
    assert prev.total_ars == Decimal("7000.00")
    assert len(prev.con_advertencias) == 2
    assert len(prev.listas) == 1

    lote = crear_lote_excel(
        escenario.actores["o"], [sol_1.pk, sol_2.pk, sol_3.pk], _params_base()
    )
    assert lote.estado == EstadoLoteXubio.PENDIENTE_CONCILIACION
    assert lote.codigo_visible == f"LOTE-XUB-{lote.pk:04d}"
    items = list(lote.items.order_by("numero_control"))
    assert len(items) == 3
    assert [it.numero_control for it in items] == [1, 2, 3]
    assert [it.marca_conciliacion for it in items] == [
        f"COOP-SOL-{sol_1.pk}",
        f"COOP-SOL-{sol_2.pk}",
        f"COOP-SOL-{sol_3.pk}",
    ]
    assert items[0].nombre_cliente_canonico == items[1].nombre_cliente_canonico
    assert items[0].centro_costo_xubio == "CC GISTAQ"

    # Salen de la cola elegible
    assert list(solicitudes_aptas_exportacion(escenario.actores["o"])) == []

    # ORM prohíbe delete()
    with pytest.raises(IntegrityError):
        lote.delete()
    with pytest.raises(IntegrityError):
        items[0].delete()

    # Re-incluir una solicitud pendiente en otro lote falla con ConflictoConcurrenciaError (409)
    with pytest.raises(ConflictoConcurrenciaError):
        crear_lote_excel(escenario.actores["o"], [sol_1.pk], _params_base())

    # La restricción SQL parcial uq_xubio_item_lote_solicitud_pendiente bloquea inserción directa
    otro_lote = LoteExportacionXubio.objects.create(
        actor=escenario.usuarios["o"],
        parametros_json=_params_base(),
    )
    with pytest.raises(IntegrityError) as exc_sql:
        ItemLoteExportacionXubio.objects.create(
            lote=otro_lote,
            solicitud=sol_1,
            numero_control=1,
            marca_conciliacion=f"COOP-SOL-{sol_1.pk}",
            nombre_cliente_canonico="Duplicado",
            cuit_receptor=CUIT_A,
            condicion_iva_xubio="Responsable Inscripto",
            email_cliente="dup@ejemplo.invalid",
            producto_xubio="Servicios",
            importe_exportado=Decimal("1500.00"),
            detalle_exportado="Duplicado",
            estado=EstadoItemLoteXubio.PENDIENTE,
        )
    assert "uq_xubio_item_lote_solicitud_pendiente" in str(exc_sql.value)

    # Re-descarga HTTP idempotente con XUBIO_ENABLED=False
    client = Client()
    client.force_login(escenario.usuarios["o"])
    url_zip = reverse("facturacion:xubio_lote_descargar", kwargs={"lote_id": lote.pk})
    r1 = client.get(url_zip)
    r2 = client.get(url_zip)
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.content == r2.content
    assert r1["Content-Type"] == "application/zip"
    assert "attachment;" in r1["Content-Disposition"]
    assert r1["X-Content-Type-Options"] == "nosniff"
    assert LoteExportacionXubio.objects.count() == 2  # No creó lotes nuevos al descargar

    with zipfile.ZipFile(io.BytesIO(r1.content), "r") as zf:
        assert set(zf.namelist()) == {
            "clientes_xubio.xlsx",
            "facturas_xubio.xls",
            "INSTRUCCIONES_IMPORTACION.txt",
        }
        wb = openpyxl.load_workbook(io.BytesIO(zf.read("clientes_xubio.xlsx")))
        ws = wb["Clientes"]
        assert tuple(ws.cell(row=1, column=c).value for c in range(1, 19)) == ENCABEZADOS_CLIENTES
        assert ws.max_row == 3  # 2 clientes únicos deduplicados por CUIT

    # Cancelación sin motivo falla con ValidationError
    with pytest.raises(ValidationError):
        cancelar_lote_xubio(escenario.actores["o"], lote.pk, item_id=items[2].pk, motivo="   ")

    # Cancelación parcial de sol_3: libera sol_3 a la cola; sol_1 y sol_2 siguen reservadas
    cancelar_lote_xubio(
        escenario.actores["o"],
        lote.pk,
        item_id=items[2].pk,
        motivo="Se posterga emisión de Cliente Dos.",
    )
    lote.refresh_from_db()
    assert lote.estado == EstadoLoteXubio.PENDIENTE_CONCILIACION
    assert [s.pk for s in solicitudes_aptas_exportacion(escenario.actores["o"])] == [sol_3.pk]

    # sol_3 puede ingresar en un lote nuevo ahora que fue cancelado su ítem anterior
    lote_nuevo = crear_lote_excel(escenario.actores["o"], [sol_3.pk], _params_base())
    assert lote_nuevo.items.count() == 1

    # Cancelación total del lote original libera sol_1 y sol_2 y marca lote CANCELADO
    cancelar_lote_xubio(
        escenario.actores["o"],
        lote.pk,
        motivo="Lote reemplazado por ajuste de fecha.",
    )
    lote.refresh_from_db()
    assert lote.estado == EstadoLoteXubio.CANCELADO
    assert lote.actor_cancelacion_id == escenario.usuarios["o"].pk
    assert lote.fecha_cancelacion is not None
    assert {s.pk for s in solicitudes_aptas_exportacion(escenario.actores["o"])} == {
        sol_1.pk,
        sol_2.pk,
    }
    # Descargar un lote totalmente cancelado devuelve 409
    assert client.get(url_zip).status_code == 409


def test_concurrencia_real_creacion_lotes_solo_uno_gana(escenario, datos, settings):
    settings.XUBIO_ENABLED = False
    sol = _presentar(escenario, datos, importe_factura="500.00")
    barrera = Barrier(2)

    def _intentar():
        connections.close_all()
        barrera.wait(timeout=10)
        try:
            lote = crear_lote_excel(escenario.actores["o"], [sol.pk], _params_base())
            return ("OK", lote.pk)
        except ConflictoConcurrenciaError:
            return ("CONFLICTO", None)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        resultados = list(pool.map(lambda _: _intentar(), range(2)))

    estados = sorted(r[0] for r in resultados)
    assert estados == ["CONFLICTO", "OK"]
    assert ItemLoteExportacionXubio.objects.filter(
        solicitud=sol, estado=EstadoItemLoteXubio.PENDIENTE
    ).count() == 1


def test_permisos_y_flujo_http_con_xubio_deshabilitado(escenario, datos, settings):
    settings.XUBIO_ENABLED = False
    sol = _presentar(escenario, datos, importe_factura="950.00")
    lote = crear_lote_excel(escenario.actores["o"], [sol.pk], _params_base())

    url_lista = reverse("facturacion:lista")
    url_centro = reverse("facturacion:xubio_lotes")
    url_detalle = reverse("facturacion:xubio_lote_detalle", kwargs={"lote_id": lote.pk})
    url_zip = reverse("facturacion:xubio_lote_descargar", kwargs={"lote_id": lote.pk})
    url_cancelar = reverse("facturacion:xubio_lote_cancelar", kwargs={"lote_id": lote.pk})

    # Solicitante y lector: 403 en todas las rutas de lotes y sin botón en /facturacion/
    for clave in ("a", "l"):
        cli = Client()
        cli.force_login(escenario.usuarios[clave])
        resp_lista = cli.get(url_lista)
        assert resp_lista.status_code == 200
        assert "Xubio y lotes" not in resp_lista.content.decode()
        assert cli.get(url_centro).status_code == 403
        assert cli.post(url_centro, {"accion": "previsualizar"}).status_code == 403
        assert cli.get(url_detalle).status_code == 403
        assert cli.get(url_zip).status_code == 403
        assert cli.post(url_cancelar, {"motivo": "Intento no autorizado"}).status_code == 403
        with pytest.raises(PermissionDenied):
            solicitudes_aptas_exportacion(escenario.actores[clave])

    # Operador con XUBIO_ENABLED=False: ve botón y completa flujo HTTP (preview -> crear -> detalle)
    sol_2 = _presentar(escenario, datos, cuit_receptor=CUIT_B, importe_factura="1200.00")
    cli_op = Client()
    cli_op.force_login(escenario.usuarios["o"])

    resp_lista_op = cli_op.get(url_lista)
    assert resp_lista_op.status_code == 200
    assert "Xubio y lotes" in resp_lista_op.content.decode()

    resp_prev = cli_op.post(
        url_centro,
        {"accion": "previsualizar", "solicitud_ids": [str(sol_2.pk)], **_params_base()},
    )
    assert resp_prev.status_code == 200
    assert "Crear lote y descargar ZIP" in resp_prev.content.decode()

    resp_crear = cli_op.post(
        url_centro,
        {"accion": "confirmar", "solicitud_ids": [str(sol_2.pk)], **_params_base()},
    )
    assert resp_crear.status_code == 302
    assert "/facturacion/xubio/lotes/" in resp_crear["Location"]

    # Reenvío del mismo POST confirma 409 por solicitud ya reservada
    resp_dup = cli_op.post(
        url_centro,
        {"accion": "confirmar", "solicitud_ids": [str(sol_2.pk)], **_params_base()},
    )
    assert resp_dup.status_code == 409

    # Cancelar vía HTTP sin motivo devuelve 400; con motivo redirige 302
    resp_sin_motivo = cli_op.post(url_cancelar, {"motivo": ""})
    assert resp_sin_motivo.status_code == 400
    resp_ok_cancel = cli_op.post(url_cancelar, {"motivo": "Error en fecha de comprobante"})
    assert resp_ok_cancel.status_code == 302


def test_homonimos_filtro_condicion_iva_y_parametros_en_details_fiscal(escenario, datos, settings):
    from tests.facturacion.test_lotes_xubio_unit import _leer_xls_biff8

    settings.XUBIO_ENABLED = False
    settings.XUBIO_EXPORT_PRODUCTO_DEFAULT = "Servicios Cooperadora"
    settings.XUBIO_MAPEO_PRODUCTOS_JSON = {}

    sol_ri = _presentar(
        escenario,
        datos,
        cuit_receptor=CUIT_A,
        nombre_receptor="Entidad Común SRL",
        condicion_iva=CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        importe_factura="100000.00",
    )
    sol_cf = _presentar(
        escenario,
        datos,
        cuit_receptor=CUIT_B,
        nombre_receptor="entidad común srl",
        condicion_iva=CondicionIVA.CONSUMIDOR_FINAL,
        importe_factura="50000.00",
    )

    # Filtro por condición IVA en servicio y HTTP GET
    assert [
        s.pk
        for s in solicitudes_aptas_exportacion(
            escenario.actores["o"], {"condicion_iva": CondicionIVA.CONSUMIDOR_FINAL}
        )
    ] == [sol_cf.pk]

    cli_op = Client()
    cli_op.force_login(escenario.usuarios["o"])
    url_centro = reverse("facturacion:xubio_lotes")

    resp_get = cli_op.get(url_centro, {"condicion_iva": CondicionIVA.CONSUMIDOR_FINAL})
    assert resp_get.status_code == 200
    html_get = resp_get.content.decode()
    assert f"#{sol_cf.pk}" in html_get
    assert f"#{sol_ri.pk}" not in html_get
    # Con producto_default configurado, el bloque fiscal <details> inicia cerrado
    assert '<details class="ui-details fac-lote-fiscal-details">' in html_get
    assert '<details class="ui-details fac-lote-fiscal-details" open>' not in html_get

    # Sin producto_default ni mapeo JSON, el bloque fiscal <details> se abre automáticamente
    settings.XUBIO_EXPORT_PRODUCTO_DEFAULT = ""
    resp_sin_prod = cli_op.get(url_centro)
    assert resp_sin_prod.status_code == 200
    assert (
        '<details class="ui-details fac-lote-fiscal-details" open>'
        in resp_sin_prod.content.decode()
    )

    # Creación real con homónimos y parámetros fiscales de Factura B (precio final)
    params_b = _params_base(letra="B", modo_iva="GRAVADO_PRECIO_FINAL")
    resp_prev = cli_op.post(
        url_centro,
        {
            "accion": "previsualizar",
            "solicitud_ids": [str(sol_ri.pk), str(sol_cf.pk)],
            **params_b,
        },
    )
    assert resp_prev.status_code == 200
    html_prev = resp_prev.content.decode()
    assert "Homónimos detectados" in html_prev
    assert "Entidad Común SRL (30-71234567-1)" in html_prev
    assert "entidad común srl (30-70000001-6)" in html_prev
    assert "Factura A" in html_prev  # guardrail B + RI

    resp_conf = cli_op.post(
        url_centro,
        {
            "accion": "confirmar",
            "solicitud_ids": [str(sol_ri.pk), str(sol_cf.pk)],
            **params_b,
        },
    )
    assert resp_conf.status_code == 302
    lote = LoteExportacionXubio.objects.order_by("-pk").first()
    assert lote is not None

    resp_zip = cli_op.get(reverse("facturacion:xubio_lote_descargar", kwargs={"lote_id": lote.pk}))
    assert resp_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp_zip.content), "r") as zf:
        wb = openpyxl.load_workbook(io.BytesIO(zf.read("clientes_xubio.xlsx")))
        ws = wb["Clientes"]
        assert ws.max_row == 3
        assert ws.cell(row=2, column=1).value == "Entidad Común SRL (30-71234567-1)"
        assert ws.cell(row=3, column=1).value == "entidad común srl (30-70000001-6)"

        _, celdas, _ = _leer_xls_biff8(zf.read("facturas_xubio.xls"))
        assert celdas[(1, 1)] == "Entidad Común SRL (30-71234567-1)"
        assert celdas[(3, 1)] == "entidad común srl (30-70000001-6)"
        assert celdas[(2, 14)] == 100000.0
        assert celdas[(2, 16)] == 100000.0
        assert celdas[(2, 17)] == 0.0
