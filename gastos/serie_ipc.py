"""Altas y actualizaciones de la serie mensual de IPC."""

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction

from gastos.models_historicos import IPC_MAXIMO, IndiceIPCMensual
from gastos.planillas_historicas import (
    columnas,
    decimal_acotado,
    filas_con_datos,
    filas_csv,
    leer_archivo,
    normalizar,
    valores,
)

ALIAS = {
    "anio": "anio",
    "mes": "mes",
    "periodo": "periodo",
    "indice nivel": "indice",
    "variacion mensual pct": "variacion",
    "variacion mensual": "variacion",
    "variacion": "variacion",
    "inflacion": "variacion",
    "inflacion mensual": "variacion",
}
ALIAS_INDEC = {
    "codigo": "codigo",
    "region": "region",
    "periodo": "periodo",
    "indice ipc": "indice",
    "v m ipc": "variacion",
}
FUENTE_INDEC = "INDEC · Nivel general nacional (dic. 2016=100)"
VARIACION_MINIMA = Decimal("-99.9999")
VARIACION_MAXIMA = Decimal("9999.9999")
CIEN = Decimal("100")
CUATRO_DECIMALES = Decimal("0.0001")
DOS_DECIMALES = Decimal("0.01")


def periodo_anterior(anio: int, mes: int) -> tuple[int, int]:
    """Devuelve el mes calendario inmediatamente anterior."""
    if mes == 1:
        return (anio - 1, 12)
    return (anio, mes - 1)


def periodo_siguiente(anio: int, mes: int) -> tuple[int, int]:
    """Devuelve el mes calendario inmediatamente posterior."""
    if mes == 12:
        return (anio + 1, 1)
    return (anio, mes + 1)


def variacion_acotada(valor):
    """Parsea una variación mensual porcentual (acepta negativos y coma decimal)."""
    if valor is None:
        return None
    if isinstance(valor, (int, float, Decimal)) and not isinstance(valor, bool):
        texto = str(valor)
    else:
        texto = str(valor).strip()
        if not texto or texto.upper() in {"NA", "N/A", "-", "—"}:
            return None
        if len(texto) > 40:
            raise ValueError("La variación mensual está fuera de rango.")
        texto = texto.removesuffix("%").strip().replace(",", ".")
    if not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]{1,4})?", texto):
        raise ValueError("Usá un porcentaje con hasta cuatro decimales.")
    try:
        numero = Decimal(texto)
    except InvalidOperation as exc:
        raise ValueError("La variación mensual no es válida.") from exc
    if not (VARIACION_MINIMA <= numero <= VARIACION_MAXIMA):
        raise ValueError("La variación mensual está fuera del rango admitido.")
    return numero.quantize(CUATRO_DECIMALES, rounding=ROUND_HALF_UP)


def encadenar_indice(nivel_anterior: Decimal, variacion_pct: Decimal) -> Decimal:
    """Calcula el nuevo nivel del índice a partir del mes anterior y la variación mensual %."""
    factor = Decimal("1") + (variacion_pct / CIEN)
    if factor <= 0:
        raise ValidationError("La inflación mensual tiene que ser mayor a -100 %.")
    nivel = (nivel_anterior * factor).quantize(CUATRO_DECIMALES, rounding=ROUND_HALF_UP)
    if not (Decimal("0") < nivel <= IPC_MAXIMO):
        raise ValidationError("El índice resultante supera el rango admitido.")
    return nivel


def calcular_variacion_mensual(nivel_actual: Decimal, nivel_anterior: Decimal) -> Decimal | None:
    """Deriva la variación porcentual mensual respecto al mes anterior."""
    if not nivel_anterior or nivel_anterior <= 0:
        return None
    variacion = (((nivel_actual / nivel_anterior) - Decimal("1")) * CIEN).quantize(
        DOS_DECIMALES,
        rounding=ROUND_HALF_UP,
    )
    if not (VARIACION_MINIMA <= variacion <= VARIACION_MAXIMA):
        return None
    return variacion


def buscar_nivel_anterior(anio: int, mes: int) -> IndiceIPCMensual | None:
    """Devuelve el registro de IPC del mes inmediatamente anterior si existe."""
    ant_anio, ant_mes = periodo_anterior(anio, mes)
    if ant_anio < 1:
        return None
    return IndiceIPCMensual.objects.filter(anio=ant_anio, mes=ant_mes).first()


def leer_serie_ipc(archivo, *, fuente):
    if not archivo.name.lower().endswith(".csv"):
        raise ValidationError("Elegí un CSV para la serie de IPC.")
    filas = filas_con_datos(filas_csv(leer_archivo(archivo)))
    primera = next(filas, None)
    if primera is None:
        raise ValidationError("El CSV está vacío.")
    oficial = "indice ipc" in {normalizar(str(celda or "")[:100]) for celda in primera[1]}
    if oficial:
        indices = columnas(
            primera[1],
            ALIAS_INDEC,
            {"codigo", "region", "periodo", "indice"},
        )
        fuente = FUENTE_INDEC
    else:
        indices = columnas(primera[1], ALIAS, set())
        claves_tiempo = indices.keys() & {"periodo", "anio", "mes"}
        tiene_tiempo = claves_tiempo == {"periodo"} or claves_tiempo == {"anio", "mes"}
        tiene_valor = "indice" in indices or "variacion" in indices
        if not (tiene_tiempo and tiene_valor):
            raise ValidationError(
                "Usá el CSV del INDEC o un CSV con período e índice (o variación mensual %)."
            )
    solo_variacion = not oficial and "indice" not in indices
    existentes = (
        {
            (a, m): n
            for a, m, n in IndiceIPCMensual.objects.order_by().values_list(
                "anio", "mes", "indice_nivel"
            )
        }
        if solo_variacion
        else {}
    )
    filas_leidas = {}
    for numero, fila in filas:
        celdas = valores(fila, indices)
        if oficial and not (
            str(celdas["codigo"]).strip() == "0"
            and normalizar(str(celdas["region"] or "")[:100]) == "nacional"
        ):
            continue
        try:
            if "periodo" in indices:
                periodo = str(celdas["periodo"] or "").strip()
                if oficial and re.fullmatch(r"[0-9]{6}", periodo):
                    periodo = f"{periodo[:4]}-{periodo[4:]}"
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", periodo):
                    raise ValueError
                anio, mes = map(int, periodo.split("-"))
            else:
                anio, mes = int(celdas["anio"]), int(celdas["mes"])
            if not (1 <= anio <= 9999 and 1 <= mes <= 12):
                raise ValueError
            nivel = (
                decimal_acotado(celdas["indice"], decimales=4, maximo=IPC_MAXIMO)
                if "indice" in indices
                else None
            )
            variacion = (
                variacion_acotada(celdas.get("variacion")) if "variacion" in indices else None
            )
            if solo_variacion and variacion is None:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"Fila {numero}: revisá el período y los valores numéricos de IPC."
            ) from exc
        if (anio, mes) in filas_leidas:
            raise ValidationError(f"Fila {numero}: el período está repetido en el CSV.")
        filas_leidas[(anio, mes)] = (numero, nivel, variacion)
    if not filas_leidas:
        if oficial:
            raise ValidationError("El CSV no incluye el índice general de la región Nacional.")
        raise ValidationError("El CSV no tiene meses para guardar.")
    registros = []
    niveles_acumulados = dict(existentes)
    for anio, mes in sorted(filas_leidas):
        numero, nivel, variacion = filas_leidas[(anio, mes)]
        if nivel is None:
            ant = periodo_anterior(anio, mes)
            nivel_ant = niveles_acumulados.get(ant)
            if nivel_ant is None:
                raise ValidationError(
                    f"Fila {numero}: para calcular {mes:02d}/{anio} desde la variación mensual "
                    f"falta el índice del mes anterior ({ant[1]:02d}/{ant[0]})."
                )
            nivel = encadenar_indice(nivel_ant, variacion)
        niveles_acumulados[(anio, mes)] = nivel
        registros.append(
            IndiceIPCMensual(
                anio=anio,
                mes=mes,
                indice_nivel=nivel,
                variacion_mensual_pct=variacion,
                fuente=fuente,
            )
        )
    return registros


@transaction.atomic
def guardar_serie_ipc(registros, usuario):
    for registro in registros:
        registro.actualizado_por = usuario
    IndiceIPCMensual.objects.bulk_create(
        registros,
        batch_size=1000,
        update_conflicts=True,
        unique_fields=["anio", "mes"],
        update_fields=[
            "indice_nivel",
            "variacion_mensual_pct",
            "fuente",
            "actualizado_por",
            "actualizado_en",
        ],
    )
