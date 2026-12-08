"""Vista HTTP para la descarga del paquete de rendición mensual de gastos."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from gastos.rendicion_mensual import (
    ALCANCE_CERRADOS,
    ALCANCE_PAGADOS,
    CATEGORIAS_OPCIONES,
    CATEGORIAS_TODAS,
    MESES_ES,
    ORG_FECHA,
    ORGANIZACIONES_OPCIONES,
    RendicionMensualError,
    anios_disponibles_rendicion,
    generar_zip_rendicion_mensual,
    periodo_inicial_rendicion,
    puede_descargar_rendicion_mensual,
    resumen_rendicion_mensual,
)
from gastos.views_comunes import _enforce_actor


class RendicionMensualForm(forms.Form):
    """Selección de período y alcance del paquete mensual."""

    anio = forms.TypedChoiceField(label="Año", choices=(), coerce=int)
    mes = forms.TypedChoiceField(
        label="Mes",
        choices=[(idx, nombre) for idx, nombre in enumerate(MESES_ES, start=1)],
        coerce=int,
    )
    alcance = forms.ChoiceField(
        label="Alcance",
        required=False,
        initial=ALCANCE_PAGADOS,
        choices=[
            (ALCANCE_PAGADOS, "Todos los pagados del mes"),
            (ALCANCE_CERRADOS, "Solo trámites cerrados"),
        ],
    )
    organizacion = forms.ChoiceField(
        label="Organización de carpetas",
        required=False,
        initial=ORG_FECHA,
        choices=ORGANIZACIONES_OPCIONES,
    )
    incluir = forms.MultipleChoiceField(
        label="Documentos a incluir",
        choices=CATEGORIAS_OPCIONES,
        widget=forms.CheckboxSelectMultiple,
        initial=list(CATEGORIAS_TODAS),
        error_messages={
            "required": "Seleccioná al menos un tipo de documento para incluir en el paquete."
        },
    )

    def __init__(
        self,
        *args: Any,
        anios: list[int] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        lista_anios = sorted(set(anios or anios_disponibles_rendicion()), reverse=True)
        self.fields["anio"].choices = [(a, str(a)) for a in lista_anios]

    def clean_alcance(self) -> str:
        return self.cleaned_data.get("alcance") or ALCANCE_PAGADOS

    def clean_organizacion(self) -> str:
        return self.cleaned_data.get("organizacion") or ORG_FECHA


class RendicionMensualGastosView(View):
    """Vista previa (GET) y descarga del paquete ZIP + indice.csv (POST)."""

    http_method_names = ["get", "post"]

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

    def _render_pagina(
        self,
        request: HttpRequest,
        *,
        form: RendicionMensualForm,
        resumen: dict[str, Any] | None,
        error_rendicion: str | None = None,
        status: int = 200,
    ) -> HttpResponse:
        incluir_actual = form["incluir"].value()
        incluir_personalizado = (
            incluir_actual is not None
            and set(incluir_actual) != set(CATEGORIAS_TODAS)
        )
        org_actual = form["organizacion"].value() or ORG_FECHA
        opciones_abiertas = bool(
            org_actual != ORG_FECHA
            or incluir_personalizado
            or form["organizacion"].errors
            or form["incluir"].errors
        )
        return render(
            request,
            "gastos/rendicion_mensual.html",
            {
                "actor": self.actor,
                "form": form,
                "resumen": resumen,
                "anios_sugeridos": anios_disponibles_rendicion(),
                "opciones_abiertas": opciones_abiertas,
                "error_rendicion": error_rendicion,
            },
            status=status,
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        anio_def, mes_def = periodo_inicial_rendicion()
        anios = anios_disponibles_rendicion()
        claves_filtro = ("anio", "mes", "alcance", "organizacion", "incluir", "aplicar_filtros")
        if any(k in request.GET for k in claves_filtro):
            datos = request.GET.copy()
            datos.setdefault("anio", str(anio_def))
            datos.setdefault("mes", str(mes_def))
            datos.setdefault("alcance", ALCANCE_PAGADOS)
            datos.setdefault("organizacion", ORG_FECHA)
            if "incluir" not in datos and "aplicar_filtros" not in datos:
                datos.setlist("incluir", list(CATEGORIAS_TODAS))
            form = RendicionMensualForm(datos, anios=anios)
        else:
            form = RendicionMensualForm(
                initial={
                    "anio": anio_def,
                    "mes": mes_def,
                    "alcance": ALCANCE_PAGADOS,
                    "organizacion": ORG_FECHA,
                    "incluir": list(CATEGORIAS_TODAS),
                },
                anios=anios,
            )

        if form.is_bound:
            if not form.is_valid():
                return self._render_pagina(request, form=form, resumen=None, status=400)
            anio = form.cleaned_data["anio"]
            mes = form.cleaned_data["mes"]
            alcance = form.cleaned_data["alcance"]
            organizacion = form.cleaned_data["organizacion"]
            incluir = form.cleaned_data["incluir"]
        else:
            anio, mes = anio_def, mes_def
            alcance, organizacion, incluir = ALCANCE_PAGADOS, ORG_FECHA, list(CATEGORIAS_TODAS)

        try:
            resumen = resumen_rendicion_mensual(
                self.actor,
                anio=anio,
                mes=mes,
                alcance=alcance,
                organizacion=organizacion,
                incluir=incluir,
            )
        except RendicionMensualError as exc:
            return self._render_pagina(
                request,
                form=form,
                resumen=None,
                error_rendicion=str(exc),
                status=400,
            )

        return self._render_pagina(request, form=form, resumen=resumen)

    def post(self, request: HttpRequest) -> HttpResponse:
        datos = request.POST.copy()
        datos.setdefault("organizacion", ORG_FECHA)
        if "incluir" not in datos and "aplicar_filtros" not in datos:
            datos.setlist("incluir", list(CATEGORIAS_TODAS))
        form = RendicionMensualForm(datos, anios=anios_disponibles_rendicion())
        if not form.is_valid():
            return self._render_pagina(request, form=form, resumen=None, status=400)

        anio = form.cleaned_data["anio"]
        mes = form.cleaned_data["mes"]
        alcance = form.cleaned_data["alcance"]
        organizacion = form.cleaned_data["organizacion"]
        incluir = form.cleaned_data["incluir"]

        try:
            archivo_zip, nombre_zip = generar_zip_rendicion_mensual(
                self.actor,
                anio=anio,
                mes=mes,
                alcance=alcance,
                organizacion=organizacion,
                incluir=incluir,
            )
        except RendicionMensualError as exc:
            messages.warning(request, str(exc))
            query = urlencode(
                [
                    ("anio", anio),
                    ("mes", mes),
                    ("alcance", alcance),
                    ("organizacion", organizacion),
                    *[("incluir", cat) for cat in incluir],
                ]
            )
            return redirect(f"{reverse('gastos:rendicion_mensual')}?{query}")

        response = FileResponse(
            archivo_zip,
            as_attachment=True,
            filename=nombre_zip,
            content_type="application/zip",
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response
