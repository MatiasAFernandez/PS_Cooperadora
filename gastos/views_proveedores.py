"""Vistas administrativas del catálogo de proveedores frecuentes de Gastos."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
from django.views import View

from gastos.models import ProveedorFrecuente
from gastos.proveedores_frecuentes import (
    ProveedorFrecuenteEdicionForm,
    ProveedorFrecuenteForm,
)
from gastos.views import (
    _enforce_actor,
    _parsear_estado_activo_destino,
    _puede_administrar_proveedores_frecuentes,
    _render_error_catalogos,
    _resolver_retorno_catalogos,
    contexto_catalogos,
)


class ProveedorFrecuenteGestionView(View):
    """Alta y edición de proveedores frecuentes desde Catálogos / Configuración."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        if not _puede_administrar_proveedores_frecuentes(actor):
            raise PermissionDenied("No tenés permiso para administrar proveedores frecuentes.")

        destino, _ = _resolver_retorno_catalogos(request, actor)
        action = request.POST.get("action", "")

        if action == "crear_proveedor":
            form = ProveedorFrecuenteForm(request.POST)
            if form.is_valid():
                try:
                    proveedor = form.save()
                except ValidationError as exc:
                    form.add_error(None, exc)
                else:
                    messages.success(
                        request,
                        f"Proveedor frecuente «{proveedor.nombre}» registrado correctamente.",
                    )
                    return redirect(destino)
            ctx = contexto_catalogos(actor)
            ctx["proveedor_form"] = form
            return _render_error_catalogos(request, actor, ctx)

        if action == "editar_proveedor":
            raw_id = request.POST.get("proveedor_id", "").strip()
            if not raw_id.isdigit():
                messages.error(request, "No se pudo identificar el proveedor a editar.")
                return redirect(destino)
            proveedor = get_object_or_404(ProveedorFrecuente, pk=int(raw_id))
            edicion_form = ProveedorFrecuenteEdicionForm(request.POST, instance=proveedor)
            if edicion_form.is_valid():
                try:
                    actualizado = edicion_form.save()
                except ValidationError as exc:
                    edicion_form.add_error(None, exc)
                else:
                    messages.success(
                        request,
                        f"Proveedor frecuente «{actualizado.nombre}» actualizado correctamente.",
                    )
                    return redirect(destino)
            ctx = contexto_catalogos(actor)
            ctx["proveedor_editado_id"] = proveedor.pk
            ctx["proveedor_edicion_form"] = edicion_form
            return _render_error_catalogos(request, actor, ctx)

        messages.error(request, "Acción administrativa no reconocida.")
        return redirect(destino)


class ProveedorFrecuenteToggleView(View):
    """Desactivación o reactivación lógica idempotente de un proveedor frecuente."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        if not _puede_administrar_proveedores_frecuentes(actor):
            raise PermissionDenied("No tenés permiso para administrar proveedores frecuentes.")

        estado_destino = _parsear_estado_activo_destino(request)
        if estado_destino is None:
            return HttpResponseBadRequest("Estado destino inválido.")

        destino, _ = _resolver_retorno_catalogos(request, actor)
        proveedor = get_object_or_404(ProveedorFrecuente, pk=pk)
        if proveedor.activo != estado_destino:
            proveedor.activo = estado_destino
            proveedor.save(update_fields=["activo", "actualizado_en"])
            estado_txt = "reactivado" if proveedor.activo else "desactivado"
            messages.success(request, f"Proveedor frecuente «{proveedor.nombre}» {estado_txt}.")
        else:
            estado_actual = "activo" if proveedor.activo else "inactivo"
            messages.info(
                request,
                f"El proveedor frecuente «{proveedor.nombre}» ya se encontraba {estado_actual}.",
            )
        return redirect(destino)
