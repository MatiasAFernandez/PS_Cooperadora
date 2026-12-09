"""Lectura acotada de CSV y XLSX para históricos e IPC."""

import csv
import re
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
from unicodedata import category, normalize
from zipfile import BadZipFile, ZipFile
from zlib import error as ErrorCompresion

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError
from django.core.exceptions import ValidationError
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

MAX_ARCHIVO = 5 * 1024 * 1024
MAX_XLSX_EXPANDIDO = 32 * 1024 * 1024
MAX_FILAS = 20000
MAX_COLUMNAS = 80


def normalizar(texto):
    sin_tildes = "".join(c for c in normalize("NFD", texto.casefold()) if category(c) != "Mn")
    return " ".join(re.findall(r"[^\W_]+", sin_tildes))


def leer_archivo(archivo):
    datos = archivo.read(MAX_ARCHIVO + 1)
    if not datos:
        raise ValidationError("El archivo está vacío.")
    if len(datos) > MAX_ARCHIVO:
        raise ValidationError("El archivo supera el límite de 5 MiB.")
    return datos


def filas_csv(datos):
    try:
        texto = datos.decode("utf-8-sig")
    except UnicodeDecodeError:
        texto = datos.decode("latin-1")
    if "\0" in texto:
        raise ValidationError("El archivo no contiene texto CSV válido.")
    encabezado = next((linea for linea in StringIO(texto) if linea.strip()), "")
    try:
        separador = max(
            (",", ";"),
            key=lambda sep: len(next(csv.reader([encabezado], delimiter=sep), [])),
        )
        yield from csv.reader(StringIO(texto, newline=""), delimiter=separador, strict=True)
    except csv.Error as exc:
        raise ValidationError("Revisá el separador y las comillas del CSV.") from exc


@contextmanager
def hojas_xlsx(datos):
    try:
        with ZipFile(BytesIO(datos)) as paquete:
            entradas = paquete.infolist()
            if len(entradas) > 512 or sum(p.file_size for p in entradas) > MAX_XLSX_EXPANDIDO:
                raise ValidationError("El tamaño interno del XLSX supera el límite.")
        libro = load_workbook(BytesIO(datos), read_only=True, data_only=True, keep_links=False)
        try:
            hojas = libro.worksheets
            for hoja in hojas:
                # Las dimensiones declaradas pueden omitir filas que existen en el archivo.
                hoja.reset_dimensions()
            yield ((f"Hoja {numero}", hoja.values) for numero, hoja in enumerate(hojas, 1))
        finally:
            libro.close()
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
        raise ValidationError("El XLSX está dañado o usa un formato incompatible.") from exc


def filas_con_datos(filas):
    for numero, fila in enumerate(filas, 1):
        if numero > MAX_FILAS + 1:
            raise ValidationError("Cada hoja admite hasta 20.000 filas más el encabezado.")
        if len(fila) > MAX_COLUMNAS:
            raise ValidationError("El archivo supera el límite de 80 columnas.")
        if any(
            valor is not None and (not isinstance(valor, str) or len(valor) > 100 or valor.strip())
            for valor in fila
        ):
            yield numero, fila


def columnas(fila, aliases, requeridas):
    indices = {}
    for posicion, valor in enumerate(fila):
        clave = aliases.get(normalizar(str(valor or "")[:100]))
        if clave is None:
            continue
        if clave in indices:
            raise ValidationError("Hay encabezados repetidos para un mismo campo.")
        indices[clave] = posicion
    if not requeridas <= indices.keys():
        raise ValidationError("Faltan encabezados obligatorios.")
    return indices


def valores(fila, indices):
    return {clave: fila[pos] if pos < len(fila) else None for clave, pos in indices.items()}


def fecha_historica(valor):
    return momento_historico(valor).date()


def momento_historico(valor):
    if isinstance(valor, datetime):
        return valor
    if isinstance(valor, date):
        return datetime.combine(valor, datetime.min.time())
    texto = str(valor or "")
    if len(texto) > 80:
        raise ValueError("Fecha inválida. Usá DD/MM/AAAA o AAAA-MM-DD.")
    texto = texto.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ].+)?", texto):
        return datetime.fromisoformat(texto)
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:\s+(\d{1,2}:\d{2}(?::\d{2})?))?", texto)
    if match:
        dia, mes, anio, hora = match.groups()
        dia = date(int(anio), int(mes), int(dia))
        tiempo = datetime.min.time()
        if hora:
            formato = "%H:%M:%S" if hora.count(":") == 2 else "%H:%M"
            tiempo = datetime.strptime(hora, formato).time()
        return datetime.combine(dia, tiempo)
    raise ValueError("Fecha inválida. Usá DD/MM/AAAA o AAAA-MM-DD.")


def decimal_acotado(valor, *, decimales, maximo, formato_ars=False):
    if isinstance(valor, (int, float, Decimal)) and not isinstance(valor, bool):
        texto = str(valor)
    else:
        texto = str(valor or "")
        if len(texto) > 80:
            raise ValueError("El número está fuera del rango admitido.")
        texto = texto.strip()
        if formato_ars:
            texto = texto.removeprefix("$").strip()
            if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?", texto):
                texto = texto.replace(".", "")
        texto = texto.replace(",", ".")
    if not re.fullmatch(rf"[0-9]+(?:\.[0-9]{{1,{decimales}}})?", texto):
        raise ValueError("Usá un número positivo con la cantidad de decimales admitida.")
    try:
        numero = Decimal(texto)
        if 0 < numero <= maximo:
            return numero.quantize(Decimal(1).scaleb(-decimales))
    except InvalidOperation:
        pass
    raise ValueError("El número está fuera del rango admitido.")
