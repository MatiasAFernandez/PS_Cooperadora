from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from avisos.configuracion import ConfiguracionAvisosForm
from facturacion.views import FacturacionView
from identidad.services import has_capability

from .formularios import CIRCUITOS, CampoEdicionForm, esquema_editor, guardar_campo
from .reportes import reporte_facturacion


class ConfiguracionView(FacturacionView):
    def comprobar(self, circuito):
        if not has_capability(self.actor, "gestion.configurar"):
            raise PermissionDenied
        if circuito not in dict(CIRCUITOS):
            raise Http404

    def get(self, request, circuito="GASTO"):
        self.comprobar(circuito)
        return self._mostrar(request, circuito)

    def post(self, request, circuito="GASTO"):
        self.comprobar(circuito)
        form = ConfiguracionAvisosForm(request.POST, circuito=circuito)
        if not form.is_valid():
            return self._mostrar(request, circuito, avisos_form=form, status=400)
        form.guardar()
        messages.success(request, "Configuración de avisos guardada.")
        destino = reverse("gestion:configuracion", args=[circuito])
        return redirect(f"{destino}?seccion=avisos#gestion-avisos")

    def _mostrar(self, request, circuito, *, avisos_form=None, status=200):
        revision, campos = esquema_editor(circuito)
        extra = {}
        if circuito == "GASTO":
            from gastos.views import contexto_catalogos

            extra = contexto_catalogos(self.actor)
            extra.pop("actor")
            extra["catalogos_abierto"] = request.GET.get("seccion") == "catalogos"
            extra["catalogos_next_url"] = (
                f"{reverse('gestion:configuracion', args=['GASTO'])}?seccion=catalogos"
            )
        return render(
            request,
            "gestion/configuracion.html",
            dict(
                actor=self.actor,
                circuito=circuito,
                revision=revision,
                campos=campos,
                avisos_form=avisos_form or ConfiguracionAvisosForm(circuito=circuito),
                avisos_abierto=avisos_form is not None or request.GET.get("seccion") == "avisos",
                **extra,
            ),
            status=status,
        )


class CampoView(ConfiguracionView):
    def mostrar(self, request, circuito, clave, form, status=200):
        return render(
            request,
            "gestion/campo.html",
            dict(
                actor=self.actor,
                circuito=circuito,
                clave=clave,
                form=form,
            ),
            status=status,
        )

    def get(self, request, circuito, clave=None):
        self.comprobar(circuito)
        if clave and not any(c["clave"] == clave for c in esquema_editor(circuito)[1]):
            raise Http404
        return self.mostrar(
            request, circuito, clave, CampoEdicionForm(circuito=circuito, clave=clave)
        )

    def post(self, request, circuito, clave=None):
        self.comprobar(circuito)
        form = CampoEdicionForm(request.POST, circuito=circuito, clave=clave)
        try:
            guardar_campo(self.actor, circuito, clave, request.POST)
        except ValidationError as exc:
            form.is_valid()
            if hasattr(exc, "message_dict"):
                for campo, errores in exc.message_dict.items():
                    for error in errores:
                        form.add_error(campo if campo in form.fields else None, error)
            else:
                form.add_error(None, " ".join(exc.messages))
            return self.mostrar(request, circuito, clave, form, 400)
        messages.success(request, "Configuración del formulario guardada.")
        return redirect("gestion:configuracion", circuito=circuito)


class ReporteFacturacionView(FacturacionView):
    def get(self, request):
        if not has_capability(self.actor, "facturacion.consultar_todas"):
            raise PermissionDenied
        try:
            orden = request.GET.get("orden", "cantidad")
            if orden not in {"cantidad", "solicitado", "neto"}:
                raise ValueError
            anio = int(request.GET.get("anio", timezone.localdate().year))
            if not 2000 <= anio <= 2100:
                raise ValueError
            cuatrimestre = (
                int(request.GET["cuatrimestre"]) if request.GET.get("cuatrimestre") else None
            )
            if cuatrimestre is not None and cuatrimestre not in {1, 2, 3}:
                raise ValueError
            trimestre = int(request.GET["trimestre"]) if request.GET.get("trimestre") else None
            if trimestre is not None and trimestre not in {1, 2, 3, 4}:
                raise ValueError
            if cuatrimestre and trimestre:
                raise ValueError
        except (ValueError, TypeError):
            return render(
                request,
                "gestion/reporte_facturacion.html",
                dict(
                    actor=self.actor,
                    anio=timezone.localdate().year,
                    error=(
                        "Revisá el año (2000–2100), el orden y elegí un solo trimestre "
                        "o cuatrimestre."
                    ),
                ),
                status=400,
            )
        return render(
            request,
            "gestion/reporte_facturacion.html",
            dict(
                actor=self.actor,
                anio=anio,
                cuatrimestre=cuatrimestre,
                trimestre=trimestre,
                cuatrimestres=range(1, 4),
                trimestres=range(1, 5),
                anios=range(max(anio, timezone.localdate().year), 1999, -1),
                reporte=reporte_facturacion(anio, cuatrimestre, orden, trimestre=trimestre),
                orden=orden,
            ),
        )
