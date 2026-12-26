"""Selección del período y descarga privada de documentos de Facturación."""

from django import forms
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, QueryDict
from django.shortcuts import render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache

from .descarga_documental import (
    DescargaDocumentalError,
    generar_zip_documentacion,
    puede_descargar_documentacion,
    validar_periodo_documental,
)
from .views import _CLAVES_BANDEJA_FACTURACION, FacturacionView, contexto_bandeja_facturacion
from .zip_bandeja import generar_zip_bandeja


class PeriodoDocumentacionForm(forms.Form):
    desde = forms.DateField(
        label="Desde", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        input_formats=["%Y-%m-%d"],
    )
    hasta = forms.DateField(
        label="Hasta", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        input_formats=["%Y-%m-%d"],
    )

    def clean(self):
        datos = super().clean()
        if "desde" in datos and "hasta" in datos:
            try:
                validar_periodo_documental(datos["desde"], datos["hasta"])
            except DescargaDocumentalError as exc:
                raise forms.ValidationError(str(exc)) from exc
        return datos


@method_decorator(never_cache, name="dispatch")
class DescargaDocumentalFacturacionView(FacturacionView):
    def _comprobar_permiso(self):
        if not puede_descargar_documentacion(self.actor):
            raise PermissionDenied(
                "Necesitás consulta global de Facturación y descarga documental."
            )

    def _mostrar(self, request, form, *, error=None, status=200):
        return render(
            request, "facturacion/descarga_documental.html",
            {"actor": self.actor, "form": form, "error_descarga": error}, status=status,
        )

    def get(self, request):
        self._comprobar_permiso()
        hoy = timezone.localdate()
        if "desde" in request.GET or "hasta" in request.GET:
            form = PeriodoDocumentacionForm(request.GET)
            return self._mostrar(request, form, status=200 if form.is_valid() else 400)
        form = PeriodoDocumentacionForm(initial={"desde": hoy.replace(day=1), "hasta": hoy})
        return self._mostrar(request, form)

    def post(self, request):
        self._comprobar_permiso()
        form = PeriodoDocumentacionForm(request.POST)
        if not form.is_valid():
            return self._mostrar(request, form, status=400)
        try:
            archivo, nombre = generar_zip_documentacion(self.actor, **form.cleaned_data)
        except DescargaDocumentalError as exc:
            return self._mostrar(request, form, error=str(exc), status=400)
        respuesta = FileResponse(
            archivo, as_attachment=True, filename=nombre, content_type="application/zip",
        )
        respuesta["X-Content-Type-Options"] = "nosniff"
        return respuesta


@method_decorator(never_cache, name="dispatch")
class DescargaZipBandejaFacturacionView(FacturacionView):
    """Descarga documental ZIP desde /facturacion/ por solicitud y categorías (#320)."""

    http_method_names = ["post"]

    def _comprobar_permiso(self):
        if not puede_descargar_documentacion(self.actor):
            raise PermissionDenied(
                "Necesitás consulta global de Facturación y descarga documental."
            )

    def http_method_not_allowed(self, request, *args, **kwargs):
        self._comprobar_permiso()
        return super().http_method_not_allowed(request, *args, **kwargs)

    @staticmethod
    def _parametros_bandeja(request) -> QueryDict:
        parametros = QueryDict(mutable=True)
        for clave in _CLAVES_BANDEJA_FACTURACION:
            if clave in request.POST:
                parametros[clave] = request.POST.get(clave, "")
        return parametros

    def post(self, request):
        self._comprobar_permiso()
        modo = (request.POST.get("modo") or "").strip()
        categorias = request.POST.getlist("categorias")
        solicitudes = request.POST.getlist("solicitudes")
        parametros = self._parametros_bandeja(request)
        try:
            archivo, nombre = generar_zip_bandeja(
                self.actor,
                modo=modo,
                categorias=categorias,
                solicitud_ids=solicitudes,
                filtros=parametros,
            )
        except DescargaDocumentalError as exc:
            contexto = contexto_bandeja_facturacion(
                self.actor,
                parametros,
                zip_error=str(exc),
                zip_categorias=categorias,
                zip_seleccionadas=solicitudes,
            )
            return render(request, "facturacion/lista.html", contexto, status=400)
        respuesta = FileResponse(
            archivo,
            as_attachment=True,
            filename=nombre,
            content_type="application/zip",
        )
        respuesta["X-Content-Type-Options"] = "nosniff"
        return respuesta
