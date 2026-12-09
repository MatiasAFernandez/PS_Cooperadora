"""Reportes y configuración de la serie histórica de Gastos."""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from gastos.importacion_historica import (
    analizar_archivo,
    cambiar_estado_lote,
    confirmar_lote,
    contexto_previa,
    lotes_activos,
    lotes_gastos,
)
from gastos.models_historicos import IndiceIPCMensual, LoteImportacionHistorica
from gastos.planillas_historicas import MAX_ARCHIVO
from gastos.reportes_historicos import contexto_reporte_historico, fuentes_historicas
from gastos.serie_ipc import guardar_serie_ipc, leer_serie_ipc, periodo_siguiente
from gestion.forms_historicos import (
    ArchivoHistoricoForm,
    ArchivoIPCForm,
    FiltrosHistoricosForm,
    MesIPCForm,
)
from gestion.previa_historica import descartar_previa, guardar_previa, leer_previa
from identidad.services import has_capability, resolve_actor


class HistoricosView(View):
    capacidad = "gestion.configurar"

    @method_decorator(never_cache)
    def dispatch(self, request, *args, **kwargs):
        self.actor = resolve_actor(request)
        if (
            self.actor is None
            and settings.LOCAL_IDENTITY_ENABLED
            and not request.user.is_authenticated
        ):
            return redirect_to_login(request.get_full_path())
        if not has_capability(self.actor, self.capacidad):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


class ReporteHistoricoView(HistoricosView):
    capacidad = "gastos.consultar_todas"

    def get(self, request):
        origen = fuentes_historicas()
        anios_disponibles = origen[-1]
        anio_ref = max(anios_disponibles) if anios_disponibles else timezone.localdate().year
        desde_3_anios = max(1, anio_ref - 2)
        desde_5_anios = max(1, anio_ref - 4)

        form = FiltrosHistoricosForm(request.GET or None, anios=anios_disponibles)
        valido = not form.is_bound or form.is_valid()
        datos = form.cleaned_data if form.is_bound and valido else {}
        reporte = contexto_reporte_historico(datos, origen=origen) if valido else None
        anio_desde = datos.get("anio_desde")
        anio_hasta = datos.get("anio_hasta")
        if not anio_desde and not anio_hasta:
            periodo_rapido = "todos"
        elif anio_desde == desde_5_anios and not anio_hasta:
            periodo_rapido = "ultimos_5"
        elif anio_desde == desde_3_anios and not anio_hasta:
            periodo_rapido = "ultimos_3"
        else:
            periodo_rapido = "manual"
        filtros_avanzados_activos = sum(
            [
                bool(anio_desde and periodo_rapido == "manual"),
                bool(anio_hasta),
                bool(datos.get("fuente") and datos.get("fuente") != "combinada"),
                len(datos.get("excluir") or []),
            ]
        )
        if reporte is not None:
            moneda_actual = reporte["moneda"]
        else:
            moneda_actual = request.GET.get("moneda") or "nominal"
            if moneda_actual not in {"nominal", "constante"}:
                moneda_actual = "nominal"
        return render(
            request,
            "gestion/reporte_historico.html",
            {
                "actor": self.actor,
                "form": form,
                "reporte": reporte,
                "moneda_actual": moneda_actual,
                "periodo_rapido": periodo_rapido,
                "desde_3_anios": desde_3_anios,
                "desde_5_anios": desde_5_anios,
                "filtros_avanzados_activos": filtros_avanzados_activos,
                "abrir_mas_filtros": bool(
                    filtros_avanzados_activos
                    or form["anio_desde"].errors
                    or form["anio_hasta"].errors
                    or form["excluir"].errors
                    or form["fuente"].errors
                ),
                "puede_gestionar_historicos": has_capability(self.actor, "gestion.configurar"),
            },
            status=200 if valido else 400,
        )


class ConfiguracionHistoricosView(HistoricosView):
    def _buscar_indice(self, valor):
        if valor.isascii() and valor.isdecimal() and len(valor) < 19:
            return IndiceIPCMensual.objects.filter(pk=int(valor)).first()
        return None

    def _mostrar(self, request, *, status=200, **contexto):
        indices = IndiceIPCMensual.objects.all()
        ultimo_indice = indices.first()
        siguiente_periodo = (
            periodo_siguiente(ultimo_indice.anio, ultimo_indice.mes) if ultimo_indice else None
        )
        accion_ipc = request.GET.get("ipc_accion")
        panel_ipc = contexto.pop(
            "panel_ipc", accion_ipc if accion_ipc in {"importar", "agregar"} else None
        )
        contexto.setdefault("archivo_form", ArchivoHistoricoForm())
        contexto.setdefault("series_form", ArchivoIPCForm(prefix="serie"))
        if "mes_form" not in contexto:
            indice = self._buscar_indice(request.GET.get("ipc", ""))
            if indice:
                panel_ipc = "editar"
                contexto["indice_editado"] = indice
            contexto["mes_form"] = MesIPCForm(
                indice=indice,
                periodo_inicial=None if indice else siguiente_periodo,
                prefix="mes",
            )
        lotes_qs = lotes_gastos().select_related(
            "importado_por",
            "anulado_por",
            "reactivado_por",
        )
        return render(
            request,
            "gestion/configuracion.html",
            {
                "actor": self.actor,
                "circuito": "GASTO",
                "seccion": "historicos",
                "vista_ipc": bool(
                    panel_ipc in {"importar", "agregar", "editar"}
                    or request.GET.get("vista") == "ipc"
                    or request.GET.get("ipc_pagina")
                ),
                "panel_ipc": panel_ipc,
                "ultimo_indice": ultimo_indice,
                "siguiente_periodo": siguiente_periodo,
                "total_indices": indices.count(),
                "lotes_activos_count": lotes_activos().count(),
                "puede_ver_reporte_gastos": has_capability(self.actor, "gastos.consultar_todas"),
                "limite_planilla": MAX_ARCHIVO,
                "puede_administrar_proveedores": has_capability(
                    self.actor, "gastos.registrar_pago"
                ),
                "lotes": Paginator(lotes_qs, 10).get_page(request.GET.get("lote_pagina")),
                "indices": Paginator(indices, 12).get_page(request.GET.get("ipc_pagina")),
                **contexto,
            },
            status=status,
        )

    def get(self, request):
        return self._mostrar(request)

    def post(self, request):
        accion = request.POST.get("accion")
        if accion == "previsualizar":
            return self._previsualizar(request)
        if accion == "confirmar":
            return self._confirmar(request)
        if accion == "cancelar":
            descartar_previa(request, token=request.POST.get("token", ""))
            return redirect("gestion:configuracion_historicos")
        if accion == "ipc_csv":
            return self._importar_ipc(request)
        if accion == "ipc_mes":
            return self._guardar_mes(request)
        return HttpResponseBadRequest("Acción inválida.")

    def _previsualizar(self, request):
        form = ArchivoHistoricoForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                plan = analizar_archivo(form.cleaned_data["archivo"])
                previa = contexto_previa(plan)
                token = None
                if plan["filas"]:
                    token = guardar_previa(request, plan)
                else:
                    descartar_previa(request)
                return self._mostrar(request, previa=previa, token=token)
            except ValidationError as exc:
                form.add_error("archivo", exc)
            except OSError:
                form.add_error("archivo", "No se pudo guardar la vista previa. Volvé a intentar.")
        return self._mostrar(request, archivo_form=form, status=400)

    def _confirmar(self, request):
        token = request.POST.get("token")
        try:
            plan = leer_previa(request, token)
            lote = confirmar_lote(plan, request.user)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
            return self._mostrar(request, status=400)
        except OSError:
            messages.error(request, "No se pudo abrir la vista previa. Volvé a cargar el archivo.")
            return self._mostrar(request, status=400)
        descartar_previa(request, token=token)
        messages.success(
            request,
            f"Lote #{lote.pk} importado: {lote.filas_importadas} filas, "
            f"{lote.filas_duplicadas} duplicadas y {lote.filas_error} con error.",
        )
        return redirect("gestion:configuracion_historicos")

    def _importar_ipc(self, request):
        form = ArchivoIPCForm(request.POST, request.FILES, prefix="serie")
        if form.is_valid():
            try:
                registros = leer_serie_ipc(
                    form.cleaned_data["archivo"],
                    fuente=form.cleaned_data["fuente"] or "CSV manual",
                )
            except ValidationError as exc:
                form.add_error("archivo", exc)
            else:
                guardar_serie_ipc(registros, request.user)
                messages.success(request, f"Se guardaron {len(registros)} meses de IPC.")
                return redirect(f"{reverse('gestion:configuracion_historicos')}?vista=ipc")
        return self._mostrar(request, series_form=form, panel_ipc="importar", status=400)

    def _guardar_mes(self, request):
        editar_id = request.POST.get("indice_id", "")
        indice = self._buscar_indice(editar_id)
        if editar_id and indice is None:
            raise Http404
        form = MesIPCForm(request.POST, indice=indice, prefix="mes")
        if form.is_valid():
            guardar_serie_ipc([IndiceIPCMensual(**form.cleaned_data)], request.user)
            messages.success(request, "Mes de IPC guardado.")
            return redirect(f"{reverse('gestion:configuracion_historicos')}?vista=ipc")
        return self._mostrar(
            request,
            mes_form=form,
            panel_ipc="editar" if indice else "agregar",
            indice_editado=indice,
            status=400,
        )


class EstadoLoteHistoricoView(HistoricosView):
    def post(self, request, pk):
        accion = request.POST.get("accion")
        if accion not in {"anular", "reactivar"}:
            return HttpResponseBadRequest("Acción inválida.")
        try:
            cambio = cambiar_estado_lote(pk, activar=accion == "reactivar", usuario=request.user)
        except LoteImportacionHistorica.DoesNotExist as exc:
            raise Http404 from exc
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        else:
            if cambio:
                estado = "anulado" if accion == "anular" else "reactivado"
                messages.success(request, f"Lote #{pk} {estado}.")
        return redirect("gestion:configuracion_historicos")
