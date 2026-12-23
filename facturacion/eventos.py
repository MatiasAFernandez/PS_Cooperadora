"""Servicios de dominio para gestión de Eventos / Congresos de facturación (#289)."""

from __future__ import annotations

from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction

from identidad.services import Actor

from .comprobantes import puede_registrar_comprobante
from .models_eventos import (
    EstadoEventoPublico,
    EventoPublicoFacturacion,
    ModoImporteEvento,
)
from .permissions import ObjetoNoVisibleError


def exigir_permiso_eventos(actor: object) -> None:
    """Exige permiso operativo de Facturación (misma política que Centro de Lotes Xubio)."""
    if not isinstance(actor, Actor) or not puede_registrar_comprobante(actor):
        raise PermissionDenied("No tenés permiso para gestionar eventos de facturación.")


def validar_estado_activacion(
    evento: EventoPublicoFacturacion,
    *,
    categorias_activas: int | None = None,
) -> None:
    """Valida precondiciones para que un evento pase o permanezca en estado ACTIVO."""
    if evento.fecha_inicio and evento.fecha_fin and evento.fecha_fin < evento.fecha_inicio:
        raise ValidationError(
            {"fecha_fin": "La fecha de fin no puede ser anterior a la fecha de inicio."}
        )
    if evento.modo_importe == ModoImporteEvento.FIJO:
        if evento.importe_fijo is None or evento.importe_fijo < Decimal("0.01"):
            raise ValidationError(
                {
                    "importe_fijo": (
                        "Para activar un evento con importe fijo debés indicar "
                        "un importe mayor o igual a $ 0,01."
                    )
                }
            )
    elif evento.modo_importe == ModoImporteEvento.CATEGORIAS:
        cantidad = (
            categorias_activas
            if categorias_activas is not None
            else evento.categorias_importe.filter(activa=True).count()
        )
        if cantidad < 1:
            raise ValidationError(
                "Para activar un evento por categorías debés tener al menos una categoría activa."
            )


def guardar_evento_publico(
    actor: Actor,
    *,
    form,
    formset,
    evento: EventoPublicoFacturacion | None = None,
) -> EventoPublicoFacturacion:
    """Persiste un evento y sus categorías en una transacción atómica."""
    exigir_permiso_eventos(actor)
    es_creacion = evento is None or evento.pk is None
    with transaction.atomic():
        instancia: EventoPublicoFacturacion = form.save(commit=False)
        instancia.nombre = " ".join((instancia.nombre or "").split())
        instancia.slug = (instancia.slug or "").strip().lower()
        instancia.descripcion = (instancia.descripcion or "").strip()
        instancia.prefijo_detalle = " ".join((instancia.prefijo_detalle or "").split())

        if es_creacion:
            instancia.creado_por_id = int(actor.subject_id)

        accion_codigo = form.cleaned_data.get("accion_codigo") or "mantener"
        codigo_acceso = (form.cleaned_data.get("codigo_acceso") or "").strip()
        if es_creacion:
            if codigo_acceso:
                instancia.establecer_codigo_acceso(codigo_acceso)
            else:
                instancia.quitar_codigo_acceso()
        elif accion_codigo == "establecer":
            instancia.establecer_codigo_acceso(codigo_acceso)
        elif accion_codigo == "quitar":
            instancia.quitar_codigo_acceso()

        if instancia.modo_importe != ModoImporteEvento.FIJO:
            instancia.importe_fijo = None

        instancia.clean()
        try:
            instancia.save()
            formset.instance = instancia
            categorias = formset.save(commit=False)
            for borrada in formset.deleted_objects:
                borrada.delete()
            for cat in categorias:
                cat.evento = instancia
                cat.nombre = " ".join((cat.nombre or "").split())
                if cat.orden is None:
                    cat.orden = 0
                cat.clean()
                cat.save()
        except IntegrityError as exc:
            raise ValidationError(
                "No pudimos guardar el evento por un conflicto de unicidad "
                "(verificá el slug y los nombres de categorías)."
            ) from exc

        if instancia.estado == EstadoEventoPublico.ACTIVO:
            validar_estado_activacion(instancia)

        return instancia


def cambiar_estado_evento(
    actor: Actor,
    evento_id: int,
    nuevo_estado: str,
) -> EventoPublicoFacturacion:
    """Ejecuta una transición explícita BORRADOR <-> ACTIVO <-> CERRADO con bloqueo de fila."""
    exigir_permiso_eventos(actor)
    estado_limpio = str(nuevo_estado or "").strip().upper()
    if estado_limpio not in EstadoEventoPublico.values:
        raise ValidationError("Seleccioná un estado válido para el evento.")

    with transaction.atomic():
        evento = (
            EventoPublicoFacturacion.objects.select_for_update()
            .filter(pk=evento_id)
            .first()
        )
        if evento is None:
            raise ObjetoNoVisibleError("Evento inexistente.")
        if estado_limpio == EstadoEventoPublico.ACTIVO:
            validar_estado_activacion(evento)
        evento.estado = estado_limpio
        evento.clean()
        evento.save(update_fields=["estado", "actualizado_en"])
        return evento
