"""Ingesta y cambios de estado de lotes históricos de Gastos."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from pathlib import Path

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone

from gastos.catalogos_oficiales import CENTROS_COSTO_OFICIALES, PALABRAS_CLAVE_CENTROS_COSTO
from gastos.models import CentroCosto
from gastos.models_historicos import (
    IMPORTE_MAXIMO,
    LoteImportacionHistorica,
    RegistroGastoHistorico,
)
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
}
MAX_ERRORES = 20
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


def _texto(valor, maximo, reservados=()):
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
        "centro": _texto(celdas.get("centro"), 200, reservados),
        "concepto": _texto(celdas.get("concepto"), 255, reservados),
        "estado": _texto(celdas.get("estado"), 64, reservados),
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
        "nombre": _texto(nombre, 255),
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
    plan["filas"], plan["duplicadas"] = _filtrar_duplicadas(plan)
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


def lotes_gastos():
    return LoteImportacionHistorica.objects.filter(circuito="GASTO")


def lotes_activos():
    return lotes_gastos().filter(estado=LoteImportacionHistorica.Estado.ACTIVO)


def _filtrar_duplicadas(plan):
    activos = lotes_activos()
    if activos.filter(sha256_archivo=plan["sha256"]).exists():
        return [], len(plan["filas"])
    candidatas = {fila["huella"] for fila in plan["filas"]}
    vistas = set(
        RegistroGastoHistorico.objects.filter(
            lote__in=activos,
            huella_fila__in=candidatas,
        ).values_list("huella_fila", flat=True)
    )
    validas = []
    for fila in plan["filas"]:
        if fila["huella"] not in vistas:
            vistas.add(fila["huella"])
            validas.append(fila)
    return validas, len(plan["filas"]) - len(validas)


def contexto_previa(plan):
    sin_asignar = Counter(
        fila["centro"] or "Sin centro informado"
        for fila in plan["filas"]
        if fila["centro_id"] is None
    )
    muestra = [
        dict(
            fila,
            fecha=date.fromisoformat(fila["fecha"]),
            importe=Decimal(fila["importe"]),
        )
        for fila in plan["filas"][:5]
    ]
    return {
        "archivo": plan["nombre"],
        "leidas": plan["leidas"],
        "validas": len(plan["filas"]),
        "duplicadas": plan["duplicadas"],
        "con_error": plan["con_error"],
        "errores": plan["errores"],
        "anios": plan["anios_detectados"],
        "muestra": muestra,
        "sin_asignar": sin_asignar.most_common(20),
        "cantidad_sin_asignar": sin_asignar.total(),
    }


def _serializar_cambios_en_lotes():
    # Las huellas activas dependen del estado de otra tabla. Todas las transiciones
    # y confirmaciones comparten un bloqueo de transacción para ese circuito.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [105335, 1])


@transaction.atomic
def confirmar_lote(plan, usuario):
    _serializar_cambios_en_lotes()
    filas, duplicadas_nuevas = _filtrar_duplicadas(plan)
    if not filas:
        raise ValidationError("Ya se importaron los registros válidos de esta vista previa.")
    fechas = [date.fromisoformat(fila["fecha"]) for fila in filas]
    ids_centros = {fila["centro_id"] for fila in filas if fila["centro_id"] is not None}
    centros = CentroCosto.objects.in_bulk(ids_centros)
    lote = LoteImportacionHistorica.objects.create(
        nombre_archivo=plan["nombre"],
        sha256_archivo=plan["sha256"],
        fecha_minima=min(fechas),
        fecha_maxima=max(fechas),
        filas_leidas=plan["leidas"],
        filas_importadas=len(filas),
        filas_duplicadas=plan["duplicadas"] + duplicadas_nuevas,
        filas_error=plan["con_error"],
        resumen_errores=plan["errores"],
        importado_por=usuario,
    )
    RegistroGastoHistorico.objects.bulk_create(
        [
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
            )
            for fila, fecha in zip(filas, fechas, strict=True)
        ],
        batch_size=1000,
    )
    return lote


@transaction.atomic
def cambiar_estado_lote(pk, *, activar, usuario):
    _serializar_cambios_en_lotes()
    lote = lotes_gastos().get(pk=pk)
    estados = LoteImportacionHistorica.Estado
    destino = estados.ACTIVO if activar else estados.ANULADO
    if lote.estado == destino:
        return False
    if activar:
        activos = lotes_activos()
        if activos.filter(sha256_archivo=lote.sha256_archivo).exists() or (
            RegistroGastoHistorico.objects.filter(
                lote__in=activos,
                huella_fila__in=lote.registros.values("huella_fila"),
            ).exists()
        ):
            raise ValidationError("El lote se superpone con otra importación activa.")
        lote.reactivado_por = usuario
        lote.reactivado_en = timezone.now()
        campos = ["reactivado_por", "reactivado_en"]
    else:
        lote.anulado_por = usuario
        lote.anulado_en = timezone.now()
        campos = ["anulado_por", "anulado_en"]
    lote.estado = destino
    lote.save(update_fields=["estado", *campos])
    return True
