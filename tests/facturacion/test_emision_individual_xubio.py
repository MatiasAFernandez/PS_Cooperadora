"""Pruebas de integración PostgreSQL 17 para emisión individual Xubio desde el detalle (#277)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.db import connection
from django.test import Client
from django.urls import reverse

from documentos.models import Documento
from facturacion.comprobantes import registrar_comprobante
from facturacion.integraciones.xubio import (
    RespuestaHttpXubio,
    XubioConfig,
)
from facturacion.integraciones.xubio_emision import (
    MODO_EMISION_COMPROBANTE_VENTA,
    MODO_EMISION_FACTURAR,
    XubioClienteEmision,
    XubioEmisionConfig,
)
from facturacion.lotes_xubio import crear_lote_excel
from facturacion.models import (
    CobroExterno,
    ComprobanteExterno,
    EnvioComprobante,
    EstadoItemLoteXubio,
    EstadoLoteXubio,
    EstadoSolicitudFacturacion,
    ItemLoteExportacionXubio,
    LoteExportacionXubio,
    ModoLoteXubio,
    VinculoComprobanteXubio,
)
from facturacion.seguimiento import diagnostico, resolver_tramite
from facturacion.views_emision_individual import EmitirFacturaXubioView
from facturacion.views_xubio import ReintentarPdfXubioView
from facturacion.workflow import (
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)

pytestmark = pytest.mark.django_db(transaction=True)

CUIT_EMISOR = "30700000997"
CUIT_A = "30712345671"
CUIT_A_GUIONES = "30-71234567-1"
CUIT_B = "30700000016"
CUIT_B_GUIONES = "30-70000001-6"
EMPRESA_ID = "EMP_INDIV_277"
SENTINEL_CLIENT_ID = "cid-indiv-901"
SENTINEL_CLIENT_SECRET = "csec-indiv-secreto-902"
SENTINEL_TOKEN = "tok-indiv-secreto-903"
SENTINEL_URL_PDF = "https://main.xubio.com/pdf/efimero?sig=no-guardar-904"
PDF_BYTES = b"%PDF-1.7\nFactura individual emitida en Xubio sintetica\n%%EOF"


def _activar_settings_emision(
    settings,
    *,
    xubio_enabled: bool = True,
    emision_enabled: bool = True,
    modo_emision: str = MODO_EMISION_COMPROBANTE_VENTA,
    punto_venta_id: int | None = 4821,
    deposito_id: int | None = 12,
    circuito_contable_id: int | None = 34,
    producto_default: str = "Servicios Cooperadora",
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
    settings.XUBIO_EXPORT_LETRA_DEFAULT = "C"
    settings.XUBIO_EXPORT_PUNTO_VENTA_DEFAULT = "00004"
    settings.XUBIO_EXPORT_MODO_IVA_DEFAULT = "EXENTO_SIN_IVA"
    settings.XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT = "21"
    settings.XUBIO_EXPORT_CUENTA_CONTABLE_CLIENTES = "Deudores por Venta"
    settings.XUBIO_EXPORT_PRODUCTO_DEFAULT = producto_default
    settings.XUBIO_MAPEO_PRODUCTOS_JSON = {}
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


def _presentar(escenario, datos, *, actor_clave: str = "a", **overrides):
    actor = escenario.actores[actor_clave]
    return presentar_solicitud_facturacion(
        actor=actor,
        datos={**datos, **overrides},
        token_presentacion=emitir_token(actor),
    )


def _json_resp(payload: Any, *, status: int = 200) -> RespuestaHttpXubio:
    return RespuestaHttpXubio(
        status=status,
        headers=(("Content-Type", "application/json; charset=utf-8"),),
        body=json.dumps(payload).encode("utf-8"),
    )


class TransporteXubioEmisionStub:
    """Transporte HTTP falso para `XubioClienteEmision` real: verifica URLs, SQL y flujo real."""

    def __init__(
        self,
        *,
        clientes_existentes: dict[str, dict[str, Any]] | None = None,
        nombres_homonimos_ocupados: set[str] | None = None,
        modo_numeracion: str = "automatico",
        comprobantes_previos: list[dict[str, Any]] | None = None,
        errores_emision_cola: list[RespuestaHttpXubio] | None = None,
        fallar_pdf: bool = False,
        tx_id_inicial: int = 9100000,
    ) -> None:
        self.clientes_por_cuit: dict[str, dict[str, Any]] = dict(clientes_existentes or {})
        self.nombres_ocupados: set[str] = set(nombres_homonimos_ocupados or ())
        self.modo_numeracion = modo_numeracion
        self.comprobantes_previos: list[dict[str, Any]] = list(comprobantes_previos or [])
        self.errores_emision_cola: list[RespuestaHttpXubio] = list(errores_emision_cola or [])
        self.fallar_pdf = fallar_pdf

        self._sig_cli_id = 600
        self._sig_tx_id = tx_id_inicial
        self._sig_num = 100
        self.comprobantes_por_tx: dict[int, dict[str, Any]] = {}
        self.ext_ids_emitidos: list[str] = []
        self.requests: list[tuple[str, str, Any]] = []

    def solicitar(
        self,
        *,
        metodo: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: int,
        max_bytes: int,
    ) -> RespuestaHttpXubio:
        assert not connection.in_atomic_block, (
            f"Llamada HTTP {metodo} {url} prohibida dentro de transacción SQL abierta."
        )
        assert "solicitarcae" not in url.lower(), "Nunca debe invocarse /solicitarCAE."

        parsed = urlsplit(url)
        path = parsed.path
        query = parse_qs(parsed.query)
        cuerpo_json = None
        if body and headers.get("Content-Type", "").startswith("application/json"):
            cuerpo_json = json.loads(body.decode("utf-8"))
        self.requests.append((metodo, url, cuerpo_json))

        # 1. OAuth2 Token
        if metodo == "POST" and path.endswith("/TokenEndpoint"):
            return _json_resp({"access_token": SENTINEL_TOKEN, "expires_in": 3600})

        # 2. Descarga binaria del PDF firmado
        if metodo == "GET" and parsed.hostname == "main.xubio.com":
            if self.fallar_pdf:
                return RespuestaHttpXubio(status=503, headers=(), body=b"Service Unavailable")
            return RespuestaHttpXubio(
                status=200,
                headers=(("Content-Type", "application/pdf"),),
                body=PDF_BYTES,
            )

        # 3. Catálogos
        if metodo == "GET" and path.endswith("/monedaBean"):
            return _json_resp(
                [{"ID": -2, "codigo": "PESOS_ARGENTINOS", "nombre": "Pesos Argentinos"}]
            )
        if metodo == "GET" and path.endswith("/puntoVentaBean"):
            return _json_resp(
                [
                    {
                        "puntoVentaId": 4821,
                        "nombre": "PV 00004",
                        "codigo": "00004",
                        "puntoVenta": "00004",
                        "modoNumeracion": self.modo_numeracion,
                        "factElectronicaConXB": 0,
                        "activo": 1,
                    }
                ]
            )
        if metodo == "GET" and path.endswith("/categoriaFiscal"):
            return _json_resp(
                [
                    {"ID": 1, "codigo": "RI", "nombre": "Responsable Inscripto"},
                    {"ID": 2, "codigo": "EX", "nombre": "Exento"},
                    {"ID": 3, "codigo": "CF", "nombre": "Consumidor Final"},
                    {"ID": 4, "codigo": "MT", "nombre": "Monotributista"},
                ]
            )
        if metodo == "GET" and path.endswith("/ProductoVentaBean"):
            return _json_resp(
                [
                    {"productoid": 88, "codigo": "SERV_COOP", "nombre": "Servicios Cooperadora"},
                    {"productoid": 89, "codigo": "OTRO_SERV", "nombre": "Servicio Especial"},
                ]
            )
        if metodo == "GET" and path.endswith("/centroDeCostoBean"):
            return _json_resp([{"ID": 9, "codigo": "GISTAQ", "nombre": "CC GISTAQ"}])

        # 4. Clientes
        if metodo == "GET" and path.endswith("/clienteBean"):
            num_ident = (query.get("numeroIdentificacion") or [""])[0]
            digitos = "".join(ch for ch in num_ident if ch.isdigit())
            existente = self.clientes_por_cuit.get(digitos)
            return _json_resp([existente] if existente else [])

        if metodo == "POST" and path.endswith("/clienteBean"):
            assert isinstance(cuerpo_json, dict)
            nombre = str(cuerpo_json.get("nombre") or "")
            if nombre in self.nombres_ocupados:
                return _json_resp(
                    {
                        "codeResponse": 400,
                        "description": f"Ya existe un cliente con el nombre {nombre}.",
                    },
                    status=400,
                )
            cuit_raw = str(cuerpo_json.get("CUIT") or "")
            cuit_dig = "".join(ch for ch in cuit_raw if ch.isdigit())
            self._sig_cli_id += 1
            creado = {
                "cliente_id": self._sig_cli_id,
                "nombre": nombre,
                "razonSocial": cuerpo_json.get("razonSocial", nombre),
                "CUIT": cuit_raw,
                "categoriaFiscal": cuerpo_json.get("categoriaFiscal"),
                "email": cuerpo_json.get("email", ""),
                "activo": 1,
            }
            self.clientes_por_cuit[cuit_dig] = creado
            return _json_resp(creado, status=201)

        # 5. Listado de comprobantes (autonumeración)
        if metodo == "GET" and path.endswith("/comprobanteVentaBean"):
            return _json_resp(
                list(self.comprobantes_previos) + list(self.comprobantes_por_tx.values())
            )

        # 6. Emisión POST /comprobanteVentaBean o POST /facturar
        if metodo == "POST" and (
            path.endswith("/comprobanteVentaBean") or path.endswith("/facturar")
        ):
            assert isinstance(cuerpo_json, dict)
            ext_id = str(cuerpo_json.get("externalId") or "")
            self.ext_ids_emitidos.append(ext_id)
            if self.errores_emision_cola:
                return self.errores_emision_cola.pop(0)

            self._sig_tx_id += 1
            self._sig_num += 1
            tx_id = self._sig_tx_id
            linea = cuerpo_json["transaccionProductoItems"][0]
            total = Decimal(str(linea["importe"])) + Decimal(str(linea["iva"]))
            cli_id = cuerpo_json["cliente"]["cliente_id"]
            cli_obj = next(
                c for c in self.clientes_por_cuit.values() if c["cliente_id"] == cli_id
            )
            num_doc = cuerpo_json.get("numeroDocumento") or f"C-00004-{self._sig_num:08d}"
            completo = {
                "transaccionid": tx_id,
                "tipo": 1,
                "numeroDocumento": num_doc,
                "fecha": cuerpo_json["fecha"],
                "importetotal": f"{total:.4f}",
                "moneda": {"ID": -2, "codigo": "PESOS_ARGENTINOS", "nombre": "Pesos Argentinos"},
                "puntoVenta": {"ID": 4821, "nombre": "PV 00004", "factElectronicaConXB": 0},
                "cliente": cli_obj,
                "externalId": ext_id,
                "descripcion": cuerpo_json["descripcion"],
                "CAE": None,
            }
            self.comprobantes_por_tx[tx_id] = completo
            # El POST devuelve mínimo (ID) para comprobar que la reconsulta GET es obligatoria.
            return _json_resp({"transaccionid": tx_id}, status=201)

        # 7. Reconsulta obligatoria GET /comprobanteVentaBean/{tx_id}
        if metodo == "GET" and "/comprobanteVentaBean/" in path:
            tx_str = path.rsplit("/", 1)[-1]
            tx_id = int(tx_str)
            return _json_resp(self.comprobantes_por_tx[tx_id])

        # 8. Enlace PDF temporal GET /imprimirPDF
        if metodo == "GET" and path.endswith("/imprimirPDF"):
            if self.fallar_pdf:
                return RespuestaHttpXubio(status=503, headers=(), body=b"Timeout imprimirPDF")
            return _json_resp({"urlPdf": SENTINEL_URL_PDF})

        raise AssertionError(f"Endpoint HTTP no esperado en transporte stub: {metodo} {url}")


# --- 1. Visibilidad exacta del botón y jerarquía btn-primary / btn-secondary en detalle ---


def test_boton_detalle_visibilidad_y_jerarquia_exacta(escenario, datos, settings):
    sol = _presentar(escenario, datos, importe_factura="15000.00")
    url_det = reverse("facturacion:detalle", args=[sol.pk])
    url_emitir = reverse("facturacion:emitir_xubio", args=[sol.pk])
    url_vincular = reverse("facturacion:vincular_xubio", args=[sol.pk])

    cli_op = Client()
    cli_op.force_login(escenario.usuarios["o"])

    # a) XUBIO_ENABLED=False, XUBIO_EMISION_ENABLED=False -> sin botones Xubio
    _activar_settings_emision(settings, xubio_enabled=False, emision_enabled=False)
    html_off = cli_op.get(url_det).content.decode()
    assert "Emitir factura en Xubio" not in html_off
    assert "Reintentar emisión en Xubio" not in html_off
    assert "Vincular desde Xubio" not in html_off

    # b) XUBIO_ENABLED=True, XUBIO_EMISION_ENABLED=False -> Vincular es btn-primary, Emitir ausente
    _activar_settings_emision(settings, xubio_enabled=True, emision_enabled=False)
    html_solo_vinc = cli_op.get(url_det).content.decode()
    assert "Emitir factura en Xubio" not in html_solo_vinc
    assert f'class="btn btn-primary btn-row" href="{url_vincular}"' in html_solo_vinc

    # c) XUBIO_ENABLED=False, XUBIO_EMISION_ENABLED=True -> sin botones Xubio
    _activar_settings_emision(settings, xubio_enabled=False, emision_enabled=True)
    html_flag_inconsistente = cli_op.get(url_det).content.decode()
    assert "Emitir factura en Xubio" not in html_flag_inconsistente
    assert "Vincular desde Xubio" not in html_flag_inconsistente

    # d) Ambos flags activos + operador + PRESENTADA sin factura ni lote abierto
    _activar_settings_emision(settings, xubio_enabled=True, emision_enabled=True)
    html_on = cli_op.get(url_det).content.decode()
    assert f'class="btn btn-primary btn-row" href="{url_emitir}"' in html_on
    assert "Emitir factura en Xubio" in html_on
    assert f'class="btn btn-secondary btn-row" href="{url_vincular}"' in html_on

    # e) Solicitante y lectura NO ven los botones
    for clave in ("a", "l"):
        cli_sin = Client()
        cli_sin.force_login(escenario.usuarios[clave])
        html_sin = cli_sin.get(url_det).content.decode()
        assert "Emitir factura en Xubio" not in html_sin
        assert "Reintentar emisión en Xubio" not in html_sin

    # f) Con ítem PENDIENTE en un lote -> sin botón emitir ni reintentar, Vincular vuelve a primario
    lote_excel = crear_lote_excel(escenario.actores["o"], [sol.pk])
    html_pend = cli_op.get(url_det).content.decode()
    assert "Emitir factura en Xubio" not in html_pend
    assert "Reintentar emisión en Xubio" not in html_pend
    assert f'class="btn btn-primary btn-row" href="{url_vincular}"' in html_pend

    # g) Con ítem ERROR_EMISION en lote API -> muestra «Reintentar emisión en Xubio» (btn-primary)
    sol_err = _presentar(escenario, datos, importe_factura="8000.00")
    lote_api = LoteExportacionXubio.objects.create(
        modo=ModoLoteXubio.API,
        estado=EstadoLoteXubio.PENDIENTE_CONCILIACION,
        etiqueta=f"Emisión individual #{sol_err.pk}",
        parametros_json={},
        actor=escenario.usuarios["o"],
    )
    ItemLoteExportacionXubio.objects.create(
        lote=lote_api,
        solicitud=sol_err,
        numero_control=1,
        marca_conciliacion=f"COOP-SOL-{sol_err.pk}",
        nombre_cliente_canonico=sol_err.nombre_receptor,
        cuit_receptor=sol_err.cuit_receptor,
        condicion_iva_xubio="Responsable Inscripto",
        email_cliente=sol_err.email_envio_factura,
        producto_xubio="Servicios Cooperadora",
        importe_exportado=Decimal("8000.00"),
        detalle_exportado=sol_err.detalle_factura,
        estado=EstadoItemLoteXubio.ERROR_EMISION,
        detalle_error="Error temporal en Xubio",
    )
    html_err = cli_op.get(reverse("facturacion:detalle", args=[sol_err.pk])).content.decode()
    url_emitir_err = reverse("facturacion:emitir_xubio", args=[sol_err.pk])
    url_vinc_err = reverse("facturacion:vincular_xubio", args=[sol_err.pk])
    assert "Emitir factura en Xubio" not in html_err
    assert f'class="btn btn-primary btn-row" href="{url_emitir_err}"' in html_err
    assert "Reintentar emisión en Xubio" in html_err
    assert f'class="btn btn-secondary btn-row" href="{url_vinc_err}"' in html_err

    # h) OBSERVADA y ya facturada -> sin botón emitir, Vincular vuelve a btn-primary
    sol_obs = _presentar(escenario, datos, importe_factura="5000.00")
    observar_solicitud_facturacion(
        actor=escenario.actores["o"],
        numero_publico=sol_obs.pk,
        motivo="Revisar razón social",
        version_esperada=sol_obs.version_concurrencia,
    )
    html_obs = cli_op.get(reverse("facturacion:detalle", args=[sol_obs.pk])).content.decode()
    assert "Emitir factura en Xubio" not in html_obs
    url_vinc_obs = reverse("facturacion:vincular_xubio", args=[sol_obs.pk])
    assert f'class="btn btn-primary btn-row" href="{url_vinc_obs}"' in html_obs

    sol_fact = _presentar(escenario, datos, importe_factura="6000.00")
    registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=sol_fact.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": 4,
            "numero": 7701,
            "fecha_emision": "2026-12-20",
            "importe": "6000.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=None,
    )
    html_fact = cli_op.get(reverse("facturacion:detalle", args=[sol_fact.pk])).content.decode()
    assert "Emitir factura en Xubio" not in html_fact
    assert lote_excel.pk is not None


# --- 2. Flujo completo GET -> POST emitir (homónimos, autonumeración, facturar, GET, PDF) ---


def test_flujo_completo_emision_individual_transporte_real_homonimos_autonum_y_facturar(
    escenario, datos, settings, monkeypatch
):
    cfg = _activar_settings_emision(settings, modo_emision=MODO_EMISION_COMPROBANTE_VENTA)
    sol_1 = _presentar(
        escenario,
        datos,
        cuit_receptor=CUIT_A,
        nombre_receptor="Cliente Homonimo SA",
        importe_factura="18500.00",
    )

    transporte_1 = TransporteXubioEmisionStub(
        nombres_homonimos_ocupados={"Cliente Homonimo SA"},
        modo_numeracion="editablesugerido",
        comprobantes_previos=[
            {"tipo": 1, "numeroDocumento": "C-00004-00000014"},
            {"tipo": 1, "numeroDocumento": "B-00004-00000099"},
        ],
    )
    cliente_1 = XubioClienteEmision(config=cfg, transporte=transporte_1)
    monkeypatch.setattr(EmitirFacturaXubioView, "obtener_cliente", lambda self: cliente_1)

    cli = Client()
    cli.force_login(escenario.usuarios["o"])
    url_emitir_1 = reverse("facturacion:emitir_xubio", args=[sol_1.pk])

    # GET inicial: vista previa sin llamadas a Xubio y etiqueta por defecto
    resp_get = cli.get(url_emitir_1)
    assert resp_get.status_code == 200
    assert transporte_1.requests == []
    html_get = resp_get.content.decode()
    assert f"Emisión individual #{sol_1.pk}" in html_get
    assert f"COOP-SOL-{sol_1.pk}" in html_get
    assert "Lista para emitir" in html_get
    assert "Emitir factura en Xubio (sin CAE)" in html_get
    assert '<details class="ui-details fac-lote-fiscal-details">' in html_get  # plegado

    # POST emitir: alta cliente con desambiguación homónima, autonumeración #15, GET y PDF
    resp_post = cli.post(
        url_emitir_1,
        {
            "accion": "emitir",
            "etiqueta": f"Emisión individual #{sol_1.pk}",
            "fecha_comprobante": "2026-12-22",
            "fecha_vencimiento": "2026-12-22",
            "letra": "C",
            "punto_venta": "00004",
            "numero_inicial": "",
            "producto_default": "Servicios Cooperadora",
            "modo_iva": "EXENTO_SIN_IVA",
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
            "incluir_centro_costo_presente": "1",
            "incluir_centro_costo": "on",
        },
        follow=True,
    )
    assert resp_post.redirect_chain == [(reverse("facturacion:detalle", args=[sol_1.pk]), 302)]
    assert resp_post.status_code == 200
    html_det = resp_post.content.decode()
    assert "emitida en Xubio (sin CAE) y vinculada con su PDF privado" in html_det
    assert SENTINEL_CLIENT_SECRET not in html_det
    assert SENTINEL_TOKEN not in html_det
    assert SENTINEL_URL_PDF not in html_det

    # Verificar alta homónima (2 POST /clienteBean, 2.º con CUIT en nombre), autonumeración y GET
    posts_cli = [
        body for m, u, body in transporte_1.requests if m == "POST" and u.endswith("/clienteBean")
    ]
    assert len(posts_cli) == 2
    assert posts_cli[0]["nombre"] == "Cliente Homonimo SA"
    assert posts_cli[1]["nombre"] == f"Cliente Homonimo SA ({CUIT_A_GUIONES})"

    posts_comp = [
        body
        for m, u, body in transporte_1.requests
        if m == "POST" and u.endswith("/comprobanteVentaBean")
    ]
    assert len(posts_comp) == 1
    assert posts_comp[0]["numeroDocumento"] == "C-00004-00000015"
    assert posts_comp[0]["externalId"] == str(sol_1.clave_idempotencia)
    assert posts_comp[0]["condicionDePago"] == 1
    assert "transaccionCobranzaItems" not in posts_comp[0]

    gets_reconsulta = [
        u for m, u, _ in transporte_1.requests if m == "GET" and "/comprobanteVentaBean/" in u
    ]
    assert len(gets_reconsulta) == 1
    assert all("solicitarcae" not in u.lower() for _, u, _ in transporte_1.requests)

    # Persistencia: lote API conciliado, factura vinculada, PDF privado, sin cobro ni cierre
    sol_1.refresh_from_db()
    assert sol_1.estado == EstadoSolicitudFacturacion.PRESENTADA
    comp_1 = ComprobanteExterno.objects.get(solicitud=sol_1)
    assert comp_1.tipo == ComprobanteExterno.Tipo.FACTURA
    assert comp_1.numero == 15
    assert comp_1.procedencia == "EXTERNO_XUBIO"
    assert comp_1.documento is not None
    assert comp_1.vinculo_xubio.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO
    assert comp_1.vinculo_xubio.external_id == str(sol_1.clave_idempotencia)
    assert comp_1.vinculo_xubio.cae == ""
    assert CobroExterno.objects.count() == 0
    assert EnvioComprobante.objects.count() == 0
    assert Documento.objects.count() == 1
    lote_1 = LoteExportacionXubio.objects.get()
    assert lote_1.modo == ModoLoteXubio.API
    assert lote_1.estado == EstadoLoteXubio.CONCILIADO

    # Subcaso B: Reuso de cliente existente por CUIT + modo `facturar` en PV automático
    cfg_fact = _activar_settings_emision(settings, modo_emision=MODO_EMISION_FACTURAR)
    sol_2 = _presentar(
        escenario,
        datos,
        cuit_receptor=CUIT_B,
        nombre_receptor="Cliente Existente SRL",
        importe_factura="9200.00",
    )
    transporte_2 = TransporteXubioEmisionStub(
        clientes_existentes={
            CUIT_B: {
                "cliente_id": 777,
                "nombre": "Cliente Existente SRL",
                "CUIT": CUIT_B_GUIONES,
                "activo": 1,
            }
        },
        modo_numeracion="automatico",
        tx_id_inicial=9200000,
    )
    cliente_2 = XubioClienteEmision(config=cfg_fact, transporte=transporte_2)
    monkeypatch.setattr(EmitirFacturaXubioView, "obtener_cliente", lambda self: cliente_2)

    resp_fact = cli.post(
        reverse("facturacion:emitir_xubio", args=[sol_2.pk]),
        {"accion": "emitir"},
    )
    assert resp_fact.status_code == 302, resp_fact.content.decode()
    assert resp_fact["Location"] == reverse("facturacion:detalle", args=[sol_2.pk])
    assert not any(m == "POST" and u.endswith("/clienteBean") for m, u, _ in transporte_2.requests)
    posts_fact = [
        body for m, u, body in transporte_2.requests if m == "POST" and u.endswith("/facturar")
    ]
    assert len(posts_fact) == 1
    assert posts_fact[0]["cliente"]["cliente_id"] == 777
    assert "numeroDocumento" not in posts_fact[0]
    assert all("solicitarcae" not in u.lower() for _, u, _ in transporte_2.requests)

    # Subcaso C: Guarda PV editable en modo `facturar` corta antes de POST /facturar
    sol_3 = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="4500.00")
    transporte_3 = TransporteXubioEmisionStub(modo_numeracion="editablesugerido")
    cliente_3 = XubioClienteEmision(config=cfg_fact, transporte=transporte_3)
    monkeypatch.setattr(EmitirFacturaXubioView, "obtener_cliente", lambda self: cliente_3)

    resp_guard = cli.post(
        reverse("facturacion:emitir_xubio", args=[sol_3.pk]),
        {"accion": "emitir"},
    )
    assert resp_guard.status_code == 200
    html_guard = resp_guard.content.decode()
    assert "XUBIO_MODO_EMISION=comprobante_venta" in html_guard
    assert "numeración editable/manual" in html_guard
    assert not any(m == "POST" and u.endswith("/facturar") for m, u, _ in transporte_3.requests)


# --- 3. Fallo sólo de PDF tras emitir -> PENDIENTE_REINTENTO sin reemitir ---


def test_fallo_solo_pdf_vincula_pendiente_reintento_sin_reemitir(
    escenario, datos, settings, monkeypatch
):
    cfg = _activar_settings_emision(settings)
    sol = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="14000.00")
    transporte = TransporteXubioEmisionStub(fallar_pdf=True)
    cliente = XubioClienteEmision(config=cfg, transporte=transporte)
    monkeypatch.setattr(EmitirFacturaXubioView, "obtener_cliente", lambda self: cliente)

    cli = Client()
    cli.force_login(escenario.usuarios["o"])
    resp = cli.post(
        reverse("facturacion:emitir_xubio", args=[sol.pk]),
        {"accion": "emitir"},
        follow=True,
    )
    assert resp.redirect_chain == [(reverse("facturacion:detalle", args=[sol.pk]), 302)]
    html_det = resp.content.decode()
    assert "vinculada sin PDF" in html_det
    assert "PDF pendiente de reintento" in html_det
    assert "Reintentar descarga de PDF desde Xubio" in html_det
    assert "Emitir factura en Xubio" not in html_det

    comp = ComprobanteExterno.objects.get(solicitud=sol)
    assert comp.documento is None
    assert comp.vinculo_xubio.estado_pdf == VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO
    assert len(transporte.ext_ids_emitidos) == 1

    # Reintentar sólo PDF desde el detalle sin volver a emitir
    transporte.fallar_pdf = False
    monkeypatch.setattr(ReintentarPdfXubioView, "obtener_cliente", lambda self: cliente)
    rev = diagnostico(sol)["revision"]
    resp_pdf = cli.post(
        reverse(
            "facturacion:reintentar_pdf_xubio",
            kwargs={"numero": sol.pk, "comprobante_id": comp.pk},
        ),
        {"revision": rev},
    )
    assert resp_pdf.status_code == 302
    assert len(transporte.ext_ids_emitidos) == 1  # nunca reemitió
    comp_vigente = ComprobanteExterno.objects.get(solicitud=sol)
    assert comp_vigente.documento is not None
    assert comp_vigente.vinculo_xubio.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO


# --- 4. Error de emisión -> ERROR_EMISION sanitizado + reintento seguro con mismo externalId ---


def test_error_emision_y_reintento_mismo_external_id_sanitizado(
    escenario, datos, settings, monkeypatch
):
    cfg = _activar_settings_emision(settings)
    sol = _presentar(escenario, datos, cuit_receptor=CUIT_A, importe_factura="22000.00")
    transporte = TransporteXubioEmisionStub(
        errores_emision_cola=[
            _json_resp(
                {
                    "codeResponse": 400,
                    "description": (
                        f"Fallo temporal {SENTINEL_CLIENT_SECRET} {SENTINEL_URL_PDF}"
                    ),
                },
                status=400,
            ),
            RespuestaHttpXubio(status=503, headers=(), body=b"Xubio 503"),
        ]
    )
    cliente = XubioClienteEmision(config=cfg, transporte=transporte)
    monkeypatch.setattr(EmitirFacturaXubioView, "obtener_cliente", lambda self: cliente)

    cli = Client()
    cli.force_login(escenario.usuarios["o"])
    url_emitir = reverse("facturacion:emitir_xubio", args=[sol.pk])

    # 1. Primer intento falla -> renderiza misma vista con detalle sanitizado y recuperación
    resp_err = cli.post(url_emitir, {"accion": "emitir"})
    assert resp_err.status_code == 200
    html_err = resp_err.content.decode()
    assert "Error al emitir la factura en Xubio" in html_err
    assert "Fallo temporal" in html_err
    assert SENTINEL_CLIENT_SECRET not in html_err
    assert SENTINEL_URL_PDF not in html_err
    assert "sig=no-guardar-904" not in html_err
    assert 'value="reintentar"' in html_err
    assert "Reintentar emisión en Xubio" in html_err

    item = ItemLoteExportacionXubio.objects.select_related("lote").get(solicitud=sol)
    assert item.estado == EstadoItemLoteXubio.ERROR_EMISION
    assert SENTINEL_CLIENT_SECRET not in item.detalle_error
    assert SENTINEL_URL_PDF not in item.detalle_error
    assert reverse("facturacion:xubio_lote_detalle", kwargs={"lote_id": item.lote_id}) in html_err

    # GET posterior muestra la pantalla de recuperación sin hacer llamadas a Xubio
    llamadas_antes_get = len(transporte.requests)
    resp_get_rec = cli.get(url_emitir)
    assert resp_get_rec.status_code == 200
    assert len(transporte.requests) == llamadas_antes_get
    assert "Reintentar emisión en Xubio" in resp_get_rec.content.decode()

    # POST accion="emitir" mientras existe ERROR_EMISION -> 409 sin llamar a Xubio
    resp_emitir_dup = cli.post(url_emitir, {"accion": "emitir"})
    assert resp_emitir_dup.status_code == 409
    assert len(transporte.requests) == llamadas_antes_get

    # 2. Primer reintento vuelve a fallar (503) -> muestra error actualizado y permite reintentar
    resp_retry_fail = cli.post(url_emitir, {"accion": "reintentar"})
    assert resp_retry_fail.status_code == 200
    html_retry_fail = resp_retry_fail.content.decode()
    assert "503" in html_retry_fail
    assert 'value="reintentar"' in html_retry_fail

    # 3. Segundo reintento concilia con el MISMO externalId y redirige al detalle
    resp_retry_ok = cli.post(url_emitir, {"accion": "reintentar"}, follow=True)
    assert resp_retry_ok.redirect_chain == [(reverse("facturacion:detalle", args=[sol.pk]), 302)]
    assert resp_retry_ok.status_code == 200
    assert "emitida en Xubio (sin CAE)" in resp_retry_ok.content.decode()

    # Todos los intentos enviaron exactamente el mismo externalId
    assert transporte.ext_ids_emitidos == [str(sol.clave_idempotencia)] * 3
    item.refresh_from_db()
    assert item.estado == EstadoItemLoteXubio.CONCILIADO
    assert item.comprobante is not None
    assert item.detalle_error == ""
    sol.refresh_from_db()
    assert sol.estado == EstadoSolicitudFacturacion.PRESENTADA
    assert CobroExterno.objects.count() == 0
    assert EnvioComprobante.objects.count() == 0


# --- 5. Overrides fiscales, vista previa sin JS y requisitos de entorno faltantes ---


def test_overrides_fiscales_vista_previa_sin_js_y_requisitos_entorno(
    escenario, datos, settings, monkeypatch
):
    _activar_settings_emision(settings, producto_default="")

    def _prohibido(*args, **kwargs):
        raise AssertionError("No debe llamar a Xubio al previsualizar o con requisitos faltantes.")

    monkeypatch.setattr(EmitirFacturaXubioView, "obtener_cliente", _prohibido)

    sol = _presentar(escenario, datos, importe_factura="12100.00")
    cli = Client()
    cli.force_login(escenario.usuarios["o"])
    url_emitir = reverse("facturacion:emitir_xubio", args=[sol.pk])

    # Sin producto configurado -> <details open>, bloqueada, botón emitir deshabilitado
    resp_sin_prod = cli.get(url_emitir)
    assert resp_sin_prod.status_code == 200
    html_sin_prod = resp_sin_prod.content.decode()
    assert '<details class="ui-details fac-lote-fiscal-details" open>' in html_sin_prod
    assert "Bloqueada" in html_sin_prod
    assert 'name="accion" value="emitir" class="btn btn-primary" disabled' in html_sin_prod

    # POST previsualizar sin JS con overrides fiscales (Factura A, IVA precio final, sin CC)
    resp_prev = cli.post(
        url_emitir,
        {
            "accion": "previsualizar",
            "etiqueta": "Override fiscal prueba",
            "fecha_comprobante": "2026-12-22",
            "fecha_vencimiento": "2026-12-30",
            "letra": "A",
            "punto_venta": "00009",
            "numero_inicial": "55",
            "producto_default": "Servicio Especial",
            "modo_iva": "GRAVADO_PRECIO_FINAL",
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
            "incluir_centro_costo_presente": "1",
        },
    )
    assert resp_prev.status_code == 200
    html_prev = resp_prev.content.decode()
    assert "Factura A-00009" in html_prev
    assert "Servicio Especial" in html_prev
    assert "Neto $ 10.000,00" in html_prev
    assert "IVA $ 2.100,00" in html_prev
    assert "Sin asignar" in html_prev  # centro de costo desmarcado
    assert "Override fiscal prueba" in html_prev
    assert 'name="accion" value="emitir" class="btn btn-primary">' in html_prev

    # Errores en campos fiscales -> 400 y <details open> con aria-invalid y enlaces de error
    resp_bad = cli.post(
        url_emitir,
        {
            "accion": "previsualizar",
            "fecha_comprobante": "2026-12-22",
            "letra": "99",
            "punto_venta": "abc",
            "producto_default": "Servicios Cooperadora",
            "modo_iva": "EXENTO_SIN_IVA",
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
        },
    )
    assert resp_bad.status_code == 400
    html_bad = resp_bad.content.decode()
    assert '<details class="ui-details fac-lote-fiscal-details" open>' in html_bad
    assert 'href="#id_letra"' in html_bad
    assert 'href="#id_punto_venta"' in html_bad

    # Requisitos de entorno faltantes (evaluar_requisitos_emision_api) -> advertencia y 503 en POST
    settings.XUBIO_EXPORT_PRODUCTO_DEFAULT = "Servicios Cooperadora"
    settings.XUBIO_PUNTO_VENTA_ID = None
    settings.XUBIO_EMPRESA_ID = ""
    settings.XUBIO_CUIT_EMISOR = ""

    resp_req_get = cli.get(url_emitir)
    assert resp_req_get.status_code == 200
    html_req = resp_req_get.content.decode()
    assert "XUBIO_PUNTO_VENTA_ID" in html_req
    assert "XUBIO_EMPRESA_ID" in html_req
    assert "XUBIO_CUIT_EMISOR" in html_req
    assert 'name="accion" value="emitir" class="btn btn-primary" disabled' in html_req

    resp_req_post = cli.post(url_emitir, {"accion": "emitir"})
    assert resp_req_post.status_code == 503
    assert "XUBIO_PUNTO_VENTA_ID" in resp_req_post.content.decode()


# --- 6. Seguridad y concurrencia estricta (404 / 403 / 409) sin llamadas salientes a Xubio ---


def test_seguridad_y_concurrencia_sin_llamadas_salientes(escenario, datos, settings, monkeypatch):
    def _prohibido(*args, **kwargs):
        raise AssertionError("Prohibido llamar a Xubio cuando falla seguridad.")

    monkeypatch.setattr(EmitirFacturaXubioView, "obtener_cliente", _prohibido)

    sol_a = _presentar(escenario, datos, actor_clave="a", importe_factura="5000.00")
    url_a = reverse("facturacion:emitir_xubio", args=[sol_a.pk])

    cli_op = Client()
    cli_op.force_login(escenario.usuarios["o"])

    # a) Feature flags apagados -> 404 (GET y POST)
    _activar_settings_emision(settings, xubio_enabled=True, emision_enabled=False)
    assert cli_op.get(url_a).status_code == 404
    assert cli_op.post(url_a, {"accion": "emitir"}).status_code == 404

    _activar_settings_emision(settings, xubio_enabled=False, emision_enabled=True)
    assert cli_op.get(url_a).status_code == 404
    assert cli_op.post(url_a, {"accion": "emitir"}).status_code == 404

    _activar_settings_emision(settings, xubio_enabled=True, emision_enabled=True)

    # b) Inexistente o solicitud ajena -> 404 (GET y POST)
    url_inex = reverse("facturacion:emitir_xubio", args=[999999])
    assert cli_op.get(url_inex).status_code == 404
    assert cli_op.post(url_inex, {"accion": "emitir"}).status_code == 404

    cli_b = Client()
    cli_b.force_login(escenario.usuarios["b"])
    assert cli_b.get(url_a).status_code == 404
    assert cli_b.post(url_a, {"accion": "emitir"}).status_code == 404

    # c) Solicitante sobre propia y cuenta de lectura sin permiso -> 403 (GET y POST)
    for clave in ("a", "l"):
        cli_sin = Client()
        cli_sin.force_login(escenario.usuarios[clave])
        assert cli_sin.get(url_a).status_code == 403
        assert cli_sin.post(url_a, {"accion": "emitir"}).status_code == 403

    # d.1) OBSERVADA -> 409 (GET y POST)
    sol_obs = _presentar(escenario, datos, importe_factura="5000.00")
    observar_solicitud_facturacion(
        actor=escenario.actores["o"],
        numero_publico=sol_obs.pk,
        motivo="Datos incompletos",
        version_esperada=sol_obs.version_concurrencia,
    )
    url_obs = reverse("facturacion:emitir_xubio", args=[sol_obs.pk])
    assert cli_op.get(url_obs).status_code == 409
    assert cli_op.post(url_obs, {"accion": "emitir"}).status_code == 409

    # d.2) ANULADA -> 409 (GET y POST)
    from django.contrib.auth.models import Group
    from django.core.files.uploadedfile import SimpleUploadedFile

    from facturacion.cobros import registrar_cobro
    from identidad.services import actor_para_usuario

    escenario.usuarios["o"].groups.add(
        Group.objects.get(name="facturacion_resolucion"),
        Group.objects.get(name="facturacion_verificacion_cobros"),
        Group.objects.get(name="documentos_revision"),
    )
    actor_res = actor_para_usuario(escenario.usuarios["o"])

    sol_an = _presentar(escenario, datos, importe_factura="5000.00")
    resolver_tramite(
        actor=actor_res,
        numero=sol_an.pk,
        accion="anular",
        motivo="Solicitud duplicada",
        revision_esperada=diagnostico(sol_an)["revision"],
    )
    url_an = reverse("facturacion:emitir_xubio", args=[sol_an.pk])
    assert cli_op.get(url_an).status_code == 409
    assert cli_op.post(url_an, {"accion": "emitir"}).status_code == 409

    # d.3) Ya facturada -> 409 (GET y POST)
    sol_fact = _presentar(escenario, datos, importe_factura="5000.00")
    registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=sol_fact.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": 4,
            "numero": 8801,
            "fecha_emision": "2026-12-20",
            "importe": "5000.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=None,
    )
    url_fact = reverse("facturacion:emitir_xubio", args=[sol_fact.pk])
    assert cli_op.get(url_fact).status_code == 409
    assert cli_op.post(url_fact, {"accion": "emitir"}).status_code == 409

    # d.4) CERRADA -> 409 (GET y POST)
    sol_cerr = _presentar(escenario, datos, importe_factura="5000.00")
    registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=sol_cerr.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": 4,
            "numero": 8802,
            "fecha_emision": "2026-12-20",
            "importe": "5000.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=None,
    )
    # Registrar cobro confirmado para poder cerrar limpiamente
    registrar_cobro(
        actor=actor_res,
        numero=sol_cerr.pk,
        datos={
            "medio": "BNA_COMUN",
            "fecha_operacion": "2026-12-20",
            "numero_operacion": "OP-CERR-277",
            "importe": "5000.00",
            "confirmar_al_registrar": "on",
        },
        archivo=SimpleUploadedFile("cobro.pdf", PDF_BYTES, content_type="application/pdf"),
    )
    resolver_tramite(
        actor=actor_res,
        numero=sol_cerr.pk,
        accion="cerrar",
        motivo="",
        revision_esperada=diagnostico(sol_cerr)["revision"],
    )
    sol_cerr.refresh_from_db()
    assert sol_cerr.estado == EstadoSolicitudFacturacion.CERRADA
    url_cerr = reverse("facturacion:emitir_xubio", args=[sol_cerr.pk])
    assert cli_op.get(url_cerr).status_code == 409
    assert cli_op.post(url_cerr, {"accion": "emitir"}).status_code == 409

    # d.5) Ítem PENDIENTE en lote -> 409 (GET y POST) con enlace al detalle del lote
    lote_pend = crear_lote_excel(escenario.actores["o"], [sol_a.pk])
    resp_pend_get = cli_op.get(url_a)
    assert resp_pend_get.status_code == 409
    html_pend = resp_pend_get.content.decode()
    assert lote_pend.codigo_visible in html_pend
    assert reverse("facturacion:xubio_lote_detalle", kwargs={"lote_id": lote_pend.pk}) in html_pend
    assert cli_op.post(url_a, {"accion": "emitir"}).status_code == 409
