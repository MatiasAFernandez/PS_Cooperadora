"""Altas y actualizaciones de la serie mensual de IPC."""

import re

from django.core.exceptions import ValidationError
from django.db import transaction

from gastos.models_historicos import IPC_MAXIMO, IndiceIPCMensual
from gastos.planillas_historicas import (
    columnas,
    decimal_acotado,
    filas_con_datos,
    filas_csv,
    leer_archivo,
    valores,
)

ALIAS = {"anio": "anio", "mes": "mes", "periodo": "periodo", "indice nivel": "indice"}


def leer_serie_ipc(archivo, *, fuente):
    if not archivo.name.lower().endswith(".csv"):
        raise ValidationError("Elegí un CSV para la serie de IPC.")
    filas = filas_con_datos(filas_csv(leer_archivo(archivo)))
    primera = next(filas, None)
    if primera is None:
        raise ValidationError("El CSV está vacío.")
    indices = columnas(primera[1], ALIAS, {"indice"})
    if indices.keys() not in ({"periodo", "indice"}, {"anio", "mes", "indice"}):
        raise ValidationError("Usá las columnas periodo,indice_nivel o anio,mes,indice_nivel.")
    registros = {}
    for numero, fila in filas:
        celdas = valores(fila, indices)
        try:
            if "periodo" in indices:
                periodo = str(celdas["periodo"] or "").strip()
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", periodo):
                    raise ValueError
                anio, mes = map(int, periodo.split("-"))
            else:
                anio, mes = int(celdas["anio"]), int(celdas["mes"])
            if not (1 <= anio <= 9999 and 1 <= mes <= 12):
                raise ValueError
            nivel = decimal_acotado(celdas["indice"], decimales=4, maximo=IPC_MAXIMO)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"Fila {numero}: revisá el período y el índice positivo."
            ) from exc
        if (anio, mes) in registros:
            raise ValidationError(f"Fila {numero}: el período está repetido en el CSV.")
        registros[(anio, mes)] = IndiceIPCMensual(
            anio=anio,
            mes=mes,
            indice_nivel=nivel,
            fuente=fuente,
        )
    if not registros:
        raise ValidationError("El CSV no tiene meses para guardar.")
    return [registros[periodo] for periodo in sorted(registros)]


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
