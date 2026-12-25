"""Servicio y DTOs de agregación del Reporte Directivo Cuatrimestral (GAST-R08)."""

from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce, ExtractYear, Lower
from django.utils import timezone

from gastos.models import (
    CentroCosto,
    EstadoSolicitud,
    PagoExterno,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.queries import compras_directas_con_deuda_documental

CERO = Decimal("0.00")
CIEN = Decimal("100.00")
CENTAVO_PORCENTUAL = Decimal("0.01")
CORTE_ANIO = "ANIO"
CORTES_REPORTE = frozenset({"ANIO", "C1", "C2", "C3", "MES_ANT"})
MODALIDAD_COMPRA_DIRECTA = TipoFlujoGasto.COMPRA_DIRECTA.value
MODALIDAD_REINTEGRO = TipoFlujoGasto.REINTEGRO.value
MESES_ES = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)


def _condicion_compromiso() -> Q:
    """Solicitud aceptada que todavía no tiene pago registrado."""
    return Q(
        estado=EstadoSolicitud.ACEPTADA,
        pago_externo__isnull=True,
    )


@dataclass(frozen=True)
class MetricasCuatrimestreDTO:
    """Métricas consolidadas para un cuatrimestre del año calendario."""

    cuatrimestre: int
    etiqueta: str
    fecha_inicio: date
    fecha_fin: date
    cantidad_solicitudes: int
    monto_solicitado: Decimal
    cantidad_pagos: int
    monto_erogado_bruto: Decimal
    monto_retencion_atp: Decimal
    monto_neto_transferido: Decimal
    porcentaje_bruto_grafico: Decimal = CERO
    porcentaje_atp_grafico: Decimal = CERO


@dataclass(frozen=True)
class MetricasCentroCostoDTO:
    """Métricas acumuladas para un Centro de Costo institucional o fila sin asignar."""

    centro_costo_id: int | None
    codigo: str
    nombre: str
    activo: bool
    cantidad_solicitudes: int
    monto_solicitado: Decimal
    cantidad_pagos: int
    monto_erogado_bruto: Decimal
    monto_retencion_atp: Decimal
    monto_neto_transferido: Decimal
    cantidad_comprometida: int = 0
    monto_comprometido: Decimal = CERO
    porcentaje_gasto: Decimal = CERO
    porcentaje_bruto_grafico: Decimal = CERO
    porcentaje_atp_grafico: Decimal = CERO


@dataclass(frozen=True)
class MetricasModalidadGastoDTO:
    """Actividad y participación de una modalidad en el bruto del período."""

    codigo: str
    nombre: str
    cantidad_solicitudes: int
    monto_solicitado: Decimal
    cantidad_comprometida: int
    monto_comprometido: Decimal
    cantidad_pagos: int
    monto_erogado_bruto: Decimal
    monto_retencion_atp: Decimal
    monto_neto_transferido: Decimal
    porcentaje_gasto: Decimal
    porcentaje_bruto_grafico: Decimal
    porcentaje_atp_grafico: Decimal


@dataclass(frozen=True)
class TotalesReporteDTO:
    """Métricas globales agregadas para el corte y la modalidad indicados."""

    cantidad_solicitudes: int
    monto_solicitado: Decimal
    cantidad_pagos: int
    monto_erogado_bruto: Decimal
    monto_retencion_atp: Decimal
    monto_neto_transferido: Decimal
    cantidad_comprometida: int = 0
    monto_comprometido: Decimal = CERO
    porcentaje_gasto: Decimal = CERO
    cantidad_pagos_atp: int = 0


@dataclass(frozen=True)
class ReporteCuatrimestralDTO:
    """DTO integral del reporte cuatrimestral directivo."""

    anio: int
    anios_disponibles: tuple[int, ...]
    cuatrimestres: tuple[MetricasCuatrimestreDTO, ...]
    centros_costo: tuple[MetricasCentroCostoDTO, ...]
    totales: TotalesReporteDTO
    corte: str = CORTE_ANIO
    modalidad: str = ""
    periodo_label: str = ""
    modalidades: tuple[MetricasModalidadGastoDTO, ...] = ()


@dataclass
class _AcumuladoGasto:
    """Suma las filas agrupadas por centro y flujo en cada uno de los dos desgloses."""

    cantidad_solicitudes: int = 0
    monto_solicitado: Decimal = CERO
    cantidad_comprometida: int = 0
    monto_comprometido: Decimal = CERO
    cantidad_pagos: int = 0
    monto_erogado_bruto: Decimal = CERO
    monto_retencion_atp: Decimal = CERO
    monto_neto_transferido: Decimal = CERO

    def metricas(self, porcentaje_gasto: Decimal, max_bruto: Decimal) -> dict[str, Any]:
        return {
            **asdict(self),
            "porcentaje_gasto": porcentaje_gasto,
            "porcentaje_bruto_grafico": _porcentaje_grafico(self.monto_erogado_bruto, max_bruto),
            "porcentaje_atp_grafico": _porcentaje_grafico(
                self.monto_retencion_atp, self.monto_erogado_bruto
            ),
        }


def obtener_anios_disponibles_gastos() -> tuple[int, ...]:
    """Obtiene los años con actividad registrada en gastos o el año en curso."""
    anio_actual = timezone.localdate().year
    anios_solicitudes = set(
        SolicitudGasto.objects.annotate(y=ExtractYear("fecha_creacion"))
        .order_by()
        .values_list("y", flat=True)
        .distinct()
    )
    anios_pagos = set(
        PagoExterno.objects.annotate(y=ExtractYear("fecha_pago"))
        .order_by()
        .values_list("y", flat=True)
        .distinct()
    )
    todos = {int(y) for y in (anios_solicitudes | anios_pagos | {anio_actual}) if y is not None}
    return tuple(sorted(todos, reverse=True))


def _normalizar_corte(corte: str | None) -> str:
    """Devuelve un corte admitido; un valor ausente o inválido cae en el anual."""
    valor = (corte or "").strip().upper()
    return valor if valor in CORTES_REPORTE else CORTE_ANIO


def _normalizar_modalidad(modalidad: str | None) -> str | None:
    """Devuelve la modalidad admitida o None cuando no corresponde filtrar."""
    valor = (modalidad or "").strip().upper()
    if valor in (MODALIDAD_COMPRA_DIRECTA, MODALIDAD_REINTEGRO):
        return valor
    return None


def _mes_anterior(hoy: date) -> tuple[date, date]:
    """Rango real del mes calendario inmediatamente anterior a ``hoy``."""
    fin = hoy.replace(day=1) - timedelta(days=1)
    inicio = fin.replace(day=1)
    return inicio, fin


def _resolver_anio(
    anio: int | None,
    anios_disponibles: tuple[int, ...],
    *,
    predeterminado: int | None = None,
) -> int:
    """Conserva la selección histórica de año y sus fallbacks defensivos."""
    if anio is not None and anio in anios_disponibles:
        return anio
    if anio is not None and 2000 <= anio <= 2100:
        return anio
    if anio is None and predeterminado is not None:
        return predeterminado
    if anios_disponibles:
        return anios_disponibles[0]
    return timezone.localdate().year


def _resolver_periodo(corte: str, anio: int, hoy: date) -> tuple[date, date, str]:
    """Devuelve inicio, fin y etiqueta legible del corte solicitado.

    ``MES_ANT`` se calcula con el mes calendario anterior real a ``hoy``; el
    año seleccionado sigue rigiendo la serie anual de cuatrimestres.
    """
    if corte == "C1":
        inicio, fin = date(anio, 1, 1), date(anio, 4, 30)
        etiqueta = f"1° Cuatrimestre {anio}"
    elif corte == "C2":
        inicio, fin = date(anio, 5, 1), date(anio, 8, 31)
        etiqueta = f"2° Cuatrimestre {anio}"
    elif corte == "C3":
        inicio, fin = date(anio, 9, 1), date(anio, 12, 31)
        etiqueta = f"3° Cuatrimestre {anio}"
    elif corte == "MES_ANT":
        inicio, fin = _mes_anterior(hoy)
        nombre_mes = MESES_ES[inicio.month - 1].capitalize()
        return (
            inicio,
            fin,
            (
                f"Mes anterior ({nombre_mes} {inicio.year}: "
                f"{inicio:%d/%m/%Y} al {fin:%d/%m/%Y})"
            ),
        )
    else:
        inicio, fin = date(anio, 1, 1), date(anio, 12, 31)
        etiqueta = f"Año completo {anio}"

    return (
        inicio,
        fin,
        f"{etiqueta} ({inicio:%d/%m/%Y} al {fin:%d/%m/%Y})",
    )


def _rango_fecha_creacion_aware(inicio: date, fin: date) -> tuple[datetime, datetime]:
    """Convierte un rango de fechas locales inclusivo en límites aware sargables [inicio, fin+1)."""
    tz = timezone.get_current_timezone()
    inicio_dt = timezone.make_aware(datetime.combine(inicio, time.min), tz)
    fin_exclusivo_dt = timezone.make_aware(
        datetime.combine(fin + timedelta(days=1), time.min),
        tz,
    )
    return inicio_dt, fin_exclusivo_dt


def _agregar_solicitudes(queryset: Any) -> dict[str, Any]:
    """Agrega cantidad, monto solicitado y compromiso sin pago."""
    return queryset.aggregate(
        cantidad=Count("id"),
        monto=Coalesce(Sum("monto_estimado"), CERO),
        cantidad_comprometida=Count(
            "id",
            filter=_condicion_compromiso(),
        ),
        monto_comprometido=Coalesce(
            Sum("monto_estimado", filter=_condicion_compromiso()),
            CERO,
        ),
    )


def _agregar_pagos(queryset: Any) -> dict[str, Any]:
    """Agrega cantidad, bruto, retención ATP, neto y pagos alcanzados por ATP."""
    return queryset.aggregate(
        cantidad=Count("id"),
        bruto=Coalesce(Sum("monto_bruto"), CERO),
        atp=Coalesce(Sum("monto_retencion_atp"), CERO),
        neto=Coalesce(Sum("importe"), CERO),
        cantidad_atp=Count("id", filter=Q(monto_retencion_atp__gt=0)),
    )


def _porcentaje_participacion(parte: Decimal, total: Decimal) -> Decimal:
    """Porcentaje decimal (0–100) de una parte sobre un total."""
    if total <= CERO:
        return CERO
    return (parte / total * CIEN).quantize(
        CENTAVO_PORCENTUAL,
        rounding=ROUND_HALF_UP,
    )


def _porcentaje_grafico(valor: Decimal, maximo: Decimal) -> Decimal:
    """Porcentaje decimal (0–100) relativo al máximo de su serie."""
    if maximo <= CERO:
        return CERO
    porcentaje = (valor / maximo * CIEN).quantize(
        CENTAVO_PORCENTUAL,
        rounding=ROUND_HALF_UP,
    )
    if porcentaje < CERO:
        return CERO
    if porcentaje > CIEN:
        return CIEN
    return porcentaje


def obtener_pendientes_actuales_gastos() -> dict[str, Any]:
    """Recuentos globales al día de pendientes documentales, por modalidad.

    No dependen del período ni del año elegido. ``sin_factura`` cuenta compras
    directas pagadas y abiertas con deuda documental, en plazo o en mora.
    ``sin_atp`` cuenta pagos con retención positiva y constancia pendiente.
    ``monto`` suma el bruto pagado
    en el primer caso y la retención ATP en el segundo; ``por_modalidad``
    desglosa la cantidad.
    """
    sin_factura = compras_directas_con_deuda_documental().aggregate(
        cantidad=Count("id"),
        monto=Coalesce(Sum("pago_externo__monto_bruto"), CERO),
    )
    sin_atp = PagoExterno.objects.filter(
        monto_retencion_atp__gt=CERO,
        constancia_atp__isnull=True,
        solicitud__cierre__isnull=True,
    ).aggregate(
        cantidad=Count("id"),
        monto=Coalesce(Sum("monto_retencion_atp"), CERO),
        cantidad_compra_directa=Count(
            "id",
            filter=Q(solicitud__tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA),
        ),
        cantidad_reintegro=Count(
            "id",
            filter=Q(solicitud__tipo_flujo=TipoFlujoGasto.REINTEGRO),
        ),
    )

    cantidad_sin_factura = sin_factura["cantidad"] or 0
    return {
        "sin_factura": {
            "cantidad": cantidad_sin_factura,
            "monto": sin_factura["monto"] or CERO,
            "por_modalidad": {
                MODALIDAD_COMPRA_DIRECTA: cantidad_sin_factura,
                MODALIDAD_REINTEGRO: 0,
            },
        },
        "sin_atp": {
            "cantidad": sin_atp["cantidad"] or 0,
            "monto": sin_atp["monto"] or CERO,
            "por_modalidad": {
                MODALIDAD_COMPRA_DIRECTA: sin_atp["cantidad_compra_directa"] or 0,
                MODALIDAD_REINTEGRO: sin_atp["cantidad_reintegro"] or 0,
            },
        },
    }


def obtener_reporte_cuatrimestral_gastos(
    anio: int | None = None,
    corte: str | None = None,
    modalidad: str | None = None,
    *,
    centro_costo_id: int | None = None,
) -> ReporteCuatrimestralDTO:
    """Calcula las métricas del corte, modalidad y centro indicados.

    ``reporte.cuatrimestres`` conserva la serie anual (C1–C3) del año elegido
    y aplica los filtros de modalidad y centro. Los totales y los desgloses
    por centro y modalidad también aplican el corte. Sin parámetros el reporte es anual.
    """
    if isinstance(anio, str):
        try:
            anio = int(anio)
        except (TypeError, ValueError):
            anio = None

    anios_disponibles = obtener_anios_disponibles_gastos()
    corte_normalizado = _normalizar_corte(corte)
    modalidad_normalizada = _normalizar_modalidad(modalidad)
    hoy = timezone.localdate()

    anio_predeterminado = None
    if corte_normalizado == "MES_ANT" and anio is None:
        anio_predeterminado = _mes_anterior(hoy)[0].year
    anio_elegido = _resolver_anio(
        anio,
        anios_disponibles,
        predeterminado=anio_predeterminado,
    )
    inicio, fin, periodo_label = _resolver_periodo(
        corte_normalizado,
        anio_elegido,
        hoy,
    )

    solicitudes = SolicitudGasto.objects.all()
    pagos = PagoExterno.objects.all()
    if modalidad_normalizada is not None:
        solicitudes = solicitudes.filter(tipo_flujo=modalidad_normalizada)
        pagos = pagos.filter(solicitud__tipo_flujo=modalidad_normalizada)
    if centro_costo_id is not None:
        solicitudes = solicitudes.filter(centro_costo_id=centro_costo_id)
        pagos = pagos.filter(solicitud__centro_costo_id=centro_costo_id)

    inicio_dt, fin_exclusivo_dt = _rango_fecha_creacion_aware(inicio, fin)
    solicitudes_periodo = solicitudes.filter(
        fecha_creacion__gte=inicio_dt,
        fecha_creacion__lt=fin_exclusivo_dt,
    )
    pagos_periodo = pagos.filter(fecha_pago__range=(inicio, fin))
    solicitudes_agg = _agregar_solicitudes(solicitudes_periodo)
    pagos_agg = _agregar_pagos(pagos_periodo)

    por_centro: defaultdict[int | None, _AcumuladoGasto] = defaultdict(_AcumuladoGasto)
    por_modalidad: defaultdict[str, _AcumuladoGasto] = defaultdict(_AcumuladoGasto)
    for fila in solicitudes_periodo.values("centro_costo", "tipo_flujo").annotate(
        cantidad=Count("id"),
        monto=Coalesce(Sum("monto_estimado"), CERO),
        cantidad_comprometida=Count("id", filter=_condicion_compromiso()),
        monto_comprometido=Coalesce(Sum("monto_estimado", filter=_condicion_compromiso()), CERO),
    ):
        for grupo in (por_centro[fila["centro_costo"]], por_modalidad[fila["tipo_flujo"]]):
            grupo.cantidad_solicitudes += fila["cantidad"]
            grupo.monto_solicitado += fila["monto"]
            grupo.cantidad_comprometida += fila["cantidad_comprometida"]
            grupo.monto_comprometido += fila["monto_comprometido"]

    for fila in pagos_periodo.values("solicitud__centro_costo", "solicitud__tipo_flujo").annotate(
        cantidad=Count("id"),
        bruto=Coalesce(Sum("monto_bruto"), CERO),
        atp=Coalesce(Sum("monto_retencion_atp"), CERO),
        neto=Coalesce(Sum("importe"), CERO),
    ):
        for grupo in (
            por_centro[fila["solicitud__centro_costo"]],
            por_modalidad[fila["solicitud__tipo_flujo"]],
        ):
            grupo.cantidad_pagos += fila["cantidad"]
            grupo.monto_erogado_bruto += fila["bruto"]
            grupo.monto_retencion_atp += fila["atp"]
            grupo.monto_neto_transferido += fila["neto"]

    total_bruto = pagos_agg["bruto"]
    max_bruto_centro = max((g.monto_erogado_bruto for g in por_centro.values()), default=CERO)
    centros_existentes = CentroCosto.objects.order_by(Lower("nombre"), "pk")
    if centro_costo_id is not None:
        centros_existentes = centros_existentes.filter(pk=centro_costo_id)
    centros: list[CentroCosto | None] = list(centros_existentes)
    if centro_costo_id is None:
        centros.append(None)

    centros_costo_dto: list[MetricasCentroCostoDTO] = []
    for centro in centros:
        centro_id = centro.pk if centro else None
        grupo = por_centro[centro_id]
        centros_costo_dto.append(
            MetricasCentroCostoDTO(
                centro_costo_id=centro_id,
                codigo=centro.codigo if centro else "-",
                nombre=centro.nombre if centro else "Sin centro de costo asignado / Histórico",
                activo=centro.activo if centro else True,
                **grupo.metricas(
                    _porcentaje_participacion(grupo.monto_erogado_bruto, total_bruto),
                    max_bruto_centro,
                ),
            )
        )

    compra = por_modalidad[MODALIDAD_COMPRA_DIRECTA]
    reintegro = por_modalidad[MODALIDAD_REINTEGRO]
    max_bruto_modalidad = max(compra.monto_erogado_bruto, reintegro.monto_erogado_bruto)
    porcentaje_compra = _porcentaje_participacion(compra.monto_erogado_bruto, total_bruto)
    # El complemento evita sumar 100,01 % cuando ambas partes redondean hacia arriba.
    porcentaje_reintegro = CIEN - porcentaje_compra if total_bruto > CERO else CERO
    modalidades = (
        MetricasModalidadGastoDTO(
            codigo=MODALIDAD_COMPRA_DIRECTA,
            nombre="Compra directa",
            **compra.metricas(porcentaje_compra, max_bruto_modalidad),
        ),
        MetricasModalidadGastoDTO(
            codigo=MODALIDAD_REINTEGRO,
            nombre="Reintegro",
            **reintegro.metricas(porcentaje_reintegro, max_bruto_modalidad),
        ),
    )

    rangos_cuatrimestres = (
        (
            1,
            "C1 (Enero – Abril)",
            date(anio_elegido, 1, 1),
            date(anio_elegido, 4, 30),
        ),
        (
            2,
            "C2 (Mayo – Agosto)",
            date(anio_elegido, 5, 1),
            date(anio_elegido, 8, 31),
        ),
        (
            3,
            "C3 (Septiembre – Diciembre)",
            date(anio_elegido, 9, 1),
            date(anio_elegido, 12, 31),
        ),
    )

    inicio_anio = date(anio_elegido, 1, 1)
    fin_anio = date(anio_elegido, 12, 31)
    inicio_anio_dt, fin_anio_exclusivo_dt = _rango_fecha_creacion_aware(inicio_anio, fin_anio)
    agregaciones_solicitudes_c: dict[str, Any] = {}
    agregaciones_pagos_c: dict[str, Any] = {}
    for numero, _etiqueta, inicio_c, fin_c in rangos_cuatrimestres:
        inicio_c_dt, fin_c_exclusivo_dt = _rango_fecha_creacion_aware(inicio_c, fin_c)
        cond_sol = Q(
            fecha_creacion__gte=inicio_c_dt,
            fecha_creacion__lt=fin_c_exclusivo_dt,
        )
        agregaciones_solicitudes_c[f"cantidad_{numero}"] = Count("id", filter=cond_sol)
        agregaciones_solicitudes_c[f"monto_{numero}"] = Coalesce(
            Sum("monto_estimado", filter=cond_sol),
            CERO,
        )
        cond_pago = Q(fecha_pago__range=(inicio_c, fin_c))
        agregaciones_pagos_c[f"cantidad_{numero}"] = Count("id", filter=cond_pago)
        agregaciones_pagos_c[f"bruto_{numero}"] = Coalesce(
            Sum("monto_bruto", filter=cond_pago),
            CERO,
        )
        agregaciones_pagos_c[f"atp_{numero}"] = Coalesce(
            Sum("monto_retencion_atp", filter=cond_pago),
            CERO,
        )
        agregaciones_pagos_c[f"neto_{numero}"] = Coalesce(
            Sum("importe", filter=cond_pago),
            CERO,
        )

    solicitudes_cuatrimestres_agg = solicitudes.filter(
        fecha_creacion__gte=inicio_anio_dt,
        fecha_creacion__lt=fin_anio_exclusivo_dt,
    ).aggregate(**agregaciones_solicitudes_c)
    pagos_cuatrimestres_agg = pagos.filter(
        fecha_pago__range=(inicio_anio, fin_anio)
    ).aggregate(**agregaciones_pagos_c)

    cuatrimestres_dto: list[MetricasCuatrimestreDTO] = [
        MetricasCuatrimestreDTO(
            cuatrimestre=numero,
            etiqueta=etiqueta,
            fecha_inicio=inicio_c,
            fecha_fin=fin_c,
            cantidad_solicitudes=solicitudes_cuatrimestres_agg[f"cantidad_{numero}"] or 0,
            monto_solicitado=solicitudes_cuatrimestres_agg[f"monto_{numero}"],
            cantidad_pagos=pagos_cuatrimestres_agg[f"cantidad_{numero}"] or 0,
            monto_erogado_bruto=pagos_cuatrimestres_agg[f"bruto_{numero}"],
            monto_retencion_atp=pagos_cuatrimestres_agg[f"atp_{numero}"],
            monto_neto_transferido=pagos_cuatrimestres_agg[f"neto_{numero}"],
        )
        for numero, etiqueta, inicio_c, fin_c in rangos_cuatrimestres
    ]

    max_bruto_cuatrimestre = max(
        (dto.monto_erogado_bruto for dto in cuatrimestres_dto),
        default=CERO,
    )
    cuatrimestres_dto = [
        replace(
            dto,
            porcentaje_bruto_grafico=_porcentaje_grafico(
                dto.monto_erogado_bruto,
                max_bruto_cuatrimestre,
            ),
            porcentaje_atp_grafico=_porcentaje_grafico(
                dto.monto_retencion_atp,
                dto.monto_erogado_bruto,
            ),
        )
        for dto in cuatrimestres_dto
    ]

    totales = TotalesReporteDTO(
        cantidad_solicitudes=solicitudes_agg["cantidad"] or 0,
        monto_solicitado=solicitudes_agg["monto"],
        cantidad_pagos=pagos_agg["cantidad"] or 0,
        monto_erogado_bruto=pagos_agg["bruto"],
        monto_retencion_atp=pagos_agg["atp"],
        monto_neto_transferido=pagos_agg["neto"],
        cantidad_comprometida=solicitudes_agg["cantidad_comprometida"] or 0,
        monto_comprometido=solicitudes_agg["monto_comprometido"],
        porcentaje_gasto=_porcentaje_participacion(
            pagos_agg["bruto"],
            pagos_agg["bruto"],
        ),
        cantidad_pagos_atp=pagos_agg["cantidad_atp"] or 0,
    )

    return ReporteCuatrimestralDTO(
        anio=anio_elegido,
        anios_disponibles=anios_disponibles,
        cuatrimestres=tuple(cuatrimestres_dto),
        centros_costo=tuple(centros_costo_dto),
        modalidades=modalidades,
        totales=totales,
        corte=corte_normalizado,
        modalidad=modalidad_normalizada or "",
        periodo_label=periodo_label,
    )
