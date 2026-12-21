"""Cliente HTTPS acotado de escritura para emisión asistida en Xubio API 1.1 (#257).

Reutiliza `XubioClienteLectura`, OAuth2, política HTTPS/allowlist, redacción de secretos
y clasificación de HTTP 401 (`FunctionalException` vs token expirado).

Garantías de seguridad por construcción:
- Apagado por defecto: exige `XUBIO_ENABLED=True` y `XUBIO_EMISION_ENABLED=True`.
- Bloqueo duro contra `POST /solicitarCAE` (case-insensitive y URL-decoded) y allowlist
  estricta de recursos de escritura (`/clienteBean`, `/comprobanteVentaBean`, `/facturar`).
- Nunca acredita cobros (`condicionDePago=1`, sin `transaccionCobranzaItems`) ni emite
  notas de crédito/débito (`tipo=1` fijo).
- Tras cada `POST /comprobanteVentaBean` o `POST /facturar`, ejecuta obligatoriamente
  `GET /comprobanteVentaBean/{transaccion_id}` para obtener número y totales reales.
"""

from __future__ import annotations

import json
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import unquote

from django.conf import settings

from facturacion.xubio_mapeos import (
    calcular_importes_excel_xubio,
    desambiguar_nombre_homonimo,
    formatear_cuit_sufijo,
)

from .xubio import (
    MAX_JSON_RESPONSE_BYTES,
    TransporteHttpXubio,
    XubioAutenticacionError,
    XubioClienteLectura,
    XubioConfig,
    XubioConfiguracionError,
    XubioDeshabilitadoError,
    XubioError,
    XubioFuncionalError,
    XubioNoDisponibleError,
    XubioNoEncontradoError,
    XubioRespuestaInvalidaError,
    _clasificar_error_401,
    _decodificar_json_decimal,
    _decodificar_json_opcional,
    _sanitizar_texto_error,
    _validar_url_https_permitida,
    cargar_config_xubio,
)
from .xubio_normalizacion import (
    MONEDA_XUBIO_ARS_ID,
    MONEDAS_XUBIO_ARS_CODIGOS,
    TIPOS_COMPROBANTE_XUBIO,
    PuntoVentaXubio,
    XubioNormalizacionError,
    extraer_cuit_raw,
    normalizar_cuit_xubio,
    normalizar_punto_venta,
    parsear_numero_documento,
)

MODO_EMISION_COMPROBANTE_VENTA = "comprobante_venta"
MODO_EMISION_FACTURAR = "facturar"
MODOS_EMISION_VALIDOS: frozenset[str] = frozenset(
    {MODO_EMISION_COMPROBANTE_VENTA, MODO_EMISION_FACTURAR}
)

_RECURSOS_ESCRITURA_PERMITIDOS: frozenset[str] = frozenset(
    {"/clienteBean", "/comprobanteVentaBean", "/facturar"}
)
_MARCADORES_DUPLICADO_NOMBRE = (
    "ya existe",
    "duplicad",
    "repetid",
    "already exists",
    "duplicate",
    "mismo nombre",
)
_CONTEXTO_NOMBRE_CLIENTE = ("nombre", "cliente", "razon", "organizacion", "name")


class XubioOperacionProhibidaError(XubioError, ValueError):
    """Intento de invocar un recurso de escritura prohibido (p. ej. `/solicitarCAE`)."""

    codigo = "XUBIO_OPERACION_PROHIBIDA"


class XubioPostLecturaError(XubioNoDisponibleError):
    """El POST creó el comprobante en Xubio, pero falló el GET posterior obligatorio."""

    codigo = "XUBIO_POST_LECTURA_ERROR"

    def __init__(self, mensaje: str, *, transaccion_id: int) -> None:
        super().__init__(mensaje, codigo=self.codigo)
        self.transaccion_id = transaccion_id


@dataclass(frozen=True)
class XubioEmisionConfig:
    """Configuración inmutable para emisión asistida por API sin exponer credenciales."""

    base: XubioConfig
    emision_enabled: bool
    modo_emision: str = MODO_EMISION_COMPROBANTE_VENTA
    punto_venta_id: int | None = None
    deposito_id: int | None = None
    circuito_contable_id: int | None = None

    def __repr__(self) -> str:
        return (
            "XubioEmisionConfig("
            f"base={self.base!r}, "
            f"emision_enabled={self.emision_enabled!r}, "
            f"modo_emision={self.modo_emision!r}, "
            f"punto_venta_id={self.punto_venta_id!r}, "
            f"deposito_id={self.deposito_id!r}, "
            f"circuito_contable_id={self.circuito_contable_id!r}"
            ")"
        )


@dataclass(frozen=True)
class CatalogosXubioEmision:
    """Catálogos resueltos una vez por tanda fuera de transacciones SQL."""

    moneda_ars: dict[str, Any]
    punto_venta_ref: dict[str, Any]
    punto_venta_norm: PuntoVentaXubio
    categorias_fiscales_por_codigo: Mapping[str, dict[str, Any]]
    categorias_fiscales_por_nombre: Mapping[str, dict[str, Any]]
    productos_por_clave: Mapping[str, dict[str, Any]]
    centros_costo_por_clave: Mapping[str, dict[str, Any]]
    deposito_ref: dict[str, Any] | None = None
    circuito_contable_ref: dict[str, Any] | None = None


def emision_api_habilitada(config_source: object | None = None) -> bool:
    """Devuelve True únicamente si `XUBIO_ENABLED` y `XUBIO_EMISION_ENABLED` están activos."""
    fuente = settings if config_source is None else config_source
    return bool(getattr(fuente, "XUBIO_ENABLED", False)) and bool(
        getattr(fuente, "XUBIO_EMISION_ENABLED", False)
    )


def _parsear_entero_positivo_config(raw: object, nombre: str) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise XubioConfiguracionError(f"{nombre} debe ser un entero positivo.")
    if isinstance(raw, int):
        if raw < 1:
            raise XubioConfiguracionError(f"{nombre} debe ser un entero positivo.")
        return raw
    if isinstance(raw, str):
        texto = raw.strip()
        if texto.isascii() and texto.isdigit() and int(texto) >= 1:
            return int(texto)
    raise XubioConfiguracionError(f"{nombre} debe ser un entero positivo.")


def cargar_config_emision_xubio(config_source: object | None = None) -> XubioEmisionConfig:
    """Carga y valida la configuración opt-in de emisión API de Xubio."""
    fuente = settings if config_source is None else config_source
    if not emision_api_habilitada(fuente):
        raise XubioDeshabilitadoError(
            "La emisión asistida por API en Xubio está deshabilitada."
        )

    base = cargar_config_xubio(fuente)
    modo_raw = getattr(fuente, "XUBIO_MODO_EMISION", MODO_EMISION_COMPROBANTE_VENTA)
    modo = str(modo_raw or MODO_EMISION_COMPROBANTE_VENTA).strip()
    if modo not in MODOS_EMISION_VALIDOS:
        raise XubioConfiguracionError(
            "XUBIO_MODO_EMISION debe ser 'comprobante_venta' o 'facturar'."
        )

    pv_id = _parsear_entero_positivo_config(
        getattr(fuente, "XUBIO_PUNTO_VENTA_ID", None), "XUBIO_PUNTO_VENTA_ID"
    )
    dep_id = _parsear_entero_positivo_config(
        getattr(fuente, "XUBIO_DEPOSITO_ID", None), "XUBIO_DEPOSITO_ID"
    )
    circ_id = _parsear_entero_positivo_config(
        getattr(fuente, "XUBIO_CIRCUITO_CONTABLE_ID", None), "XUBIO_CIRCUITO_CONTABLE_ID"
    )
    return XubioEmisionConfig(
        base=base,
        emision_enabled=True,
        modo_emision=modo,
        punto_venta_id=pv_id,
        deposito_id=dep_id,
        circuito_contable_id=circ_id,
    )


def _normalizar_clave_catalogo(texto: str) -> str:
    descompuesto = unicodedata.normalize("NFKD", texto or "")
    sin_tildes = "".join(ch for ch in descompuesto if not unicodedata.combining(ch))
    return " ".join(sin_tildes.casefold().split())


def _extraer_id_entero(datos: Mapping[str, Any], claves: tuple[str, ...]) -> int | None:
    for clave in claves:
        valor = datos.get(clave)
        if valor is None or isinstance(valor, bool):
            continue
        if isinstance(valor, int):
            return valor
        if isinstance(valor, str):
            limpio = valor.strip()
            if limpio and (limpio.isdigit() or (limpio.startswith("-") and limpio[1:].isdigit())):
                return int(limpio)
    return None


def _extraer_id_positivo(datos: Mapping[str, Any], claves: tuple[str, ...]) -> int | None:
    valor = _extraer_id_entero(datos, claves)
    if valor is not None and valor >= 1:
        return valor
    return None


def _serializar_json_valor(valor: Any) -> Any:
    if isinstance(valor, Decimal):
        if not valor.is_finite():
            raise ValueError("No se admiten decimales no finitos en el payload JSON.")
        return float(valor)
    if isinstance(valor, datetime):
        return valor.date().isoformat()
    if isinstance(valor, date):
        return valor.isoformat()
    raise TypeError(f"Tipo no serializable a JSON en payload Xubio: {type(valor).__name__}.")


def _serializar_payload_json(payload: Mapping[str, Any]) -> bytes:
    if not isinstance(payload, Mapping):
        raise ValueError("El payload JSON de Xubio debe ser un objeto.")
    texto = json.dumps(
        dict(payload),
        default=_serializar_json_valor,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    return texto.encode("utf-8")


def _validar_recurso_escritura(recurso: str) -> None:
    if not isinstance(recurso, str) or not recurso.startswith("/") or ".." in recurso:
        raise ValueError("Recurso de escritura de API Xubio inválido.")
    decodificado = unquote(recurso)
    if "solicitarcae" in recurso.lower() or "solicitarcae" in decodificado.lower():
        raise XubioOperacionProhibidaError(
            "La invocación de /solicitarCAE está estrictamente prohibida en este cliente."
        )
    recurso_limpio = recurso.split("?", 1)[0].rstrip("/")
    if recurso_limpio not in _RECURSOS_ESCRITURA_PERMITIDOS:
        raise XubioOperacionProhibidaError(
            f"El recurso de escritura '{recurso_limpio}' no está permitido en XubioClienteEmision."
        )


def _es_error_nombre_cliente_duplicado(exc: XubioFuncionalError) -> bool:
    texto = _normalizar_clave_catalogo(exc.mensaje)
    if not any(m in texto for m in _MARCADORES_DUPLICADO_NOMBRE):
        return False
    if any(ctx in texto for ctx in _CONTEXTO_NOMBRE_CLIENTE):
        return True
    # Si sólo menciona duplicado sin referir exclusivamente a CUIT/identificación, reintentar.
    return "cuit" not in texto and "identificacion" not in texto


def _cliente_activo(item: Mapping[str, Any]) -> bool:
    raw = item.get("activo")
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw != 0
    if isinstance(raw, str):
        return raw.strip().lower() not in {"0", "false", "no"}
    return True


def _cuit_de_cliente_raw(item: Mapping[str, Any]) -> str | None:
    candidatos = [extraer_cuit_raw(item), item.get("numeroIdentificacion")]
    for raw in candidatos:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            normalizado = normalizar_cuit_xubio(raw, permitir_vacio=True)
        except XubioNormalizacionError:
            continue
        if normalizado:
            return normalizado
    return None


def sanitizar_detalle_error_emision(
    exc: Exception,
    *,
    secretos: Iterable[str | None] = (),
) -> str:
    """Devuelve un texto breve y sanitizado (sin secretos, tokens ni `urlPdf`) para persistir."""
    texto_raw = getattr(exc, "mensaje", None) or str(exc) or "Error al emitir comprobante en Xubio."
    limpio = _sanitizar_texto_error(str(texto_raw), secretos=secretos, max_len=250)
    return limpio or "Error al emitir comprobante en Xubio."


def punto_venta_requiere_numeracion_manual(modo_numeracion: str | None) -> bool:
    """Devuelve True si `modoNumeracion` de Xubio es explícitamente editable o manual."""
    if not isinstance(modo_numeracion, str):
        return False
    clave = "".join(ch for ch in _normalizar_clave_catalogo(modo_numeracion) if ch.isalnum())
    if not clave:
        return False
    return not clave.startswith("auto")


def _es_factura_raw(valor_tipo: object) -> bool:
    if isinstance(valor_tipo, bool) or valor_tipo is None:
        return False
    if isinstance(valor_tipo, int):
        return TIPOS_COMPROBANTE_XUBIO.get(valor_tipo) == "FACTURA"
    if isinstance(valor_tipo, str):
        limpio = valor_tipo.strip()
        if limpio.isdigit():
            return TIPOS_COMPROBANTE_XUBIO.get(int(limpio)) == "FACTURA"
        return limpio.upper() == "FACTURA"
    return False


def calcular_siguiente_numero_comprobante(
    comprobantes_raw: Iterable[Mapping[str, Any]],
    *,
    punto_venta: int,
    letra: str,
) -> int:
    """Calcula `max(numero) + 1` (o `1` si no hay facturas) para el PV y letra indicados."""
    letra_objetivo = (letra or "").strip().upper()
    if len(letra_objetivo) != 1 or not ("A" <= letra_objetivo <= "Z"):
        raise ValueError("La letra de comprobante debe ser una única letra A–Z.")
    if isinstance(punto_venta, bool) or not isinstance(punto_venta, int) or punto_venta < 1:
        raise ValueError("El punto de venta debe ser un entero positivo.")

    max_numero = 0
    for crudo in comprobantes_raw:
        if not isinstance(crudo, Mapping):
            continue
        if not _es_factura_raw(crudo.get("tipo")):
            continue
        try:
            num_doc = parsear_numero_documento(crudo.get("numeroDocumento"))
        except XubioNormalizacionError:
            continue
        if num_doc.punto_venta == punto_venta and num_doc.letra == letra_objetivo:
            max_numero = max(max_numero, num_doc.numero)
    return max_numero + 1


def construir_payload_cliente_xubio(
    *,
    nombre: str,
    cuit: str,
    categoria_fiscal: Mapping[str, Any],
    email: str,
) -> dict[str, Any]:
    """Construye el payload JSON para `POST /clienteBean` sin credenciales ni valores rígidos."""
    nombre_limpio = " ".join((nombre or "").split())[:255]
    if not nombre_limpio:
        raise ValueError("El nombre del cliente es obligatorio.")
    cuit_norm = normalizar_cuit_xubio(cuit, permitir_vacio=False)
    cuit_guiones = formatear_cuit_sufijo(cuit_norm)
    email_limpio = (email or "").strip()
    if not email_limpio:
        raise ValueError("El correo electrónico del cliente es obligatorio.")

    cat_ref: dict[str, Any] = {}
    cat_id = _extraer_id_entero(categoria_fiscal, ("ID", "id", "categoriaFiscalId"))
    if cat_id is not None:
        cat_ref["ID"] = cat_id
    if isinstance(categoria_fiscal.get("codigo"), str) and categoria_fiscal["codigo"].strip():
        cat_ref["codigo"] = categoria_fiscal["codigo"].strip()
    if isinstance(categoria_fiscal.get("nombre"), str) and categoria_fiscal["nombre"].strip():
        cat_ref["nombre"] = categoria_fiscal["nombre"].strip()
    if not cat_ref:
        raise ValueError("La categoría fiscal de Xubio es obligatoria.")

    return {
        "nombre": nombre_limpio,
        "razonSocial": nombre_limpio,
        "identificacionTributaria": {"codigo": "CUIT"},
        "CUIT": cuit_guiones,
        "categoriaFiscal": cat_ref,
        "pais": {"codigo": "ARGENTINA"},
        "email": email_limpio,
    }


def construir_payload_comprobante_xubio(
    *,
    cliente_id: int,
    punto_venta_ref: Mapping[str, Any],
    moneda_ars: Mapping[str, Any],
    producto_ref: Mapping[str, Any],
    fecha_comprobante: date,
    fecha_vencimiento: date,
    letra: str,
    modo_iva: str,
    alicuota_iva: Decimal | str | int,
    importe_exportado: Decimal | str | int,
    detalle_exportado: str,
    external_id: str,
    marca_conciliacion: str,
    etiqueta: str = "",
    centro_costo_ref: Mapping[str, Any] | None = None,
    deposito_ref: Mapping[str, Any] | None = None,
    circuito_contable_ref: Mapping[str, Any] | None = None,
    modo_emision: str = MODO_EMISION_COMPROBANTE_VENTA,
    numero_documento: str | None = None,
) -> dict[str, Any]:
    """Construye el payload JSON de una FACTURA (`tipo=1`) alineado con `xubio_mapeos`.

    - Nunca emite Notas de Crédito/Débito (`tipo=1` fijo).
    - Nunca acredita cobros (`condicionDePago=1`, sin `transaccionCobranzaItems`).
    - Envía `externalId` idempotente y marca `[COOP-SOL-<id>]` en `descripcion`.
    - Mantiene los cálculos de `precio`, `importe` e `iva` exactos en `Decimal` según letra y
      `modo_iva`, sin asumir condición fiscal del emisor en código.
    """
    if isinstance(cliente_id, bool) or not isinstance(cliente_id, int) or cliente_id < 1:
        raise ValueError("cliente_id debe ser un entero positivo.")
    if modo_emision not in MODOS_EMISION_VALIDOS:
        raise ValueError(f"Modo de emisión inválido: {modo_emision!r}.")
    ext_limpio = (external_id or "").strip()
    if not ext_limpio:
        raise ValueError("external_id es obligatorio para emitir por API.")
    marca_limpia = (marca_conciliacion or "").strip()
    if not marca_limpia:
        raise ValueError("marca_conciliacion es obligatoria.")
    detalle_limpio = " ".join((detalle_exportado or "").split())
    if not detalle_limpio:
        raise ValueError("detalle_exportado es obligatorio.")

    precio, importe, iva = calcular_importes_excel_xubio(
        importe_exportado,
        modo_iva,
        alicuota_iva,
        letra=letra,
    )

    etiqueta_limpia = " ".join((etiqueta or "").split())
    descripcion_cabecera = (
        f"[{marca_limpia}] {etiqueta_limpia}".strip()
        if not marca_limpia.startswith("[")
        else f"{marca_limpia} {etiqueta_limpia}".strip()
    )

    item_linea: dict[str, Any] = {
        "producto": dict(producto_ref),
        "cantidad": 1,
        "precio": precio,
        "importe": importe,
        "iva": iva,
        "porcentajeDescuento": Decimal("0.00"),
        "descripcion": detalle_limpio,
    }
    if centro_costo_ref is not None:
        item_linea["centroDeCosto"] = dict(centro_costo_ref)

    payload: dict[str, Any] = {
        "tipo": 1,
        "cliente": {"cliente_id": cliente_id, "ID": cliente_id},
        "puntoVenta": dict(punto_venta_ref),
        "moneda": dict(moneda_ars),
        "cotizacion": 1,
        "fecha": fecha_comprobante.isoformat(),
        "fechaVto": fecha_vencimiento.isoformat(),
        "condicionDePago": 1,
        "externalId": ext_limpio,
        "descripcion": descripcion_cabecera,
        "transaccionProductoItems": [item_linea],
    }
    if deposito_ref is not None:
        payload["deposito"] = dict(deposito_ref)
    if circuito_contable_ref is not None:
        payload["circuitoContable"] = dict(circuito_contable_ref)
    if modo_emision == MODO_EMISION_COMPROBANTE_VENTA and numero_documento:
        payload["numeroDocumento"] = numero_documento.strip()
    return payload


def _ref_punto_venta(raw: Mapping[str, Any], pv_id: int) -> dict[str, Any]:
    ref: dict[str, Any] = {"ID": pv_id, "puntoVentaId": pv_id}
    if isinstance(raw.get("codigo"), str) and raw["codigo"].strip():
        ref["codigo"] = raw["codigo"].strip()
    if isinstance(raw.get("nombre"), str) and raw["nombre"].strip():
        ref["nombre"] = raw["nombre"].strip()
    return ref


def _ref_producto(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    prod_id = _extraer_id_entero(raw, ("productoid", "productoId", "ID", "id"))
    if prod_id is None:
        return None
    ref: dict[str, Any] = {"ID": prod_id, "productoid": prod_id}
    if isinstance(raw.get("codigo"), str) and raw["codigo"].strip():
        ref["codigo"] = raw["codigo"].strip()
    if isinstance(raw.get("nombre"), str) and raw["nombre"].strip():
        ref["nombre"] = raw["nombre"].strip()
    return ref


def _ref_centro_costo(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    cc_id = _extraer_id_entero(raw, ("centroDeCostoId", "centroCostoId", "ID", "id"))
    if cc_id is None:
        return None
    ref: dict[str, Any] = {"ID": cc_id}
    if isinstance(raw.get("codigo"), str) and raw["codigo"].strip():
        ref["codigo"] = raw["codigo"].strip()
    if isinstance(raw.get("nombre"), str) and raw["nombre"].strip():
        ref["nombre"] = raw["nombre"].strip()
    return ref


def _ref_moneda_ars(monedas: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    for moneda in monedas:
        codigo = str(moneda.get("codigo") or "").strip().upper()
        moneda_id = _extraer_id_entero(moneda, ("ID", "id", "monedaId"))
        if codigo in MONEDAS_XUBIO_ARS_CODIGOS or moneda_id == MONEDA_XUBIO_ARS_ID:
            ref: dict[str, Any] = {
                "ID": moneda_id if moneda_id is not None else MONEDA_XUBIO_ARS_ID,
                "codigo": codigo or "PESOS_ARGENTINOS",
            }
            if isinstance(moneda.get("nombre"), str) and moneda["nombre"].strip():
                ref["nombre"] = moneda["nombre"].strip()
            return ref
    raise XubioConfiguracionError(
        "No se encontró la moneda Pesos Argentinos (ARS / PESOS_ARGENTINOS) en Xubio."
    )


def resolver_catalogos_emision(
    cliente: Any,
    emision_config: XubioEmisionConfig,
    *,
    incluir_centros_costo: bool = False,
) -> CatalogosXubioEmision:
    """Resuelve los catálogos necesarios una sola vez por tanda (fuera de transacciones SQL)."""
    if emision_config.punto_venta_id is None:
        raise XubioConfiguracionError(
            "Configurá XUBIO_PUNTO_VENTA_ID para emitir facturas por API en Xubio."
        )

    monedas_raw = cliente.listar_monedas()
    moneda_ars = _ref_moneda_ars(monedas_raw)

    puntos_raw = cliente.listar_puntos_venta()
    pv_raw_match: dict[str, Any] | None = None
    pv_norm_match: PuntoVentaXubio | None = None
    for pv_raw in puntos_raw:
        try:
            pv_norm = normalizar_punto_venta(pv_raw)
        except XubioNormalizacionError:
            continue
        if pv_norm.punto_venta_id == emision_config.punto_venta_id:
            pv_raw_match = dict(pv_raw)
            pv_norm_match = pv_norm
            break
    if pv_raw_match is None or pv_norm_match is None:
        raise XubioConfiguracionError(
            f"El punto de venta configurado (XUBIO_PUNTO_VENTA_ID={emision_config.punto_venta_id}) "
            "no existe en Xubio."
        )
    if pv_norm_match.activo is False:
        raise XubioConfiguracionError(
            f"El punto de venta configurado (ID {emision_config.punto_venta_id}) "
            "figura inactivo en Xubio."
        )
    if (
        emision_config.modo_emision == MODO_EMISION_FACTURAR
        and punto_venta_requiere_numeracion_manual(pv_norm_match.modo_numeracion)
    ):
        raise XubioConfiguracionError(
            "El punto de venta configurado tiene numeración editable/manual y el modo "
            "'facturar' de Xubio sólo admite puntos de venta automáticos. Usá "
            "XUBIO_MODO_EMISION=comprobante_venta o un punto de venta automático."
        )

    categorias_raw = cliente.listar_categorias_fiscales()
    cat_por_codigo: dict[str, dict[str, Any]] = {}
    cat_por_nombre: dict[str, dict[str, Any]] = {}
    for cat in categorias_raw:
        if not isinstance(cat, Mapping):
            continue
        cat_dict = dict(cat)
        codigo = str(cat.get("codigo") or "").strip()
        nombre = str(cat.get("nombre") or "").strip()
        if codigo:
            cat_por_codigo[_normalizar_clave_catalogo(codigo)] = cat_dict
        if nombre:
            cat_por_nombre[_normalizar_clave_catalogo(nombre)] = cat_dict

    productos_raw = cliente.listar_productos_venta()
    prod_por_clave: dict[str, dict[str, Any]] = {}
    for prod in productos_raw:
        if not isinstance(prod, Mapping):
            continue
        ref = _ref_producto(prod)
        if ref is None:
            continue
        for campo in ("nombre", "codigo"):
            texto = prod.get(campo)
            if isinstance(texto, str) and texto.strip():
                prod_por_clave.setdefault(_normalizar_clave_catalogo(texto), ref)

    cc_por_clave: dict[str, dict[str, Any]] = {}
    if incluir_centros_costo:
        centros_raw = cliente.listar_centros_costo()
        for cc in centros_raw:
            if not isinstance(cc, Mapping):
                continue
            ref = _ref_centro_costo(cc)
            if ref is None:
                continue
            for campo in ("nombre", "codigo"):
                texto = cc.get(campo)
                if isinstance(texto, str) and texto.strip():
                    cc_por_clave.setdefault(_normalizar_clave_catalogo(texto), ref)

    deposito_ref = (
        {"ID": emision_config.deposito_id}
        if emision_config.deposito_id is not None
        else None
    )
    circuito_ref = (
        {"ID": emision_config.circuito_contable_id}
        if emision_config.circuito_contable_id is not None
        else None
    )

    return CatalogosXubioEmision(
        moneda_ars=moneda_ars,
        punto_venta_ref=_ref_punto_venta(pv_raw_match, emision_config.punto_venta_id),
        punto_venta_norm=pv_norm_match,
        categorias_fiscales_por_codigo=cat_por_codigo,
        categorias_fiscales_por_nombre=cat_por_nombre,
        productos_por_clave=prod_por_clave,
        centros_costo_por_clave=cc_por_clave,
        deposito_ref=deposito_ref,
        circuito_contable_ref=circuito_ref,
    )


class XubioClienteEmision(XubioClienteLectura):
    """Cliente acotado de escritura y lectura para emisión asistida en Xubio API 1.1 (#257)."""

    def __init__(
        self,
        config: XubioEmisionConfig | XubioConfig | None = None,
        *,
        emision_enabled: bool | None = None,
        modo_emision: str | None = None,
        punto_venta_id: int | None = None,
        deposito_id: int | None = None,
        circuito_contable_id: int | None = None,
        transporte: TransporteHttpXubio | None = None,
        reloj: Callable[[], float] = time.monotonic,
    ) -> None:
        if config is None:
            emision_cfg = cargar_config_emision_xubio()
        elif isinstance(config, XubioEmisionConfig):
            emision_cfg = config
        else:
            modo = (modo_emision or MODO_EMISION_COMPROBANTE_VENTA).strip()
            if modo not in MODOS_EMISION_VALIDOS:
                raise XubioConfiguracionError(
                    "XUBIO_MODO_EMISION debe ser 'comprobante_venta' o 'facturar'."
                )
            habilitado = config.enabled if emision_enabled is None else bool(emision_enabled)
            emision_cfg = XubioEmisionConfig(
                base=config,
                emision_enabled=bool(config.enabled and habilitado),
                modo_emision=modo,
                punto_venta_id=punto_venta_id,
                deposito_id=deposito_id,
                circuito_contable_id=circuito_contable_id,
            )
        super().__init__(config=emision_cfg.base, transporte=transporte, reloj=reloj)
        self._emision_config = emision_cfg

    @property
    def emision_config(self) -> XubioEmisionConfig:
        return self._emision_config

    def __repr__(self) -> str:
        return (
            f"XubioClienteEmision(config={self._emision_config!r}, "
            f"token_en_cache={self._token_acceso is not None!r})"
        )

    def _exigir_emision_habilitada(self) -> None:
        self._exigir_habilitado()
        if not self._emision_config.emision_enabled:
            raise XubioDeshabilitadoError(
                "La emisión asistida por API en Xubio está deshabilitada."
            )

    def _secretos_activos(self) -> tuple[str | None, ...]:
        return (self._config.client_id, self._config.client_secret, self._token_acceso)

    def _post_json(self, recurso: str, payload: Mapping[str, Any]) -> Any:
        _validar_recurso_escritura(recurso)
        self._exigir_emision_habilitada()

        url = _validar_url_https_permitida(
            f"{self._config.api_base_url}{recurso}",
            self._config.allowed_hosts,
            permitir_query=False,
            error_cls=XubioConfiguracionError,
            mensaje_error="La URL de escritura de Xubio no cumple la política HTTPS.",
        )
        cuerpo = _serializar_payload_json(payload)

        reintento_usado = False
        while True:
            token = self._obtener_bearer_token(forzar_renovacion=reintento_usado)
            respuesta = self._transporte.solicitar(
                metodo="POST",
                url=url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                body=cuerpo,
                timeout=self._config.timeout_seconds,
                max_bytes=MAX_JSON_RESPONSE_BYTES,
            )
            if respuesta.status in {200, 201}:
                return _decodificar_json_decimal(
                    respuesta.body, max_bytes=MAX_JSON_RESPONSE_BYTES
                )
            if respuesta.status == 401:
                es_funcional, detalle, codigo_xubio = _clasificar_error_401(
                    respuesta, secretos=self._secretos_activos()
                )
                if es_funcional:
                    raise XubioFuncionalError(
                        detalle or "Xubio rechazó la operación por error funcional.",
                        codigo_xubio=codigo_xubio,
                    )
                self._invalidar_cache_token()
                if not reintento_usado:
                    reintento_usado = True
                    continue
                raise XubioAutenticacionError(
                    "Xubio rechazó el token de acceso incluso tras renovarlo."
                )
            if respuesta.status in {400, 409, 422}:
                datos_err = _decodificar_json_opcional(respuesta.body)
                detalle = "Xubio rechazó la operación por error funcional."
                codigo_xubio = None
                if isinstance(datos_err, dict):
                    raw_desc = (
                        datos_err.get("description")
                        or datos_err.get("message")
                        or datos_err.get("error")
                    )
                    if isinstance(raw_desc, str) and raw_desc.strip():
                        detalle = _sanitizar_texto_error(
                            raw_desc, secretos=self._secretos_activos()
                        )
                    if datos_err.get("codeResponse") is not None:
                        codigo_xubio = str(datos_err.get("codeResponse")).strip()
                raise XubioFuncionalError(detalle, codigo_xubio=codigo_xubio)
            if respuesta.status == 403:
                raise XubioAutenticacionError(
                    "La aplicación configurada no tiene permisos para emitir en Xubio."
                )
            if respuesta.status == 404:
                raise XubioNoEncontradoError("El recurso de escritura no existe en Xubio.")
            if respuesta.status == 429 or 500 <= respuesta.status <= 599:
                raise XubioNoDisponibleError(
                    f"Xubio no está disponible temporalmente (HTTP {respuesta.status})."
                )
            raise XubioRespuestaInvalidaError(
                f"Xubio devolvió un estado HTTP inesperado ({respuesta.status})."
            )

    def listar_depositos(self) -> list[dict[str, Any]]:
        return self._exigir_lista_objetos(self._get_json("/deposito"), "/deposito")

    def listar_circuitos_contables(self) -> list[dict[str, Any]]:
        return self._exigir_lista_objetos(
            self._get_json("/circuitoContableBean"), "/circuitoContableBean"
        )

    def buscar_cliente_por_cuit(self, cuit: str) -> dict[str, Any] | None:
        """Busca un cliente activo en Xubio por CUIT exacto (`GET /clienteBean`)."""
        self._exigir_habilitado()
        cuit_norm = normalizar_cuit_xubio(cuit, permitir_vacio=False)
        cuit_guiones = formatear_cuit_sufijo(cuit_norm)
        variantes = (cuit_norm, cuit_guiones) if cuit_guiones != cuit_norm else (cuit_norm,)

        for numero_ident in variantes:
            try:
                resultados = self._exigir_lista_objetos(
                    self._get_json(
                        "/clienteBean",
                        params={"numeroIdentificacion": numero_ident, "activo": "1"},
                    ),
                    "/clienteBean",
                )
            except XubioNoEncontradoError:
                continue
            for item in resultados:
                if not _cliente_activo(item):
                    continue
                if _cuit_de_cliente_raw(item) == cuit_norm:
                    return item
        return None

    def crear_cliente(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Crea un cliente en Xubio vía `POST /clienteBean`."""
        return self._exigir_objeto(self._post_json("/clienteBean", payload), "/clienteBean")

    def crear_cliente_con_desambiguacion(
        self,
        payload: Mapping[str, Any],
        *,
        cuit: str,
    ) -> dict[str, Any]:
        """Crea un cliente y reintenta 1 vez con `Nombre (XX-XXXXXXXX-X)` ante colisión homónima."""
        cuit_norm = normalizar_cuit_xubio(cuit, permitir_vacio=False)
        try:
            return self.crear_cliente(payload)
        except XubioFuncionalError as exc:
            if not _es_error_nombre_cliente_duplicado(exc):
                raise
            nombre_actual = " ".join(str(payload.get("nombre") or "").split())
            if not nombre_actual:
                raise
            nombre_desambiguado = desambiguar_nombre_homonimo(
                nombre_actual, cuit_norm, max_len=255
            )
            if nombre_desambiguado == nombre_actual:
                raise
            payload_reintento = dict(payload)
            payload_reintento["nombre"] = nombre_desambiguado
            if "razonSocial" in payload_reintento:
                payload_reintento["razonSocial"] = nombre_desambiguado
            return self.crear_cliente(payload_reintento)

    def asegurar_cliente_por_cuit(
        self,
        *,
        nombre: str,
        cuit: str,
        categoria_fiscal: Mapping[str, Any],
        email: str,
    ) -> dict[str, Any]:
        """Reutiliza cliente por CUIT antes de crear; ante homónimo desambigua una vez."""
        self._exigir_emision_habilitada()
        existente = self.buscar_cliente_por_cuit(cuit)
        if existente is not None:
            return existente
        payload = construir_payload_cliente_xubio(
            nombre=nombre,
            cuit=cuit,
            categoria_fiscal=categoria_fiscal,
            email=email,
        )
        return self.crear_cliente_con_desambiguacion(payload, cuit=cuit)

    def _completar_comprobante_emitido(self, respuesta_post: Mapping[str, Any]) -> dict[str, Any]:
        """Lectura posterior obligatoria: `GET /comprobanteVentaBean/{transaccion_id}`."""
        tx_id = _extraer_id_positivo(
            respuesta_post,
            ("transaccionid", "transaccionId", "transaccion_id", "ID", "id"),
        )
        if tx_id is None:
            raise XubioRespuestaInvalidaError(
                "Xubio no devolvió un identificador de transacción válido tras emitir."
            )
        try:
            return self.obtener_comprobante_venta(tx_id)
        except XubioError as exc:
            detalle = sanitizar_detalle_error_emision(exc, secretos=self._secretos_activos())
            raise XubioPostLecturaError(
                f"El comprobante se creó en Xubio (ID {tx_id}) pero falló la consulta "
                f"posterior de totales ({detalle}). Verificá en Xubio o conciliá por API.",
                transaccion_id=tx_id,
            ) from exc

    def emitir_comprobante_venta(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Emite vía `POST /comprobanteVentaBean` y ejecuta el `GET` obligatorio de totales."""
        resp_post = self._exigir_objeto(
            self._post_json("/comprobanteVentaBean", payload),
            "/comprobanteVentaBean",
        )
        return self._completar_comprobante_emitido(resp_post)

    def facturar_comprobante(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Emite vía `POST /facturar` y ejecuta el `GET` obligatorio de totales."""
        resp_post = self._exigir_objeto(
            self._post_json("/facturar", payload),
            "/facturar",
        )
        return self._completar_comprobante_emitido(resp_post)

    def emitir_comprobante(
        self,
        payload: Mapping[str, Any],
        *,
        modo: str | None = None,
    ) -> dict[str, Any]:
        """Despacha emisión según `modo` (`comprobante_venta` o `facturar`) sin solicitar CAE."""
        modo_efectivo = (modo or self._emision_config.modo_emision).strip()
        if modo_efectivo == MODO_EMISION_COMPROBANTE_VENTA:
            return self.emitir_comprobante_venta(payload)
        if modo_efectivo == MODO_EMISION_FACTURAR:
            return self.facturar_comprobante(payload)
        raise XubioConfiguracionError(
            "XUBIO_MODO_EMISION debe ser 'comprobante_venta' o 'facturar'."
        )
