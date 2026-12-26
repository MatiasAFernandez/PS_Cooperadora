"""Vistas HTTP para la rendición contable de gastos (ZIP) y descarga individual."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db.models.functions import Lower
from django.http import FileResponse, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from comunes.widgets import ComboboxSelect
from gastos.auth import has_capability
from gastos.models import CentroCosto, TipoFlujoGasto
from gastos.queries import visible_expenses
from gastos.rendicion_mensual import (
    ALCANCE_CERRADOS,
    ALCANCE_PAGADOS,
    CATEGORIAS_OPCIONES,
    CATEGORIAS_TODAS,
    ESTADO_DOC_TODOS,
    ESTADOS_DOC_OPCIONES,
    MESES_ES,
    MODO_PERIODO_MES,
    MODO_PERIODO_RANGO,
    ORG_FECHA,
    ORGANIZACIONES_OPCIONES,
    RendicionMensualError,
    anios_disponibles_rendicion,
    generar_zip_documentos_solicitud,
    generar_zip_rendicion_mensual,
    normalizar_categorias_incluir,
    periodo_inicial_rendicion,
    puede_descargar_rendicion_mensual,
    resumen_rendicion_mensual,
)
from gastos.views_comunes import _enforce_actor


def _centros_costo_opciones() -> list[tuple[str, str]]:
    centros = CentroCosto.objects.order_by(Lower("nombre"), "pk").values_list("pk", "nombre")
    return [("", "Todos los centros de costo"), *((str(pk), nombre) for pk, nombre in centros)]


def _solicitantes_opciones() -> list[tuple[str, str]]:
    usuario_model = get_user_model()
    usuarios = list(
        usuario_model.objects.filter(solicitudes_gasto__isnull=False)
        .distinct()
        .only("id", "first_name", "last_name", "username")
    )
    opciones: list[tuple[str, str]] = []
    for usuario in usuarios:
        nombre = usuario.get_full_name().strip()
        etiqueta = f"{nombre} ({usuario.username})" if nombre else usuario.username
        opciones.append((str(usuario.pk), etiqueta))
    opciones.sort(key=lambda item: (item[1].casefold(), int(item[0])))
    return [("", "Todos los solicitantes"), *opciones]


class RendicionMensualForm(forms.Form):
    """Selección de período, filtros contables y opciones del paquete ZIP."""

    modo_periodo = forms.ChoiceField(
        label="Tipo de período",
        required=False,
        initial=MODO_PERIODO_MES,
        choices=[
            (MODO_PERIODO_MES, "Mes calendario"),
            (MODO_PERIODO_RANGO, "Rango de fechas"),
        ],
    )
    anio = forms.TypedChoiceField(label="Año", required=False, choices=(), coerce=int)
    mes = forms.TypedChoiceField(
        label="Mes",
        required=False,
        choices=[(idx, nombre) for idx, nombre in enumerate(MESES_ES, start=1)],
        coerce=int,
    )
    fecha_desde = forms.DateField(
        label="Desde",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
    fecha_hasta = forms.DateField(
        label="Hasta",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
    alcance = forms.ChoiceField(
        label="Alcance",
        required=False,
        initial=ALCANCE_PAGADOS,
        choices=[
            (ALCANCE_PAGADOS, "Todos los pagados del período"),
            (ALCANCE_CERRADOS, "Solo trámites cerrados"),
        ],
    )
    centro_costo = forms.ChoiceField(
        label="Centro de costo",
        required=False,
        choices=(),
    )
    solicitante = forms.ChoiceField(
        label="Solicitante",
        required=False,
        choices=(),
        widget=ComboboxSelect(placeholder="Todos los solicitantes"),
    )
    proveedor = forms.CharField(
        label="Proveedor o CUIT",
        required=False,
        max_length=200,
        widget=forms.TextInput(
            attrs={
                "type": "search",
                "class": "form-control",
                "placeholder": "Nombre, razón social o CUIT",
            }
        ),
    )
    modalidad = forms.ChoiceField(
        label="Modalidad",
        required=False,
        choices=[
            ("", "Todas las modalidades"),
            (TipoFlujoGasto.COMPRA_DIRECTA, "Compra directa"),
            (TipoFlujoGasto.REINTEGRO, "Reintegro"),
        ],
    )
    solo_atp = forms.BooleanField(
        label="Solo pagos con retención ATP",
        required=False,
    )
    estado_documental = forms.ChoiceField(
        label="Estado documental",
        required=False,
        initial=ESTADO_DOC_TODOS,
        choices=ESTADOS_DOC_OPCIONES,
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
        centros: list[tuple[str, str]] | None = None,
        solicitantes: list[tuple[str, str]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        lista_anios = sorted(set(anios or anios_disponibles_rendicion()), reverse=True)
        self.fields["anio"].choices = [(a, str(a)) for a in lista_anios]
        self.fields["centro_costo"].choices = (
            centros if centros is not None else _centros_costo_opciones()
        )
        self.fields["solicitante"].choices = (
            solicitantes if solicitantes is not None else _solicitantes_opciones()
        )

    def clean_modo_periodo(self) -> str:
        return self.cleaned_data.get("modo_periodo") or MODO_PERIODO_MES

    def clean_alcance(self) -> str:
        return self.cleaned_data.get("alcance") or ALCANCE_PAGADOS

    def clean_organizacion(self) -> str:
        return self.cleaned_data.get("organizacion") or ORG_FECHA

    def clean_estado_documental(self) -> str:
        return self.cleaned_data.get("estado_documental") or ESTADO_DOC_TODOS

    def clean_centro_costo(self) -> int | None:
        val = (self.cleaned_data.get("centro_costo") or "").strip()
        if not val:
            return None
        return int(val)

    def clean_solicitante(self) -> int | None:
        val = (self.cleaned_data.get("solicitante") or "").strip()
        if not val:
            return None
        return int(val)

    def clean_proveedor(self) -> str:
        return (self.cleaned_data.get("proveedor") or "").strip()

    def _clean_fields(self) -> None:
        super()._clean_fields()
        modo = self.cleaned_data.get("modo_periodo")
        if modo == MODO_PERIODO_RANGO:
            self.errors.pop("anio", None)
            self.errors.pop("mes", None)
            self.cleaned_data.pop("anio", None)
            self.cleaned_data.pop("mes", None)
        elif modo == MODO_PERIODO_MES:
            self.errors.pop("fecha_desde", None)
            self.errors.pop("fecha_hasta", None)
            self.cleaned_data.pop("fecha_desde", None)
            self.cleaned_data.pop("fecha_hasta", None)

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        modo = cleaned.get("modo_periodo") or MODO_PERIODO_MES
        if modo == MODO_PERIODO_RANGO:
            fecha_desde = cleaned.get("fecha_desde")
            fecha_hasta = cleaned.get("fecha_hasta")
            if not fecha_desde:
                self.add_error("fecha_desde", "Indicá la fecha de inicio del rango.")
            if not fecha_hasta:
                self.add_error("fecha_hasta", "Indicá la fecha de fin del rango.")
            if fecha_desde and fecha_hasta and fecha_desde > fecha_hasta:
                self.add_error(
                    "fecha_hasta",
                    "La fecha hasta debe ser igual o posterior a la fecha desde.",
                )
        else:
            if not cleaned.get("mes"):
                self.add_error("mes", "Seleccioná un mes válido.")
            if not cleaned.get("anio"):
                self.add_error("anio", "Seleccioná un año válido.")
        return cleaned


def _normalizar_datos_request(
    raw: Any,
    *,
    anio_def: int,
    mes_def: int,
) -> Any:
    """Prepara QueryDict aplicando defaults y retrocompatibilidad con `incluir=respaldos`."""
    datos = raw.copy()
    tiene_rango = bool(
        (datos.get("fecha_desde") or "").strip() or (datos.get("fecha_hasta") or "").strip()
    )
    if not datos.get("modo_periodo"):
        datos["modo_periodo"] = MODO_PERIODO_RANGO if tiene_rango else MODO_PERIODO_MES
    if datos.get("modo_periodo") != MODO_PERIODO_RANGO:
        datos.setdefault("anio", str(anio_def))
        datos.setdefault("mes", str(mes_def))
    datos.setdefault("alcance", ALCANCE_PAGADOS)
    datos.setdefault("organizacion", ORG_FECHA)
    datos.setdefault("estado_documental", ESTADO_DOC_TODOS)
    if not (datos.get("solicitante") or "").strip() and (datos.get("solicitante_id") or "").strip():
        datos["solicitante"] = datos.get("solicitante_id", "").strip()
    if "incluir" in datos:
        datos.setlist("incluir", normalizar_categorias_incluir(datos.getlist("incluir")))
    elif "aplicar_filtros" not in datos:
        datos.setlist("incluir", list(CATEGORIAS_TODAS))
    return datos


class RendicionMensualGastosView(View):
    """Vista previa (GET) y descarga del paquete ZIP + indice.csv + xlsx (POST)."""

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

    def _contexto_volver(self, request: HttpRequest) -> dict[str, str]:
        desde = (request.GET.get("desde") or request.POST.get("desde") or "").strip().lower()
        if desde == "bandeja":
            return {
                "desde": "bandeja",
                "url_volver": reverse("gastos:lista"),
                "texto_volver": "Volver a Solicitudes de gasto",
            }
        return {
            "desde": "",
            "url_volver": reverse("gestion:reporte_gastos"),
            "texto_volver": "Volver a Reportes de gastos",
        }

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
        filtros_extra_activos = bool(
            (form["centro_costo"].value() or "")
            or (form["solicitante"].value() or "")
            or (form["proveedor"].value() or "").strip()
            or (form["modalidad"].value() or "")
            or form["solo_atp"].value()
            or ((form["estado_documental"].value() or ESTADO_DOC_TODOS) != ESTADO_DOC_TODOS)
            or form["centro_costo"].errors
            or form["solicitante"].errors
            or form["proveedor"].errors
            or form["modalidad"].errors
            or form["estado_documental"].errors
        )
        opciones_abiertas = bool(
            org_actual != ORG_FECHA
            or incluir_personalizado
            or filtros_extra_activos
            or form["organizacion"].errors
            or form["incluir"].errors
        )
        solicitante_etiqueta = ""
        if resumen and resumen.get("solicitante_id"):
            solicitante_etiqueta = dict(form.fields["solicitante"].choices).get(
                str(resumen["solicitante_id"]), ""
            )
        modo_actual = form["modo_periodo"].value() or MODO_PERIODO_MES
        volver = self._contexto_volver(request)
        return render(
            request,
            "gastos/rendicion_mensual.html",
            {
                "actor": self.actor,
                "form": form,
                "resumen": resumen,
                "anios_sugeridos": anios_disponibles_rendicion(),
                "opciones_abiertas": opciones_abiertas,
                "solicitante_etiqueta": solicitante_etiqueta,
                "modo_periodo_actual": modo_actual,
                "error_rendicion": error_rendicion,
                **volver,
            },
            status=status,
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        anio_def, mes_def = periodo_inicial_rendicion()
        anios = anios_disponibles_rendicion()
        centros = _centros_costo_opciones()
        solicitantes = _solicitantes_opciones()
        claves_filtro = (
            "modo_periodo",
            "anio",
            "mes",
            "fecha_desde",
            "fecha_hasta",
            "alcance",
            "centro_costo",
            "solicitante",
            "solicitante_id",
            "proveedor",
            "modalidad",
            "solo_atp",
            "estado_documental",
            "organizacion",
            "incluir",
            "aplicar_filtros",
        )
        if any(k in request.GET for k in claves_filtro):
            datos = _normalizar_datos_request(request.GET, anio_def=anio_def, mes_def=mes_def)
            form = RendicionMensualForm(
                datos, anios=anios, centros=centros, solicitantes=solicitantes
            )
        else:
            form = RendicionMensualForm(
                initial={
                    "modo_periodo": MODO_PERIODO_MES,
                    "anio": anio_def,
                    "mes": mes_def,
                    "alcance": ALCANCE_PAGADOS,
                    "estado_documental": ESTADO_DOC_TODOS,
                    "organizacion": ORG_FECHA,
                    "incluir": list(CATEGORIAS_TODAS),
                },
                anios=anios,
                centros=centros,
                solicitantes=solicitantes,
            )

        if form.is_bound:
            if not form.is_valid():
                return self._render_pagina(request, form=form, resumen=None, status=400)
            kwargs_resumen = {
                "modo_periodo": form.cleaned_data["modo_periodo"],
                "anio": form.cleaned_data.get("anio"),
                "mes": form.cleaned_data.get("mes"),
                "fecha_desde": form.cleaned_data.get("fecha_desde"),
                "fecha_hasta": form.cleaned_data.get("fecha_hasta"),
                "alcance": form.cleaned_data["alcance"],
                "organizacion": form.cleaned_data["organizacion"],
                "incluir": form.cleaned_data["incluir"],
                "centro_costo_id": form.cleaned_data.get("centro_costo"),
                "solicitante_id": form.cleaned_data.get("solicitante"),
                "proveedor": form.cleaned_data.get("proveedor") or "",
                "modalidad": form.cleaned_data.get("modalidad") or "",
                "solo_atp": bool(form.cleaned_data.get("solo_atp")),
                "estado_documental": form.cleaned_data["estado_documental"],
            }
        else:
            kwargs_resumen = {
                "modo_periodo": MODO_PERIODO_MES,
                "anio": anio_def,
                "mes": mes_def,
                "alcance": ALCANCE_PAGADOS,
                "organizacion": ORG_FECHA,
                "incluir": list(CATEGORIAS_TODAS),
                "estado_documental": ESTADO_DOC_TODOS,
            }

        try:
            resumen = resumen_rendicion_mensual(self.actor, **kwargs_resumen)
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
        anio_def, mes_def = periodo_inicial_rendicion()
        datos = _normalizar_datos_request(request.POST, anio_def=anio_def, mes_def=mes_def)
        form = RendicionMensualForm(
            datos,
            anios=anios_disponibles_rendicion(),
            centros=_centros_costo_opciones(),
            solicitantes=_solicitantes_opciones(),
        )
        if not form.is_valid():
            return self._render_pagina(request, form=form, resumen=None, status=400)

        modo_periodo = form.cleaned_data["modo_periodo"]
        anio = form.cleaned_data.get("anio")
        mes = form.cleaned_data.get("mes")
        fecha_desde = form.cleaned_data.get("fecha_desde")
        fecha_hasta = form.cleaned_data.get("fecha_hasta")
        alcance = form.cleaned_data["alcance"]
        organizacion = form.cleaned_data["organizacion"]
        incluir = form.cleaned_data["incluir"]
        centro_costo_id = form.cleaned_data.get("centro_costo")
        solicitante_id = form.cleaned_data.get("solicitante")
        proveedor = form.cleaned_data.get("proveedor") or ""
        modalidad = form.cleaned_data.get("modalidad") or ""
        solo_atp = bool(form.cleaned_data.get("solo_atp"))
        estado_documental = form.cleaned_data["estado_documental"]

        try:
            archivo_zip, nombre_zip = generar_zip_rendicion_mensual(
                self.actor,
                modo_periodo=modo_periodo,
                anio=anio,
                mes=mes,
                fecha_desde=fecha_desde,
                fecha_hasta=fecha_hasta,
                alcance=alcance,
                organizacion=organizacion,
                incluir=incluir,
                centro_costo_id=centro_costo_id,
                solicitante_id=solicitante_id,
                proveedor=proveedor,
                modalidad=modalidad,
                solo_atp=solo_atp,
                estado_documental=estado_documental,
            )
        except RendicionMensualError as exc:
            messages.warning(request, str(exc))
            params: list[tuple[str, Any]] = [
                ("modo_periodo", modo_periodo),
                ("alcance", alcance),
                ("organizacion", organizacion),
                ("estado_documental", estado_documental),
                *[("incluir", cat) for cat in incluir],
            ]
            if modo_periodo == MODO_PERIODO_RANGO and fecha_desde and fecha_hasta:
                params.append(("fecha_desde", fecha_desde.isoformat()))
                params.append(("fecha_hasta", fecha_hasta.isoformat()))
            else:
                params.append(("anio", anio))
                params.append(("mes", mes))
            if centro_costo_id is not None:
                params.append(("centro_costo", centro_costo_id))
            if solicitante_id is not None:
                params.append(("solicitante", solicitante_id))
            if proveedor:
                params.append(("proveedor", proveedor))
            if modalidad:
                params.append(("modalidad", modalidad))
            if solo_atp:
                params.append(("solo_atp", "1"))
            desde = (request.POST.get("desde") or "").strip().lower()
            if desde == "bandeja":
                params.append(("desde", "bandeja"))
            return redirect(f"{reverse('gastos:rendicion_mensual')}?{urlencode(params)}")

        response = FileResponse(
            archivo_zip,
            as_attachment=True,
            filename=nombre_zip,
            content_type="application/zip",
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response


class SolicitudGastoDocumentosZipView(View):
    """Descarga ZIP puntual de todos los documentos vigentes autorizados de un gasto."""

    http_method_names = ["post"]

    @method_decorator(never_cache)
    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        solicitud = get_object_or_404(
            visible_expenses(actor).select_related(
                "centro_costo",
                "solicitante",
                "pago_externo",
                "pago_externo__comprobante_bancario",
                "pago_externo__constancia_atp",
                "cierre",
            ),
            pk=pk,
        )
        if not has_capability(actor, "documentos.recuperar_contenido"):
            raise PermissionDenied("No tenés permiso para descargar documentos.")

        try:
            archivo_zip, nombre_zip = generar_zip_documentos_solicitud(actor, solicitud)
        except RendicionMensualError as exc:
            messages.warning(request, str(exc))
            return redirect("gastos:detalle", pk=solicitud.pk)

        response = FileResponse(
            archivo_zip,
            as_attachment=True,
            filename=nombre_zip,
            content_type="application/zip",
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response
