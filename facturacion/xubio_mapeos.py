"""Mapeos configurables y cálculo exacto Decimal para exportación de lotes a Xubio (#255).

Módulo puro sin consultas a base de datos: resuelve condiciones ante el IVA, productos/servicios,
centros de costo y desglose impositivo exacto en `Decimal`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from django.conf import settings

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

MODOS_IVA_ETIQUETAS_CORTAS: dict[str, str] = {
    MODO_IVA_EXENTO_SIN_IVA: "Exento / Sin IVA",
    MODO_IVA_GRAVADO_PRECIO_FINAL: "Gravado precio final",
    MODO_IVA_GRAVADO_NETO_MAS_IVA: "Gravado neto + IVA",
}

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


def _normalizar_letra_comprobante(letra: str) -> str:
    letra_norm = (letra or "").strip().upper()
    if len(letra_norm) != 1 or not ("A" <= letra_norm <= "Z"):
        raise ValueError(f"Letra de comprobante inválida: {letra!r}.")
    return letra_norm


def calcular_importes_excel_xubio(
    total: Decimal | str | int,
    modo_iva: str,
    alicuota: Decimal | str | int = Decimal("21"),
    *,
    letra: str,
) -> tuple[Decimal, Decimal, Decimal]:
    """Devuelve `(precio, importe, iva)` exactos en `Decimal` para `facturas_xubio.xls`.

    Reglas empíricas verificadas en importación `.xls` de Xubio (#263):
    - Factura `A`: Xubio suma `IMPORTE (neto) + IVA = Total` (IVA discriminado).
    - Factura `B`: Xubio toma `PRECIO` e `IMPORTE` como precio final con IVA incluido y
      desglosa el IVA internamente según la alícuota del producto, ignorando la columna `IVA`.
      Por eso `IVA` siempre se exporta en `0.00` (en `GRAVADO_NETO_MAS_IVA` se adiciona el
      IVA al precio final para preservar el total esperado).
    - Factura `C`, `E` y resto de letras no discriminadas: siempre `(total, total, 0.00)`.
    """
    total_dec = _a_decimal_exacto(total, nombre="total").quantize(
        _DOS_DECIMALES, rounding=ROUND_HALF_UP
    )
    if total_dec < _DOS_DECIMALES:
        raise ValueError("El importe debe ser mayor o igual a 0.01.")

    modo = (modo_iva or "").strip()
    if modo not in MODOS_IVA_VALIDOS:
        raise ValueError(f"Modo IVA inválido: {modo!r}.")

    letra_norm = _normalizar_letra_comprobante(letra)

    if modo == MODO_IVA_EXENTO_SIN_IVA:
        return total_dec, total_dec, Decimal("0.00")

    alicuota_dec = _a_decimal_exacto(alicuota, nombre="alicuota")
    if alicuota_dec < Decimal("0") or alicuota_dec > _CIEN:
        raise ValueError("La alícuota de IVA debe estar entre 0 y 100.")

    if letra_norm == "A":
        if modo == MODO_IVA_GRAVADO_PRECIO_FINAL:
            divisor = Decimal("1") + (alicuota_dec / _CIEN)
            neto = (total_dec / divisor).quantize(_DOS_DECIMALES, rounding=ROUND_HALF_UP)
            iva_monto = (total_dec - neto).quantize(_DOS_DECIMALES, rounding=ROUND_HALF_UP)
            return neto, neto, iva_monto

        # MODO_IVA_GRAVADO_NETO_MAS_IVA
        iva_monto = (total_dec * alicuota_dec / _CIEN).quantize(
            _DOS_DECIMALES, rounding=ROUND_HALF_UP
        )
        return total_dec, total_dec, iva_monto

    if letra_norm == "B":
        if modo == MODO_IVA_GRAVADO_PRECIO_FINAL:
            return total_dec, total_dec, Decimal("0.00")

        # MODO_IVA_GRAVADO_NETO_MAS_IVA -> exportar precio final (neto + IVA) con columna IVA 0.00
        iva_adicional = (total_dec * alicuota_dec / _CIEN).quantize(
            _DOS_DECIMALES, rounding=ROUND_HALF_UP
        )
        total_final = (total_dec + iva_adicional).quantize(_DOS_DECIMALES, rounding=ROUND_HALF_UP)
        return total_final, total_final, Decimal("0.00")

    # Factura C, E y demás comprobantes que no discriminan IVA en .xls
    return total_dec, total_dec, Decimal("0.00")


def calcular_importes_iva(
    total: Decimal | str | int,
    modo_iva: str,
    alicuota: Decimal | str | int = Decimal("21"),
    *,
    letra: str = "A",
) -> tuple[Decimal, Decimal, Decimal]:
    """Devuelve `(precio, importe, iva)` exactos en `Decimal` según modo IVA y letra.

    Por defecto usa `letra="A"` para mantener compatibilidad con cálculos de desglose
    discriminado; para exportación `.xls` usar `letra` explícita o `calcular_importes_excel_xubio`.
    """
    return calcular_importes_excel_xubio(total, modo_iva, alicuota, letra=letra)


def _formatear_cuit_visible(valor: object) -> str:
    texto = str(valor or "").strip()
    if not texto:
        return "Sin configurar"
    digitos = "".join(ch for ch in texto if ch.isdigit())
    if len(digitos) == 11:
        return f"{digitos[:2]}-{digitos[2:10]}-{digitos[10]}"
    return texto


def formatear_cuit_sufijo(cuit: str) -> str:
    digitos = "".join(ch for ch in str(cuit or "") if ch.isdigit())
    if len(digitos) == 11:
        return f"{digitos[:2]}-{digitos[2:10]}-{digitos[10]}"
    return str(cuit or "").strip()


def desambiguar_nombre_homonimo(nombre: str, cuit: str, *, max_len: int = 255) -> str:
    """Genera el nombre desambiguado determinístico `Nombre (XX-XXXXXXXX-X)` (<= max_len)."""
    limpio = " ".join((nombre or "").split())
    sufijo = f" ({formatear_cuit_sufijo(cuit)})"
    if limpio.endswith(sufijo) and len(limpio) <= max_len:
        return limpio
    limite_base = max(0, max_len - len(sufijo))
    base = limpio[:limite_base].rstrip()
    return f"{base}{sufijo}"[:max_len]


def _entero_positivo_opcional(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        limpio = raw.strip()
        if limpio.isascii() and limpio.isdigit():
            valor = int(limpio)
            return valor if valor >= 1 else None
    return None


def _contar_entradas_mapeo(raw: object) -> int:
    try:
        return len(parsear_mapeo_json(raw))
    except ValueError:
        return 0


def resumen_configuracion_xubio(config_source: object | None = None) -> dict[str, Any]:
    """Devuelve un resumen de sólo lectura de la configuración Xubio sin exponer secretos.

    Nunca incluye `XUBIO_CLIENT_ID`, `XUBIO_CLIENT_SECRET`, tokens, valores de `XUBIO_EMPRESA_ID`
    ni URLs firmadas.
    """
    fuente = settings if config_source is None else config_source

    letra_default = str(getattr(fuente, "XUBIO_EXPORT_LETRA_DEFAULT", "C") or "C").strip().upper()
    pv_raw = str(getattr(fuente, "XUBIO_EXPORT_PUNTO_VENTA_DEFAULT", "00001") or "00001").strip()
    punto_venta_default = f"{int(pv_raw):05d}" if pv_raw.isascii() and pv_raw.isdigit() else pv_raw

    modo_codigo = str(
        getattr(fuente, "XUBIO_EXPORT_MODO_IVA_DEFAULT", MODO_IVA_EXENTO_SIN_IVA)
        or MODO_IVA_EXENTO_SIN_IVA
    ).strip()
    modo_etiqueta = MODOS_IVA_ETIQUETAS.get(modo_codigo, modo_codigo)
    modo_corto = MODOS_IVA_ETIQUETAS_CORTAS.get(modo_codigo, modo_etiqueta)

    alicuota_default = str(
        getattr(fuente, "XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT", "21") or "21"
    ).strip()
    cuenta_clientes = str(
        getattr(fuente, "XUBIO_EXPORT_CUENTA_CONTABLE_CLIENTES", "Deudores por Venta")
        or "Deudores por Venta"
    ).strip()
    producto_default = str(
        getattr(fuente, "XUBIO_EXPORT_PRODUCTO_DEFAULT", "") or ""
    ).strip()
    empresa_raw = str(getattr(fuente, "XUBIO_EMPRESA_ID", "") or "").strip()
    api_habilitada = bool(getattr(fuente, "XUBIO_ENABLED", False))
    emision_flag = bool(getattr(fuente, "XUBIO_EMISION_ENABLED", False))
    emision_habilitada = api_habilitada and emision_flag
    modo_emision = (
        str(getattr(fuente, "XUBIO_MODO_EMISION", "comprobante_venta") or "comprobante_venta")
        .strip()
    )
    punto_venta_id = _entero_positivo_opcional(getattr(fuente, "XUBIO_PUNTO_VENTA_ID", None))
    deposito_id = _entero_positivo_opcional(getattr(fuente, "XUBIO_DEPOSITO_ID", None))
    circuito_contable_id = _entero_positivo_opcional(
        getattr(fuente, "XUBIO_CIRCUITO_CONTABLE_ID", None)
    )

    return {
        "api_habilitada": api_habilitada,
        "permitir_sin_cae": bool(getattr(fuente, "XUBIO_PERMITIR_SIN_CAE", False)),
        "empresa_id_configurada": bool(empresa_raw),
        "cuit_emisor": _formatear_cuit_visible(getattr(fuente, "XUBIO_CUIT_EMISOR", None)),
        "letra_default": letra_default,
        "punto_venta_default": punto_venta_default,
        "modo_iva_default_codigo": modo_codigo,
        "modo_iva_default": modo_etiqueta,
        "modo_iva_default_corto": modo_corto,
        "alicuota_iva_default": alicuota_default,
        "cuenta_contable_clientes": cuenta_clientes,
        "producto_default": producto_default,
        "cantidad_mapeo_productos": _contar_entradas_mapeo(
            getattr(fuente, "XUBIO_MAPEO_PRODUCTOS_JSON", {})
        ),
        "cantidad_mapeo_centros_costo": _contar_entradas_mapeo(
            getattr(fuente, "XUBIO_MAPEO_CENTROS_COSTO_JSON", {})
        ),
        "cantidad_mapeo_condicion_iva": _contar_entradas_mapeo(
            getattr(fuente, "XUBIO_MAPEO_CONDICION_IVA_JSON", {})
        ),
        "emision_api": {
            "habilitada": emision_habilitada,
            "modo_emision": modo_emision,
            "punto_venta_id": punto_venta_id,
            "deposito_id": deposito_id,
            "circuito_contable_id": circuito_contable_id,
        },
    }


def resumen_parametros_fiscales_linea(parametros: Mapping[str, Any]) -> str:
    """Construye una línea compacta con los parámetros fiscales vigentes para el Paso 1."""
    letra = str(parametros.get("letra") or "C").strip().upper()
    pv_raw = str(parametros.get("punto_venta") or "00001").strip()
    pv_fmt = f"{int(pv_raw):05d}" if pv_raw.isascii() and pv_raw.isdigit() else pv_raw
    modo_codigo = str(parametros.get("modo_iva") or MODO_IVA_EXENTO_SIN_IVA).strip()
    modo_corto = MODOS_IVA_ETIQUETAS_CORTAS.get(
        modo_codigo, MODOS_IVA_ETIQUETAS.get(modo_codigo, modo_codigo)
    )
    alicuota = str(parametros.get("alicuota_iva") or "21").strip()
    if modo_codigo != MODO_IVA_EXENTO_SIN_IVA and letra in {"A", "B"}:
        modo_texto = f"{modo_corto} ({alicuota} %)"
    else:
        modo_texto = modo_corto
    cuenta = str(parametros.get("cuenta_contable_clientes") or "Deudores por Venta").strip()
    partes = [f"Factura {letra}", f"PV {pv_fmt}", modo_texto, f"Cuenta {cuenta}"]
    producto = str(parametros.get("producto_default") or "").strip()
    if producto:
        partes.append(f"Producto {producto}")
    return " · ".join(partes)
