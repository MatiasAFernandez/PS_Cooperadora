"""Pruebas unitarias sin BD ni red para emisión asistida Xubio por API (#257)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.template.loader import render_to_string
from django.test import RequestFactory

from facturacion.choices import CondicionIVA
from facturacion.emision_xubio import (
    MAX_TANDA_EMISION_API,
    _ejecutar_fase_http_emision,
    _TrabajoEmisionItem,
    evaluar_requisitos_emision_api,
)
from facturacion.integraciones.xubio import (
    RespuestaHttpXubio,
    XubioAutenticacionError,
    XubioClienteLectura,
    XubioConfig,
    XubioConfiguracionError,
    XubioDeshabilitadoError,
    XubioError,
    XubioFuncionalError,
    XubioNoDisponibleError,
)
from facturacion.integraciones.xubio_emision import (
    MODO_EMISION_COMPROBANTE_VENTA,
    MODO_EMISION_FACTURAR,
    XubioClienteEmision,
    XubioEmisionConfig,
    XubioOperacionProhibidaError,
    XubioPostLecturaError,
    calcular_siguiente_numero_comprobante,
    cargar_config_emision_xubio,
    construir_payload_cliente_xubio,
    construir_payload_comprobante_xubio,
    emision_api_habilitada,
    punto_venta_requiere_numeracion_manual,
    resolver_catalogos_emision,
    sanitizar_detalle_error_emision,
)
from facturacion.integraciones.xubio_normalizacion import normalizar_comprobante_venta
from facturacion.lotes_xubio import _evaluar_solicitudes_para_lote, validar_parametros_lote_excel
from facturacion.xubio_mapeos import (
    MODO_IVA_EXENTO_SIN_IVA,
    MODO_IVA_GRAVADO_NETO_MAS_IVA,
    MODO_IVA_GRAVADO_PRECIO_FINAL,
    desambiguar_nombre_homonimo,
    resumen_configuracion_xubio,
)
from identidad.services import Actor

CUIT_EMISOR = "30700000997"
CUIT_A = "30712345671"
CUIT_A_GUIONES = "30-71234567-1"
CUIT_B = "30700000016"
CUIT_B_GUIONES = "30-70000001-6"

SENTINEL_CLIENT_ID = "cid-emision-sintetico-701"
SENTINEL_CLIENT_SECRET = "csec-emision-sintetico-no-filtrar-702"
SENTINEL_TOKEN_1 = "token-emision-sintetico-703"
SENTINEL_TOKEN_2 = "token-emision-renovado-704"
SENTINEL_URL_PDF = "https://main.xubio.com/pdf/descarga?sig=efimera-no-filtrar-705"

REPO_ROOT = Path(__file__).resolve().parents[2]


class TransporteFalso:
    """Doble de transporte HTTPS en memoria para pruebas unitarias deterministas."""

    def __init__(self, respuestas: list[RespuestaHttpXubio | Exception]) -> None:
        self._respuestas = list(respuestas)
        self.llamadas: list[dict[str, Any]] = []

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
        self.llamadas.append(
            {
                "metodo": metodo,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
                "max_bytes": max_bytes,
            }
        )
        if not self._respuestas:
            raise AssertionError(f"Llamada HTTP inesperada: {metodo} {url}")
        siguiente = self._respuestas.pop(0)
        if isinstance(siguiente, Exception):
            raise siguiente
        return siguiente


def _resp_json(
    payload: Any,
    *,
    status: int = 200,
    headers: tuple[tuple[str, str], ...] = (("Content-Type", "application/json"),),
) -> RespuestaHttpXubio:
    return RespuestaHttpXubio(
        status=status,
        headers=headers,
        body=json.dumps(payload).encode("utf-8"),
    )


def _resp_token(token: str = SENTINEL_TOKEN_1, *, expires_in: int = 3600) -> RespuestaHttpXubio:
    return _resp_json({"access_token": token, "expires_in": expires_in, "token_type": "bearer"})


def _config_base(**overrides: Any) -> XubioConfig:
    base = {
        "enabled": True,
        "api_base_url": "https://xubio.com/API/1.1",
        "allowed_hosts": ("xubio.com", "main.xubio.com"),
        "client_id": SENTINEL_CLIENT_ID,
        "client_secret": SENTINEL_CLIENT_SECRET,
        "empresa_id": "EMP_DEMO_01",
        "cuit_emisor": CUIT_EMISOR,
        "timeout_seconds": 20,
        "permitir_sin_cae": True,
    }
    base.update(overrides)
    return XubioConfig(**base)


def _config_emision(**overrides: Any) -> XubioEmisionConfig:
    base_overrides = overrides.pop("base_overrides", {})
    base = _config_base(**base_overrides)
    datos: dict[str, Any] = {
        "base": base,
        "emision_enabled": True,
        "modo_emision": MODO_EMISION_COMPROBANTE_VENTA,
        "punto_venta_id": 4821,
        "deposito_id": None,
        "circuito_contable_id": None,
    }
    datos.update(overrides)
    return XubioEmisionConfig(**datos)


# --- 1. Settings por defecto, validación ImproperlyConfigured y resumen sin secretos ---


def test_settings_emision_defaults_y_resumen_sin_secretos(settings):
    assert settings.XUBIO_EMISION_ENABLED is False
    assert settings.XUBIO_MODO_EMISION == "comprobante_venta"
    assert settings.XUBIO_PUNTO_VENTA_ID is None
    assert settings.XUBIO_DEPOSITO_ID is None
    assert settings.XUBIO_CIRCUITO_CONTABLE_ID is None
    assert emision_api_habilitada() is False

    # Si XUBIO_ENABLED=False aunque XUBIO_EMISION_ENABLED=True -> sigue apagada
    fuente_mitad = SimpleNamespace(
        XUBIO_ENABLED=False,
        XUBIO_EMISION_ENABLED=True,
        XUBIO_MODO_EMISION="facturar",
        XUBIO_PUNTO_VENTA_ID=4821,
    )
    assert emision_api_habilitada(fuente_mitad) is False
    with pytest.raises(XubioDeshabilitadoError):
        cargar_config_emision_xubio(fuente_mitad)
    res_mitad = resumen_configuracion_xubio(fuente_mitad)
    assert res_mitad["emision_api"]["habilitada"] is False

    # Ambas activas -> habilitada=True y sin exponer secretos
    fuente_activa = SimpleNamespace(
        XUBIO_ENABLED=True,
        XUBIO_EMISION_ENABLED=True,
        XUBIO_MODO_EMISION="facturar",
        XUBIO_PUNTO_VENTA_ID=4821,
        XUBIO_DEPOSITO_ID=12,
        XUBIO_CIRCUITO_CONTABLE_ID=34,
        XUBIO_CLIENT_ID=SENTINEL_CLIENT_ID,
        XUBIO_CLIENT_SECRET=SENTINEL_CLIENT_SECRET,
        XUBIO_EMPRESA_ID="EMP-SECRETA-99",
        XUBIO_CUIT_EMISOR=CUIT_EMISOR,
    )
    res_activo = resumen_configuracion_xubio(fuente_activa)
    assert res_activo["emision_api"] == {
        "habilitada": True,
        "modo_emision": "facturar",
        "punto_venta_id": 4821,
        "deposito_id": 12,
        "circuito_contable_id": 34,
    }
    serializado = repr(res_activo)
    assert SENTINEL_CLIENT_ID not in serializado
    assert SENTINEL_CLIENT_SECRET not in serializado
    assert "EMP-SECRETA-99" not in serializado


@pytest.mark.parametrize(
    ("env_extra", "texto_esperado"),
    [
        ({"XUBIO_MODO_EMISION": "solicitarCAE"}, "XUBIO_MODO_EMISION"),
        ({"XUBIO_MODO_EMISION": "invalido"}, "XUBIO_MODO_EMISION"),
        ({"XUBIO_PUNTO_VENTA_ID": "0"}, "XUBIO_PUNTO_VENTA_ID"),
        ({"XUBIO_PUNTO_VENTA_ID": "-3"}, "XUBIO_PUNTO_VENTA_ID"),
        ({"XUBIO_PUNTO_VENTA_ID": "abc"}, "XUBIO_PUNTO_VENTA_ID"),
        ({"XUBIO_DEPOSITO_ID": "0"}, "XUBIO_DEPOSITO_ID"),
        ({"XUBIO_CIRCUITO_CONTABLE_ID": "-2"}, "XUBIO_CIRCUITO_CONTABLE_ID"),
    ],
)
def test_settings_rechaza_variables_emision_invalidas_con_improperly_configured(
    env_extra, texto_esperado
):
    env = {**os.environ, "DJANGO_DEBUG": "true", **env_extra}
    codigo = (
        "import importlib, cooperadora.settings as s; "
        "importlib.reload(s)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", codigo],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "ImproperlyConfigured" in proc.stderr
    assert texto_esperado in proc.stderr


# --- 2. Bloqueo duro contra /solicitarCAE y cliente de lectura intacto ---


@pytest.mark.parametrize(
    "recurso_prohibido",
    [
        "/solicitarCAE",
        "/SOLICITARCAE",
        "/SolicitarCae",
        "/comprobanteVentaBean/solicitarCAE",
        "/%73olicitarCAE",
        "/solicitarcae?id=123",
    ],
)
def test_bloqueo_duro_contra_solicitar_cae_sin_http(recurso_prohibido):
    transporte = TransporteFalso([])
    cliente = XubioClienteEmision(config=_config_emision(), transporte=transporte)

    with pytest.raises((XubioOperacionProhibidaError, XubioError, ValueError)) as exc_info:
        cliente._post_json(recurso_prohibido, {"transaccionid": 999})
    assert "solicitarCAE" in str(exc_info.value)
    assert transporte.llamadas == []

    # Tampoco permite recursos fuera de allowlist ni expone método solicitar_cae
    with pytest.raises(XubioOperacionProhibidaError):
        cliente._post_json("/cobranzaBean", {"importe": 100})
    assert not hasattr(XubioClienteEmision, "solicitar_cae")
    assert not hasattr(XubioClienteLectura, "_post_json")
    assert transporte.llamadas == []


def test_cliente_emision_apagado_no_ejecuta_http():
    transporte = TransporteFalso([])
    cliente = XubioClienteEmision(
        config=_config_emision(emision_enabled=False),
        transporte=transporte,
    )
    with pytest.raises(XubioDeshabilitadoError):
        cliente.crear_cliente({"nombre": "Demo"})
    with pytest.raises(XubioDeshabilitadoError):
        cliente.emitir_comprobante_venta({"tipo": 1})
    with pytest.raises(XubioDeshabilitadoError):
        cliente.facturar_comprobante({"tipo": 1})
    assert transporte.llamadas == []


# --- 3. Reutilización de cliente por CUIT y alta con desambiguación de homónimo ---


def test_reutilizacion_cliente_existente_por_cuit_sin_post():
    transporte = TransporteFalso(
        [
            _resp_token(),
            # Primera consulta sin guiones -> vacío
            _resp_json([]),
            # Segunda consulta con guiones -> devuelve coincidencia exacta + distractor
            _resp_json(
                [
                    {"cliente_id": 101, "nombre": "Otro Cliente", "CUIT": CUIT_B_GUIONES},
                    {
                        "cliente_id": 202,
                        "nombre": "Cliente Inactivo",
                        "CUIT": CUIT_A_GUIONES,
                        "activo": 0,
                    },
                    {
                        "cliente_id": 303,
                        "nombre": "Organización Demo",
                        "CUIT": CUIT_A_GUIONES,
                        "activo": 1,
                    },
                ]
            ),
        ]
    )
    cliente = XubioClienteEmision(config=_config_emision(), transporte=transporte)

    encontrado = cliente.asegurar_cliente_por_cuit(
        nombre="Organización Demo",
        cuit=CUIT_A,
        categoria_fiscal={"ID": 1, "codigo": "RI", "nombre": "Responsable Inscripto"},
        email="demo@ejemplo.invalid",
    )
    assert encontrado["cliente_id"] == 303
    metodos_urls = [(c["metodo"], c["url"]) for c in transporte.llamadas]
    assert metodos_urls == [
        ("POST", "https://xubio.com/API/1.1/TokenEndpoint"),
        ("GET", f"https://xubio.com/API/1.1/clienteBean?numeroIdentificacion={CUIT_A}&activo=1"),
        (
            "GET",
            f"https://xubio.com/API/1.1/clienteBean?numeroIdentificacion={CUIT_A_GUIONES}&activo=1",
        ),
    ]
    # Ningún POST /clienteBean ejecutado
    assert not any(
        c["url"].endswith("/clienteBean") and c["metodo"] == "POST"
        for c in transporte.llamadas
    )


def test_alta_cliente_nuevo_y_reintento_automatico_por_homonimo():
    nombre_largo = "Asociación Civil de Investigación Tecnológica " + ("X" * 230)
    esperado_desambiguado = desambiguar_nombre_homonimo(nombre_largo, CUIT_A, max_len=255)
    assert len(esperado_desambiguado) <= 255
    assert esperado_desambiguado.endswith(f" ({CUIT_A_GUIONES})")

    transporte = TransporteFalso(
        [
            _resp_token(),
            _resp_json([]),  # GET sin guiones
            _resp_json([]),  # GET con guiones
            # Primer POST /clienteBean falla por nombre duplicado con HTTP 401 FunctionalException
            _resp_json(
                {
                    "codeResponse": 400,
                    "description": (
                        "FunctionalException: Ya existe un cliente con el nombre indicado."
                    ),
                },
                status=401,
            ),
            # Reintento automático con nombre desambiguado -> 200 OK
            _resp_json(
                {
                    "cliente_id": 777,
                    "nombre": esperado_desambiguado,
                    "CUIT": CUIT_A_GUIONES,
                }
            ),
        ]
    )
    cliente = XubioClienteEmision(config=_config_emision(), transporte=transporte)

    creado = cliente.asegurar_cliente_por_cuit(
        nombre=nombre_largo,
        cuit=CUIT_A,
        categoria_fiscal={"ID": 1, "codigo": "RI", "nombre": "Responsable Inscripto"},
        email="homonimo@ejemplo.invalid",
    )
    assert creado["cliente_id"] == 777

    # Token pedido UNA sola vez (el 401 funcional NO renovó el token)
    tokens_pedidos = [c for c in transporte.llamadas if c["url"].endswith("/TokenEndpoint")]
    assert len(tokens_pedidos) == 1

    posts_cliente = [
        json.loads(c["body"].decode("utf-8"))
        for c in transporte.llamadas
        if c["metodo"] == "POST" and c["url"].endswith("/clienteBean")
    ]
    assert len(posts_cliente) == 2
    assert posts_cliente[0]["nombre"] == nombre_largo[:255]
    assert posts_cliente[1]["nombre"] == esperado_desambiguado
    assert posts_cliente[1]["CUIT"] == CUIT_A_GUIONES
    assert posts_cliente[1]["identificacionTributaria"] == {"codigo": "CUIT"}
    assert posts_cliente[1]["categoriaFiscal"]["codigo"] == "RI"


# --- 4. POST /comprobanteVentaBean + GET obligatorio, modo facturar y 401 funcional vs auth ---


def test_emitir_comprobante_venta_ejecuta_get_obligatorio_y_normaliza_ceros_decimales():
    clave_idem = "11111111-2222-3333-4444-555555555555"
    transporte = TransporteFalso(
        [
            _resp_token(),
            # POST devuelve importetotal: null (comportamiento empírico real de Xubio)
            _resp_json({"transaccionid": 9005001, "importetotal": None}),
            # GET obligatorio inmediato devuelve número y total con ceros redundantes
            _resp_json(
                {
                    "transaccionid": 9005001,
                    "tipo": 1,
                    "numeroDocumento": "C-00004-00000321",
                    "fecha": "2026-12-20",
                    "importetotal": "18500.0000",
                    "moneda": {
                        "ID": -2,
                        "codigo": "PESOS_ARGENTINOS",
                        "nombre": "Pesos Argentinos",
                    },
                    "cliente": {"ID": 303, "nombre": "Demo SA", "CUIT": CUIT_A_GUIONES},
                    "externalId": clave_idem,
                    "CAE": None,
                }
            ),
        ]
    )
    cliente = XubioClienteEmision(config=_config_emision(), transporte=transporte)

    payload = construir_payload_comprobante_xubio(
        cliente_id=303,
        punto_venta_ref={"ID": 4821, "puntoVentaId": 4821, "codigo": "00004"},
        moneda_ars={"ID": -2, "codigo": "PESOS_ARGENTINOS", "nombre": "Pesos Argentinos"},
        producto_ref={"ID": 88, "productoid": 88, "nombre": "Servicios Cooperadora"},
        fecha_comprobante=date(2026, 12, 20),
        fecha_vencimiento=date(2026, 12, 20),
        letra="C",
        modo_iva=MODO_IVA_EXENTO_SIN_IVA,
        alicuota_iva=Decimal("21"),
        importe_exportado=Decimal("18500.00"),
        detalle_exportado="Ensayo de laboratorio",
        external_id=clave_idem,
        marca_conciliacion="COOP-SOL-410",
        etiqueta="Lote Diciembre",
    )
    completo = cliente.emitir_comprobante_venta(payload)

    assert completo["transaccionid"] == 9005001
    assert completo["importetotal"] == "18500.0000"
    assert [(c["metodo"], c["url"]) for c in transporte.llamadas] == [
        ("POST", "https://xubio.com/API/1.1/TokenEndpoint"),
        ("POST", "https://xubio.com/API/1.1/comprobanteVentaBean"),
        ("GET", "https://xubio.com/API/1.1/comprobanteVentaBean/9005001"),
    ]
    enviado = json.loads(transporte.llamadas[1]["body"].decode("utf-8"))
    assert enviado["externalId"] == clave_idem
    assert "[COOP-SOL-410]" in enviado["descripcion"]

    cand = normalizar_comprobante_venta(
        completo,
        empresa_xubio_id="EMP_DEMO_01",
        cuit_emisor=CUIT_EMISOR,
    )
    assert cand.importe == Decimal("18500.00")
    assert cand.numero_documento == "C-00004-00000321"
    assert cand.external_id == clave_idem
    assert cand.cae is None


def test_emitir_modo_facturar_y_error_en_get_posterior():
    transporte = TransporteFalso(
        [
            _resp_token(),
            _resp_json({"transaccionid": 9006002, "importetotal": None}),
            _resp_json(
                {
                    "transaccionid": 9006002,
                    "tipo": 1,
                    "numeroDocumento": "B-00004-00000322",
                    "fecha": "2026-12-20",
                    "importetotal": "12100.00",
                    "moneda": {"ID": -2, "codigo": "PESOS_ARGENTINOS"},
                    "cliente": {"ID": 303, "nombre": "Demo SA", "CUIT": CUIT_A_GUIONES},
                }
            ),
        ]
    )
    cliente = XubioClienteEmision(
        config=_config_emision(modo_emision=MODO_EMISION_FACTURAR),
        transporte=transporte,
    )
    payload = construir_payload_comprobante_xubio(
        cliente_id=303,
        punto_venta_ref={"ID": 4821, "puntoVentaId": 4821},
        moneda_ars={"ID": -2, "codigo": "PESOS_ARGENTINOS"},
        producto_ref={"ID": 88, "productoid": 88},
        fecha_comprobante=date(2026, 12, 20),
        fecha_vencimiento=date(2026, 12, 20),
        letra="B",
        modo_iva=MODO_IVA_GRAVADO_PRECIO_FINAL,
        alicuota_iva=Decimal("21"),
        importe_exportado=Decimal("12100.00"),
        detalle_exportado="Curso",
        external_id="22222222-2222-3333-4444-555555555555",
        marca_conciliacion="COOP-SOL-411",
        modo_emision=MODO_EMISION_FACTURAR,
        numero_documento="B-00004-00000999",  # debe omitirse en modo facturar
    )
    assert "numeroDocumento" not in payload
    completo = cliente.emitir_comprobante(payload)
    assert completo["transaccionid"] == 9006002
    assert transporte.llamadas[1]["url"].endswith("/facturar")
    assert transporte.llamadas[2]["url"].endswith("/comprobanteVentaBean/9006002")

    # Si falla el GET posterior tras POST exitoso -> XubioPostLecturaError con transaccion_id
    t_err = TransporteFalso(
        [
            _resp_token(),
            _resp_json({"transaccionid": 9006009, "importetotal": None}),
            _resp_json({}, status=503),
        ]
    )
    cli_err = XubioClienteEmision(config=_config_emision(), transporte=t_err)
    with pytest.raises(XubioPostLecturaError) as exc_info:
        cli_err.emitir_comprobante_venta(payload)
    assert exc_info.value.transaccion_id == 9006009
    assert "9006009" in exc_info.value.mensaje


def test_http_401_funcional_vs_token_expirado_y_redaccion_secretos():
    # 1) HTTP 401 con FunctionalException / codeResponse 400 -> corta sin renovar token y redacta
    t_func = TransporteFalso(
        [
            _resp_token(SENTINEL_TOKEN_1),
            _resp_json(
                {
                    "codeResponse": 400,
                    "description": (
                        f"FunctionalException externalId duplicado {SENTINEL_CLIENT_SECRET} "
                        f"Bearer {SENTINEL_TOKEN_1} {SENTINEL_URL_PDF} {SENTINEL_CLIENT_ID}"
                    ),
                },
                status=401,
            ),
        ]
    )
    cli_func = XubioClienteEmision(config=_config_emision(), transporte=t_func)
    with pytest.raises(XubioFuncionalError) as exc_func:
        cli_func.emitir_comprobante_venta({"tipo": 1})
    assert exc_func.value.codigo_xubio == "400"
    assert SENTINEL_CLIENT_ID not in exc_func.value.mensaje
    assert SENTINEL_CLIENT_SECRET not in exc_func.value.mensaje
    assert SENTINEL_TOKEN_1 not in exc_func.value.mensaje
    assert SENTINEL_URL_PDF not in exc_func.value.mensaje
    assert "sig=efimera" not in exc_func.value.mensaje
    # Exactamente 1 token + 1 POST (no renovó ni reintentó)
    assert len(t_func.llamadas) == 2

    # 2) HTTP 401 real de token expirado -> renueva 1 vez y reintenta POST con éxito
    t_auth = TransporteFalso(
        [
            _resp_token(SENTINEL_TOKEN_1),
            _resp_json(
                {"error": "invalid_token", "error_description": "Token expired"},
                status=401,
            ),
            _resp_token(SENTINEL_TOKEN_2),
            _resp_json({"transaccionid": 9007001, "importetotal": None}),
            _resp_json({"transaccionid": 9007001, "importetotal": "500.00"}),
        ]
    )
    cli_auth = XubioClienteEmision(config=_config_emision(), transporte=t_auth)
    res = cli_auth.emitir_comprobante_venta({"tipo": 1})
    assert res["transaccionid"] == 9007001
    assert t_auth.llamadas[3]["headers"]["Authorization"] == f"Bearer {SENTINEL_TOKEN_2}"

    # 3) Doble 401 real -> corta con XubioAutenticacionError sin bucle
    t_auth_fail = TransporteFalso(
        [
            _resp_token(SENTINEL_TOKEN_1),
            _resp_json({"error": "invalid_token"}, status=401),
            _resp_token(SENTINEL_TOKEN_2),
            _resp_json({"error": "invalid_token"}, status=401),
        ]
    )
    cli_auth_fail = XubioClienteEmision(config=_config_emision(), transporte=t_auth_fail)
    with pytest.raises(XubioAutenticacionError):
        cli_auth_fail.emitir_comprobante_venta({"tipo": 1})
    assert len(t_auth_fail.llamadas) == 4

    # 4) Sanitizador directo redacta secretos y URLs efímeras
    msg = sanitizar_detalle_error_emision(
        XubioNoDisponibleError(
            f"Fallo con {SENTINEL_CLIENT_SECRET} y enlace {SENTINEL_URL_PDF}"
        ),
        secretos=(SENTINEL_CLIENT_SECRET,),
    )
    assert SENTINEL_CLIENT_SECRET not in msg
    assert SENTINEL_URL_PDF not in msg
    assert "[oculto]" in msg
    assert "[url-oculta]" in msg


# --- 5. Payloads exactos para A, B, C, resolución de catálogos y tope de 15 ---


@pytest.mark.parametrize(
    ("letra", "modo_iva", "importe_sol", "precio_esp", "importe_esp", "iva_esp"),
    [
        # Factura A gravada precio final: desglosa neto + IVA = 121.00
        (
            "A",
            MODO_IVA_GRAVADO_PRECIO_FINAL,
            Decimal("121.00"),
            Decimal("100.00"),
            Decimal("100.00"),
            Decimal("21.00"),
        ),
        # Factura A gravada neto + IVA: neto = 100.00, IVA = 21.00
        (
            "A",
            MODO_IVA_GRAVADO_NETO_MAS_IVA,
            Decimal("100.00"),
            Decimal("100.00"),
            Decimal("100.00"),
            Decimal("21.00"),
        ),
        # Factura B gravada precio final: precio final con IVA incluido, columna IVA 0.00
        (
            "B",
            MODO_IVA_GRAVADO_PRECIO_FINAL,
            Decimal("121.00"),
            Decimal("121.00"),
            Decimal("121.00"),
            Decimal("0.00"),
        ),
        # Factura B gravada neto + IVA: precio final 121.00, columna IVA 0.00
        (
            "B",
            MODO_IVA_GRAVADO_NETO_MAS_IVA,
            Decimal("100.00"),
            Decimal("121.00"),
            Decimal("121.00"),
            Decimal("0.00"),
        ),
        # Factura C (cualquier modo): total sin discriminar IVA
        (
            "C",
            MODO_IVA_EXENTO_SIN_IVA,
            Decimal("18500.00"),
            Decimal("18500.00"),
            Decimal("18500.00"),
            Decimal("0.00"),
        ),
        (
            "C",
            MODO_IVA_GRAVADO_PRECIO_FINAL,
            Decimal("18500.00"),
            Decimal("18500.00"),
            Decimal("18500.00"),
            Decimal("0.00"),
        ),
    ],
)
def test_payload_comprobante_exacto_para_letras_a_b_c(
    letra, modo_iva, importe_sol, precio_esp, importe_esp, iva_esp
):
    payload = construir_payload_comprobante_xubio(
        cliente_id=500,
        punto_venta_ref={"ID": 4821, "puntoVentaId": 4821, "codigo": "00004"},
        moneda_ars={"ID": -2, "codigo": "PESOS_ARGENTINOS", "nombre": "Pesos Argentinos"},
        producto_ref={"ID": 88, "productoid": 88, "nombre": "Servicios Cooperadora"},
        fecha_comprobante=date(2026, 12, 20),
        fecha_vencimiento=date(2026, 12, 25),
        letra=letra,
        modo_iva=modo_iva,
        alicuota_iva=Decimal("21"),
        importe_exportado=importe_sol,
        detalle_exportado="Servicio técnico sintético",
        external_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        marca_conciliacion="COOP-SOL-77",
        etiqueta="Lote Ensayo",
        centro_costo_ref={"ID": 9, "nombre": "CC GISTAQ"},
        deposito_ref={"ID": 3},
        circuito_contable_ref={"ID": 7},
    )
    assert payload["tipo"] == 1
    assert payload["condicionDePago"] == 1
    assert "transaccionCobranzaItems" not in payload
    assert payload["fecha"] == "2026-12-20"
    assert payload["fechaVto"] == "2026-12-25"
    assert payload["externalId"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert payload["descripcion"] == "[COOP-SOL-77] Lote Ensayo"
    assert payload["deposito"] == {"ID": 3}
    assert payload["circuitoContable"] == {"ID": 7}

    assert len(payload["transaccionProductoItems"]) == 1
    linea = payload["transaccionProductoItems"][0]
    assert linea["cantidad"] == 1
    assert linea["precio"] == precio_esp
    assert linea["importe"] == importe_esp
    assert linea["iva"] == iva_esp
    assert linea["porcentajeDescuento"] == Decimal("0.00")
    assert linea["centroDeCosto"] == {"ID": 9, "nombre": "CC GISTAQ"}


def test_resolver_catalogos_emision_y_requisitos_tope_15():
    transporte = TransporteFalso(
        [
            _resp_token(),
            _resp_json([{"ID": -2, "codigo": "PESOS_ARGENTINOS", "nombre": "Pesos Argentinos"}]),
            _resp_json(
                [
                    {
                        "puntoVentaId": 4821,
                        "nombre": "PV 00004",
                        "codigo": "00004",
                        "puntoVenta": "00004",
                        "factElectronicaConXB": 0,
                        "activo": 1,
                    }
                ]
            ),
            _resp_json([{"ID": 1, "codigo": "RI", "nombre": "Responsable Inscripto"}]),
            _resp_json([{"productoid": 88, "codigo": "SERV", "nombre": "Servicios Cooperadora"}]),
            _resp_json([{"ID": 9, "codigo": "GISTAQ", "nombre": "CC GISTAQ"}]),
        ]
    )
    cfg = _config_emision(punto_venta_id=4821, deposito_id=3, circuito_contable_id=7)
    cliente = XubioClienteEmision(config=cfg, transporte=transporte)

    cats = resolver_catalogos_emision(cliente, cfg, incluir_centros_costo=True)
    assert cats.moneda_ars["ID"] == -2
    assert cats.punto_venta_ref["puntoVentaId"] == 4821
    assert cats.deposito_ref == {"ID": 3}
    assert cats.circuito_contable_ref == {"ID": 7}
    assert "ri" in cats.categorias_fiscales_por_codigo
    assert "servicios cooperadora" in cats.productos_por_clave
    assert "cc gistaq" in cats.centros_costo_por_clave

    # Si falta punto_venta_id -> error de configuración sin HTTP
    t_vacio = TransporteFalso([])
    cfg_sin_pv = _config_emision(punto_venta_id=None)
    with pytest.raises(XubioConfiguracionError):
        resolver_catalogos_emision(
            XubioClienteEmision(config=cfg_sin_pv, transporte=t_vacio),
            cfg_sin_pv,
        )
    assert t_vacio.llamadas == []

    # Requisitos previos en Paso 2 (tope 15 + configuración mínima)
    fuente_ok = SimpleNamespace(
        XUBIO_PUNTO_VENTA_ID=4821,
        XUBIO_EMPRESA_ID="EMP_DEMO_01",
        XUBIO_CUIT_EMISOR=CUIT_EMISOR,
    )
    assert evaluar_requisitos_emision_api(MAX_TANDA_EMISION_API, fuente_ok) == []
    bloqueos_16 = evaluar_requisitos_emision_api(MAX_TANDA_EMISION_API + 1, fuente_ok)
    assert len(bloqueos_16) == 1
    assert "15" in bloqueos_16[0]

    bloqueos_sin_cfg = evaluar_requisitos_emision_api(2, SimpleNamespace())
    assert any("XUBIO_PUNTO_VENTA_ID" in b for b in bloqueos_sin_cfg)
    assert any("XUBIO_EMPRESA_ID" in b for b in bloqueos_sin_cfg)
    assert any("XUBIO_CUIT_EMISOR" in b for b in bloqueos_sin_cfg)


def test_construir_payload_cliente_valida_cuit_y_correo():
    payload = construir_payload_cliente_xubio(
        nombre="Cliente Test SA",
        cuit=CUIT_A,
        categoria_fiscal={"ID": 2, "codigo": "EX", "nombre": "Exento"},
        email="cliente@ejemplo.invalid",
    )
    assert payload["CUIT"] == CUIT_A_GUIONES
    assert payload["categoriaFiscal"] == {"ID": 2, "codigo": "EX", "nombre": "Exento"}
    with pytest.raises(ValueError):
        construir_payload_cliente_xubio(
            nombre="Sin correo",
            cuit=CUIT_A,
            categoria_fiscal={"codigo": "EX"},
            email="",
        )


# --- 6. Renders sintéticos de plantillas (opt-in estricto y sin JS) ---


def test_render_xubio_lotes_opt_in_emision_api_encendida_y_apagada():
    actor = Actor(
        subject_id=1,
        capabilities=frozenset(
            {"facturacion.consultar_todas", "facturacion.registrar_factura_externa"}
        ),
    )
    sol = SimpleNamespace(
        pk=410,
        numero_visible=410,
        estado="PRESENTADA",
        get_estado_display=lambda: "Presentada",
        tiene_factura_vigente=False,
        en_lote_pendiente=False,
        tiene_cobro_confirmado=False,
        pago_inicial_sin_confirmar=False,
        cuit_receptor=CUIT_A,
        nombre_receptor="Organización Demo SA",
        condicion_iva=CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        email_envio_factura="demo@ejemplo.invalid",
        detalle_factura="Ensayo sintético",
        importe_factura=Decimal("18500.00"),
        producto_servicio="ANALISIS",
        centro_costo="GISTAQ",
        modalidad_cobro="CUENTA_CORRIENTE",
        fecha_presentacion=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
        get_condicion_iva_display=lambda: "IVA Responsable Inscripto",
        get_producto_servicio_display=lambda: "Análisis",
        get_modalidad_cobro_display=lambda: "Cuenta corriente",
    )
    params = validar_parametros_lote_excel(
        {
            "etiqueta": "Lote Diciembre",
            "fecha_comprobante": "2026-12-20",
            "fecha_vencimiento": "2026-12-20",
            "letra": "C",
            "punto_venta": "00001",
            "producto_default": "Servicios Cooperadora",
            "modo_iva": MODO_IVA_EXENTO_SIN_IVA,
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
        }
    )
    prev = _evaluar_solicitudes_para_lote(
        [sol],
        params,
        mapeo_productos={},
        mapeo_centros_costo={},
        mapeo_condicion_iva={},
    )
    ctx_base = {
        "actor": actor,
        "tab_activa": "preparar",
        "url_tab_preparar": "/facturacion/xubio/",
        "url_tab_lotes": "/facturacion/xubio/?tab=lotes",
        "total_cola": 1,
        "total_lotes": 0,
        "solicitudes_cola": [sol],
        "filtros": {
            "q": "",
            "fecha_desde": "",
            "fecha_hasta": "",
            "centro_costo": "",
            "producto_servicio": "",
            "modalidad_cobro": "",
            "condicion_iva": "",
            "solo_cobro_confirmado": False,
        },
        "tiene_filtros_activos": False,
        "limpiar_filtros_url": "/facturacion/xubio/",
        "opciones_centro_costo": [("GISTAQ", "GISTAQ")],
        "opciones_producto": [("ANALISIS", "Análisis")],
        "opciones_modalidad": [("CUENTA_CORRIENTE", "Cuenta corriente")],
        "opciones_condicion_iva": CondicionIVA.choices,
        "opciones_modo_iva": [(MODO_IVA_EXENTO_SIN_IVA, "Exento / Sin IVA")],
        "parametros": params.como_snapshot_json(),
        "resumen_parametros_lote": "Factura C · PV 00001",
        "sin_producto_configurado": False,
        "abrir_ajustes_fiscales": False,
        "seleccionadas_ids": {410},
        "previsualizacion": prev,
        "errores_generales": [],
        "errores_campos": {},
        "max_tanda_emision_api": MAX_TANDA_EMISION_API,
        "resumen_emision_api": {
            "habilitada": False,
            "modo_emision": "comprobante_venta",
            "punto_venta_id": None,
            "deposito_id": None,
            "circuito_contable_id": None,
        },
        "request": RequestFactory().get("/facturacion/xubio/"),
    }

    # Apagada: cero acciones, botones ni URLs de emisión API; Paso 2 exclusivo oculta Paso 1
    html_off = render_to_string(
        "facturacion/xubio_lotes.html",
        {
            **ctx_base,
            "emision_api_habilitada": False,
            "puede_emitir_api": False,
            "emision_api_bloqueos": [],
        },
    )
    assert "Paso 2 de 2" in html_off
    assert "Volver a editar selección" in html_off
    assert 'id="id_filtro_iva"' not in html_off
    assert 'class="btn btn-primary">Crear lote y descargar ZIP</button>' in html_off
    assert "Emitir por API en Xubio (sin CAE)" not in html_off
    assert "/facturacion/xubio/emitir/" not in html_off

    # Encendida y lista: API promovido a primario + Excel secundario en una barra limpia sin JS
    html_on = render_to_string(
        "facturacion/xubio_lotes.html",
        {
            **ctx_base,
            "emision_api_habilitada": True,
            "puede_emitir_api": True,
            "emision_api_bloqueos": [],
            "resumen_emision_api": {
                "habilitada": True,
                "modo_emision": "comprobante_venta",
                "punto_venta_id": 4821,
                "deposito_id": None,
                "circuito_contable_id": None,
            },
        },
    )
    assert (
        'formaction="/facturacion/xubio/emitir/" class="btn btn-primary">'
        "Emitir por API en Xubio (sin CAE)</button>" in html_on
    )
    assert 'class="btn btn-secondary">Crear lote y descargar Excel (.zip)</button>' in html_on
    assert "Paso 2 de 2" in html_on
    assert 'id="id_filtro_iva"' not in html_on
    assert "onclick=" not in html_on

    # Encendida pero bloqueada (p. ej. falta XUBIO_PUNTO_VENTA_ID): explica requisito sin botón API
    html_bloq = render_to_string(
        "facturacion/xubio_lotes.html",
        {
            **ctx_base,
            "emision_api_habilitada": True,
            "puede_emitir_api": False,
            "emision_api_bloqueos": ["Falta configurar XUBIO_PUNTO_VENTA_ID."],
        },
    )
    assert "Crear lote y descargar ZIP" in html_bloq
    assert "Emitir por API en Xubio (sin CAE)" not in html_bloq
    assert "Falta configurar XUBIO_PUNTO_VENTA_ID." in html_bloq


# --- 7. Autonumeración asistida en comprobante_venta y guardrail en modo facturar (#266) ---


def test_autonumeracion_asistida_pv_editable_y_guardrail_facturar():
    # Clasificación de modo_numeracion
    assert punto_venta_requiere_numeracion_manual("editablesugerido") is True
    assert punto_venta_requiere_numeracion_manual("manual") is True
    assert punto_venta_requiere_numeracion_manual("editable") is True
    assert punto_venta_requiere_numeracion_manual("automatico") is False
    assert punto_venta_requiere_numeracion_manual("automática") is False
    assert punto_venta_requiere_numeracion_manual(None) is False

    # Cálculo puro del siguiente correlativo por PV + letra sólo sobre FACTURA
    crudos = [
        {"tipo": 1, "numeroDocumento": "C-00004-00000010"},
        {"tipo": 1, "numeroDocumento": "C-00004-00000015"},
        {"tipo": 1, "numeroDocumento": "B-00004-00000099"},  # otra letra
        {"tipo": 1, "numeroDocumento": "C-00001-00000888"},  # otro PV
        {"tipo": 2, "numeroDocumento": "C-00004-00000099"},  # nota de crédito
        {"tipo": 1, "numeroDocumento": "invalido"},
    ]
    assert calcular_siguiente_numero_comprobante(crudos, punto_venta=4, letra="C") == 16
    assert calcular_siguiente_numero_comprobante(crudos, punto_venta=4, letra="A") == 1
    assert calcular_siguiente_numero_comprobante([], punto_venta=4, letra="C") == 1

    # Guardrail en modo facturar con PV editablesugerido / manual -> XubioConfiguracionError claro
    for modo_num in ("editablesugerido", "manual"):
        t_fact = TransporteFalso(
            [
                _resp_token(),
                _resp_json(
                    [{"ID": -2, "codigo": "PESOS_ARGENTINOS", "nombre": "Pesos Argentinos"}]
                ),
                _resp_json(
                    [
                        {
                            "puntoVentaId": 4821,
                            "nombre": "PV 00004",
                            "codigo": "00004",
                            "puntoVenta": "00004",
                            "modoNumeracion": modo_num,
                            "factElectronicaConXB": 0,
                            "activo": 1,
                        }
                    ]
                ),
            ]
        )
        cfg_fact = _config_emision(modo_emision=MODO_EMISION_FACTURAR, punto_venta_id=4821)
        cli_fact = XubioClienteEmision(config=cfg_fact, transporte=t_fact)
        with pytest.raises(XubioConfiguracionError) as exc_info:
            resolver_catalogos_emision(cli_fact, cfg_fact)
        esperado = (
            "El punto de venta configurado tiene numeración editable/manual y el modo 'facturar' "
            "de Xubio sólo admite puntos de venta automáticos. Usá "
            "XUBIO_MODO_EMISION=comprobante_venta o un punto de venta automático."
        )
        assert exc_info.value.mensaje == esperado
        assert sanitizar_detalle_error_emision(exc_info.value) == esperado
        # Cero POST realizados
        assert all(
            llamada["metodo"] == "GET" or "/TokenEndpoint" in llamada["url"]
            for llamada in t_fact.llamadas
        )

    # Modo facturar con PV automático sí pasa
    t_auto = TransporteFalso(
        [
            _resp_token(),
            _resp_json([{"ID": -2, "codigo": "PESOS_ARGENTINOS", "nombre": "Pesos Argentinos"}]),
            _resp_json(
                [
                    {
                        "puntoVentaId": 4821,
                        "nombre": "PV 00004",
                        "codigo": "00004",
                        "puntoVenta": "00004",
                        "modoNumeracion": "automatico",
                        "factElectronicaConXB": 1,
                        "activo": 1,
                    }
                ]
            ),
            _resp_json([{"ID": 1, "codigo": "RI", "nombre": "Responsable Inscripto"}]),
            _resp_json([{"productoid": 88, "codigo": "SERV", "nombre": "Servicios Cooperadora"}]),
        ]
    )
    cfg_auto = _config_emision(modo_emision=MODO_EMISION_FACTURAR, punto_venta_id=4821)
    cats_auto = resolver_catalogos_emision(
        XubioClienteEmision(config=cfg_auto, transporte=t_auto), cfg_auto
    )
    assert cats_auto.punto_venta_norm.modo_numeracion == "automatico"


def test_fase_http_autonumeracion_tanda_dos_facturas_y_pv_vacio(monkeypatch):
    class ClienteAutonumFalso:
        def __init__(self, existentes: list[dict[str, Any]]) -> None:
            self.config = _config_emision().base
            self._existentes = existentes
            self.consultas_listado = 0
            self.numeros_enviados: list[str | None] = []
            self._tx = 9100000

        def _secretos_activos(self) -> tuple[str | None, ...]:
            return (self.config.client_id, self.config.client_secret)

        def listar_monedas(self) -> list[dict[str, Any]]:
            return [{"ID": -2, "codigo": "PESOS_ARGENTINOS", "nombre": "Pesos Argentinos"}]

        def listar_puntos_venta(self) -> list[dict[str, Any]]:
            return [
                {
                    "puntoVentaId": 4821,
                    "nombre": "PV 00004",
                    "codigo": "00004",
                    "puntoVenta": "00004",
                    "modoNumeracion": "editablesugerido",
                    "factElectronicaConXB": 0,
                    "activo": 1,
                }
            ]

        def listar_categorias_fiscales(self) -> list[dict[str, Any]]:
            return [{"ID": 1, "codigo": "RI", "nombre": "Responsable Inscripto"}]

        def listar_productos_venta(self) -> list[dict[str, Any]]:
            return [{"productoid": 88, "codigo": "SERV", "nombre": "Servicios Cooperadora"}]

        def listar_centros_costo(self) -> list[dict[str, Any]]:
            return []

        def listar_comprobantes_venta(self) -> list[dict[str, Any]]:
            self.consultas_listado += 1
            return list(self._existentes)

        def asegurar_cliente_por_cuit(
            self,
            *,
            nombre: str,
            cuit: str,
            categoria_fiscal: dict[str, Any],
            email: str,
        ) -> dict[str, Any]:
            return {"cliente_id": 501, "nombre": nombre, "CUIT": CUIT_A_GUIONES}

        def emitir_comprobante(
            self, payload: dict[str, Any], *, modo: str | None = None
        ) -> dict[str, Any]:
            self._tx += 1
            self.numeros_enviados.append(payload.get("numeroDocumento"))
            return {
                "transaccionid": self._tx,
                "tipo": 1,
                "numeroDocumento": payload.get("numeroDocumento") or "C-00004-00000001",
                "fecha": payload["fecha"],
                "importetotal": "1000.00",
                "moneda": {"ID": -2, "codigo": "PESOS_ARGENTINOS"},
                "puntoVenta": {"ID": 4821, "nombre": "PV 00004", "factElectronicaConXB": 0},
                "cliente": {"cliente_id": 501, "nombre": "Demo SA", "CUIT": CUIT_A_GUIONES},
                "externalId": payload["externalId"],
                "descripcion": payload["descripcion"],
            }

    def _persistir_falso(*, candidato, **kwargs):
        comp = SimpleNamespace(
            pk=candidato.numero,
            identificacion=(
                f"Factura {candidato.letra} {candidato.punto_venta:05d}-{candidato.numero:08d}"
            ),
        )
        return comp, SimpleNamespace(), None

    monkeypatch.setattr(
        "facturacion.emision_xubio._persistir_comprobante_emitido", _persistir_falso
    )
    monkeypatch.setattr(
        "facturacion.emision_xubio.LoteExportacionXubio.objects.get",
        lambda **kwargs: SimpleNamespace(pk=kwargs["pk"]),
    )

    actor = Actor(
        subject_id=1,
        capabilities=frozenset(
            {"facturacion.consultar_todas", "facturacion.registrar_factura_externa"}
        ),
    )
    params_auto = validar_parametros_lote_excel(
        {
            "etiqueta": "Autonum",
            "fecha_comprobante": "2026-12-21",
            "fecha_vencimiento": "2026-12-21",
            "letra": "C",
            "punto_venta": "00004",
            "numero_inicial": "",
            "producto_default": "Servicios Cooperadora",
            "modo_iva": MODO_IVA_EXENTO_SIN_IVA,
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
            "incluir_centro_costo": "",
        }
    )
    trabajos = [
        _TrabajoEmisionItem(
            item_id=1,
            solicitud_id=410,
            clave_idempotencia="11111111-1111-1111-1111-111111111111",
            numero_control=1,
            marca_conciliacion="COOP-SOL-410",
            nombre_cliente_canonico="Demo SA",
            cuit_receptor=CUIT_A,
            condicion_iva_xubio="Responsable Inscripto",
            codigo_iva_api="RI",
            email_cliente="demo@ejemplo.invalid",
            producto_xubio="Servicios Cooperadora",
            centro_costo_xubio="",
            importe_exportado=Decimal("1000.00"),
            detalle_exportado="Servicio 1",
        ),
        _TrabajoEmisionItem(
            item_id=2,
            solicitud_id=411,
            clave_idempotencia="22222222-2222-2222-2222-222222222222",
            numero_control=2,
            marca_conciliacion="COOP-SOL-411",
            nombre_cliente_canonico="Demo SA",
            cuit_receptor=CUIT_A,
            condicion_iva_xubio="Responsable Inscripto",
            codigo_iva_api="RI",
            email_cliente="demo@ejemplo.invalid",
            producto_xubio="Servicios Cooperadora",
            centro_costo_xubio="",
            importe_exportado=Decimal("1000.00"),
            detalle_exportado="Servicio 2",
        ),
    ]
    cfg = _config_emision(modo_emision=MODO_EMISION_COMPROBANTE_VENTA, punto_venta_id=4821)

    # Caso 1: PV con facturas previas hasta #14 -> emite #15 y #16 con una sola consulta de listado
    cli_con_previas = ClienteAutonumFalso(
        [
            {"tipo": 1, "numeroDocumento": "C-00004-00000014"},
            {"tipo": 1, "numeroDocumento": "C-00004-00000009"},
            {"tipo": 1, "numeroDocumento": "B-00004-00000080"},
        ]
    )
    res_1 = _ejecutar_fase_http_emision(
        actor=actor,
        lote_id=99,
        trabajos=trabajos,
        params=params_auto,
        cliente_activo=cli_con_previas,
        emision_config=cfg,
        puede_incorporar_pdf=False,
    )
    assert cli_con_previas.consultas_listado == 1
    assert cli_con_previas.numeros_enviados == ["C-00004-00000015", "C-00004-00000016"]
    assert res_1.conciliados == 2
    assert res_1.errores == 0

    # Caso 2: PV vacío -> arranca en #1 y #2
    cli_vacio = ClienteAutonumFalso([])
    res_2 = _ejecutar_fase_http_emision(
        actor=actor,
        lote_id=100,
        trabajos=trabajos,
        params=params_auto,
        cliente_activo=cli_vacio,
        emision_config=cfg,
        puede_incorporar_pdf=False,
    )
    assert cli_vacio.consultas_listado == 1
    assert cli_vacio.numeros_enviados == ["C-00004-00000001", "C-00004-00000002"]
    assert res_2.conciliados == 2
    assert res_2.errores == 0

    # Caso 3: con numero_inicial manual -> no consulta listado y respeta el número indicado
    params_manual = validar_parametros_lote_excel(
        {**params_auto.como_snapshot_json(), "numero_inicial": "50"}
    )
    cli_manual = ClienteAutonumFalso([])
    res_3 = _ejecutar_fase_http_emision(
        actor=actor,
        lote_id=101,
        trabajos=trabajos,
        params=params_manual,
        cliente_activo=cli_manual,
        emision_config=cfg,
        puede_incorporar_pdf=False,
    )
    assert cli_manual.consultas_listado == 0
    assert cli_manual.numeros_enviados == ["C-00004-00000050", "C-00004-00000051"]
    assert res_3.conciliados == 2
    assert res_3.errores == 0


def test_render_xubio_lote_detalle_modo_api_sin_zip_con_reintentos():
    actor = Actor(
        subject_id=1,
        capabilities=frozenset(
            {
                "facturacion.consultar_todas",
                "facturacion.registrar_factura_externa",
                "documentos.incorporar",
            }
        ),
    )
    lote = SimpleNamespace(
        pk=15,
        modo="API",
        codigo_visible="LOTE-XUB-0015",
        etiqueta="Emisión API Diciembre",
        estado="CONCILIADO_PARCIAL",
        get_estado_display=lambda: "Conciliado parcial",
        get_modo_display=lambda: "Emisión por API",
        fecha_creacion=datetime(2026, 12, 21, 15, 0, tzinfo=UTC),
        actor_id=1,
        fecha_cancelacion=None,
        actor_cancelacion_id=None,
        motivo_cancelacion="",
    )
    comp = SimpleNamespace(pk=501, identificacion="Factura C 00004-00000321")
    item_ok_sin_pdf = SimpleNamespace(
        pk=101,
        solicitud_id=410,
        numero_control=1,
        marca_conciliacion="COOP-SOL-410",
        nombre_cliente_canonico="Organización Demo SA",
        cuit_receptor=CUIT_A,
        condicion_iva_xubio="Responsable Inscripto",
        email_cliente="demo@ejemplo.invalid",
        producto_xubio="Servicios Cooperadora",
        centro_costo_xubio="CC GISTAQ",
        importe_exportado=Decimal("18500.00"),
        detalle_exportado="Ensayo sintético",
        estado="CONCILIADO",
        get_estado_display=lambda: "Conciliado",
        comprobante=comp,
        comprobante_vigente=comp,
        comprobante_vigente_id=501,
        estado_pdf_actual="PENDIENTE_REINTENTO",
        puede_reintentar_pdf=True,
        revision_solicitud="rev-abc-123",
        motivo_cancelacion="",
        detalle_error="",
    )
    item_error = SimpleNamespace(
        pk=102,
        solicitud_id=411,
        numero_control=2,
        marca_conciliacion="COOP-SOL-411",
        nombre_cliente_canonico="Entidad Dos SRL",
        cuit_receptor=CUIT_B,
        condicion_iva_xubio="Exento",
        email_cliente="dos@ejemplo.invalid",
        producto_xubio="Servicios Cooperadora",
        centro_costo_xubio="",
        importe_exportado=Decimal("9200.00"),
        detalle_exportado="Capacitación",
        estado="ERROR_EMISION",
        get_estado_display=lambda: "Error de emisión",
        comprobante=None,
        comprobante_vigente=None,
        comprobante_vigente_id=None,
        estado_pdf_actual="",
        puede_reintentar_pdf=False,
        revision_solicitud="",
        motivo_cancelacion="",
        detalle_error="Error funcional en Xubio.",
    )
    html = render_to_string(
        "facturacion/xubio_lote_detalle.html",
        {
            "actor": actor,
            "lote": lote,
            "es_lote_api": True,
            "xubio_enabled": True,
            "emision_api_habilitada": True,
            "puede_incorporar_documentos": True,
            "items": [item_ok_sin_pdf, item_error],
            "actores_visibles": {"1": "Operador Demo"},
            "total_items": 2,
            "cantidad_activos": 2,
            "cantidad_pendientes": 0,
            "cantidad_conciliados": 1,
            "cantidad_cancelados": 0,
            "cantidad_errores": 1,
            "clientes_unicos_activos": 2,
            "total_activos_ars": Decimal("27700.00"),
            "total_general_ars": Decimal("27700.00"),
            "tiene_pendientes": False,
            "tiene_cancelables": True,
            "puede_reintentar_emision": True,
            "puede_descargar": False,
            "parametros_vista": {
                "fecha_comprobante": "2026-12-21",
                "fecha_vencimiento": "2026-12-21",
                "letra": "C",
                "punto_venta_str": "00004",
                "numeracion_texto": "Automática",
                "modo_iva_texto": "Exento / Sin IVA",
                "alicuota_iva": "21",
                "cuenta_contable_clientes": "Deudores por Venta",
                "producto_default": "Servicios Cooperadora",
                "incluir_centro_costo": True,
                "modo_emision_api": "comprobante_venta",
                "punto_venta_id_api": 4821,
                "deposito_id_api": 3,
                "circuito_contable_id_api": 7,
            },
            "errores_generales": [],
            "error_motivo_lote": "",
            "motivo_lote_valor": "",
            "item_error_id": None,
            "error_motivo_item": "",
            "motivo_item_valor": "",
            "request": RequestFactory().get("/facturacion/xubio/lotes/15/"),
        },
    )
    assert "Emisión por API (sin CAE)" in html
    assert "Descargar paquete ZIP" not in html
    assert "descargar.zip" not in html
    assert "Factura C 00004-00000321" in html
    assert "#comprobante-501" in html
    assert "PDF pendiente de reintento" in html
    assert "Reintentar PDF" in html
    assert "/facturacion/410/comprobantes/501/xubio/pdf/" in html
    assert "Error de emisión" in html
    assert "Error funcional en Xubio." in html
    assert "Reintentar emisión" in html
    assert "/facturacion/xubio/lotes/15/reintentar-emision/" in html
    assert "Cancelar ítem" in html
    assert "onclick=" not in html
