from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers

from comunes.models import Circuito
from facturacion.forms import LimiteMoraFacturacionForm
from facturacion.models import CambioLimiteMoraFacturacion
from facturacion.mora import cambiar_limite_mora_facturacion, limite_mora_facturacion
from facturacion.views import FacturacionView
from identidad.administracion_cuentas import MAX_LEN_MOTIVO
from identidad.bloqueos_presentacion import (
    BloqueoPresentacionDesactualizado,
    revision_administrativa,
    ultimos_cambios,
)
from identidad.models import CambioBloqueoPresentacion
from identidad.services import has_capability

from .permisos import (
    AccionPermiso,
    CambioPermiso,
    cambiar_permiso,
    cuentas_solicitantes,
    estados_cuenta,
    puede_gestionar_permisos,
)


def _enlaces_pagina(request, pagina, parametro):
    enlaces = {}
    query = request.GET.copy()
    if pagina.has_previous():
        query[parametro] = pagina.previous_page_number()
        enlaces["anterior"] = f"?{query.urlencode()}"
    if pagina.has_next():
        query[parametro] = pagina.next_page_number()
        enlaces["siguiente"] = f"?{query.urlencode()}"
    return enlaces


class FiltroSolicitantesForm(forms.Form):
    q = forms.CharField(
        label="Nombre o correo", max_length=254, required=False,
        widget=forms.TextInput(attrs={"type": "search", "placeholder": "Buscar"}),
    )
    circuito = forms.ChoiceField(
        label="Circuito", required=False, choices=[("", "Todos"), *Circuito.choices],
    )


class RevisionPermisosForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput())


class CasillaAccionPermiso(forms.CheckboxInput):
    """Envía la acción mostrada para que el servidor pueda detectar un estado obsoleto."""

    def __init__(self, accion):
        self.accion = accion
        super().__init__(check_test=lambda valor: valor == accion)

    def format_value(self, value):
        return self.accion.value

    def value_from_datadict(self, data, files, name):
        return data.get(name)


class PermisoCircuitoForm(forms.Form):
    accion = forms.ChoiceField(
        required=False,
        choices=[
            (AccionPermiso.BLOQUEAR, "Bloquear"),
            (AccionPermiso.HABILITAR, "Habilitar"),
        ],
    )
    cupo = forms.IntegerField(
        label="Nuevas solicitudes permitidas (Opcional)",
        min_value=1, max_value=2_147_483_647, initial=1, required=False,
        help_text="Al agotar el cupo, volverá el bloqueo si sigue la mora.",
    )
    motivo = forms.CharField(
        label="Motivo (Opcional)", max_length=MAX_LEN_MOTIVO, required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, estado, **kwargs):
        super().__init__(*args, **kwargs)
        disponible = AccionPermiso.HABILITAR if estado.bloqueado else AccionPermiso.BLOQUEAR
        accion = self.fields["accion"]
        accion.label = dict(accion.choices)[disponible]
        accion.widget = CasillaAccionPermiso(disponible)
        if not estado.mora:
            del self.fields["cupo"]

    def cambio(self):
        if accion := self.cleaned_data["accion"]:
            return CambioPermiso(
                AccionPermiso(accion), self.cleaned_data["motivo"], self.cleaned_data.get("cupo"),
            )
        return None


class PermisosView(FacturacionView):
    def get(self, request):
        return self._mostrar(request)

    def post(self, request):
        if not has_capability(self.actor, "gestion.configurar"):
            raise PermissionDenied
        form = LimiteMoraFacturacionForm(request.POST)
        if not form.is_valid():
            return self._mostrar(request, mora_form=form, status=400)
        cambiar_limite_mora_facturacion(self.actor, form.cleaned_data["limite_solicitudes"])
        messages.success(request, "Guardaste el límite de solicitudes sin cobro.")
        parametros = request.GET.copy()
        parametros["bloqueos"] = "facturacion"
        destino = reverse("gestion:permisos")
        return redirect(f"{destino}?{parametros.urlencode()}#configuraciones-bloqueo")

    def _mostrar(self, request, *, mora_form=None, status=200):
        administrar = puede_gestionar_permisos(self.actor)
        configurar = has_capability(self.actor, "gestion.configurar")
        if not (administrar or configurar):
            raise PermissionDenied

        contexto = {"actor": self.actor, "administrar": administrar, "configurar": configurar}
        if administrar:
            filtro = FiltroSolicitantesForm(request.GET)
            filtro.is_valid()
            cuentas = cuentas_solicitantes(self.actor, filtro.cleaned_data.get("circuito"))
            busqueda = filtro.cleaned_data.get("q", "")
            if busqueda:
                cuentas = cuentas.filter(
                    Q(correo_visible__icontains=busqueda) | Q(nombre_visible__icontains=busqueda)
                )
            cuentas = list(cuentas)
            cambios = ultimos_cambios([cuenta.pk for cuenta in cuentas])
            filas = [
                (cuenta, estados_cuenta(cuenta, cambios[cuenta.pk], registrar=True))
                for cuenta in cuentas
            ]
            contexto.update(filtro=filtro, filas=filas)

        solicitada = request.GET.get("bloqueos")
        mostrar_gastos = solicitada == "gastos" and mora_form is None
        pestana_bloqueos = "gastos" if mostrar_gastos else "facturacion"
        contexto.update(
            pestana_bloqueos=pestana_bloqueos,
            abrir_bloqueos=(
                solicitada in ("gastos", "facturacion")
                or mora_form is not None
                or bool(request.GET.get("limite_page"))
            ),
        )
        if configurar and pestana_bloqueos == "facturacion":
            if mora_form is None:
                mora_form = LimiteMoraFacturacionForm(
                    initial={"limite_solicitudes": limite_mora_facturacion()},
                )
            historial_limite = Paginator(
                CambioLimiteMoraFacturacion.objects.select_related("autor"), 10,
            ).get_page(request.GET.get("limite_page"))
            contexto.update(
                mora_form=mora_form, historial_limite=historial_limite,
                enlaces_limite=_enlaces_pagina(request, historial_limite, "limite_page"),
            )
        response = render(request, "gestion/permisos.html", contexto, status=status)
        add_never_cache_headers(response)
        return response


class PermisosSolicitanteView(FacturacionView):
    def get(self, request, pk, demo=False):
        return self._mostrar(request, pk, demo=demo)

    def post(self, request, pk, demo=False):
        return self._mostrar(request, pk, demo=demo, datos=request.POST)

    def _mostrar(self, request, pk, *, demo, datos=None):
        if not puede_gestionar_permisos(self.actor):
            raise PermissionDenied
        origen = {"pk": pk, "cuenta_local__isnull": True} if demo else {"cuenta_local__pk": pk}
        cuenta = get_object_or_404(cuentas_solicitantes(self.actor), **origen)
        cambios = ultimos_cambios([cuenta.pk])[cuenta.pk]
        estados = estados_cuenta(cuenta, cambios, registrar=datos is None)
        form = RevisionPermisosForm(datos, initial={"revision": revision_administrativa(cambios)})
        paneles = [
            (estado, PermisoCircuitoForm(datos, estado=estado, prefix=estado.circuito.lower()))
            for estado in estados
        ]
        status = 200
        if datos is not None:
            status = 400
            formularios_validos = [form.is_valid(), *(edicion.is_valid() for _, edicion in paneles)]
            circuitos_enviados = {
                circuito for circuito in Circuito if datos.get(f"{circuito.lower()}-accion")
            }
            if circuitos_enviados - {estado.circuito for estado in estados}:
                form.add_error(
                    None, "Seleccioná un circuito del perfil solicitante de esta cuenta.",
                )
            elif all(formularios_validos):
                cambios_por_circuito = {
                    estado.circuito: cambio for estado, edicion in paneles
                    if (cambio := edicion.cambio()) is not None
                }
                try:
                    cambio = cambiar_permiso(
                        actor=self.actor, titular_id=cuenta.pk,
                        revision=form.cleaned_data["revision"],
                        cambios_por_circuito=cambios_por_circuito,
                    )
                except BloqueoPresentacionDesactualizado as exc:
                    form.add_error(None, exc)
                    status = 409
                    cambios = ultimos_cambios([cuenta.pk])[cuenta.pk]
                    estados = estados_cuenta(cuenta, cambios)
                except ValidationError as exc:
                    form.add_error(None, exc)
                else:
                    if cambio:
                        messages.success(request, "Actualizaste los permisos de presentación.")
                    else:
                        messages.info(request, "Sin cambios en los permisos de presentación.")
                    return redirect(request.get_full_path())

        historial = CambioBloqueoPresentacion.objects.filter(titular=cuenta).select_related("autor")
        pagina = Paginator(historial, 10).get_page(request.GET.get("historial_page"))
        parametros = request.GET.copy()
        parametros.pop("historial_page", None)
        listado = reverse("gestion:permisos")
        if parametros:
            listado += f"?{parametros.urlencode()}"
        response = render(request, "gestion/permisos_solicitante.html", {
            "actor": self.actor, "cuenta": cuenta, "estados": estados, "listado": listado,
            "form": form, "paneles": paneles, "historial": pagina, "conflicto": status == 409,
            "enlaces_historial": _enlaces_pagina(request, pagina, "historial_page"),
        }, status=status)
        add_never_cache_headers(response)
        return response
