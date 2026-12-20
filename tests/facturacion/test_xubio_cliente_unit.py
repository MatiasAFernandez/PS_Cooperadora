"""Pruebas unitarias sin BD ni red para el cliente de lectura Xubio (#251)."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import io
import json
import ssl
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from facturacion.integraciones.xubio import (
    MAX_JSON_RESPONSE_BYTES,
    AutenticacionXubio,
    PdfDescargadoXubio,
    RespuestaHttpXubio,
    TransporteHttpsStdlib,
    XubioAutenticacionError,
    XubioClienteLectura,
    XubioConfig,
    XubioConfiguracionError,
    XubioDeshabilitadoError,
    XubioFuncionalError,
    XubioNoDisponibleError,
    XubioNoEncontradoError,
    XubioPdfError,
    XubioRespuestaInvalidaError,
    _leer_respuesta_acotada,
    cargar_config_xubio,
)
from facturacion.integraciones.xubio_normalizacion import (
    CandidatoComprobanteXubio,
    ClienteXubio,
    PuntoVentaXubio,
    XubioNormalizacionError,
    normalizar_cliente,
    normalizar_comprobante_venta,
    normalizar_cuit_xubio,
    normalizar_importe_decimal,
    normalizar_punto_venta,
    parsear_numero_documento,
)
from facturacion.management.commands import verificar_xubio

CUIT_EMISOR_SINTETICO = "30700000997"
CUIT_RECEPTOR_SINTETICO = "30700000016"
CUIT_RECEPTOR_CON_GUIONES = "30-70000001-6"
CUIT_OTRO_VALIDO = "30712345671"
CUIT_DIGITO_INVALIDO = "30700000011"

SENTINEL_CLIENT_ID = "client-id-sintetico-901"
SENTINEL_CLIENT_SECRET = "secreto-xubio-sintetico-no-filtrar-902"
SENTINEL_ACCESS_TOKEN = "token-bearer-sintetico-no-filtrar-903"
SENTINEL_ACCESS_TOKEN_2 = "token-bearer-renovado-no-filtrar-904"
SENTINEL_PDF_QUERY = "sig=firma-efimera-urlpdf-no-filtrar-905"


class TransporteFalso:
    """Doble de transporte HTTPS en memoria para pruebas deterministas."""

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
    body = json.dumps(payload).encode("utf-8")
    return RespuestaHttpXubio(status=status, headers=headers, body=body)


def _resp_token(
    token: str = SENTINEL_ACCESS_TOKEN,
    *,
    expires_in: int = 3600,
    tipo_auth: str = "bearer",
) -> RespuestaHttpXubio:
    return _resp_json(
        {
            "access_token": token,
            "expires_in": expires_in,
            "token_type": tipo_auth,
        }
    )


def _config_habilitada(**overrides: Any) -> XubioConfig:
    base = {
        "enabled": True,
        "api_base_url": "https://xubio.com/API/1.1",
        "allowed_hosts": ("xubio.com", "main.xubio.com"),
        "client_id": SENTINEL_CLIENT_ID,
        "client_secret": SENTINEL_CLIENT_SECRET,
        "empresa_id": "EMP_DEMO_01",
        "cuit_emisor": CUIT_EMISOR_SINTETICO,
        "timeout_seconds": 20,
        "permitir_sin_cae": False,
    }
    base.update(overrides)
    return XubioConfig(**base)


def _pdf_valido(relleno: bytes = b"Contenido sintetico") -> bytes:
    return b"%PDF-1.7\n" + relleno + b"\n%%EOF"


def _payload_comprobante_base(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "transaccionid": 9001001,
        "tipo": 1,
        "numeroDocumento": "C-00004-00000123",
        "fecha": "2026-12-18",
        "importetotal": Decimal("45000.00"),
        "moneda": {"ID": -2, "nombre": "Pesos Argentinos", "codigo": "PESOS_ARGENTINOS"},
        "cliente": {
            "ID": 500,
            "nombre": "Organización Demo S.A.",
            "cuit": CUIT_RECEPTOR_CON_GUIONES,
            "categoriaFiscal": {"ID": 1, "nombre": "Responsable Inscripto", "codigo": "RI"},
        },
        "CAE": "76500000000123",
        "fechaVtoCae": "2026-12-28",
        "externalId": "EXT-DEMO-01",
    }
    base.update(overrides)
    return base


# --- Configuración, deshabilitación por defecto y seguridad por construcción ---


def test_deshabilitado_por_defecto_no_exige_credenciales_ni_ejecuta_http(settings):
    assert settings.XUBIO_ENABLED is False
    assert settings.XUBIO_API_BASE_URL == "https://xubio.com/API/1.1"
    assert settings.XUBIO_ALLOWED_HOSTS == ["xubio.com", "main.xubio.com"]
    assert settings.XUBIO_TIMEOUT_SECONDS == 20
    assert settings.XUBIO_PERMITIR_SIN_CAE is False

    with pytest.raises(XubioDeshabilitadoError) as exc_info:
        cargar_config_xubio()
    assert exc_info.value.codigo == "XUBIO_DESHABILITADO"

    with pytest.raises(XubioDeshabilitadoError):
        XubioClienteLectura()

    transporte = TransporteFalso([])
    cliente = XubioClienteLectura(
        config=_config_habilitada(enabled=False, client_id="", client_secret=""),
        transporte=transporte,
    )
    operaciones = [
        lambda: cliente.autenticar(),
        lambda: cliente.listar_puntos_venta(),
        lambda: cliente.listar_productos_venta(),
        lambda: cliente.listar_monedas(),
        lambda: cliente.listar_categorias_fiscales(),
        lambda: cliente.listar_centros_costo(),
        lambda: cliente.listar_comprobantes_venta(),
        lambda: cliente.obtener_comprobante_venta(9001001),
        lambda: cliente.obtener_cliente(500),
        lambda: cliente.descargar_pdf_comprobante(9001001),
    ]
    for operacion in operaciones:
        with pytest.raises(XubioDeshabilitadoError):
            operacion()
    assert transporte.llamadas == []


def test_cliente_es_solo_lectura_por_construccion():
    for metodo_prohibido in (
        "post",
        "put",
        "patch",
        "delete",
        "request",
        "solicitar_cae",
        "emitir_comprobante",
        "crear_comprobante",
    ):
        assert not hasattr(XubioClienteLectura, metodo_prohibido)


def test_cargar_config_valida_y_repr_enmascarado():
    fuente = SimpleNamespace(
        XUBIO_ENABLED=True,
        XUBIO_API_BASE_URL="https://xubio.com/API/1.1/",
        XUBIO_ALLOWED_HOSTS=["Xubio.com", "main.xubio.com"],
        XUBIO_CLIENT_ID=SENTINEL_CLIENT_ID,
        XUBIO_CLIENT_SECRET=SENTINEL_CLIENT_SECRET,
        XUBIO_EMPRESA_ID="EMP_DEMO_01",
        XUBIO_CUIT_EMISOR=CUIT_EMISOR_SINTETICO,
        XUBIO_TIMEOUT_SECONDS=15,
        XUBIO_PERMITIR_SIN_CAE=True,
    )
    cfg = cargar_config_xubio(fuente)
    assert cfg.enabled is True
    assert cfg.api_base_url == "https://xubio.com/API/1.1"
    assert cfg.allowed_hosts == ("xubio.com", "main.xubio.com")
    assert cfg.cuit_emisor == CUIT_EMISOR_SINTETICO
    assert cfg.timeout_seconds == 15
    assert cfg.permitir_sin_cae is True

    texto_repr = repr(cfg)
    assert SENTINEL_CLIENT_SECRET not in texto_repr
    assert SENTINEL_CLIENT_ID not in texto_repr
    assert "***" in texto_repr

    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.enabled = False  # type: ignore[misc]


@pytest.mark.parametrize(
    "overrides",
    [
        {"XUBIO_CLIENT_ID": None},
        {"XUBIO_CLIENT_SECRET": ""},
        {"XUBIO_API_BASE_URL": "http://xubio.com/API/1.1"},
        {"XUBIO_API_BASE_URL": "https://evil.example/API/1.1"},
        {"XUBIO_API_BASE_URL": "https://user:pass@xubio.com/API/1.1"},
        {"XUBIO_API_BASE_URL": "https://xubio.com:8443/API/1.1"},
        {"XUBIO_API_BASE_URL": "https://xubio.com/API/1.1?extra=1"},
        {"XUBIO_ALLOWED_HOSTS": []},
        {"XUBIO_ALLOWED_HOSTS": ["*.xubio.com"]},
        {"XUBIO_ALLOWED_HOSTS": ["https://xubio.com"]},
        {"XUBIO_TIMEOUT_SECONDS": 0},
        {"XUBIO_TIMEOUT_SECONDS": 61},
        {"XUBIO_TIMEOUT_SECONDS": True},
        {"XUBIO_CUIT_EMISOR": CUIT_DIGITO_INVALIDO},
        {"XUBIO_CUIT_EMISOR": CUIT_RECEPTOR_CON_GUIONES},
    ],
)
def test_cargar_config_rechaza_parametros_invalidos(overrides):
    base = {
        "XUBIO_ENABLED": True,
        "XUBIO_API_BASE_URL": "https://xubio.com/API/1.1",
        "XUBIO_ALLOWED_HOSTS": ["xubio.com", "main.xubio.com"],
        "XUBIO_CLIENT_ID": SENTINEL_CLIENT_ID,
        "XUBIO_CLIENT_SECRET": SENTINEL_CLIENT_SECRET,
        "XUBIO_EMPRESA_ID": "EMP_DEMO_01",
        "XUBIO_CUIT_EMISOR": CUIT_EMISOR_SINTETICO,
        "XUBIO_TIMEOUT_SECONDS": 20,
        "XUBIO_PERMITIR_SIN_CAE": False,
    }
    base.update(overrides)
    with pytest.raises(XubioConfiguracionError) as exc_info:
        cargar_config_xubio(SimpleNamespace(**base))
    assert SENTINEL_CLIENT_SECRET not in str(exc_info.value)


# --- OAuth2, caché de token y distinción HTTP 401 ---


def test_oauth2_cache_margen_60s_y_renovacion():
    reloj_valor = [1000.0]
    transporte = TransporteFalso(
        [
            _resp_token(SENTINEL_ACCESS_TOKEN, expires_in=3600),
            _resp_token(SENTINEL_ACCESS_TOKEN_2, expires_in=1800),
        ]
    )
    cliente = XubioClienteLectura(
        config=_config_habilitada(),
        transporte=transporte,
        reloj=lambda: reloj_valor[0],
    )

    auth1 = cliente.autenticar()
    assert auth1 == AutenticacionXubio(token_type="bearer", expires_in=3600, reutilizado=False)
    assert not hasattr(auth1, "access_token")
    assert SENTINEL_ACCESS_TOKEN not in repr(auth1)
    assert SENTINEL_ACCESS_TOKEN not in repr(cliente)
    assert SENTINEL_CLIENT_SECRET not in repr(cliente)

    llamada_token = transporte.llamadas[0]
    esperado_basic = base64.b64encode(
        f"{SENTINEL_CLIENT_ID}:{SENTINEL_CLIENT_SECRET}".encode()
    ).decode("ascii")
    assert llamada_token["metodo"] == "POST"
    assert llamada_token["url"] == "https://xubio.com/API/1.1/TokenEndpoint"
    assert llamada_token["headers"]["Authorization"] == f"Basic {esperado_basic}"
    assert llamada_token["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert llamada_token["body"] == b"grant_type=client_credentials"

    # Dentro del margen (3600 - 60 = 3540s -> 4539.0 sigue vigente)
    reloj_valor[0] = 4539.0
    auth2 = cliente.autenticar()
    assert auth2.reutilizado is True
    assert len(transporte.llamadas) == 1

    # En el borde de 60s antes del vencimiento (4540.0) renueva
    reloj_valor[0] = 4540.0
    auth3 = cliente.autenticar()
    assert auth3 == AutenticacionXubio(token_type="bearer", expires_in=1800, reutilizado=False)
    assert len(transporte.llamadas) == 2


def test_oauth2_credenciales_rechazadas_sin_filtrar_secreto():
    transporte = TransporteFalso(
        [
            _resp_json(
                {
                    "error": "invalid_client",
                    "error_description": f"Bad secret {SENTINEL_CLIENT_SECRET}",
                },
                status=401,
            )
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)
    with pytest.raises(XubioAutenticacionError) as exc_info:
        cliente.autenticar()
    assert exc_info.value.codigo == "XUBIO_AUTENTICACION"
    assert SENTINEL_CLIENT_SECRET not in str(exc_info.value)
    assert SENTINEL_CLIENT_SECRET not in repr(exc_info.value)


@pytest.mark.parametrize(
    "cuerpo_401",
    [
        {"codeResponse": "400", "description": "FunctionalException: comprobante anulado"},
        {"codeResponse": "400", "description": "El punto de venta no está habilitado"},
        {"description": "El comprobante no permite impresión"},
    ],
)
def test_http_401_funcional_no_reintenta_ni_renueva_token(cuerpo_401):
    transporte = TransporteFalso(
        [
            _resp_token(SENTINEL_ACCESS_TOKEN),
            _resp_json(cuerpo_401, status=401),
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)
    with pytest.raises(XubioFuncionalError) as exc_info:
        cliente.obtener_comprobante_venta(9001001)
    assert exc_info.value.codigo == "XUBIO_ERROR_FUNCIONAL"
    # Sólo 1 POST /TokenEndpoint + 1 GET; cero renovación y cero reintento.
    assert [llamada["metodo"] for llamada in transporte.llamadas] == ["POST", "GET"]


def test_http_401_token_invalido_renueva_y_reintenta_una_vez():
    transporte = TransporteFalso(
        [
            _resp_token(SENTINEL_ACCESS_TOKEN),
            _resp_json(
                {"error": "invalid_token", "error_description": "Invalid access token"},
                status=401,
            ),
            _resp_token(SENTINEL_ACCESS_TOKEN_2),
            _resp_json([{"puntoVentaId": 1, "nombre": "PV 00004"}]),
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)
    puntos = cliente.listar_puntos_venta()
    assert puntos == [{"puntoVentaId": 1, "nombre": "PV 00004"}]
    assert [llamada["metodo"] for llamada in transporte.llamadas] == ["POST", "GET", "POST", "GET"]
    assert transporte.llamadas[1]["headers"]["Authorization"] == f"Bearer {SENTINEL_ACCESS_TOKEN}"
    assert transporte.llamadas[3]["headers"]["Authorization"] == f"Bearer {SENTINEL_ACCESS_TOKEN_2}"


def test_http_401_token_invalido_corta_tras_un_solo_reintento():
    transporte = TransporteFalso(
        [
            _resp_token(SENTINEL_ACCESS_TOKEN),
            _resp_json({"error": "invalid_token"}, status=401),
            _resp_token(SENTINEL_ACCESS_TOKEN_2),
            _resp_json(
                {"error": "invalid_token", "error_description": SENTINEL_ACCESS_TOKEN_2},
                status=401,
            ),
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)
    with pytest.raises(XubioAutenticacionError) as exc_info:
        cliente.listar_puntos_venta()
    assert len(transporte.llamadas) == 4
    assert SENTINEL_ACCESS_TOKEN not in str(exc_info.value)
    assert SENTINEL_ACCESS_TOKEN_2 not in str(exc_info.value)


# --- Lecturas GET, parse_float=Decimal y límite streaming ---


def test_lectura_catalogos_comprobantes_clientes_y_parse_float_decimal():
    cuerpo_comprobante = (
        b'{"transaccionid": 9001001, "tipo": 1, "numeroDocumento": "C-00004-00000123", '
        b'"fecha": "2026-12-18", "importetotal": 45000.55, '
        b'"moneda": {"ID": -2, "codigo": "PESOS_ARGENTINOS"}}'
    )
    transporte = TransporteFalso(
        [
            _resp_token(),
            _resp_json([{"puntoVentaId": 4, "nombre": "PV 4"}]),
            _resp_json([{"productoid": 10, "nombre": "Capacitación"}]),
            _resp_json([{"ID": -2, "codigo": "PESOS_ARGENTINOS"}]),
            _resp_json([{"ID": 1, "nombre": "Responsable Inscripto"}]),
            _resp_json([{"centroDeCostoId": 7, "nombre": "GISTAQ"}]),
            _resp_json([{"transaccionid": 9001001}]),
            RespuestaHttpXubio(
                status=200,
                headers=(("Content-Type", "application/json"),),
                body=cuerpo_comprobante,
            ),
            _resp_json(
                {
                    "cliente_id": 500,
                    "nombre": "Org Demo",
                    "cuit": CUIT_RECEPTOR_CON_GUIONES,
                }
            ),
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)

    assert len(cliente.listar_puntos_venta()) == 1
    assert len(cliente.listar_productos_venta()) == 1
    assert len(cliente.listar_monedas()) == 1
    assert len(cliente.listar_categorias_fiscales()) == 1
    assert len(cliente.listar_centros_costo()) == 1
    assert len(
        cliente.listar_comprobantes_venta(
            fecha_desde=date(2026, 12, 1),
            fecha_hasta="2026-12-18",
        )
    ) == 1
    comp = cliente.obtener_comprobante_venta(9001001)
    assert isinstance(comp["importetotal"], Decimal)
    assert comp["importetotal"] == Decimal("45000.55")
    cli = cliente.obtener_cliente(500)
    assert cli["cliente_id"] == 500

    urls_get = [llamada["url"] for llamada in transporte.llamadas[1:]]
    assert urls_get == [
        "https://xubio.com/API/1.1/puntoVentaBean",
        "https://xubio.com/API/1.1/ProductoVentaBean",
        "https://xubio.com/API/1.1/monedaBean",
        "https://xubio.com/API/1.1/categoriaFiscal",
        "https://xubio.com/API/1.1/centroDeCostoBean",
        "https://xubio.com/API/1.1/comprobanteVentaBean?fechaDesde=2026-12-01&fechaHasta=2026-12-18",
        "https://xubio.com/API/1.1/comprobanteVentaBean/9001001",
        "https://xubio.com/API/1.1/clienteBean/500",
    ]
    assert all(llamada["metodo"] == "GET" for llamada in transporte.llamadas[1:])


def test_mapeo_errores_http_y_json_excedido():
    transporte_404 = TransporteFalso([_resp_token(), _resp_json({}, status=404)])
    cliente_404 = XubioClienteLectura(config=_config_habilitada(), transporte=transporte_404)
    with pytest.raises(XubioNoEncontradoError):
        cliente_404.obtener_comprobante_venta(999999)

    transporte_503 = TransporteFalso([_resp_token(), _resp_json({}, status=503)])
    cliente_503 = XubioClienteLectura(config=_config_habilitada(), transporte=transporte_503)
    with pytest.raises(XubioNoDisponibleError):
        cliente_503.listar_monedas()

    cuerpo_excedido = b"[" + (b" " * MAX_JSON_RESPONSE_BYTES) + b"]"
    transporte_grande = TransporteFalso(
        [
            _resp_token(),
            RespuestaHttpXubio(status=200, headers=(), body=cuerpo_excedido),
        ]
    )
    cliente_grande = XubioClienteLectura(config=_config_habilitada(), transporte=transporte_grande)
    with pytest.raises(XubioRespuestaInvalidaError):
        cliente_grande.listar_monedas()

    with pytest.raises(ValueError):
        cliente_404.listar_comprobantes_venta(fecha_desde="2026-12-20", fecha_hasta="2026-12-10")
    with pytest.raises(ValueError):
        cliente_404.obtener_comprobante_venta(0)


def test_transporte_stdlib_corta_lectura_en_streaming_y_envuelve_fallos_tls():
    flujo = io.BytesIO(b"A" * 500)
    leido = _leer_respuesta_acotada(flujo, max_bytes=100)
    assert len(leido) == 101
    assert flujo.tell() == 101

    cerradas: list[bool] = []
    contextos: list[ssl.SSLContext] = []

    class RespFalsa:
        status = 200

        def __init__(self) -> None:
            self._stream = io.BytesIO(b"B" * 2000)

        def read(self, n: int) -> bytes:
            return self._stream.read(n)

        def getheaders(self) -> list[tuple[str, str]]:
            return [("Content-Type", "application/json")]

    class ConnFalsa:
        def __init__(self, *, host, port, timeout, context) -> None:
            self.host = host
            self.port = port
            self.timeout = timeout
            contextos.append(context)

        def request(self, metodo, ruta, body=None, headers=None) -> None:
            self.ultima = (metodo, ruta, body, headers)

        def getresponse(self) -> RespFalsa:
            return RespFalsa()

        def close(self) -> None:
            cerradas.append(True)

    transporte = TransporteHttpsStdlib(connection_factory=ConnFalsa)
    resp = transporte.solicitar(
        metodo="GET",
        url="https://xubio.com/API/1.1/monedaBean",
        headers={"Accept": "application/json"},
        body=None,
        timeout=10,
        max_bytes=50,
    )
    assert resp.status == 200
    assert len(resp.body) == 51
    assert cerradas == [True]
    assert isinstance(contextos[0], ssl.SSLContext)

    class ConnSslFalla(ConnFalsa):
        def request(self, metodo, ruta, body=None, headers=None) -> None:
            raise ssl.SSLError(f"cert error for {SENTINEL_PDF_QUERY}")

    transporte_fallo = TransporteHttpsStdlib(connection_factory=ConnSslFalla)
    with pytest.raises(XubioNoDisponibleError) as exc_info:
        transporte_fallo.solicitar(
            metodo="GET",
            url=f"https://main.xubio.com/pdf?{SENTINEL_PDF_QUERY}",
            headers={},
            body=None,
            timeout=10,
            max_bytes=50,
        )
    assert SENTINEL_PDF_QUERY not in str(exc_info.value)


# --- Descarga segura de PDF y protección SSRF ---


def test_descargar_pdf_valido_sin_authorization_ni_campo_urlpdf():
    pdf_bytes = _pdf_valido()
    url_pdf = f"https://main.xubio.com/descarga/factura.pdf?{SENTINEL_PDF_QUERY}"
    transporte = TransporteFalso(
        [
            _resp_token(),
            _resp_json({"urlPdf": url_pdf}),
            RespuestaHttpXubio(
                status=200,
                headers=(("Content-Type", "application/pdf; charset=binary"),),
                body=pdf_bytes,
            ),
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)
    resultado = cliente.descargar_pdf_comprobante(9001001, tipo_impresion=1)

    assert isinstance(resultado, PdfDescargadoXubio)
    assert resultado.contenido == pdf_bytes
    assert resultado.tamano_bytes == len(pdf_bytes)
    assert resultado.sha256 == hashlib.sha256(pdf_bytes).hexdigest()
    assert resultado.content_type == "application/pdf"
    assert not hasattr(resultado, "urlPdf")
    assert not hasattr(resultado, "url_pdf")
    assert SENTINEL_PDF_QUERY not in repr(resultado)

    llamada_imprimir = transporte.llamadas[1]
    assert (
        llamada_imprimir["url"]
        == "https://xubio.com/API/1.1/imprimirPDF?idtransaccion=9001001&tipoimpresion=1"
    )
    assert llamada_imprimir["headers"]["Authorization"] == f"Bearer {SENTINEL_ACCESS_TOKEN}"

    llamada_pdf = transporte.llamadas[2]
    assert llamada_pdf["metodo"] == "GET"
    assert llamada_pdf["url"] == url_pdf
    assert "Authorization" not in llamada_pdf["headers"]


def test_descargar_pdf_admite_hasta_dos_redirecciones_en_allowlist():
    pdf_bytes = _pdf_valido()
    transporte = TransporteFalso(
        [
            _resp_token(),
            _resp_json({"urlPdf": f"https://xubio.com/redir1?{SENTINEL_PDF_QUERY}"}),
            RespuestaHttpXubio(
                status=302,
                headers=(("Location", "https://main.xubio.com/redir2?step=2"),),
                body=b"",
            ),
            RespuestaHttpXubio(
                status=307,
                headers=(("Location", "/final/doc.pdf"),),
                body=b"",
            ),
            RespuestaHttpXubio(
                status=200,
                headers=(("Content-Type", "application/octet-stream"),),
                body=pdf_bytes,
            ),
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)
    resultado = cliente.descargar_pdf_comprobante(9001001)
    assert resultado.contenido == pdf_bytes
    assert len(transporte.llamadas) == 5
    for llamada in transporte.llamadas[2:]:
        assert "Authorization" not in llamada["headers"]


def test_descargar_pdf_rechaza_mas_de_dos_redirecciones():
    transporte = TransporteFalso(
        [
            _resp_token(),
            _resp_json({"urlPdf": f"https://xubio.com/r0?{SENTINEL_PDF_QUERY}"}),
            RespuestaHttpXubio(
                status=302,
                headers=(("Location", "https://main.xubio.com/r1"),),
                body=b"",
            ),
            RespuestaHttpXubio(
                status=302,
                headers=(("Location", "https://xubio.com/r2"),),
                body=b"",
            ),
            RespuestaHttpXubio(
                status=302,
                headers=(("Location", "https://main.xubio.com/r3"),),
                body=b"",
            ),
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)
    with pytest.raises(XubioPdfError) as exc_info:
        cliente.descargar_pdf_comprobante(9001001)
    assert SENTINEL_PDF_QUERY not in str(exc_info.value)


@pytest.mark.parametrize(
    "url_bloqueada",
    [
        f"http://xubio.com/doc.pdf?{SENTINEL_PDF_QUERY}",
        f"https://evil.example/doc.pdf?{SENTINEL_PDF_QUERY}",
        f"https://xubio.com.evil.example/doc.pdf?{SENTINEL_PDF_QUERY}",
        f"https://user:pass@xubio.com/doc.pdf?{SENTINEL_PDF_QUERY}",
        f"https://xubio.com@evil.example/doc.pdf?{SENTINEL_PDF_QUERY}",
        f"https://xubio.com:8443/doc.pdf?{SENTINEL_PDF_QUERY}",
        f"https://evil.example\\@xubio.com/doc.pdf?{SENTINEL_PDF_QUERY}",
    ],
)
def test_descargar_pdf_bloquea_ssrf_antes_de_hacer_request(url_bloqueada):
    transporte = TransporteFalso(
        [
            _resp_token(),
            _resp_json({"urlPdf": url_bloqueada}),
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)
    with pytest.raises(XubioPdfError) as exc_info:
        cliente.descargar_pdf_comprobante(9001001)
    # Sólo POST /TokenEndpoint + GET /imprimirPDF; nunca se consulta la URL bloqueada.
    assert len(transporte.llamadas) == 2
    assert SENTINEL_PDF_QUERY not in str(exc_info.value)
    assert SENTINEL_PDF_QUERY not in repr(exc_info.value)


@pytest.mark.parametrize(
    "destino_redirect",
    [
        f"https://evil.example/doc.pdf?{SENTINEL_PDF_QUERY}",
        f"//evil.example/doc.pdf?{SENTINEL_PDF_QUERY}",
        f"http://main.xubio.com/doc.pdf?{SENTINEL_PDF_QUERY}",
        f"https://user@main.xubio.com/doc.pdf?{SENTINEL_PDF_QUERY}",
        f"https://main.xubio.com:9443/doc.pdf?{SENTINEL_PDF_QUERY}",
    ],
)
def test_descargar_pdf_bloquea_redirect_fuera_de_allowlist_o_inseguro(destino_redirect):
    transporte = TransporteFalso(
        [
            _resp_token(),
            _resp_json({"urlPdf": f"https://xubio.com/pdf?{SENTINEL_PDF_QUERY}"}),
            RespuestaHttpXubio(
                status=302,
                headers=(("Location", destino_redirect),),
                body=b"",
            ),
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)
    with pytest.raises(XubioPdfError) as exc_info:
        cliente.descargar_pdf_comprobante(9001001)
    assert len(transporte.llamadas) == 3
    assert SENTINEL_PDF_QUERY not in str(exc_info.value)


def test_descargar_pdf_rechaza_exceso_de_bytes_y_contenido_no_pdf(settings):
    settings.DOCUMENTOS_MAX_UPLOAD_SIZE_BYTES = 64

    pdf_excedido = _pdf_valido(b"X" * 80)
    transporte_exceso = TransporteFalso(
        [
            _resp_token(),
            _resp_json({"urlPdf": f"https://main.xubio.com/p.pdf?{SENTINEL_PDF_QUERY}"}),
            RespuestaHttpXubio(
                status=200,
                headers=(("Content-Type", "application/pdf"),),
                body=pdf_excedido,
            ),
        ]
    )
    cliente_exceso = XubioClienteLectura(config=_config_habilitada(), transporte=transporte_exceso)
    with pytest.raises(XubioPdfError) as exc_exceso:
        cliente_exceso.descargar_pdf_comprobante(9001001)
    assert transporte_exceso.llamadas[2]["max_bytes"] == 64
    assert SENTINEL_PDF_QUERY not in str(exc_exceso.value)

    for cuerpo_malo, mime in (
        (b"<html>No soy un PDF</html>", "application/pdf"),
        (b"\x89PNG\r\n\x1a\nfake", "application/pdf"),
        (b"", "application/pdf"),
        (_pdf_valido(b"ok"), "text/html"),
    ):
        transporte_malo = TransporteFalso(
            [
                _resp_token(),
                _resp_json({"urlPdf": f"https://main.xubio.com/p.pdf?{SENTINEL_PDF_QUERY}"}),
                RespuestaHttpXubio(
                    status=200,
                    headers=(("Content-Type", mime),),
                    body=cuerpo_malo,
                ),
            ]
        )
        cliente_malo = XubioClienteLectura(
            config=_config_habilitada(), transporte=transporte_malo
        )
        with pytest.raises(XubioPdfError) as exc_malo:
            cliente_malo.descargar_pdf_comprobante(9001001)
        assert SENTINEL_PDF_QUERY not in str(exc_malo.value)


# --- Normalización pura (sin HTTP ni BD) ---


@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        ("C-00004-00000123", ("C", 4, 123)),
        ("a-0001-00000001", ("A", 1, 1)),
        (" Z-99999-99999999 ", ("Z", 99999, 99999999)),
    ],
)
def test_parsear_numero_documento_valido(entrada, esperado):
    resultado = parsear_numero_documento(entrada)
    assert resultado == esperado
    assert (resultado.letra, resultado.punto_venta, resultado.numero) == esperado


@pytest.mark.parametrize(
    "invalido",
    [
        "",
        "   ",
        None,
        12345,
        "00004-00000123",
        "AB-00004-00000123",
        "1-00004-00000123",
        "Ñ-00004-00000123",
        "C-00000-00000123",
        "C-100000-00000123",
        "C-00004-00000000",
        "C-00004-100000000",
        "C-00004",
        "C-00004-00000123-1",
        "C 00004-00000123",
        "C-00004-00000123\n",
    ],
)
def test_parsear_numero_documento_rechaza_formatos_invalidos(invalido):
    with pytest.raises(XubioNormalizacionError):
        parsear_numero_documento(invalido)


def test_normalizar_cuit_xubio_con_guiones_y_rechazos():
    assert normalizar_cuit_xubio(CUIT_RECEPTOR_CON_GUIONES) == CUIT_RECEPTOR_SINTETICO
    assert normalizar_cuit_xubio(CUIT_OTRO_VALIDO) == CUIT_OTRO_VALIDO
    assert normalizar_cuit_xubio("", permitir_vacio=True) is None
    assert normalizar_cuit_xubio(None, permitir_vacio=True) is None

    for malo in ("", None, CUIT_DIGITO_INVALIDO, "30-70000001-1", "3-0-70000001-6", 30700000016):
        with pytest.raises(XubioNormalizacionError):
            normalizar_cuit_xubio(malo)


def test_normalizar_importe_decimal_exacto_y_limites():
    assert normalizar_importe_decimal(Decimal("45000")) == Decimal("45000.00")
    assert normalizar_importe_decimal(Decimal("45000.5")) == Decimal("45000.50")
    assert normalizar_importe_decimal(Decimal("45000.0000")) == Decimal("45000.00")
    assert normalizar_importe_decimal(Decimal("45000.5000")) == Decimal("45000.50")
    assert normalizar_importe_decimal(Decimal("0.0100")) == Decimal("0.01")
    assert normalizar_importe_decimal("10.000000000000000000000000000000") == Decimal("10.00")
    assert normalizar_importe_decimal("0.01") == Decimal("0.01")
    assert normalizar_importe_decimal("9999999999.99") == Decimal("9999999999.99")
    assert normalizar_importe_decimal(1250) == Decimal("1250.00")

    for invalido in (
        None,
        True,
        False,
        45000.0,
        0,
        Decimal("0.00"),
        Decimal("-1.00"),
        Decimal("10000000000.00"),
        Decimal("10.123"),
        Decimal("10.0001"),
        Decimal("10.000000000000000000000000000001"),
        "10.123",
        "1_000.00",
        "45.000,00",
        Decimal("NaN"),
        Decimal("Infinity"),
        "",
    ):
        with pytest.raises(XubioNormalizacionError):
            normalizar_importe_decimal(invalido)


def test_normalizar_punto_venta_y_cliente():
    pv = normalizar_punto_venta(
        {
            "puntoVentaId": 14,
            "nombre": "Punto de Venta 00004",
            "codigo": "PV0004",
            "puntoVenta": "00004",
            "modoNumeracion": "automatico",
            "factElectronicaConXB": 0,
            "activo": 1,
        }
    )
    assert pv == PuntoVentaXubio(
        punto_venta_id=14,
        nombre="Punto de Venta 00004",
        codigo="PV0004",
        numero_punto_venta=4,
        modo_numeracion="automatico",
        facturacion_electronica_xubio=False,
        activo=True,
    )

    cli = normalizar_cliente(
        {
            "cliente_id": 500,
            "nombre": "Org Demo",
            "razonSocial": "Organización Demo S.A.",
            "cuit": CUIT_RECEPTOR_CON_GUIONES,
            "identificacionTributaria": {"codigo": "CUIT", "nombre": "CUIT"},
            "categoriaFiscal": {"codigo": "RI", "nombre": "Responsable Inscripto"},
            "email": "facturacion@ejemplo.invalid",
            "activo": 1,
        }
    )
    assert cli == ClienteXubio(
        cliente_id=500,
        nombre="Org Demo",
        razon_social="Organización Demo S.A.",
        cuit=CUIT_RECEPTOR_SINTETICO,
        identificacion_tributaria="CUIT",
        categoria_fiscal="Responsable Inscripto",
        email="facturacion@ejemplo.invalid",
        activo=True,
    )

    consumidor_final = normalizar_cliente(
        {
            "cliente_id": 501,
            "nombre": "Consumidor Final",
            "identificacionTributaria": {"codigo": "DNI", "nombre": "DNI"},
            "cuit": "30123456",
        }
    )
    assert consumidor_final.cuit is None
    assert consumidor_final.identificacion_tributaria == "DNI"

    cli_mayusculas = normalizar_cliente(
        {
            "cliente_id": 502,
            "nombre": "Entidad CUIT Mayúsculas",
            "CUIT": CUIT_RECEPTOR_CON_GUIONES,
            "identificacionTributaria": {"codigo": "80", "nombre": "CUIT"},
        }
    )
    assert cli_mayusculas.cuit == CUIT_RECEPTOR_SINTETICO
    assert cli_mayusculas.identificacion_tributaria == "CUIT"

    cli_cuil_nombre = normalizar_cliente(
        {
            "cliente_id": 503,
            "nombre": "Persona CUIL",
            "cuit": "",
            "CUIT": CUIT_OTRO_VALIDO,
            "identificacionTributaria": {"codigo": "86", "nombre": "CUIL"},
        }
    )
    assert cli_cuil_nombre.cuit == CUIT_OTRO_VALIDO
    assert cli_cuil_nombre.identificacion_tributaria == "CUIL"

    # No debilita validar_cuit ante dígito verificador inválido con clave CUIT mayúscula.
    with pytest.raises(XubioNormalizacionError):
        normalizar_cliente(
            {
                "cliente_id": 504,
                "nombre": "Entidad Inválida",
                "CUIT": CUIT_DIGITO_INVALIDO,
                "identificacionTributaria": {"codigo": "80", "nombre": "CUIT"},
            }
        )

    # También reconoce CUIT en mayúsculas dentro del cliente embebido del comprobante.
    cand_mayus = normalizar_comprobante_venta(
        _payload_comprobante_base(
            cliente={
                "ID": 502,
                "nombre": "Entidad CUIT Mayúsculas",
                "CUIT": CUIT_RECEPTOR_CON_GUIONES,
                "identificacionTributaria": {"codigo": "80", "nombre": "CUIT"},
            }
        )
    )
    assert cand_mayus.cuit_receptor_xubio == CUIT_RECEPTOR_SINTETICO


def test_normalizar_comprobante_venta_tipos_moneda_cae_y_rechazos():
    pv = PuntoVentaXubio(
        punto_venta_id=14,
        nombre="PV 00004",
        modo_numeracion="automatico",
        facturacion_electronica_xubio=True,
    )
    candidato = normalizar_comprobante_venta(
        _payload_comprobante_base(),
        punto_venta=pv,
        empresa_xubio_id="EMP_DEMO_01",
        cuit_emisor=CUIT_EMISOR_SINTETICO,
    )
    assert isinstance(candidato, CandidatoComprobanteXubio)
    assert candidato.transaccion_id == 9001001
    assert candidato.tipo == "FACTURA"
    assert candidato.letra == "C"
    assert candidato.punto_venta == 4
    assert candidato.numero == 123
    assert candidato.numero_documento == "C-00004-00000123"
    assert candidato.fecha_emision == date(2026, 12, 18)
    assert candidato.importe == Decimal("45000.00")
    assert candidato.moneda_codigo == "ARS"
    assert candidato.cuit_emisor == CUIT_EMISOR_SINTETICO
    assert candidato.cuit_receptor_xubio == CUIT_RECEPTOR_SINTETICO
    assert candidato.cae == "76500000000123"
    assert candidato.cae_vencimiento == date(2026, 12, 28)
    assert candidato.tiene_cae is True
    assert candidato.punto_venta_electronico is True

    # Tipos 2 y 3 admitidos; CAE ausente admitido en normalización (cae=None)
    nd = normalizar_comprobante_venta(_payload_comprobante_base(tipo=2, CAE="", fechaVtoCae=None))
    assert nd.tipo == "NOTA_DEBITO"
    assert nd.cae is None
    assert nd.tiene_cae is False

    nc = normalizar_comprobante_venta(_payload_comprobante_base(tipo=3, CAE=None, moneda=-2))
    assert nc.tipo == "NOTA_CREDITO"
    assert nc.moneda_codigo == "ARS"

    # Tipos 4 (Recibo) y 5 (Informe Diario) rechazados
    for tipo_rechazado in (4, 5, 0, True, "RECIBO"):
        with pytest.raises(XubioNormalizacionError) as exc_tipo:
            normalizar_comprobante_venta(_payload_comprobante_base(tipo=tipo_rechazado))
        assert exc_tipo.value.codigo == "TIPO_NO_ADMITIDO"

    # Monedas no-ARS rechazadas
    for moneda_mala in (
        {"ID": -3, "codigo": "DOLARES"},
        {"ID": -3, "codigo": "PESOS_ARGENTINOS"},
        "USD",
        -3,
        {},
        None,
    ):
        with pytest.raises(XubioNormalizacionError) as exc_moneda:
            normalizar_comprobante_venta(_payload_comprobante_base(moneda=moneda_mala))
        assert exc_moneda.value.codigo == "MONEDA_NO_ADMITIDA"

    # Fecha no ISO rechazada
    for fecha_mala in ("18/12/2026", "2026-02-30", "2026-12-18T10:00:00", None):
        with pytest.raises(XubioNormalizacionError):
            normalizar_comprobante_venta(_payload_comprobante_base(fecha=fecha_mala))

    # Importe float directo rechazado incluso si se llama sin parse_float=Decimal
    with pytest.raises(XubioNormalizacionError):
        normalizar_comprobante_venta(_payload_comprobante_base(importetotal=45000.0))

    # Cliente externo inconsistente con el ID del comprobante
    cliente_otro = ClienteXubio(cliente_id=999, nombre="Otro", cuit=CUIT_OTRO_VALIDO)
    with pytest.raises(XubioNormalizacionError):
        normalizar_comprobante_venta(_payload_comprobante_base(), cliente=cliente_otro)


# --- No fuga de secretos en errores funcionales ---


def test_error_funcional_sanitiza_secretos_tokens_y_urls():
    mensaje_hostil = (
        f"FunctionalException secreto={SENTINEL_CLIENT_SECRET} "
        f"Bearer {SENTINEL_ACCESS_TOKEN} "
        f"https://main.xubio.com/doc.pdf?{SENTINEL_PDF_QUERY}"
    )
    transporte = TransporteFalso(
        [
            _resp_token(SENTINEL_ACCESS_TOKEN),
            _resp_json({"codeResponse": "400", "description": mensaje_hostil}, status=401),
        ]
    )
    cliente = XubioClienteLectura(config=_config_habilitada(), transporte=transporte)
    with pytest.raises(XubioFuncionalError) as exc_info:
        cliente.obtener_comprobante_venta(9001001)
    texto = f"{exc_info.value} {exc_info.value!r}"
    assert SENTINEL_CLIENT_SECRET not in texto
    assert SENTINEL_ACCESS_TOKEN not in texto
    assert SENTINEL_PDF_QUERY not in texto


# --- Comando de diagnóstico verificar_xubio ---


class ClienteVerificarFalso:
    """Cliente falso para verificar la salida sanitizada del comando `verificar_xubio`."""

    def __init__(self) -> None:
        self.config = _config_habilitada()
        self.llamadas: list[tuple[str, Any]] = []

    def autenticar(self) -> AutenticacionXubio:
        self.llamadas.append(("autenticar", None))
        return AutenticacionXubio(token_type="bearer", expires_in=3600, reutilizado=False)

    def listar_puntos_venta(self) -> list[dict[str, Any]]:
        self.llamadas.append(("listar_puntos_venta", None))
        return [
            {
                "puntoVentaId": 14,
                "nombre": "PV Ensayo",
                "codigo": "PV0004",
                "puntoVenta": "00004",
                "modoNumeracion": "automatico",
                "factElectronicaConXB": 0,
            }
        ]

    def listar_productos_venta(self) -> list[dict[str, Any]]:
        self.llamadas.append(("listar_productos_venta", None))
        return [{"productoid": 1}, {"productoid": 2}]

    def listar_monedas(self) -> list[dict[str, Any]]:
        self.llamadas.append(("listar_monedas", None))
        return [{"ID": -2, "codigo": "PESOS_ARGENTINOS"}]

    def listar_categorias_fiscales(self) -> list[dict[str, Any]]:
        self.llamadas.append(("listar_categorias_fiscales", None))
        return [{"ID": 1, "nombre": "Responsable Inscripto"}]

    def listar_centros_costo(self) -> list[dict[str, Any]]:
        self.llamadas.append(("listar_centros_costo", None))
        return [{"centroDeCostoId": 7, "nombre": "GISTAQ"}]

    def obtener_comprobante_venta(self, transaccion_id: int) -> dict[str, Any]:
        self.llamadas.append(("obtener_comprobante_venta", transaccion_id))
        return {
            "transaccionid": transaccion_id,
            "tipo": 1,
            "numeroDocumento": "C-00004-00000123",
            "fecha": "2026-12-18",
            "importetotal": Decimal("45000.00"),
            "moneda": {"ID": -2, "codigo": "PESOS_ARGENTINOS"},
            "puntoVenta": {"ID": 14, "nombre": "PV Ensayo"},
            "cliente": {"ID": 500, "nombre": "Organización Demo S.A."},
            "CAE": None,
        }

    def obtener_cliente(self, cliente_id: int) -> dict[str, Any]:
        self.llamadas.append(("obtener_cliente", cliente_id))
        return {
            "cliente_id": cliente_id,
            "nombre": "Organización Demo S.A.",
            "cuit": CUIT_RECEPTOR_CON_GUIONES,
        }

    def descargar_pdf_comprobante(self, transaccion_id: int) -> PdfDescargadoXubio:
        self.llamadas.append(("descargar_pdf_comprobante", transaccion_id))
        contenido = _pdf_valido()
        return PdfDescargadoXubio(
            contenido=contenido,
            sha256=hashlib.sha256(contenido).hexdigest(),
            tamano_bytes=len(contenido),
            content_type="application/pdf",
        )


def test_comando_verificar_xubio_reporta_metadatos_sin_secretos(monkeypatch):
    cliente_falso = ClienteVerificarFalso()
    monkeypatch.setattr(verificar_xubio.Command, "crear_cliente", lambda self: cliente_falso)

    salida = io.StringIO()
    call_command(
        "verificar_xubio",
        "--comprobante-id",
        "9001001",
        "--probar-pdf",
        stdout=salida,
    )
    texto = salida.getvalue()

    assert "expires_in=3600s" in texto
    assert "puntos_venta=1" in texto
    assert "productos_venta=2" in texto
    assert "modoNumeracion=automatico" in texto
    assert "factElectronicaConXB=no" in texto
    assert "C-00004-00000123" in texto
    assert f"cuit_receptor={CUIT_RECEPTOR_SINTETICO}" in texto
    assert "cae=ausente" in texto
    assert "PDF descargado OK:" in texto
    assert "sha256_prefijo=" in texto

    for secreto in (
        SENTINEL_CLIENT_ID,
        SENTINEL_CLIENT_SECRET,
        SENTINEL_ACCESS_TOKEN,
        SENTINEL_PDF_QUERY,
        "urlPdf",
    ):
        assert secreto not in texto

    assert ("obtener_cliente", 500) in cliente_falso.llamadas
    assert ("descargar_pdf_comprobante", 9001001) in cliente_falso.llamadas


def test_comando_verificar_xubio_reconoce_cuit_en_mayusculas_sin_consulta_extra(monkeypatch):
    class ClienteCuitMayusFalso(ClienteVerificarFalso):
        def obtener_comprobante_venta(self, transaccion_id: int) -> dict[str, Any]:
            self.llamadas.append(("obtener_comprobante_venta", transaccion_id))
            return {
                "transaccionid": transaccion_id,
                "tipo": 1,
                "numeroDocumento": "C-00004-00000123",
                "fecha": "2026-12-18",
                "importetotal": Decimal("45000.00"),
                "moneda": {"ID": -2, "codigo": "PESOS_ARGENTINOS"},
                "puntoVenta": {"ID": 14, "nombre": "PV Ensayo"},
                "cliente": {
                    "ID": 500,
                    "nombre": "Organización Demo S.A.",
                    "CUIT": CUIT_RECEPTOR_CON_GUIONES,
                    "identificacionTributaria": {"codigo": "80", "nombre": "CUIT"},
                },
                "CAE": "76500000000123",
            }

    cliente_falso = ClienteCuitMayusFalso()
    monkeypatch.setattr(verificar_xubio.Command, "crear_cliente", lambda self: cliente_falso)

    salida = io.StringIO()
    call_command("verificar_xubio", "--comprobante-id", "9001001", stdout=salida)
    texto = salida.getvalue()
    assert f"cuit_receptor={CUIT_RECEPTOR_SINTETICO}" in texto
    assert not any(metodo == "obtener_cliente" for metodo, _ in cliente_falso.llamadas)


def test_comando_verificar_xubio_errores_y_deshabilitado():
    with pytest.raises(CommandError, match="--comprobante-id"):
        call_command("verificar_xubio", "--probar-pdf")

    with pytest.raises(CommandError, match="entero positivo"):
        call_command("verificar_xubio", "--comprobante-id", "0")

    with pytest.raises(CommandError, match="XUBIO_DESHABILITADO"):
        call_command("verificar_xubio")
