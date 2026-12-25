"""Vistas Django de gestión ABM de Eventos / Congresos de facturación (#289)."""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import redirect, render

from avisos.correo import ConfiguracionCorreoInvalida, validar_url_base_avisos

from .eventos import cambiar_estado_evento, exigir_permiso_eventos, guardar_evento_publico
from .forms_eventos import CategoriaImporteFormSet, EventoPublicoForm
from .models import EstadoSolicitudFacturacion
from .models_eventos import EstadoEventoPublico, EventoPublicoFacturacion
from .views import FacturacionView, _errores, _marcar_campos_invalidos

_ETIQUETAS_ESTADO_EXITO = {
    EstadoEventoPublico.BORRADOR: "pasó a borrador",
    EstadoEventoPublico.ACTIVO: "quedó activo",
    EstadoEventoPublico.CERRADO: "quedó cerrado",
}


def _marcar_errores_formset(formset) -> None:
    for form in formset.forms:
        _marcar_campos_invalidos(form)


def _queryset_eventos_listado():
    return EventoPublicoFacturacion.objects.annotate(
        solicitudes_count=Count(
            "solicitudes",
            filter=~Q(solicitudes__estado=EstadoSolicitudFacturacion.BORRADOR_TECNICO),
            distinct=True,
        ),
        categorias_activas_count=Count(
            "categorias_importe",
            filter=Q(categorias_importe__activa=True),
            distinct=True,
        ),
    ).order_by("-creado_en", "-pk")


def _base_url_publica_eventos() -> str | None:
    try:
        return validar_url_base_avisos()
    except ConfiguracionCorreoInvalida:
        return None


def _url_publica_absoluta(
    request,
    evento: EventoPublicoFacturacion,
    *,
    base_url: str | None = None,
) -> str:
    ruta = evento.url_publica_proyectada
    if base_url:
        return f"{base_url}{ruta}"
    return request.build_absolute_uri(ruta)


def _contexto_lista_eventos(
    actor,
    request,
    *,
    errores_estado: list[str] | None = None,
) -> dict[str, Any]:
    pagina = Paginator(_queryset_eventos_listado(), 25).get_page(request.GET.get("page"))
    base_url = _base_url_publica_eventos()
    for evento in pagina.object_list:
        evento.url_publica_absoluta = _url_publica_absoluta(
            request, evento, base_url=base_url
        )
    return {
        "actor": actor,
        "pagina": pagina,
        "is_paginated": pagina.has_other_pages(),
        "total_eventos": pagina.paginator.count,
        "errores_estado": list(errores_estado or []),
    }


def _contexto_formulario_evento(
    actor,
    request,
    *,
    form,
    formset,
    evento: EventoPublicoFacturacion | None = None,
    errores_estado: list[str] | None = None,
) -> dict[str, Any]:
    _marcar_campos_invalidos(form)
    _marcar_errores_formset(formset)
    es_edicion = bool(evento and evento.pk)
    solicitudes_count = 0
    url_publica_absoluta = ""
    if es_edicion:
        solicitudes_count = (
            evento.solicitudes.exclude(estado=EstadoSolicitudFacturacion.BORRADOR_TECNICO).count()
        )
        url_publica_absoluta = _url_publica_absoluta(
            request, evento, base_url=_base_url_publica_eventos()
        )
    return {
        "actor": actor,
        "form": form,
        "formset": formset,
        "evento": evento,
        "es_edicion": es_edicion,
        "url_publica_absoluta": url_publica_absoluta,
        "titulo": (
            f"Editar evento: {evento.nombre}"
            if es_edicion
            else "Nuevo evento de facturación"
        ),
        "solicitudes_count": solicitudes_count,
        "errores_estado": list(errores_estado or []),
    }


class ListaEventosPublicosView(FacturacionView):
    """Listado operativo de eventos / congresos de facturación."""

    def get(self, request):
        exigir_permiso_eventos(self.actor)
        return render(
            request,
            "facturacion/eventos_lista.html",
            _contexto_lista_eventos(self.actor, request),
        )


class CrearEventoPublicoView(FacturacionView):
    """Alta de un nuevo evento público de facturación."""

    def get(self, request):
        exigir_permiso_eventos(self.actor)
        form = EventoPublicoForm()
        formset = CategoriaImporteFormSet(prefix="categorias")
        return render(
            request,
            "facturacion/evento_form.html",
            _contexto_formulario_evento(self.actor, request, form=form, formset=formset),
        )

    def post(self, request):
        exigir_permiso_eventos(self.actor)
        form = EventoPublicoForm(request.POST)
        formset = CategoriaImporteFormSet(request.POST, prefix="categorias")
        form_valido = form.is_valid()
        formset_valido = formset.is_valid()
        if not (form_valido and formset_valido):
            return render(
                request,
                "facturacion/evento_form.html",
                _contexto_formulario_evento(self.actor, request, form=form, formset=formset),
                status=400,
            )
        try:
            evento = guardar_evento_publico(self.actor, form=form, formset=formset)
        except ValidationError as exc:
            _errores(form, exc)
            return render(
                request,
                "facturacion/evento_form.html",
                _contexto_formulario_evento(self.actor, request, form=form, formset=formset),
                status=400,
            )
        messages.success(request, f"Evento «{evento.nombre}» creado.")
        return redirect("facturacion:eventos_lista")


class EditarEventoPublicoView(FacturacionView):
    """Edición de un evento público existente y sus categorías de importe."""

    def _evento(self, evento_id: int) -> EventoPublicoFacturacion:
        evento = EventoPublicoFacturacion.objects.filter(pk=evento_id).first()
        if evento is None:
            raise Http404
        return evento

    def get(self, request, evento_id: int):
        exigir_permiso_eventos(self.actor)
        evento = self._evento(evento_id)
        form = EventoPublicoForm(instance=evento)
        formset = CategoriaImporteFormSet(instance=evento, prefix="categorias")
        return render(
            request,
            "facturacion/evento_form.html",
            _contexto_formulario_evento(
                self.actor, request, form=form, formset=formset, evento=evento
            ),
        )

    def post(self, request, evento_id: int):
        exigir_permiso_eventos(self.actor)
        evento = self._evento(evento_id)
        form = EventoPublicoForm(request.POST, instance=evento)
        formset = CategoriaImporteFormSet(request.POST, instance=evento, prefix="categorias")
        form_valido = form.is_valid()
        formset_valido = formset.is_valid()
        if not (form_valido and formset_valido):
            return render(
                request,
                "facturacion/evento_form.html",
                _contexto_formulario_evento(
                    self.actor, request, form=form, formset=formset, evento=evento
                ),
                status=400,
            )
        try:
            evento = guardar_evento_publico(
                self.actor, form=form, formset=formset, evento=evento
            )
        except ValidationError as exc:
            _errores(form, exc)
            return render(
                request,
                "facturacion/evento_form.html",
                _contexto_formulario_evento(
                    self.actor, request, form=form, formset=formset, evento=evento
                ),
                status=400,
            )
        messages.success(request, f"Evento «{evento.nombre}» actualizado.")
        return redirect("facturacion:eventos_lista")


class CambiarEstadoEventoView(FacturacionView):
    """Transición explícita de estado (BORRADOR <-> ACTIVO <-> CERRADO)."""

    def post(self, request, evento_id: int):
        exigir_permiso_eventos(self.actor)
        nuevo_estado = (request.POST.get("estado") or "").strip().upper()
        volver = (request.POST.get("volver") or "lista").strip().lower()
        try:
            evento = cambiar_estado_evento(self.actor, evento_id, nuevo_estado)
        except ValidationError as exc:
            mensajes = list(exc.messages)
            if volver == "editar":
                evento_actual = EventoPublicoFacturacion.objects.filter(pk=evento_id).first()
                if evento_actual is None:
                    raise Http404 from exc
                form = EventoPublicoForm(instance=evento_actual)
                formset = CategoriaImporteFormSet(instance=evento_actual, prefix="categorias")
                return render(
                    request,
                    "facturacion/evento_form.html",
                    _contexto_formulario_evento(
                        self.actor,
                        request,
                        form=form,
                        formset=formset,
                        evento=evento_actual,
                        errores_estado=mensajes,
                    ),
                    status=400,
                )
            return render(
                request,
                "facturacion/eventos_lista.html",
                _contexto_lista_eventos(self.actor, request, errores_estado=mensajes),
                status=400,
            )
        accion_texto = _ETIQUETAS_ESTADO_EXITO.get(evento.estado, "cambió de estado")
        messages.success(request, f"El evento «{evento.nombre}» {accion_texto}.")
        if volver == "editar":
            return redirect("facturacion:eventos_editar", evento_id=evento.pk)
        return redirect("facturacion:eventos_lista")
