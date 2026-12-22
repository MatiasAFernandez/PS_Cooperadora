"""Importación masiva de solicitudes de facturación desde Excel (.xlsx) o CSV (.csv) (#264).

Separa:
- Generación de plantillas modelo (`.xlsx` con hoja de carga y referencia, y `.csv` UTF-8 BOM).
- Parser y validador puro sin acceso a BD (límites estrictos, `Decimal` exacto, CUIT/CUIL,
  catálogos activos y defensa contra Formula Injection / ZIP bomb).
- Vista previa semáforo sin escrituras en BD con detección de duplicados internos y visibles.
- Firma HMAC temporal (`django.core.signing`) del payload validado y confirmación fila por fila
  reutilizando `presentar_solicitud_facturacion` con idempotencia determinística (`uuid5`).
"""

from __future__ import annotations

import csv
import io
import math
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from unicodedata import category, normalize
from uuid import UUID
from zipfile import BadZipFile, ZipFile
from zlib import error as ErrorCompresion

import openpyxl
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula

from identidad.services import Actor, has_capability

from .choices import CentroCosto, CondicionIVA, ModalidadCobro, ProductoServicio
from .forms import SolicitudFacturacionForm
from .models import EstadoSolicitudFacturacion
from .permissions import filtrar_solicitudes_visibles
from .validation import validar_cuit
from .workflow import (
    SALT as WORKFLOW_SALT,
)
from .workflow import (
    MoraFacturacionError,
    PresentacionDuplicadaError,
    presentar_solicitud_facturacion,
)
from .xubio_excel import sanitizar_celda_texto

__all__ = [
    "CLASIFICACION_ADVERTENCIA",
    "CLASIFICACION_BLOQUEADA",
    "CLASIFICACION_LISTA",
    "COLUMNAS_OBLIGATORIAS",
    "COLUMNAS_OPCIONALES",
    "COLUMNAS_PLANTILLA",
    "MAX_ARCHIVO_IMPORTACION",
    "MAX_FILAS_IMPORTACION",
    "RESULTADO_CREADA",
    "RESULTADO_DUPLICADA",
    "RESULTADO_ERROR",
    "SALT_PREVIEW_IMPORTACION",
    "TTL_VISTA_PREVIA_SEGUNDOS",
    "CatalogosImportacion",
    "FilaImportacion",
    "ItemResultadoImportacion",
    "ResultadoImportacion",
    "ResultadoVistaPreviaImportacion",
    "catalogos_por_defecto",
    "confirmar_importacion_solicitudes",
    "derivar_token_fila",
    "firmar_vista_previa",
    "generar_plantilla_csv",
    "generar_plantilla_xlsx",
    "obtener_catalogos_activos",
    "parsear_cuit_celda",
    "parsear_importe_celda",
    "parsear_y_validar_archivo",
    "previsualizar_importacion_solicitudes",
    "resolver_nombre_solicitante_por_defecto",
    "verificar_vista_previa_firmada",
]

MAX_ARCHIVO_IMPORTACION = 2 * 1024 * 1024  # 2 MiB
MAX_XLSX_EXPANDIDO = 16 * 1024 * 1024  # 16 MiB
MAX_ENTRADAS_ZIP = 512
MAX_FILAS_IMPORTACION = 200
MAX_FILAS_ESCANEO = 2000
MAX_COLUMNAS_IMPORTACION = 50
MAX_IMPORTE = Decimal("9999999999.99")
MIN_IMPORTE = Decimal("0.01")
_DOS_DECIMALES = Decimal("0.01")

SALT_PREVIEW_IMPORTACION = "facturacion.importar.preview.v1"
TTL_VISTA_PREVIA_SEGUNDOS = 3600

CLASIFICACION_LISTA = "LISTA"
CLASIFICACION_ADVERTENCIA = "ADVERTENCIA"
CLASIFICACION_BLOQUEADA = "BLOQUEADA"

RESULTADO_CREADA = "CREADA"
RESULTADO_DUPLICADA = "DUPLICADA"
RESULTADO_ERROR = "ERROR"

COLUMNAS_PLANTILLA: tuple[str, ...] = (
    "nombre_receptor",
    "cuit_receptor",
    "condicion_iva",
    "email_envio_factura",
    "producto_servicio",
    "centro_costo",
    "modalidad_cobro",
    "importe_factura",
    "detalle_factura",
    "observaciones",
    "nombre_solicitante",
)
COLUMNAS_OPCIONALES: frozenset[str] = frozenset({"observaciones", "nombre_solicitante"})
COLUMNAS_OBLIGATORIAS: frozenset[str] = frozenset(COLUMNAS_PLANTILLA) - COLUMNAS_OPCIONALES

ETIQUETAS_COLUMNAS: dict[str, str] = {
    "nombre_receptor": "Nombre o razón social del receptor",
    "cuit_receptor": "CUIT / CUIL del receptor",
    "condicion_iva": "Condición ante el IVA",
    "email_envio_factura": "Correo para enviar la factura",
    "producto_servicio": "Producto o servicio",
    "centro_costo": "Centro de costo",
    "modalidad_cobro": "Medio o cuenta",
    "importe_factura": "Importe solicitado",
    "detalle_factura": "Detalle de la factura",
    "observaciones": "Observaciones",
    "nombre_solicitante": "Nombre del solicitante",
}

_PREFIJOS_FORMULA = ("=", "+", "-", "@", "\t", "\r")
_PREFIJOS_FORMULA_LIMPIO = ("=", "+", "-", "@")
_CAMPOS_MULTILINEA = frozenset({"detalle_factura", "observaciones"})
_EXTENSIONES_VALIDAS = frozenset({".xlsx", ".csv"})
_TIMESTAMP_PLANTILLA = datetime(2026, 1, 1, 0, 0, 0)

_RE_ENTERO = re.compile(r"^[0-9]+$")
_RE_PUNTO = re.compile(r"^[0-9]+\.[0-9]{1,2}$")
_RE_COMA = re.compile(r"^[0-9]+,[0-9]{1,2}$")
_RE_AR_MILES_DEC = re.compile(r"^[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2}$")
_RE_AR_SOLO_MILES = re.compile(r"^[0-9]{1,3}(?:\.[0-9]{3}){2,}$")
_RE_US_MILES_DEC = re.compile(r"^[0-9]{1,3}(?:,[0-9]{3})+\.[0-9]{1,2}$")
_RE_US_SOLO_MILES = re.compile(r"^[0-9]{1,3}(?:,[0-9]{3}){2,}$")
_RE_CUIT_PERMITIDO = re.compile(r"^[0-9-]+$")

_ESTADOS_ETIQUETAS: dict[str, str] = dict(EstadoSolicitudFacturacion.choices)


def _sin_tildes(texto: str) -> str:
    return "".join(ch for ch in normalize("NFD", texto) if category(ch) != "Mn")


def _normalizar_encabezado(texto: str) -> str:
    limpio = _sin_tildes(texto.casefold())
    return " ".join(re.findall(r"[^\W_]+", limpio))


def _normalizar_catalogo(texto: str) -> str:
    limpio = _sin_tildes(texto.casefold())
    return " ".join(limpio.split())


def _normalizar_detalle_duplicado(texto: str) -> str:
    limpio = _sin_tildes(texto.casefold())
    return " ".join(limpio.split())


_ALIASES_COLUMNAS: dict[str, str] = {
    _normalizar_encabezado(col): col for col in COLUMNAS_PLANTILLA
}
_ALIASES_COLUMNAS.update(
    {
        _normalizar_encabezado(etiqueta): col for col, etiqueta in ETIQUETAS_COLUMNAS.items()
    }
)
_ALIASES_COLUMNAS.update(
    {
        _normalizar_encabezado("receptor"): "nombre_receptor",
        _normalizar_encabezado("razon social"): "nombre_receptor",
        _normalizar_encabezado("cuit"): "cuit_receptor",
        _normalizar_encabezado("cuit cuil"): "cuit_receptor",
        _normalizar_encabezado("cuit del receptor"): "cuit_receptor",
        _normalizar_encabezado("iva"): "condicion_iva",
        _normalizar_encabezado("condicion iva"): "condicion_iva",
        _normalizar_encabezado("email"): "email_envio_factura",
        _normalizar_encabezado("correo"): "email_envio_factura",
        _normalizar_encabezado("correo envio factura"): "email_envio_factura",
        _normalizar_encabezado("producto"): "producto_servicio",
        _normalizar_encabezado("medio o cuenta"): "modalidad_cobro",
        _normalizar_encabezado("modalidad de cobro"): "modalidad_cobro",
        _normalizar_encabezado("importe"): "importe_factura",
        _normalizar_encabezado("monto"): "importe_factura",
        _normalizar_encabezado("detalle"): "detalle_factura",
        _normalizar_encabezado("solicitante"): "nombre_solicitante",
    }
)


@dataclass(frozen=True)
class CatalogosImportacion:
    """Catálogos activos para plantilla y validación."""

    condicion_iva: tuple[tuple[str, str], ...]
    producto_servicio: tuple[tuple[str, str], ...]
    centro_costo: tuple[tuple[str, str], ...]
    modalidad_cobro: tuple[tuple[str, str], ...]
    centro_costo_requerido: bool = True
    observaciones_requerido: bool = False

    def mapa_busqueda(self, campo: str) -> dict[str, tuple[str, str]]:
        opciones: tuple[tuple[str, str], ...] = getattr(self, campo)
        indice: dict[str, tuple[str, str]] = {}
        for codigo, etiqueta in opciones:
            par = (codigo, etiqueta)
            indice[_normalizar_catalogo(codigo)] = par
            indice[_normalizar_catalogo(etiqueta)] = par
        return indice

    def etiqueta_para(self, campo: str, codigo: str) -> str:
        if not codigo:
            return ""
        opciones: tuple[tuple[str, str], ...] = getattr(self, campo)
        for cod, etq in opciones:
            if cod == codigo:
                return etq
        return codigo


@dataclass(frozen=True)
class FilaImportacion:
    """Resultado de validación y clasificación de una fila de planilla."""

    numero_fila: int
    clasificacion: str
    nombre_receptor: str
    cuit_receptor: str
    condicion_iva: str
    condicion_iva_etiqueta: str
    email_envio_factura: str
    producto_servicio: str
    producto_servicio_etiqueta: str
    centro_costo: str
    centro_costo_etiqueta: str
    modalidad_cobro: str
    modalidad_cobro_etiqueta: str
    importe_factura: Decimal | None
    importe_raw: str
    detalle_factura: str
    observaciones: str
    nombre_solicitante: str
    errores: tuple[str, ...] = ()
    advertencias: tuple[str, ...] = ()

    @property
    def seleccionable(self) -> bool:
        return self.clasificacion in (CLASIFICACION_LISTA, CLASIFICACION_ADVERTENCIA)

    @property
    def preseleccionada(self) -> bool:
        return self.clasificacion == CLASIFICACION_LISTA

    def como_datos_presentacion(self) -> dict[str, str]:
        return {
            "presento_comprobante_pago": "False",
            "nombre_solicitante": self.nombre_solicitante,
            "cuit_receptor": self.cuit_receptor,
            "nombre_receptor": self.nombre_receptor,
            "condicion_iva": self.condicion_iva,
            "email_envio_factura": self.email_envio_factura,
            "detalle_factura": self.detalle_factura,
            "importe_factura": (
                format(self.importe_factura, ".2f") if self.importe_factura is not None else ""
            ),
            "producto_servicio": self.producto_servicio,
            "centro_costo": self.centro_costo,
            "modalidad_cobro": self.modalidad_cobro,
            "observaciones": self.observaciones,
        }


@dataclass(frozen=True)
class ResultadoVistaPreviaImportacion:
    """Resumen completo de vista previa semáforo sin escrituras en BD."""

    nombre_archivo: str
    formato: str
    lote_uuid: UUID
    filas: tuple[FilaImportacion, ...]
    listas: tuple[FilaImportacion, ...]
    con_advertencias: tuple[FilaImportacion, ...]
    bloqueadas: tuple[FilaImportacion, ...]
    total_leidas: int
    cantidad_seleccionables: int
    total_ars_listas: Decimal
    total_ars_validas: Decimal
    preview_token: str = ""

    @property
    def cantidad_listas(self) -> int:
        return len(self.listas)

    @property
    def cantidad_advertencias(self) -> int:
        return len(self.con_advertencias)

    @property
    def cantidad_bloqueadas(self) -> int:
        return len(self.bloqueadas)


@dataclass(frozen=True)
class ItemResultadoImportacion:
    """Resultado aislado por cada fila seleccionada en confirmación."""

    numero_fila: int
    estado: str
    mensaje: str
    nombre_receptor: str
    cuit_receptor: str
    importe_factura: Decimal
    solicitud_id: int | None = None
    numero_visible: int | None = None


@dataclass(frozen=True)
class ResultadoImportacion:
    """Resumen de confirmación de importación masiva."""

    nombre_archivo: str
    items: tuple[ItemResultadoImportacion, ...]
    total_seleccionadas: int
    cantidad_creadas: int
    cantidad_duplicadas: int
    cantidad_errores: int
    total_ars_creadas: Decimal


def catalogos_por_defecto() -> CatalogosImportacion:
    """Catálogos estáticos del módulo (puro, sin acceso a BD)."""
    return CatalogosImportacion(
        condicion_iva=tuple((str(k), str(v)) for k, v in CondicionIVA.choices),
        producto_servicio=tuple((str(k), str(v)) for k, v in ProductoServicio.choices),
        centro_costo=tuple(
            (str(k), str(v)) for k, v in CentroCosto.choices if str(k) != "OPCION_35"
        ),
        modalidad_cobro=tuple((str(k), str(v)) for k, v in ModalidadCobro.choices),
        centro_costo_requerido=True,
        observaciones_requerido=False,
    )


def _extraer_opciones_campo(campo: Any, *, excluir: frozenset[str] = frozenset()) -> tuple[
    tuple[str, str], ...
]:
    opciones: list[tuple[str, str]] = []
    for valor, etiqueta in getattr(campo, "choices", ()):
        cod = str(valor or "").strip()
        if not cod or cod in excluir:
            continue
        opciones.append((cod, str(etiqueta)))
    return tuple(opciones)


def obtener_catalogos_activos(
    formulario: SolicitudFacturacionForm | None = None,
) -> CatalogosImportacion:
    """Obtiene los catálogos activos desde `SolicitudFacturacionForm()` (config dinámica)."""
    form = formulario if formulario is not None else SolicitudFacturacionForm()
    return CatalogosImportacion(
        condicion_iva=_extraer_opciones_campo(form.fields["condicion_iva"]),
        producto_servicio=_extraer_opciones_campo(form.fields["producto_servicio"]),
        centro_costo=_extraer_opciones_campo(
            form.fields["centro_costo"], excluir=frozenset({"OPCION_35"})
        ),
        modalidad_cobro=_extraer_opciones_campo(form.fields["modalidad_cobro"]),
        centro_costo_requerido=bool(form.fields["centro_costo"].required),
        observaciones_requerido=bool(form.fields["observaciones"].required),
    )


def resolver_nombre_solicitante_por_defecto(*, user: Any = None, actor: Actor | None = None) -> str:
    """Resuelve el nombre del solicitante autenticado cuando la celda queda vacía."""
    candidato = ""
    if user is not None:
        obtener_completo = getattr(user, "get_full_name", None)
        if callable(obtener_completo):
            candidato = str(obtener_completo() or "").strip()
        if not candidato:
            candidato = str(getattr(user, "username", "") or "").strip()
    if not candidato and actor is not None:
        candidato = str(actor.email_registrado or "").strip()
    return " ".join(candidato.split())[:200]


def generar_plantilla_csv() -> bytes:
    """Genera plantilla CSV modelo en UTF-8 con BOM y separador `;`."""
    buffer = io.StringIO()
    escritor = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
    escritor.writerow([sanitizar_celda_texto(col) for col in COLUMNAS_PLANTILLA])
    return buffer.getvalue().encode("utf-8-sig")


def generar_plantilla_xlsx(catalogos: CatalogosImportacion | None = None) -> bytes:
    """Genera plantilla `.xlsx` con hoja de carga (`Solicitudes`) y hoja `Referencia`."""
    cats = catalogos if catalogos is not None else catalogos_por_defecto()
    wb = openpyxl.Workbook()
    wb.properties.created = _TIMESTAMP_PLANTILLA
    wb.properties.modified = _TIMESTAMP_PLANTILLA
    wb.properties.creator = "PS_Cooperadora"
    wb.properties.lastModifiedBy = "PS_Cooperadora"

    fuente_titulo = Font(bold=True, size=11)
    fuente_encabezado = Font(bold=True)
    relleno_encabezado = PatternFill(fill_type="solid", start_color="EDF3F8", end_color="EDF3F8")

    ws = wb.active
    ws.title = "Solicitudes"
    ws.append([sanitizar_celda_texto(col) for col in COLUMNAS_PLANTILLA])
    for celda in ws[1]:
        celda.font = fuente_encabezado
        celda.fill = relleno_encabezado
        celda.alignment = Alignment(vertical="center")

    # Formato texto explícito para evitar que Excel convierta CUIT/CUIL en notación científica.
    for fila_idx in range(2, MAX_FILAS_IMPORTACION + 2):
        ws.cell(row=fila_idx, column=2).number_format = "@"

    anchos_carga = {
        "A": 30,
        "B": 18,
        "C": 28,
        "D": 28,
        "E": 30,
        "F": 24,
        "G": 26,
        "H": 16,
        "I": 38,
        "J": 28,
        "K": 26,
    }
    for col_letra, ancho in anchos_carga.items():
        ws.column_dimensions[col_letra].width = ancho
    ws.freeze_panes = "A2"

    ref = wb.create_sheet(title="Referencia")
    instrucciones = [
        ("Instrucciones de carga", "Detalle"),
        (
            "Hoja de carga",
            "Completá tus solicitudes en la primera hoja («Solicitudes») sin cambiar encabezados.",
        ),
        (
            "Límites",
            f"Hasta {MAX_FILAS_IMPORTACION} filas con datos y "
            f"{MAX_ARCHIVO_IMPORTACION // (1024 * 1024)} MiB. No se admiten fórmulas ni macros.",
        ),
        (
            "CUIT / CUIL",
            "Ingresá 11 dígitos válidos (con o sin guiones, p. ej. 30712345671 o 30-71234567-1). "
            "No se admite DNI solo.",
        ),
        (
            "Importe",
            "Número positivo mayor o igual a 0,01 con hasta 2 decimales "
            "(p. ej. 150000.50 o $ 150.000,50).",
        ),
        (
            "Catálogos",
            "En condicion_iva, producto_servicio, centro_costo y modalidad_cobro podés escribir "
            "el código o la etiqueta exacta de las tablas de abajo.",
        ),
        (
            "Columnas opcionales",
            "observaciones puede quedar vacía. Si nombre_solicitante queda vacío, "
            "se completa con el nombre de tu cuenta.",
        ),
        (
            "Comprobante de pago",
            "Todas las solicitudes importadas se registran sin comprobante de pago inicial.",
        ),
    ]
    for idx_fila, (campo, descripcion) in enumerate(instrucciones, start=1):
        c1 = ref.cell(row=idx_fila, column=1, value=sanitizar_celda_texto(campo))
        c2 = ref.cell(row=idx_fila, column=2, value=sanitizar_celda_texto(descripcion))
        if idx_fila == 1:
            c1.font = fuente_titulo
            c2.font = fuente_titulo
            c1.fill = relleno_encabezado
            c2.fill = relleno_encabezado
        else:
            c1.font = fuente_encabezado

    fila_cursor = len(instrucciones) + 2
    secciones_catalogos = (
        ("Catálogo: condicion_iva", cats.condicion_iva),
        ("Catálogo: producto_servicio", cats.producto_servicio),
        ("Catálogo: centro_costo", cats.centro_costo),
        ("Catálogo: modalidad_cobro", cats.modalidad_cobro),
    )
    for titulo_sec, opciones in secciones_catalogos:
        enc_sec = ref.cell(row=fila_cursor, column=1, value=sanitizar_celda_texto(titulo_sec))
        enc_sec.font = fuente_titulo
        fila_cursor += 1
        h1 = ref.cell(row=fila_cursor, column=1, value="Código")
        h2 = ref.cell(row=fila_cursor, column=2, value="Etiqueta")
        h1.font = fuente_encabezado
        h2.font = fuente_encabezado
        h1.fill = relleno_encabezado
        h2.fill = relleno_encabezado
        fila_cursor += 1
        for codigo, etiqueta in opciones:
            ref.cell(row=fila_cursor, column=1, value=sanitizar_celda_texto(codigo))
            ref.cell(row=fila_cursor, column=2, value=sanitizar_celda_texto(etiqueta))
            fila_cursor += 1
        fila_cursor += 1

    ref.column_dimensions["A"].width = 36
    ref.column_dimensions["B"].width = 76

    salida = io.BytesIO()
    wb.save(salida)
    return salida.getvalue()


def _detectar_extension(nombre_archivo: str) -> str:
    nombre = str(nombre_archivo or "").strip().lower()
    for ext in _EXTENSIONES_VALIDAS:
        if nombre.endswith(ext):
            return ext
    raise ValidationError("Formato no admitido. Subí un archivo Excel (.xlsx) o CSV (.csv).")


def _leer_bytes_acotados(archivo: Any) -> tuple[bytes, str]:
    if archivo is None:
        raise ValidationError("Seleccioná una planilla Excel (.xlsx) o CSV (.csv).")
    if isinstance(archivo, bytes | bytearray):
        raise ValidationError("Indicá el nombre del archivo para validar su formato.")
    nombre = str(getattr(archivo, "name", "") or "").strip()
    ext = _detectar_extension(nombre)
    if hasattr(archivo, "seek"):
        try:
            archivo.seek(0)
        except OSError:
            pass
    datos = archivo.read(MAX_ARCHIVO_IMPORTACION + 1)
    if not datos:
        raise ValidationError("El archivo está vacío.")
    if len(datos) > MAX_ARCHIVO_IMPORTACION:
        raise ValidationError("El archivo supera el límite de 2 MiB.")
    return bytes(datos), ext


def _es_formula_xlsx(valor: Any) -> bool:
    if isinstance(valor, ArrayFormula | DataTableFormula):
        return True
    return isinstance(valor, str) and valor.startswith("=")


def _validar_seguridad_texto_celda(
    valor: str,
    *,
    etiqueta: str,
    multilinea: bool = False,
) -> str | None:
    if "\x00" in valor:
        return f"{etiqueta}: contiene caracteres nulos no admitidos."
    if valor and valor[0] in _PREFIJOS_FORMULA:
        return (
            f"{etiqueta}: el valor no puede comenzar con «=», «+», «-», «@» ni "
            "caracteres de control (protección contra fórmulas)."
        )
    recortado = valor.lstrip()
    if recortado and recortado[0] in _PREFIJOS_FORMULA_LIMPIO:
        return (
            f"{etiqueta}: el valor no puede comenzar con «=», «+», «-» ni «@» "
            "(protección contra fórmulas)."
        )
    if multilinea:
        normalizado = valor.replace("\r\n", "\n")
        if "\r" in normalizado:
            return f"{etiqueta}: contiene caracteres de control no admitidos."
        if any((ord(ch) < 32 and ch != "\n") or ord(ch) == 127 for ch in normalizado):
            return f"{etiqueta}: contiene caracteres de control no admitidos."
    else:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in valor):
            return f"{etiqueta}: contiene caracteres de control o saltos de línea no admitidos."
    return None


def _extraer_filas_csv(datos: bytes) -> tuple[list[Any], list[tuple[int, list[Any], set[int]]]]:
    if b"\x00" in datos:
        raise ValidationError("El archivo CSV contiene caracteres nulos y no es válido.")
    try:
        texto = datos.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            texto = datos.decode("latin-1")
        except UnicodeDecodeError as exc:
            raise ValidationError("No pudimos decodificar el archivo CSV.") from exc
    if "\x00" in texto:
        raise ValidationError("El archivo CSV contiene caracteres nulos y no es válido.")

    primera_linea = next((linea for linea in io.StringIO(texto) if linea.strip()), "")
    if not primera_linea:
        raise ValidationError("El archivo está vacío.")
    try:
        separador = max(
            (";", ","),
            key=lambda sep: len(next(csv.reader([primera_linea], delimiter=sep), [])),
        )
        lector = csv.reader(io.StringIO(texto, newline=""), delimiter=separador, strict=True)
        encabezados: list[Any] | None = None
        filas_datos: list[tuple[int, list[Any], set[int]]] = []
        for num_fila, fila in enumerate(lector, start=1):
            if num_fila > MAX_FILAS_ESCANEO:
                raise ValidationError(
                    f"La planilla supera el máximo de {MAX_FILAS_ESCANEO} líneas escaneables."
                )
            if len(fila) > MAX_COLUMNAS_IMPORTACION:
                raise ValidationError(
                    f"La planilla supera el límite de {MAX_COLUMNAS_IMPORTACION} columnas."
                )
            tiene_datos = any(str(celda).strip() != "" or "\x00" in str(celda) for celda in fila)
            if not tiene_datos:
                continue
            if encabezados is None:
                encabezados = list(fila)
                continue
            if len(filas_datos) >= MAX_FILAS_IMPORTACION:
                raise ValidationError(
                    f"La planilla supera el límite de {MAX_FILAS_IMPORTACION} filas con datos. "
                    "Dividila en archivos más pequeños."
                )
            filas_datos.append((num_fila, list(fila), set()))
    except csv.Error as exc:
        raise ValidationError("Revisá el separador y las comillas del archivo CSV.") from exc

    if encabezados is None:
        raise ValidationError("El archivo está vacío.")
    return encabezados, filas_datos


def _verificar_zip_xlsx(datos: bytes) -> None:
    with ZipFile(io.BytesIO(datos)) as paquete:
        entradas = paquete.infolist()
        if not entradas:
            raise ValidationError("El archivo XLSX está vacío o dañado.")
        if len(entradas) > MAX_ENTRADAS_ZIP:
            raise ValidationError("La estructura interna del XLSX supera el límite admitido.")
        if sum(entrada.file_size for entrada in entradas) > MAX_XLSX_EXPANDIDO:
            raise ValidationError("El tamaño expandido del XLSX supera el límite admitido.")
        total_leido = 0
        for entrada in entradas:
            with paquete.open(entrada, "r") as stream:
                while True:
                    bloque = stream.read(65536)
                    if not bloque:
                        break
                    total_leido += len(bloque)
                    if total_leido > MAX_XLSX_EXPANDIDO:
                        raise ValidationError(
                            "El tamaño expandido del XLSX supera el límite admitido."
                        )


def _extraer_filas_xlsx(datos: bytes) -> tuple[list[Any], list[tuple[int, list[Any], set[int]]]]:
    try:
        _verificar_zip_xlsx(datos)
        libro_valores = load_workbook(
            io.BytesIO(datos), read_only=True, data_only=True, keep_links=False
        )
        libro_formulas = load_workbook(
            io.BytesIO(datos), read_only=True, data_only=False, keep_links=False
        )
        try:
            if not libro_valores.worksheets or not libro_formulas.worksheets:
                raise ValidationError("El archivo XLSX no contiene hojas.")
            hoja_val = libro_valores.worksheets[0]
            hoja_frm = libro_formulas.worksheets[0]
            hoja_val.reset_dimensions()
            hoja_frm.reset_dimensions()

            formulas_por_fila: dict[int, set[int]] = {}
            for num_fila, fila_frm in enumerate(hoja_frm.iter_rows(values_only=True), start=1):
                if num_fila > MAX_FILAS_ESCANEO:
                    raise ValidationError(
                        f"La planilla supera el máximo de {MAX_FILAS_ESCANEO} líneas escaneables."
                    )
                if len(fila_frm) > MAX_COLUMNAS_IMPORTACION:
                    raise ValidationError(
                        f"La planilla supera el límite de {MAX_COLUMNAS_IMPORTACION} columnas."
                    )
                cols_frm = {idx for idx, val in enumerate(fila_frm) if _es_formula_xlsx(val)}
                if cols_frm:
                    formulas_por_fila[num_fila] = cols_frm

            encabezados: list[Any] | None = None
            filas_datos: list[tuple[int, list[Any], set[int]]] = []
            for num_fila, fila_val in enumerate(hoja_val.iter_rows(values_only=True), start=1):
                if num_fila > MAX_FILAS_ESCANEO:
                    raise ValidationError(
                        f"La planilla supera el máximo de {MAX_FILAS_ESCANEO} líneas escaneables."
                    )
                if len(fila_val) > MAX_COLUMNAS_IMPORTACION:
                    raise ValidationError(
                        f"La planilla supera el límite de {MAX_COLUMNAS_IMPORTACION} columnas."
                    )
                cols_frm = formulas_por_fila.get(num_fila, set())
                tiene_datos = bool(cols_frm) or any(
                    v is not None and (not isinstance(v, str) or v.strip() != "" or "\x00" in v)
                    for v in fila_val
                )
                if not tiene_datos:
                    continue
                if encabezados is None:
                    if cols_frm:
                        raise ValidationError(
                            "La fila de encabezados contiene fórmulas y no se admite."
                        )
                    encabezados = list(fila_val)
                    continue
                if len(filas_datos) >= MAX_FILAS_IMPORTACION:
                    raise ValidationError(
                        f"La planilla supera el límite de {MAX_FILAS_IMPORTACION} filas con datos. "
                        "Dividila en archivos más pequeños."
                    )
                filas_datos.append((num_fila, list(fila_val), cols_frm))
        finally:
            libro_valores.close()
            libro_formulas.close()
    except ValidationError:
        raise
    except (
        BadZipFile,
        DefusedXmlException,
        ErrorCompresion,
        IndexError,
        InvalidFileException,
        KeyError,
        NotImplementedError,
        OSError,
        OverflowError,
        ParseError,
        RuntimeError,
        TypeError,
        ValueError,
    ) as exc:
        raise ValidationError(
            "El archivo XLSX está dañado o usa un formato incompatible."
        ) from exc

    if encabezados is None:
        raise ValidationError("El archivo está vacío.")
    return encabezados, filas_datos


def _mapear_encabezados(
    fila_encabezados: list[Any],
    *,
    catalogos: CatalogosImportacion,
) -> dict[str, int]:
    indices: dict[str, int] = {}
    for pos, raw in enumerate(fila_encabezados):
        if raw is None:
            continue
        texto = str(raw)
        if "\x00" in texto or (texto and texto[0] in _PREFIJOS_FORMULA):
            raise ValidationError(
                "La fila de encabezados contiene fórmulas o caracteres no admitidos."
            )
        clave = _ALIASES_COLUMNAS.get(_normalizar_encabezado(texto[:120]))
        if clave is None:
            continue
        if clave in indices:
            raise ValidationError(
                f"La columna «{clave}» aparece repetida en los encabezados de la planilla."
            )
        indices[clave] = pos

    requeridas = set(COLUMNAS_OBLIGATORIAS)
    if not catalogos.centro_costo_requerido:
        requeridas.discard("centro_costo")
    faltantes = [col for col in COLUMNAS_PLANTILLA if col in requeridas and col not in indices]
    if faltantes:
        lista = ", ".join(faltantes)
        raise ValidationError(
            f"Faltan columnas obligatorias en la planilla: {lista}. "
            "Descargá la plantilla modelo para verificar los encabezados."
        )
    return indices


def parsear_cuit_celda(valor: Any) -> str:
    """Valida y normaliza un CUIT/CUIL de 11 dígitos (guiones opcionales; sin DNI solo)."""
    if valor is None:
        raise ValueError("Falta el CUIT / CUIL del receptor.")
    if isinstance(valor, bool):
        raise ValueError("CUIT / CUIL inválido: ingresá 11 dígitos válidos.")
    if isinstance(valor, int):
        candidato = str(valor)
    elif isinstance(valor, float):
        if not math.isfinite(valor) or not valor.is_integer() or valor <= 0:
            raise ValueError("CUIT / CUIL inválido: ingresá 11 dígitos válidos.")
        candidato = str(int(valor))
    elif isinstance(valor, Decimal):
        if not valor.is_finite() or valor <= 0 or valor != valor.to_integral_value():
            raise ValueError("CUIT / CUIL inválido: ingresá 11 dígitos válidos.")
        candidato = str(int(valor))
    elif isinstance(valor, str):
        err_seg = _validar_seguridad_texto_celda(valor, etiqueta="CUIT / CUIL")
        if err_seg:
            raise ValueError(err_seg)
        texto = valor.strip()
        if not texto:
            raise ValueError("Falta el CUIT / CUIL del receptor.")
        if not _RE_CUIT_PERMITIDO.fullmatch(texto):
            raise ValueError(
                "CUIT / CUIL inválido: usá 11 dígitos "
                "(guiones opcionales, sin DNI solo ni otros caracteres)."
            )
        candidato = texto.replace("-", "")
    else:
        raise ValueError("CUIT / CUIL inválido: ingresá 11 dígitos válidos.")

    if len(candidato) != 11 or not candidato.isdigit():
        raise ValueError(
            "CUIT / CUIL inválido: debe tener exactamente 11 dígitos válidos "
            "(no se admite DNI solo)."
        )
    try:
        validar_cuit(candidato)
    except ValidationError as exc:
        raise ValueError(" ".join(exc.messages).replace("CUIT", "CUIT / CUIL")) from exc
    return candidato


def parsear_importe_celda(valor: Any) -> Decimal:
    """Parsea un importe monetario exacto `Decimal` sin aritmética `float`."""
    if valor is None:
        raise ValueError("Falta el importe solicitado.")
    if isinstance(valor, bool):
        raise ValueError("El importe debe ser un número válido.")

    numero: Decimal
    if isinstance(valor, Decimal):
        if not valor.is_finite():
            raise ValueError("El importe debe ser un número finito.")
        numero = valor
    elif isinstance(valor, int):
        numero = Decimal(valor)
    elif isinstance(valor, float):
        if not math.isfinite(valor):
            raise ValueError("El importe debe ser un número finito.")
        try:
            numero = Decimal(str(valor))
        except InvalidOperation as exc:
            raise ValueError("El importe no tiene un formato numérico válido.") from exc
    elif isinstance(valor, str):
        err_seg = _validar_seguridad_texto_celda(valor, etiqueta="Importe solicitado")
        if err_seg:
            raise ValueError(err_seg)
        texto = valor.strip()
        if not texto:
            raise ValueError("Falta el importe solicitado.")
        sin_moneda = texto.removeprefix("$").strip()
        if not sin_moneda:
            raise ValueError("Falta el importe solicitado.")
        canonico: str | None = None
        if _RE_ENTERO.fullmatch(sin_moneda) or _RE_PUNTO.fullmatch(sin_moneda):
            canonico = sin_moneda
        elif _RE_COMA.fullmatch(sin_moneda):
            canonico = sin_moneda.replace(",", ".")
        elif _RE_AR_MILES_DEC.fullmatch(sin_moneda) or _RE_AR_SOLO_MILES.fullmatch(sin_moneda):
            canonico = sin_moneda.replace(".", "").replace(",", ".")
        elif _RE_US_MILES_DEC.fullmatch(sin_moneda) or _RE_US_SOLO_MILES.fullmatch(sin_moneda):
            canonico = sin_moneda.replace(",", "")
        if canonico is None:
            raise ValueError(
                "Importe inválido o ambiguo. Usá un formato claro como 150000.50 o $ 150.000,50."
            )
        try:
            numero = Decimal(canonico)
        except InvalidOperation as exc:
            raise ValueError("Importe inválido.") from exc
    else:
        raise ValueError("El importe debe ser numérico o texto con formato válido.")

    if not numero.is_finite():
        raise ValueError("El importe debe ser un número finito.")
    if numero < MIN_IMPORTE:
        raise ValueError("El importe debe ser mayor o igual a $ 0,01.")
    if numero > MAX_IMPORTE:
        raise ValueError("El importe supera el máximo admitido ($ 9.999.999.999,99).")
    cuantizado = numero.quantize(_DOS_DECIMALES)
    if numero != cuantizado:
        raise ValueError("El importe admite como máximo 2 decimales.")
    return cuantizado


def _celda_a_texto_validado(
    valor: Any,
    *,
    etiqueta: str,
    requerido: bool,
    max_len: int | None = None,
    multilinea: bool = False,
) -> tuple[str, str | None]:
    if valor is None:
        if requerido:
            return "", f"{etiqueta}: este campo es obligatorio."
        return "", None
    if isinstance(valor, bool):
        return "", f"{etiqueta}: ingresá texto válido."
    texto_bruto = str(valor)
    err_seg = _validar_seguridad_texto_celda(
        texto_bruto, etiqueta=etiqueta, multilinea=multilinea
    )
    if err_seg:
        return "", err_seg
    limpio = texto_bruto.replace("\r\n", "\n").strip() if multilinea else texto_bruto.strip()
    if not limpio:
        if requerido:
            return "", f"{etiqueta}: este campo es obligatorio."
        return "", None
    if max_len is not None and len(limpio) > max_len:
        return limpio, f"{etiqueta}: supera el máximo de {max_len} caracteres."
    return limpio, None


def _resolver_catalogo(
    valor: Any,
    *,
    campo: str,
    indice: dict[str, tuple[str, str]],
    requerido: bool,
) -> tuple[str, str, str | None]:
    etiqueta_col = ETIQUETAS_COLUMNAS[campo]
    texto, err = _celda_a_texto_validado(valor, etiqueta=etiqueta_col, requerido=requerido)
    if err:
        return "", "", err
    if not texto:
        return "", "", None
    coincidencia = indice.get(_normalizar_catalogo(texto))
    if coincidencia is None:
        return (
            "",
            texto,
            f"{etiqueta_col}: «{texto}» no corresponde a una opción activa de la plantilla.",
        )
    return coincidencia[0], coincidencia[1], None


def parsear_y_validar_archivo(
    archivo: Any,
    *,
    catalogos: CatalogosImportacion | None = None,
    nombre_solicitante_default: str = "",
) -> tuple[str, str, list[FilaImportacion]]:
    """Lee, parsea y valida una planilla `.xlsx` o `.csv` en memoria (puro, sin BD)."""
    cats = catalogos if catalogos is not None else catalogos_por_defecto()
    datos, ext = _leer_bytes_acotados(archivo)
    nombre_archivo = str(getattr(archivo, "name", "") or "planilla").strip()
    nombre_limpio = nombre_archivo.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] or "planilla"

    if ext == ".csv":
        encabezados, filas_crudas = _extraer_filas_csv(datos)
        formato = "CSV"
    else:
        encabezados, filas_crudas = _extraer_filas_xlsx(datos)
        formato = "XLSX"

    indices = _mapear_encabezados(encabezados, catalogos=cats)
    if not filas_crudas:
        raise ValidationError(
            "La planilla no contiene filas con datos para importar. "
            "Completá al menos una solicitud debajo de los encabezados."
        )

    mapas_catalogos = {
        campo: cats.mapa_busqueda(campo)
        for campo in ("condicion_iva", "producto_servicio", "centro_costo", "modalidad_cobro")
    }
    solicitante_def = " ".join((nombre_solicitante_default or "").split())[:200]

    filas_validadas: list[FilaImportacion] = []
    for num_fila, fila, cols_formula in filas_crudas:
        errores: list[str] = []

        def _valor_col(clave: str, _fila=fila, _cols_frm=cols_formula) -> tuple[Any, bool]:
            pos = indices.get(clave)
            if pos is None:
                return None, False
            es_frm = pos in _cols_frm
            val = _fila[pos] if pos < len(_fila) else None
            return val, es_frm

        # Chequear fórmulas en cualquier columna extra no mapeada también
        posiciones_mapeadas = set(indices.values())
        for pos_extra in sorted(cols_formula - posiciones_mapeadas):
            errores.append(
                f"Columna {pos_extra + 1}: contiene una fórmula y no se admite por seguridad."
            )

        # nombre_receptor
        val_rec, frm_rec = _valor_col("nombre_receptor")
        if frm_rec:
            nombre_receptor = ""
            errores.append(
                f"{ETIQUETAS_COLUMNAS['nombre_receptor']}: contiene una fórmula y no se admite."
            )
        else:
            nombre_receptor, err = _celda_a_texto_validado(
                val_rec,
                etiqueta=ETIQUETAS_COLUMNAS["nombre_receptor"],
                requerido=True,
                max_len=255,
            )
            if err:
                errores.append(err)

        # cuit_receptor
        val_cuit, frm_cuit = _valor_col("cuit_receptor")
        cuit_receptor = ""
        if frm_cuit:
            errores.append(
                f"{ETIQUETAS_COLUMNAS['cuit_receptor']}: contiene una fórmula y no se admite."
            )
        else:
            try:
                cuit_receptor = parsear_cuit_celda(val_cuit)
            except ValueError as exc:
                errores.append(str(exc))

        # condicion_iva
        val_iva, frm_iva = _valor_col("condicion_iva")
        condicion_iva = ""
        condicion_iva_etq = ""
        if frm_iva:
            errores.append(
                f"{ETIQUETAS_COLUMNAS['condicion_iva']}: contiene una fórmula y no se admite."
            )
        else:
            condicion_iva, condicion_iva_etq, err = _resolver_catalogo(
                val_iva,
                campo="condicion_iva",
                indice=mapas_catalogos["condicion_iva"],
                requerido=True,
            )
            if err:
                errores.append(err)

        # email_envio_factura
        val_email, frm_email = _valor_col("email_envio_factura")
        email_envio = ""
        if frm_email:
            errores.append(
                f"{ETIQUETAS_COLUMNAS['email_envio_factura']}: contiene una fórmula y no se admite."
            )
        else:
            email_envio, err = _celda_a_texto_validado(
                val_email,
                etiqueta=ETIQUETAS_COLUMNAS["email_envio_factura"],
                requerido=True,
                max_len=254,
            )
            if err:
                errores.append(err)
            else:
                try:
                    validate_email(email_envio)
                except ValidationError:
                    etq_email = ETIQUETAS_COLUMNAS["email_envio_factura"]
                    errores.append(f"{etq_email}: ingresá un correo electrónico válido.")

        # producto_servicio
        val_prod, frm_prod = _valor_col("producto_servicio")
        producto_servicio = ""
        producto_servicio_etq = ""
        if frm_prod:
            errores.append(
                f"{ETIQUETAS_COLUMNAS['producto_servicio']}: contiene una fórmula y no se admite."
            )
        else:
            producto_servicio, producto_servicio_etq, err = _resolver_catalogo(
                val_prod,
                campo="producto_servicio",
                indice=mapas_catalogos["producto_servicio"],
                requerido=True,
            )
            if err:
                errores.append(err)

        # centro_costo
        val_cc, frm_cc = _valor_col("centro_costo")
        centro_costo = ""
        centro_costo_etq = ""
        if frm_cc:
            errores.append(
                f"{ETIQUETAS_COLUMNAS['centro_costo']}: contiene una fórmula y no se admite."
            )
        else:
            centro_costo, centro_costo_etq, err = _resolver_catalogo(
                val_cc,
                campo="centro_costo",
                indice=mapas_catalogos["centro_costo"],
                requerido=cats.centro_costo_requerido,
            )
            if err:
                errores.append(err)

        # modalidad_cobro
        val_mod, frm_mod = _valor_col("modalidad_cobro")
        modalidad_cobro = ""
        modalidad_cobro_etq = ""
        if frm_mod:
            errores.append(
                f"{ETIQUETAS_COLUMNAS['modalidad_cobro']}: contiene una fórmula y no se admite."
            )
        else:
            modalidad_cobro, modalidad_cobro_etq, err = _resolver_catalogo(
                val_mod,
                campo="modalidad_cobro",
                indice=mapas_catalogos["modalidad_cobro"],
                requerido=True,
            )
            if err:
                errores.append(err)

        # importe_factura
        val_imp, frm_imp = _valor_col("importe_factura")
        importe_factura: Decimal | None = None
        importe_raw = "" if val_imp is None else str(val_imp).strip()
        if frm_imp:
            errores.append(
                f"{ETIQUETAS_COLUMNAS['importe_factura']}: contiene una fórmula y no se admite."
            )
        else:
            try:
                importe_factura = parsear_importe_celda(val_imp)
            except ValueError as exc:
                errores.append(str(exc))

        # detalle_factura
        val_det, frm_det = _valor_col("detalle_factura")
        detalle_factura = ""
        if frm_det:
            errores.append(
                f"{ETIQUETAS_COLUMNAS['detalle_factura']}: contiene una fórmula y no se admite."
            )
        else:
            detalle_factura, err = _celda_a_texto_validado(
                val_det,
                etiqueta=ETIQUETAS_COLUMNAS["detalle_factura"],
                requerido=True,
                multilinea=True,
            )
            if err:
                errores.append(err)

        # observaciones (opcional)
        val_obs, frm_obs = _valor_col("observaciones")
        observaciones = ""
        if frm_obs:
            errores.append(
                f"{ETIQUETAS_COLUMNAS['observaciones']}: contiene una fórmula y no se admite."
            )
        else:
            observaciones, err = _celda_a_texto_validado(
                val_obs,
                etiqueta=ETIQUETAS_COLUMNAS["observaciones"],
                requerido=cats.observaciones_requerido,
                multilinea=True,
            )
            if err:
                errores.append(err)

        # nombre_solicitante (opcional -> fallback al usuario autenticado)
        val_sol, frm_sol = _valor_col("nombre_solicitante")
        nombre_solicitante = ""
        if frm_sol:
            errores.append(
                f"{ETIQUETAS_COLUMNAS['nombre_solicitante']}: contiene una fórmula y no se admite."
            )
        else:
            nombre_solicitante, err = _celda_a_texto_validado(
                val_sol,
                etiqueta=ETIQUETAS_COLUMNAS["nombre_solicitante"],
                requerido=False,
                max_len=200,
            )
            if err:
                errores.append(err)
            elif not nombre_solicitante:
                if solicitante_def:
                    nombre_solicitante = solicitante_def
                else:
                    errores.append(
                        f"{ETIQUETAS_COLUMNAS['nombre_solicitante']}: este campo es obligatorio."
                    )

        clasificacion = CLASIFICACION_BLOQUEADA if errores else CLASIFICACION_LISTA
        filas_validadas.append(
            FilaImportacion(
                numero_fila=num_fila,
                clasificacion=clasificacion,
                nombre_receptor=nombre_receptor,
                cuit_receptor=cuit_receptor,
                condicion_iva=condicion_iva,
                condicion_iva_etiqueta=condicion_iva_etq,
                email_envio_factura=email_envio,
                producto_servicio=producto_servicio,
                producto_servicio_etiqueta=producto_servicio_etq,
                centro_costo=centro_costo,
                centro_costo_etiqueta=centro_costo_etq,
                modalidad_cobro=modalidad_cobro,
                modalidad_cobro_etiqueta=modalidad_cobro_etq,
                importe_factura=importe_factura,
                importe_raw=importe_raw,
                detalle_factura=detalle_factura,
                observaciones=observaciones,
                nombre_solicitante=nombre_solicitante,
                errores=tuple(errores),
                advertencias=(),
            )
        )

    return nombre_limpio, formato, filas_validadas


def _clave_duplicado(cuit: str, importe: Decimal, detalle: str) -> tuple[str, Decimal, str]:
    return (cuit, importe.quantize(_DOS_DECIMALES), _normalizar_detalle_duplicado(detalle))


def derivar_token_fila(actor: Actor, lote_uuid: UUID, numero_fila: int) -> str:
    """Deriva un `token_presentacion` determinístico por fila compatible con `workflow.py`."""
    clave_fila = uuid.uuid5(lote_uuid, f"fila:{numero_fila}")
    return signing.Signer(salt=WORKFLOW_SALT).sign(f"{actor.subject_id}:{clave_fila}")


def firmar_vista_previa(
    *,
    actor: Actor,
    lote_uuid: UUID,
    nombre_archivo: str,
    filas_validas: Iterable[FilaImportacion],
) -> str:
    """Firma con vencimiento el payload de filas válidas vinculado al actor y al lote."""
    payload = {
        "v": 1,
        "sub": str(actor.subject_id),
        "lote": str(lote_uuid),
        "archivo": nombre_archivo,
        "filas": [
            {
                "n": fila.numero_fila,
                "d": {
                    "nombre_receptor": fila.nombre_receptor,
                    "cuit_receptor": fila.cuit_receptor,
                    "condicion_iva": fila.condicion_iva,
                    "email_envio_factura": fila.email_envio_factura,
                    "producto_servicio": fila.producto_servicio,
                    "centro_costo": fila.centro_costo,
                    "modalidad_cobro": fila.modalidad_cobro,
                    "importe_factura": format(fila.importe_factura, ".2f"),
                    "detalle_factura": fila.detalle_factura,
                    "observaciones": fila.observaciones,
                    "nombre_solicitante": fila.nombre_solicitante,
                },
            }
            for fila in filas_validas
            if fila.seleccionable and fila.importe_factura is not None
        ],
    }
    return signing.dumps(payload, salt=SALT_PREVIEW_IMPORTACION, compress=True)


def verificar_vista_previa_firmada(
    *,
    actor: Actor,
    preview_token: str,
    max_age: int = TTL_VISTA_PREVIA_SEGUNDOS,
) -> tuple[UUID, str, dict[int, dict[str, str]]]:
    """Valida firma, vigencia y titularidad del payload de vista previa."""
    if not preview_token or not isinstance(preview_token, str):
        raise ValidationError(
            "Falta la vista previa verificada. Volvé a subir la planilla para continuar."
        )
    try:
        datos = signing.loads(
            preview_token, salt=SALT_PREVIEW_IMPORTACION, max_age=max_age
        )
    except signing.SignatureExpired as exc:
        raise ValidationError(
            "La vista previa venció. Volvé a subir la planilla para confirmar."
        ) from exc
    except signing.BadSignature as exc:
        raise ValidationError(
            "La vista previa no es válida o fue alterada. Volvé a subir la planilla."
        ) from exc

    if not isinstance(datos, dict) or datos.get("v") != 1:
        raise ValidationError("La vista previa no es válida. Volvé a subir la planilla.")
    if str(datos.get("sub") or "") != str(actor.subject_id):
        raise ValidationError(
            "La vista previa pertenece a otra cuenta. Volvé a subir la planilla."
        )
    try:
        lote_uuid = UUID(str(datos["lote"]))
    except (KeyError, ValueError, TypeError) as exc:
        raise ValidationError("La vista previa no es válida. Volvé a subir la planilla.") from exc

    nombre_archivo = str(datos.get("archivo") or "planilla")
    filas_mapa: dict[int, dict[str, str]] = {}
    filas_raw = datos.get("filas")
    if not isinstance(filas_raw, list):
        raise ValidationError("La vista previa no contiene filas válidas.")
    for item in filas_raw:
        if not isinstance(item, dict):
            raise ValidationError("La vista previa contiene datos inválidos.")
        num = item.get("n")
        campos = item.get("d")
        if type(num) is not int or num < 1 or not isinstance(campos, dict):
            raise ValidationError("La vista previa contiene datos inválidos.")
        filas_mapa[num] = {str(k): str(v) for k, v in campos.items()}
    return lote_uuid, nombre_archivo, filas_mapa


def _buscar_duplicados_visibles(
    actor: Actor,
    filas_validas: list[FilaImportacion],
) -> dict[tuple[str, Decimal, str], list[tuple[int, str]]]:
    """Busca duplicados solo dentro de `filtrar_solicitudes_visibles(actor)` no anuladas."""
    if not filas_validas:
        return {}
    cuits = {fila.cuit_receptor for fila in filas_validas if fila.cuit_receptor}
    importes = {fila.importe_factura for fila in filas_validas if fila.importe_factura is not None}
    if not cuits or not importes:
        return {}

    qs = (
        filtrar_solicitudes_visibles(actor)
        .exclude(estado=EstadoSolicitudFacturacion.ANULADA)
        .filter(cuit_receptor__in=cuits, importe_factura__in=importes)
        .values("numero_visible", "cuit_receptor", "importe_factura", "detalle_factura", "estado")
        .order_by("pk")
    )
    por_clave: dict[tuple[str, Decimal, str], list[tuple[int, str]]] = {}
    for row in qs:
        if row["importe_factura"] is None:
            continue
        clave = _clave_duplicado(
            row["cuit_receptor"],
            row["importe_factura"],
            row["detalle_factura"],
        )
        estado_txt = _ESTADOS_ETIQUETAS.get(row["estado"], row["estado"])
        por_clave.setdefault(clave, []).append((int(row["numero_visible"]), estado_txt))
    return por_clave


def previsualizar_importacion_solicitudes(
    *,
    actor: Actor,
    archivo: Any,
    user: Any = None,
    catalogos: CatalogosImportacion | None = None,
) -> ResultadoVistaPreviaImportacion:
    """Ejecuta vista previa semáforo completa sin realizar escrituras en BD."""
    if not isinstance(actor, Actor) or not has_capability(actor, "facturacion.presentar"):
        raise PermissionDenied("No tenés permiso para presentar solicitudes de facturación.")

    cats = catalogos if catalogos is not None else obtener_catalogos_activos()
    nombre_def = resolver_nombre_solicitante_por_defecto(user=user, actor=actor)
    nombre_archivo, formato, filas_base = parsear_y_validar_archivo(
        archivo,
        catalogos=cats,
        nombre_solicitante_default=nombre_def,
    )

    validas = [f for f in filas_base if f.clasificacion != CLASIFICACION_BLOQUEADA]

    # Duplicados internos dentro del mismo archivo
    internos: dict[tuple[str, Decimal, str], list[int]] = {}
    for fila in validas:
        if fila.importe_factura is None:
            continue
        clave = _clave_duplicado(fila.cuit_receptor, fila.importe_factura, fila.detalle_factura)
        internos.setdefault(clave, []).append(fila.numero_fila)

    # Duplicados contra solicitudes visibles operativas no anuladas del actor
    externos = _buscar_duplicados_visibles(actor, validas)

    filas_finales: list[FilaImportacion] = []
    listas: list[FilaImportacion] = []
    con_advertencias: list[FilaImportacion] = []
    bloqueadas: list[FilaImportacion] = []
    total_ars_listas = Decimal("0.00")
    total_ars_validas = Decimal("0.00")

    for fila in filas_base:
        if fila.clasificacion == CLASIFICACION_BLOQUEADA or fila.importe_factura is None:
            filas_finales.append(fila)
            bloqueadas.append(fila)
            continue

        clave = _clave_duplicado(fila.cuit_receptor, fila.importe_factura, fila.detalle_factura)
        advertencias: list[str] = []

        otras_filas = [n for n in internos.get(clave, []) if n != fila.numero_fila]
        if otras_filas:
            refs = ", ".join(f"#{n}" for n in otras_filas)
            advertencias.append(
                f"Posible duplicado dentro de la planilla (coincide con fila {refs} "
                "en CUIT / CUIL, importe y detalle)."
            )

        coincidencias_bd = externos.get(clave, [])
        if coincidencias_bd:
            refs_bd = ", ".join(f"#{num} ({est})" for num, est in coincidencias_bd[:3])
            extra = (
                f" y {len(coincidencias_bd) - 3} más" if len(coincidencias_bd) > 3 else ""
            )
            advertencias.append(
                f"Posible duplicado de solicitud ya registrada: {refs_bd}{extra}."
            )

        clasif_final = CLASIFICACION_ADVERTENCIA if advertencias else CLASIFICACION_LISTA
        fila_final = FilaImportacion(
            numero_fila=fila.numero_fila,
            clasificacion=clasif_final,
            nombre_receptor=fila.nombre_receptor,
            cuit_receptor=fila.cuit_receptor,
            condicion_iva=fila.condicion_iva,
            condicion_iva_etiqueta=fila.condicion_iva_etiqueta,
            email_envio_factura=fila.email_envio_factura,
            producto_servicio=fila.producto_servicio,
            producto_servicio_etiqueta=fila.producto_servicio_etiqueta,
            centro_costo=fila.centro_costo,
            centro_costo_etiqueta=fila.centro_costo_etiqueta,
            modalidad_cobro=fila.modalidad_cobro,
            modalidad_cobro_etiqueta=fila.modalidad_cobro_etiqueta,
            importe_factura=fila.importe_factura,
            importe_raw=fila.importe_raw,
            detalle_factura=fila.detalle_factura,
            observaciones=fila.observaciones,
            nombre_solicitante=fila.nombre_solicitante,
            errores=(),
            advertencias=tuple(advertencias),
        )
        filas_finales.append(fila_final)
        total_ars_validas += fila.importe_factura
        if clasif_final == CLASIFICACION_LISTA:
            listas.append(fila_final)
            total_ars_listas += fila.importe_factura
        else:
            con_advertencias.append(fila_final)

    lote_uuid = uuid.uuid4()
    preview_token = firmar_vista_previa(
        actor=actor,
        lote_uuid=lote_uuid,
        nombre_archivo=nombre_archivo,
        filas_validas=[*listas, *con_advertencias],
    )
    return ResultadoVistaPreviaImportacion(
        nombre_archivo=nombre_archivo,
        formato=formato,
        lote_uuid=lote_uuid,
        filas=tuple(filas_finales),
        listas=tuple(listas),
        con_advertencias=tuple(con_advertencias),
        bloqueadas=tuple(bloqueadas),
        total_leidas=len(filas_finales),
        cantidad_seleccionables=len(listas) + len(con_advertencias),
        total_ars_listas=total_ars_listas,
        total_ars_validas=total_ars_validas,
        preview_token=preview_token,
    )


def _normalizar_filas_seleccionadas(
    seleccionadas: Iterable[object],
    filas_disponibles: Mapping[int, Mapping[str, str]],
) -> list[int]:
    if isinstance(seleccionadas, str | bytes):
        seleccionadas = [seleccionadas]
    numeros: list[int] = []
    vistos: set[int] = set()
    for valor in seleccionadas or ():
        if isinstance(valor, bool):
            raise ValidationError("La selección de filas contiene un valor inválido.")
        if isinstance(valor, int):
            num = valor
        elif isinstance(valor, str) and valor.strip().isascii() and valor.strip().isdigit():
            num = int(valor.strip())
        else:
            raise ValidationError("La selección de filas contiene un valor inválido.")
        if num not in filas_disponibles:
            raise ValidationError(
                f"La fila #{num} no está habilitada para confirmar en esta vista previa."
            )
        if num not in vistos:
            vistos.add(num)
            numeros.append(num)
    if not numeros:
        raise ValidationError("Seleccioná al menos una fila válida para confirmar la importación.")
    return sorted(numeros)


def _aplanar_error_validacion(exc: ValidationError) -> str:
    if hasattr(exc, "message_dict"):
        partes: list[str] = []
        for campo, msgs in exc.message_dict.items():
            etq = ETIQUETAS_COLUMNAS.get(campo, "")
            texto = " ".join(str(m) for m in msgs)
            partes.append(f"{etq}: {texto}" if etq else texto)
        return " ".join(partes)
    return " ".join(str(m) for m in exc.messages)


def confirmar_importacion_solicitudes(
    *,
    actor: Actor,
    preview_token: str,
    filas_seleccionadas: Iterable[object],
    max_age: int = TTL_VISTA_PREVIA_SEGUNDOS,
) -> ResultadoImportacion:
    """Confirma filas seleccionadas reutilizando `presentar_solicitud_facturacion` fila por fila."""
    if not isinstance(actor, Actor) or not has_capability(actor, "facturacion.presentar"):
        raise PermissionDenied("No tenés permiso para presentar solicitudes de facturación.")

    lote_uuid, nombre_archivo, filas_mapa = verificar_vista_previa_firmada(
        actor=actor,
        preview_token=preview_token,
        max_age=max_age,
    )
    numeros = _normalizar_filas_seleccionadas(filas_seleccionadas, filas_mapa)
    ve_todas = has_capability(actor, "facturacion.consultar_todas")

    items: list[ItemResultadoImportacion] = []
    creadas = 0
    duplicadas = 0
    errores = 0
    total_ars_creadas = Decimal("0.00")

    for num_fila in numeros:
        datos_crudos = filas_mapa[num_fila]
        datos_presentacion = {
            "presento_comprobante_pago": "False",
            "nombre_solicitante": datos_crudos.get("nombre_solicitante", ""),
            "cuit_receptor": datos_crudos.get("cuit_receptor", ""),
            "nombre_receptor": datos_crudos.get("nombre_receptor", ""),
            "condicion_iva": datos_crudos.get("condicion_iva", ""),
            "email_envio_factura": datos_crudos.get("email_envio_factura", ""),
            "detalle_factura": datos_crudos.get("detalle_factura", ""),
            "importe_factura": datos_crudos.get("importe_factura", ""),
            "producto_servicio": datos_crudos.get("producto_servicio", ""),
            "centro_costo": datos_crudos.get("centro_costo", ""),
            "modalidad_cobro": datos_crudos.get("modalidad_cobro", ""),
            "observaciones": datos_crudos.get("observaciones", ""),
        }
        try:
            importe = Decimal(datos_presentacion["importe_factura"]).quantize(_DOS_DECIMALES)
        except InvalidOperation:
            importe = Decimal("0.00")
        nombre_rec = datos_presentacion["nombre_receptor"]
        cuit_rec = datos_presentacion["cuit_receptor"]
        token_fila = derivar_token_fila(actor, lote_uuid, num_fila)

        try:
            solicitud = presentar_solicitud_facturacion(
                actor=actor,
                datos=datos_presentacion,
                token_presentacion=token_fila,
            )
        except PresentacionDuplicadaError:
            duplicadas += 1
            items.append(
                ItemResultadoImportacion(
                    numero_fila=num_fila,
                    estado=RESULTADO_DUPLICADA,
                    mensaje="Esta fila ya había sido importada en una confirmación previa.",
                    nombre_receptor=nombre_rec,
                    cuit_receptor=cuit_rec,
                    importe_factura=importe,
                )
            )
            continue
        except MoraFacturacionError as exc:
            errores += 1
            items.append(
                ItemResultadoImportacion(
                    numero_fila=num_fila,
                    estado=RESULTADO_ERROR,
                    mensaje=" ".join(str(m) for m in exc.messages) or str(exc),
                    nombre_receptor=nombre_rec,
                    cuit_receptor=cuit_rec,
                    importe_factura=importe,
                )
            )
            continue
        except PermissionDenied as exc:
            errores += 1
            items.append(
                ItemResultadoImportacion(
                    numero_fila=num_fila,
                    estado=RESULTADO_ERROR,
                    mensaje=(
                        str(exc)
                        or "La cuenta quedó bloqueada para presentar nuevas solicitudes."
                    ),
                    nombre_receptor=nombre_rec,
                    cuit_receptor=cuit_rec,
                    importe_factura=importe,
                )
            )
            continue
        except ValidationError as exc:
            errores += 1
            items.append(
                ItemResultadoImportacion(
                    numero_fila=num_fila,
                    estado=RESULTADO_ERROR,
                    mensaje=_aplanar_error_validacion(exc),
                    nombre_receptor=nombre_rec,
                    cuit_receptor=cuit_rec,
                    importe_factura=importe,
                )
            )
            continue

        creadas += 1
        total_ars_creadas += solicitud.importe_factura
        numero_vis = solicitud.pk if ve_todas else solicitud.numero_solicitante
        items.append(
            ItemResultadoImportacion(
                numero_fila=num_fila,
                estado=RESULTADO_CREADA,
                mensaje="Solicitud presentada correctamente.",
                nombre_receptor=solicitud.nombre_receptor,
                cuit_receptor=solicitud.cuit_receptor,
                importe_factura=solicitud.importe_factura,
                solicitud_id=solicitud.pk,
                numero_visible=int(numero_vis),
            )
        )

    return ResultadoImportacion(
        nombre_archivo=nombre_archivo,
        items=tuple(items),
        total_seleccionadas=len(numeros),
        cantidad_creadas=creadas,
        cantidad_duplicadas=duplicadas,
        cantidad_errores=errores,
        total_ars_creadas=total_ars_creadas,
    )
