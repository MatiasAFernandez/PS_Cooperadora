"""Serie analítica de solicitudes, con corte por día y ajuste mensual por IPC."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Context, Decimal, localcontext

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Count, F, Max, Min, Sum, Value
from django.db.models.functions import Coalesce, ExtractMonth, ExtractYear, NullIf, Trim
from django.utils import timezone

from gastos.importacion_historica import lotes_activos
from gastos.models import EstadoSolicitud, SolicitudGasto
from gastos.models_historicos import IndiceIPCMensual, RegistroGastoHistorico

CERO = Decimal("0")
MESES_CORTOS = (
    "Ene",
    "Feb",
    "Mar",
    "Abr",
    "May",
    "Jun",
    "Jul",
    "Ago",
    "Sep",
    "Oct",
    "Nov",
    "Dic",
)


@dataclass
class Totales:
    nominal: Decimal = CERO
    constante: Decimal = CERO
    cantidad: int = 0
    cantidad_historico: int = 0
    cantidad_sistema: int = 0

    def sumar(self, nominal, constante, cantidad, *, origen=""):
        self.nominal += nominal
        self.constante += constante
        self.cantidad += cantidad
        if origen == "historico":
            self.cantidad_historico += cantidad
        elif origen == "sistema":
            self.cantidad_sistema += cantidad


def resumen_historicos_activos():
    """Resumen ligero O(1) de los lotes históricos activos para enlazar vistas de Reportes."""
    datos = lotes_activos().aggregate(
        lotes=Count("pk"),
        registros=Sum("filas_importadas"),
        fecha_minima=Min("fecha_minima"),
        fecha_maxima=Max("fecha_maxima"),
    )
    if not datos["lotes"]:
        return None
    return {
        "lotes": datos["lotes"],
        "registros": datos["registros"] or 0,
        "fecha_minima": datos["fecha_minima"],
        "fecha_maxima": datos["fecha_maxima"],
    }


def fuentes_historicas():
    activos = list(lotes_activos().values_list("pk", "fecha_maxima"))
    corte = max((fin for _, fin in activos), default=None)
    historico = RegistroGastoHistorico.objects.filter(lote_id__in=[pk for pk, _ in activos])
    sistema = (
        SolicitudGasto.objects.exclude(estado=EstadoSolicitud.RECHAZADA)
        .annotate(
            anio=ExtractYear("fecha_creacion"),
            mes=ExtractMonth("fecha_creacion"),
            importe_vivo=Coalesce("pago_externo__monto_bruto", "monto_estimado"),
        )
    )
    anios = set()
    for consulta in (historico, sistema):
        anios.update(consulta.order_by().values_list("anio", flat=True).distinct())
    return corte, historico, sistema, sorted(anios)


def _seleccionar_fuentes(fuente, corte, historico, sistema):
    if fuente == "historico":
        return [("historico", historico, "importe_nominal")]
    if fuente == "sistema":
        return [("sistema", sistema, "importe_vivo")]
    if corte is not None:
        historico = historico.filter(fecha__lte=corte)
        sistema = sistema.filter(fecha_creacion__date__gt=corte)
    return [
        ("historico", historico, "importe_nominal"),
        ("sistema", sistema, "importe_vivo"),
    ]


def _filtrar_tiempo(consulta, filtros, *, origen=None):
    if filtros.get("anio_desde"):
        consulta = consulta.filter(anio__gte=filtros["anio_desde"])
    if filtros.get("anio_hasta"):
        consulta = consulta.filter(anio__lte=filtros["anio_hasta"])
    if filtros.get("excluir"):
        consulta = consulta.exclude(anio__in=filtros["excluir"])
    fecha_desde = filtros.get("fecha_desde")
    fecha_hasta = filtros.get("fecha_hasta")
    if fecha_desde or fecha_hasta:
        es_historico = (
            origen == "historico"
            if origen is not None
            else consulta.model is RegistroGastoHistorico
        )
        if es_historico:
            if fecha_desde:
                consulta = consulta.filter(fecha__gte=fecha_desde)
            if fecha_hasta:
                consulta = consulta.filter(fecha__lte=fecha_hasta)
        else:
            zona = timezone.get_current_timezone()
            if fecha_desde:
                consulta = consulta.filter(
                    fecha_creacion__gte=timezone.make_aware(
                        datetime.combine(fecha_desde, time.min), zona
                    )
                )
            if fecha_hasta and fecha_hasta < date.max:
                consulta = consulta.filter(
                    fecha_creacion__lt=timezone.make_aware(
                        datetime.combine(fecha_hasta + timedelta(days=1), time.min), zona
                    )
                )
    return consulta


def _meses_calendario_fuentes(fuentes, filtros):
    """Calcula meses calendario efectivos del período (independiente del filtro por centro).

    Evita inflar el promedio anual de áreas esporádicas o meses sin actividad (ej. receso):
    cuenta los 12 meses de cada año intermedio con actividad en las fuentes seleccionadas,
    y los meses cubiertos del primer y último año del rango consultado.
    """
    periodos_fuente = set()
    for origen, consulta, _ in fuentes:
        periodos_fuente.update(
            _filtrar_tiempo(consulta, filtros, origen=origen)
            .order_by()
            .values_list("anio", "mes")
            .distinct()
        )
    if not periodos_fuente:
        return 0
    anios_cubiertos = sorted({anio for anio, _ in periodos_fuente})
    primer_anio, primer_mes = min(periodos_fuente)
    ultimo_anio, ultimo_mes = max(periodos_fuente)
    total_meses = 0
    for anio in anios_cubiertos:
        inicio = primer_mes if anio == primer_anio else 1
        fin = ultimo_mes if anio == ultimo_anio else 12
        total_meses += max(0, fin - inicio + 1)
    return total_meses


def _correo_normalizado(valor):
    if not valor:
        return ""
    correo = str(valor).strip().casefold()
    if not correo or len(correo) > 254:
        return ""
    try:
        validate_email(correo)
    except ValidationError:
        return ""
    return correo


def _agregados(fuentes, filtros):
    for origen, consulta, campo_monto in fuentes:
        consulta = _filtrar_tiempo(consulta, filtros, origen=origen)
        if filtros.get("centro"):
            consulta = consulta.filter(centro_costo=filtros["centro"])
        if origen == "historico":
            consulta = consulta.annotate(correo_origen=F("correo_solicitante"))
        else:
            consulta = consulta.annotate(
                correo_origen=Coalesce(
                    NullIf(Trim("solicitante__cuenta_local__email"), Value("")),
                    NullIf(Trim("solicitante__email"), Value("")),
                    Value(""),
                )
            )
        for fila in (
            consulta.order_by()
            .values(
                "anio",
                "mes",
                "centro_costo_id",
                "correo_origen",
                centro=F("centro_costo__nombre"),
            )
            .annotate(monto=Sum(campo_monto), cantidad=Count("pk"))
        ):
            fila["origen"] = origen
            yield fila


def _monto_corto(valor: Decimal | None) -> str:
    """Etiqueta compacta para columnas verticales (ej. $ 5,1 M / $ 170 k) sin truncar con '...'."""
    if valor is None:
        return "—"
    abs_val = abs(valor)
    signo = "-" if valor < 0 else ""
    if abs_val >= Decimal("1000000000"):
        num = f"{abs_val / Decimal('1000000000'):.1f}".rstrip("0").rstrip(".").replace(".", ",")
        return f"{signo}$ {num} mil M"
    if abs_val >= Decimal("1000000"):
        formato = "{:.0f}" if abs_val >= Decimal("100000000") else "{:.1f}"
        num = formato.format(abs_val / Decimal("1000000")).rstrip("0").rstrip(".").replace(".", ",")
        return f"{signo}$ {num} M"
    if abs_val >= Decimal("1000"):
        num = f"{abs_val / Decimal('1000'):.0f}"
        return f"{signo}$ {num} k"
    return f"{signo}$ {abs_val:.0f}"


def _presentar(grupos, campo, *, disponible, cantidad_total=None, monto_total=None):
    filas = []
    mayor = max((getattr(val, campo) for val in grupos.values()), default=CERO)
    mayor_cantidad = max((val.cantidad for val in grupos.values()), default=0)
    for etiqueta, val in grupos.items():
        monto = getattr(val, campo) if disponible else None
        if disponible:
            escala = round(100 * monto / mayor, 2) if mayor else 0
        else:
            escala = round(100 * Decimal(val.cantidad) / mayor_cantidad, 2) if mayor_cantidad else 0
        fila = {
            "etiqueta": etiqueta[1] if isinstance(etiqueta, tuple) else etiqueta,
            "monto": monto,
            "monto_corto": _monto_corto(monto) if disponible else None,
            "cantidad": val.cantidad,
            "cantidad_historico": val.cantidad_historico,
            "cantidad_sistema": val.cantidad_sistema,
            "escala": escala,
        }
        if cantidad_total:
            fila["participacion"] = round(100 * Decimal(val.cantidad) / cantidad_total, 1)
            if disponible and monto_total and monto_total > 0 and monto is not None:
                fila["participacion_monto"] = round(100 * monto / monto_total, 1)
            else:
                fila["participacion_monto"] = None
        filas.append(fila)
    return filas


def contexto_reporte_historico(filtros, *, origen=None):
    corte, historico, sistema, anios = origen if origen is not None else fuentes_historicas()
    fuente = filtros.get("fuente") or "combinada"
    fuentes_sel = _seleccionar_fuentes(fuente, corte, historico, sistema)
    agregados = list(_agregados(fuentes_sel, filtros))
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

    moneda_pedida = filtros.get("moneda") or ""
    moneda_solicitada = "nominal" if moneda_pedida == "nominal" else "constante"
    if moneda_solicitada == "constante":
        if ipc_completo:
            campo = "constante"
            fallback_nominal = False
        else:
            campo = "nominal"
            fallback_nominal = bool(periodos)
    else:
        campo = "nominal"
        fallback_nominal = False

    disponible = True
    totales = Totales()
    por_anio = defaultdict(Totales)
    por_periodo = defaultdict(Totales)
    por_mes = defaultdict(Totales)
    por_centro = defaultdict(Totales)
    por_correo = defaultdict(Totales)
    cantidad_sin_correo = 0
    cantidad_meses_activos = len(periodos)
    cantidad_meses = (
        max(_meses_calendario_fuentes(fuentes_sel, filtros), cantidad_meses_activos)
        if cantidad_meses_activos
        else 0
    )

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
                acumulado.sumar(nominal, constante, fila["cantidad"], origen=fila["origen"])
            correo = _correo_normalizado(fila.get("correo_origen"))
            if correo:
                por_correo[correo].sumar(
                    nominal, constante, fila["cantidad"], origen=fila["origen"]
                )
            else:
                cantidad_sin_correo += fila["cantidad"]
        total = getattr(totales, campo) if disponible and cantidad_meses else None
        promedio = total / cantidad_meses if total is not None else None
        referencias = []
        if ipc_completo and cantidad_meses:
            promedio_real = totales.constante / cantidad_meses
            referencias = [(meses, promedio_real * meses) for meses in (3, 6, 12)]
        max_anual = (
            max((getattr(val, campo) for val in por_anio.values()), default=CERO)
            if disponible
            else None
        )
        mitad_anual = (max_anual / Decimal("2")) if max_anual else None
        max_anual_cantidad = max((val.cantidad for val in por_anio.values()), default=0)
        max_mensual = (
            max((getattr(val, campo) for val in por_mes.values()), default=CERO)
            if disponible
            else None
        )
        mitad_mensual = (max_mensual / Decimal("2")) if max_mensual else None
        max_mensual_cantidad = max((val.cantidad for val in por_mes.values()), default=0)

    if disponible and total is not None:
        centros_ordenados = sorted(
            por_centro,
            key=lambda clave: (
                -getattr(por_centro[clave], campo),
                -por_centro[clave].cantidad,
                clave[1].casefold(),
                clave[0] or 0,
            ),
        )
    else:
        centros_ordenados = sorted(
            por_centro,
            key=lambda clave: (-por_centro[clave].cantidad, clave[1].casefold(), clave[0] or 0),
        )
    centros = {clave: por_centro[clave] for clave in centros_ordenados}
    if disponible and total is not None:
        correos_ordenados = sorted(
            por_correo,
            key=lambda correo: (
                -getattr(por_correo[correo], campo),
                -por_correo[correo].cantidad,
                correo,
            ),
        )
    else:
        correos_ordenados = sorted(
            por_correo,
            key=lambda correo: (-por_correo[correo].cantidad, correo),
        )
    correos = {correo: por_correo[correo] for correo in correos_ordenados}
    mes_destacado = mes_destacado_monto = centro_destacado = centro_destacado_participacion = None
    if total is not None:
        mes_destacado = max(
            sorted(por_periodo), key=lambda clave: getattr(por_periodo[clave], campo)
        )
        mes_destacado_monto = getattr(por_periodo[mes_destacado], campo)
        centro_clave = centros_ordenados[0]
        centro_destacado = centro_clave[1]
        if total > 0:
            centro_destacado_participacion = round(
                100 * getattr(centros[centro_clave], campo) / total, 1
            )

    anual_filas = _presentar(dict(sorted(por_anio.items())), campo, disponible=disponible)
    centros_filas = _presentar(
        centros,
        campo,
        disponible=disponible,
        cantidad_total=totales.cantidad,
        monto_total=total,
    )
    correos_filas = _presentar(
        correos,
        campo,
        disponible=disponible,
        cantidad_total=totales.cantidad,
        monto_total=total,
    )
    mensual_filas = _presentar(
        {date(2000, mes, 1): por_mes[mes] for mes in sorted(por_mes)},
        campo,
        disponible=disponible,
    )
    estacionalidad_12 = []
    for mes_num in range(1, 13):
        val = por_mes.get(mes_num, Totales())
        monto_mes = getattr(val, campo) if disponible else None
        if disponible:
            escala_mes = round(100 * monto_mes / max_mensual, 2) if max_mensual else 0
            peso_pct = round(100 * monto_mes / total, 1) if total and total > 0 else CERO
        else:
            escala_mes = (
                round(100 * Decimal(val.cantidad) / max_mensual_cantidad, 2)
                if max_mensual_cantidad
                else 0
            )
            peso_pct = (
                round(100 * Decimal(val.cantidad) / totales.cantidad, 1)
                if totales.cantidad
                else CERO
            )
        estacionalidad_12.append(
            {
                "numero": mes_num,
                "corto": MESES_CORTOS[mes_num - 1],
                "etiqueta": date(2000, mes_num, 1),
                "monto": monto_mes,
                "cantidad": val.cantidad,
                "escala": escala_mes,
                "peso_pct": peso_pct,
            }
        )

    promedio_solicitudes_mes = (
        round(Decimal(totales.cantidad) / cantidad_meses, 1) if cantidad_meses else None
    )

    return {
        "anios": anios,
        "corte": corte,
        "fuente": fuente,
        "moneda": campo,
        "moneda_solicitada": moneda_solicitada,
        "fallback_nominal": fallback_nominal,
        "moneda_por_defecto_constante": not moneda_pedida and campo == "constante",
        "disponible": disponible,
        "total": total,
        "promedio": promedio,
        "promedio_solicitudes_mes": promedio_solicitudes_mes,
        "cantidad": totales.cantidad,
        "cantidad_historico": totales.cantidad_historico,
        "cantidad_sistema": totales.cantidad_sistema,
        "cantidad_meses": cantidad_meses,
        "cantidad_meses_activos": cantidad_meses_activos,
        "mes_destacado": date(*mes_destacado, 1) if mes_destacado else None,
        "mes_destacado_monto": mes_destacado_monto,
        "centro_destacado": centro_destacado,
        "centro_destacado_participacion": centro_destacado_participacion,
        "base": date(*base, 1) if base else None,
        "faltantes": [date(*periodo, 1) for periodo in faltantes],
        "referencias": referencias,
        "max_anual": max_anual,
        "mitad_anual": mitad_anual,
        "max_anual_cantidad": max_anual_cantidad,
        "max_mensual": max_mensual,
        "mitad_mensual": mitad_mensual,
        "max_mensual_cantidad": max_mensual_cantidad,
        "mensual": mensual_filas,
        "estacionalidad_12": estacionalidad_12,
        "anual": anual_filas,
        "centros": centros_filas,
        "centros_top": centros_filas[:6],
        "correos": correos_filas,
        "correos_top": correos_filas[:6],
        "cantidad_sin_correo": cantidad_sin_correo,
    }
