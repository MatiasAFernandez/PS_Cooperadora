"""Ingesta y cambios de estado de lotes históricos de Gastos."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from gastos.catalogos_oficiales import CENTROS_COSTO_OFICIALES, PALABRAS_CLAVE_CENTROS_COSTO
from gastos.lotes_historicos import LotesHistoricos, resumen_previa
from gastos.models import CentroCosto
from gastos.models_historicos import IMPORTE_MAXIMO, RegistroGastoHistorico
from gastos.planillas_historicas import (
    MAX_FILAS,
    columnas,
    decimal_acotado,
    fecha_historica,
    filas_con_datos,
    filas_csv,
    hojas_xlsx,
    leer_archivo,
    normalizar,
    valores,
)

ALIAS = {
    "marca temporal": "fecha",
    "fecha": "fecha",
    "fecha de solicitud": "fecha",
    "importe": "importe",
    "monto": "importe",
    "importe solicitado": "importe",
    "monto solicitado": "importe",
    "centro de costo": "centro",
    "area": "centro",
    "centro costo": "centro",
    "observaciones": "concepto",
    "concepto": "concepto",
    "descripcion": "concepto",
    "estado": "estado",
    "correo": "correo",
    "correo electronico": "correo",
    "direccion de correo electronico": "correo",
    "email": "correo",
    "mail": "correo",
    "correo solicitante": "correo",
    "correo del solicitante": "correo",
}
MAX_ERRORES = 20
LOTES = LotesHistoricos("GASTO", RegistroGastoHistorico, bloqueo=1)
_MAX_DATO_RESERVADO = 320
_CABECERAS_RESERVADAS = {"alias", "cbu", "cvu", "correo", "email", "mail", "cuit", "cuil"}
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[\w.-]{1,253}\.[a-zA-Z]{2,63}(?![\w-])")
_NUMERO_BANCARIO = re.compile(r"(?<!\d)(?:\d[ .-]?){21}\d(?!\d)")
_ALIAS_BANCARIO = re.compile(r"""\b(?:alias|cbu|cvu)\s*[:=]?\s*['"]?[\w.-]+""", re.IGNORECASE)
_CENTROS_OFICIALES = {
    normalizar(nombre): codigo
    for codigo, etiqueta in CENTROS_COSTO_OFICIALES
    for nombre in (codigo, etiqueta)
}
_SINONIMOS = {
    codigo: set(normalizar(texto).split()) for codigo, texto in PALABRAS_CLAVE_CENTROS_COSTO.items()
}


def texto_analitico(valor, maximo, reservados=()):
    bruto = str(valor if valor is not None else "")
    limite = maximo + _MAX_DATO_RESERVADO
    texto = bruto[:limite]
    if len(bruto) > limite and not bruto[limite].isspace():
        # Evita conservar una fracción del último token al acotar celdas de Excel.
        texto = " ".join(texto.rsplit(maxsplit=1)[:-1])
    texto = " ".join(texto.replace("\0", " ").split())
    for reservado in reservados:
        texto = re.sub(re.escape(reservado), "[reservado]", texto, flags=re.IGNORECASE)
    texto = _EMAIL.sub("[reservado]", texto)
    texto = _NUMERO_BANCARIO.sub("[reservado]", texto)
    return _ALIAS_BANCARIO.sub("[reservado]", texto)[:maximo]


def _codigo_oficial(clave):
    if clave in _CENTROS_OFICIALES:
        return _CENTROS_OFICIALES[clave]
    palabras = set(clave.split()) - {"de", "del", "la", "y"}
    if not palabras:
        return None
    candidatos = [codigo for codigo, sinonimos in _SINONIMOS.items() if palabras <= sinonimos]
    return candidatos[0] if len(candidatos) == 1 else None


def _centros_por_origen(origenes):
    centros = list(CentroCosto.objects.all())
    por_codigo = {c.codigo: c for c in centros}
    por_nombre = defaultdict(list)
    for centro in centros:
        por_nombre[normalizar(centro.nombre)].append(centro)
    mapeo = {}
    for origen in origenes:
        if not origen:
            continue
        clave = normalizar(origen)
        exactos = por_nombre.get(clave, [])
        centro = exactos[0] if len(exactos) == 1 else por_codigo.get(_codigo_oficial(clave))
        if centro is not None:
            mapeo[origen] = centro
    return mapeo


def _correo_normalizado(valor):
    if valor is None:
        return ""
    correo = str(valor).strip().casefold()
    if not correo or len(correo) > 254:
        return ""
    try:
        validate_email(correo)
    except ValidationError:
        return ""
    return correo


def _normalizar_fila(celdas, reservados):
    try:
        fecha = fecha_historica(celdas["fecha"])
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Fecha inválida. Usá DD/MM/AAAA o AAAA-MM-DD.") from exc
    try:
        importe = decimal_acotado(
            celdas["importe"],
            decimales=2,
            maximo=IMPORTE_MAXIMO,
            formato_ars=True,
        )
    except ValueError as exc:
        raise ValueError(
            "Importe inválido. Usá pesos, hasta dos decimales y un valor positivo."
        ) from exc
    return {
        "fecha": fecha.isoformat(),
        "importe": str(importe),
        "centro": texto_analitico(celdas.get("centro"), 200, reservados),
        "concepto": texto_analitico(celdas.get("concepto"), 255, reservados),
        "estado": texto_analitico(celdas.get("estado"), 64, reservados),
        "correo": _correo_normalizado(celdas.get("correo")),
    }


def _asignar_centros_y_huellas(filas):
    mapeo = _centros_por_origen({fila["centro"] for fila in filas})
    for fila in filas:
        centro = mapeo.get(fila["centro"])
        if centro is not None:
            identidad_centro = ("catalogo", centro.codigo)
        else:
            origen = normalizar(fila["centro"])
            codigo = _codigo_oficial(origen)
            identidad_centro = ("catalogo", codigo) if codigo else ("origen", origen)
        clave = [fila["fecha"], fila["importe"], identidad_centro, normalizar(fila["concepto"])]
        fila["huella"] = hashlib.sha256(json.dumps(clave, ensure_ascii=False).encode()).hexdigest()
        fila["centro_id"] = centro.pk if centro is not None else None
        fila["centro_mapeado"] = centro.nombre if centro is not None else ""


def analizar_archivo(archivo):
    datos = leer_archivo(archivo)
    nombre = Path(archivo.name).name
    extension = Path(nombre).suffix.lower()
    if extension not in {".csv", ".xlsx"}:
        raise ValidationError("Elegí un archivo CSV o XLSX.")
    plan = {
        "nombre": texto_analitico(nombre, 255),
        "sha256": hashlib.sha256(datos).hexdigest(),
        "leidas": 0,
        "con_error": 0,
        "errores": [],
        "filas": [],
    }
    origen = hojas_xlsx(datos) if extension == ".xlsx" else nullcontext([("CSV", filas_csv(datos))])
    with origen as hojas:
        _analizar_hojas(hojas, plan)
    if not plan["leidas"]:
        raise ValidationError("El archivo no tiene filas de gastos para importar.")
    plan["anios_detectados"] = sorted({int(fila["fecha"][:4]) for fila in plan["filas"]})
    _asignar_centros_y_huellas(plan["filas"])
    plan["filas"], plan["duplicadas"] = LOTES.filtrar_duplicadas(plan)
    return plan


def _analizar_hojas(hojas, plan):
    for hoja, filas in hojas:
        filas = filas_con_datos(filas)
        primera = next(filas, None)
        if primera is None:
            continue
        try:
            indices = columnas(primera[1], ALIAS, {"fecha", "importe"})
        except ValidationError as exc:
            raise ValidationError(
                f"{hoja}: verificá los encabezados de fecha e importe. {exc.messages[0]}"
            ) from exc
        columnas_reservadas = [
            i
            for i, celda in enumerate(primera[1])
            if _CABECERAS_RESERVADAS.intersection(normalizar(str(celda or "")[:100]).split())
        ]
        for numero, fila in filas:
            plan["leidas"] += 1
            if plan["leidas"] > MAX_FILAS:
                raise ValidationError(
                    "El archivo supera el límite total de 20.000 filas con datos."
                )
            try:
                reservados = {
                    " ".join(str(fila[i]).split())
                    for i in columnas_reservadas
                    if i < len(fila) and fila[i] and len(str(fila[i])) <= _MAX_DATO_RESERVADO
                }
                reservados = sorted((r for r in reservados if len(r) >= 6), key=len, reverse=True)
                plan["filas"].append(_normalizar_fila(valores(fila, indices), reservados))
            except ValueError as exc:
                plan["con_error"] += 1
                if len(plan["errores"]) < MAX_ERRORES:
                    plan["errores"].append(f"{hoja}, fila {numero}: {exc}")


def lotes_activos():
    return LOTES.activos()


def contexto_previa(plan):
    sin_asignar = Counter(
        fila["centro"] or "Sin centro informado"
        for fila in plan["filas"]
        if fila["centro_id"] is None
    )
    return dict(
        resumen_previa(plan),
        sin_asignar=sin_asignar.most_common(20),
        cantidad_sin_asignar=sin_asignar.total(),
    )


def confirmar_lote(plan, usuario):
    return LOTES.confirmar(plan, usuario, _preparar_registros)


def _preparar_registros(lote, filas, fechas):
    ids_centros = {fila["centro_id"] for fila in filas if fila["centro_id"] is not None}
    centros = CentroCosto.objects.in_bulk(ids_centros)
    return [
        RegistroGastoHistorico(
            lote=lote,
            huella_fila=fila["huella"],
            fecha=fecha,
            anio=fecha.year,
            mes=fecha.month,
            importe_nominal=Decimal(fila["importe"]),
            centro_costo=centros.get(fila["centro_id"]),
            centro_costo_origen=fila["centro"],
            concepto_resumen=fila["concepto"],
            estado_origen=fila["estado"],
            correo_solicitante=fila.get("correo", ""),
        )
        for fila, fecha in zip(filas, fechas, strict=True)
    ]


def cambiar_estado_lote(pk, *, activar, usuario):
    return LOTES.cambiar_estado(pk, activar=activar, usuario=usuario)
