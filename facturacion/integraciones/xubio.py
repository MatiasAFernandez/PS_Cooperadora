"""Cliente HTTPS de sólo lectura para Xubio API 1.1 (#251).

Diseñado sin dependencias externas ni operaciones de escritura: únicamente ejecuta
`POST /TokenEndpoint` (OAuth2 `client_credentials`) y lecturas `GET` acotadas.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import ssl
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from urllib.parse import urlencode, urljoin, urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError

from documentos.policy import limite_archivo
from facturacion.validation import validar_cuit

RECURSO_COMPROBANTE_VENTA = "comprobanteVentaBean"
DEFAULT_XUBIO_API_BASE_URL = "https://xubio.com/API/1.1"
DEFAULT_XUBIO_ALLOWED_HOSTS = ("xubio.com", "main.xubio.com")
MAX_JSON_RESPONSE_BYTES = 2_000_000
MAX_REDIRECTS_PDF = 2
MARGEN_EXPIRACION_TOKEN_SEGUNDOS = 60
TIMEOUT_MAXIMO_SEGUNDOS = 60

_BLOQUE_LECTURA_BYTES = 65_536
_CODIGOS_REDIRECT = frozenset({301, 302, 303, 307, 308})
_MIME_PDF_ADMITIDOS = frozenset({"application/pdf", "application/octet-stream"})
_METODOS_PERMITIDOS = frozenset({"GET", "POST"})
_ERRORES_TOKEN_OAUTH = frozenset(
    {"invalid_token", "expired_token", "unauthorized", "invalid_grant", "invalid_client"}
)
_MARCADORES_TOKEN_INVALIDO = (
    "invalid_token",
    "invalid access token",
    "access token expired",
    "token expired",
    "token expirado",
    "token inválido",
    "token invalido",
)
_RE_FECHA_ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_RE_HOST_VALIDO = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
_RE_URL_EN_TEXTO = re.compile(r"https?://\S+", re.IGNORECASE)
_RE_BEARER_EN_TEXTO = re.compile(r"\bbearer\s+\S+", re.IGNORECASE)
_RE_BASIC_EN_TEXTO = re.compile(r"\bbasic\s+\S+", re.IGNORECASE)
_TIPO_AUTH_DEFAULT = "bearer"


class XubioError(Exception):
    """Error base acotado para la integración de sólo lectura con Xubio."""

    codigo: str = "XUBIO_ERROR"

    def __init__(self, mensaje: str, *, codigo: str | None = None) -> None:
        super().__init__(mensaje)
        if codigo is not None:
            self.codigo = codigo
        self.mensaje = mensaje

    def __repr__(self) -> str:
        return f"{type(self).__name__}(codigo={self.codigo!r}, mensaje={self.mensaje!r})"


class XubioDeshabilitadoError(XubioError):
    """La integración con Xubio está desactivada por configuración."""

    codigo = "XUBIO_DESHABILITADO"


class XubioConfiguracionError(XubioError):
    """La configuración habilitada de Xubio es incompleta o inválida."""

    codigo = "XUBIO_CONFIGURACION"


class XubioAutenticacionError(XubioError):
    """Credenciales inválidas o token rechazado por Xubio."""

    codigo = "XUBIO_AUTENTICACION"


class XubioFuncionalError(XubioError):
    """Error funcional devuelto por Xubio (incluyendo HTTP 401 con FunctionalException)."""

    codigo = "XUBIO_ERROR_FUNCIONAL"

    def __init__(
        self,
        mensaje: str,
        *,
        codigo: str | None = None,
        codigo_xubio: str | None = None,
    ) -> None:
        super().__init__(mensaje, codigo=codigo)
        self.codigo_xubio = codigo_xubio


class XubioNoEncontradoError(XubioError):
    """El recurso solicitado no existe en Xubio (HTTP 404)."""

    codigo = "COMPROBANTE_NO_ENCONTRADO"


class XubioNoDisponibleError(XubioError):
    """Error de red, TLS, timeout, límite de tasa o HTTP 5xx en Xubio."""

    codigo = "XUBIO_NO_DISPONIBLE"


class XubioRespuestaInvalidaError(XubioError):
    """Respuesta HTTP o estructura JSON inesperada, truncada o malformada."""

    codigo = "RESPUESTA_INVALIDA"


class XubioPdfError(XubioError):
    """Fallo de descarga segura, bloqueo SSRF, exceso de tamaño o binario no PDF."""

    codigo = "XUBIO_PDF_ERROR"


@dataclass(frozen=True)
class XubioConfig:
    """Configuración inmutable de sólo lectura para Xubio con credenciales enmascaradas."""

    enabled: bool
    api_base_url: str
    allowed_hosts: tuple[str, ...]
    client_id: str
    client_secret: str
    empresa_id: str | None = None
    cuit_emisor: str | None = None
    timeout_seconds: int = 20
    permitir_sin_cae: bool = False

    def __repr__(self) -> str:
        client_id_mask = "***" if self.client_id else None
        client_secret_mask = "***" if self.client_secret else None
        return (
            "XubioConfig("
            f"enabled={self.enabled!r}, "
            f"api_base_url={self.api_base_url!r}, "
            f"allowed_hosts={self.allowed_hosts!r}, "
            f"client_id={client_id_mask!r}, "
            f"client_secret={client_secret_mask!r}, "
            f"empresa_id={self.empresa_id!r}, "
            f"cuit_emisor={self.cuit_emisor!r}, "
            f"timeout_seconds={self.timeout_seconds!r}, "
            f"permitir_sin_cae={self.permitir_sin_cae!r}"
            ")"
        )


@dataclass(frozen=True)
class AutenticacionXubio:
    """Metadatos sanitizados de autenticación OAuth2 sin exponer el token Bearer."""

    token_type: str
    expires_in: int
    reutilizado: bool


@dataclass(frozen=True)
class PdfDescargadoXubio:
    """Binario PDF verificado en servidor, sin conservar ni exponer `urlPdf`."""

    contenido: bytes
    sha256: str
    tamano_bytes: int
    content_type: str = "application/pdf"

    def __repr__(self) -> str:
        return (
            "PdfDescargadoXubio("
            f"tamano_bytes={self.tamano_bytes!r}, "
            f"sha256={self.sha256!r}, "
            f"content_type={self.content_type!r}"
            ")"
        )


@dataclass(frozen=True)
class RespuestaHttpXubio:
    """Respuesta HTTP desacoplada para transporte HTTPS real y dobles de prueba."""

    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes

    def header(self, nombre: str) -> str | None:
        objetivo = nombre.lower()
        for clave, valor in self.headers:
            if clave.lower() == objetivo:
                return valor
        return None


class TransporteHttpXubio(Protocol):
    """Contrato mínimo de transporte HTTPS inyectable."""

    def solicitar(
        self,
        *,
        metodo: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: int,
        max_bytes: int,
    ) -> RespuestaHttpXubio: ...


def _sanitizar_texto_error(
    texto: str,
    *,
    secretos: Iterable[str | None] = (),
    max_len: int = 200,
) -> str:
    limpio = " ".join(texto.replace("\r", " ").replace("\n", " ").replace("\t", " ").split())
    for secreto in secretos:
        if secreto:
            limpio = limpio.replace(secreto, "[oculto]")
    limpio = _RE_URL_EN_TEXTO.sub("[url-oculta]", limpio)
    limpio = _RE_BEARER_EN_TEXTO.sub("Bearer [oculto]", limpio)
    limpio = _RE_BASIC_EN_TEXTO.sub("Basic [oculto]", limpio)
    if len(limpio) > max_len:
        return f"{limpio[: max_len - 3]}..."
    return limpio


def _tiene_caracteres_inseguros_url(valor: str) -> bool:
    return any(
        ord(c) < 32 or ord(c) == 127 or c.isspace() or c == "\\"
        for c in valor
    )


def _normalizar_allowed_hosts(raw: object) -> tuple[str, ...]:
    if isinstance(raw, str):
        items = [parte.strip() for parte in raw.split(",") if parte.strip()]
    elif isinstance(raw, list | tuple | set | frozenset):
        items = []
        for elemento in raw:
            if not isinstance(elemento, str):
                raise XubioConfiguracionError("XUBIO_ALLOWED_HOSTS debe contener sólo nombres.")
            limpio = elemento.strip()
            if limpio:
                items.append(limpio)
    else:
        raise XubioConfiguracionError("XUBIO_ALLOWED_HOSTS tiene un formato inválido.")

    hosts: list[str] = []
    vistos: set[str] = set()
    for item in items:
        host = item.lower()
        if (
            not _RE_HOST_VALIDO.fullmatch(host)
            or ".." in host
            or host.startswith(".")
            or host.endswith(".")
        ):
            raise XubioConfiguracionError(
                "XUBIO_ALLOWED_HOSTS contiene un host inválido o no permitido."
            )
        if host not in vistos:
            vistos.add(host)
            hosts.append(host)
    if not hosts:
        raise XubioConfiguracionError("XUBIO_ALLOWED_HOSTS debe incluir al menos un host.")
    return tuple(hosts)


def _validar_url_https_permitida(
    url: object,
    allowed_hosts: tuple[str, ...],
    *,
    permitir_query: bool,
    error_cls: type[XubioError],
    mensaje_error: str,
) -> str:
    if not isinstance(url, str):
        raise error_cls(mensaje_error)
    limpia = url.strip()
    if not limpia or _tiene_caracteres_inseguros_url(limpia):
        raise error_cls(mensaje_error)

    parsed = urlsplit(limpia)
    if parsed.scheme.lower() != "https":
        raise error_cls(mensaje_error)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise error_cls(mensaje_error)
    try:
        puerto = parsed.port
    except ValueError as exc:
        raise error_cls(mensaje_error) from exc
    if puerto not in (None, 443):
        raise error_cls(mensaje_error)

    hostname = (parsed.hostname or "").lower()
    if not hostname or hostname not in allowed_hosts:
        raise error_cls(mensaje_error)
    if not permitir_query and (parsed.query or parsed.fragment):
        raise error_cls(mensaje_error)
    return limpia


def cargar_config_xubio(config_source: object | None = None) -> XubioConfig:
    """Carga y valida la configuración de Xubio desde `django.conf.settings`."""
    fuente = settings if config_source is None else config_source
    enabled = bool(getattr(fuente, "XUBIO_ENABLED", False))
    if not enabled:
        raise XubioDeshabilitadoError("La integración con Xubio está deshabilitada.")

    raw_hosts = getattr(fuente, "XUBIO_ALLOWED_HOSTS", DEFAULT_XUBIO_ALLOWED_HOSTS)
    allowed_hosts = _normalizar_allowed_hosts(raw_hosts)

    raw_base_url = getattr(fuente, "XUBIO_API_BASE_URL", DEFAULT_XUBIO_API_BASE_URL)
    base_url = _validar_url_https_permitida(
        raw_base_url,
        allowed_hosts,
        permitir_query=False,
        error_cls=XubioConfiguracionError,
        mensaje_error=(
            "XUBIO_API_BASE_URL debe usar HTTPS, sin credenciales embebidas y con host permitido."
        ),
    ).rstrip("/")

    client_id = getattr(fuente, "XUBIO_CLIENT_ID", None)
    client_secret = getattr(fuente, "XUBIO_CLIENT_SECRET", None)
    if (
        not isinstance(client_id, str)
        or not client_id.strip()
        or not isinstance(client_secret, str)
        or not client_secret.strip()
    ):
        raise XubioConfiguracionError(
            "Faltan credenciales de Xubio (XUBIO_CLIENT_ID y XUBIO_CLIENT_SECRET)."
        )
    if any(ord(c) < 32 or ord(c) == 127 for c in client_id + client_secret) or ":" in client_id:
        raise XubioConfiguracionError(
            "Las credenciales de Xubio contienen caracteres inválidos."
        )

    timeout = getattr(fuente, "XUBIO_TIMEOUT_SECONDS", 20)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not (
        1 <= timeout <= TIMEOUT_MAXIMO_SEGUNDOS
    ):
        raise XubioConfiguracionError(
            f"XUBIO_TIMEOUT_SECONDS debe ser un entero entre 1 y {TIMEOUT_MAXIMO_SEGUNDOS}."
        )

    raw_empresa = getattr(fuente, "XUBIO_EMPRESA_ID", None)
    empresa_id: str | None = None
    if raw_empresa is not None:
        if not isinstance(raw_empresa, str):
            raise XubioConfiguracionError("XUBIO_EMPRESA_ID debe ser una cadena de texto.")
        empresa_id = raw_empresa.strip() or None

    raw_cuit = getattr(fuente, "XUBIO_CUIT_EMISOR", None)
    cuit_emisor: str | None = None
    if raw_cuit is not None:
        if not isinstance(raw_cuit, str):
            raise XubioConfiguracionError("XUBIO_CUIT_EMISOR debe ser una cadena de 11 dígitos.")
        cuit_limpio = raw_cuit.strip()
        if cuit_limpio:
            try:
                validar_cuit(cuit_limpio)
            except ValidationError as exc:
                raise XubioConfiguracionError(
                    "XUBIO_CUIT_EMISOR debe tener 11 dígitos válidos sin separadores."
                ) from exc
            cuit_emisor = cuit_limpio

    permitir_sin_cae = bool(getattr(fuente, "XUBIO_PERMITIR_SIN_CAE", False))
    return XubioConfig(
        enabled=True,
        api_base_url=base_url,
        allowed_hosts=allowed_hosts,
        client_id=client_id.strip(),
        client_secret=client_secret.strip(),
        empresa_id=empresa_id,
        cuit_emisor=cuit_emisor,
        timeout_seconds=timeout,
        permitir_sin_cae=permitir_sin_cae,
    )


def _leer_respuesta_acotada(resp: Any, max_bytes: int) -> bytes:
    """Lee en streaming hasta `max_bytes + 1` bytes para detectar exceso sin confiar en headers."""
    if max_bytes < 1:
        raise ValueError("max_bytes debe ser positivo.")
    limite_lectura = max_bytes + 1
    buffer = bytearray()
    while len(buffer) < limite_lectura:
        restante = limite_lectura - len(buffer)
        bloque = resp.read(min(_BLOQUE_LECTURA_BYTES, restante))
        if not bloque:
            break
        buffer.extend(bloque)
    return bytes(buffer)


class TransporteHttpsStdlib:
    """Transporte HTTPS sobre `http.client.HTTPSConnection` con TLS por defecto y tope en stream."""

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext | None = None,
        connection_factory: Callable[..., http.client.HTTPSConnection] | None = None,
    ) -> None:
        self._ssl_context = ssl_context or ssl.create_default_context()
        self._connection_factory = connection_factory or http.client.HTTPSConnection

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
        if metodo not in _METODOS_PERMITIDOS:
            raise ValueError(f"Método HTTP no permitido en el transporte Xubio: {metodo}.")
        if _tiene_caracteres_inseguros_url(url):
            raise XubioRespuestaInvalidaError("La URL de destino contiene caracteres inválidos.")

        parsed = urlsplit(url)
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "@" in parsed.netloc
        ):
            raise XubioRespuestaInvalidaError("El transporte Xubio admite únicamente URLs HTTPS.")
        try:
            puerto = parsed.port
        except ValueError as exc:
            raise XubioRespuestaInvalidaError("Puerto inválido en la URL HTTPS.") from exc
        if puerto not in (None, 443):
            raise XubioRespuestaInvalidaError("Puerto no permitido para HTTPS de Xubio.")

        ruta = parsed.path or "/"
        if parsed.query:
            ruta = f"{ruta}?{parsed.query}"

        conn = self._connection_factory(
            host=parsed.hostname,
            port=puerto or 443,
            timeout=timeout,
            context=self._ssl_context,
        )
        try:
            conn.request(metodo, ruta, body=body, headers=dict(headers))
            resp = conn.getresponse()
            datos = _leer_respuesta_acotada(resp, max_bytes)
            encabezados = tuple((str(k), str(v)) for k, v in resp.getheaders())
            return RespuestaHttpXubio(status=int(resp.status), headers=encabezados, body=datos)
        except (TimeoutError, ssl.SSLError, http.client.HTTPException, OSError) as exc:
            raise XubioNoDisponibleError(
                "No se pudo completar la comunicación HTTPS con Xubio."
            ) from exc
        finally:
            conn.close()


def _validar_entero_positivo(valor: object, nombre: str) -> int:
    if isinstance(valor, bool) or not isinstance(valor, int) or valor < 1:
        raise ValueError(f"{nombre} debe ser un entero positivo.")
    return valor


def _normalizar_fecha_filtro(valor: date | str | None, nombre: str) -> date | None:
    if valor is None:
        return None
    if isinstance(valor, datetime):
        raise ValueError(f"{nombre} debe ser una fecha ISO (YYYY-MM-DD), no fecha y hora.")
    if isinstance(valor, date):
        return valor
    if isinstance(valor, str):
        texto = valor.strip()
        if not _RE_FECHA_ISO.fullmatch(texto):
            raise ValueError(f"{nombre} debe tener formato ISO YYYY-MM-DD.")
        try:
            return date.fromisoformat(texto)
        except ValueError as exc:
            raise ValueError(f"{nombre} no es una fecha válida.") from exc
    raise ValueError(f"{nombre} debe ser una fecha o cadena ISO YYYY-MM-DD.")


def _decodificar_json_decimal(body: bytes, *, max_bytes: int) -> Any:
    if len(body) > max_bytes:
        raise XubioRespuestaInvalidaError(
            "La respuesta JSON de Xubio supera el tamaño máximo permitido."
        )
    if not body:
        raise XubioRespuestaInvalidaError("Xubio devolvió una respuesta JSON vacía.")
    try:
        texto = body.decode("utf-8")
        return json.loads(texto, parse_float=Decimal)
    except (UnicodeDecodeError, json.JSONDecodeError, InvalidOperation) as exc:
        raise XubioRespuestaInvalidaError("La respuesta de Xubio no es un JSON válido.") from exc


def _decodificar_json_opcional(body: bytes) -> Any:
    if not body or len(body) > MAX_JSON_RESPONSE_BYTES:
        return None
    try:
        return json.loads(body.decode("utf-8"), parse_float=Decimal)
    except (UnicodeDecodeError, json.JSONDecodeError, InvalidOperation):
        return None


def _contiene_marcador_token_invalido(texto: str) -> bool:
    minusculas = texto.lower()
    return any(marcador in minusculas for marcador in _MARCADORES_TOKEN_INVALIDO)


def _clasificar_error_401(
    respuesta: RespuestaHttpXubio,
    *,
    secretos: Iterable[str | None],
) -> tuple[bool, str | None, str | None]:
    """Distingue error funcional (sin reintentar) de token expirado/inválido en HTTP 401.

    Devuelve `(es_funcional, detalle_sanitizado, codigo_xubio)`.
    """
    www_auth = respuesta.header("WWW-Authenticate") or ""
    payload = _decodificar_json_opcional(respuesta.body)

    if isinstance(payload, dict):
        campos_texto = [
            payload.get("description"),
            payload.get("message"),
            payload.get("error"),
            payload.get("exception"),
            payload.get("type"),
            payload.get("error_description"),
        ]
        textos = [c.strip() for c in campos_texto if isinstance(c, str) and c.strip()]
        code_raw = payload.get("codeResponse")
        code_str = None if code_raw is None else str(code_raw).strip()

        if any("functionalexception" in t.lower() for t in textos) or code_str == "400":
            detalle_raw = (
                payload.get("description")
                or payload.get("message")
                or payload.get("error")
                or "Error funcional devuelto por Xubio."
            )
            detalle = _sanitizar_texto_error(str(detalle_raw), secretos=secretos)
            return True, detalle or "Error funcional devuelto por Xubio.", code_str

        error_oauth = str(payload.get("error") or "").strip().lower()
        if (
            error_oauth in _ERRORES_TOKEN_OAUTH
            or _contiene_marcador_token_invalido(www_auth)
            or any(_contiene_marcador_token_invalido(t) for t in textos)
        ):
            return False, None, code_str

        description = payload.get("description")
        if isinstance(description, str) and description.strip():
            detalle = _sanitizar_texto_error(description, secretos=secretos)
            return True, detalle or "Error funcional devuelto por Xubio.", code_str

        return False, None, code_str

    texto_plano = respuesta.body.decode("utf-8", errors="replace")
    if "functionalexception" in texto_plano.lower():
        detalle = _sanitizar_texto_error(texto_plano, secretos=secretos)
        return True, detalle or "Error funcional devuelto por Xubio.", None
    return False, None, None


class XubioClienteLectura:
    """Cliente de sólo lectura para Xubio API 1.1 con caché OAuth2 y descarga segura de PDF."""

    def __init__(
        self,
        config: XubioConfig | None = None,
        *,
        transporte: TransporteHttpXubio | None = None,
        reloj: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config if config is not None else cargar_config_xubio()
        self._transporte: TransporteHttpXubio = (
            transporte if transporte is not None else TransporteHttpsStdlib()
        )
        self._reloj = reloj
        self._token_acceso: str | None = None
        self._token_tipo: str = _TIPO_AUTH_DEFAULT
        self._token_expires_in: int = 0
        self._token_expira_monotonic: float = 0.0

    @property
    def config(self) -> XubioConfig:
        return self._config

    def __repr__(self) -> str:
        return (
            f"XubioClienteLectura(config={self._config!r}, "
            f"token_en_cache={self._token_acceso is not None!r})"
        )

    def _exigir_habilitado(self) -> None:
        if not self._config.enabled:
            raise XubioDeshabilitadoError("La integración con Xubio está deshabilitada.")

    def _secretos_activos(self) -> tuple[str | None, ...]:
        return (self._config.client_secret, self._token_acceso)

    def _token_cache_vigente(self) -> bool:
        return self._token_acceso is not None and self._reloj() < self._token_expira_monotonic

    def _invalidar_cache_token(self) -> None:
        self._token_acceso = None
        self._token_expira_monotonic = 0.0

    def _solicitar_token(self) -> AutenticacionXubio:
        self._exigir_habilitado()
        credenciales = f"{self._config.client_id}:{self._config.client_secret}".encode()
        basic_b64 = base64.b64encode(credenciales).decode("ascii")
        url_token = _validar_url_https_permitida(
            f"{self._config.api_base_url}/TokenEndpoint",
            self._config.allowed_hosts,
            permitir_query=False,
            error_cls=XubioConfiguracionError,
            mensaje_error="La URL de /TokenEndpoint de Xubio no cumple la política HTTPS.",
        )
        ahora = self._reloj()
        respuesta = self._transporte.solicitar(
            metodo="POST",
            url=url_token,
            headers={
                "Authorization": f"Basic {basic_b64}",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            body=b"grant_type=client_credentials",
            timeout=self._config.timeout_seconds,
            max_bytes=MAX_JSON_RESPONSE_BYTES,
        )
        if respuesta.status in {400, 401, 403}:
            self._invalidar_cache_token()
            raise XubioAutenticacionError("Xubio rechazó las credenciales OAuth2 configuradas.")
        if respuesta.status == 429 or 500 <= respuesta.status <= 599:
            raise XubioNoDisponibleError(
                "El servicio de autenticación de Xubio no está disponible temporalmente."
            )
        if respuesta.status != 200:
            raise XubioRespuestaInvalidaError(
                f"Respuesta inesperada de /TokenEndpoint (HTTP {respuesta.status})."
            )

        datos = _decodificar_json_decimal(respuesta.body, max_bytes=MAX_JSON_RESPONSE_BYTES)
        if not isinstance(datos, dict):
            raise XubioRespuestaInvalidaError(
                "La respuesta de /TokenEndpoint debe ser un objeto JSON."
            )
        access_token = datos.get("access_token")
        if not isinstance(access_token, str) or not access_token.strip():
            raise XubioRespuestaInvalidaError(
                "La respuesta de /TokenEndpoint no incluyó un access_token válido."
            )
        expires_raw = datos.get("expires_in")
        if isinstance(expires_raw, bool):
            raise XubioRespuestaInvalidaError("expires_in de OAuth2 es inválido.")
        if isinstance(expires_raw, int):
            expires_in = expires_raw
        elif isinstance(expires_raw, str) and expires_raw.strip().isdigit():
            expires_in = int(expires_raw.strip())
        else:
            raise XubioRespuestaInvalidaError("expires_in de OAuth2 debe ser un entero positivo.")
        if expires_in < 1:
            raise XubioRespuestaInvalidaError("expires_in de OAuth2 debe ser un entero positivo.")

        token_type_raw = datos.get("token_type")
        token_type = (
            token_type_raw.strip()
            if isinstance(token_type_raw, str) and token_type_raw.strip()
            else _TIPO_AUTH_DEFAULT
        )
        ttl_efectivo = max(0, expires_in - MARGEN_EXPIRACION_TOKEN_SEGUNDOS)
        self._token_acceso = access_token.strip()
        self._token_tipo = token_type
        self._token_expires_in = expires_in
        self._token_expira_monotonic = ahora + ttl_efectivo
        return AutenticacionXubio(
            token_type=token_type,
            expires_in=expires_in,
            reutilizado=False,
        )

    def autenticar(self, *, forzar_renovacion: bool = False) -> AutenticacionXubio:
        """Obtiene o reutiliza el token OAuth2 devolviendo sólo metadatos sanitizados."""
        self._exigir_habilitado()
        if not forzar_renovacion and self._token_cache_vigente():
            return AutenticacionXubio(
                token_type=self._token_tipo,
                expires_in=self._token_expires_in,
                reutilizado=True,
            )
        return self._solicitar_token()

    def _obtener_bearer_token(self, *, forzar_renovacion: bool = False) -> str:
        self.autenticar(forzar_renovacion=forzar_renovacion)
        if not self._token_acceso:
            raise XubioAutenticacionError("No hay un token de acceso disponible para Xubio.")
        return self._token_acceso

    def _get_json(self, recurso: str, *, params: Mapping[str, str] | None = None) -> Any:
        self._exigir_habilitado()
        if not recurso.startswith("/") or ".." in recurso:
            raise ValueError("Recurso de API Xubio inválido.")

        url = _validar_url_https_permitida(
            f"{self._config.api_base_url}{recurso}",
            self._config.allowed_hosts,
            permitir_query=False,
            error_cls=XubioConfiguracionError,
            mensaje_error="La URL de consulta de Xubio no cumple la política HTTPS.",
        )
        if params:
            url = f"{url}?{urlencode(params)}"

        reintento_usado = False
        while True:
            token = self._obtener_bearer_token(forzar_renovacion=reintento_usado)
            respuesta = self._transporte.solicitar(
                metodo="GET",
                url=url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
                body=None,
                timeout=self._config.timeout_seconds,
                max_bytes=MAX_JSON_RESPONSE_BYTES,
            )
            if respuesta.status == 200:
                return _decodificar_json_decimal(
                    respuesta.body, max_bytes=MAX_JSON_RESPONSE_BYTES
                )
            if respuesta.status == 401:
                es_funcional, detalle, codigo_xubio = _clasificar_error_401(
                    respuesta, secretos=self._secretos_activos()
                )
                if es_funcional:
                    raise XubioFuncionalError(
                        detalle or "Xubio devolvió un error funcional.",
                        codigo_xubio=codigo_xubio,
                    )
                self._invalidar_cache_token()
                if not reintento_usado:
                    reintento_usado = True
                    continue
                raise XubioAutenticacionError(
                    "Xubio rechazó el token de acceso incluso tras renovarlo."
                )
            if respuesta.status == 400:
                payload = _decodificar_json_opcional(respuesta.body)
                detalle = "Xubio rechazó la consulta por error funcional."
                codigo_xubio = None
                if isinstance(payload, dict):
                    raw_desc = payload.get("description") or payload.get("message")
                    if isinstance(raw_desc, str) and raw_desc.strip():
                        detalle = _sanitizar_texto_error(
                            raw_desc, secretos=self._secretos_activos()
                        )
                    if payload.get("codeResponse") is not None:
                        codigo_xubio = str(payload.get("codeResponse")).strip()
                raise XubioFuncionalError(detalle, codigo_xubio=codigo_xubio)
            if respuesta.status == 403:
                raise XubioAutenticacionError(
                    "La aplicación configurada no tiene permisos para consultar Xubio."
                )
            if respuesta.status == 404:
                raise XubioNoEncontradoError("El recurso consultado no existe en Xubio.")
            if respuesta.status == 429 or 500 <= respuesta.status <= 599:
                raise XubioNoDisponibleError(
                    f"Xubio no está disponible temporalmente (HTTP {respuesta.status})."
                )
            raise XubioRespuestaInvalidaError(
                f"Xubio devolvió un estado HTTP inesperado ({respuesta.status})."
            )

    def _exigir_lista_objetos(self, datos: Any, recurso: str) -> list[dict[str, Any]]:
        if not isinstance(datos, list) or not all(isinstance(item, dict) for item in datos):
            raise XubioRespuestaInvalidaError(
                f"Xubio devolvió una estructura inválida para {recurso} (se esperaba lista)."
            )
        return datos

    def _exigir_objeto(self, datos: Any, recurso: str) -> dict[str, Any]:
        if not isinstance(datos, dict):
            raise XubioRespuestaInvalidaError(
                f"Xubio devolvió una estructura inválida para {recurso} (se esperaba objeto)."
            )
        return datos

    def listar_puntos_venta(self) -> list[dict[str, Any]]:
        return self._exigir_lista_objetos(self._get_json("/puntoVentaBean"), "/puntoVentaBean")

    def listar_productos_venta(self) -> list[dict[str, Any]]:
        return self._exigir_lista_objetos(
            self._get_json("/ProductoVentaBean"), "/ProductoVentaBean"
        )

    def listar_monedas(self) -> list[dict[str, Any]]:
        return self._exigir_lista_objetos(self._get_json("/monedaBean"), "/monedaBean")

    def listar_categorias_fiscales(self) -> list[dict[str, Any]]:
        return self._exigir_lista_objetos(self._get_json("/categoriaFiscal"), "/categoriaFiscal")

    def listar_centros_costo(self) -> list[dict[str, Any]]:
        return self._exigir_lista_objetos(
            self._get_json("/centroDeCostoBean"), "/centroDeCostoBean"
        )

    def listar_comprobantes_venta(
        self,
        fecha_desde: date | str | None = None,
        fecha_hasta: date | str | None = None,
    ) -> list[dict[str, Any]]:
        desde = _normalizar_fecha_filtro(fecha_desde, "fecha_desde")
        hasta = _normalizar_fecha_filtro(fecha_hasta, "fecha_hasta")
        if desde is not None and hasta is not None and desde > hasta:
            raise ValueError("fecha_desde no puede ser posterior a fecha_hasta.")
        params: dict[str, str] = {}
        if desde is not None:
            params["fechaDesde"] = desde.isoformat()
        if hasta is not None:
            params["fechaHasta"] = hasta.isoformat()
        datos = self._get_json("/comprobanteVentaBean", params=params or None)
        return self._exigir_lista_objetos(datos, "/comprobanteVentaBean")

    def obtener_comprobante_venta(self, transaccion_id: int) -> dict[str, Any]:
        tx_id = _validar_entero_positivo(transaccion_id, "transaccion_id")
        recurso = f"/comprobanteVentaBean/{tx_id}"
        return self._exigir_objeto(self._get_json(recurso), recurso)

    def obtener_cliente(self, cliente_id: int) -> dict[str, Any]:
        cli_id = _validar_entero_positivo(cliente_id, "cliente_id")
        recurso = f"/clienteBean/{cli_id}"
        return self._exigir_objeto(self._get_json(recurso), recurso)

    def _descargar_url_pdf(self, url_pdf: str) -> PdfDescargadoXubio:
        max_bytes = limite_archivo().bytes
        url_actual = _validar_url_https_permitida(
            url_pdf,
            self._config.allowed_hosts,
            permitir_query=True,
            error_cls=XubioPdfError,
            mensaje_error=(
                "El enlace del PDF de Xubio fue bloqueado por política de seguridad."
            ),
        )
        saltos = 0
        while True:
            respuesta = self._transporte.solicitar(
                metodo="GET",
                url=url_actual,
                headers={"Accept": "application/pdf"},
                body=None,
                timeout=self._config.timeout_seconds,
                max_bytes=max_bytes,
            )
            if respuesta.status in _CODIGOS_REDIRECT:
                if saltos >= MAX_REDIRECTS_PDF:
                    raise XubioPdfError(
                        "Demasiadas redirecciones al descargar el PDF de Xubio."
                    )
                destino = respuesta.header("Location")
                if not destino or not destino.strip():
                    raise XubioPdfError(
                        "Xubio devolvió una redirección sin destino al descargar el PDF."
                    )
                siguiente_url = urljoin(url_actual, destino.strip())
                url_actual = _validar_url_https_permitida(
                    siguiente_url,
                    self._config.allowed_hosts,
                    permitir_query=True,
                    error_cls=XubioPdfError,
                    mensaje_error=(
                        "La redirección del PDF de Xubio fue bloqueada por política de seguridad."
                    ),
                )
                saltos += 1
                continue

            if respuesta.status == 429 or 500 <= respuesta.status <= 599:
                raise XubioNoDisponibleError(
                    "No se pudo descargar el PDF porque Xubio no está disponible."
                )
            if respuesta.status != 200:
                raise XubioPdfError(
                    f"No se pudo descargar el PDF del comprobante (HTTP {respuesta.status})."
                )
            break

        contenido = respuesta.body
        if not contenido:
            raise XubioPdfError("El archivo PDF descargado desde Xubio está vacío.")
        if len(contenido) > max_bytes:
            raise XubioPdfError(
                "El PDF descargado desde Xubio supera el tamaño máximo permitido."
            )

        content_type_raw = respuesta.header("Content-Type")
        if content_type_raw:
            mime_principal = content_type_raw.split(";", 1)[0].strip().lower()
            if mime_principal and mime_principal not in _MIME_PDF_ADMITIDOS:
                raise XubioPdfError(
                    "El servidor de PDF de Xubio devolvió un tipo MIME incompatible."
                )

        if not contenido.startswith(b"%PDF-"):
            raise XubioPdfError(
                "El archivo descargado desde Xubio no tiene una firma PDF válida."
            )

        return PdfDescargadoXubio(
            contenido=contenido,
            sha256=hashlib.sha256(contenido).hexdigest(),
            tamano_bytes=len(contenido),
            content_type="application/pdf",
        )

    def descargar_pdf_comprobante(
        self,
        transaccion_id: int,
        tipo_impresion: int = 1,
    ) -> PdfDescargadoXubio:
        """Obtiene el enlace temporal con `GET /imprimirPDF` y descarga el binario validado."""
        self._exigir_habilitado()
        tx_id = _validar_entero_positivo(transaccion_id, "transaccion_id")
        tipo_imp = _validar_entero_positivo(tipo_impresion, "tipo_impresion")
        datos = self._exigir_objeto(
            self._get_json(
                "/imprimirPDF",
                params={
                    "idtransaccion": str(tx_id),
                    "tipoimpresion": str(tipo_imp),
                },
            ),
            "/imprimirPDF",
        )
        url_pdf = datos.get("urlPdf")
        if not isinstance(url_pdf, str) or not url_pdf.strip():
            raise XubioPdfError(
                "Xubio no devolvió un enlace válido para descargar el PDF del comprobante."
            )
        return self._descargar_url_pdf(url_pdf)
