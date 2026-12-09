"""Incorpora respuestas cerradas a la serie analítica de Facturación."""

import hashlib
import json
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from facturacion.models_historicos import IMPORTE_MAXIMO, RegistroFacturacionHistorica
from gastos.importacion_historica import MAX_ERRORES, texto_analitico
from gastos.lotes_historicos import LotesHistoricos, resumen_previa
from gastos.planillas_historicas import (
    MAX_FILAS,
    columnas,
    decimal_acotado,
    filas_con_datos,
    filas_csv,
    hojas_xlsx,
    leer_archivo,
    momento_historico,
    normalizar,
    valores,
)

# La marca temporal precede a las preguntas, que conservan el orden del formulario.
ENCABEZADOS = {
    "fecha": "Marca temporal",
    "correo": "Correo",
    "presento_comprobante": "¿Usted presentó el comprobante de pago?",
    "solicitante": "Nombre del solicitante",
    "cuit": "CUIT a nombre de quién se factura",
    "destinatario": "Nombre de quién se factura",
    "iva": "Condición ante el IVA",
    "correo_envio": "Mail para enviar la factura",
    "detalle": "Detalle de la factura",
    "importe": "Importe de la factura",
    "producto": "Producto/servicio",
    "centro": "Centro de Costo",
    "medio": "Indicar según corresponda",
    "observaciones": "Observaciones",
    "fecha_comprobante": "Fecha",
    "operacion": "Número de operación",
    "adjunto": "Subir comprobante de transferencia",
}
ALIAS = {
    **{normalizar(etiqueta): clave for clave, etiqueta in ENCABEZADOS.items()},
    "fecha de presentacion": "fecha",
    "direccion de correo electronico": "correo",
    "correo electronico": "correo",
    "fecha del comprobante": "fecha_comprobante",
}
LOTES = LotesHistoricos("FACTURACION", RegistroFacturacionHistorica, bloqueo=2)


def _texto_huella(valor):
    return " ".join(str(valor if valor is not None else "").casefold().split())


def _normalizar_fila(celdas):
    try:
        momento = momento_historico(celdas["fecha"])
        if not 2000 <= momento.year <= 2100:
            raise ValueError
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "Marca temporal inválida. Usá DD/MM/AAAA o AAAA-MM-DD (2000–2100)."
        ) from exc
    try:
        importe = decimal_acotado(
            celdas["importe"], decimales=2, maximo=IMPORTE_MAXIMO, formato_ars=True,
        )
    except ValueError as exc:
        raise ValueError(
            "Importe inválido. Usá un importe positivo en pesos con hasta dos decimales."
        ) from exc

    correo = _texto_huella(celdas["correo"])
    try:
        validate_email(correo)
    except ValidationError:
        correo = ""
    centro = texto_analitico(celdas["centro"], 200)
    huella = {clave: _texto_huella(valor) for clave, valor in celdas.items()}
    huella.update(fecha=momento.isoformat(), importe=str(importe), centro=normalizar(centro))
    if celdas["fecha_comprobante"]:
        try:
            huella["fecha_comprobante"] = momento_historico(
                celdas["fecha_comprobante"]
            ).date().isoformat()
        except (TypeError, ValueError, OverflowError):
            pass
    return {
        "fecha": momento.date().isoformat(),
        "importe": str(importe),
        "centro": centro,
        "correo": correo,
        "huella": hashlib.sha256(json.dumps(huella, sort_keys=True).encode()).hexdigest(),
    }


def _analizar_hojas(hojas, plan):
    orden = {clave: posicion for posicion, clave in enumerate(ENCABEZADOS)}
    for hoja, filas in hojas:
        filas = filas_con_datos(filas)
        primera = next(filas, None)
        if primera is None:
            continue
        try:
            indices = columnas(primera[1], ALIAS, ENCABEZADOS.keys())
            if indices != orden:
                raise ValidationError("El orden de las columnas es incorrecto.")
            if any(_texto_huella(valor) for valor in primera[1][len(ENCABEZADOS):]):
                raise ValidationError("Hay encabezados adicionales.")
        except ValidationError as exc:
            raise ValidationError(
                f"{hoja}: usá los encabezados de Facturación en el orden indicado. "
                f"{exc.messages[0]}"
            ) from exc
        for numero, fila in filas:
            plan["leidas"] += 1
            if plan["leidas"] > MAX_FILAS:
                raise ValidationError(
                    "El archivo supera el límite total de 20.000 filas con datos."
                )
            try:
                if any(_texto_huella(valor) for valor in fila[len(ENCABEZADOS):]):
                    raise ValueError("Hay datos fuera de las columnas de Facturación.")
                plan["filas"].append(_normalizar_fila(valores(fila, indices)))
            except ValueError as exc:
                plan["con_error"] += 1
                if len(plan["errores"]) < MAX_ERRORES:
                    plan["errores"].append(f"{hoja}, fila {numero}: {exc}")


def analizar_archivo(archivo):
    nombre = Path(archivo.name)
    extension = nombre.suffix.lower()
    if extension not in {".csv", ".xlsx"}:
        raise ValidationError("Elegí un archivo CSV o XLSX.")
    datos = leer_archivo(archivo)
    plan = {
        "nombre": texto_analitico(nombre.name, 255),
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
        raise ValidationError("El archivo no tiene filas de Facturación para importar.")
    plan["anios_detectados"] = sorted({int(fila["fecha"][:4]) for fila in plan["filas"]})
    plan["filas"], plan["duplicadas"] = LOTES.filtrar_duplicadas(plan)
    return plan


def confirmar_lote(plan, usuario):
    return LOTES.confirmar(plan, usuario, _preparar_registros)


def contexto_previa(plan):
    return resumen_previa(plan)


def _preparar_registros(lote, filas, fechas):
    return [
        RegistroFacturacionHistorica(
            lote=lote,
            huella_fila=fila["huella"],
            fecha_presentacion=fecha,
            importe_solicitado=Decimal(fila["importe"]),
            centro_costo=fila["centro"],
            correo_solicitante=fila["correo"],
        )
        for fila, fecha in zip(filas, fechas, strict=True)
    ]
