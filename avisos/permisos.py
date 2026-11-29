"""Matriz compartida de autorización y consultas filtradas de avisos por tipo."""

from __future__ import annotations

import operator
from datetime import datetime
from functools import reduce

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery

from avisos.models import Aviso, TipoAviso
from comunes.models import Circuito
from documentos.models import Documento, RevisionDocumento
from facturacion.models import EstadoSolicitudFacturacion, EventoFacturacion
from facturacion.permissions import filtrar_solicitudes_visibles
from gastos.models import DecisionGasto, EventoPagoExterno, SolicitudGasto, TipoFlujoGasto
from gastos.queries import visible_expenses
from identidad.services import Actor, has_capability

CAPACIDAD_CONSULTAR_PROPIAS = "gastos.consultar_propias"
CAPACIDAD_CONSULTAR_TODAS = "gastos.consultar_todas"
CAPACIDAD_DECIDIR = "gastos.decidir"
CAPACIDAD_FACTURACION_PROPIAS = "facturacion.consultar_propias"
CAPACIDAD_FACTURACION_TODAS = "facturacion.consultar_todas"
TIPO_EVENTO_PAGO_REGISTRADO = "pago_externo_registrado"
TIPO_EVENTO_OBSERVACION_FACTURACION = "OBSERVACION"

TIPOS_AVISO_POR_CIRCUITO: dict[Circuito, tuple[str, ...]] = {
    Circuito.GASTO: (
        TipoAviso.NUEVA_SOLICITUD_GASTO,
        TipoAviso.DECISION_SOLICITUD_GASTO,
        TipoAviso.PAGO_EXTERNO_REGISTRADO,
        TipoAviso.FACTURA_OBSERVADA_GASTO,
    ),
    Circuito.FACTURACION: (TipoAviso.SOLICITUD_FACTURACION_OBSERVADA,),
}
TIPOS_AVISO_ADMITIDOS = (
    TIPOS_AVISO_POR_CIRCUITO[Circuito.GASTO] + TIPOS_AVISO_POR_CIRCUITO[Circuito.FACTURACION]
)


def revisiones_factura_observada() -> QuerySet[RevisionDocumento]:
    """Identifica transiciones válidas también después de reemplazar o cerrar."""
    revision_anterior = (
        RevisionDocumento.objects.filter(
            documento_id=OuterRef("documento_id"), pk__lt=OuterRef("pk")
        )
        .order_by("-pk")
        .values("resultado")[:1]
    )
    return (
        RevisionDocumento.objects.filter(
            resultado=RevisionDocumento.Resultado.OBSERVADO,
            documento__tipo=Documento.Tipo.FACTURA_PROVEEDOR,
            documento__tramite_base__circuito=Circuito.GASTO,
            documento__tramite_base_id=F("documento__solicitud_gasto__tramite_base_id"),
            documento__solicitud_gasto__tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
            documento__solicitud_gasto__pago_externo__evento__tipo_evento=(
                TIPO_EVENTO_PAGO_REGISTRADO
            ),
            documento__solicitud_gasto__pago_externo__evento__fecha_hora__lte=F("fecha"),
        )
        .alias(resultado_anterior=Subquery(revision_anterior))
        .filter(
            Q(resultado_anterior__isnull=True)
            | ~Q(resultado_anterior=RevisionDocumento.Resultado.OBSERVADO),
            Q(documento__sucesor__isnull=True)
            | Q(documento__sucesor__fecha_incorporacion__gt=F("fecha")),
            Q(documento__solicitud_gasto__cierre__isnull=True)
            | Q(documento__solicitud_gasto__cierre__fecha_cierre__gt=F("fecha")),
        )
    )


def fecha_observacion_factura_vigente(revision_documento_id: int | None) -> datetime | None:
    """Devuelve la fecha si la observación autorizada sigue en el mismo episodio."""
    otra_revision = RevisionDocumento.objects.filter(
        documento_id=OuterRef("documento_id"), pk__gt=OuterRef("pk")
    ).exclude(resultado=RevisionDocumento.Resultado.OBSERVADO)
    return (
        RevisionDocumento.objects.filter(
            pk=revision_documento_id,
            documento__sucesor__isnull=True,
            documento__solicitud_gasto__cierre__isnull=True,
        )
        .filter(~Exists(otra_revision))
        .values_list("fecha", flat=True)
        .first()
    )


def puede_acceder_avisos_gastos(actor: Actor | None) -> bool:
    return has_capability(actor, CAPACIDAD_CONSULTAR_PROPIAS) or has_capability(
        actor, CAPACIDAD_CONSULTAR_TODAS
    )


def puede_acceder_avisos_facturacion(actor: Actor | None) -> bool:
    return has_capability(actor, CAPACIDAD_FACTURACION_PROPIAS) or has_capability(
        actor, CAPACIDAD_FACTURACION_TODAS
    )


def puede_acceder_bandeja_avisos(actor: Actor | None) -> bool:
    """Habilita la bandeja para una cuenta con consulta en algún circuito."""
    return puede_acceder_avisos_gastos(actor) or puede_acceder_avisos_facturacion(actor)


def eventos_observacion_facturacion() -> QuerySet[EventoFacturacion]:
    """Selecciona hechos confirmados de observación de una solicitud de Facturación."""
    return EventoFacturacion.objects.filter(
        tipo_evento=TIPO_EVENTO_OBSERVACION_FACTURACION,
        estado_resultante=EstadoSolicitudFacturacion.OBSERVADA,
        solicitud__tramite_base__circuito=Circuito.FACTURACION,
        solicitud_id=F("solicitud__tramite_base__numero_publico"),
    )


def eventos_observacion_facturacion_visibles(actor: Actor) -> QuerySet[EventoFacturacion]:
    solicitudes = filtrar_solicitudes_visibles(actor).filter(
        tramite_base__solicitante_actor_id=str(actor.subject_id)
    )
    return eventos_observacion_facturacion().filter(
        solicitud_id__in=solicitudes.values("pk")
    ).annotate(
        numero_visible=Subquery(
            solicitudes.filter(pk=OuterRef("solicitud_id")).values("numero_visible")[:1]
        )
    )


def observacion_facturacion_autorizada(
    *,
    actor: Actor | None,
    destinatario_id: int,
    solicitud_id: int,
    evento_facturacion_id: int | None,
) -> EventoFacturacion | None:
    if actor is None or actor.subject_id != destinatario_id:
        return None
    return (
        eventos_observacion_facturacion_visibles(actor)
        .filter(pk=evento_facturacion_id, solicitud_id=solicitud_id)
        .only("fecha_hora", "solicitud_id")
        .first()
    )


def observacion_facturacion_vigente(evento_id: int) -> bool:
    """Confirma que el evento aún identifica la observación pendiente."""
    observacion_posterior = EventoFacturacion.objects.filter(
        solicitud_id=OuterRef("solicitud_id"),
        pk__gt=OuterRef("pk"),
        tipo_evento=TIPO_EVENTO_OBSERVACION_FACTURACION,
    )
    return (
        eventos_observacion_facturacion()
        .filter(pk=evento_id, solicitud__estado=EstadoSolicitudFacturacion.OBSERVADA)
        .exclude(solicitud__observacion_vigente="")
        .filter(~Exists(observacion_posterior))
        .exists()
    )


def evaluar_autorizacion_aviso(
    *,
    tipo: str,
    actor: Actor | None,
    destinatario_id: int,
    solicitud: SolicitudGasto,
    decision: DecisionGasto | None = None,
    evento_pago: EventoPagoExterno | None = None,
    revision_documento_id: int | None = None,
) -> tuple[bool, str]:
    """Evalúa la matriz de autorización para recibir o emitir un aviso por tipo."""
    if tipo == TipoAviso.NUEVA_SOLICITUD_GASTO:
        if destinatario_id == solicitud.solicitante_id:
            return False, "autor_excluido"
        if (
            actor is None
            or actor.subject_id != destinatario_id
            or not has_capability(actor, CAPACIDAD_CONSULTAR_TODAS)
            or not has_capability(actor, CAPACIDAD_DECIDIR)
        ):
            return False, "sin_permisos"
        return True, ""

    if tipo == TipoAviso.DECISION_SOLICITUD_GASTO:
        if decision is None:
            return False, "decision_inexistente"
        if decision.solicitud_id != solicitud.pk:
            return False, "decision_inconsistente"
        if actor is None or actor.subject_id != destinatario_id:
            return False, "sin_permisos"
        if solicitud.solicitante_id != destinatario_id:
            return False, "no_titular"
        if not visible_expenses(actor).filter(pk=solicitud.pk).exists():
            return False, "sin_permisos"
        return True, ""

    if tipo == TipoAviso.PAGO_EXTERNO_REGISTRADO:
        if evento_pago is None:
            return False, "evento_pago_inexistente"
        if evento_pago.tipo_evento != TIPO_EVENTO_PAGO_REGISTRADO:
            return False, "evento_pago_tipo_invalido"
        if evento_pago.pago_id is None or evento_pago.pago.solicitud_id != solicitud.pk:
            return False, "evento_pago_inconsistente"
        if actor is None or actor.subject_id != destinatario_id:
            return False, "sin_permisos"
        if solicitud.solicitante_id != destinatario_id:
            return False, "no_titular"
        if not visible_expenses(actor).filter(pk=solicitud.pk).exists():
            return False, "sin_permisos"
        return True, ""

    if tipo == TipoAviso.FACTURA_OBSERVADA_GASTO:
        if actor is None or actor.subject_id != destinatario_id:
            return False, "sin_permisos"
        if solicitud.solicitante_id != destinatario_id:
            return False, "no_titular"
        if not visible_expenses(actor).filter(pk=solicitud.pk).exists():
            return False, "sin_permisos"
        if not revisiones_factura_observada().filter(
            pk=revision_documento_id, documento__solicitud_gasto_id=solicitud.pk
        ).exists():
            return False, "revision_inconsistente"
        return True, ""

    return False, "tipo_desconocido"


def avisos_autorizados_queryset(actor: Actor | None) -> QuerySet[Aviso]:
    """Devuelve los avisos del actor autorizados por destinatario, tipo y visibilidad."""
    if actor is None:
        return Aviso.objects.none()

    filtros_tipo: list[Q] = []

    if has_capability(actor, CAPACIDAD_CONSULTAR_TODAS) and has_capability(
        actor, CAPACIDAD_DECIDIR
    ):
        autor_es_titular = Exists(
            SolicitudGasto.objects.filter(
                pk=OuterRef("solicitud_id"),
                solicitante_id=actor.subject_id,
            )
        )
        filtros_tipo.append(
            Q(
                tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
                decision_id__isnull=True,
                evento_pago_id__isnull=True,
                revision_documento_id__isnull=True,
                evento_facturacion_id__isnull=True,
            )
            & ~autor_es_titular
        )

    if puede_acceder_avisos_gastos(actor):
        visibles_ids = visible_expenses(actor).values("pk")
        decision_valida = Exists(
            DecisionGasto.objects.filter(
                pk=OuterRef("decision_id"),
                solicitud_id=OuterRef("solicitud_id"),
                solicitud__solicitante_id=actor.subject_id,
                solicitud_id__in=visibles_ids,
            )
        )
        filtros_tipo.append(
            Q(
                tipo=TipoAviso.DECISION_SOLICITUD_GASTO,
                decision_id__isnull=False,
                evento_pago_id__isnull=True,
                revision_documento_id__isnull=True,
                evento_facturacion_id__isnull=True,
            )
            & decision_valida
        )
        evento_pago_valido = Exists(
            EventoPagoExterno.objects.filter(
                pk=OuterRef("evento_pago_id"),
                tipo_evento=TIPO_EVENTO_PAGO_REGISTRADO,
                pago__solicitud_id=OuterRef("solicitud_id"),
                pago__solicitud__solicitante_id=actor.subject_id,
                pago__solicitud_id__in=visibles_ids,
            )
        )
        filtros_tipo.append(
            Q(
                tipo=TipoAviso.PAGO_EXTERNO_REGISTRADO,
                decision_id__isnull=True,
                evento_pago_id__isnull=False,
                revision_documento_id__isnull=True,
                evento_facturacion_id__isnull=True,
            )
            & evento_pago_valido
        )
        revision_valida = Exists(
            revisiones_factura_observada().filter(
                pk=OuterRef("revision_documento_id"),
                documento__solicitud_gasto_id=OuterRef("solicitud_id"),
                documento__solicitud_gasto__solicitante_id=actor.subject_id,
                documento__solicitud_gasto_id__in=visibles_ids,
            )
        )
        filtros_tipo.append(
            Q(
                tipo=TipoAviso.FACTURA_OBSERVADA_GASTO,
                decision_id__isnull=True,
                evento_pago_id__isnull=True,
                revision_documento_id__isnull=False,
                evento_facturacion_id__isnull=True,
            )
            & revision_valida
        )

    if puede_acceder_avisos_facturacion(actor):
        evento_facturacion_valido = Exists(
            eventos_observacion_facturacion_visibles(actor).filter(
                pk=OuterRef("evento_facturacion_id"),
                solicitud_id=OuterRef("solicitud_id"),
            )
        )
        filtros_tipo.append(
            Q(
                tipo=TipoAviso.SOLICITUD_FACTURACION_OBSERVADA,
                decision_id__isnull=True,
                evento_pago_id__isnull=True,
                revision_documento_id__isnull=True,
                evento_facturacion_id__isnull=False,
            )
            & evento_facturacion_valido
        )

    if not filtros_tipo:
        return Aviso.objects.none()

    return (
        Aviso.objects.filter(destinatario_id=actor.subject_id)
        .filter(reduce(operator.or_, filtros_tipo))
        .order_by("-creada_en", "-pk")
    )
