"""Vista HTTP para descarga ZIP documental desde la bandeja /gastos/."""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from gastos.queries import visible_expenses
from gastos.rendicion_mensual import puede_descargar_rendicion_mensual
from gastos.views_bandeja import _construir_query_bandeja, resolver_queryset_filtrado_bandeja
from gastos.views_comunes import _enforce_actor
from gastos.zip_documental import (
    MAX_SOLICITUDES_ZIP_BANDEJA,
    MODO_ZIP_FILTRADAS,
    MODO_ZIP_SELECCIONADAS,
    ZipDocumentalBandejaError,
    generar_zip_documental_bandeja,
    parsear_ids_seleccionados,
)


class SolicitudGastoBandejaZipView(View):
    """Descarga ZIP documental de solicitudes seleccionadas o filtradas desde /gastos/."""

    http_method_names = ["post"]

    @method_decorator(never_cache)
    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        self.actor = result
        if not puede_descargar_rendicion_mensual(self.actor):
            raise PermissionDenied(
                "Necesitás permisos de consulta global de Gastos y recuperación de documentos."
            )
        return super().dispatch(request, *args, **kwargs)

    def _url_retorno(self, request: HttpRequest) -> str:
        retorno_qs = _construir_query_bandeja(
            request.POST,
            incluir_atencion=request.POST.get("atencion") == "1",
        )
        base = reverse("gastos:lista")
        return f"{base}?{retorno_qs.urlencode()}" if retorno_qs else base

    def post(self, request: HttpRequest) -> HttpResponse:
        url_retorno = self._url_retorno(request)
        modo = (request.POST.get("modo") or "").strip()

        if modo == MODO_ZIP_SELECCIONADAS:
            ids_seleccionados = parsear_ids_seleccionados(request.POST.getlist("solicitudes"))
            if not ids_seleccionados:
                messages.warning(
                    request,
                    "Seleccioná al menos una solicitud para descargar su paquete documental.",
                )
                return redirect(url_retorno)
            if len(ids_seleccionados) > MAX_SOLICITUDES_ZIP_BANDEJA:
                messages.warning(
                    request,
                    f"La selección supera el límite operativo de {MAX_SOLICITUDES_ZIP_BANDEJA} "
                    "solicitudes por paquete.",
                )
                return redirect(url_retorno)
            solicitudes_qs = visible_expenses(self.actor).filter(pk__in=ids_seleccionados)
        elif modo == MODO_ZIP_FILTRADAS:
            solicitudes_qs, filtro_form, _, _ = resolver_queryset_filtrado_bandeja(
                self.actor, request.POST
            )
            if not filtro_form.is_valid():
                messages.warning(
                    request,
                    "Corregí los filtros vigentes antes de descargar el paquete documental.",
                )
                return redirect(url_retorno)
        else:
            messages.warning(request, "Indicá un modo válido de descarga documental.")
            return redirect(url_retorno)

        try:
            archivo_zip, nombre_zip = generar_zip_documental_bandeja(
                self.actor,
                solicitudes_qs,
                modo=modo,
            )
        except ZipDocumentalBandejaError as exc:
            messages.warning(request, str(exc))
            return redirect(url_retorno)

        response = FileResponse(
            archivo_zip,
            as_attachment=True,
            filename=nombre_zip,
            content_type="application/zip",
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response
