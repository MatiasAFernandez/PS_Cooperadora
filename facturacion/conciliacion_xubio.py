"""Servicio de conciliación masiva de facturas de Xubio por API (con PDF) y por CSV (#256).

Reutiliza `XubioClienteLectura`, `normalizar_comprobante_venta`, `evaluar_candidato_xubio`,
`confirmar_vinculacion_xubio` (#251/#253), `registrar_comprobante` (#76/SPEC-018) y
`recalcular_estado_lote` (#255), manteniendo cero HTTP dentro de transacciones SQL abiertas
y aislamiento de fallos por comprobante.
"""

from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from comunes.templatetags.formato_ars import ars
from documentos.policy import ArchivoInvalido
from identidad.services import has_capability

from .comprobantes import puede_aceptar_al_registrar, registrar_comprobante
from .consentimiento import consentimiento_explicito
from .integraciones.xubio import (
    RECURSO_COMPROBANTE_VENTA,
    XubioError,
    XubioNoEncontradoError,
    XubioRespuestaInvalidaError,
)
from .integraciones.xubio_normalizacion import (
    TIPOS_COMPROBANTE_XUBIO,
    CandidatoComprobanteXubio,
    ClienteXubio,
    PuntoVentaXubio,
    XubioNormalizacionError,
    extraer_cuit_raw,
    normalizar_cliente,
    normalizar_comprobante_venta,
    normalizar_cuit_xubio,
    normalizar_importe_decimal,
    normalizar_punto_venta,
    parsear_numero_documento,
)
from .lotes_xubio import exigir_permiso_lotes_xubio, recalcular_estado_lote
from .models import (
    ComprobanteExterno,
    EstadoItemLoteXubio,
    EstadoSolicitudFacturacion,
    ItemLoteExportacionXubio,
    LoteExportacionXubio,
    SolicitudFacturacion,
    VinculoComprobanteXubio,
)
from .permissions import ObjetoNoVisibleError, filtrar_solicitudes_visibles
from .seguimiento import TERMINALES, diagnostico, motivo_valido, respaldo_actual
from .vinculacion_xubio import (
    ESTADO_LOCAL_COLISION_OTRA,
    ESTADO_LOCAL_NUEVO,
    ESTADO_LOCAL_YA_VINCULADO,
    DiagnosticoCandidatoXubio,
    EstadoLocalVinculacion,
    HallazgoVinculacionXubio,
    _cargar_estado_local,
    _comprobante_anulado,
    _etiqueta_moneda_cruda,
    _etiqueta_tipo_crudo,
    _exigir_xubio_habilitado,
    _extraer_id_entero_positivo,
    _resolver_cliente_y_config,
    confirmar_vinculacion_xubio,
    evaluar_candidato_xubio,
)
from .workflow import ConflictoConcurrenciaError

MAX_TANDA_CONCILIACION_API = 20
MAX_CONSULTA_LISTADO_API = 50
MAX_BYTES_CSV_XUBIO = 2 * 1024 * 1024  # 2 MB exactos
MAX_FILAS_CSV_XUBIO = 1000

COLUMNAS_OBLIGATORIAS_CSV_XUBIO: tuple[str, ...] = (
    "NUMERODOCUMENTO",
    "TIPOFACTURA",
    "FECHA",
    "IMPORTETOTAL",
    "MONEDA",
    "DESCRIPCION",
    "ORGANIZACIONNOMBRE",
)

MARCA_ENCONTRADA = "ENCONTRADA"
MARCA_AUSENTE = "AUSENTE"
MARCA_AMBIGUA = "AMBIGUA"

CLASIFICACION_LISTA = "LISTA"
CLASIFICACION_ADVERTENCIA = "ADVERTENCIA"
CLASIFICACION_YA_VINCULADA = "YA_VINCULADA"
CLASIFICACION_BLOQUEADA = "BLOQUEADA"
CLASIFICACION_SIN_COINCIDENCIA = "SIN_COINCIDENCIA"

ESTADO_RESULTADO_VINCULADA = "VINCULADA"
ESTADO_RESULTADO_YA_VINCULADA = "YA_VINCULADA"
ESTADO_RESULTADO_ERROR = "ERROR"

_CERO = Decimal("0.00")
_RE_MARCA_SOLICITUD = re.compile(r"\[COOP-SOL-([0-9]+)\]")
_RE_FECHA_DMY = re.compile(r"([0-9]{2})/([0-9]{2})/([0-9]{4})")
_RE_FECHA_ISO = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")
_RE_IMPORTE_ENTERO = re.compile(r"[0-9]+")
_RE_IMPORTE_PUNTO = re.compile(r"[0-9]+\.[0-9]{1,2}")
_RE_IMPORTE_COMA = re.compile(r"[0-9]+,[0-9]{1,2}")
_RE_IMPORTE_AR_MILES = re.compile(r"[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2}")
_RE_IMPORTE_US_MILES = re.compile(r"[0-9]{1,3}(?:,[0-9]{3})+\.[0-9]{1,2}")
_RE_TIPO_FACTURA_LETRA = re.compile(r"factura\s+([a-z])")
_RE_TIPO_ND_LETRA = re.compile(r"nota(?:\s+de)?\s+debito\s+([a-z])")
_RE_TIPO_NC_LETRA = re.compile(r"nota(?:\s+de)?\s+credito\s+([a-z])")

_MONEDAS_CSV_ARS = frozenset({"ARS", "PESOS ARGENTINOS", "PESOS_ARGENTINOS"})
_TIPOS_LOCALES_ADMITIDOS = frozenset({"FACTURA", "NOTA_CREDITO", "NOTA_DEBITO"})
_ETIQUETAS_TIPO = {
    "FACTURA": "Factura",
    "NOTA_CREDITO": "Nota de crédito",
    "NOTA_DEBITO": "Nota de débito",
}
_ESTADOS_SOLICITUD_ETIQUETAS: dict[str, str] = dict(EstadoSolicitudFacturacion.choices)


@dataclass(frozen=True)
class ResultadoMarcaSolicitud:
    """Resultado determinístico de extracción de la marca `[COOP-SOL-<id>]`."""

    estado: str
    solicitud_id: int | None
    ids_encontrados: tuple[int, ...] = ()

    @property
    def marca_texto(self) -> str:
        if self.solicitud_id is None:
            return ""
        return f"[COOP-SOL-{self.solicitud_id}]"


@dataclass(frozen=True)
class FilaFacturaCsvXubio:
    """Fila parseada de `Factura.csv` de Xubio con errores de formato aislados por fila."""

    numero_fila: int
    numero_documento_raw: str
    tipo_raw: str
    fecha_raw: str
    importe_raw: str
    moneda_raw: str
    descripcion: str
    organizacion_nombre: str
    marca: ResultadoMarcaSolicitud
    tipo: str | None = None
    letra: str = ""
    punto_venta: int | None = None
    numero: int | None = None
    fecha_emision: date | None = None
    importe: Decimal | None = None
    moneda_codigo: str | None = None
    errores: tuple[HallazgoVinculacionXubio, ...] = ()

    @property
    def numero_documento_normalizado(self) -> str:
        if self.letra and self.punto_venta is not None and self.numero is not None:
            return f"{self.letra}-{self.punto_venta:05d}-{self.numero:08d}"
        return self.numero_documento_raw or "—"


@dataclass(frozen=True)
class ItemPrevisualizacionConciliacion:
    """Elemento unificado de vista previa semáforo (API o CSV) sin persistencia."""

    indice: int
    clave_seleccion: str
    modo: str
    clasificacion: str
    origen_emparejamiento: str
    marca_texto: str
    transaccion_id: int | None
    numero_fila: int | None
    tipo: str
    tipo_mostrado: str
    numero_documento: str
    letra: str
    punto_venta: int | None
    numero: int | None
    fecha_emision: date | None
    fecha_raw: str
    importe: Decimal | None
    importe_raw: str
    moneda: str
    receptor_externo_nombre: str
    receptor_externo_cuit: str | None
    cae: str | None
    sin_cae_permitido: bool
    descripcion_origen: str
    solicitud_id: int | None
    solicitud_numero_visible: int | None
    solicitud_estado: str
    solicitud_estado_display: str
    solicitud_nombre_receptor: str
    solicitud_cuit_receptor: str
    solicitud_importe: Decimal | None
    revision_solicitud: str
    lote_id: int | None
    lote_codigo: str
    item_lote_estado: str
    puede_sincronizar_item_lote: bool
    estado_local: str
    diferencia_importe: Decimal
    requiere_confirmacion_diferencia: bool
    requiere_confirmacion_enlace_manual: bool
    comprobante_local_id: int | None
    comprobante_local_tiene_pdf: bool
    bloqueos: tuple[HallazgoVinculacionXubio, ...]
    advertencias: tuple[HallazgoVinculacionXubio, ...]
    payload_post: str
    preseleccionado: bool = False

    @property
    def seleccionable(self) -> bool:
        return self.clasificacion in {CLASIFICACION_LISTA, CLASIFICACION_ADVERTENCIA} or (
            self.clasificacion == CLASIFICACION_YA_VINCULADA and self.puede_sincronizar_item_lote
        )

    @property
    def es_bloqueada(self) -> bool:
        return self.clasificacion in {CLASIFICACION_BLOQUEADA, CLASIFICACION_SIN_COINCIDENCIA}

    @property
    def tiene_diferencia_importe(self) -> bool:
        return self.diferencia_importe != _CERO

    @property
    def codigos_bloqueo(self) -> frozenset[str]:
        return frozenset(h.codigo for h in self.bloqueos)

    @property
    def codigos_advertencia(self) -> frozenset[str]:
        return frozenset(h.codigo for h in self.advertencias)


@dataclass(frozen=True)
class ResultadoPrevisualizacionConciliacion:
    """Resumen estructurado de la vista previa semáforo (Listas / Advertencias / Ya / Bloq.)."""

    modo: str
    items: tuple[ItemPrevisualizacionConciliacion, ...]
    listas: tuple[ItemPrevisualizacionConciliacion, ...]
    con_advertencias: tuple[ItemPrevisualizacionConciliacion, ...]
    ya_vinculadas: tuple[ItemPrevisualizacionConciliacion, ...]
    bloqueadas: tuple[ItemPrevisualizacionConciliacion, ...]
    sin_coincidencia: tuple[ItemPrevisualizacionConciliacion, ...]
    lote_id: int | None = None
    lote_codigo: str = ""
    cuit_emisor: str = ""
    fecha_desde: date | None = None
    fecha_hasta: date | None = None
    nombre_archivo_csv: str = ""
    total_origen: int = 0
    omitidos_fuera_de_lote: int = 0
    truncado_listado: bool = False
    limite_tanda: int | None = None

    @property
    def cantidad_seleccionables(self) -> int:
        return sum(1 for it in self.items if it.seleccionable)

    @property
    def supera_tope_tanda(self) -> bool:
        return self.limite_tanda is not None and self.cantidad_seleccionables > self.limite_tanda


@dataclass(frozen=True)
class SeleccionConciliacionApi:
    """Selección confirmada por el operador para una fila de conciliación vía API."""

    solicitud_id: int
    transaccion_id: int
    revision: str
    confirmar_diferencia_importe: bool = False
    motivo_diferencia: str = ""
    confirmar_enlace_manual: bool = False


@dataclass(frozen=True)
class SeleccionConciliacionCsv:
    """Selección confirmada por el operador para una fila de `Factura.csv`."""

    solicitud_id: int
    tipo: str
    letra: str
    punto_venta: int
    numero: int
    fecha_emision: date
    importe: Decimal
    revision: str = ""
    confirmar_diferencia_importe: bool = False
    motivo_diferencia: str = ""
    numero_fila: int | None = None


@dataclass(frozen=True)
class ResultadoItemConciliacion:
    """Resultado aislado por comprobante procesado en una tanda de conciliación."""

    indice: int
    modo: str
    estado: str
    solicitud_id: int | None
    transaccion_id: int | None = None
    numero_fila: int | None = None
    comprobante_id: int | None = None
    comprobante_identificacion: str = ""
    importe: Decimal | None = None
    estado_pdf: str = ""
    documento_id: int | None = None
    enlazado_a_manual: bool = False
    lote_actualizado_id: int | None = None
    lote_codigo: str = ""
    lote_estado: str = ""
    revision_actual: str = ""
    codigo_error: str = ""
    mensaje: str = ""

    @property
    def requiere_reintento_pdf(self) -> bool:
        return (
            self.modo == "API"
            and self.estado_pdf == VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO
            and self.solicitud_id is not None
            and self.comprobante_id is not None
            and bool(self.revision_actual)
        )


@dataclass(frozen=True)
class ResumenLoteActualizado:
    """Estado final de un lote afectado tras la conciliación masiva."""

    lote_id: int
    codigo_visible: str
    estado: str
    estado_display: str


@dataclass(frozen=True)
class ResultadoEjecucionConciliacion:
    """Resumen final de una tanda ejecutada (API o CSV) con aislamiento por ítem."""

    modo: str
    resultados: tuple[ResultadoItemConciliacion, ...]
    total_procesados: int
    vinculados: int
    pdfs_descargados: int
    pdfs_pendientes_reintento: int
    pdfs_omitidos: int
    ya_vinculados: int
    errores: int
    lotes_actualizados: tuple[ResumenLoteActualizado, ...]


# ---------------------------------------------------------------------------
# Funciones puras (sin BD ni HTTP): extractor de marca y parser de Factura.csv
# ---------------------------------------------------------------------------


def extraer_marca_solicitud(*textos: object) -> ResultadoMarcaSolicitud:
    """Extrae `[COOP-SOL-<id>]` de uno o más textos; múltiples IDs distintos -> AMBIGUA."""
    ids_distintos: set[int] = set()
    for texto in textos:
        if not isinstance(texto, str) or not texto:
            continue
        for match in _RE_MARCA_SOLICITUD.finditer(texto):
            ids_distintos.add(int(match.group(1)))

    if not ids_distintos:
        return ResultadoMarcaSolicitud(estado=MARCA_AUSENTE, solicitud_id=None)
    if len(ids_distintos) > 1:
        return ResultadoMarcaSolicitud(
            estado=MARCA_AMBIGUA,
            solicitud_id=None,
            ids_encontrados=tuple(sorted(ids_distintos)),
        )
    unico = next(iter(ids_distintos))
    if unico < 1:
        return ResultadoMarcaSolicitud(estado=MARCA_AUSENTE, solicitud_id=None)
    return ResultadoMarcaSolicitud(
        estado=MARCA_ENCONTRADA,
        solicitud_id=unico,
        ids_encontrados=(unico,),
    )


def _sin_tildes(texto: str) -> str:
    descompuesto = unicodedata.normalize("NFKD", texto)
    return "".join(ch for ch in descompuesto if not unicodedata.combining(ch))


def _contiene_control(texto: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in texto)


def parsear_fecha_csv_xubio(valor: object) -> date:
    """Parsea estrictamente `dd/mm/yyyy` o ISO `YYYY-MM-DD` sin ambigüedades."""
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    if not isinstance(valor, str) or _contiene_control(valor):
        raise ValueError("Fecha inválida. Usá DD/MM/AAAA o AAAA-MM-DD.")
    texto = valor.strip()
    if not texto:
        raise ValueError("Falta la fecha del comprobante.")

    match_dmy = _RE_FECHA_DMY.fullmatch(texto)
    if match_dmy is not None:
        dia, mes, anio = int(match_dmy.group(1)), int(match_dmy.group(2)), int(match_dmy.group(3))
        if not (1900 <= anio <= 2100):
            raise ValueError("El año de la fecha está fuera del rango válido.")
        try:
            return date(anio, mes, dia)
        except ValueError as exc:
            raise ValueError("Fecha inexistente en el calendario.") from exc

    match_iso = _RE_FECHA_ISO.fullmatch(texto)
    if match_iso is not None:
        anio, mes, dia = int(match_iso.group(1)), int(match_iso.group(2)), int(match_iso.group(3))
        if not (1900 <= anio <= 2100):
            raise ValueError("El año de la fecha está fuera del rango válido.")
        try:
            return date(anio, mes, dia)
        except ValueError as exc:
            raise ValueError("Fecha inexistente en el calendario.") from exc

    raise ValueError("Formato de fecha no admitido. Usá DD/MM/AAAA o AAAA-MM-DD.")


def parsear_importe_csv_xubio(valor: object) -> Decimal:
    """Parsea importes exactos Decimal (sin float), aceptando `18500.00` o `18.500,00`."""
    if valor is None or isinstance(valor, bool | float):
        raise ValueError("El importe debe ser decimal exacto (sin flotantes).")
    if isinstance(valor, Decimal | int):
        try:
            return normalizar_importe_decimal(valor)
        except XubioNormalizacionError as exc:
            raise ValueError(exc.mensaje) from exc
    if not isinstance(valor, str) or _contiene_control(valor):
        raise ValueError("El importe tiene caracteres inválidos.")

    texto = valor.strip()
    if not texto:
        raise ValueError("Falta el importe total del comprobante.")

    canonico: str | None = None
    if _RE_IMPORTE_ENTERO.fullmatch(texto):
        canonico = texto
    elif _RE_IMPORTE_PUNTO.fullmatch(texto):
        canonico = texto
    elif _RE_IMPORTE_COMA.fullmatch(texto):
        canonico = texto.replace(",", ".")
    elif _RE_IMPORTE_AR_MILES.fullmatch(texto):
        canonico = texto.replace(".", "").replace(",", ".")
    elif _RE_IMPORTE_US_MILES.fullmatch(texto):
        canonico = texto.replace(",", "")

    if canonico is None:
        raise ValueError(
            "Formato de importe inválido o ambiguo. Usá formato 18500.00 o 18.500,00."
        )

    try:
        numero = Decimal(canonico)
        return normalizar_importe_decimal(numero)
    except (InvalidOperation, XubioNormalizacionError) as exc:
        raise ValueError("El importe debe estar entre $ 0,01 y $ 9.999.999.999,99.") from exc


def parsear_tipo_csv_xubio(valor: object) -> tuple[str, str | None]:
    """Normaliza `TIPOFACTURA` del CSV a `(tipo_local, letra_explicita_o_None)`."""
    if not isinstance(valor, str) or _contiene_control(valor):
        raise ValueError("Tipo de comprobante inválido.")
    limpio = " ".join(_sin_tildes(valor).lower().split())
    if not limpio:
        raise ValueError("Falta el tipo de comprobante.")

    if limpio in {"1", "factura"}:
        return "FACTURA", None
    match_f = _RE_TIPO_FACTURA_LETRA.fullmatch(limpio)
    if match_f is not None:
        return "FACTURA", match_f.group(1).upper()

    if limpio in {"2", "nota de debito", "nota debito", "nota_debito"}:
        return "NOTA_DEBITO", None
    match_nd = _RE_TIPO_ND_LETRA.fullmatch(limpio)
    if match_nd is not None:
        return "NOTA_DEBITO", match_nd.group(1).upper()

    if limpio in {"3", "nota de credito", "nota credito", "nota_credito"}:
        return "NOTA_CREDITO", None
    match_nc = _RE_TIPO_NC_LETRA.fullmatch(limpio)
    if match_nc is not None:
        return "NOTA_CREDITO", match_nc.group(1).upper()

    raise ValueError(
        f"Tipo de comprobante no admitido ({valor.strip()}); sólo se aceptan "
        "Factura, Nota de Débito o Nota de Crédito."
    )


def validar_moneda_csv_xubio(valor: object) -> str:
    """Valida moneda ARS (`Pesos Argentinos` / `ARS`) sin conversión automática."""
    if not isinstance(valor, str) or _contiene_control(valor):
        raise ValueError("La moneda debe ser ARS (Pesos Argentinos).")
    limpio = " ".join(_sin_tildes(valor).upper().split())
    if limpio in _MONEDAS_CSV_ARS:
        return "ARS"
    etiqueta = valor.strip() or "sin informar"
    raise ValueError(
        f"Sólo se admiten comprobantes en ARS (Pesos Argentinos); moneda informada: {etiqueta}."
    )


def validar_cuit_emisor_conciliacion(cuit_emisor: object) -> str:
    """Normaliza y valida el CUIT emisor (11 dígitos o XX-XXXXXXXX-X)."""
    try:
        return normalizar_cuit_xubio(cuit_emisor, permitir_vacio=False)
    except XubioNormalizacionError as exc:
        raise ValidationError(
            {"cuit_emisor": "Ingresá un CUIT / CUIL emisor válido de 11 dígitos."}
        ) from exc


def _leer_bytes_csv(archivo_csv: Any) -> bytes:
    if isinstance(archivo_csv, bytes | bytearray):
        raw = bytes(archivo_csv)
    elif hasattr(archivo_csv, "read"):
        if hasattr(archivo_csv, "seek"):
            try:
                archivo_csv.seek(0)
            except (OSError, ValueError):
                pass
        raw = archivo_csv.read(MAX_BYTES_CSV_XUBIO + 1)
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
    else:
        raise ValidationError({"archivo_csv": "Adjuntá un archivo Factura.csv válido."})

    if not raw:
        raise ValidationError({"archivo_csv": "El archivo CSV está vacío."})
    if len(raw) > MAX_BYTES_CSV_XUBIO:
        raise ValidationError(
            {"archivo_csv": "El archivo CSV supera el tamaño máximo permitido de 2 MB."}
        )
    if b"\x00" in raw:
        raise ValidationError({"archivo_csv": "El archivo CSV contiene bytes nulos inválidos."})
    return raw


def parsear_factura_csv_xubio(archivo_csv: Any) -> list[FilaFacturaCsvXubio]:
    """Parseo puro y defensivo de `Factura.csv` (UTF-8 / BOM, `;`, <= 2 MB, <= 1000 filas)."""
    raw = _leer_bytes_csv(archivo_csv)
    try:
        texto = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            {"archivo_csv": "El archivo CSV debe estar codificado en UTF-8 (o UTF-8 con BOM)."}
        ) from exc

    lector = csv.reader(io.StringIO(texto, newline=""), delimiter=";")
    try:
        encabezados_raw = next(lector)
    except StopIteration as exc:
        raise ValidationError({"archivo_csv": "El archivo CSV no contiene encabezados."}) from exc

    encabezados = [col.strip().upper() for col in encabezados_raw]
    indices: dict[str, int] = {}
    duplicadas: list[str] = []
    for pos, nombre in enumerate(encabezados):
        if nombre in COLUMNAS_OBLIGATORIAS_CSV_XUBIO:
            if nombre in indices:
                duplicadas.append(nombre)
            else:
                indices[nombre] = pos

    if duplicadas:
        raise ValidationError(
            {
                "archivo_csv": (
                    "El archivo CSV tiene columnas obligatorias duplicadas: "
                    f"{', '.join(sorted(set(duplicadas)))}."
                )
            }
        )

    faltantes = [col for col in COLUMNAS_OBLIGATORIAS_CSV_XUBIO if col not in indices]
    if faltantes:
        raise ValidationError(
            {
                "archivo_csv": (
                    "Faltan columnas obligatorias de Factura.csv (separador ';'): "
                    f"{', '.join(faltantes)}."
                )
            }
        )

    filas_parseadas: list[FilaFacturaCsvXubio] = []
    for numero_fila, fila in enumerate(lector, start=2):
        if not any(celda.strip() for celda in fila):
            continue
        if len(filas_parseadas) >= MAX_FILAS_CSV_XUBIO:
            raise ValidationError(
                {
                    "archivo_csv": (
                        f"El archivo CSV supera el máximo permitido de {MAX_FILAS_CSV_XUBIO} filas."
                    )
                }
            )

        def _celda(columna: str, fila_actual: list[str] = fila) -> str:
            idx = indices[columna]
            return fila_actual[idx].strip() if idx < len(fila_actual) else ""

        num_doc_raw = _celda("NUMERODOCUMENTO")
        tipo_raw = _celda("TIPOFACTURA")
        fecha_raw = _celda("FECHA")
        importe_raw = _celda("IMPORTETOTAL")
        moneda_raw = _celda("MONEDA")
        descripcion = _celda("DESCRIPCION")
        org_nombre = _celda("ORGANIZACIONNOMBRE")

        errores_fila: list[HallazgoVinculacionXubio] = []
        marca = extraer_marca_solicitud(descripcion)

        tipo_norm: str | None = None
        letra_tipo: str | None = None
        try:
            tipo_norm, letra_tipo = parsear_tipo_csv_xubio(tipo_raw)
        except ValueError as exc:
            errores_fila.append(HallazgoVinculacionXubio("TIPO_NO_ADMITIDO", str(exc)))

        letra = ""
        punto_venta: int | None = None
        numero: int | None = None
        try:
            num_doc = parsear_numero_documento(num_doc_raw)
            letra = num_doc.letra
            punto_venta = num_doc.punto_venta
            numero = num_doc.numero
            if letra_tipo is not None and letra_tipo != letra:
                errores_fila.append(
                    HallazgoVinculacionXubio(
                        "LETRA_INCONSISTENTE",
                        f"TIPOFACTURA indica letra {letra_tipo}, pero NUMERODOCUMENTO tiene "
                        f"letra {letra}.",
                    )
                )
        except XubioNormalizacionError as exc:
            errores_fila.append(HallazgoVinculacionXubio("NUMERO_DOCUMENTO_INVALIDO", exc.mensaje))

        fecha_norm: date | None = None
        try:
            fecha_norm = parsear_fecha_csv_xubio(fecha_raw)
        except ValueError as exc:
            errores_fila.append(HallazgoVinculacionXubio("FECHA_INVALIDA", str(exc)))

        importe_norm: Decimal | None = None
        try:
            importe_norm = parsear_importe_csv_xubio(importe_raw)
        except ValueError as exc:
            errores_fila.append(HallazgoVinculacionXubio("IMPORTE_INVALIDO", str(exc)))

        moneda_norm: str | None = None
        try:
            moneda_norm = validar_moneda_csv_xubio(moneda_raw)
        except ValueError as exc:
            errores_fila.append(HallazgoVinculacionXubio("MONEDA_NO_ADMITIDA", str(exc)))

        filas_parseadas.append(
            FilaFacturaCsvXubio(
                numero_fila=numero_fila,
                numero_documento_raw=num_doc_raw,
                tipo_raw=tipo_raw,
                fecha_raw=fecha_raw,
                importe_raw=importe_raw,
                moneda_raw=moneda_raw,
                descripcion=descripcion,
                organizacion_nombre=org_nombre,
                marca=marca,
                tipo=tipo_norm,
                letra=letra,
                punto_venta=punto_venta,
                numero=numero,
                fecha_emision=fecha_norm,
                importe=importe_norm,
                moneda_codigo=moneda_norm,
                errores=tuple(errores_fila),
            )
        )

    if not filas_parseadas:
        raise ValidationError(
            {"archivo_csv": "El archivo CSV contiene encabezados pero no tiene filas de datos."}
        )
    return filas_parseadas


# ---------------------------------------------------------------------------
# Helpers puros de clasificación semáforo (API y CSV)
# ---------------------------------------------------------------------------


def _estado_solicitud_display(solicitud: Any) -> str:
    if hasattr(solicitud, "get_estado_display"):
        return str(solicitud.get_estado_display())
    estado = str(getattr(solicitud, "estado", "") or "")
    return _ESTADOS_SOLICITUD_ETIQUETAS.get(estado, estado)


def _serializar_payload_api(
    *,
    clave: str,
    solicitud_id: int,
    transaccion_id: int,
    revision: str,
) -> str:
    return json.dumps(
        {
            "k": clave,
            "s": solicitud_id,
            "t": transaccion_id,
            "r": revision,
        },
        separators=(",", ":"),
    )


def _serializar_payload_csv(
    *,
    clave: str,
    numero_fila: int,
    solicitud_id: int,
    tipo: str,
    letra: str,
    punto_venta: int,
    numero: int,
    fecha_emision: date,
    importe: Decimal,
    revision: str,
) -> str:
    return json.dumps(
        {
            "k": clave,
            "f": numero_fila,
            "s": solicitud_id,
            "tp": tipo,
            "l": letra,
            "pv": punto_venta,
            "n": numero,
            "fe": fecha_emision.isoformat(),
            "im": format(importe, "f"),
            "r": revision,
        },
        separators=(",", ":"),
    )


def _hallazgo_estado_solicitud_masiva(estado: str) -> HallazgoVinculacionXubio | None:
    if estado == EstadoSolicitudFacturacion.PRESENTADA:
        return None
    if estado == EstadoSolicitudFacturacion.OBSERVADA:
        return HallazgoVinculacionXubio(
            codigo="SOLICITUD_OBSERVADA",
            mensaje=(
                "La solicitud cambió a estado Observada y no puede conciliarse masivamente. "
                "Revisala desde su detalle."
            ),
        )
    if estado == EstadoSolicitudFacturacion.ANULADA:
        return HallazgoVinculacionXubio(
            codigo="SOLICITUD_ANULADA",
            mensaje="La solicitud fue anulada y no admite conciliación.",
        )
    if estado == EstadoSolicitudFacturacion.CERRADA:
        return HallazgoVinculacionXubio(
            codigo="SOLICITUD_CERRADA",
            mensaje="La solicitud ya está cerrada y no admite nuevas vinculaciones.",
        )
    return HallazgoVinculacionXubio(
        codigo="SOLICITUD_NO_PRESENTADA",
        mensaje="Sólo pueden conciliarse masivamente solicitudes en estado Presentada.",
    )


def clasificar_candidato_api(
    *,
    indice: int,
    candidato: CandidatoComprobanteXubio | None,
    transaccion_id: int | None,
    descripcion_origen: str,
    marca: ResultadoMarcaSolicitud,
    origen_emparejamiento: str,
    solicitud: Any | None,
    diagnostico_candidato: DiagnosticoCandidatoXubio | None,
    item_lote: Any | None = None,
    errores_extra: Iterable[HallazgoVinculacionXubio] = (),
    advertencias_extra: Iterable[HallazgoVinculacionXubio] = (),
) -> ItemPrevisualizacionConciliacion:
    """Clasifica un candidato API en LISTA / ADVERTENCIA / YA_VINCULADA / BLOQUEADA / SIN_COINC."""
    clave = f"api_{indice}"
    bloqueos: list[HallazgoVinculacionXubio] = list(errores_extra)
    advertencias: list[HallazgoVinculacionXubio] = list(advertencias_extra)

    lote_id = getattr(item_lote, "lote_id", None) if item_lote is not None else None
    lote_obj = getattr(item_lote, "lote", None) if item_lote is not None else None
    lote_codigo = getattr(lote_obj, "codigo_visible", "") if lote_obj is not None else ""
    item_lote_estado = str(getattr(item_lote, "estado", "") or "")

    tipo = candidato.tipo if candidato is not None else ""
    tipo_mostrado = _ETIQUETAS_TIPO.get(tipo, tipo or "No admitido")
    numero_doc = candidato.numero_documento if candidato is not None else "—"
    letra = candidato.letra if candidato is not None else ""
    pv = candidato.punto_venta if candidato is not None else None
    num = candidato.numero if candidato is not None else None
    fecha_emision = candidato.fecha_emision if candidato is not None else None
    fecha_raw = fecha_emision.isoformat() if fecha_emision is not None else ""
    importe = candidato.importe if candidato is not None else None
    importe_raw = format(importe, "f") if importe is not None else ""
    moneda = candidato.moneda_codigo if candidato is not None else "—"
    receptor_nombre = (candidato.nombre_receptor_xubio or "—") if candidato is not None else "—"
    receptor_cuit = candidato.cuit_receptor_xubio if candidato is not None else None
    cae = candidato.cae if candidato is not None else None

    if marca.estado == MARCA_AMBIGUA:
        ids_txt = ", ".join(f"[COOP-SOL-{sid}]" for sid in marca.ids_encontrados)
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="MARCA_AMBIGUA",
                mensaje=(
                    f"El comprobante incluye múltiples marcas distintas ({ids_txt}). "
                    "No se puede emparejar automáticamente."
                ),
            )
        )

    if solicitud is None:
        if marca.estado != MARCA_AMBIGUA:
            if origen_emparejamiento == "MARCA" and marca.solicitud_id is not None:
                bloqueos.append(
                    HallazgoVinculacionXubio(
                        codigo="SOLICITUD_NO_VISIBLE",
                        mensaje=(
                            f"La solicitud #{marca.solicitud_id} no existe o no está visible para "
                            "tu cuenta."
                        ),
                    )
                )
            elif not bloqueos:
                bloqueos.append(
                    HallazgoVinculacionXubio(
                        codigo="SIN_MARCA_CONCILIACION",
                        mensaje=(
                            "El comprobante no incluye una marca [COOP-SOL-<id>] ni coincide por "
                            "externalId con una solicitud visible."
                        ),
                    )
                )

        clasificacion = (
            CLASIFICACION_BLOQUEADA
            if marca.estado == MARCA_AMBIGUA or any(
                b.codigo not in {"SIN_MARCA_CONCILIACION", "SOLICITUD_NO_VISIBLE"}
                for b in bloqueos
            )
            else CLASIFICACION_SIN_COINCIDENCIA
        )
        return ItemPrevisualizacionConciliacion(
            indice=indice,
            clave_seleccion=clave,
            modo="API",
            clasificacion=clasificacion,
            origen_emparejamiento=origen_emparejamiento,
            marca_texto=marca.marca_texto,
            transaccion_id=transaccion_id,
            numero_fila=None,
            tipo=tipo,
            tipo_mostrado=tipo_mostrado,
            numero_documento=numero_doc,
            letra=letra,
            punto_venta=pv,
            numero=num,
            fecha_emision=fecha_emision,
            fecha_raw=fecha_raw,
            importe=importe,
            importe_raw=importe_raw,
            moneda=moneda,
            receptor_externo_nombre=receptor_nombre,
            receptor_externo_cuit=receptor_cuit,
            cae=cae,
            sin_cae_permitido=False,
            descripcion_origen=descripcion_origen,
            solicitud_id=None,
            solicitud_numero_visible=None,
            solicitud_estado="",
            solicitud_estado_display="",
            solicitud_nombre_receptor="",
            solicitud_cuit_receptor="",
            solicitud_importe=None,
            revision_solicitud="",
            lote_id=lote_id,
            lote_codigo=lote_codigo,
            item_lote_estado=item_lote_estado,
            puede_sincronizar_item_lote=False,
            estado_local="",
            diferencia_importe=_CERO,
            requiere_confirmacion_diferencia=False,
            requiere_confirmacion_enlace_manual=False,
            comprobante_local_id=None,
            comprobante_local_tiene_pdf=False,
            bloqueos=tuple(bloqueos),
            advertencias=tuple(advertencias),
            payload_post="",
            preseleccionado=False,
        )

    estado_local = diagnostico_candidato.estado_local if diagnostico_candidato is not None else ""
    revision_sol = (
        diagnostico_candidato.revision_solicitud if diagnostico_candidato is not None else ""
    )
    diferencia = (
        diagnostico_candidato.diferencia_importe if diagnostico_candidato is not None else _CERO
    )
    req_dif = (
        diagnostico_candidato.requiere_confirmacion_diferencia
        if diagnostico_candidato is not None
        else False
    )
    req_manual = (
        diagnostico_candidato.requiere_confirmacion_enlace_manual
        if diagnostico_candidato is not None
        else False
    )
    sin_cae_ok = (
        diagnostico_candidato.sin_cae_permitido if diagnostico_candidato is not None else False
    )
    comp_local_id = (
        diagnostico_candidato.comprobante_local_id if diagnostico_candidato is not None else None
    )
    comp_local_pdf = (
        diagnostico_candidato.comprobante_local_tiene_pdf
        if diagnostico_candidato is not None
        else False
    )

    if item_lote_estado == EstadoItemLoteXubio.CANCELADO:
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="ITEM_LOTE_CANCELADO",
                mensaje="El ítem de esta solicitud figura cancelado en el lote seleccionado.",
            )
        )

    ya_vinculada_ok = (
        diagnostico_candidato is not None
        and estado_local == ESTADO_LOCAL_YA_VINCULADO
        and not bloqueos
        and all(
            b.codigo == "SOLICITUD_NO_ABIERTA" for b in diagnostico_candidato.bloqueos
        )
    )

    puede_sincronizar = False
    if ya_vinculada_ok:
        clasificacion = CLASIFICACION_YA_VINCULADA
        puede_sincronizar = item_lote_estado == EstadoItemLoteXubio.PENDIENTE and tipo == "FACTURA"
    else:
        if diagnostico_candidato is not None:
            bloqueos.extend(diagnostico_candidato.bloqueos)
            advertencias.extend(diagnostico_candidato.advertencias)
        if solicitud.estado == EstadoSolicitudFacturacion.OBSERVADA and not any(
            b.codigo == "SOLICITUD_OBSERVADA" for b in bloqueos
        ):
            hallazgo_obs = _hallazgo_estado_solicitud_masiva(solicitud.estado)
            if hallazgo_obs is not None:
                bloqueos.append(hallazgo_obs)

        if bloqueos:
            clasificacion = CLASIFICACION_BLOQUEADA
        elif advertencias:
            clasificacion = CLASIFICACION_ADVERTENCIA
        else:
            clasificacion = CLASIFICACION_LISTA

    payload_post = ""
    if (
        (clasificacion in {CLASIFICACION_LISTA, CLASIFICACION_ADVERTENCIA} or puede_sincronizar)
        and transaccion_id is not None
        and solicitud is not None
    ):
        payload_post = _serializar_payload_api(
            clave=clave,
            solicitud_id=int(solicitud.pk),
            transaccion_id=int(transaccion_id),
            revision=revision_sol,
        )

    return ItemPrevisualizacionConciliacion(
        indice=indice,
        clave_seleccion=clave,
        modo="API",
        clasificacion=clasificacion,
        origen_emparejamiento=origen_emparejamiento,
        marca_texto=marca.marca_texto,
        transaccion_id=transaccion_id,
        numero_fila=None,
        tipo=tipo,
        tipo_mostrado=tipo_mostrado,
        numero_documento=numero_doc,
        letra=letra,
        punto_venta=pv,
        numero=num,
        fecha_emision=fecha_emision,
        fecha_raw=fecha_raw,
        importe=importe,
        importe_raw=importe_raw,
        moneda=moneda,
        receptor_externo_nombre=receptor_nombre,
        receptor_externo_cuit=receptor_cuit,
        cae=cae,
        sin_cae_permitido=sin_cae_ok,
        descripcion_origen=descripcion_origen,
        solicitud_id=int(solicitud.pk),
        solicitud_numero_visible=int(getattr(solicitud, "numero_visible", solicitud.pk)),
        solicitud_estado=str(solicitud.estado),
        solicitud_estado_display=_estado_solicitud_display(solicitud),
        solicitud_nombre_receptor=str(solicitud.nombre_receptor or ""),
        solicitud_cuit_receptor=str(solicitud.cuit_receptor or ""),
        solicitud_importe=solicitud.importe_factura,
        revision_solicitud=revision_sol,
        lote_id=lote_id,
        lote_codigo=lote_codigo,
        item_lote_estado=item_lote_estado,
        puede_sincronizar_item_lote=puede_sincronizar,
        estado_local=estado_local,
        diferencia_importe=diferencia,
        requiere_confirmacion_diferencia=req_dif,
        requiere_confirmacion_enlace_manual=req_manual,
        comprobante_local_id=comp_local_id,
        comprobante_local_tiene_pdf=comp_local_pdf,
        bloqueos=tuple(bloqueos),
        advertencias=tuple(advertencias),
        payload_post=payload_post,
        preseleccionado=False,
    )


def clasificar_fila_csv(
    *,
    indice: int,
    fila: FilaFacturaCsvXubio,
    cuit_emisor: str,
    solicitud: Any | None,
    revision_solicitud: str = "",
    estado_local: EstadoLocalVinculacion | None = None,
    item_lote: Any | None = None,
    errores_extra: Iterable[HallazgoVinculacionXubio] = (),
    advertencias_extra: Iterable[HallazgoVinculacionXubio] = (),
) -> ItemPrevisualizacionConciliacion:
    """Clasifica una fila parseada de `Factura.csv` en el semáforo de conciliación."""
    clave = f"csv_{indice}"
    local = estado_local or EstadoLocalVinculacion()
    bloqueos: list[HallazgoVinculacionXubio] = [*fila.errores, *errores_extra]
    advertencias: list[HallazgoVinculacionXubio] = list(advertencias_extra)

    lote_id = getattr(item_lote, "lote_id", None) if item_lote is not None else None
    lote_obj = getattr(item_lote, "lote", None) if item_lote is not None else None
    lote_codigo = getattr(lote_obj, "codigo_visible", "") if lote_obj is not None else ""
    item_lote_estado = str(getattr(item_lote, "estado", "") or "")

    tipo = fila.tipo or ""
    tipo_mostrado = _ETIQUETAS_TIPO.get(tipo, fila.tipo_raw or "No admitido")
    moneda_mostrada = fila.moneda_codigo or fila.moneda_raw or "—"

    if fila.marca.estado == MARCA_AMBIGUA:
        origen_emp = "AMBIGUO"
        ids_txt = ", ".join(f"[COOP-SOL-{sid}]" for sid in fila.marca.ids_encontrados)
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="MARCA_AMBIGUA",
                mensaje=(
                    f"La descripción contiene múltiples marcas distintas ({ids_txt}). "
                    "No se puede emparejar automáticamente."
                ),
            )
        )
    elif fila.marca.estado == MARCA_ENCONTRADA:
        origen_emp = "MARCA"
    else:
        origen_emp = "NINGUNO"

    if solicitud is None:
        if fila.marca.estado == MARCA_ENCONTRADA and fila.marca.solicitud_id is not None:
            bloqueos.append(
                HallazgoVinculacionXubio(
                    codigo="SOLICITUD_NO_VISIBLE",
                    mensaje=(
                        f"La solicitud #{fila.marca.solicitud_id} no existe o no está visible "
                        "para tu cuenta."
                    ),
                )
            )
        elif fila.marca.estado == MARCA_AUSENTE:
            bloqueos.append(
                HallazgoVinculacionXubio(
                    codigo="SIN_MARCA_CONCILIACION",
                    mensaje="La columna DESCRIPCION no incluye una marca [COOP-SOL-<id>].",
                )
            )

        solo_sin_coincidencia = bool(bloqueos) and all(
            b.codigo in {"SIN_MARCA_CONCILIACION", "SOLICITUD_NO_VISIBLE"} for b in bloqueos
        )
        return ItemPrevisualizacionConciliacion(
            indice=indice,
            clave_seleccion=clave,
            modo="CSV",
            clasificacion=(
                CLASIFICACION_SIN_COINCIDENCIA if solo_sin_coincidencia else CLASIFICACION_BLOQUEADA
            ),
            origen_emparejamiento=origen_emp,
            marca_texto=fila.marca.marca_texto,
            transaccion_id=None,
            numero_fila=fila.numero_fila,
            tipo=tipo,
            tipo_mostrado=tipo_mostrado,
            numero_documento=fila.numero_documento_normalizado,
            letra=fila.letra,
            punto_venta=fila.punto_venta,
            numero=fila.numero,
            fecha_emision=fila.fecha_emision,
            fecha_raw=fila.fecha_raw,
            importe=fila.importe,
            importe_raw=fila.importe_raw,
            moneda=moneda_mostrada,
            receptor_externo_nombre=fila.organizacion_nombre or "—",
            receptor_externo_cuit=None,
            cae=None,
            sin_cae_permitido=False,
            descripcion_origen=fila.descripcion,
            solicitud_id=None,
            solicitud_numero_visible=None,
            solicitud_estado="",
            solicitud_estado_display="",
            solicitud_nombre_receptor="",
            solicitud_cuit_receptor="",
            solicitud_importe=None,
            revision_solicitud="",
            lote_id=lote_id,
            lote_codigo=lote_codigo,
            item_lote_estado=item_lote_estado,
            puede_sincronizar_item_lote=False,
            estado_local="",
            diferencia_importe=_CERO,
            requiere_confirmacion_diferencia=False,
            requiere_confirmacion_enlace_manual=False,
            comprobante_local_id=None,
            comprobante_local_tiene_pdf=False,
            bloqueos=tuple(bloqueos),
            advertencias=tuple(advertencias),
            payload_post="",
            preseleccionado=False,
        )

    if item_lote_estado == EstadoItemLoteXubio.CANCELADO:
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="ITEM_LOTE_CANCELADO",
                mensaje="El ítem de esta solicitud figura cancelado en el lote seleccionado.",
            )
        )

    estado_codigo = ESTADO_LOCAL_NUEVO
    comprobante_local_id: int | None = None
    comprobante_local_tiene_pdf = False
    ya_registrada_misma = False

    comp_ident = local.comprobante_misma_identidad
    if comp_ident is not None:
        if comp_ident.solicitud_id != solicitud.pk:
            estado_codigo = ESTADO_LOCAL_COLISION_OTRA
            bloqueos.append(
                HallazgoVinculacionXubio(
                    codigo="COMPROBANTE_YA_VINCULADO",
                    mensaje="Ya existe un comprobante con esa identidad fiscal en otra solicitud.",
                )
            )
        else:
            comprobante_local_id = comp_ident.pk
            comprobante_local_tiene_pdf = comp_ident.tiene_pdf
            if (
                not fila.errores
                and comp_ident.procedencia == "EXTERNO_XUBIO"
                and comp_ident.importe == fila.importe
                and comp_ident.fecha_emision == fila.fecha_emision
            ):
                estado_codigo = ESTADO_LOCAL_YA_VINCULADO
                ya_registrada_misma = True
            else:
                bloqueos.append(
                    HallazgoVinculacionXubio(
                        codigo="DISCREPANCIA_CON_REGISTRO_LOCAL",
                        mensaje=(
                            "Ya existe un comprobante con la misma numeración en esta solicitud "
                            "pero difiere en fecha, importe o procedencia."
                        ),
                    )
                )

    diferencia_importe = _CERO
    requiere_diferencia = False
    puede_sincronizar = False

    if ya_registrada_misma and not bloqueos:
        clasificacion = CLASIFICACION_YA_VINCULADA
        puede_sincronizar = (
            item_lote_estado == EstadoItemLoteXubio.PENDIENTE and tipo == "FACTURA"
        )
    else:
        hallazgo_estado = _hallazgo_estado_solicitud_masiva(solicitud.estado)
        if hallazgo_estado is not None:
            bloqueos.append(hallazgo_estado)

        if (
            tipo == "FACTURA"
            and comp_ident is None
            and local.factura_vigente_solicitud is not None
        ):
            bloqueos.append(
                HallazgoVinculacionXubio(
                    codigo="YA_TIENE_FACTURA",
                    mensaje=(
                        "Esta solicitud ya tiene otra factura vigente registrada. "
                        "No se puede registrar una segunda factura."
                    ),
                )
            )

        if tipo in {"NOTA_CREDITO", "NOTA_DEBITO"}:
            if local.factura_vigente_solicitud is None:
                bloqueos.append(
                    HallazgoVinculacionXubio(
                        codigo="FALTA_FACTURA_ORIGEN",
                        mensaje="Registrá primero la factura de esta solicitud antes de una nota.",
                    )
                )
            elif (cuit_emisor, fila.letra) != (
                local.factura_vigente_solicitud.cuit_emisor,
                local.factura_vigente_solicitud.letra,
            ):
                bloqueos.append(
                    HallazgoVinculacionXubio(
                        codigo="NOTA_INCOMPATIBLE_CON_FACTURA",
                        mensaje="La nota debe conservar el emisor y la letra de la factura.",
                    )
                )

        if (
            tipo == "FACTURA"
            and fila.importe is not None
            and solicitud.importe_factura is not None
        ):
            diferencia_importe = fila.importe - solicitud.importe_factura
            if diferencia_importe != _CERO:
                requiere_diferencia = True
                advertencias.append(
                    HallazgoVinculacionXubio(
                        codigo="DIFERENCIA_IMPORTE",
                        mensaje=(
                            f"El importe del CSV ({ars(fila.importe)}) difiere del importe "
                            f"solicitado ({ars(solicitud.importe_factura)}) en "
                            f"{ars(diferencia_importe)}."
                        ),
                    )
                )

        if bloqueos:
            clasificacion = CLASIFICACION_BLOQUEADA
        elif advertencias:
            clasificacion = CLASIFICACION_ADVERTENCIA
        else:
            clasificacion = CLASIFICACION_LISTA

    payload_post = ""
    if (
        (clasificacion in {CLASIFICACION_LISTA, CLASIFICACION_ADVERTENCIA} or puede_sincronizar)
        and tipo in _TIPOS_LOCALES_ADMITIDOS
        and fila.letra
        and fila.punto_venta is not None
        and fila.numero is not None
        and fila.fecha_emision is not None
        and fila.importe is not None
    ):
        payload_post = _serializar_payload_csv(
            clave=clave,
            numero_fila=fila.numero_fila,
            solicitud_id=int(solicitud.pk),
            tipo=tipo,
            letra=fila.letra,
            punto_venta=fila.punto_venta,
            numero=fila.numero,
            fecha_emision=fila.fecha_emision,
            importe=fila.importe,
            revision=revision_solicitud,
        )

    return ItemPrevisualizacionConciliacion(
        indice=indice,
        clave_seleccion=clave,
        modo="CSV",
        clasificacion=clasificacion,
        origen_emparejamiento=origen_emp,
        marca_texto=fila.marca.marca_texto,
        transaccion_id=None,
        numero_fila=fila.numero_fila,
        tipo=tipo,
        tipo_mostrado=tipo_mostrado,
        numero_documento=fila.numero_documento_normalizado,
        letra=fila.letra,
        punto_venta=fila.punto_venta,
        numero=fila.numero,
        fecha_emision=fila.fecha_emision,
        fecha_raw=fila.fecha_raw,
        importe=fila.importe,
        importe_raw=fila.importe_raw,
        moneda=moneda_mostrada,
        receptor_externo_nombre=fila.organizacion_nombre or "—",
        receptor_externo_cuit=None,
        cae=None,
        sin_cae_permitido=False,
        descripcion_origen=fila.descripcion,
        solicitud_id=int(solicitud.pk),
        solicitud_numero_visible=int(getattr(solicitud, "numero_visible", solicitud.pk)),
        solicitud_estado=str(solicitud.estado),
        solicitud_estado_display=_estado_solicitud_display(solicitud),
        solicitud_nombre_receptor=str(solicitud.nombre_receptor or ""),
        solicitud_cuit_receptor=str(solicitud.cuit_receptor or ""),
        solicitud_importe=solicitud.importe_factura,
        revision_solicitud=revision_solicitud,
        lote_id=lote_id,
        lote_codigo=lote_codigo,
        item_lote_estado=item_lote_estado,
        puede_sincronizar_item_lote=puede_sincronizar,
        estado_local=estado_codigo,
        diferencia_importe=diferencia_importe,
        requiere_confirmacion_diferencia=requiere_diferencia,
        requiere_confirmacion_enlace_manual=False,
        comprobante_local_id=comprobante_local_id,
        comprobante_local_tiene_pdf=comprobante_local_tiene_pdf,
        bloqueos=tuple(bloqueos),
        advertencias=tuple(advertencias),
        payload_post=payload_post,
        preseleccionado=False,
    )


def _construir_resultado_previsualizacion(
    *,
    modo: str,
    items: list[ItemPrevisualizacionConciliacion],
    lote: LoteExportacionXubio | None,
    cuit_emisor: str,
    fecha_desde: date | None = None,
    fecha_hasta: date | None = None,
    nombre_archivo_csv: str = "",
    total_origen: int = 0,
    omitidos_fuera_de_lote: int = 0,
    truncado_listado: bool = False,
    limite_tanda: int | None = None,
) -> ResultadoPrevisualizacionConciliacion:
    # Preselección segura: sólo LISTA y YA_VINCULADA sincronizable (respetando tope API).
    items_finales: list[ItemPrevisualizacionConciliacion] = []
    preseleccionados = 0
    for item in items:
        debe_marcar = item.clasificacion == CLASIFICACION_LISTA or (
            item.clasificacion == CLASIFICACION_YA_VINCULADA and item.puede_sincronizar_item_lote
        )
        if debe_marcar and (limite_tanda is None or preseleccionados < limite_tanda):
            items_finales.append(replace(item, preseleccionado=True))
            preseleccionados += 1
        else:
            items_finales.append(item)

    listas = tuple(it for it in items_finales if it.clasificacion == CLASIFICACION_LISTA)
    con_adv = tuple(it for it in items_finales if it.clasificacion == CLASIFICACION_ADVERTENCIA)
    ya_vinc = tuple(it for it in items_finales if it.clasificacion == CLASIFICACION_YA_VINCULADA)
    sin_coinc = tuple(
        it for it in items_finales if it.clasificacion == CLASIFICACION_SIN_COINCIDENCIA
    )
    bloqueadas = tuple(it for it in items_finales if it.es_bloqueada)

    return ResultadoPrevisualizacionConciliacion(
        modo=modo,
        items=tuple(items_finales),
        listas=listas,
        con_advertencias=con_adv,
        ya_vinculadas=ya_vinc,
        bloqueadas=bloqueadas,
        sin_coincidencia=sin_coinc,
        lote_id=lote.pk if lote is not None else None,
        lote_codigo=lote.codigo_visible if lote is not None else "",
        cuit_emisor=cuit_emisor,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
        nombre_archivo_csv=nombre_archivo_csv,
        total_origen=total_origen,
        omitidos_fuera_de_lote=omitidos_fuera_de_lote,
        truncado_listado=truncado_listado,
        limite_tanda=limite_tanda,
    )


# ---------------------------------------------------------------------------
# Helpers internos compartidos para BD y transporte Xubio
# ---------------------------------------------------------------------------


def _parsear_fecha_filtro_opcional(valor: object, *, campo: str) -> date | None:
    if valor is None:
        return None
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    if isinstance(valor, str):
        texto = valor.strip()
        if not texto:
            return None
        try:
            return date.fromisoformat(texto)
        except ValueError as exc:
            raise ValidationError({campo: "Ingresá una fecha válida (AAAA-MM-DD)."}) from exc
    raise ValidationError({campo: "Ingresá una fecha válida (AAAA-MM-DD)."})


def _resolver_lote_opcional(lote_id: object) -> LoteExportacionXubio | None:
    if lote_id is None or (isinstance(lote_id, str) and not lote_id.strip()):
        return None
    if isinstance(lote_id, LoteExportacionXubio):
        return lote_id
    if isinstance(lote_id, bool):
        raise ValidationError({"lote_id": "El identificador de lote no es válido."})
    if isinstance(lote_id, int):
        entero = lote_id
    elif isinstance(lote_id, str) and lote_id.strip().isascii() and lote_id.strip().isdigit():
        entero = int(lote_id.strip())
    else:
        raise ValidationError({"lote_id": "El identificador de lote no es válido."})
    if entero < 1:
        raise ValidationError({"lote_id": "El identificador de lote no es válido."})
    lote = LoteExportacionXubio.objects.filter(pk=entero).first()
    if lote is None:
        raise ValidationError({"lote_id": "El lote seleccionado no existe."})
    return lote


def _normalizar_detalle_para_preview(
    detalle_raw: Mapping[str, Any],
    *,
    cliente_norm: ClienteXubio | None,
    pv_match: PuntoVentaXubio | None,
    empresa_xubio_id: str | None,
    cuit_emisor: str | None,
) -> CandidatoComprobanteXubio:
    try:
        return normalizar_comprobante_venta(
            detalle_raw,
            cliente=cliente_norm,
            punto_venta=pv_match,
            empresa_xubio_id=empresa_xubio_id,
            cuit_emisor=cuit_emisor,
        )
    except XubioNormalizacionError as exc:
        if exc.codigo not in {"TIPO_NO_ADMITIDO", "MONEDA_NO_ADMITIDA"}:
            raise
        payload_preview = dict(detalle_raw)
        tipo_override: str | None = None
        moneda_override: str | None = None

        raw_tipo = detalle_raw.get("tipo")
        tipo_entero: int | None = None
        if not isinstance(raw_tipo, bool):
            if isinstance(raw_tipo, int):
                tipo_entero = raw_tipo
            elif isinstance(raw_tipo, str) and raw_tipo.strip().isdigit():
                tipo_entero = int(raw_tipo.strip())
        if tipo_entero not in TIPOS_COMPROBANTE_XUBIO:
            tipo_override = _etiqueta_tipo_crudo(raw_tipo)
            payload_preview["tipo"] = 1

        moneda_valida = True
        try:
            normalizar_comprobante_venta(
                {**payload_preview, "tipo": 1},
                cliente=cliente_norm,
                punto_venta=pv_match,
                empresa_xubio_id=empresa_xubio_id,
                cuit_emisor=cuit_emisor,
            )
        except XubioNormalizacionError as exc_moneda:
            if exc_moneda.codigo == "MONEDA_NO_ADMITIDA":
                moneda_valida = False
                moneda_override = _etiqueta_moneda_cruda(detalle_raw.get("moneda"))
                payload_preview["moneda"] = -2
            else:
                raise exc from exc_moneda

        try:
            base_preview = normalizar_comprobante_venta(
                payload_preview,
                cliente=cliente_norm,
                punto_venta=pv_match,
                empresa_xubio_id=empresa_xubio_id,
                cuit_emisor=cuit_emisor,
            )
        except XubioNormalizacionError as exc_preview:
            raise exc from exc_preview

        cambios: dict[str, Any] = {}
        if tipo_override is not None:
            cambios["tipo"] = tipo_override
        if not moneda_valida and moneda_override is not None:
            cambios["moneda_codigo"] = moneda_override
        return replace(base_preview, **cambios)


def _uuid_opcional(valor: str | None) -> uuid.UUID | None:
    if not valor or not isinstance(valor, str):
        return None
    limpio = valor.strip()
    if len(limpio) not in (32, 36):
        return None
    try:
        return uuid.UUID(limpio)
    except ValueError:
        return None


def _sincronizar_item_lote_conciliado(
    *,
    solicitud_id: int,
    comprobante: ComprobanteExterno,
    lote_id: int | None = None,
) -> ResumenLoteActualizado | None:
    """Actualiza en transacción breve el ítem PENDIENTE a CONCILIADO y recalcula el lote."""
    if comprobante.tipo != ComprobanteExterno.Tipo.FACTURA:
        return None

    with transaction.atomic():
        filtro = ItemLoteExportacionXubio.objects.filter(
            solicitud_id=solicitud_id,
            estado=EstadoItemLoteXubio.PENDIENTE,
        )
        if lote_id is not None:
            filtro = filtro.filter(lote_id=lote_id)
        lote_ids = list(
            filtro.order_by("lote_id").values_list("lote_id", flat=True).distinct()
        )
        if not lote_ids:
            return None

        resumen: ResumenLoteActualizado | None = None
        for lid in lote_ids:
            # Mismo orden de locks que cancelar_lote_xubio: Lote -> Items por pk.
            lote = LoteExportacionXubio.objects.select_for_update().filter(pk=lid).first()
            if lote is None:
                continue
            items = list(lote.items.select_for_update().order_by("pk"))
            actualizo = False
            for it in items:
                if it.solicitud_id == solicitud_id and it.estado == EstadoItemLoteXubio.PENDIENTE:
                    it.estado = EstadoItemLoteXubio.CONCILIADO
                    it.comprobante = comprobante
                    it.detalle_error = ""
                    it.save(update_fields=["estado", "comprobante", "detalle_error"])
                    actualizo = True
            if actualizo:
                nuevo_estado = recalcular_estado_lote(items)
                if lote.estado != nuevo_estado:
                    lote.estado = nuevo_estado
                    lote.save(update_fields=["estado"])
                resumen = ResumenLoteActualizado(
                    lote_id=lote.pk,
                    codigo_visible=lote.codigo_visible,
                    estado=lote.estado,
                    estado_display=lote.get_estado_display(),
                )
        return resumen


def _cargar_estado_local_csv(
    *,
    solicitud: SolicitudFacturacion,
    cuit_emisor: str,
    fila: FilaFacturaCsvXubio,
) -> EstadoLocalVinculacion:
    from .seguimiento import prefetch_actualizaciones_respaldo
    from .vinculacion_xubio import _a_ref_comprobante

    factura = (
        ComprobanteExterno.objects.filter(solicitud_id=solicitud.pk, tipo="FACTURA")
        .select_related("documento", "vinculo_xubio")
        .prefetch_related(prefetch_actualizaciones_respaldo())
        .first()
    )
    misma_identidad = None
    if (
        fila.tipo in _TIPOS_LOCALES_ADMITIDOS
        and fila.letra
        and fila.punto_venta is not None
        and fila.numero is not None
    ):
        misma_identidad = (
            ComprobanteExterno.objects.filter(
                cuit_emisor=cuit_emisor,
                tipo=fila.tipo,
                letra=fila.letra,
                punto_venta=fila.punto_venta,
                numero=fila.numero,
            )
            .select_related("documento", "vinculo_xubio")
            .prefetch_related(prefetch_actualizaciones_respaldo())
            .first()
        )
    return EstadoLocalVinculacion(
        factura_vigente_solicitud=_a_ref_comprobante(factura),
        comprobante_misma_identidad=_a_ref_comprobante(misma_identidad),
        vinculo_misma_clave=None,
    )


def _mensaje_error_excepcion(exc: Exception) -> tuple[str, str]:
    codigo = getattr(exc, "codigo", "") or type(exc).__name__
    if isinstance(exc, ValidationError):
        if hasattr(exc, "message_dict"):
            partes = [
                str(msg) for lista in exc.message_dict.values() for msg in lista
            ]
            return codigo, " ".join(partes) or str(exc)
        return codigo, " ".join(str(m) for m in exc.messages) or str(exc)
    if isinstance(exc, XubioError):
        return exc.codigo, exc.mensaje
    return codigo, str(exc)


# ---------------------------------------------------------------------------
# Modo API: previsualización y ejecución por tandas acotadas (máx. 20)
# ---------------------------------------------------------------------------


def previsualizar_conciliacion_api(
    actor: Any,
    *,
    fecha_desde: date | str | None = None,
    fecha_hasta: date | str | None = None,
    lote_id: int | str | None = None,
    cliente: Any | None = None,
) -> ResultadoPrevisualizacionConciliacion:
    """Consulta Xubio fuera de transacciones SQL y clasifica candidatos en semáforo."""
    exigir_permiso_lotes_xubio(actor)
    _exigir_xubio_habilitado()
    desde = _parsear_fecha_filtro_opcional(fecha_desde, campo="fecha_desde")
    hasta = _parsear_fecha_filtro_opcional(fecha_hasta, campo="fecha_hasta")
    if desde is not None and hasta is not None and desde > hasta:
        raise ValidationError(
            {"fecha_hasta": "La fecha hasta no puede ser anterior a la fecha desde."}
        )
    lote = _resolver_lote_opcional(lote_id)
    cliente_activo, config = _resolver_cliente_y_config(cliente, exigir_emisor=True)

    # --- Fase 1: únicamente llamadas HTTP a Xubio (fuera de toda transacción SQL) ---
    try:
        crudos = cliente_activo.listar_comprobantes_venta(
            fecha_desde=desde,
            fecha_hasta=hasta,
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    truncado = len(crudos) > MAX_CONSULTA_LISTADO_API
    listado_acotado = crudos[:MAX_CONSULTA_LISTADO_API]

    clientes_cache: dict[int, ClienteXubio] = {}
    puntos_venta_cache: list[PuntoVentaXubio] | None = None
    registros_externos: list[dict[str, Any]] = []

    for crudo in listado_acotado:
        tx_id = _extraer_id_entero_positivo(
            crudo, ("transaccionid", "transaccionId", "transaccion_id")
        )
        if tx_id is None:
            continue

        try:
            detalle_raw = cliente_activo.obtener_comprobante_venta(tx_id)
        except (XubioNoEncontradoError, XubioRespuestaInvalidaError) as exc:
            registros_externos.append(
                {
                    "transaccion_id": tx_id,
                    "candidato": None,
                    "anulado": False,
                    "marca": extraer_marca_solicitud(
                        crudo.get("descripcion"), crudo.get("observaciones")
                    ),
                    "descripcion": str(
                        crudo.get("descripcion") or crudo.get("observaciones") or ""
                    ).strip(),
                    "error": HallazgoVinculacionXubio(exc.codigo, exc.mensaje),
                }
            )
            continue

        anulado = _comprobante_anulado(detalle_raw)
        marca = extraer_marca_solicitud(
            detalle_raw.get("descripcion"),
            detalle_raw.get("observaciones"),
            crudo.get("descripcion"),
            crudo.get("observaciones"),
        )
        descripcion_texto = str(
            detalle_raw.get("descripcion")
            or detalle_raw.get("observaciones")
            or crudo.get("descripcion")
            or crudo.get("observaciones")
            or ""
        ).strip()

        cliente_norm: ClienteXubio | None = None
        raw_cliente = detalle_raw.get("cliente")
        if isinstance(raw_cliente, Mapping):
            cuit_actual = extraer_cuit_raw(raw_cliente)
            tiene_cuit = isinstance(cuit_actual, str) and bool(cuit_actual.strip())
            if not tiene_cuit:
                cli_id = _extraer_id_entero_positivo(
                    raw_cliente, ("cliente_id", "clienteId", "ID", "id")
                )
                if cli_id is not None:
                    if cli_id not in clientes_cache:
                        clientes_cache[cli_id] = normalizar_cliente(
                            cliente_activo.obtener_cliente(cli_id)
                        )
                    cliente_norm = clientes_cache[cli_id]

        pv_match: PuntoVentaXubio | None = None
        raw_pv = detalle_raw.get("puntoVenta")
        tiene_flag_pv = isinstance(raw_pv, Mapping) and "factElectronicaConXB" in raw_pv
        if not tiene_flag_pv:
            if puntos_venta_cache is None:
                puntos_venta_cache = [
                    normalizar_punto_venta(pv) for pv in cliente_activo.listar_puntos_venta()
                ]
            if isinstance(raw_pv, Mapping):
                pv_id = _extraer_id_entero_positivo(raw_pv, ("puntoVentaId", "ID", "id"))
                if pv_id is not None:
                    pv_match = next(
                        (pv for pv in puntos_venta_cache if pv.punto_venta_id == pv_id),
                        None,
                    )
            if pv_match is None and isinstance(detalle_raw.get("numeroDocumento"), str):
                partes = detalle_raw["numeroDocumento"].strip().split("-")
                if len(partes) == 3 and partes[1].isdigit():
                    num_pv = int(partes[1])
                    pv_match = next(
                        (pv for pv in puntos_venta_cache if pv.numero_punto_venta == num_pv),
                        None,
                    )

        try:
            candidato = _normalizar_detalle_para_preview(
                detalle_raw,
                cliente_norm=cliente_norm,
                pv_match=pv_match,
                empresa_xubio_id=config.empresa_id,
                cuit_emisor=config.cuit_emisor,
            )
            error_norm = None
        except XubioNormalizacionError as exc:
            candidato = None
            error_norm = HallazgoVinculacionXubio(exc.codigo, exc.mensaje)

        registros_externos.append(
            {
                "transaccion_id": tx_id,
                "candidato": candidato,
                "anulado": anulado,
                "marca": marca,
                "descripcion": descripcion_texto,
                "error": error_norm,
            }
        )

    # --- Fase 2: lecturas locales en BD + clasificación pura (cero HTTP) ---
    lote_items_por_sol: dict[int, ItemLoteExportacionXubio] = {}
    if lote is not None:
        for it in lote.items.select_related("lote"):
            lote_items_por_sol[it.solicitud_id] = it

    ids_buscados: set[int] = set()
    uuids_buscados: set[uuid.UUID] = set()
    for reg in registros_externos:
        marca_reg: ResultadoMarcaSolicitud = reg["marca"]
        cand_reg: CandidatoComprobanteXubio | None = reg["candidato"]
        if marca_reg.estado == MARCA_ENCONTRADA and marca_reg.solicitud_id is not None:
            ids_buscados.add(marca_reg.solicitud_id)
        elif marca_reg.estado == MARCA_AUSENTE and cand_reg is not None:
            ext_uuid = _uuid_opcional(cand_reg.external_id)
            if ext_uuid is not None:
                uuids_buscados.add(ext_uuid)

    solicitudes_por_pk: dict[int, SolicitudFacturacion] = {}
    solicitudes_por_uuid: dict[uuid.UUID, SolicitudFacturacion] = {}
    if ids_buscados:
        for sol in filtrar_solicitudes_visibles(actor).filter(pk__in=ids_buscados):
            solicitudes_por_pk[sol.pk] = sol
    if uuids_buscados:
        for sol in filtrar_solicitudes_visibles(actor).filter(
            clave_idempotencia__in=uuids_buscados
        ):
            solicitudes_por_uuid[sol.clave_idempotencia] = sol
            solicitudes_por_pk[sol.pk] = sol

    # Items de lote pendientes para cualquier solicitud emparejada cuando no se filtró lote
    items_pendientes_por_sol: dict[int, ItemLoteExportacionXubio] = {}
    if lote is None and solicitudes_por_pk:
        for it in ItemLoteExportacionXubio.objects.select_related("lote").filter(
            solicitud_id__in=solicitudes_por_pk.keys(),
            estado=EstadoItemLoteXubio.PENDIENTE,
        ):
            items_pendientes_por_sol[it.solicitud_id] = it

    # Detección de múltiples facturas nuevas en la misma tanda para la misma solicitud
    conteo_facturas_por_sol: dict[int, int] = {}
    resueltos: list[tuple[dict[str, Any], SolicitudFacturacion | None, str]] = []
    omitidos_fuera_lote = 0

    for reg in registros_externos:
        marca_reg = reg["marca"]
        cand_reg = reg["candidato"]
        sol_obj: SolicitudFacturacion | None = None
        origen_emp = "NINGUNO"
        sol_id_objetivo: int | None = None

        if marca_reg.estado == MARCA_AMBIGUA:
            origen_emp = "AMBIGUO"
            if lote is not None and not any(
                sid in lote_items_por_sol for sid in marca_reg.ids_encontrados
            ):
                omitidos_fuera_lote += 1
                continue
        elif marca_reg.estado == MARCA_ENCONTRADA and marca_reg.solicitud_id is not None:
            origen_emp = "MARCA"
            sol_id_objetivo = marca_reg.solicitud_id
            sol_obj = solicitudes_por_pk.get(sol_id_objetivo)
        elif cand_reg is not None:
            ext_uuid = _uuid_opcional(cand_reg.external_id)
            if ext_uuid is not None and ext_uuid in solicitudes_por_uuid:
                origen_emp = "EXTERNAL_ID"
                sol_obj = solicitudes_por_uuid[ext_uuid]
                sol_id_objetivo = sol_obj.pk

        if lote is not None:
            if sol_id_objetivo is not None and sol_id_objetivo not in lote_items_por_sol:
                omitidos_fuera_lote += 1
                continue
            if origen_emp == "NINGUNO":
                omitidos_fuera_lote += 1
                continue

        resueltos.append((reg, sol_obj, origen_emp))
        if sol_obj is not None and cand_reg is not None and cand_reg.tipo == "FACTURA":
            conteo_facturas_por_sol[sol_obj.pk] = conteo_facturas_por_sol.get(sol_obj.pk, 0) + 1

    revisiones_cache: dict[int, str] = {}
    items_prev: list[ItemPrevisualizacionConciliacion] = []

    for idx, (reg, sol_obj, origen_emp) in enumerate(resueltos):
        cand_reg = reg["candidato"]
        errores_extra: list[HallazgoVinculacionXubio] = []
        advertencias_extra: list[HallazgoVinculacionXubio] = []
        if reg["error"] is not None:
            errores_extra.append(reg["error"])

        diag_cand: DiagnosticoCandidatoXubio | None = None
        item_lote_obj: ItemLoteExportacionXubio | None = None

        if sol_obj is not None:
            item_lote_obj = (
                lote_items_por_sol.get(sol_obj.pk)
                if lote is not None
                else items_pendientes_por_sol.get(sol_obj.pk)
            )
            if cand_reg is not None:
                if sol_obj.pk not in revisiones_cache:
                    revisiones_cache[sol_obj.pk] = diagnostico(sol_obj)["revision"]
                estado_loc = _cargar_estado_local(
                    solicitud=sol_obj,
                    candidato=cand_reg,
                    empresa_xubio_id=config.empresa_id or "",
                )
                diag_cand = evaluar_candidato_xubio(
                    solicitud=sol_obj,
                    candidato=cand_reg,
                    revision_solicitud=revisiones_cache[sol_obj.pk],
                    cuit_emisor_esperado=config.cuit_emisor or "",
                    empresa_xubio_id=config.empresa_id or "",
                    permitir_sin_cae=config.permitir_sin_cae,
                    estado_local=estado_loc,
                    anulado=reg["anulado"],
                )
                if (
                    cand_reg.tipo == "FACTURA"
                    and conteo_facturas_por_sol.get(sol_obj.pk, 0) > 1
                    and diag_cand.estado_local != ESTADO_LOCAL_YA_VINCULADO
                ):
                    advertencias_extra.append(
                        HallazgoVinculacionXubio(
                            codigo="DUPLICADO_EN_TANDA",
                            mensaje=(
                                "Hay más de una factura en esta consulta para la misma solicitud. "
                                "Seleccioná únicamente el comprobante correcto."
                            ),
                        )
                    )

        items_prev.append(
            clasificar_candidato_api(
                indice=idx,
                candidato=cand_reg,
                transaccion_id=reg["transaccion_id"],
                descripcion_origen=reg["descripcion"],
                marca=reg["marca"],
                origen_emparejamiento=origen_emp,
                solicitud=sol_obj,
                diagnostico_candidato=diag_cand,
                item_lote=item_lote_obj,
                errores_extra=errores_extra,
                advertencias_extra=advertencias_extra,
            )
        )

    return _construir_resultado_previsualizacion(
        modo="API",
        items=items_prev,
        lote=lote,
        cuit_emisor=config.cuit_emisor or "",
        fecha_desde=desde,
        fecha_hasta=hasta,
        total_origen=len(crudos),
        omitidos_fuera_de_lote=omitidos_fuera_lote,
        truncado_listado=truncado,
        limite_tanda=MAX_TANDA_CONCILIACION_API,
    )


def _normalizar_seleccion_api(raw: Any) -> SeleccionConciliacionApi:
    if isinstance(raw, SeleccionConciliacionApi):
        datos: Mapping[str, Any] = {
            "solicitud_id": raw.solicitud_id,
            "transaccion_id": raw.transaccion_id,
            "revision": raw.revision,
            "confirmar_diferencia_importe": raw.confirmar_diferencia_importe,
            "motivo_diferencia": raw.motivo_diferencia,
            "confirmar_enlace_manual": raw.confirmar_enlace_manual,
        }
    elif isinstance(raw, Mapping):
        datos = raw
    else:
        raise ValidationError("Selección de conciliación API inválida.")

    def _entero(clave: str) -> int:
        val = datos.get(clave)
        if isinstance(val, bool):
            raise ValidationError(f"{clave} inválido.")
        if isinstance(val, int) and val >= 1:
            return val
        if isinstance(val, str) and val.strip().isascii() and val.strip().isdigit():
            ent = int(val.strip())
            if ent >= 1:
                return ent
        raise ValidationError(f"{clave} debe ser un entero positivo.")

    revision = str(datos.get("revision") or datos.get("revision_esperada") or "").strip()
    return SeleccionConciliacionApi(
        solicitud_id=_entero("solicitud_id"),
        transaccion_id=_entero("transaccion_id"),
        revision=revision,
        confirmar_diferencia_importe=consentimiento_explicito(
            datos.get("confirmar_diferencia_importe")
        ),
        motivo_diferencia=str(datos.get("motivo_diferencia") or ""),
        confirmar_enlace_manual=consentimiento_explicito(datos.get("confirmar_enlace_manual")),
    )


def ejecutar_conciliacion_api(
    actor: Any,
    *,
    selecciones: Iterable[SeleccionConciliacionApi | Mapping[str, Any]],
    recuperar_pdf: bool = True,
    guardar_sin_pdf_si_falla: bool = True,
    aceptar_respaldo: bool = False,
    lote_id: int | str | None = None,
    cliente: Any | None = None,
) -> ResultadoEjecucionConciliacion:
    """Concilia hasta 20 comprobantes por API invocando #253 con aislamiento de fallos."""
    exigir_permiso_lotes_xubio(actor)
    _exigir_xubio_habilitado()

    quiere_pdf = consentimiento_explicito(recuperar_pdf)
    fallback_sin_pdf = consentimiento_explicito(guardar_sin_pdf_si_falla)
    aceptar = consentimiento_explicito(aceptar_respaldo)

    if quiere_pdf and not has_capability(actor, "documentos.incorporar"):
        raise PermissionDenied("No tenés permiso para incorporar archivos.")
    if aceptar and not puede_aceptar_al_registrar(actor):
        raise PermissionDenied(
            "No tenés permiso para aceptar el documento de respaldo al conciliar."
        )
    if aceptar and not quiere_pdf:
        raise ValidationError(
            {"aceptar_respaldo": "Sólo podés dar conformidad documental si recuperás el PDF."}
        )

    lista_raw = list(selecciones or ())
    if not lista_raw:
        raise ValidationError("Seleccioná al menos un comprobante para conciliar.")
    if len(lista_raw) > MAX_TANDA_CONCILIACION_API:
        raise ValidationError(
            f"Podés conciliar hasta {MAX_TANDA_CONCILIACION_API} comprobantes por tanda "
            "desde la API de Xubio. Reducí la selección y luego continuá con los restantes."
        )

    lote = _resolver_lote_opcional(lote_id)
    cliente_activo, config = _resolver_cliente_y_config(cliente, exigir_emisor=True)

    lote_items_por_sol: dict[int, ItemLoteExportacionXubio] = {}
    if lote is not None:
        for it in lote.items.all():
            lote_items_por_sol[it.solicitud_id] = it

    resultados: list[ResultadoItemConciliacion] = []
    lotes_act_map: dict[int, ResumenLoteActualizado] = {}
    vinculados = 0
    pdfs_descargados = 0
    pdfs_pendientes = 0
    pdfs_omitidos = 0
    ya_vinculados = 0
    errores = 0

    for idx, raw_sel in enumerate(lista_raw):
        try:
            sel = _normalizar_seleccion_api(raw_sel)
        except ValidationError as exc:
            cod, msg = _mensaje_error_excepcion(exc)
            errores += 1
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="API",
                    estado=ESTADO_RESULTADO_ERROR,
                    solicitud_id=None,
                    codigo_error=cod,
                    mensaje=msg,
                )
            )
            continue

        solicitud = filtrar_solicitudes_visibles(actor).filter(pk=sel.solicitud_id).first()
        if solicitud is None:
            errores += 1
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="API",
                    estado=ESTADO_RESULTADO_ERROR,
                    solicitud_id=sel.solicitud_id,
                    transaccion_id=sel.transaccion_id,
                    codigo_error="SOLICITUD_NO_VISIBLE",
                    mensaje="La solicitud no existe o no está visible para tu cuenta.",
                )
            )
            continue

        if lote is not None:
            it_lote = lote_items_por_sol.get(solicitud.pk)
            if it_lote is None or it_lote.estado == EstadoItemLoteXubio.CANCELADO:
                errores += 1
                resultados.append(
                    ResultadoItemConciliacion(
                        indice=idx,
                        modo="API",
                        estado=ESTADO_RESULTADO_ERROR,
                        solicitud_id=solicitud.pk,
                        transaccion_id=sel.transaccion_id,
                        codigo_error="ITEM_LOTE_NO_ACTIVO",
                        mensaje=(
                            f"La solicitud #{solicitud.pk} no tiene un ítem activo en "
                            f"{lote.codigo_visible}."
                        ),
                    )
                )
                continue

        # Caso idempotente: ya vinculada a la misma solicitud -> sincronizar ítem de lote
        vinculo_existente = (
            VinculoComprobanteXubio.objects.select_related("comprobante")
            .filter(
                empresa_xubio_id=config.empresa_id or "",
                recurso_xubio=RECURSO_COMPROBANTE_VENTA,
                transaccion_id=sel.transaccion_id,
                vigente=True,
                comprobante__solicitud_id=solicitud.pk,
            )
            .first()
        )
        if vinculo_existente is not None:
            res_lote = _sincronizar_item_lote_conciliado(
                solicitud_id=solicitud.pk,
                comprobante=vinculo_existente.comprobante,
                lote_id=lote.pk if lote is not None else None,
            )
            if res_lote is not None:
                lotes_act_map[res_lote.lote_id] = res_lote
            ya_vinculados += 1
            doc_actual = respaldo_actual(vinculo_existente.comprobante, refrescar=True)
            rev_actual = diagnostico(solicitud)["revision"]
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="API",
                    estado=ESTADO_RESULTADO_YA_VINCULADA,
                    solicitud_id=solicitud.pk,
                    transaccion_id=sel.transaccion_id,
                    comprobante_id=vinculo_existente.comprobante_id,
                    comprobante_identificacion=vinculo_existente.comprobante.identificacion,
                    importe=vinculo_existente.comprobante.importe,
                    estado_pdf=vinculo_existente.estado_pdf,
                    documento_id=doc_actual.pk if doc_actual is not None else None,
                    lote_actualizado_id=res_lote.lote_id if res_lote is not None else None,
                    lote_codigo=res_lote.codigo_visible if res_lote is not None else "",
                    lote_estado=res_lote.estado if res_lote is not None else "",
                    revision_actual=rev_actual,
                    mensaje=(
                        "Ya vinculada a esta solicitud; estado de lote sincronizado."
                        if res_lote is not None
                        else "Ya vinculada a esta solicitud."
                    ),
                )
            )
            continue

        # Bloqueo explícito de cambios concurrentes (OBSERVADA, ANULADA, CERRADA)
        hallazgo_estado = _hallazgo_estado_solicitud_masiva(solicitud.estado)
        if hallazgo_estado is not None:
            errores += 1
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="API",
                    estado=ESTADO_RESULTADO_ERROR,
                    solicitud_id=solicitud.pk,
                    transaccion_id=sel.transaccion_id,
                    codigo_error=hallazgo_estado.codigo,
                    mensaje=hallazgo_estado.mensaje,
                )
            )
            continue

        try:
            res_vinc = confirmar_vinculacion_xubio(
                actor=actor,
                numero_publico=solicitud.pk,
                transaccion_id=sel.transaccion_id,
                revision_esperada=sel.revision,
                confirmar_diferencia_importe=sel.confirmar_diferencia_importe,
                motivo_diferencia=sel.motivo_diferencia,
                confirmar_enlace_manual=sel.confirmar_enlace_manual,
                recuperar_pdf=quiere_pdf,
                guardar_sin_pdf_si_falla=fallback_sin_pdf,
                aceptar_respaldo=aceptar,
                cliente=cliente_activo,
            )
        except PermissionDenied:
            solicitud.refresh_from_db(fields=["estado"])
            if solicitud.estado in TERMINALES:
                hallazgo_term = _hallazgo_estado_solicitud_masiva(solicitud.estado)
                errores += 1
                resultados.append(
                    ResultadoItemConciliacion(
                        indice=idx,
                        modo="API",
                        estado=ESTADO_RESULTADO_ERROR,
                        solicitud_id=solicitud.pk,
                        transaccion_id=sel.transaccion_id,
                        codigo_error=(
                            hallazgo_term.codigo if hallazgo_term else "SOLICITUD_TERMINAL"
                        ),
                        mensaje=(
                            hallazgo_term.mensaje
                            if hallazgo_term
                            else "La solicitud pasó a estado terminal."
                        ),
                    )
                )
                continue
            raise
        except (
            ConflictoConcurrenciaError,
            ValidationError,
            ArchivoInvalido,
            XubioError,
            ObjetoNoVisibleError,
        ) as exc:
            cod, msg = _mensaje_error_excepcion(exc)
            errores += 1
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="API",
                    estado=ESTADO_RESULTADO_ERROR,
                    solicitud_id=solicitud.pk,
                    transaccion_id=sel.transaccion_id,
                    codigo_error=cod,
                    mensaje=msg,
                )
            )
            continue

        res_lote = _sincronizar_item_lote_conciliado(
            solicitud_id=solicitud.pk,
            comprobante=res_vinc.comprobante,
            lote_id=lote.pk if lote is not None else None,
        )
        if res_lote is not None:
            lotes_act_map[res_lote.lote_id] = res_lote

        vinculados += 1
        if res_vinc.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO:
            pdfs_descargados += 1
        elif res_vinc.estado_pdf == VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO:
            pdfs_pendientes += 1
        else:
            pdfs_omitidos += 1

        solicitud.refresh_from_db()
        rev_actual = diagnostico(solicitud)["revision"]
        mensaje_ok = res_vinc.aviso_pdf or (
            "Comprobante manual enlazado con Xubio."
            if res_vinc.enlazado_a_manual
            else "Comprobante vinculado desde Xubio."
        )
        resultados.append(
            ResultadoItemConciliacion(
                indice=idx,
                modo="API",
                estado=ESTADO_RESULTADO_VINCULADA,
                solicitud_id=solicitud.pk,
                transaccion_id=sel.transaccion_id,
                comprobante_id=res_vinc.comprobante.pk,
                comprobante_identificacion=res_vinc.comprobante.identificacion,
                importe=res_vinc.comprobante.importe,
                estado_pdf=res_vinc.estado_pdf,
                documento_id=res_vinc.documento.pk if res_vinc.documento is not None else None,
                enlazado_a_manual=res_vinc.enlazado_a_manual,
                lote_actualizado_id=res_lote.lote_id if res_lote is not None else None,
                lote_codigo=res_lote.codigo_visible if res_lote is not None else "",
                lote_estado=res_lote.estado if res_lote is not None else "",
                revision_actual=rev_actual,
                mensaje=mensaje_ok,
            )
        )

    return ResultadoEjecucionConciliacion(
        modo="API",
        resultados=tuple(resultados),
        total_procesados=len(resultados),
        vinculados=vinculados,
        pdfs_descargados=pdfs_descargados,
        pdfs_pendientes_reintento=pdfs_pendientes,
        pdfs_omitidos=pdfs_omitidos,
        ya_vinculados=ya_vinculados,
        errores=errores,
        lotes_actualizados=tuple(lotes_act_map.values()),
    )


# ---------------------------------------------------------------------------
# Modo CSV: Factura.csv sin PDF (disponible siempre, incluso XUBIO_ENABLED=False)
# ---------------------------------------------------------------------------


def previsualizar_conciliacion_csv(
    actor: Any,
    *,
    archivo_csv: Any,
    cuit_emisor: str,
    lote_id: int | str | None = None,
) -> ResultadoPrevisualizacionConciliacion:
    """Parsea `Factura.csv`, empareja por `[COOP-SOL-<id>]` y devuelve vista previa semáforo."""
    exigir_permiso_lotes_xubio(actor)
    cuit_emisor_norm = validar_cuit_emisor_conciliacion(cuit_emisor)
    lote = _resolver_lote_opcional(lote_id)
    filas = parsear_factura_csv_xubio(archivo_csv)
    nombre_archivo = str(getattr(archivo_csv, "name", "") or "Factura.csv")

    lote_items_por_sol: dict[int, ItemLoteExportacionXubio] = {}
    if lote is not None:
        for it in lote.items.select_related("lote"):
            lote_items_por_sol[it.solicitud_id] = it

    ids_buscados = {
        f.marca.solicitud_id
        for f in filas
        if f.marca.estado == MARCA_ENCONTRADA and f.marca.solicitud_id is not None
    }
    solicitudes_por_pk: dict[int, SolicitudFacturacion] = {}
    if ids_buscados:
        for sol in filtrar_solicitudes_visibles(actor).filter(pk__in=ids_buscados):
            solicitudes_por_pk[sol.pk] = sol

    items_pendientes_por_sol: dict[int, ItemLoteExportacionXubio] = {}
    if lote is None and solicitudes_por_pk:
        for it in ItemLoteExportacionXubio.objects.select_related("lote").filter(
            solicitud_id__in=solicitudes_por_pk.keys(),
            estado=EstadoItemLoteXubio.PENDIENTE,
        ):
            items_pendientes_por_sol[it.solicitud_id] = it

    filas_en_alcance: list[tuple[FilaFacturaCsvXubio, SolicitudFacturacion | None]] = []
    omitidos_fuera_lote = 0
    identidades_vistas: dict[tuple[str, str, int, int], int] = {}
    conteo_facturas_por_sol: dict[int, int] = {}

    for fila in filas:
        sol_id_obj = fila.marca.solicitud_id if fila.marca.estado == MARCA_ENCONTRADA else None
        if lote is not None and sol_id_obj is not None and sol_id_obj not in lote_items_por_sol:
            omitidos_fuera_lote += 1
            continue
        sol_obj = solicitudes_por_pk.get(sol_id_obj) if sol_id_obj is not None else None
        filas_en_alcance.append((fila, sol_obj))
        if sol_obj is not None and fila.tipo == "FACTURA":
            conteo_facturas_por_sol[sol_obj.pk] = conteo_facturas_por_sol.get(sol_obj.pk, 0) + 1

    revisiones_cache: dict[int, str] = {}
    items_prev: list[ItemPrevisualizacionConciliacion] = []

    for idx, (fila, sol_obj) in enumerate(filas_en_alcance):
        errores_extra: list[HallazgoVinculacionXubio] = []
        advertencias_extra: list[HallazgoVinculacionXubio] = []

        if (
            fila.tipo in _TIPOS_LOCALES_ADMITIDOS
            and fila.letra
            and fila.punto_venta is not None
            and fila.numero is not None
        ):
            clave_fiscal = (fila.tipo, fila.letra, fila.punto_venta, fila.numero)
            fila_previa = identidades_vistas.get(clave_fiscal)
            if fila_previa is not None:
                errores_extra.append(
                    HallazgoVinculacionXubio(
                        codigo="DUPLICADO_EN_CSV",
                        mensaje=(
                            f"El mismo comprobante ya aparece en la fila {fila_previa} "
                            "de este archivo CSV."
                        ),
                    )
                )
            else:
                identidades_vistas[clave_fiscal] = fila.numero_fila

        estado_loc: EstadoLocalVinculacion | None = None
        revision_sol = ""
        item_lote_obj: ItemLoteExportacionXubio | None = None

        if sol_obj is not None:
            item_lote_obj = (
                lote_items_por_sol.get(sol_obj.pk)
                if lote is not None
                else items_pendientes_por_sol.get(sol_obj.pk)
            )
            if sol_obj.pk not in revisiones_cache:
                revisiones_cache[sol_obj.pk] = diagnostico(sol_obj)["revision"]
            revision_sol = revisiones_cache[sol_obj.pk]
            estado_loc = _cargar_estado_local_csv(
                solicitud=sol_obj,
                cuit_emisor=cuit_emisor_norm,
                fila=fila,
            )
            if (
                fila.tipo == "FACTURA"
                and conteo_facturas_por_sol.get(sol_obj.pk, 0) > 1
            ):
                advertencias_extra.append(
                    HallazgoVinculacionXubio(
                        codigo="DUPLICADO_EN_TANDA",
                        mensaje=(
                            "Hay más de una fila de factura para la misma solicitud en este CSV. "
                            "Seleccioná únicamente el comprobante correcto."
                        ),
                    )
                )

        items_prev.append(
            clasificar_fila_csv(
                indice=idx,
                fila=fila,
                cuit_emisor=cuit_emisor_norm,
                solicitud=sol_obj,
                revision_solicitud=revision_sol,
                estado_local=estado_loc,
                item_lote=item_lote_obj,
                errores_extra=errores_extra,
                advertencias_extra=advertencias_extra,
            )
        )

    return _construir_resultado_previsualizacion(
        modo="CSV",
        items=items_prev,
        lote=lote,
        cuit_emisor=cuit_emisor_norm,
        nombre_archivo_csv=nombre_archivo,
        total_origen=len(filas),
        omitidos_fuera_de_lote=omitidos_fuera_lote,
        truncado_listado=False,
        limite_tanda=None,
    )


def _normalizar_seleccion_csv(raw: Any) -> SeleccionConciliacionCsv:
    if isinstance(raw, SeleccionConciliacionCsv):
        datos: Mapping[str, Any] = {
            "solicitud_id": raw.solicitud_id,
            "tipo": raw.tipo,
            "letra": raw.letra,
            "punto_venta": raw.punto_venta,
            "numero": raw.numero,
            "fecha_emision": raw.fecha_emision,
            "importe": raw.importe,
            "revision": raw.revision,
            "confirmar_diferencia_importe": raw.confirmar_diferencia_importe,
            "motivo_diferencia": raw.motivo_diferencia,
            "numero_fila": raw.numero_fila,
        }
    elif isinstance(raw, Mapping):
        datos = raw
    else:
        raise ValidationError("Selección de fila CSV inválida.")

    def _entero_rango(clave: str, minimo: int, maximo: int) -> int:
        val = datos.get(clave)
        if isinstance(val, bool):
            raise ValidationError(f"{clave} inválido.")
        if isinstance(val, int):
            ent = val
        elif isinstance(val, str) and val.strip().isascii() and val.strip().isdigit():
            ent = int(val.strip())
        else:
            raise ValidationError(f"{clave} debe ser un número entero.")
        if not (minimo <= ent <= maximo):
            raise ValidationError(f"{clave} debe estar entre {minimo} y {maximo}.")
        return ent

    solicitud_id = _entero_rango("solicitud_id", 1, 10**12)
    tipo = str(datos.get("tipo") or "").strip().upper()
    if tipo not in _TIPOS_LOCALES_ADMITIDOS:
        raise ValidationError(
            "El tipo de comprobante debe ser FACTURA, NOTA_CREDITO o NOTA_DEBITO."
        )

    letra = str(datos.get("letra") or "").strip().upper()
    if len(letra) != 1 or not ("A" <= letra <= "Z"):
        raise ValidationError("La letra del comprobante debe estar entre A y Z.")

    punto_venta = _entero_rango("punto_venta", 1, 99999)
    numero = _entero_rango("numero", 1, 99999999)

    try:
        fecha_emision = parsear_fecha_csv_xubio(datos.get("fecha_emision"))
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    try:
        importe = parsear_importe_csv_xubio(datos.get("importe"))
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    numero_fila_raw = datos.get("numero_fila")
    numero_fila: int | None = None
    if numero_fila_raw is not None and str(numero_fila_raw).strip():
        numero_fila = _entero_rango("numero_fila", 1, 10**6)

    return SeleccionConciliacionCsv(
        solicitud_id=solicitud_id,
        tipo=tipo,
        letra=letra,
        punto_venta=punto_venta,
        numero=numero,
        fecha_emision=fecha_emision,
        importe=importe,
        revision=str(datos.get("revision") or datos.get("revision_esperada") or "").strip(),
        confirmar_diferencia_importe=consentimiento_explicito(
            datos.get("confirmar_diferencia_importe")
        ),
        motivo_diferencia=str(datos.get("motivo_diferencia") or ""),
        numero_fila=numero_fila,
    )


def ejecutar_conciliacion_csv(
    actor: Any,
    *,
    filas_seleccionadas: Iterable[SeleccionConciliacionCsv | Mapping[str, Any]],
    cuit_emisor: str,
    lote_id: int | str | None = None,
) -> ResultadoEjecucionConciliacion:
    """Registra referencias sin PDF (EXTERNO_XUBIO) vía registrar_comprobante y actualiza lote."""
    exigir_permiso_lotes_xubio(actor)
    cuit_emisor_norm = validar_cuit_emisor_conciliacion(cuit_emisor)
    lote = _resolver_lote_opcional(lote_id)

    lista_raw = list(filas_seleccionadas or ())
    if not lista_raw:
        raise ValidationError("Seleccioná al menos una fila del CSV para conciliar.")
    if len(lista_raw) > MAX_FILAS_CSV_XUBIO:
        raise ValidationError(
            f"Se superó el tope máximo de {MAX_FILAS_CSV_XUBIO} filas por ejecución CSV."
        )

    lote_items_por_sol: dict[int, ItemLoteExportacionXubio] = {}
    if lote is not None:
        for it in lote.items.all():
            lote_items_por_sol[it.solicitud_id] = it

    resultados: list[ResultadoItemConciliacion] = []
    lotes_act_map: dict[int, ResumenLoteActualizado] = {}
    vinculados = 0
    ya_vinculados = 0
    errores = 0

    for idx, raw_sel in enumerate(lista_raw):
        try:
            sel = _normalizar_seleccion_csv(raw_sel)
        except ValidationError as exc:
            cod, msg = _mensaje_error_excepcion(exc)
            errores += 1
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="CSV",
                    estado=ESTADO_RESULTADO_ERROR,
                    solicitud_id=None,
                    codigo_error=cod,
                    mensaje=msg,
                )
            )
            continue

        solicitud = filtrar_solicitudes_visibles(actor).filter(pk=sel.solicitud_id).first()
        if solicitud is None:
            errores += 1
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="CSV",
                    estado=ESTADO_RESULTADO_ERROR,
                    solicitud_id=sel.solicitud_id,
                    numero_fila=sel.numero_fila,
                    codigo_error="SOLICITUD_NO_VISIBLE",
                    mensaje="La solicitud no existe o no está visible para tu cuenta.",
                )
            )
            continue

        if lote is not None:
            it_lote = lote_items_por_sol.get(solicitud.pk)
            if it_lote is None or it_lote.estado == EstadoItemLoteXubio.CANCELADO:
                errores += 1
                resultados.append(
                    ResultadoItemConciliacion(
                        indice=idx,
                        modo="CSV",
                        estado=ESTADO_RESULTADO_ERROR,
                        solicitud_id=solicitud.pk,
                        numero_fila=sel.numero_fila,
                        codigo_error="ITEM_LOTE_NO_ACTIVO",
                        mensaje=(
                            f"La solicitud #{solicitud.pk} no tiene un ítem activo en "
                            f"{lote.codigo_visible}."
                        ),
                    )
                )
                continue

        # Detección de duplicado o idempotencia sobre la misma solicitud
        existente = ComprobanteExterno.objects.filter(
            cuit_emisor=cuit_emisor_norm,
            tipo=sel.tipo,
            letra=sel.letra,
            punto_venta=sel.punto_venta,
            numero=sel.numero,
        ).first()
        if existente is not None:
            if existente.solicitud_id != solicitud.pk:
                errores += 1
                resultados.append(
                    ResultadoItemConciliacion(
                        indice=idx,
                        modo="CSV",
                        estado=ESTADO_RESULTADO_ERROR,
                        solicitud_id=solicitud.pk,
                        numero_fila=sel.numero_fila,
                        codigo_error="COMPROBANTE_YA_VINCULADO",
                        mensaje=(
                            "Ya existe un comprobante con esa identidad fiscal en otra solicitud."
                        ),
                    )
                )
                continue
            if (
                existente.procedencia == "EXTERNO_XUBIO"
                and existente.importe == sel.importe
                and existente.fecha_emision == sel.fecha_emision
            ):
                res_lote = _sincronizar_item_lote_conciliado(
                    solicitud_id=solicitud.pk,
                    comprobante=existente,
                    lote_id=lote.pk if lote is not None else None,
                )
                if res_lote is not None:
                    lotes_act_map[res_lote.lote_id] = res_lote
                ya_vinculados += 1
                resultados.append(
                    ResultadoItemConciliacion(
                        indice=idx,
                        modo="CSV",
                        estado=ESTADO_RESULTADO_YA_VINCULADA,
                        solicitud_id=solicitud.pk,
                        numero_fila=sel.numero_fila,
                        comprobante_id=existente.pk,
                        comprobante_identificacion=existente.identificacion,
                        importe=existente.importe,
                        estado_pdf="SIN_PDF" if existente.documento_id is None else "DESCARGADO",
                        lote_actualizado_id=res_lote.lote_id if res_lote is not None else None,
                        lote_codigo=res_lote.codigo_visible if res_lote is not None else "",
                        lote_estado=res_lote.estado if res_lote is not None else "",
                        mensaje=(
                            "Ya registrada en esta solicitud; estado de lote sincronizado."
                            if res_lote is not None
                            else "Ya registrada en esta solicitud."
                        ),
                    )
                )
                continue

            errores += 1
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="CSV",
                    estado=ESTADO_RESULTADO_ERROR,
                    solicitud_id=solicitud.pk,
                    numero_fila=sel.numero_fila,
                    codigo_error="DISCREPANCIA_CON_REGISTRO_LOCAL",
                    mensaje=(
                        "Ya existe un comprobante con la misma numeración en esta solicitud "
                        "con distintos datos o procedencia."
                    ),
                )
            )
            continue

        # Control de cambio concurrente de estado (OBSERVADA / ANULADA / CERRADA)
        hallazgo_estado = _hallazgo_estado_solicitud_masiva(solicitud.estado)
        if hallazgo_estado is not None:
            errores += 1
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="CSV",
                    estado=ESTADO_RESULTADO_ERROR,
                    solicitud_id=solicitud.pk,
                    numero_fila=sel.numero_fila,
                    codigo_error=hallazgo_estado.codigo,
                    mensaje=hallazgo_estado.mensaje,
                )
            )
            continue

        if sel.revision and diagnostico(solicitud)["revision"] != sel.revision:
            errores += 1
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="CSV",
                    estado=ESTADO_RESULTADO_ERROR,
                    solicitud_id=solicitud.pk,
                    numero_fila=sel.numero_fila,
                    codigo_error="REVISION_OBSOLETA",
                    mensaje=(
                        "La solicitud cambió desde la vista previa. Volvé a cargar el CSV para "
                        "revisarla."
                    ),
                )
            )
            continue

        # Control de diferencia de importe en FACTURA (requiere confirmación + motivo)
        if (
            sel.tipo == "FACTURA"
            and solicitud.importe_factura is not None
            and sel.importe != solicitud.importe_factura
        ):
            if not sel.confirmar_diferencia_importe:
                errores += 1
                resultados.append(
                    ResultadoItemConciliacion(
                        indice=idx,
                        modo="CSV",
                        estado=ESTADO_RESULTADO_ERROR,
                        solicitud_id=solicitud.pk,
                        numero_fila=sel.numero_fila,
                        codigo_error="DIFERENCIA_IMPORTE_SIN_CONFIRMAR",
                        mensaje=(
                            "Confirmá explícitamente la diferencia de importe e indicá un motivo "
                            "para registrar este comprobante."
                        ),
                    )
                )
                continue
            try:
                motivo_valido(sel.motivo_diferencia, obligatorio=True)
            except ValidationError:
                errores += 1
                resultados.append(
                    ResultadoItemConciliacion(
                        indice=idx,
                        modo="CSV",
                        estado=ESTADO_RESULTADO_ERROR,
                        solicitud_id=solicitud.pk,
                        numero_fila=sel.numero_fila,
                        codigo_error="MOTIVO_DIFERENCIA_OBLIGATORIO",
                        mensaje=(
                            "Indicá un motivo de hasta 2000 caracteres para la diferencia de "
                            "importe."
                        ),
                    )
                )
                continue

        try:
            comprobante = registrar_comprobante(
                actor=actor,
                numero_publico=solicitud.pk,
                datos={
                    "tipo": sel.tipo,
                    "cuit_emisor": cuit_emisor_norm,
                    "letra": sel.letra,
                    "punto_venta": sel.punto_venta,
                    "numero": sel.numero,
                    "fecha_emision": sel.fecha_emision.isoformat(),
                    "importe": format(sel.importe, "f"),
                    "procedencia": "EXTERNO_XUBIO",
                    "origen_aclaracion": "",
                },
                archivo_pdf=None,
            )
        except PermissionDenied:
            solicitud.refresh_from_db(fields=["estado"])
            if solicitud.estado in TERMINALES:
                hallazgo_term = _hallazgo_estado_solicitud_masiva(solicitud.estado)
                errores += 1
                resultados.append(
                    ResultadoItemConciliacion(
                        indice=idx,
                        modo="CSV",
                        estado=ESTADO_RESULTADO_ERROR,
                        solicitud_id=solicitud.pk,
                        numero_fila=sel.numero_fila,
                        codigo_error=(
                            hallazgo_term.codigo if hallazgo_term else "SOLICITUD_TERMINAL"
                        ),
                        mensaje=(
                            hallazgo_term.mensaje
                            if hallazgo_term
                            else "La solicitud pasó a estado terminal."
                        ),
                    )
                )
                continue
            raise
        except (ConflictoConcurrenciaError, ValidationError, ObjetoNoVisibleError) as exc:
            cod, msg = _mensaje_error_excepcion(exc)
            errores += 1
            resultados.append(
                ResultadoItemConciliacion(
                    indice=idx,
                    modo="CSV",
                    estado=ESTADO_RESULTADO_ERROR,
                    solicitud_id=solicitud.pk,
                    numero_fila=sel.numero_fila,
                    codigo_error=cod,
                    mensaje=msg,
                )
            )
            continue

        res_lote = _sincronizar_item_lote_conciliado(
            solicitud_id=solicitud.pk,
            comprobante=comprobante,
            lote_id=lote.pk if lote is not None else None,
        )
        if res_lote is not None:
            lotes_act_map[res_lote.lote_id] = res_lote

        vinculados += 1
        resultados.append(
            ResultadoItemConciliacion(
                indice=idx,
                modo="CSV",
                estado=ESTADO_RESULTADO_VINCULADA,
                solicitud_id=solicitud.pk,
                numero_fila=sel.numero_fila,
                comprobante_id=comprobante.pk,
                comprobante_identificacion=comprobante.identificacion,
                importe=comprobante.importe,
                estado_pdf="SIN_PDF",
                documento_id=None,
                lote_actualizado_id=res_lote.lote_id if res_lote is not None else None,
                lote_codigo=res_lote.codigo_visible if res_lote is not None else "",
                lote_estado=res_lote.estado if res_lote is not None else "",
                mensaje="Referencia Xubio registrada sin PDF (SPEC-018).",
            )
        )

    return ResultadoEjecucionConciliacion(
        modo="CSV",
        resultados=tuple(resultados),
        total_procesados=len(resultados),
        vinculados=vinculados,
        pdfs_descargados=0,
        pdfs_pendientes_reintento=0,
        pdfs_omitidos=vinculados,
        ya_vinculados=ya_vinculados,
        errores=errores,
        lotes_actualizados=tuple(lotes_act_map.values()),
    )
