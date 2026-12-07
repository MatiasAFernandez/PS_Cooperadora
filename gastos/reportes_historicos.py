"""Serie analítica de solicitudes, con corte por día y ajuste mensual por IPC."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext

from django.db.models import Count, F, Sum
from django.db.models.functions import ExtractMonth, ExtractYear

from gastos.importacion_historica import lotes_activos
from gastos.models import SolicitudGasto
from gastos.models_historicos import IndiceIPCMensual, RegistroGastoHistorico

CERO = Decimal("0")


@dataclass
class Totales:
    nominal: Decimal = CERO
    constante: Decimal = CERO
    cantidad: int = 0

    def sumar(self, nominal, constante, cantidad):
        self.nominal += nominal
        self.constante += constante
        self.cantidad += cantidad


def fuentes_historicas():
    activos = list(lotes_activos().values_list("pk", "fecha_maxima"))
    corte = max((fin for _, fin in activos), default=None)
    historico = RegistroGastoHistorico.objects.filter(lote_id__in=[pk for pk, _ in activos])
    sistema = SolicitudGasto.objects.annotate(
        anio=ExtractYear("fecha_creacion"),
        mes=ExtractMonth("fecha_creacion"),
    )
    anios = set()
    for consulta in (historico, sistema):
        anios.update(consulta.order_by().values_list("anio", flat=True).distinct())
    return corte, historico, sistema, sorted(anios)


def _seleccionar_fuentes(fuente, corte, historico, sistema):
    if fuente == "historico":
        return [(historico, "importe_nominal")]
    if fuente == "sistema":
        return [(sistema, "monto_estimado")]
    if corte is not None:
        historico = historico.filter(fecha__lte=corte)
        sistema = sistema.filter(fecha_creacion__date__gt=corte)
    return [(historico, "importe_nominal"), (sistema, "monto_estimado")]


def _agregados(fuentes, filtros):
    for consulta, campo_monto in fuentes:
        if filtros.get("anio_desde"):
            consulta = consulta.filter(anio__gte=filtros["anio_desde"])
        if filtros.get("anio_hasta"):
            consulta = consulta.filter(anio__lte=filtros["anio_hasta"])
        if filtros.get("excluir"):
            consulta = consulta.exclude(anio__in=filtros["excluir"])
        if filtros.get("centro"):
            consulta = consulta.filter(centro_costo=filtros["centro"])
        yield from (
            consulta.order_by()
            .values(
                "anio",
                "mes",
                "centro_costo_id",
                centro=F("centro_costo__nombre"),
            )
            .annotate(monto=Sum(campo_monto), cantidad=Count("pk"))
        )


def _presentar(grupos, campo, *, disponible, cantidad_total=None):
    filas = []
    mayor = max((getattr(val, campo) for val in grupos.values()), default=CERO)
    for etiqueta, val in grupos.items():
        monto = getattr(val, campo) if disponible else None
        escala = round(100 * monto / mayor, 2) if monto is not None and mayor else 0
        fila = {
            "etiqueta": etiqueta[1] if cantidad_total else etiqueta,
            "monto": monto,
            "cantidad": val.cantidad,
            "escala": escala,
        }
        if cantidad_total:
            fila["participacion"] = round(100 * Decimal(val.cantidad) / cantidad_total, 1)
        filas.append(fila)
    return filas


def contexto_reporte_historico(filtros, *, origen=None):
    corte, historico, sistema, anios = origen if origen is not None else fuentes_historicas()
    fuente = filtros.get("fuente") or "combinada"
    campo = "constante" if filtros.get("moneda") == "constante" else "nominal"
    agregados = list(_agregados(_seleccionar_fuentes(fuente, corte, historico, sistema), filtros))
    periodos = {(f["anio"], f["mes"]) for f in agregados}
    indices = {
        (anio, mes): nivel
        for anio, mes, nivel in IndiceIPCMensual.objects.order_by().values_list(
            "anio",
            "mes",
            "indice_nivel",
        )
    }
    base = max(indices, default=None)
    faltantes = sorted(periodos - indices.keys())
    ipc_completo = bool(periodos and base is not None and not faltantes)
    disponible = campo == "nominal" or ipc_completo
    totales = Totales()
    por_anio = defaultdict(Totales)
    por_periodo = defaultdict(Totales)
    por_mes = defaultdict(Totales)
    por_centro = defaultdict(Totales)
    cantidad_meses = len(periodos)
    # La relación entre índices válidos puede ampliar mucho el importe nominal.
    # Se conservan los centavos durante el ajuste y los acumulados.
    with localcontext(Context(prec=48)):
        for fila in agregados:
            periodo = (fila["anio"], fila["mes"])
            nominal = fila["monto"]
            constante = nominal * indices[base] / indices[periodo] if ipc_completo else CERO
            for acumulado in (
                totales,
                por_anio[periodo[0]],
                por_periodo[periodo],
                por_mes[periodo[1]],
                por_centro[(fila["centro_costo_id"], fila["centro"] or "Sin asignar")],
            ):
                acumulado.sumar(nominal, constante, fila["cantidad"])
        total = getattr(totales, campo) if disponible and cantidad_meses else None
        promedio = total / cantidad_meses if total is not None else None
        referencias = []
        if ipc_completo:
            promedio_real = totales.constante / cantidad_meses
            referencias = [(meses, promedio_real * meses) for meses in (3, 6, 12)]
    centros_ordenados = sorted(
        por_centro,
        key=lambda clave: (-por_centro[clave].cantidad, clave[1].casefold(), clave[0] or 0),
    )
    centros = {clave: por_centro[clave] for clave in centros_ordenados}
    mes_destacado = centro_destacado = None
    if total is not None:
        mes_destacado = max(
            sorted(por_periodo), key=lambda clave: getattr(por_periodo[clave], campo)
        )
        centro_destacado = max(centros, key=lambda clave: getattr(centros[clave], campo))[1]
    return {
        "anios": anios,
        "corte": corte,
        "fuente": fuente,
        "moneda": campo,
        "total": total,
        "promedio": promedio,
        "cantidad": totales.cantidad,
        "cantidad_meses": cantidad_meses,
        "mes_destacado": date(*mes_destacado, 1) if mes_destacado else None,
        "centro_destacado": centro_destacado,
        "base": date(*base, 1) if base else None,
        "faltantes": [date(*periodo, 1) for periodo in faltantes],
        "referencias": referencias,
        "mensual": _presentar(
            {date(2000, mes, 1): por_mes[mes] for mes in sorted(por_mes)},
            campo,
            disponible=disponible,
        ),
        "anual": _presentar(dict(sorted(por_anio.items())), campo, disponible=disponible),
        "centros": _presentar(
            centros,
            campo,
            disponible=disponible,
            cantidad_total=totales.cantidad,
        ),
    }
