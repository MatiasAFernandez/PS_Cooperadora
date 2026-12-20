"""Normalización pura (sin HTTP ni BD) de respuestas de Xubio API 1.1 (#251)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, NamedTuple, overload

from django.core.exceptions import ValidationError

from facturacion.validation import validar_cuit

from .xubio import RECURSO_COMPROBANTE_VENTA, XubioRespuestaInvalidaError

IMPORTE_MINIMO = Decimal("0.01")
IMPORTE_MAXIMO = Decimal("9999999999.99")
PUNTO_VENTA_MINIMO = 1
PUNTO_VENTA_MAXIMO = 99999
NUMERO_COMPROBANTE_MINIMO = 1
NUMERO_COMPROBANTE_MAXIMO = 99999999
MONEDA_XUBIO_ARS_ID = -2
MONEDAS_XUBIO_ARS_CODIGOS = frozenset({"PESOS_ARGENTINOS", "ARS"})
TIPOS_COMPROBANTE_XUBIO: Mapping[int, str] = {
    1: "FACTURA",
    2: "NOTA_DEBITO",
    3: "NOTA_CREDITO",
}
_IDENTIFICACIONES_CUIT = frozenset({"CUIT", "CUIL"})
_RE_NUMERO_DOCUMENTO = re.compile(r"([A-Za-z])-([0-9]{1,5})-([0-9]{1,8})")
_RE_CUIT_ENTRADA = re.compile(r"(?:[0-9]{2}-[0-9]{8}-[0-9]|[0-9]{11})")
_RE_DECIMAL_STR = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")
_RE_FECHA_ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class XubioNormalizacionError(XubioRespuestaInvalidaError, ValueError):
    """Error de validación o normalización de datos devueltos por Xubio."""

    codigo = "RESPUESTA_INVALIDA"


class NumeroDocumentoXubio(NamedTuple):
    """Identidad fiscal descompuesta de `numeroDocumento`."""

    letra: str
    punto_venta: int
    numero: int


@dataclass(frozen=True)
class PuntoVentaXubio:
    """Representación inmutable y normalizada de un punto de venta de Xubio."""

    punto_venta_id: int
    nombre: str
    codigo: str | None = None
    numero_punto_venta: int | None = None
    modo_numeracion: str | None = None
    facturacion_electronica_xubio: bool | None = None
    activo: bool | None = None


@dataclass(frozen=True)
class ClienteXubio:
    """Representación inmutable y normalizada de un cliente de Xubio."""

    cliente_id: int
    nombre: str
    razon_social: str | None = None
    cuit: str | None = None
    identificacion_tributaria: str | None = None
    categoria_fiscal: str | None = None
    email: str | None = None
    activo: bool | None = None


@dataclass(frozen=True)
class CandidatoComprobanteXubio:
    """Candidato inmutable de comprobante de venta Xubio listo para validación local."""

    transaccion_id: int
    tipo: str
    letra: str
    punto_venta: int
    numero: int
    fecha_emision: date
    importe: Decimal
    moneda_codigo: str
    empresa_xubio_id: str | None = None
    recurso_xubio: str = RECURSO_COMPROBANTE_VENTA
    cuit_emisor: str | None = None
    external_id: str | None = None
    cliente_id: int | None = None
    cuit_receptor_xubio: str | None = None
    nombre_receptor_xubio: str | None = None
    categoria_fiscal_xubio: str | None = None
    cae: str | None = None
    cae_vencimiento: date | None = None
    punto_venta_electronico: bool | None = None

    @property
    def numero_documento(self) -> str:
        return f"{self.letra}-{self.punto_venta:05d}-{self.numero:08d}"

    @property
    def tiene_cae(self) -> bool:
        return self.cae is not None


def _contiene_control(texto: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in texto)


def _texto_opcional(valor: object, nombre: str) -> str | None:
    if valor is None:
        return None
    if not isinstance(valor, str):
        raise XubioNormalizacionError(f"{nombre} debe ser texto.")
    if _contiene_control(valor):
        raise XubioNormalizacionError(f"{nombre} contiene caracteres de control inválidos.")
    limpio = valor.strip()
    return limpio or None


def _entero_positivo_desde_claves(
    payload: Mapping[str, Any],
    claves: tuple[str, ...],
    nombre: str,
) -> int:
    for clave in claves:
        if clave in payload and payload[clave] is not None:
            valor = payload[clave]
            if isinstance(valor, bool):
                raise XubioNormalizacionError(f"{nombre} debe ser un entero positivo.")
            if isinstance(valor, int) and valor >= 1:
                return valor
            if isinstance(valor, str) and valor.strip().isdigit():
                entero = int(valor.strip())
                if entero >= 1:
                    return entero
            raise XubioNormalizacionError(f"{nombre} debe ser un entero positivo.")
    raise XubioNormalizacionError(f"Falta el identificador obligatorio {nombre}.")


def _entero_positivo_opcional_desde_claves(
    payload: Mapping[str, Any],
    claves: tuple[str, ...],
    nombre: str,
) -> int | None:
    for clave in claves:
        if clave in payload and payload[clave] is not None:
            valor = payload[clave]
            if isinstance(valor, str) and not valor.strip():
                return None
            return _entero_positivo_desde_claves({clave: valor}, (clave,), nombre)
    return None


def _booleano_opcional(valor: object, nombre: str) -> bool | None:
    if valor is None:
        return None
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, int):
        if valor in (0, 1):
            return bool(valor)
        raise XubioNormalizacionError(f"{nombre} debe ser booleano o 0/1.")
    if isinstance(valor, str):
        limpio = valor.strip().lower()
        if not limpio:
            return None
        if limpio in {"1", "true"}:
            return True
        if limpio in {"0", "false"}:
            return False
    raise XubioNormalizacionError(f"{nombre} debe ser booleano o 0/1.")


def _extraer_etiqueta_catalogo(
    valor: object,
    nombre: str,
    *,
    preferir: str = "nombre",
) -> str | None:
    if valor is None:
        return None
    if isinstance(valor, str):
        return _texto_opcional(valor, nombre)
    if isinstance(valor, Mapping):
        claves = ("nombre", "codigo") if preferir == "nombre" else ("codigo", "nombre")
        for clave in claves:
            candidato = _texto_opcional(valor.get(clave), f"{nombre}.{clave}")
            if candidato:
                return candidato
        return None
    raise XubioNormalizacionError(f"{nombre} tiene una estructura inválida.")


def _parsear_fecha_iso(valor: object, nombre: str, *, obligatoria: bool) -> date | None:
    if valor is None:
        if obligatoria:
            raise XubioNormalizacionError(f"{nombre} es obligatoria.")
        return None
    if not isinstance(valor, str):
        raise XubioNormalizacionError(f"{nombre} debe ser una fecha ISO YYYY-MM-DD.")
    if _contiene_control(valor):
        raise XubioNormalizacionError(f"{nombre} contiene caracteres inválidos.")
    texto = valor.strip()
    if not texto:
        if obligatoria:
            raise XubioNormalizacionError(f"{nombre} es obligatoria.")
        return None
    if not _RE_FECHA_ISO.fullmatch(texto):
        raise XubioNormalizacionError(f"{nombre} debe tener formato ISO YYYY-MM-DD.")
    try:
        return date.fromisoformat(texto)
    except ValueError as exc:
        raise XubioNormalizacionError(f"{nombre} no corresponde a una fecha válida.") from exc


def parsear_numero_documento(valor: object) -> NumeroDocumentoXubio:
    """Parsea `numeroDocumento` (`LETRA-PV-NUMERO`) de forma estricta y fail-closed."""
    if not isinstance(valor, str) or _contiene_control(valor):
        raise XubioNormalizacionError(
            "numeroDocumento debe tener el formato LETRA-PUNTO_VENTA-NUMERO."
        )
    texto = valor.strip()
    match = _RE_NUMERO_DOCUMENTO.fullmatch(texto)
    if match is None:
        raise XubioNormalizacionError(
            "numeroDocumento debe tener el formato LETRA-PUNTO_VENTA-NUMERO."
        )
    letra = match.group(1).upper()
    punto_venta = int(match.group(2))
    numero = int(match.group(3))
    if not (PUNTO_VENTA_MINIMO <= punto_venta <= PUNTO_VENTA_MAXIMO):
        raise XubioNormalizacionError("El punto de venta debe estar entre 1 y 99999.")
    if not (NUMERO_COMPROBANTE_MINIMO <= numero <= NUMERO_COMPROBANTE_MAXIMO):
        raise XubioNormalizacionError("El número de comprobante debe estar entre 1 y 99999999.")
    return NumeroDocumentoXubio(letra=letra, punto_venta=punto_venta, numero=numero)


@overload
def normalizar_cuit_xubio(valor: object, *, permitir_vacio: Literal[False] = False) -> str: ...


@overload
def normalizar_cuit_xubio(valor: object, *, permitir_vacio: Literal[True]) -> str | None: ...


def normalizar_cuit_xubio(valor: object, *, permitir_vacio: bool = False) -> str | None:
    """Quita guiones del formato estándar de CUIT y valida dígito verificador con `validar_cuit`."""
    if valor is None:
        if permitir_vacio:
            return None
        raise XubioNormalizacionError("El CUIT es obligatorio.")
    if not isinstance(valor, str) or _contiene_control(valor):
        raise XubioNormalizacionError("El CUIT debe ser una cadena válida.")
    limpio = valor.strip()
    if not limpio:
        if permitir_vacio:
            return None
        raise XubioNormalizacionError("El CUIT es obligatorio.")
    if not _RE_CUIT_ENTRADA.fullmatch(limpio):
        raise XubioNormalizacionError("El CUIT no cumple el formato de 11 dígitos.")
    solo_digitos = limpio.replace("-", "")
    try:
        validar_cuit(solo_digitos)
    except ValidationError as exc:
        raise XubioNormalizacionError("El CUIT no tiene un dígito verificador válido.") from exc
    return solo_digitos


def normalizar_importe_decimal(valor: object) -> Decimal:
    """Normaliza un importe a `Decimal` exacto (0.01..9999999999.99, máx. 2 decimales)."""
    if valor is None or isinstance(valor, bool | float):
        raise XubioNormalizacionError(
            "El importe debe ser un Decimal exacto (no se admiten float, bool ni None)."
        )
    if isinstance(valor, Decimal):
        numero = valor
    elif isinstance(valor, int):
        numero = Decimal(valor)
    elif isinstance(valor, str):
        if _contiene_control(valor):
            raise XubioNormalizacionError("El importe contiene caracteres inválidos.")
        texto = valor.strip()
        if not texto or not _RE_DECIMAL_STR.fullmatch(texto):
            raise XubioNormalizacionError("El importe decimal tiene un formato inválido.")
        try:
            numero = Decimal(texto)
        except InvalidOperation as exc:
            raise XubioNormalizacionError("El importe decimal no es válido.") from exc
    else:
        raise XubioNormalizacionError("El importe debe ser Decimal, entero o cadena numérica.")

    if not numero.is_finite():
        raise XubioNormalizacionError("El importe debe ser un número decimal finito.")
    if numero < IMPORTE_MINIMO or numero > IMPORTE_MAXIMO:
        raise XubioNormalizacionError(
            "El importe debe estar entre 0.01 y 9999999999.99."
        )
    _, digitos, exponente = numero.as_tuple()
    if isinstance(exponente, int) and exponente < -2:
        sobrantes = -exponente - 2
        if any(digito != 0 for digito in digitos[-sobrantes:]):
            raise XubioNormalizacionError("El importe admite como máximo 2 decimales.")
        return Decimal((0, digitos[:-sobrantes], -2))
    return numero.quantize(Decimal("0.01"))


def normalizar_punto_venta(payload: Mapping[str, Any]) -> PuntoVentaXubio:
    """Normaliza un registro de `GET /puntoVentaBean`."""
    if not isinstance(payload, Mapping):
        raise XubioNormalizacionError("El punto de venta debe ser un objeto JSON.")
    pv_id = _entero_positivo_desde_claves(
        payload, ("puntoVentaId", "ID", "id"), "puntoVentaId"
    )
    nombre = _texto_opcional(payload.get("nombre"), "puntoVenta.nombre")
    if not nombre:
        raise XubioNormalizacionError("El punto de venta debe incluir un nombre.")
    codigo = _texto_opcional(payload.get("codigo"), "puntoVenta.codigo")
    numero_pv: int | None = None
    raw_pv_num = payload.get("puntoVenta")
    if raw_pv_num is not None and not (isinstance(raw_pv_num, str) and not raw_pv_num.strip()):
        numero_pv = _entero_positivo_desde_claves(
            {"puntoVenta": raw_pv_num}, ("puntoVenta",), "puntoVenta.puntoVenta"
        )
        if numero_pv > PUNTO_VENTA_MAXIMO:
            raise XubioNormalizacionError("El número de punto de venta supera 99999.")

    modo_numeracion = _texto_opcional(
        payload.get("modoNumeracion"), "puntoVenta.modoNumeracion"
    )
    fact_electronica = _booleano_opcional(
        payload.get("factElectronicaConXB"), "puntoVenta.factElectronicaConXB"
    )
    activo = _booleano_opcional(payload.get("activo"), "puntoVenta.activo")
    return PuntoVentaXubio(
        punto_venta_id=pv_id,
        nombre=nombre,
        codigo=codigo,
        numero_punto_venta=numero_pv,
        modo_numeracion=modo_numeracion,
        facturacion_electronica_xubio=fact_electronica,
        activo=activo,
    )


def extraer_cuit_raw(payload: Mapping[str, Any]) -> object:
    """Obtiene el campo `cuit` o `CUIT` priorizando el primer valor no vacío."""
    for clave in ("cuit", "CUIT"):
        if clave in payload and payload[clave] is not None:
            valor = payload[clave]
            if isinstance(valor, str) and not valor.strip():
                continue
            return valor
    if "cuit" in payload:
        return payload["cuit"]
    return payload.get("CUIT")


def _analizar_identificacion_tributaria(
    valor: object,
    nombre_campo: str,
) -> tuple[str | None, bool | None]:
    """Devuelve `(etiqueta, es_cuit_o_cuil)` revisando `codigo` y `nombre`."""
    if valor is None:
        return None, None
    if isinstance(valor, str):
        texto = _texto_opcional(valor, nombre_campo)
        if texto is None:
            return None, None
        return texto, texto.upper() in _IDENTIFICACIONES_CUIT
    if isinstance(valor, Mapping):
        codigo = _texto_opcional(valor.get("codigo"), f"{nombre_campo}.codigo")
        nombre = _texto_opcional(valor.get("nombre"), f"{nombre_campo}.nombre")
        if codigo is None and nombre is None:
            return None, None
        if codigo and codigo.upper() in _IDENTIFICACIONES_CUIT:
            return codigo, True
        if nombre and nombre.upper() in _IDENTIFICACIONES_CUIT:
            return nombre, True
        return codigo or nombre, False
    raise XubioNormalizacionError(f"{nombre_campo} tiene una estructura inválida.")


def _normalizar_cuit_cliente(
    cuit_raw: object,
    es_cuit_o_cuil: bool | None,
) -> str | None:
    if cuit_raw is None or (isinstance(cuit_raw, str) and not cuit_raw.strip()):
        return None
    if es_cuit_o_cuil is False:
        return None
    return normalizar_cuit_xubio(cuit_raw, permitir_vacio=True)


def normalizar_cliente(payload: Mapping[str, Any]) -> ClienteXubio:
    """Normaliza un registro de `GET /clienteBean/{id}`."""
    if not isinstance(payload, Mapping):
        raise XubioNormalizacionError("El cliente de Xubio debe ser un objeto JSON.")
    cliente_id = _entero_positivo_desde_claves(
        payload, ("cliente_id", "clienteId", "ID", "id"), "cliente_id"
    )
    nombre = _texto_opcional(payload.get("nombre"), "cliente.nombre")
    razon_social = _texto_opcional(payload.get("razonSocial"), "cliente.razonSocial")
    nombre_final = nombre or razon_social
    if not nombre_final:
        raise XubioNormalizacionError("El cliente de Xubio debe incluir nombre o razón social.")

    identificacion, es_cuit_o_cuil = _analizar_identificacion_tributaria(
        payload.get("identificacionTributaria"),
        "cliente.identificacionTributaria",
    )
    cuit = _normalizar_cuit_cliente(extraer_cuit_raw(payload), es_cuit_o_cuil)
    categoria_fiscal = _extraer_etiqueta_catalogo(
        payload.get("categoriaFiscal"),
        "cliente.categoriaFiscal",
        preferir="nombre",
    )
    email = _texto_opcional(payload.get("email"), "cliente.email")
    activo = _booleano_opcional(payload.get("activo"), "cliente.activo")
    return ClienteXubio(
        cliente_id=cliente_id,
        nombre=nombre_final,
        razon_social=razon_social,
        cuit=cuit,
        identificacion_tributaria=identificacion,
        categoria_fiscal=categoria_fiscal,
        email=email,
        activo=activo,
    )


def _normalizar_tipo_comprobante(valor: object) -> str:
    if isinstance(valor, bool):
        raise XubioNormalizacionError(
            "El tipo de comprobante de Xubio no es admitido.",
            codigo="TIPO_NO_ADMITIDO",
        )
    if isinstance(valor, int):
        codigo = valor
    elif isinstance(valor, str) and valor.strip().isdigit():
        codigo = int(valor.strip())
    else:
        raise XubioNormalizacionError(
            "El tipo de comprobante de Xubio no es admitido.",
            codigo="TIPO_NO_ADMITIDO",
        )
    tipo = TIPOS_COMPROBANTE_XUBIO.get(codigo)
    if tipo is None:
        raise XubioNormalizacionError(
            f"Tipo de comprobante de Xubio no admitido ({codigo}); sólo se aceptan 1, 2 o 3.",
            codigo="TIPO_NO_ADMITIDO",
        )
    return tipo


def _validar_moneda_ars(valor: object) -> str:
    if isinstance(valor, bool) or valor is None:
        raise XubioNormalizacionError(
            "La moneda del comprobante debe ser ARS (PESOS_ARGENTINOS).",
            codigo="MONEDA_NO_ADMITIDA",
        )
    if isinstance(valor, int):
        if valor == MONEDA_XUBIO_ARS_ID:
            return "ARS"
        raise XubioNormalizacionError(
            "Sólo se admiten comprobantes en ARS (PESOS_ARGENTINOS).",
            codigo="MONEDA_NO_ADMITIDA",
        )
    if isinstance(valor, str):
        limpio = valor.strip().upper()
        if limpio in MONEDAS_XUBIO_ARS_CODIGOS:
            return "ARS"
        raise XubioNormalizacionError(
            "Sólo se admiten comprobantes en ARS (PESOS_ARGENTINOS).",
            codigo="MONEDA_NO_ADMITIDA",
        )
    if isinstance(valor, Mapping):
        codigo_raw = valor.get("codigo")
        codigo = codigo_raw.strip().upper() if isinstance(codigo_raw, str) else ""
        moneda_id: int | None = None
        for clave in ("ID", "id", "monedaId"):
            if clave in valor and valor[clave] is not None:
                raw_id = valor[clave]
                if isinstance(raw_id, bool) or not isinstance(raw_id, int):
                    raise XubioNormalizacionError(
                        "La moneda del comprobante tiene un identificador inválido.",
                        codigo="MONEDA_NO_ADMITIDA",
                    )
                moneda_id = raw_id
                break

        tiene_codigo = bool(codigo)
        tiene_id = moneda_id is not None
        if not tiene_codigo and not tiene_id:
            raise XubioNormalizacionError(
                "La moneda del comprobante debe indicar PESOS_ARGENTINOS o ID -2.",
                codigo="MONEDA_NO_ADMITIDA",
            )
        if tiene_codigo and codigo not in MONEDAS_XUBIO_ARS_CODIGOS:
            raise XubioNormalizacionError(
                "Sólo se admiten comprobantes en ARS (PESOS_ARGENTINOS).",
                codigo="MONEDA_NO_ADMITIDA",
            )
        if tiene_id and moneda_id != MONEDA_XUBIO_ARS_ID:
            raise XubioNormalizacionError(
                "Sólo se admiten comprobantes en ARS (PESOS_ARGENTINOS).",
                codigo="MONEDA_NO_ADMITIDA",
            )
        return "ARS"

    raise XubioNormalizacionError(
        "La moneda del comprobante debe ser ARS (PESOS_ARGENTINOS).",
        codigo="MONEDA_NO_ADMITIDA",
    )


def _resolver_receptor(
    payload: Mapping[str, Any],
    cliente: ClienteXubio | Mapping[str, Any] | None,
) -> tuple[int | None, str | None, str | None, str | None]:
    raw_cliente = payload.get("cliente")
    if raw_cliente is not None and not isinstance(raw_cliente, Mapping):
        raise XubioNormalizacionError("El campo cliente del comprobante debe ser un objeto JSON.")

    cliente_id_payload = (
        _entero_positivo_opcional_desde_claves(
            raw_cliente, ("cliente_id", "clienteId", "ID", "id"), "comprobante.cliente.id"
        )
        if isinstance(raw_cliente, Mapping)
        else None
    )

    if cliente is not None:
        cliente_norm = (
            cliente if isinstance(cliente, ClienteXubio) else normalizar_cliente(cliente)
        )
        if cliente_id_payload is not None and cliente_norm.cliente_id != cliente_id_payload:
            raise XubioNormalizacionError(
                "El cliente consultado no coincide con el cliente del comprobante."
            )
        return (
            cliente_norm.cliente_id,
            cliente_norm.cuit,
            cliente_norm.nombre,
            cliente_norm.categoria_fiscal,
        )

    if not isinstance(raw_cliente, Mapping):
        return None, None, None, None

    nombre = _texto_opcional(raw_cliente.get("nombre"), "comprobante.cliente.nombre")
    if not nombre:
        nombre = _texto_opcional(
            raw_cliente.get("razonSocial"), "comprobante.cliente.razonSocial"
        )
    _, es_cuit_o_cuil = _analizar_identificacion_tributaria(
        raw_cliente.get("identificacionTributaria"),
        "comprobante.cliente.identificacionTributaria",
    )
    cuit = _normalizar_cuit_cliente(extraer_cuit_raw(raw_cliente), es_cuit_o_cuil)
    categoria_fiscal = _extraer_etiqueta_catalogo(
        raw_cliente.get("categoriaFiscal"),
        "comprobante.cliente.categoriaFiscal",
        preferir="nombre",
    )
    return cliente_id_payload, cuit, nombre, categoria_fiscal


def _resolver_pv_electronico(
    payload: Mapping[str, Any],
    punto_venta: PuntoVentaXubio | Mapping[str, Any] | None,
) -> bool | None:
    if isinstance(punto_venta, PuntoVentaXubio):
        return punto_venta.facturacion_electronica_xubio
    if isinstance(punto_venta, Mapping):
        return _booleano_opcional(
            punto_venta.get("factElectronicaConXB"), "puntoVenta.factElectronicaConXB"
        )
    raw_pv = payload.get("puntoVenta")
    if isinstance(raw_pv, Mapping) and "factElectronicaConXB" in raw_pv:
        return _booleano_opcional(
            raw_pv.get("factElectronicaConXB"), "comprobante.puntoVenta.factElectronicaConXB"
        )
    return None


def normalizar_comprobante_venta(
    payload: Mapping[str, Any],
    *,
    cliente: ClienteXubio | Mapping[str, Any] | None = None,
    punto_venta: PuntoVentaXubio | Mapping[str, Any] | None = None,
    empresa_xubio_id: str | None = None,
    cuit_emisor: str | None = None,
) -> CandidatoComprobanteXubio:
    """Normaliza `GET /comprobanteVentaBean/{id}` a un candidato inmutable sin persistencia."""
    if not isinstance(payload, Mapping):
        raise XubioNormalizacionError("El comprobante de Xubio debe ser un objeto JSON.")

    transaccion_id = _entero_positivo_desde_claves(
        payload, ("transaccionid", "transaccionId", "transaccion_id"), "transaccionid"
    )
    tipo = _normalizar_tipo_comprobante(payload.get("tipo"))
    numero_doc = parsear_numero_documento(payload.get("numeroDocumento"))
    fecha_emision = _parsear_fecha_iso(payload.get("fecha"), "fecha", obligatoria=True)
    if fecha_emision is None:
        raise XubioNormalizacionError("La fecha de emisión es obligatoria.")

    importe_raw = (
        payload["importetotal"] if "importetotal" in payload else payload.get("importeTotal")
    )
    importe = normalizar_importe_decimal(importe_raw)
    moneda_codigo = _validar_moneda_ars(payload.get("moneda"))

    cuit_emisor_norm = (
        normalizar_cuit_xubio(cuit_emisor, permitir_vacio=True)
        if cuit_emisor is not None
        else None
    )
    empresa_norm = _texto_opcional(empresa_xubio_id, "empresa_xubio_id")
    external_id = _texto_opcional(payload.get("externalId"), "externalId")

    cae_raw = payload["CAE"] if "CAE" in payload else payload.get("cae")
    cae = _texto_opcional(cae_raw, "CAE")
    cae_vto_raw = (
        payload.get("fechaVtoCae")
        or payload.get("caeVencimiento")
        or payload.get("fechaVencimientoCae")
    )
    cae_vencimiento = _parsear_fecha_iso(
        cae_vto_raw, "cae_vencimiento", obligatoria=False
    )

    cliente_id, cuit_receptor, nombre_receptor, categoria_fiscal = _resolver_receptor(
        payload, cliente
    )
    pv_electronico = _resolver_pv_electronico(payload, punto_venta)

    return CandidatoComprobanteXubio(
        transaccion_id=transaccion_id,
        tipo=tipo,
        letra=numero_doc.letra,
        punto_venta=numero_doc.punto_venta,
        numero=numero_doc.numero,
        fecha_emision=fecha_emision,
        importe=importe,
        moneda_codigo=moneda_codigo,
        empresa_xubio_id=empresa_norm,
        recurso_xubio=RECURSO_COMPROBANTE_VENTA,
        cuit_emisor=cuit_emisor_norm,
        external_id=external_id,
        cliente_id=cliente_id,
        cuit_receptor_xubio=cuit_receptor,
        nombre_receptor_xubio=nombre_receptor,
        categoria_fiscal_xubio=categoria_fiscal,
        cae=cae,
        cae_vencimiento=cae_vencimiento,
        punto_venta_electronico=pv_electronico,
    )
