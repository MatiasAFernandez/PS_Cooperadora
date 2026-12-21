"""Pruebas de integración PostgreSQL 17 para emisión asistida Xubio por API (#257)."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from typing import Any

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, connections
from django.test import Client
from django.urls import reverse

from documentos.models import Documento
from facturacion.choices import CondicionIVA
from facturacion.comprobantes import registrar_comprobante
from facturacion.emision_xubio import (
    MAX_TANDA_EMISION_API,
    emitir_lote_api,
    reintentar_emision_lote_api,
)
from facturacion.integraciones.xubio import (
    PdfDescargadoXubio,
    XubioConfig,
    XubioDeshabilitadoError,
    XubioFuncionalError,
    XubioNoDisponibleError,
)
from facturacion.integraciones.xubio_emision import (
    MODO_EMISION_COMPROBANTE_VENTA,
    MODO_EMISION_FACTURAR,
    XubioEmisionConfig,
    desambiguar_nombre_homonimo,
)
from facturacion.lotes_xubio import cancelar_lote_xubio, solicitudes_aptas_exportacion
from facturacion.models import (
    CobroExterno,
    ComprobanteExterno,
    EnvioComprobante,
    EstadoItemLoteXubio,
    EstadoLoteXubio,
    EstadoSolicitudFacturacion,
    LoteExportacionXubio,
    ModoLoteXubio,
    VinculoComprobanteXubio,
)
from facturacion.views_lotes_xubio import EmitirLoteXubioView, ReintentarEmisionLoteXubioView
from facturacion.views_xubio import ReintentarPdfXubioView
from facturacion.workflow import (
    ConflictoConcurrenciaError,
    emitir_token,
    presentar_solicitud_facturacion,
)

pytestmark = pytest.mark.django_db(transaction=True)

CUIT_EMISOR = "30700000997"
CUIT_A = "30712345671"
CUIT_A_GUIONES = "30-71234567-1"
CUIT_B = "30700000016"
CUIT_B_GUIONES = "30-70000001-6"
EMPRESA_ID = "EMP_DEMO_01"
SENTINEL_CLIENT_ID = "cid-integracion-801"
SENTINEL_CLIENT_SECRET = "csec-integracion-secreto-802"
SENTINEL_URL_PDF = "https://main.xubio.com/pdf/efimero?sig=no-guardar-803"
PDF_BYTES = b"%PDF-1.7\nFactura emitida por API Xubio sintetica\n%%EOF"


def _pdf_ok(contenido: bytes = PDF_BYTES) -> PdfDescargadoXubio:
    return PdfDescargadoXubio(
        contenido=contenido,
        sha256=hashlib.sha256(contenido).hexdigest(),
        tamano_bytes=len(contenido),
        content_type="application/pdf",
    )


def _activar_settings_emision(
    settings,
    *,
    xubio_enabled: bool = True,
    emision_enabled: bool = True,
    modo_emision: str = MODO_EMISION_COMPROBANTE_VENTA,
    punto_venta_id: int | None = 4821,
    deposito_id: int | None = 12,
    circuito_contable_id: int | None = 34,
) -> XubioEmisionConfig:
    settings.XUBIO_ENABLED = xubio_enabled
    settings.XUBIO_EMISION_ENABLED = emision_enabled
    settings.XUBIO_MODO_EMISION = modo_emision
    settings.XUBIO_PUNTO_VENTA_ID = punto_venta_id
    settings.XUBIO_DEPOSITO_ID = deposito_id
    settings.XUBIO_CIRCUITO_CONTABLE_ID = circuito_contable_id
    settings.XUBIO_EMPRESA_ID = EMPRESA_ID
    settings.XUBIO_CUIT_EMISOR = CUIT_EMISOR
    settings.XUBIO_CLIENT_ID = SENTINEL_CLIENT_ID
    settings.XUBIO_CLIENT_SECRET = SENTINEL_CLIENT_SECRET
    settings.XUBIO_PERMITIR_SIN_CAE = False
    settings.XUBIO_EXPORT_PRODUCTO_DEFAULT = "Servicios Cooperadora"
    settings.XUBIO_MAPEO_CENTROS_COSTO_JSON = {"GISTAQ": "CC GISTAQ"}

    base = XubioConfig(
        enabled=xubio_enabled,
        api_base_url="https://xubio.com/API/1.1",
        allowed_hosts=("xubio.com", "main.xubio.com"),
        client_id=SENTINEL_CLIENT_ID,
        client_secret=SENTINEL_CLIENT_SECRET,
        empresa_id=EMPRESA_ID,
        cuit_emisor=CUIT_EMISOR,
        timeout_seconds=20,
        permitir_sin_cae=False,
    )
    return XubioEmisionConfig(
        base=base,
        emision_enabled=bool(xubio_enabled and emision_enabled),
        modo_emision=modo_emision,
        punto_venta_id=punto_venta_id,
        deposito_id=deposito_id,
        circuito_contable_id=circuito_contable_id,
    )


def _presentar(escenario, datos, **overrides):
    return presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos={**datos, **overrides},
        token_presentacion=emitir_token(escenario.actores["a"]),
    )


def _params_base(**overrides):
    base = {
        "etiqueta": "Emisión API Diciembre",
        "fecha_comprobante": "2026-12-21",
        "fecha_vencimiento": "2026-12-21",
        "letra": "C",
        "punto_venta": "00004",
        "numero_inicial": "",
        "producto_default": "Servicios Cooperadora",
        "modo_iva": "EXENTO_SIN_IVA",
        "alicuota_iva": "21",
        "cuenta_contable_clientes": "Deudores por Venta",
        "incluir_centro_costo": "on",
    }
    base.update(overrides)
    return base


class ClienteXubioEmisionFalso:
    """Doble de emisión que verifica cero HTTP dentro de transacciones SQL y trazabilidad."""

    def __init__(
        self,
        emision_config: XubioEmisionConfig,
        *,
        clientes_existentes: dict[str, dict[str, Any]] | None = None,
        homonimos_cuits: set[str] | None = None,
        fallar_emision_por_ext_id: dict[str, Exception] | None = None,
        fallar_pdf_por_ext_id: dict[str, Exception] | None = None,
        modo_numeracion: str | None = None,
        comprobantes_previos: list[dict[str, Any]] | None = None,
    ) -> None:
        self.emision_config = emision_config
        self.config = emision_config.base
        self._clientes_por_cuit: dict[str, dict[str, Any]] = dict(clientes_existentes or {})
        self._homonimos_cuits: set[str] = set(homonimos_cuits or ())
        self.fallar_emision_por_ext_id: dict[str, Exception] = dict(fallar_emision_por_ext_id or {})
        self.fallar_pdf_por_ext_id: dict[str, Exception] = dict(fallar_pdf_por_ext_id or {})
        self.modo_numeracion = modo_numeracion
        self.comprobantes_previos: list[dict[str, Any]] = list(comprobantes_previos or [])
        self._sig_cliente_id = 500
        self._sig_tx_id = 9001000
        self._sig_numero = 300
        self._comprobantes_emitidos: dict[int, dict[str, Any]] = {}
        self._ext_id_por_tx: dict[int, str] = {}
        self.llamadas: list[tuple[str, Any]] = []
        self.payloads_emision: list[tuple[str, dict[str, Any]]] = []

    def _afirmar_fuera_de_sql(self, metodo: str) -> None:
        assert not connection.in_atomic_block, (
            f"Llamada HTTP '{metodo}' prohibida dentro de una transacción SQL abierta."
        )

    def _secretos_activos(self) -> tuple[str | None, ...]:
        return (self.config.client_id, self.config.client_secret)

    def listar_monedas(self) -> list[dict[str, Any]]:
        self._afirmar_fuera_de_sql("listar_monedas")
        self.llamadas.append(("listar_monedas", None))
        return [{"ID": -2, "codigo": "PESOS_ARGENTINOS", "nombre": "Pesos Argentinos"}]

    def listar_puntos_venta(self) -> list[dict[str, Any]]:
        self._afirmar_fuera_de_sql("listar_puntos_venta")
        self.llamadas.append(("listar_puntos_venta", None))
        pv: dict[str, Any] = {
            "puntoVentaId": 4821,
            "nombre": "PV 00004",
            "codigo": "00004",
            "puntoVenta": "00004",
            "factElectronicaConXB": 0,
            "activo": 1,
        }
        if self.modo_numeracion is not None:
            pv["modoNumeracion"] = self.modo_numeracion
        return [pv]

    def listar_comprobantes_venta(self) -> list[dict[str, Any]]:
        self._afirmar_fuera_de_sql("listar_comprobantes_venta")
        self.llamadas.append(("listar_comprobantes_venta", None))
        return list(self.comprobantes_previos) + list(self._comprobantes_emitidos.values())

    def listar_categorias_fiscales(self) -> list[dict[str, Any]]:
        self._afirmar_fuera_de_sql("listar_categorias_fiscales")
        self.llamadas.append(("listar_categorias_fiscales", None))
        return [
            {"ID": 1, "codigo": "RI", "nombre": "Responsable Inscripto"},
            {"ID": 2, "codigo": "EX", "nombre": "Exento"},
            {"ID": 3, "codigo": "CF", "nombre": "Consumidor Final"},
            {"ID": 4, "codigo": "MT", "nombre": "Monotributista"},
        ]

    def listar_productos_venta(self) -> list[dict[str, Any]]:
        self._afirmar_fuera_de_sql("listar_productos_venta")
        self.llamadas.append(("listar_productos_venta", None))
        return [
            {"productoid": 88, "codigo": "SERV_COOP", "nombre": "Servicios Cooperadora"},
        ]

    def listar_centros_costo(self) -> list[dict[str, Any]]:
        self._afirmar_fuera_de_sql("listar_centros_costo")
        self.llamadas.append(("listar_centros_costo", None))
        return [{"ID": 9, "codigo": "GISTAQ", "nombre": "CC GISTAQ"}]

    def asegurar_cliente_por_cuit(
        self,
        *,
        nombre: str,
        cuit: str,
        categoria_fiscal: dict[str, Any],
        email: str,
    ) -> dict[str, Any]:
        self._afirmar_fuera_de_sql("asegurar_cliente_por_cuit")
        self.llamadas.append(("asegurar_cliente_por_cuit", cuit))
        if cuit in self._clientes_por_cuit:
            return dict(self._clientes_por_cuit[cuit])

        nombre_final = nombre
        if cuit in self._homonimos_cuits:
            nombre_final = desambiguar_nombre_homonimo(nombre, cuit)
        self._sig_cliente_id += 1
        creado = {
            "cliente_id": self._sig_cliente_id,
            "nombre": nombre_final,
            "CUIT": f"{cuit[:2]}-{cuit[2:10]}-{cuit[10]}",
            "categoriaFiscal": categoria_fiscal,
            "email": email,
            "activo": 1,
        }
        self._clientes_por_cuit[cuit] = creado
        return dict(creado)

    def emitir_comprobante(
        self,
        payload: dict[str, Any],
        *,
        modo: str | None = None,
    ) -> dict[str, Any]:
        self._afirmar_fuera_de_sql("emitir_comprobante")
        modo_eff = modo or self.emision_config.modo_emision
        ext_id = str(payload.get("externalId") or "")
        self.llamadas.append(("emitir_comprobante", (modo_eff, ext_id)))
        self.payloads_emision.append((modo_eff, dict(payload)))

        if ext_id in self.fallar_emision_por_ext_id:
            raise self.fallar_emision_por_ext_id[ext_id]

        # Idempotencia por externalId (como en Xubio real)
        if ext_id in self._ext_id_por_tx.values():
            raise XubioFuncionalError(
                "Ya existe un comprobante con ese externalId en Xubio.",
                codigo_xubio="400",
            )

        self._sig_tx_id += 1
        self._sig_numero += 1
        tx_id = self._sig_tx_id
        linea = payload["transaccionProductoItems"][0]
        total = Decimal(str(linea["importe"])) + Decimal(str(linea["iva"]))
        cliente_id = payload["cliente"]["cliente_id"]
        cliente_obj = next(
            c for c in self._clientes_por_cuit.values() if c["cliente_id"] == cliente_id
        )
        numero_doc = payload.get("numeroDocumento") or f"C-00004-{self._sig_numero:08d}"
        comp = {
            "transaccionid": tx_id,
            "tipo": 1,
            "numeroDocumento": numero_doc,
            "fecha": payload["fecha"],
            "importetotal": f"{total:.4f}",
            "moneda": {"ID": -2, "codigo": "PESOS_ARGENTINOS", "nombre": "Pesos Argentinos"},
            "puntoVenta": {"ID": 4821, "nombre": "PV 00004", "factElectronicaConXB": 0},
            "cliente": cliente_obj,
            "externalId": ext_id,
            "descripcion": payload["descripcion"],
            "CAE": None,
        }
        self._comprobantes_emitidos[tx_id] = comp
        self._ext_id_por_tx[tx_id] = ext_id
        return dict(comp)

    def descargar_pdf_comprobante(self, transaccion_id: int, tipo_impresion: int = 1):
        self._afirmar_fuera_de_sql("descargar_pdf_comprobante")
        self.llamadas.append(("descargar_pdf_comprobante", transaccion_id))
        ext_id = self._ext_id_por_tx.get(transaccion_id, "")
        if ext_id in self.fallar_pdf_por_ext_id:
            raise self.fallar_pdf_por_ext_id[ext_id]
        return _pdf_ok()


# --- 1. Opt-in estricto: con XUBIO_EMISION_ENABLED=False -> sin UI y 404 sin HTTP ---


def test_emision_deshabilitada_oculta_ui_y_rechaza_404_sin_http(
    escenario, datos, settings, monkeypatch
):
    _activar_settings_emision(settings, xubio_enabled=True, emision_enabled=False)
    sol = _presentar(escenario, datos, importe_factura="1500.00")

    def _prohibido(*args, **kwargs):
        raise AssertionError("No debe instanciar cliente ni hacer HTTP si la emisión está apagada.")

    monkeypatch.setattr(EmitirLoteXubioView, "obtener_cliente", _prohibido)
    monkeypatch.setattr(ReintentarEmisionLoteXubioView, "obtener_cliente", _prohibido)

    cli = Client()
    cli.force_login(escenario.usuarios["o"])

    # Paso 2 en /facturacion/xubio/ NO muestra botón ni texto de emisión API
    resp_prev = cli.post(
        reverse("facturacion:xubio_lotes"),
        {"accion": "previsualizar", "solicitud_ids": [str(sol.pk)], **_params_base()},
    )
    assert resp_prev.status_code == 200
    html = resp_prev.content.decode()
    assert "Crear lote y descargar ZIP" in html
    assert "Emitir por API en Xubio (sin CAE)" not in html
    assert "/facturacion/xubio/emitir/" not in html

    # Endpoints de emisión API devuelven 404 en GET y POST sin HTTP
    url_emitir = reverse("facturacion:xubio_lote_emitir")
    url_reintentar = reverse("facturacion:xubio_lote_reintentar_emision", kwargs={"lote_id": 999})
    assert cli.get(url_emitir).status_code == 404
    resp_post_off = cli.post(url_emitir, {"solicitud_ids": [str(sol.pk)], **_params_base()})
    assert resp_post_off.status_code == 404
    assert cli.get(url_reintentar).status_code == 404
    assert cli.post(url_reintentar).status_code == 404
    assert (
        cli.post(
            reverse("facturacion:xubio_lotes"),
            {"accion": "emitir_api", "solicitud_ids": [str(sol.pk)], **_params_base()},
        ).status_code
        == 404
    )

    # También con XUBIO_ENABLED=False y XUBIO_EMISION_ENABLED=True
    settings.XUBIO_ENABLED = False
    settings.XUBIO_EMISION_ENABLED = True
    resp_xubio_off = cli.post(url_emitir, {"solicitud_ids": [str(sol.pk)], **_params_base()})
    assert resp_xubio_off.status_code == 404
    with pytest.raises(XubioDeshabilitadoError):
        emitir_lote_api(escenario.actores["o"], [sol.pk], _params_base())


# --- 2. Permisos: sin facturacion.registrar_factura_externa -> 403 ---


def test_sin_permiso_registrar_factura_recibe_403(escenario, datos, settings, monkeypatch):
    _activar_settings_emision(settings)
    sol = _presentar(escenario, datos, importe_factura="1500.00")

    def _prohibido(*args, **kwargs):
        raise AssertionError("No debe ejecutar HTTP sin permiso.")

    monkeypatch.setattr(EmitirLoteXubioView, "obtener_cliente", _prohibido)
    monkeypatch.setattr(ReintentarEmisionLoteXubioView, "obtener_cliente", _prohibido)

    url_emitir = reverse("facturacion:xubio_lote_emitir")
    url_reintentar = reverse("facturacion:xubio_lote_reintentar_emision", kwargs={"lote_id": 1})

    for clave in ("a", "l"):
        cli = Client()
        cli.force_login(escenario.usuarios[clave])
        assert cli.get(url_emitir).status_code == 403
        resp_post_403 = cli.post(url_emitir, {"solicitud_ids": [str(sol.pk)], **_params_base()})
        assert resp_post_403.status_code == 403
        assert cli.get(url_reintentar).status_code == 403
        assert cli.post(url_reintentar).status_code == 403
        with pytest.raises(PermissionDenied):
            emitir_lote_api(escenario.actores[clave], [sol.pk], _params_base())


# --- 3. Emisión exitosa de tanda completa (HTTP + BD + PDF + sin cobro ni cierre) ---


def test_emision_exitosa_tanda_crea_lote_api_comprobantes_pdfs_sin_cobros_ni_cierre(
    escenario, datos, settings, monkeypatch
):
    cfg = _activar_settings_emision(settings)
    sol_1 = _presentar(
        escenario,
        datos,
        cuit_receptor=CUIT_A,
        nombre_receptor="Cliente Existente SA",
        importe_factura="18500.00",
    )
    sol_2 = _presentar(
        escenario,
        datos,
        cuit_receptor=CUIT_B,
        nombre_receptor="Homónimo Nuevo SRL",
        condicion_iva=CondicionIVA.IVA_SUJETO_EXENTO,
        importe_factura="9200.00",
    )

    falso = ClienteXubioEmisionFalso(
        cfg,
        clientes_existentes={
            CUIT_A: {
                "cliente_id": 303,
                "nombre": "Cliente Existente SA",
                "CUIT": CUIT_A_GUIONES,
                "activo": 1,
            }
        },
        homonimos_cuits={CUIT_B},
    )
    monkeypatch.setattr(EmitirLoteXubioView, "obtener_cliente", lambda self: falso)

    cli = Client()
    cli.force_login(escenario.usuarios["o"])

    # Paso 2 ofrece acción explícita «Emitir por API en Xubio (sin CAE)»
    resp_prev = cli.post(
        reverse("facturacion:xubio_lotes"),
        {
            "accion": "previsualizar",
            "solicitud_ids": [str(sol_1.pk), str(sol_2.pk)],
            **_params_base(),
        },
    )
    assert resp_prev.status_code == 200
    assert "Emitir por API en Xubio (sin CAE)" in resp_prev.content.decode()

    # Emisión real vía HTTP POST
    resp_emitir = cli.post(
        reverse("facturacion:xubio_lote_emitir"),
        {
            "solicitud_ids": [str(sol_1.pk), str(sol_2.pk)],
            **_params_base(),
        },
    )
    assert resp_emitir.status_code == 302
    lote = LoteExportacionXubio.objects.order_by("-pk").first()
    assert lote is not None
    assert lote.modo == ModoLoteXubio.API
    assert lote.estado == EstadoLoteXubio.CONCILIADO

    items = list(
        lote.items.select_related("comprobante", "comprobante__vinculo_xubio").order_by(
            "numero_control"
        )
    )
    assert len(items) == 2
    assert all(it.estado == EstadoItemLoteXubio.CONCILIADO for it in items)
    assert all(it.comprobante is not None for it in items)

    for sol, item in ((sol_1, items[0]), (sol_2, items[1])):
        sol.refresh_from_db()
        assert sol.estado == EstadoSolicitudFacturacion.PRESENTADA  # nunca cierra automáticamente
        comp = item.comprobante
        assert comp.tipo == ComprobanteExterno.Tipo.FACTURA
        assert comp.procedencia == "EXTERNO_XUBIO"
        assert comp.documento is not None
        assert comp.vinculo_xubio.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO
        assert comp.vinculo_xubio.external_id == str(sol.clave_idempotencia)
        assert comp.vinculo_xubio.cae == ""

    # Nunca acredita cobros ni registra envíos de correo
    assert CobroExterno.objects.count() == 0
    assert EnvioComprobante.objects.count() == 0
    assert Documento.objects.count() == 2

    # Catálogos consultados UNA sola vez por tanda
    assert sum(1 for m, _ in falso.llamadas if m == "listar_monedas") == 1
    assert sum(1 for m, _ in falso.llamadas if m == "listar_puntos_venta") == 1
    assert sum(1 for m, _ in falso.llamadas if m == "listar_productos_venta") == 1
    assert sum(1 for m, _ in falso.llamadas if m == "listar_categorias_fiscales") == 1
    assert sum(1 for m, _ in falso.llamadas if m == "listar_centros_costo") == 1

    # Detalle de lote API no muestra Descargar ZIP y /descargar.zip devuelve 409
    resp_det = cli.get(reverse("facturacion:xubio_lote_detalle", kwargs={"lote_id": lote.pk}))
    assert resp_det.status_code == 200
    html_det = resp_det.content.decode()
    assert "Emisión por API" in html_det
    assert "Descargar paquete ZIP" not in html_det
    assert "PDF descargado" in html_det

    resp_zip = cli.get(reverse("facturacion:xubio_lote_descargar", kwargs={"lote_id": lote.pk}))
    assert resp_zip.status_code == 409


# --- 4. Fallo de PDF tras emisión -> PENDIENTE_REINTENTO sin reemitir + reintentar_pdf_xubio ---


def test_fallo_pdf_tras_emision_vincula_pendiente_reintento_y_permite_reintentar_pdf_sin_reemitir(
    escenario, datos, settings, monkeypatch
):
    cfg = _activar_settings_emision(settings)
    sol = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="14000.00")

    falso = ClienteXubioEmisionFalso(
        cfg,
        fallar_pdf_por_ext_id={str(sol.clave_idempotencia): XubioNoDisponibleError("Timeout PDF")},
    )
    resultado = emitir_lote_api(
        escenario.actores["o"],
        [sol.pk],
        _params_base(),
        cliente=falso,
    )
    assert resultado.conciliados == 1
    assert resultado.errores == 0
    assert resultado.pdfs_pendientes_reintento == 1
    assert resultado.lote.estado == EstadoLoteXubio.CONCILIADO

    item = resultado.lote.items.select_related("comprobante", "comprobante__vinculo_xubio").get()
    assert item.estado == EstadoItemLoteXubio.CONCILIADO
    assert item.comprobante is not None
    assert item.comprobante.documento is None
    assert (
        item.comprobante.vinculo_xubio.estado_pdf
        == VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO
    )
    emisiones_previas = sum(1 for m, _ in falso.llamadas if m == "emitir_comprobante")
    assert emisiones_previas == 1

    # En detalle del lote se muestra badge y botón «Reintentar PDF»
    cli = Client()
    cli.force_login(escenario.usuarios["o"])
    url_det = reverse("facturacion:xubio_lote_detalle", kwargs={"lote_id": resultado.lote.pk})
    resp_det = cli.get(url_det)
    assert resp_det.status_code == 200
    html_det = resp_det.content.decode()
    assert "PDF pendiente de reintento" in html_det
    assert "Reintentar PDF" in html_det

    # Ahora Xubio responde PDF OK; el operador hace POST en reintentar_pdf_xubio con lote_id
    falso.fallar_pdf_por_ext_id.clear()
    monkeypatch.setattr(ReintentarPdfXubioView, "obtener_cliente", lambda self: falso)
    from facturacion.seguimiento import diagnostico

    rev = diagnostico(sol)["revision"]
    resp_retry_pdf = cli.post(
        reverse(
            "facturacion:reintentar_pdf_xubio",
            kwargs={"numero": sol.pk, "comprobante_id": item.comprobante.pk},
        ),
        {"revision": rev, "lote_id": str(resultado.lote.pk)},
    )
    assert resp_retry_pdf.status_code == 302
    assert resp_retry_pdf["Location"] == url_det

    # Nunca volvió a emitir; sólo descargó el PDF y actualizó item.comprobante al sucesor vigente
    assert sum(1 for m, _ in falso.llamadas if m == "emitir_comprobante") == 1
    item.refresh_from_db()
    assert item.comprobante.sustituido is False
    assert item.comprobante.documento is not None
    assert item.comprobante.vinculo_xubio.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO

    resp_det_post = cli.get(url_det)
    assert "PDF descargado" in resp_det_post.content.decode()
    assert "Reintentar PDF" not in resp_det_post.content.decode()


# --- 5. Aislamiento en tanda mixta, reintento seguro con mismo externalId y cancelación ---


def test_aislamiento_tanda_mixta_reintento_mismo_external_id_y_cancelacion(
    escenario, datos, settings, monkeypatch
):
    cfg = _activar_settings_emision(settings)
    sol_ok = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="10000.00")
    sol_retry = _presentar(escenario, datos, cuit_receptor=CUIT_B, importe_factura="20000.00")
    sol_cancel = _presentar(escenario, datos, cuit_receptor=CUIT_B, importe_factura="30000.00")

    falso = ClienteXubioEmisionFalso(
        cfg,
        fallar_emision_por_ext_id={
            str(sol_retry.clave_idempotencia): XubioFuncionalError(
                f"Error temporal {SENTINEL_CLIENT_SECRET} {SENTINEL_URL_PDF}",
                codigo_xubio="400",
            ),
            str(sol_cancel.clave_idempotencia): XubioNoDisponibleError("Timeout en Xubio"),
        },
    )

    res = emitir_lote_api(
        escenario.actores["o"],
        [sol_ok.pk, sol_retry.pk, sol_cancel.pk],
        _params_base(),
        cliente=falso,
    )
    assert res.conciliados == 1
    assert res.errores == 2
    assert res.lote.estado == EstadoLoteXubio.CONCILIADO_PARCIAL

    items_por_sol = {it.solicitud_id: it for it in res.lote.items.all()}
    assert items_por_sol[sol_ok.pk].estado == EstadoItemLoteXubio.CONCILIADO
    assert items_por_sol[sol_retry.pk].estado == EstadoItemLoteXubio.ERROR_EMISION
    assert items_por_sol[sol_cancel.pk].estado == EstadoItemLoteXubio.ERROR_EMISION

    # El detalle de error persistido redactó secretos y urlPdf
    detalle_err = items_por_sol[sol_retry.pk].detalle_error
    assert SENTINEL_CLIENT_SECRET not in detalle_err
    assert SENTINEL_URL_PDF not in detalle_err
    assert "sig=no-guardar" not in detalle_err

    # Las solicitudes con ERROR_EMISION NO reaparecen en la cola hasta ser canceladas
    assert list(solicitudes_aptas_exportacion(escenario.actores["o"])) == []

    # Reintento individual de sol_retry vía HTTP POST -> usa exactamente el mismo externalId
    falso.fallar_emision_por_ext_id.pop(str(sol_retry.clave_idempotencia))
    monkeypatch.setattr(ReintentarEmisionLoteXubioView, "obtener_cliente", lambda self: falso)

    cli = Client()
    cli.force_login(escenario.usuarios["o"])
    resp_retry = cli.post(
        reverse("facturacion:xubio_lote_reintentar_emision", kwargs={"lote_id": res.lote.pk}),
        {"item_id": str(items_por_sol[sol_retry.pk].pk)},
    )
    assert resp_retry.status_code == 302

    # Verificar que sol_retry envió el mismo externalId y sol_ok nunca se reemitió
    ext_ids_emitidos = [p["externalId"] for _, p in falso.payloads_emision]
    assert ext_ids_emitidos.count(str(sol_ok.clave_idempotencia)) == 1
    assert ext_ids_emitidos.count(str(sol_retry.clave_idempotencia)) == 2
    items_por_sol[sol_retry.pk].refresh_from_db()
    assert items_por_sol[sol_retry.pk].estado == EstadoItemLoteXubio.CONCILIADO
    assert items_por_sol[sol_retry.pk].comprobante is not None
    assert items_por_sol[sol_retry.pk].detalle_error == ""

    # Cancelar ítem ERROR_EMISION sol_cancel con motivo -> libera sol_cancel a la cola
    cancelar_lote_xubio(
        escenario.actores["o"],
        res.lote.pk,
        item_id=items_por_sol[sol_cancel.pk].pk,
        motivo="Se emitirá manualmente en el próximo cierre.",
    )
    items_por_sol[sol_cancel.pk].refresh_from_db()
    assert items_por_sol[sol_cancel.pk].estado == EstadoItemLoteXubio.CANCELADO
    assert [s.pk for s in solicitudes_aptas_exportacion(escenario.actores["o"])] == [sol_cancel.pk]


def test_reintento_concurrente_solo_uno_emite(escenario, datos, settings):
    cfg = _activar_settings_emision(settings)
    sol = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="5000.00")

    falso_fallo = ClienteXubioEmisionFalso(
        cfg,
        fallar_emision_por_ext_id={str(sol.clave_idempotencia): XubioNoDisponibleError("503")},
    )
    res = emitir_lote_api(escenario.actores["o"], [sol.pk], _params_base(), cliente=falso_fallo)
    item = res.lote.items.get()
    assert item.estado == EstadoItemLoteXubio.ERROR_EMISION

    falso_ok = ClienteXubioEmisionFalso(cfg)
    barrera = Barrier(2)

    def _reintentar():
        connections.close_all()
        barrera.wait(timeout=10)
        try:
            reintentar_emision_lote_api(
                escenario.actores["o"],
                res.lote.pk,
                item_id=item.pk,
                cliente=falso_ok,
            )
            return "OK"
        except ConflictoConcurrenciaError:
            return "CONFLICTO"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        estados = sorted(pool.map(lambda _: _reintentar(), range(2)))

    assert estados == ["CONFLICTO", "OK"]
    assert sum(1 for m, _ in falso_ok.llamadas if m == "emitir_comprobante") == 1
    assert ComprobanteExterno.objects.filter(solicitud=sol).count() == 1


# --- 6. Guardas: doble envío, ya facturada, tope > 15 y modo facturar ---


def test_protecciones_doble_envio_ya_facturada_tope_15_y_modo_facturar(
    escenario, datos, settings
):
    cfg = _activar_settings_emision(settings, modo_emision=MODO_EMISION_FACTURAR)
    sol_facturada = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="1200.00")
    registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=sol_facturada.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": 4,
            "numero": 9001,
            "fecha_emision": "2026-12-20",
            "importe": "1200.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=None,
    )

    falso = ClienteXubioEmisionFalso(cfg)
    # Ya facturada -> ConflictoConcurrenciaError sin HTTP
    with pytest.raises(ConflictoConcurrenciaError):
        emitir_lote_api(escenario.actores["o"], [sol_facturada.pk], _params_base(), cliente=falso)
    assert falso.llamadas == []

    # Más de 15 solicitudes -> ValidationError sin HTTP ni lote creado
    solicitudes_16 = [
        _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="1000.00")
        for _ in range(MAX_TANDA_EMISION_API + 1)
    ]
    with pytest.raises(ValidationError) as exc_tope:
        emitir_lote_api(
            escenario.actores["o"],
            [s.pk for s in solicitudes_16],
            _params_base(),
            cliente=falso,
        )
    assert "15" in " ".join(exc_tope.value.messages)
    assert falso.llamadas == []
    assert LoteExportacionXubio.objects.count() == 0

    # Emisión válida en modo facturar + rechazo de doble envío posterior
    sol_uno = solicitudes_16[0]
    res_fact = emitir_lote_api(escenario.actores["o"], [sol_uno.pk], _params_base(), cliente=falso)
    assert res_fact.conciliados == 1
    assert falso.payloads_emision[0][0] == MODO_EMISION_FACTURAR

    with pytest.raises(ConflictoConcurrenciaError):
        emitir_lote_api(escenario.actores["o"], [sol_uno.pk], _params_base(), cliente=falso)


# --- 7. Tarjeta de sólo lectura en /gestion/configuracion/FACTURACION/?seccion=parametros ---


def test_panel_configuracion_muestra_estado_emision_sin_secretos(escenario, settings):
    from django.contrib.auth.models import Group

    _activar_settings_emision(
        settings,
        xubio_enabled=True,
        emision_enabled=True,
        modo_emision=MODO_EMISION_FACTURAR,
        punto_venta_id=4821,
        deposito_id=12,
        circuito_contable_id=34,
    )
    usuario_admin = escenario.usuarios["o"]
    grupo_config = Group.objects.get(name="gestion_configuracion")
    usuario_admin.groups.add(grupo_config)

    cli = Client()
    cli.force_login(usuario_admin)
    url = (
        reverse("gestion:configuracion", kwargs={"circuito": "FACTURACION"})
        + "?seccion=parametros"
    )
    resp = cli.get(url, follow=True)
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "Integración con Xubio (parámetros institucionales por entorno)" in html
    assert "Emisión asistida por API" in html
    assert "Habilitada (sin CAE)" in html
    assert "facturar" in html
    assert "4821" in html
    assert "12" in html
    assert "34" in html
    assert SENTINEL_CLIENT_ID not in html
    assert SENTINEL_CLIENT_SECRET not in html
    assert EMPRESA_ID not in html


# --- 8. Autonumeración asistida en PV editable, reintento y guardrail facturar (#266) ---


def test_autonumeracion_asistida_pv_editable_reintento_y_guardrail_facturar(
    escenario, datos, settings
):
    cfg = _activar_settings_emision(settings, modo_emision=MODO_EMISION_COMPROBANTE_VENTA)
    sol_1 = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="12000.00")
    sol_2 = _presentar(escenario, datos, cuit_receptor=CUIT_B, importe_factura="8500.00")

    falso = ClienteXubioEmisionFalso(
        cfg,
        modo_numeracion="editablesugerido",
        comprobantes_previos=[
            {"tipo": 1, "numeroDocumento": "C-00004-00000014"},
            {"tipo": 1, "numeroDocumento": "B-00004-00000099"},
        ],
        fallar_emision_por_ext_id={
            str(sol_2.clave_idempotencia): XubioNoDisponibleError("Timeout temporal"),
        },
    )

    res = emitir_lote_api(
        escenario.actores["o"],
        [sol_1.pk, sol_2.pk],
        _params_base(numero_inicial=""),
        cliente=falso,
    )
    assert res.conciliados == 1
    assert res.errores == 1
    assert sum(1 for m, _ in falso.llamadas if m == "listar_comprobantes_venta") == 1
    assert [p.get("numeroDocumento") for _, p in falso.payloads_emision] == [
        "C-00004-00000015",
        "C-00004-00000016",
    ]
    item_1 = res.lote.items.get(solicitud=sol_1)
    assert item_1.comprobante is not None
    assert item_1.comprobante.numero == 15

    # Antes de reintentar sol_2 aparece otra factura externa (#20) en Xubio -> reintento usa #21
    falso.fallar_emision_por_ext_id.clear()
    falso.comprobantes_previos.append({"tipo": 1, "numeroDocumento": "C-00004-00000020"})
    item_2 = res.lote.items.get(solicitud=sol_2)
    res_retry = reintentar_emision_lote_api(
        escenario.actores["o"],
        res.lote.pk,
        item_id=item_2.pk,
        cliente=falso,
    )
    assert res_retry.conciliados == 1
    assert res_retry.errores == 0
    assert falso.payloads_emision[-1][1].get("numeroDocumento") == "C-00004-00000021"
    item_2.refresh_from_db()
    assert item_2.comprobante is not None
    assert item_2.comprobante.numero == 21

    # En modo facturar con PV editablesugerido -> corta antes del POST con mensaje accionable
    cfg_fact = _activar_settings_emision(settings, modo_emision=MODO_EMISION_FACTURAR)
    sol_3 = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="5000.00")
    falso_fact = ClienteXubioEmisionFalso(cfg_fact, modo_numeracion="editablesugerido")
    res_fact = emitir_lote_api(
        escenario.actores["o"],
        [sol_3.pk],
        _params_base(numero_inicial=""),
        cliente=falso_fact,
    )
    assert res_fact.conciliados == 0
    assert res_fact.errores == 1
    assert falso_fact.payloads_emision == []
    item_3 = res_fact.lote.items.get(solicitud=sol_3)
    assert "XUBIO_MODO_EMISION=comprobante_venta" in item_3.detalle_error
    assert "numeración editable/manual" in item_3.detalle_error
