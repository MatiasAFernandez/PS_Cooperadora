"""Mapeos configurables y cálculo exacto Decimal para exportación de lotes a Xubio (#255).

Módulo puro sin consultas a base de datos: resuelve condiciones ante el IVA, productos/servicios,
centros de costo y desglose impositivo exacto en `Decimal`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from .choices import CentroCosto, CondicionIVA, ProductoServicio

MODO_IVA_EXENTO_SIN_IVA = "EXENTO_SIN_IVA"
MODO_IVA_GRAVADO_PRECIO_FINAL = "GRAVADO_PRECIO_FINAL"
MODO_IVA_GRAVADO_NETO_MAS_IVA = "GRAVADO_NETO_MAS_IVA"

MODOS_IVA_VALIDOS: tuple[str, ...] = (
    MODO_IVA_EXENTO_SIN_IVA,
    MODO_IVA_GRAVADO_PRECIO_FINAL,
    MODO_IVA_GRAVADO_NETO_MAS_IVA,
)

MODOS_IVA_CHOICES: tuple[tuple[str, str], ...] = (
    (
        MODO_IVA_EXENTO_SIN_IVA,
        "Exento / Sin IVA (Factura C o exenta — IVA $ 0,00)",
    ),
    (
        MODO_IVA_GRAVADO_PRECIO_FINAL,
        "Gravado precio final (desglosa neto + IVA = importe solicitado)",
    ),
    (
        MODO_IVA_GRAVADO_NETO_MAS_IVA,
        "Gravado neto + IVA adicional (calcula IVA sobre el importe solicitado)",
    ),
)

MODOS_IVA_ETIQUETAS: dict[str, str] = dict(MODOS_IVA_CHOICES)

CATEGORIAS_IVA_XUBIO: tuple[tuple[str, str], ...] = (
    ("Responsable Inscripto", "RI"),
    ("Exento", "EX"),
    ("Consumidor Final", "CF"),
    ("Monotributista", "MT"),
    ("Exterior", "CE"),
    ("IVA no alcanzado", "NA"),
)

_CATEGORIA_POR_CLAVE_NORMALIZADA: dict[str, tuple[str, str]] = {}
for _nombre_excel, _codigo_api in CATEGORIAS_IVA_XUBIO:
    _CATEGORIA_POR_CLAVE_NORMALIZADA[_nombre_excel.casefold()] = (_nombre_excel, _codigo_api)
    _CATEGORIA_POR_CLAVE_NORMALIZADA[_codigo_api.casefold()] = (_nombre_excel, _codigo_api)

MAPEO_CONDICION_IVA_EXACTO: dict[str, tuple[str, str]] = {
    CondicionIVA.IVA_RESPONSABLE_INSCRIPTO: ("Responsable Inscripto", "RI"),
    CondicionIVA.IVA_SUJETO_EXENTO: ("Exento", "EX"),
    CondicionIVA.CONSUMIDOR_FINAL: ("Consumidor Final", "CF"),
    CondicionIVA.RESPONSABLE_MONOTRIBUTO: ("Monotributista", "MT"),
    CondicionIVA.CLIENTE_EXTERIOR: ("Exterior", "CE"),
    CondicionIVA.IVA_NO_ALCANZADO: ("IVA no alcanzado", "NA"),
}

MAPEO_CONDICION_IVA_AMBIGUO: dict[str, tuple[tuple[str, str], str]] = {
    CondicionIVA.IVA_RI_AGENTE_PERCEPCION: (
        ("Responsable Inscripto", "RI"),
        (
            "«IVA Resp Insc- Agente de Percepción» se propone como «Responsable Inscripto» "
            "en Xubio (configurable mediante XUBIO_MAPEO_CONDICION_IVA_JSON)."
        ),
    ),
    CondicionIVA.MONOTRIBUTO_SOCIAL: (
        ("Monotributista", "MT"),
        (
            "«Monotributo Social» no tiene categoría separada en Xubio; se propone "
            "«Monotributista» (configurable mediante XUBIO_MAPEO_CONDICION_IVA_JSON)."
        ),
    ),
    CondicionIVA.IVA_LIBERADO_19640: (
        ("Exento", "EX"),
        (
            "«IVA Liberado - Ley N° 19.640» no tiene categoría separada en Xubio; se propone "
            "«Exento» (configurable mediante XUBIO_MAPEO_CONDICION_IVA_JSON)."
        ),
    ),
}

_PRODUCTO_ETIQUETAS: dict[str, str] = dict(ProductoServicio.choices)
_CENTRO_COSTO_ETIQUETAS: dict[str, str] = dict(CentroCosto.choices)
_DOS_DECIMALES = Decimal("0.01")
_CIEN = Decimal("100")


@dataclass(frozen=True)
class ResultadoMapeoCondicionIVA:
    excel: str | None
    codigo_api: str | None
    bloqueado: bool = False
    advertencia: str | None = None
    motivo_bloqueo: str | None = None
    desde_override: bool = False


@dataclass(frozen=True)
class ResultadoMapeoProducto:
    producto_xubio: str | None
    bloqueado: bool = False
    motivo_bloqueo: str | None = None
    origen: str = ""


def parsear_mapeo_json(raw: object, *, nombre: str = "mapeo") -> dict[str, str]:
    """Convierte una configuración dict o JSON string opcional en `dict[str, str]`."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        texto = raw.strip()
        if not texto:
            return {}
        try:
            datos = json.loads(texto)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{nombre} debe contener un objeto JSON válido.") from exc
    elif isinstance(raw, Mapping):
        datos = dict(raw)
    else:
        raise ValueError(f"{nombre} debe ser un diccionario o cadena JSON de objeto.")

    if not isinstance(datos, dict):
        raise ValueError(f"{nombre} debe ser un objeto JSON (clave -> valor).")

    resultado: dict[str, str] = {}
    for clave, valor in datos.items():
        if not isinstance(clave, str) or not isinstance(valor, str):
            raise ValueError(f"{nombre} debe contener claves y valores de texto.")
        clave_limpia = clave.strip()
        if clave_limpia:
            resultado[clave_limpia] = valor.strip()
    return resultado


def _resolver_categoria_xubio(valor: str) -> tuple[str, str] | None:
    limpio = valor.strip()
    if not limpio:
        return None
    return _CATEGORIA_POR_CLAVE_NORMALIZADA.get(limpio.casefold())


def mapear_condicion_iva(
    condicion_local: str,
    *,
    overrides: object = None,
) -> ResultadoMapeoCondicionIVA:
    """Mapea una `CondicionIVA` local a una de las 6 categorías exactas de Xubio."""
    clave = (condicion_local or "").strip()
    if not clave:
        return ResultadoMapeoCondicionIVA(
            excel=None,
            codigo_api=None,
            bloqueado=True,
            motivo_bloqueo="La solicitud no tiene condición ante el IVA informada.",
        )

    mapa_overrides = parsear_mapeo_json(overrides, nombre="XUBIO_MAPEO_CONDICION_IVA_JSON")
    if clave in mapa_overrides:
        destino_raw = mapa_overrides[clave]
        categoria = _resolver_categoria_xubio(destino_raw)
        if categoria is None:
            validas = ", ".join(nombre for nombre, _ in CATEGORIAS_IVA_XUBIO)
            return ResultadoMapeoCondicionIVA(
                excel=None,
                codigo_api=None,
                bloqueado=True,
                motivo_bloqueo=(
                    f"El override configurado para {clave} («{destino_raw}») no corresponde "
                    f"a una condición IVA válida de Xubio ({validas})."
                ),
            )
        return ResultadoMapeoCondicionIVA(
            excel=categoria[0],
            codigo_api=categoria[1],
            bloqueado=False,
            desde_override=True,
        )

    if clave in MAPEO_CONDICION_IVA_EXACTO:
        excel, codigo = MAPEO_CONDICION_IVA_EXACTO[clave]
        return ResultadoMapeoCondicionIVA(excel=excel, codigo_api=codigo)

    if clave in MAPEO_CONDICION_IVA_AMBIGUO:
        (excel, codigo), advertencia = MAPEO_CONDICION_IVA_AMBIGUO[clave]
        return ResultadoMapeoCondicionIVA(
            excel=excel,
            codigo_api=codigo,
            advertencia=advertencia,
        )

    if clave == CondicionIVA.PROVEEDOR_EXTERIOR:
        return ResultadoMapeoCondicionIVA(
            excel=None,
            codigo_api=None,
            bloqueado=True,
            motivo_bloqueo=(
                "«Proveedor del Exterior» está bloqueado para comprobantes de venta en Xubio. "
                "Definí un override explícito en XUBIO_MAPEO_CONDICION_IVA_JSON si corresponde."
            ),
        )

    return ResultadoMapeoCondicionIVA(
        excel=None,
        codigo_api=None,
        bloqueado=True,
        motivo_bloqueo=f"Condición ante el IVA local desconocida para Xubio: «{clave}».",
    )


def resolver_producto_xubio(
    producto_local: str,
    *,
    mapeo_productos: object = None,
    producto_formulario: str = "",
    producto_default: str = "",
) -> ResultadoMapeoProducto:
    """Resuelve el nombre de `PRODUCTOSERVICIO` de Xubio desde mapeo JSON o fallback del lote."""
    mapa = parsear_mapeo_json(mapeo_productos, nombre="XUBIO_MAPEO_PRODUCTOS_JSON")
    clave = (producto_local or "").strip()
    etiqueta = _PRODUCTO_ETIQUETAS.get(clave, "")

    for candidato in (clave, etiqueta):
        if candidato and candidato in mapa and mapa[candidato]:
            return ResultadoMapeoProducto(
                producto_xubio=mapa[candidato][:120],
                origen="mapeo",
            )

    fallback = (producto_formulario or "").strip() or (producto_default or "").strip()
    if fallback:
        return ResultadoMapeoProducto(
            producto_xubio=fallback[:120],
            origen="formulario",
        )

    return ResultadoMapeoProducto(
        producto_xubio=None,
        bloqueado=True,
        motivo_bloqueo=(
            "Falta el producto/servicio de Xubio: indicá un producto por defecto para el lote "
            "o configurá XUBIO_MAPEO_PRODUCTOS_JSON."
        ),
    )


def resolver_centro_costo_xubio(
    centro_costo_local: str,
    *,
    mapeo_centros_costo: object = None,
    incluir: bool = True,
) -> str:
    """Resuelve `CENTRODECOSTO` opcional de Xubio a partir de `XUBIO_MAPEO_CENTROS_COSTO_JSON`."""
    if not incluir:
        return ""
    clave = (centro_costo_local or "").strip()
    if not clave:
        return ""
    mapa = parsear_mapeo_json(mapeo_centros_costo, nombre="XUBIO_MAPEO_CENTROS_COSTO_JSON")
    etiqueta = _CENTRO_COSTO_ETIQUETAS.get(clave, "")
    for candidato in (clave, etiqueta):
        if candidato and candidato in mapa:
            return mapa[candidato][:120]
    return ""


def _a_decimal_exacto(valor: object, *, nombre: str) -> Decimal:
    if isinstance(valor, bool | float):
        raise ValueError(f"{nombre} debe ser Decimal o texto numérico exacto, sin flotantes.")
    if isinstance(valor, Decimal):
        numero = valor
    elif isinstance(valor, int):
        numero = Decimal(valor)
    elif isinstance(valor, str):
        texto = valor.strip().replace(",", ".")
        if not texto:
            raise ValueError(f"{nombre} no puede estar vacío.")
        try:
            numero = Decimal(texto)
        except InvalidOperation as exc:
            raise ValueError(f"{nombre} no es un número decimal válido.") from exc
    else:
        raise ValueError(f"{nombre} no es un número decimal válido.")
    if not numero.is_finite():
        raise ValueError(f"{nombre} debe ser finito.")
    return numero


def calcular_importes_iva(
    total: Decimal | str | int,
    modo_iva: str,
    alicuota: Decimal | str | int = Decimal("21"),
) -> tuple[Decimal, Decimal, Decimal]:
    """Devuelve `(precio, importe, iva)` exactos en `Decimal` según el modo IVA del lote."""
    total_dec = _a_decimal_exacto(total, nombre="total").quantize(
        _DOS_DECIMALES, rounding=ROUND_HALF_UP
    )
    if total_dec < _DOS_DECIMALES:
        raise ValueError("El importe debe ser mayor o igual a 0.01.")

    modo = (modo_iva or "").strip()
    if modo not in MODOS_IVA_VALIDOS:
        raise ValueError(f"Modo IVA inválido: {modo!r}.")

    if modo == MODO_IVA_EXENTO_SIN_IVA:
        return total_dec, total_dec, Decimal("0.00")

    alicuota_dec = _a_decimal_exacto(alicuota, nombre="alicuota")
    if alicuota_dec < Decimal("0") or alicuota_dec > _CIEN:
        raise ValueError("La alícuota de IVA debe estar entre 0 y 100.")

    if modo == MODO_IVA_GRAVADO_PRECIO_FINAL:
        divisor = Decimal("1") + (alicuota_dec / _CIEN)
        neto = (total_dec / divisor).quantize(_DOS_DECIMALES, rounding=ROUND_HALF_UP)
        iva_monto = (total_dec - neto).quantize(_DOS_DECIMALES, rounding=ROUND_HALF_UP)
        return neto, neto, iva_monto

    # MODO_IVA_GRAVADO_NETO_MAS_IVA
    iva_monto = (total_dec * alicuota_dec / _CIEN).quantize(_DOS_DECIMALES, rounding=ROUND_HALF_UP)
    return total_dec, total_dec, iva_monto
