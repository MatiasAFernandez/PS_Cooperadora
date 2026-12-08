import urllib.parse

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers

from comunes.models import Circuito
from facturacion.views import FacturacionView
from identidad.administracion_cuentas import CAPACIDAD_ADMINISTRAR, MAX_LEN_MOTIVO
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
    evaluar_estados_cuentas,
    puede_gestionar_permisos,
)

TAMANIO_PAGINA_PERMISOS = 25


def _query_permisos(datos, pagina=None):
    """Serializa sólo filtros válidos de Permisos y una página numérica > 1."""
    pares = []
    for nombre in ("q", "circuito", "estado"):
        valor = (datos.get(nombre) or "").strip()
        if valor:
            pares.append((nombre, valor))
    if pagina is not None and pagina > 1:
        pares.append(("page", str(pagina)))
    return urllib.parse.urlencode(pares)


def _enlaces_pagina_permisos(datos, pagina):
    base = reverse("gestion:permisos")
    enlaces = {}
    if pagina.has_previous():
        query = _query_permisos(datos, pagina.previous_page_number())
        enlaces["anterior"] = f"{base}?{query}" if query else base
    if pagina.has_next():
        query = _query_permisos(datos, pagina.next_page_number())
        enlaces["siguiente"] = f"{base}?{query}" if query else base
    return enlaces


def _enlaces_pagina_historial(request, pagina, *, volver_usuario):
    enlaces = {}
    base_pares = []
    if volver_usuario:
        base_pares.append(("volver", "usuario"))
    else:
        filtro = FiltroSolicitantesForm(request.GET)
        filtro.is_valid()
        for nombre in ("q", "circuito", "estado"):
            valor = (filtro.cleaned_data.get(nombre) or "").strip()
            if valor:
                base_pares.append((nombre, valor))
        pagina_lista = request.GET.get("page", "")
        if pagina_lista.isdigit() and int(pagina_lista) > 1:
            base_pares.append(("page", pagina_lista))
    if pagina.has_previous():
        pares = [*base_pares, ("historial_page", str(pagina.previous_page_number()))]
        enlaces["anterior"] = f"?{urllib.parse.urlencode(pares)}"
    if pagina.has_next():
        pares = [*base_pares, ("historial_page", str(pagina.next_page_number()))]
        enlaces["siguiente"] = f"?{urllib.parse.urlencode(pares)}"
    return enlaces


def _coincide_estado(estados, estado_filtro, circuito_filtro):
    relevantes = (
        [e for e in estados if e.circuito == circuito_filtro]
        if circuito_filtro
        else estados
    )
    if estado_filtro == "bloqueado":
        return any(e.bloqueado for e in relevantes)
    if estado_filtro == "habilitado":
        return bool(relevantes) and all(not e.bloqueado for e in relevantes)
    return True


class FiltroSolicitantesForm(forms.Form):
    q = forms.CharField(
        label="Nombre o correo",
        max_length=254,
        required=False,
        widget=forms.TextInput(
            attrs={
                "type": "search",
                "placeholder": "Buscar por nombre o correo",
                "aria-label": "Buscar por nombre o correo",
            }
        ),
    )
    circuito = forms.ChoiceField(
        label="Circuito",
        required=False,
        choices=[("", "Todos los circuitos"), *Circuito.choices],
    )
    estado = forms.ChoiceField(
        label="Estado",
        required=False,
        choices=[
            ("", "Todos los estados"),
            ("bloqueado", "Bloqueados"),
            ("habilitado", "Habilitados"),
        ],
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
            (AccionPermiso.BLOQUEAR, "Bloquear solicitudes"),
            (AccionPermiso.HABILITAR, "Habilitar presentaciones"),
        ],
    )
    cupo = forms.IntegerField(
        label="Nuevas solicitudes permitidas (Opcional)",
        min_value=1,
        max_value=2_147_483_647,
        initial=1,
        required=False,
        help_text="Al agotar el cupo, volverá el bloqueo si sigue la mora.",
    )
    motivo = forms.CharField(
        label="Motivo (Opcional)",
        max_length=MAX_LEN_MOTIVO,
        required=False,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": "Ej: Habilitación excepcional por trámite urgente",
            }
        ),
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
                AccionPermiso(accion),
                self.cleaned_data["motivo"],
                self.cleaned_data.get("cupo"),
            )
        return None


class PermisosView(FacturacionView):
    http_method_names = ["get"]

    def get(self, request):
        administrar = puede_gestionar_permisos(self.actor)
        configurar = has_capability(self.actor, "gestion.configurar")
        if not administrar:
            if configurar:
                destino = (
                    f"{reverse('gestion:configuracion', args=['GASTO'])}?seccion=parametros"
                )
                response = redirect(destino)
                add_never_cache_headers(response)
                return response
            raise PermissionDenied

        filtro = FiltroSolicitantesForm(request.GET)
        filtro.is_valid()
        datos = {
            clave: (filtro.cleaned_data.get(clave) or "").strip()
            for clave in ("q", "circuito", "estado")
        }

        cuentas_qs = cuentas_solicitantes(self.actor, datos["circuito"] or None)
        if datos["q"]:
            cuentas_qs = cuentas_qs.filter(
                Q(correo_visible__icontains=datos["q"])
                | Q(nombre_visible__icontains=datos["q"])
            )

        if datos["estado"]:
            todas_filas = evaluar_estados_cuentas(cuentas_qs)
            filas_filtradas = [
                (cuenta, estados)
                for cuenta, estados in todas_filas
                if _coincide_estado(estados, datos["estado"], datos["circuito"])
            ]
            pagina = Paginator(filas_filtradas, TAMANIO_PAGINA_PERMISOS).get_page(
                request.GET.get("page")
            )
            filas = list(pagina.object_list)
        else:
            pagina = Paginator(cuentas_qs, TAMANIO_PAGINA_PERMISOS).get_page(
                request.GET.get("page")
            )
            filas = evaluar_estados_cuentas(pagina.object_list)

        filtros_query = _query_permisos(datos)
        listado_query = _query_permisos(datos, pagina.number)
        url_limites_mora = (
            f"{reverse('gestion:configuracion', args=['GASTO'])}?seccion=parametros"
            if configurar
            else ""
        )
        contexto = {
            "actor": self.actor,
            "administrar": True,
            "configurar": configurar,
            "url_limites_mora": url_limites_mora,
            "filtro": filtro,
            "filas": filas,
            "pagina": pagina,
            "total": pagina.paginator.count,
            "filtros_query": filtros_query,
            "listado_query": listado_query,
            "enlaces_pagina": _enlaces_pagina_permisos(datos, pagina),
        }
        response = render(request, "gestion/permisos.html", contexto)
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
        estados = estados_cuenta(cuenta, cambios, registrar=False)
        form = RevisionPermisosForm(datos, initial={"revision": revision_administrativa(cambios)})
        paneles = [
            (estado, PermisoCircuitoForm(datos, estado=estado, prefix=estado.circuito.lower()))
            for estado in estados
        ]
        status = 200
        if datos is not None:
            status = 400
            formularios_validos = [
                form.is_valid(),
                *(edicion.is_valid() for _, edicion in paneles),
            ]
            circuitos_enviados = {
                circuito for circuito in Circuito if datos.get(f"{circuito.lower()}-accion")
            }
            if circuitos_enviados - {estado.circuito for estado in estados}:
                form.add_error(
                    None, "Seleccioná un circuito del perfil solicitante de esta cuenta.",
                )
            elif all(formularios_validos):
                cambios_por_circuito = {
                    estado.circuito: cambio
                    for estado, edicion in paneles
                    if (cambio := edicion.cambio()) is not None
                }
                try:
                    cambio = cambiar_permiso(
                        actor=self.actor,
                        titular_id=cuenta.pk,
                        revision=form.cleaned_data["revision"],
                        cambios_por_circuito=cambios_por_circuito,
                    )
                except BloqueoPresentacionDesactualizado as exc:
                    form.add_error(None, exc)
                    status = 409
                    cambios = ultimos_cambios([cuenta.pk])[cuenta.pk]
                    estados = estados_cuenta(cuenta, cambios, registrar=False)
                except ValidationError as exc:
                    form.add_error(None, exc)
                else:
                    if cambio:
                        messages.success(request, "Actualizaste los permisos de presentación.")
                    else:
                        messages.info(request, "Sin cambios en los permisos de presentación.")
                    return redirect(request.get_full_path())

        historial = CambioBloqueoPresentacion.objects.filter(titular=cuenta).select_related(
            "autor"
        )
        pagina = Paginator(historial, 10).get_page(request.GET.get("historial_page"))

        cuenta_local = getattr(cuenta, "cuenta_local", None)
        puede_ver_ficha = (
            not demo
            and cuenta_local is not None
            and has_capability(self.actor, CAPACIDAD_ADMINISTRAR)
        )
        url_ficha_usuario = (
            reverse("cuentas:usuario_detalle", args=[cuenta_local.pk]) if puede_ver_ficha else ""
        )
        volver_usuario = request.GET.get("volver") == "usuario" and bool(url_ficha_usuario)
        if volver_usuario:
            listado = url_ficha_usuario
            texto_volver = "Volver a la ficha del usuario"
        else:
            filtro_volver = FiltroSolicitantesForm(request.GET)
            filtro_volver.is_valid()
            datos_volver = {
                clave: (filtro_volver.cleaned_data.get(clave) or "").strip()
                for clave in ("q", "circuito", "estado")
            }
            pagina_raw = request.GET.get("page", "")
            pagina_volver = (
                int(pagina_raw) if pagina_raw.isdigit() and int(pagina_raw) > 1 else None
            )
            query_volver = _query_permisos(datos_volver, pagina_volver)
            base_listado = reverse("gestion:permisos")
            listado = f"{base_listado}?{query_volver}" if query_volver else base_listado
            texto_volver = "Volver a permisos"

        response = render(
            request,
            "gestion/permisos_solicitante.html",
            {
                "actor": self.actor,
                "cuenta": cuenta,
                "estados": estados,
                "listado": listado,
                "texto_volver": texto_volver,
                "url_ficha_usuario": url_ficha_usuario,
                "form": form,
                "paneles": paneles,
                "historial": pagina,
                "conflicto": status == 409,
                "enlaces_historial": _enlaces_pagina_historial(
                    request, pagina, volver_usuario=volver_usuario
                ),
            },
            status=status,
        )
        add_never_cache_headers(response)
        return response
