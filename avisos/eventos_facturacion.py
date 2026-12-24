"""Fuentes persistidas, destinatarios y presentación para avisos de Facturación."""

from dataclasses import dataclass

from django.db import models
from django.db.models import F, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Cast

from avisos.models import Aviso, TipoAviso
from comunes.models import Circuito
from facturacion.models import (
    ActualizacionRespaldo,
    CobroExterno,
    ComprobanteExterno,
    EstadoSolicitudFacturacion,
    EventoFacturacion,
)
from facturacion.permissions import filtrar_solicitudes_visibles
from identidad.services import Actor, has_capability


@dataclass(frozen=True)
class FuenteAviso:
    modelo: type[models.Model]
    filtros: dict
    titulo: str
    fecha: str
    solicitud_id: str = "solicitud_id"
    solicitud: str = "solicitud"
    capacidades_operador: tuple[str, ...] = ()
    campo_aviso: str = "origen_facturacion_id"


_CAPACIDADES_SOLICITUD = ("facturacion.observar", "facturacion.registrar_factura_externa")
FUENTES_FACTURACION = {
    TipoAviso.SOLICITUD_FACTURACION_OBSERVADA: FuenteAviso(
        EventoFacturacion,
        {"tipo_evento": "OBSERVACION", "estado_resultante": EstadoSolicitudFacturacion.OBSERVADA},
        "Solicitud de facturación observada", "fecha_hora", campo_aviso="evento_facturacion_id",
    ),
    TipoAviso.FACTURA_REGISTRADA: FuenteAviso(
        ComprobanteExterno, {"tipo": ComprobanteExterno.Tipo.FACTURA},
        "Factura registrada o actualizada", "fecha_registro",
    ),
    TipoAviso.RESPALDO_FACTURA_ACTUALIZADO: FuenteAviso(
        ActualizacionRespaldo, {"comprobante__tipo": ComprobanteExterno.Tipo.FACTURA},
        "Respaldo de factura actualizado", "fecha",
        solicitud_id="comprobante__solicitud_id", solicitud="comprobante__solicitud",
    ),
    TipoAviso.NUEVA_SOLICITUD_FACTURACION: FuenteAviso(
        EventoFacturacion, {"tipo_evento": "PRESENTACION", "estado_resultante": "PRESENTADA"},
        "Nueva solicitud de facturación", "fecha_hora",
        capacidades_operador=_CAPACIDADES_SOLICITUD,
    ),
    TipoAviso.COBRO_INFORMADO: FuenteAviso(
        CobroExterno, {"procedencia": "SOLICITANTE"}, "Cobro registrado por el solicitante",
        "fecha_registro", capacidades_operador=(
            "facturacion.registrar_cobro", "facturacion.verificar_cobro",
        ),
    ),
    TipoAviso.SOLICITUD_FACTURACION_CORREGIDA: FuenteAviso(
        EventoFacturacion, {"tipo_evento": "CORRECCION", "estado_resultante": "PRESENTADA"},
        "Solicitud de facturación corregida", "fecha_hora",
        capacidades_operador=_CAPACIDADES_SOLICITUD,
    ),
}


def hechos_facturacion(tipo: str) -> QuerySet:
    fuente = FUENTES_FACTURACION[tipo]
    cabecera = f"{fuente.solicitud}__tramite_base"
    hechos = fuente.modelo._base_manager.filter(
        **fuente.filtros,
        **{
            f"{cabecera}__circuito": Circuito.FACTURACION,
            fuente.solicitud_id: F(f"{cabecera}__numero_publico"),
        },
    ).exclude(**{f"{fuente.solicitud}__estado": EstadoSolicitudFacturacion.BORRADOR_TECNICO})
    if fuente.capacidades_operador:
        hechos = hechos.alias(actor_texto=Cast("actor_id", models.CharField())).filter(
            Q(actor_texto=F(f"{cabecera}__solicitante_actor_id"))
            | Q(
                actor_id__isnull=True,
                **{f"{cabecera}__solicitante_actor_id__startswith": "evento:"},
            )
        )
    return hechos.annotate(
        solicitud_aviso_id=F(fuente.solicitud_id), fecha_evento=F(fuente.fecha),
        titular_aviso_id=F(f"{cabecera}__solicitante_actor_id"),
    )


def puede_recibir_aviso_operador(tipo: str, actor: Actor) -> bool:
    capacidades = FUENTES_FACTURACION[tipo].capacidades_operador
    return has_capability(actor, "facturacion.consultar_todas") and any(
        has_capability(actor, capacidad) for capacidad in capacidades
    )


def hechos_facturacion_visibles(tipo: str, actor: Actor) -> QuerySet:
    fuente = FUENTES_FACTURACION[tipo]
    hechos = hechos_facturacion(tipo)
    solicitudes = filtrar_solicitudes_visibles(actor)
    if fuente.capacidades_operador:
        if not puede_recibir_aviso_operador(tipo, actor):
            return hechos.none()
        hechos = hechos.filter(Q(actor_id__isnull=True) | ~Q(actor_id=actor.subject_id))
    else:
        solicitudes = solicitudes.filter(tramite_base__solicitante_actor_id=str(actor.subject_id))
    return hechos.filter(solicitud_aviso_id__in=solicitudes.values("pk")).annotate(
        numero_visible=Subquery(
            solicitudes.filter(pk=OuterRef(fuente.solicitud_id)).values("numero_visible")[:1]
        )
    )


def hecho_facturacion_autorizado(aviso: Aviso, actor: Actor | None):
    if actor is None or actor.subject_id != aviso.destinatario_id:
        return None
    fuente = FUENTES_FACTURACION[aviso.tipo]
    return hechos_facturacion_visibles(aviso.tipo, actor).filter(
        pk=getattr(aviso, fuente.campo_aviso), solicitud_aviso_id=aviso.solicitud_id,
    ).first()
