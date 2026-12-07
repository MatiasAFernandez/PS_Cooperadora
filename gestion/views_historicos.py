"""Reportes y configuración de la serie histórica de Gastos."""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from gastos.importacion_historica import (
    analizar_archivo,
    cambiar_estado_lote,
    confirmar_lote,
    contexto_previa,
    lotes_gastos,
)
from gastos.models_historicos import IndiceIPCMensual, LoteImportacionHistorica
from gastos.reportes_historicos import contexto_reporte_historico, fuentes_historicas
from gastos.serie_ipc import guardar_serie_ipc, leer_serie_ipc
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
        if self.actor is None and (
            settings.DEMO_IDENTITY_ENABLED or settings.LOCAL_IDENTITY_ENABLED
        ):
            return redirect_to_login(request.get_full_path())
        if not has_capability(self.actor, self.capacidad):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


class ReporteHistoricoView(HistoricosView):
    capacidad = "gastos.consultar_todas"

    def get(self, request):
        origen = fuentes_historicas()
        form = FiltrosHistoricosForm(request.GET or None, anios=origen[-1])
        valido = not form.is_bound or form.is_valid()
        reporte = (
            contexto_reporte_historico(
                form.cleaned_data if form.is_bound else {},
                origen=origen,
            )
            if valido
            else None
        )
        return render(
            request,
            "gestion/reporte_historico.html",
            {
                "actor": self.actor,
                "form": form,
                "reporte": reporte,
                "puede_gestionar_historicos": has_capability(self.actor, "gestion.configurar"),
            },
            status=200 if valido else 400,
        )


class ConfiguracionHistoricosView(HistoricosView):
    def _mostrar(self, request, *, status=200, **contexto):
        indices = IndiceIPCMensual.objects.all()
        contexto.setdefault("archivo_form", ArchivoHistoricoForm())
        contexto.setdefault("series_form", ArchivoIPCForm(prefix="serie"))
        if "mes_form" not in contexto:
            editar_id = request.GET.get("ipc", "")
            indice = None
            if editar_id.isascii() and editar_id.isdecimal() and len(editar_id) < 19:
                indice = indices.filter(pk=int(editar_id)).first()
            inicial = (
                {clave: getattr(indice, clave) for clave in MesIPCForm.base_fields}
                if indice
                else None
            )
            contexto["mes_form"] = MesIPCForm(initial=inicial, prefix="mes")
        return render(
            request,
            "gestion/configuracion.html",
            {
                "actor": self.actor,
                "circuito": "GASTO",
                "seccion": "historicos",
                "puede_administrar_proveedores": has_capability(
                    self.actor, "gastos.registrar_pago"
                ),
                "puede_consultar_reporte": has_capability(self.actor, "gastos.consultar_todas"),
                "lotes": Paginator(
                    lotes_gastos().select_related(
                        "importado_por",
                        "anulado_por",
                        "reactivado_por",
                    ),
                    10,
                ).get_page(request.GET.get("lote_pagina")),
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
                    fuente=form.cleaned_data["fuente"],
                )
            except ValidationError as exc:
                form.add_error("archivo", exc)
            else:
                guardar_serie_ipc(registros, request.user)
                messages.success(request, f"Se guardaron {len(registros)} meses de IPC.")
                return redirect("gestion:configuracion_historicos")
        return self._mostrar(request, series_form=form, status=400)

    def _guardar_mes(self, request):
        form = MesIPCForm(request.POST, prefix="mes")
        if form.is_valid():
            guardar_serie_ipc([IndiceIPCMensual(**form.cleaned_data)], request.user)
            messages.success(request, "Mes de IPC guardado.")
            return redirect("gestion:configuracion_historicos")
        return self._mostrar(request, mes_form=form, status=400)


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
