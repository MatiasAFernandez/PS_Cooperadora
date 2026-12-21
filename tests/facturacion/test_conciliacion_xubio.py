"""Pruebas de integración PostgreSQL para Conciliación Masiva Xubio (#256).

Cubren:
- Modo API: emparejamiento por [COOP-SOL-<id>] y externalId, descarga masiva de PDFs privados
  en `documentos`, aislamiento de fallo de 1 PDF (`PENDIENTE_REINTENTO`) sin abortar la tanda,
  sincronización de `YA_VINCULADA` y actualización de `ItemLoteExportacionXubio` /
  `LoteExportacionXubio` (`CONCILIADO_PARCIAL` -> `CONCILIADO`).
- Modo CSV con `XUBIO_ENABLED=False`: referencias sin PDF compatibles con SPEC-018 / 0023 /
  SPEC-007 y actualización de lote + flujo HTTP completo.
- Cambios concurrentes (`OBSERVADA` / `ANULADA`), diferencia de importe (bloqueada sin motivo,
  aprobada con motivo), colisión en otra solicitud y denegación de permisos (`403`).
"""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.urls import reverse

from documentos.models import Documento
from documentos.revision import estado_revision_vigente
from facturacion.comprobantes import registrar_comprobante
from facturacion.conciliacion_xubio import (
    CLASIFICACION_ADVERTENCIA,
    CLASIFICACION_BLOQUEADA,
    CLASIFICACION_LISTA,
    CLASIFICACION_YA_VINCULADA,
    ESTADO_RESULTADO_ERROR,
    ESTADO_RESULTADO_VINCULADA,
    ESTADO_RESULTADO_YA_VINCULADA,
    SeleccionConciliacionApi,
    SeleccionConciliacionCsv,
    ejecutar_conciliacion_api,
    ejecutar_conciliacion_csv,
    previsualizar_conciliacion_api,
    previsualizar_conciliacion_csv,
)
from facturacion.integraciones.xubio import (
    PdfDescargadoXubio,
    XubioConfig,
    XubioNoDisponibleError,
)
from facturacion.lotes_xubio import crear_lote_excel
from facturacion.models import (
    ComprobanteExterno,
    EstadoItemLoteXubio,
    EstadoLoteXubio,
    ItemLoteExportacionXubio,
    VinculoComprobanteXubio,
)
from facturacion.seguimiento import diagnostico
from facturacion.views_conciliacion_xubio import ConciliarXubioView
from facturacion.views_xubio import ReintentarPdfXubioView
from facturacion.vinculacion_xubio import confirmar_vinculacion_xubio
from facturacion.workflow import (
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from tests.facturacion.test_cierre import cobro, resolver

pytestmark = pytest.mark.django_db(transaction=True)

CUIT_EMISOR = "30700000997"
CUIT_A = "30712345671"
CUIT_A_GUIONES = "30-71234567-1"
CUIT_B = "30700000016"
CUIT_B_GUIONES = "30-70000001-6"
EMPRESA_ID = "EMP_DEMO_01"
PDF_BYTES = b"%PDF-1.7\nFactura conciliacion masiva Xubio\n%%EOF"
CSV_HEADERS = (
    "NUMERODOCUMENTO;TIPOFACTURA;FECHA;IMPORTETOTAL;MONEDA;DESCRIPCION;ORGANIZACIONNOMBRE"
)


def _pdf_descargado(contenido: bytes = PDF_BYTES) -> PdfDescargadoXubio:
    return PdfDescargadoXubio(
        contenido=contenido,
        sha256=hashlib.sha256(contenido).hexdigest(),
        tamano_bytes=len(contenido),
        content_type="application/pdf",
    )


def _config_xubio(settings, *, permitir_sin_cae: bool = False) -> XubioConfig:
    settings.XUBIO_ENABLED = True
    settings.XUBIO_EMPRESA_ID = EMPRESA_ID
    settings.XUBIO_CUIT_EMISOR = CUIT_EMISOR
    settings.XUBIO_CLIENT_ID = "cid-sintetico"
    settings.XUBIO_CLIENT_SECRET = "csec-sintetico"
    settings.XUBIO_PERMITIR_SIN_CAE = permitir_sin_cae
    return XubioConfig(
        enabled=True,
        api_base_url="https://xubio.com/API/1.1",
        allowed_hosts=("xubio.com", "main.xubio.com"),
        client_id="cid-sintetico",
        client_secret="csec-sintetico",
        empresa_id=EMPRESA_ID,
        cuit_emisor=CUIT_EMISOR,
        timeout_seconds=20,
        permitir_sin_cae=permitir_sin_cae,
    )


def _payload_venta(
    *,
    transaccion_id: int,
    numero_doc: str,
    importe: Decimal,
    descripcion: str = "",
    external_id: str | None = None,
    cuit_cliente: str | None = CUIT_A_GUIONES,
    fecha: str = "2026-12-18",
    tipo: int = 1,
    cae: str | None = "76500000000123",
) -> dict[str, Any]:
    cliente: dict[str, Any] = {
        "ID": 500 + (transaccion_id % 100),
        "nombre": "Organización Demo S.A.",
        "categoriaFiscal": {"ID": 1, "nombre": "Responsable Inscripto", "codigo": "RI"},
    }
    if cuit_cliente is not None:
        cliente["CUIT"] = cuit_cliente
        cliente["identificacionTributaria"] = {"codigo": "80", "nombre": "CUIT"}
    else:
        cliente["identificacionTributaria"] = {"codigo": "99", "nombre": "Sin identificar"}

    return {
        "transaccionid": transaccion_id,
        "tipo": tipo,
        "numeroDocumento": numero_doc,
        "fecha": fecha,
        "importetotal": importe,
        "moneda": {"ID": -2, "nombre": "Pesos Argentinos", "codigo": "PESOS_ARGENTINOS"},
        "puntoVenta": {"ID": 14, "nombre": "PV 00004", "factElectronicaConXB": 1},
        "cliente": cliente,
        "CAE": cae,
        "fechaVtoCae": "2026-12-28" if cae else None,
        "descripcion": descripcion,
        "externalId": external_id if external_id is not None else f"EXT-{transaccion_id}",
    }


class ClienteXubioMasivoFalso:
    """Doble de Xubio que valida cero HTTP en transacciones SQL y permite fallos por tx_id."""

    def __init__(
        self,
        config: XubioConfig,
        *,
        comprobantes: dict[int, dict[str, Any]],
        pdf_por_tx: dict[int, PdfDescargadoXubio | Exception] | None = None,
    ) -> None:
        self.config = config
        self.comprobantes = dict(comprobantes)
        self.pdf_por_tx = dict(pdf_por_tx or {})
        self.llamadas: list[tuple[str, Any]] = []

    def _afirmar_fuera_de_transaccion(self, metodo: str) -> None:
        assert not connection.in_atomic_block, (
            f"Llamada HTTP ({metodo}) prohibida dentro de transacción SQL abierta."
        )

    def listar_comprobantes_venta(self, fecha_desde=None, fecha_hasta=None):
        self._afirmar_fuera_de_transaccion("listar_comprobantes_venta")
        self.llamadas.append(("listar_comprobantes_venta", (fecha_desde, fecha_hasta)))
        return [dict(v) for v in self.comprobantes.values()]

    def listar_puntos_venta(self):
        self._afirmar_fuera_de_transaccion("listar_puntos_venta")
        self.llamadas.append(("listar_puntos_venta", None))
        return [
            {
                "puntoVentaId": 14,
                "nombre": "PV 00004",
                "puntoVenta": "00004",
                "factElectronicaConXB": 1,
            }
        ]

    def obtener_comprobante_venta(self, transaccion_id: int):
        self._afirmar_fuera_de_transaccion("obtener_comprobante_venta")
        self.llamadas.append(("obtener_comprobante_venta", transaccion_id))
        return dict(self.comprobantes[transaccion_id])

    def obtener_cliente(self, cliente_id: int):
        self._afirmar_fuera_de_transaccion("obtener_cliente")
        self.llamadas.append(("obtener_cliente", cliente_id))
        return {
            "cliente_id": cliente_id,
            "nombre": "Cliente Demo",
            "CUIT": CUIT_A_GUIONES,
            "identificacionTributaria": {"codigo": "80", "nombre": "CUIT"},
        }

    def descargar_pdf_comprobante(self, transaccion_id: int, tipo_impresion: int = 1):
        self._afirmar_fuera_de_transaccion("descargar_pdf_comprobante")
        self.llamadas.append(("descargar_pdf_comprobante", transaccion_id))
        res = self.pdf_por_tx.get(transaccion_id, _pdf_descargado())
        if isinstance(res, Exception):
            raise res
        return res


def _presentar(escenario, datos, **overrides):
    return presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos={**datos, **overrides},
        token_presentacion=emitir_token(escenario.actores["a"]),
    )


def _crear_lote(escenario, solicitudes):
    return crear_lote_excel(
        escenario.actores["o"],
        [s.pk for s in solicitudes],
        {
            "etiqueta": "Lote Conciliación",
            "fecha_comprobante": "2026-12-18",
            "fecha_vencimiento": "2026-12-18",
            "letra": "C",
            "punto_venta": "00004",
            "producto_default": "Servicios Cooperadora",
            "modo_iva": "EXENTO_SIN_IVA",
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
        },
    )


# --- 1. Conciliación masiva API: PDFs, aislamiento de fallo PDF, externalId y lote ---


def test_conciliacion_masiva_api_pdfs_aisla_fallo_pdf_y_actualiza_lote(
    escenario, datos, settings, monkeypatch
):
    cfg = _config_xubio(settings)
    sol_1 = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="18500.00")
    sol_2 = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="25000.00")
    sol_3 = _presentar(escenario, datos, cuit_receptor=CUIT_B, importe_factura="32000.00")
    lote = _crear_lote(escenario, [sol_1, sol_2, sol_3])

    cliente = ClienteXubioMasivoFalso(
        cfg,
        comprobantes={
            9002001: _payload_venta(
                transaccion_id=9002001,
                numero_doc="C-00004-00000201",
                importe=Decimal("18500.00"),
                descripcion=f"[COOP-SOL-{sol_1.pk}] Lote Conciliación",
                cuit_cliente=CUIT_A_GUIONES,
            ),
            9002002: _payload_venta(
                transaccion_id=9002002,
                numero_doc="C-00004-00000202",
                importe=Decimal("25000.00"),
                descripcion=f"[COOP-SOL-{sol_2.pk}] Lote Conciliación",
                cuit_cliente=CUIT_A_GUIONES,
            ),
            # sol_3 emparejada por externalId == clave_idempotencia (sin marca en descripcion)
            9002003: _payload_venta(
                transaccion_id=9002003,
                numero_doc="C-00004-00000203",
                importe=Decimal("32000.00"),
                descripcion="Sin marca textual",
                external_id=str(sol_3.clave_idempotencia),
                cuit_cliente=CUIT_B_GUIONES,
            ),
        },
        pdf_por_tx={
            9002001: _pdf_descargado(),
            9002002: XubioNoDisponibleError("Timeout 504 al descargar PDF de 9002002."),
            9002003: _pdf_descargado(),
        },
    )

    prev = previsualizar_conciliacion_api(
        escenario.actores["o"],
        fecha_desde="2026-12-01",
        fecha_hasta="2026-12-20",
        lote_id=lote.pk,
        cliente=cliente,
    )
    assert len(prev.listas) == 3
    assert len(prev.bloqueadas) == 0
    por_sol = {it.solicitud_id: it for it in prev.items}
    assert por_sol[sol_1.pk].origen_emparejamiento == "MARCA"
    assert por_sol[sol_3.pk].origen_emparejamiento == "EXTERNAL_ID"

    # Ejecutar primero sol_1 (PDF OK) y sol_2 (fallo PDF -> PENDIENTE_REINTENTO sin frenar tanda)
    res_1 = ejecutar_conciliacion_api(
        escenario.actores["o"],
        selecciones=[
            SeleccionConciliacionApi(
                solicitud_id=sol_1.pk,
                transaccion_id=9002001,
                revision=por_sol[sol_1.pk].revision_solicitud,
            ),
            SeleccionConciliacionApi(
                solicitud_id=sol_2.pk,
                transaccion_id=9002002,
                revision=por_sol[sol_2.pk].revision_solicitud,
            ),
        ],
        recuperar_pdf=True,
        guardar_sin_pdf_si_falla=True,
        lote_id=lote.pk,
        cliente=cliente,
    )
    assert res_1.vinculados == 2
    assert res_1.pdfs_descargados == 1
    assert res_1.pdfs_pendientes_reintento == 1
    assert res_1.errores == 0

    r_s1, r_s2 = res_1.resultados
    assert r_s1.estado == ESTADO_RESULTADO_VINCULADA
    assert r_s1.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO
    assert r_s1.documento_id is not None
    assert estado_revision_vigente(Documento.objects.get(pk=r_s1.documento_id)) == "PENDIENTE"

    assert r_s2.estado == ESTADO_RESULTADO_VINCULADA
    assert r_s2.estado_pdf == VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO
    assert r_s2.documento_id is None
    assert r_s2.requiere_reintento_pdf is True
    assert Documento.objects.count() == 1

    # Lote actualizado a CONCILIADO_PARCIAL y ambos ítems enlazados al comprobante
    lote.refresh_from_db()
    assert lote.estado == EstadoLoteXubio.CONCILIADO_PARCIAL
    it_1 = ItemLoteExportacionXubio.objects.get(lote=lote, solicitud=sol_1)
    it_2 = ItemLoteExportacionXubio.objects.get(lote=lote, solicitud=sol_2)
    it_3 = ItemLoteExportacionXubio.objects.get(lote=lote, solicitud=sol_3)
    assert it_1.estado == EstadoItemLoteXubio.CONCILIADO
    assert it_1.comprobante_id == r_s1.comprobante_id
    assert it_2.estado == EstadoItemLoteXubio.CONCILIADO
    assert it_2.comprobante_id == r_s2.comprobante_id
    assert it_3.estado == EstadoItemLoteXubio.PENDIENTE

    # Reintento HTTP del PDF pendiente de sol_2 usando el endpoint de #253
    cliente_reintento = ClienteXubioMasivoFalso(
        cfg,
        comprobantes=cliente.comprobantes,
        pdf_por_tx={9002002: _pdf_descargado()},
    )
    monkeypatch.setattr(ReintentarPdfXubioView, "obtener_cliente", lambda self: cliente_reintento)
    cli_op = Client()
    cli_op.force_login(escenario.usuarios["o"])
    resp_reintento = cli_op.post(
        reverse("facturacion:reintentar_pdf_xubio", args=[sol_2.pk, r_s2.comprobante_id]),
        {"revision": r_s2.revision_actual},
    )
    assert resp_reintento.status_code == 302
    assert Documento.objects.count() == 2

    # Vincular individualmente sol_3 antes de conciliar -> preview YA_VINCULADA y sincroniza lote
    confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol_3.pk,
        transaccion_id=9002003,
        revision_esperada=diagnostico(sol_3)["revision"],
        recuperar_pdf=True,
        cliente=cliente,
    )
    comp_antes = ComprobanteExterno.todos.count()
    prev_2 = previsualizar_conciliacion_api(
        escenario.actores["o"],
        lote_id=lote.pk,
        cliente=cliente,
    )
    it_prev_3 = next(it for it in prev_2.items if it.solicitud_id == sol_3.pk)
    assert it_prev_3.clasificacion == CLASIFICACION_YA_VINCULADA
    assert it_prev_3.puede_sincronizar_item_lote is True

    res_2 = ejecutar_conciliacion_api(
        escenario.actores["o"],
        selecciones=[
            SeleccionConciliacionApi(
                solicitud_id=sol_3.pk,
                transaccion_id=9002003,
                revision=it_prev_3.revision_solicitud,
            )
        ],
        lote_id=lote.pk,
        cliente=cliente,
    )
    assert res_2.ya_vinculados == 1
    assert res_2.vinculados == 0
    assert res_2.resultados[0].estado == ESTADO_RESULTADO_YA_VINCULADA
    assert ComprobanteExterno.todos.count() == comp_antes  # Sin duplicar comprobante
    lote.refresh_from_db()
    assert lote.estado == EstadoLoteXubio.CONCILIADO
    it_3.refresh_from_db()
    assert it_3.estado == EstadoItemLoteXubio.CONCILIADO
    assert it_3.comprobante_id is not None


# --- 2. Conciliación masiva CSV con XUBIO_ENABLED=False (SPEC-018 / SPEC-007) ---


def test_conciliacion_masiva_csv_sin_api_y_cierre_spec_007(escenario, datos, settings):
    settings.XUBIO_ENABLED = False
    sol_1 = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="18500.00")
    sol_2 = _presentar(escenario, datos, cuit_receptor=CUIT_B, importe_factura="25000.00")
    lote = _crear_lote(escenario, [sol_1, sol_2])

    csv_contenido = (
        f"{CSV_HEADERS}\r\n"
        f"C-00004-00000301;Factura C;18/12/2026;18.500,00;Pesos Argentinos;"
        f"[COOP-SOL-{sol_1.pk}] Lote CSV;Organización Uno\r\n"
        f"C-00004-00000302;Factura C;2026-12-19;25000.00;ARS;"
        f"[COOP-SOL-{sol_2.pk}] Lote CSV;Organización Dos\r\n"
    ).encode("utf-8-sig")

    prev = previsualizar_conciliacion_csv(
        escenario.actores["o"],
        archivo_csv=SimpleUploadedFile("Factura.csv", csv_contenido, content_type="text/csv"),
        cuit_emisor="30-70000099-7",
        lote_id=lote.pk,
    )
    assert len(prev.listas) == 2
    assert len(prev.bloqueadas) == 0

    # Ejecutar primero 1 fila -> CONCILIADO_PARCIAL
    it_1, it_2 = prev.items
    res_1 = ejecutar_conciliacion_csv(
        escenario.actores["o"],
        filas_seleccionadas=[
            SeleccionConciliacionCsv(
                solicitud_id=it_1.solicitud_id,
                tipo=it_1.tipo,
                letra=it_1.letra,
                punto_venta=it_1.punto_venta,
                numero=it_1.numero,
                fecha_emision=it_1.fecha_emision,
                importe=it_1.importe,
                revision=it_1.revision_solicitud,
                numero_fila=it_1.numero_fila,
            )
        ],
        cuit_emisor=CUIT_EMISOR,
        lote_id=lote.pk,
    )
    assert res_1.vinculados == 1
    assert res_1.errores == 0
    lote.refresh_from_db()
    assert lote.estado == EstadoLoteXubio.CONCILIADO_PARCIAL

    # Comprobante sin PDF compatible con SPEC-018 / 0023 / SPEC-007 (permite cierre tras cobro)
    comp_1 = ComprobanteExterno.objects.get(pk=res_1.resultados[0].comprobante_id)
    assert comp_1.procedencia == "EXTERNO_XUBIO"
    assert comp_1.documento_id is None
    assert Documento.objects.count() == 0
    assert not diagnostico(sol_1)["faltas_documentales"]
    cobro(escenario, sol_1, importe="18500.00", operacion="COB-CSV-01")
    resolver(escenario, sol_1)
    sol_1.refresh_from_db()
    assert sol_1.estado == "CERRADA"

    # Flujo HTTP completo con XUBIO_ENABLED=False para conciliar la 2.ª fila
    cli_op = Client()
    cli_op.force_login(escenario.usuarios["o"])
    url_conc = reverse("facturacion:xubio_conciliar")

    assert cli_op.get(f"{url_conc}?lote_id={lote.pk}").status_code == 200
    assert cli_op.post(url_conc, {"accion": "previsualizar_api"}).status_code == 404

    resp_prev_http = cli_op.post(
        url_conc,
        {
            "accion": "previsualizar_csv",
            "cuit_emisor": CUIT_EMISOR,
            "lote_id": str(lote.pk),
            "archivo_csv": SimpleUploadedFile(
                "Factura.csv", csv_contenido, content_type="text/csv"
            ),
        },
    )
    assert resp_prev_http.status_code == 200
    assert "Confirmar conciliación (CSV sin PDF)" in resp_prev_http.content.decode()

    resp_conf_http = cli_op.post(
        url_conc,
        {
            "accion": "confirmar_csv",
            "cuit_emisor": CUIT_EMISOR,
            "lote_id": str(lote.pk),
            "seleccion_csv": [it_2.payload_post],
        },
    )
    assert resp_conf_http.status_code == 200
    assert "Resultado de la conciliación" in resp_conf_http.content.decode()
    lote.refresh_from_db()
    assert lote.estado == EstadoLoteXubio.CONCILIADO


# --- 3. Cambios concurrentes (OBSERVADA/ANULADA), diferencia de importe y colisión ---


def test_cambios_concurrentes_diferencia_importe_y_colision(escenario, datos, settings):
    cfg = _config_xubio(settings)
    sol_ok = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="18500.00")
    sol_obs = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="18500.00")
    sol_anu = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="18500.00")
    sol_dif = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="20000.00")
    sol_col_orig = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="15000.00")
    sol_col_dest = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="15000.00")

    lote = _crear_lote(escenario, [sol_ok, sol_obs, sol_anu, sol_dif, sol_col_dest])

    # Registrar factura en sol_col_orig para provocar colisión contra sol_col_dest
    registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=sol_col_orig.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": 4,
            "numero": 499,
            "fecha_emision": "2026-12-18",
            "importe": "15000.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=None,
    )

    cliente = ClienteXubioMasivoFalso(
        cfg,
        comprobantes={
            9003001: _payload_venta(
                transaccion_id=9003001,
                numero_doc="C-00004-00000401",
                importe=Decimal("18500.00"),
                descripcion=f"[COOP-SOL-{sol_ok.pk}]",
            ),
            9003002: _payload_venta(
                transaccion_id=9003002,
                numero_doc="C-00004-00000402",
                importe=Decimal("18500.00"),
                descripcion=f"[COOP-SOL-{sol_obs.pk}]",
            ),
            9003003: _payload_venta(
                transaccion_id=9003003,
                numero_doc="C-00004-00000403",
                importe=Decimal("18500.00"),
                descripcion=f"[COOP-SOL-{sol_anu.pk}]",
            ),
            9003004: _payload_venta(
                transaccion_id=9003004,
                numero_doc="C-00004-00000404",
                importe=Decimal("19000.00"),
                descripcion=f"[COOP-SOL-{sol_dif.pk}]",
            ),
            9003005: _payload_venta(
                transaccion_id=9003005,
                numero_doc="C-00004-00000499",
                importe=Decimal("15000.00"),
                descripcion=f"[COOP-SOL-{sol_col_dest.pk}]",
            ),
        },
    )

    # Preview inicial cuando sol_obs y sol_anu aún estaban PRESENTADA
    prev_antes = previsualizar_conciliacion_api(
        escenario.actores["o"],
        lote_id=lote.pk,
        cliente=cliente,
    )
    por_sol = {it.solicitud_id: it for it in prev_antes.items}
    assert por_sol[sol_ok.pk].clasificacion == CLASIFICACION_LISTA
    assert por_sol[sol_dif.pk].clasificacion == CLASIFICACION_ADVERTENCIA
    assert por_sol[sol_col_dest.pk].clasificacion == CLASIFICACION_BLOQUEADA
    assert "COMPROBANTE_YA_VINCULADO" in por_sol[sol_col_dest.pk].codigos_bloqueo

    # Cambio concurrente tras exportar y previsualizar: sol_obs -> OBSERVADA, sol_anu -> ANULADA
    observar_solicitud_facturacion(
        actor=escenario.actores["o"],
        numero_publico=sol_obs.pk,
        motivo="Revisar concepto antes de facturar.",
        version_esperada=sol_obs.version_concurrencia,
    )
    resolver(escenario, sol_anu, accion="anular", motivo="Anulada por duplicado.")

    # Preview posterior los marca explícitamente BLOQUEADA
    prev_despues = previsualizar_conciliacion_api(
        escenario.actores["o"],
        lote_id=lote.pk,
        cliente=cliente,
    )
    por_sol_despues = {it.solicitud_id: it for it in prev_despues.items}
    assert por_sol_despues[sol_obs.pk].clasificacion == CLASIFICACION_BLOQUEADA
    assert "SOLICITUD_OBSERVADA" in por_sol_despues[sol_obs.pk].codigos_bloqueo
    assert por_sol_despues[sol_anu.pk].clasificacion == CLASIFICACION_BLOQUEADA

    # Ejecución con huellas previas: aísla sol_obs, sol_anu, sol_dif (sin motivo) y colisión,
    # pero vincula con éxito sol_ok sin abortar el resto de la tanda!
    res = ejecutar_conciliacion_api(
        escenario.actores["o"],
        selecciones=[
            SeleccionConciliacionApi(
                solicitud_id=sol_obs.pk,
                transaccion_id=9003002,
                revision=por_sol[sol_obs.pk].revision_solicitud,
            ),
            SeleccionConciliacionApi(
                solicitud_id=sol_anu.pk,
                transaccion_id=9003003,
                revision=por_sol[sol_anu.pk].revision_solicitud,
            ),
            SeleccionConciliacionApi(
                solicitud_id=sol_dif.pk,
                transaccion_id=9003004,
                revision=por_sol[sol_dif.pk].revision_solicitud,
                confirmar_diferencia_importe=False,
                motivo_diferencia="",
            ),
            SeleccionConciliacionApi(
                solicitud_id=sol_col_dest.pk,
                transaccion_id=9003005,
                revision=por_sol[sol_col_dest.pk].revision_solicitud,
            ),
            SeleccionConciliacionApi(
                solicitud_id=sol_ok.pk,
                transaccion_id=9003001,
                revision=por_sol[sol_ok.pk].revision_solicitud,
            ),
        ],
        recuperar_pdf=False,
        lote_id=lote.pk,
        cliente=cliente,
    )
    assert res.vinculados == 1
    assert res.errores == 4
    por_res = {r.solicitud_id: r for r in res.resultados}
    assert por_res[sol_obs.pk].estado == ESTADO_RESULTADO_ERROR
    assert por_res[sol_obs.pk].codigo_error == "SOLICITUD_OBSERVADA"
    assert por_res[sol_anu.pk].estado == ESTADO_RESULTADO_ERROR
    assert por_res[sol_anu.pk].codigo_error == "SOLICITUD_ANULADA"
    assert por_res[sol_dif.pk].estado == ESTADO_RESULTADO_ERROR
    assert por_res[sol_dif.pk].codigo_error == "DIFERENCIA_IMPORTE_SIN_CONFIRMAR"
    assert por_res[sol_col_dest.pk].estado == ESTADO_RESULTADO_ERROR
    assert por_res[sol_col_dest.pk].codigo_error == "COMPROBANTE_YA_VINCULADO"
    assert por_res[sol_ok.pk].estado == ESTADO_RESULTADO_VINCULADA

    # Confirmar sol_dif con confirmación explícita + motivo -> se vincula con éxito
    res_dif_ok = ejecutar_conciliacion_api(
        escenario.actores["o"],
        selecciones=[
            SeleccionConciliacionApi(
                solicitud_id=sol_dif.pk,
                transaccion_id=9003004,
                revision=por_sol[sol_dif.pk].revision_solicitud,
                confirmar_diferencia_importe=True,
                motivo_diferencia="Bonificación aplicada al emitir en Xubio.",
            )
        ],
        recuperar_pdf=False,
        lote_id=lote.pk,
        cliente=cliente,
    )
    assert res_dif_ok.vinculados == 1
    assert res_dif_ok.resultados[0].importe == Decimal("19000.00")

    # Mismo control de diferencia de importe y cambio concurrente en modo CSV
    sol_csv_dif = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="12000.00")
    res_csv_bloq = ejecutar_conciliacion_csv(
        escenario.actores["o"],
        filas_seleccionadas=[
            SeleccionConciliacionCsv(
                solicitud_id=sol_csv_dif.pk,
                tipo="FACTURA",
                letra="C",
                punto_venta=4,
                numero=510,
                fecha_emision=date(2026, 12, 18),
                importe=Decimal("11500.00"),
                confirmar_diferencia_importe=False,
                motivo_diferencia="",
            ),
            SeleccionConciliacionCsv(
                solicitud_id=sol_obs.pk,
                tipo="FACTURA",
                letra="C",
                punto_venta=4,
                numero=511,
                fecha_emision=date(2026, 12, 18),
                importe=Decimal("18500.00"),
            ),
            SeleccionConciliacionCsv(
                solicitud_id=sol_col_dest.pk,
                tipo="FACTURA",
                letra="C",
                punto_venta=4,
                numero=499,
                fecha_emision=date(2026, 12, 18),
                importe=Decimal("15000.00"),
            ),
        ],
        cuit_emisor=CUIT_EMISOR,
    )
    assert res_csv_bloq.vinculados == 0
    assert res_csv_bloq.errores == 3
    por_csv_bloq = {r.solicitud_id: r for r in res_csv_bloq.resultados}
    assert por_csv_bloq[sol_csv_dif.pk].codigo_error == "DIFERENCIA_IMPORTE_SIN_CONFIRMAR"
    assert por_csv_bloq[sol_obs.pk].codigo_error == "SOLICITUD_OBSERVADA"
    assert por_csv_bloq[sol_col_dest.pk].codigo_error == "COMPROBANTE_YA_VINCULADO"

    res_csv_ok = ejecutar_conciliacion_csv(
        escenario.actores["o"],
        filas_seleccionadas=[
            SeleccionConciliacionCsv(
                solicitud_id=sol_csv_dif.pk,
                tipo="FACTURA",
                letra="C",
                punto_venta=4,
                numero=510,
                fecha_emision=date(2026, 12, 18),
                importe=Decimal("11500.00"),
                confirmar_diferencia_importe=True,
                motivo_diferencia="Descuento acordado con el área.",
            )
        ],
        cuit_emisor=CUIT_EMISOR,
    )
    assert res_csv_ok.vinculados == 1
    assert res_csv_ok.errores == 0


# --- 4. Denegación de permisos (403 solicitante/lector) y vista HTTP API ---


def test_permisos_403_y_flujo_http_api(escenario, datos, settings, monkeypatch):
    cfg = _config_xubio(settings)
    sol = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="18500.00")
    lote = _crear_lote(escenario, [sol])
    url_conc = reverse("facturacion:xubio_conciliar")

    # Solicitante y lector: 403 en GET y POST, PermissionDenied en servicios
    for clave in ("a", "l"):
        cli = Client()
        cli.force_login(escenario.usuarios[clave])
        assert cli.get(url_conc).status_code == 403
        assert cli.post(url_conc, {"accion": "previsualizar_csv"}).status_code == 403
        assert cli.post(url_conc, {"accion": "previsualizar_api"}).status_code == 403
        with pytest.raises(PermissionDenied):
            previsualizar_conciliacion_api(escenario.actores[clave])
        with pytest.raises(PermissionDenied):
            previsualizar_conciliacion_csv(
                escenario.actores[clave],
                archivo_csv=b"",
                cuit_emisor=CUIT_EMISOR,
            )

    # Flujo HTTP API completo con operador autorizado
    cliente = ClienteXubioMasivoFalso(
        cfg,
        comprobantes={
            9004001: _payload_venta(
                transaccion_id=9004001,
                numero_doc="C-00004-00000601",
                importe=Decimal("18500.00"),
                descripcion=f"[COOP-SOL-{sol.pk}]",
            )
        },
    )
    monkeypatch.setattr(ConciliarXubioView, "obtener_cliente", lambda self: cliente)

    cli_op = Client()
    cli_op.force_login(escenario.usuarios["o"])

    # Pestaña «Conciliar facturas» en /facturacion/xubio/ y acceso «Conciliar este lote» en detalle
    resp_centro = cli_op.get(reverse("facturacion:xubio_lotes"))
    assert resp_centro.status_code == 200
    assert url_conc in resp_centro.content.decode()

    url_det_lote = reverse("facturacion:xubio_lote_detalle", kwargs={"lote_id": lote.pk})
    resp_det_antes = cli_op.get(url_det_lote)
    assert resp_det_antes.status_code == 200
    assert "Conciliar este lote" in resp_det_antes.content.decode()

    resp_prev = cli_op.post(
        url_conc,
        {"accion": "previsualizar_api", "lote_id": str(lote.pk)},
    )
    assert resp_prev.status_code == 200
    html_prev = resp_prev.content.decode()
    assert "Confirmar conciliación (API)" in html_prev
    assert "C-00004-00000601" in html_prev

    prev_obj = previsualizar_conciliacion_api(
        escenario.actores["o"], lote_id=lote.pk, cliente=cliente
    )
    resp_conf = cli_op.post(
        url_conc,
        {
            "accion": "confirmar_api",
            "lote_id": str(lote.pk),
            "recuperar_pdf": "on",
            "guardar_sin_pdf_si_falla": "on",
            "seleccion_api": [prev_obj.items[0].payload_post],
        },
    )
    assert resp_conf.status_code == 200
    assert "Resultado de la conciliación" in resp_conf.content.decode()
    lote.refresh_from_db()
    assert lote.estado == EstadoLoteXubio.CONCILIADO
    assert Documento.objects.count() == 1

    # Tras conciliar todos los ítems, «Conciliar este lote» ya no aparece en el detalle
    resp_det_despues = cli_op.get(url_det_lote)
    assert resp_det_despues.status_code == 200
    assert "Conciliar este lote" not in resp_det_despues.content.decode()
