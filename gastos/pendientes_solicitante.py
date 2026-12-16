"""Indicadores dinámicos de información pendiente del solicitante en Gastos (G17).

Determina, sin persistir estados derivados ni crear estados administrativos nuevos,
qué compras directas abiertas y sin pago tienen pendiente cargar respaldo comercial
y/o datos de transferencia por parte del titular.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db.models import Exists, OuterRef, Q

from documentos.models import Documento
from gastos.auth import has_capability
from gastos.models import (
    EstadoSolicitud,
    RevisionDatosTransferencia,
    TipoFlujoGasto,
)
from gastos.proyeccion_documental import TIPOS_RESPALDO_COMERCIAL
from identidad.services import Actor

ETIQUETA_FALTA_RESPALDO = "Falta respaldo comercial"
ETIQUETA_FALTAN_DATOS_TRANSFERENCIA = "Faltan datos de transferencia"


@dataclass(frozen=True, slots=True)
class ResumenInformacionPendiente:
    """Faltantes independientes de una compra directa abierta para su titular."""

    falta_respaldo: bool
    faltan_datos_transferencia: bool

    @property
    def incompleta(self) -> bool:
        return self.falta_respaldo or self.faltan_datos_transferencia

    @property
    def etiquetas(self) -> tuple[str, ...]:
        items: list[str] = []
        if self.falta_respaldo:
            items.append(ETIQUETA_FALTA_RESPALDO)
        if self.faltan_datos_transferencia:
            items.append(ETIQUETA_FALTAN_DATOS_TRANSFERENCIA)
        return tuple(items)


def subquery_tiene_respaldo_comercial() -> Exists:
    """True cuando la solicitud tiene algún respaldo comercial vigente (cualquier dictamen)."""
    respaldos_vigentes = Documento.objects.filter(
        tipo__in=TIPOS_RESPALDO_COMERCIAL,
        sucesor__isnull=True,
    ).filter(
        Q(solicitud_gasto_id=OuterRef("pk"))
        | Q(solicitud_gasto_id__isnull=True, tramite_base_id=OuterRef("tramite_base_id"))
    )
    return Exists(respaldos_vigentes)


def subquery_tiene_datos_transferencia() -> Exists:
    """True cuando la solicitud registra al menos una revisión de datos de transferencia."""
    return Exists(RevisionDatosTransferencia.objects.filter(solicitud_id=OuterRef("pk")))


def condicion_base_incompleta_solicitante(actor: Actor) -> Q | None:
    """Compras directas propias abiertas y sin pago sobre las que aplica G17."""
    if actor is None or actor.subject_id is None:
        return None
    if not (
        has_capability(actor, "gastos.presentar")
        or has_capability(actor, "gastos.consultar_propias")
    ):
        return None
    return (
        Q(
            solicitante_id=actor.subject_id,
            tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
            cierre__isnull=True,
            pago_externo__isnull=True,
        )
        & ~Q(estado=EstadoSolicitud.RECHAZADA)
    )


def condicion_solicitud_incompleta(actor: Actor) -> Q | None:
    """Filtro SQL único (sin duplicar filas) de solicitudes propias con faltantes."""
    base = condicion_base_incompleta_solicitante(actor)
    if base is None:
        return None
    return base & (~subquery_tiene_respaldo_comercial() | ~subquery_tiene_datos_transferencia())


def evaluar_informacion_pendiente_solicitante(
    *,
    es_solicitante: bool,
    tipo_flujo: str,
    estado: str,
    tiene_pago: bool,
    tiene_cierre: bool,
    tiene_respaldo_comercial: bool,
    tiene_datos_transferencia: bool,
) -> ResumenInformacionPendiente:
    """Evalúa faltantes del titular sin mezclarlos con deuda post-pago ni cierres."""
    if (
        not es_solicitante
        or tipo_flujo != TipoFlujoGasto.COMPRA_DIRECTA
        or tiene_cierre
        or tiene_pago
        or estado == EstadoSolicitud.RECHAZADA
    ):
        return ResumenInformacionPendiente(
            falta_respaldo=False,
            faltan_datos_transferencia=False,
        )
    return ResumenInformacionPendiente(
        falta_respaldo=not tiene_respaldo_comercial,
        faltan_datos_transferencia=not tiene_datos_transferencia,
    )


def mensaje_confirmacion_presentacion(
    *,
    tipo_flujo: str,
    tiene_respaldo: bool,
    tiene_datos_transferencia: bool,
) -> tuple[str, str]:
    """Devuelve (nivel, texto) para el mensaje flash tras presentar una solicitud."""
    resumen = evaluar_informacion_pendiente_solicitante(
        es_solicitante=True,
        tipo_flujo=tipo_flujo,
        estado=EstadoSolicitud.PRESENTADA,
        tiene_pago=False,
        tiene_cierre=False,
        tiene_respaldo_comercial=tiene_respaldo,
        tiene_datos_transferencia=tiene_datos_transferencia,
    )
    if resumen.falta_respaldo and resumen.faltan_datos_transferencia:
        return (
            "warning",
            "Solicitud presentada. Queda pendiente completar: respaldo comercial y datos de "
            "transferencia.",
        )
    if resumen.falta_respaldo:
        return (
            "warning",
            "Solicitud presentada. Queda pendiente completar: respaldo comercial.",
        )
    if resumen.faltan_datos_transferencia:
        return (
            "warning",
            "Solicitud presentada. Queda pendiente completar: datos de transferencia.",
        )
    return ("success", "Solicitud presentada correctamente.")
