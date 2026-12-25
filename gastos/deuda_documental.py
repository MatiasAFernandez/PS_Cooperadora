"""Vencimientos y consultas de mora documental de compras directas."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from django.db.models import Subquery
from django.utils import timezone

from comunes.models import Circuito
from gastos._servicios_comunes import ExpenseError
from gastos.excepciones_deuda import (
    excepcion_deuda_vigente,
    excepciones_deuda_vigentes_en_lote,
)
from gastos.models import (
    ConfiguracionMoraGastos,
    ConfiguracionPlazosRendicionGastos,
    SolicitudGasto,
)
from gastos.parametros import (
    MAX_TRAMITES_MORA_PERMITIDOS,
    PlazosRendicionGastos,
    calcular_vencimiento_rendicion,
    limite_mora_gastos,
    plazos_rendicion_desde_settings,
    plazos_rendicion_gastos,
)
from gastos.queries import compras_directas_con_deuda_documental
from identidad.bloqueos_presentacion import PermisoPresentacion, observar_mora, permiso_para_actor
from identidad.services import Actor


class DeudaDocumentalBloqueoError(ExpenseError):
    """Lanzada cuando un solicitante supera el máximo permitido de trámites en mora documental."""

    def __init__(
        self,
        mensaje: str,
        solicitudes_en_mora: tuple[Any, ...] | list[Any] = (),
    ) -> None:
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.solicitudes_en_mora = tuple(solicitudes_en_mora)


@dataclass(frozen=True)
class TramiteDeudaDocumentalDTO:
    """Detalle de una solicitud en seguimiento por deuda documental."""

    solicitud: SolicitudGasto
    fecha_pago: date
    fecha_vencimiento: date
    dias_transcurridos: int
    en_mora: bool
    factura_para_corregir: bool

    @property
    def solicitud_id(self) -> int:
        return self.solicitud.pk

    @property
    def concepto(self) -> str:
        return self.solicitud.concepto


@dataclass(frozen=True)
class ResumenDeudaDocumentalDTO:
    """Consolidado de deudas documentales para un solicitante."""

    solicitudes_pendientes: tuple[TramiteDeudaDocumentalDTO, ...] = ()
    solicitudes_en_mora: tuple[TramiteDeudaDocumentalDTO, ...] = ()
    max_mora_permitida: int = MAX_TRAMITES_MORA_PERMITIDOS
    excepcion_urgencia_hasta: datetime | None = None
    mora_computable: tuple[TramiteDeudaDocumentalDTO, ...] | None = None
    cupo_restante: int = 0
    motivo_habilitacion_anterior: str = ""

    @property
    def total_pendientes(self) -> int:
        return len(self.solicitudes_pendientes)

    @property
    def total_en_mora(self) -> int:
        return len(self.solicitudes_en_mora)

    @property
    def tiene_deuda(self) -> bool:
        return len(self.solicitudes_pendientes) > 0

    @property
    def en_mora_para_bloqueo(self) -> tuple[TramiteDeudaDocumentalDTO, ...]:
        if self.mora_computable is None:
            return self.solicitudes_en_mora
        return self.mora_computable

    @property
    def tiene_bloqueo(self) -> bool:
        return (
            len(self.en_mora_para_bloqueo) > self.max_mora_permitida
            and self.excepcion_urgencia_hasta is None
            and not self.cupo_restante
        )

    @property
    def motivo_bloqueo(self) -> str | None:
        if not self.tiene_bloqueo:
            return None
        return _formatear_motivo_bloqueo_gastos(
            len(self.en_mora_para_bloqueo), self.max_mora_permitida
        )


def _formatear_motivo_bloqueo_gastos(cantidad_en_mora: int, limite: int) -> str:
    return (
        f"El solicitante registra {cantidad_en_mora} trámites con rendición de "
        f"factura definitiva vencida (límite permitido: {limite}). "
        "Debe regularizar los comprobantes pendientes antes de presentar nuevas solicitudes."
    )


def _etiqueta_rendiciones_vencidas(cantidad: int) -> str:
    return "1 rendición vencida" if cantidad == 1 else f"{cantidad} rendiciones vencidas"


def contar_rendiciones_vencidas_solicitante(
    solicitante_id: int | None,
    *,
    excluir_solicitud_id: int | None = None,
    fecha_referencia: date | None = None,
) -> int:
    """Cuenta rendiciones estrictamente vencidas del solicitante en 1 query con snapshots."""
    if solicitante_id is None:
        return 0
    fecha_actual = fecha_referencia if fecha_referencia is not None else timezone.localdate()
    qs = compras_directas_con_deuda_documental().filter(solicitante_id=solicitante_id)
    if excluir_solicitud_id is not None:
        qs = qs.exclude(pk=excluir_solicitud_id)
    filas = qs.values_list(
        "pago_externo__fecha_pago",
        "pago_externo__fecha_vencimiento_rendicion",
    )
    plazos_fallback: PlazosRendicionGastos | None = None
    vencidas = 0
    for fecha_pago, fecha_vencimiento in filas:
        if fecha_vencimiento is not None:
            vencimiento = fecha_vencimiento
        else:
            if plazos_fallback is None:
                plazos_fallback = plazos_rendicion_gastos()
            vencimiento = calcular_vencimiento_rendicion(fecha_pago, plazos_fallback)
        if fecha_actual > vencimiento:
            vencidas += 1
    return vencidas


@dataclass(frozen=True)
class DeudaDocumentalTitularDTO:
    """Rendiciones pendientes de la cuenta titular de las solicitudes."""

    titular_id: int
    nombre: str
    tramites: tuple[TramiteDeudaDocumentalDTO, ...]

    @property
    def total_vencidas(self) -> int:
        return sum(tramite.en_mora for tramite in self.tramites)


def _anotar_plazos_fallback(qs: Any) -> Any:
    """Agrega los plazos vigentes vía Subquery sin emitir una consulta SQL adicional."""
    cfg = ConfiguracionPlazosRendicionGastos.objects.filter(pk=1)
    return qs.annotate(
        _cfg_dias_gracia=Subquery(cfg.values("dias_gracia")[:1]),
        _cfg_ultimos_dias_mes=Subquery(cfg.values("ultimos_dias_mes")[:1]),
        _cfg_dia_mes_siguiente=Subquery(cfg.values("dia_mes_siguiente")[:1]),
        _cfg_dias_recordatorio=Subquery(cfg.values("dias_recordatorio")[:1]),
    )


def _plazos_desde_anotacion(solicitud: Any) -> PlazosRendicionGastos:
    dias_gracia = getattr(solicitud, "_cfg_dias_gracia", None)
    if dias_gracia is not None:
        return PlazosRendicionGastos(
            dias_gracia=dias_gracia,
            ultimos_dias_mes=solicitud._cfg_ultimos_dias_mes,
            dia_mes_siguiente=solicitud._cfg_dia_mes_siguiente,
            dias_recordatorio=solicitud._cfg_dias_recordatorio,
        )
    return plazos_rendicion_desde_settings()


def vencimiento_para_pago(
    pago: Any,
    *,
    plazos_fallback: PlazosRendicionGastos | None = None,
) -> date:
    """Usa el vencimiento preservado del pago; sólo calcula si es nulo (fixtures legados)."""
    vencimiento = getattr(pago, "fecha_vencimiento_rendicion", None)
    if vencimiento is not None:
        return vencimiento
    plazos = plazos_fallback if plazos_fallback is not None else plazos_rendicion_gastos()
    return calcular_vencimiento_rendicion(pago.fecha_pago, plazos)


def _vencimiento_factura_definitiva(
    fecha_pago: date,
    *,
    plazos: PlazosRendicionGastos | None = None,
) -> date:
    return calcular_vencimiento_rendicion(
        fecha_pago, plazos if plazos is not None else plazos_rendicion_gastos()
    )


def _tramite_deuda_documental(
    solicitud: SolicitudGasto,
    fecha_actual: date,
    *,
    plazos_fallback: PlazosRendicionGastos | None = None,
) -> TramiteDeudaDocumentalDTO:
    pago = solicitud.pago_externo
    fecha_pago = pago.fecha_pago
    vencimiento = vencimiento_para_pago(pago, plazos_fallback=plazos_fallback)
    return TramiteDeudaDocumentalDTO(
        solicitud=solicitud,
        fecha_pago=fecha_pago,
        fecha_vencimiento=vencimiento,
        dias_transcurridos=max(0, (fecha_actual - fecha_pago).days),
        en_mora=fecha_actual > vencimiento,
        factura_para_corregir=solicitud.factura_para_corregir,
    )


def verificar_deuda_documental_solicitante(
    actor: Any,
    *,
    fecha_referencia: date | None = None,
    permiso: PermisoPresentacion | None = None,
    registrar: bool = False,
    limite_mora: int | None = None,
) -> ResumenDeudaDocumentalDTO:
    """Evalúa los vencimientos de rendición del titular según GAST-R07."""
    user_id = (
        getattr(actor, "subject_id", None)
        or getattr(actor, "pk", None)
        or getattr(actor, "id", None)
    )
    if user_id is None:
        return ResumenDeudaDocumentalDTO()

    fecha_actual = fecha_referencia if fecha_referencia is not None else timezone.localdate()

    solicitudes_qs = (
        compras_directas_con_deuda_documental()
        .filter(solicitante_id=user_id)
        .select_related("pago_externo", "tramite_base")
        .order_by("pago_externo__fecha_pago", "pk")
    )
    if limite_mora is None:
        solicitudes_qs = solicitudes_qs.annotate(
            limite_mora_vigente=Subquery(
                ConfiguracionMoraGastos.objects.filter(pk=1).values("max_tramites_vencidos")[:1]
            )
        )
    solicitudes_qs = _anotar_plazos_fallback(solicitudes_qs)
    solicitudes = list(solicitudes_qs)
    plazos_fallback = _plazos_desde_anotacion(solicitudes[0]) if solicitudes else None

    pendientes: list[TramiteDeudaDocumentalDTO] = []
    en_mora: list[TramiteDeudaDocumentalDTO] = []

    for solicitud in solicitudes:
        item = _tramite_deuda_documental(
            solicitud, fecha_actual, plazos_fallback=plazos_fallback
        )
        pendientes.append(item)
        if item.en_mora:
            en_mora.append(item)

    if limite_mora is not None:
        limite = limite_mora
    elif solicitudes:
        valor_config = solicitudes[0].limite_mora_vigente
        limite = MAX_TRAMITES_MORA_PERMITIDOS if valor_config is None else valor_config
    else:
        # Sin solicitudes pendientes no se emite una consulta extra a ConfiguracionMoraGastos
        # para preservar el presupuesto de 1 query; no afecta al bloqueo (tiene_bloqueo=False).
        limite = MAX_TRAMITES_MORA_PERMITIDOS

    supera_limite = len(en_mora) > limite
    if permiso is None and not registrar and not supera_limite:
        return ResumenDeudaDocumentalDTO(
            solicitudes_pendientes=tuple(pendientes),
            solicitudes_en_mora=tuple(en_mora),
            max_mora_permitida=limite,
        )
    if permiso is None:
        permiso = permiso_para_actor(Actor(user_id, frozenset()), Circuito.GASTO)
    excepcion = excepcion_deuda_vigente(user_id) if supera_limite else None
    computables = tuple(
        item for item in en_mora
        if permiso.perdon_desde is None
        or item.solicitud.tramite_base.creado_en > permiso.perdon_desde
    )
    resumen = ResumenDeudaDocumentalDTO(
        solicitudes_pendientes=tuple(pendientes),
        solicitudes_en_mora=tuple(en_mora),
        max_mora_permitida=limite,
        excepcion_urgencia_hasta=excepcion.vence_en if excepcion else None,
        mora_computable=computables,
        cupo_restante=permiso.cupo_restante,
        motivo_habilitacion_anterior=permiso.motivo_habilitacion_anterior,
    )
    if registrar:
        observar_mora(
            actor, Circuito.GASTO, permiso, resumen.motivo_bloqueo,
            lambda vigente: verificar_deuda_documental_solicitante(
                actor,
                fecha_referencia=fecha_referencia,
                permiso=vigente,
                limite_mora=limite,
            ).motivo_bloqueo,
        )
    return resumen


def evaluar_mora_gastos_en_lote(
    permisos_por_titular: Mapping[int, PermisoPresentacion],
    *,
    fecha_referencia: date | None = None,
    limite_mora: int | None = None,
) -> dict[int, tuple[str | None, datetime | None]]:
    """Evalúa mora documental y excepciones vigentes de múltiples titulares en O(1) consultas."""
    if not permisos_por_titular:
        return {}
    limite = limite_mora if limite_mora is not None else limite_mora_gastos()
    fecha_actual = fecha_referencia if fecha_referencia is not None else timezone.localdate()
    titulares_ids = list(permisos_por_titular.keys())

    filas = (
        compras_directas_con_deuda_documental()
        .filter(solicitante_id__in=titulares_ids)
        .values_list(
            "solicitante_id",
            "pago_externo__fecha_pago",
            "pago_externo__fecha_vencimiento_rendicion",
            "tramite_base__creado_en",
        )
    )
    plazos_fallback: PlazosRendicionGastos | None = None
    total_en_mora: dict[int, int] = {}
    computables: dict[int, int] = {}
    for solicitante_id, fecha_pago, fecha_vencimiento, creado_en in filas:
        if fecha_vencimiento is not None:
            vencimiento = fecha_vencimiento
        else:
            if plazos_fallback is None:
                plazos_fallback = plazos_rendicion_gastos()
            vencimiento = calcular_vencimiento_rendicion(fecha_pago, plazos_fallback)
        if fecha_actual > vencimiento:
            total_en_mora[solicitante_id] = total_en_mora.get(solicitante_id, 0) + 1
            permiso = permisos_por_titular[solicitante_id]
            if permiso.perdon_desde is None or creado_en > permiso.perdon_desde:
                computables[solicitante_id] = computables.get(solicitante_id, 0) + 1

    superan_limite = [
        titular_id for titular_id in titulares_ids if total_en_mora.get(titular_id, 0) > limite
    ]
    excepciones = excepciones_deuda_vigentes_en_lote(superan_limite)

    resultado: dict[int, tuple[str | None, datetime | None]] = {}
    for titular_id, permiso in permisos_por_titular.items():
        excepcion_hasta = excepciones.get(titular_id)
        en_mora_comp = computables.get(titular_id, 0)
        tiene_bloqueo = (
            en_mora_comp > limite and excepcion_hasta is None and not permiso.cupo_restante
        )
        motivo = (
            _formatear_motivo_bloqueo_gastos(en_mora_comp, limite) if tiene_bloqueo else None
        )
        resultado[titular_id] = (motivo, excepcion_hasta)
    return resultado


def obtener_deuda_documental_por_titular(
    *, fecha_referencia: date | None = None
) -> tuple[DeudaDocumentalTitularDTO, ...]:
    """Proyección para la consulta global, ordenada por el primer vencimiento."""
    fecha_actual = fecha_referencia if fecha_referencia is not None else timezone.localdate()
    solicitudes = list(
        _anotar_plazos_fallback(
            compras_directas_con_deuda_documental().select_related(
                "solicitante", "pago_externo"
            )
        )
    )
    plazos_fallback = _plazos_desde_anotacion(solicitudes[0]) if solicitudes else None
    tramites_ordenados = sorted(
        (
            _tramite_deuda_documental(
                solicitud, fecha_actual, plazos_fallback=plazos_fallback
            )
            for solicitud in solicitudes
        ),
        key=lambda tramite: (tramite.fecha_vencimiento, tramite.solicitud_id),
    )
    por_titular: dict[int, list[TramiteDeudaDocumentalDTO]] = {}
    for tramite in tramites_ordenados:
        por_titular.setdefault(tramite.solicitud.solicitante_id, []).append(tramite)

    titulares = []
    for titular_id, tramites in por_titular.items():
        solicitante = tramites[0].solicitud.solicitante
        titulares.append(
            DeudaDocumentalTitularDTO(
                titular_id=titular_id,
                nombre=solicitante.get_full_name().strip() or solicitante.get_username(),
                tramites=tuple(tramites),
            )
        )
    return tuple(titulares)
