from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers

from facturacion.comprobantes import puede_registrar_comprobante
from facturacion.descarga_documental import puede_descargar_documentacion
from facturacion.forms import ConfiguracionMoraFacturacionForm
from facturacion.models import CambioLimiteMoraFacturacion
from facturacion.mora import (
    cambiar_configuracion_mora_facturacion,
    configuracion_mora_facturacion,
)
from facturacion.views import FacturacionView
from facturacion.xubio_mapeos import resumen_configuracion_xubio
from gastos.forms import LimiteMoraGastosForm, PlazosRendicionGastosForm
from gastos.models import CambioLimiteMoraGastos, CambioPlazosRendicionGastos
from gastos.services import (
    cambiar_limite_mora_gastos,
    cambiar_plazos_rendicion_gastos,
    limite_mora_gastos,
    plazos_rendicion_gastos,
)
from identidad.services import has_capability

from .formularios import (
    CIRCUITOS,
    TIPOS,
    CampoEdicionForm,
    esquema_editor,
    guardar_campo,
    protegido,
)
from .reportes import reporte_facturacion

SECCIONES_HUB = frozenset({"centros", "proveedores", "parametros", "formularios"})
TIPOS_ETIQUETAS = dict(TIPOS)


def _marcar_errores_form(form):
    """Agrega aria-invalid y aria-describedby a los campos con errores."""
    if form is None or not getattr(form, "errors", None):
        return
    for nombre in form.errors:
        if nombre in form.fields:
            campo = form.fields[nombre]
            campo.widget.attrs["aria-invalid"] = "true"
            id_campo = form[nombre].id_for_label
            if id_campo:
                actual = campo.widget.attrs.get("aria-describedby", "")
                id_err = f"{id_campo}_error"
                if id_err not in actual.split():
                    campo.widget.attrs["aria-describedby"] = f"{actual} {id_err}".strip()


def _enlaces_paginacion_hub(request, pagina, parametro, *, seccion):
    """Construye enlaces anterior/siguiente preservando la sección activa del Hub."""
    enlaces = {}
    query = request.GET.copy()
    query["seccion"] = seccion
    if pagina.has_previous():
        query[parametro] = pagina.previous_page_number()
        enlaces["anterior"] = f"?{query.urlencode()}"
    if pagina.has_next():
        query[parametro] = pagina.next_page_number()
        enlaces["siguiente"] = f"?{query.urlencode()}"
    return enlaces


def _parsear_opciones_preview(texto):
    """Extrae etiquetas legibles para la vista previa SSR de campos con opciones."""
    opciones = []
    for linea in (texto or "").splitlines():
        limpia = linea.strip()
        if not limpia:
            continue
        if "|" in limpia:
            codigo, etiqueta = [p.strip() for p in limpia.split("|", 1)]
            opciones.append(etiqueta or codigo)
        else:
            opciones.append(limpia)
        if len(opciones) >= 6:
            break
    return opciones


def contexto_hub_configuracion(
    request,
    actor,
    circuito,
    *,
    seccion,
    overrides=None,
    mora_gastos_form=None,
    plazos_gastos_form=None,
    mora_facturacion_form=None,
):
    """Arma el contexto mínimo del Hub de Configuración para la sección activa."""
    from gastos.views import contexto_catalogos

    puede_proveedores = has_capability(actor, "gastos.registrar_pago")
    if seccion == "proveedores" and not puede_proveedores:
        raise PermissionDenied("No tenés permiso para administrar proveedores frecuentes.")

    url_config_gasto = reverse("gestion:configuracion", args=["GASTO"])
    contexto = {
        "actor": actor,
        "circuito": circuito,
        "seccion": seccion,
        "puede_administrar_proveedores": puede_proveedores,
        "catalogos_next_url": f"{url_config_gasto}?seccion={seccion}",
    }

    if seccion == "centros":
        extra = contexto_catalogos(
            actor,
            incluir_centros=True,
            incluir_proveedores=False,
            incluir_atp=False,
        )
        extra.pop("actor", None)
        contexto.update(extra)
    elif seccion == "proveedores":
        extra = contexto_catalogos(
            actor,
            incluir_centros=False,
            incluir_proveedores=True,
            incluir_atp=False,
        )
        extra.pop("actor", None)
        contexto.update(extra)
    elif seccion == "parametros":
        extra = contexto_catalogos(
            actor,
            incluir_centros=False,
            incluir_proveedores=False,
            incluir_atp=True,
        )
        extra.pop("actor", None)
        contexto.update(extra)

        limite_gastos = limite_mora_gastos()
        plazos_gastos = plazos_rendicion_gastos()
        mora_facturacion = configuracion_mora_facturacion()
        if mora_gastos_form is None:
            mora_gastos_form = LimiteMoraGastosForm(
                initial={"max_tramites_vencidos": limite_gastos}
            )
        if plazos_gastos_form is None:
            plazos_gastos_form = PlazosRendicionGastosForm(
                initial={
                    "dias_gracia": plazos_gastos.dias_gracia,
                    "ultimos_dias_mes": plazos_gastos.ultimos_dias_mes,
                    "dia_mes_siguiente": plazos_gastos.dia_mes_siguiente,
                    "dias_recordatorio": plazos_gastos.dias_recordatorio,
                }
            )
        if mora_facturacion_form is None:
            mora_facturacion_form = ConfiguracionMoraFacturacionForm(instance=mora_facturacion)
        _marcar_errores_form(mora_gastos_form)
        _marcar_errores_form(plazos_gastos_form)
        _marcar_errores_form(mora_facturacion_form)

        hist_gastos = Paginator(
            CambioLimiteMoraGastos.objects.select_related("autor"), 10
        ).get_page(request.GET.get("mora_gastos_page"))
        hist_plazos_gastos = Paginator(
            CambioPlazosRendicionGastos.objects.select_related("autor"), 10
        ).get_page(request.GET.get("plazos_gastos_page"))
        hist_facturacion = Paginator(
            CambioLimiteMoraFacturacion.objects.select_related("autor"), 10
        ).get_page(request.GET.get("mora_facturacion_page"))

        contexto.update(
            limite_mora_gastos_actual=limite_gastos,
            mora_gastos_form=mora_gastos_form,
            plazos_rendicion_gastos_actual=plazos_gastos,
            plazos_gastos_form=plazos_gastos_form,
            mora_facturacion_form=mora_facturacion_form,
            historial_mora_gastos=hist_gastos,
            enlaces_mora_gastos=_enlaces_paginacion_hub(
                request, hist_gastos, "mora_gastos_page", seccion="parametros"
            ),
            abrir_historial_mora_gastos=bool(request.GET.get("mora_gastos_page")),
            historial_plazos_gastos=hist_plazos_gastos,
            enlaces_plazos_gastos=_enlaces_paginacion_hub(
                request, hist_plazos_gastos, "plazos_gastos_page", seccion="parametros"
            ),
            abrir_historial_plazos_gastos=bool(request.GET.get("plazos_gastos_page")),
            historial_mora_facturacion=hist_facturacion,
            enlaces_mora_facturacion=_enlaces_paginacion_hub(
                request, hist_facturacion, "mora_facturacion_page", seccion="parametros"
            ),
            abrir_historial_mora_facturacion=bool(request.GET.get("mora_facturacion_page")),
            resumen_xubio=resumen_configuracion_xubio(),
            puede_acceder_lotes_xubio=puede_registrar_comprobante(actor),
        )
    elif seccion == "formularios":
        revision, campos = esquema_editor(circuito)
        enriquecidos = [
            {
                **campo,
                "tipo_etiqueta": TIPOS_ETIQUETAS.get(campo["tipo"], "Campo del circuito"),
            }
            for campo in campos
        ]
        contexto.update(
            revision=revision,
            campos=enriquecidos,
            campos_adicionales=[c for c in enriquecidos if c["tipo"] != "base"],
            campos_base=[c for c in enriquecidos if c["tipo"] == "base"],
        )

    if overrides:
        limpio = {k: v for k, v in overrides.items() if k != "actor"}
        contexto.update(limpio)
    return contexto


class ConfiguracionView(FacturacionView):
    def comprobar(self, circuito):
        if not has_capability(self.actor, "gestion.configurar"):
            raise PermissionDenied
        if circuito not in dict(CIRCUITOS):
            raise Http404

    def _resolver_seccion(self, request, circuito):
        raw = (request.GET.get("seccion") or "").strip().lower()
        if raw == "proveedores":
            if not has_capability(self.actor, "gastos.registrar_pago"):
                raise PermissionDenied("No tenés permiso para administrar proveedores frecuentes.")
            return "proveedores"
        if circuito == "FACTURACION":
            if raw in {"centros", "parametros"}:
                return raw
            return "formularios"
        if raw in {"", "catalogos"}:
            return "centros"
        if raw in {"centros", "parametros", "formularios"}:
            return raw
        return "centros"

    def get(self, request, circuito="GASTO"):
        self.comprobar(circuito)
        seccion = self._resolver_seccion(request, circuito)
        if circuito == "FACTURACION" and seccion in {"centros", "proveedores", "parametros"}:
            destino = f"{reverse('gestion:configuracion', args=['GASTO'])}?seccion={seccion}"
            response = redirect(destino)
            add_never_cache_headers(response)
            return response
        contexto = contexto_hub_configuracion(request, self.actor, circuito, seccion=seccion)
        response = render(request, "gestion/configuracion.html", contexto)
        add_never_cache_headers(response)
        return response

    def post(self, request, circuito="GASTO"):
        self.comprobar(circuito)
        action = (request.POST.get("action") or "").strip()
        destino_parametros = (
            f"{reverse('gestion:configuracion', args=['GASTO'])}?seccion=parametros"
        )

        if action == "actualizar_mora_gastos":
            form = LimiteMoraGastosForm(request.POST)
            if not form.is_valid():
                contexto = contexto_hub_configuracion(
                    request,
                    self.actor,
                    "GASTO",
                    seccion="parametros",
                    mora_gastos_form=form,
                )
                response = render(request, "gestion/configuracion.html", contexto, status=400)
                add_never_cache_headers(response)
                return response
            cambiar_limite_mora_gastos(self.actor, form.cleaned_data["max_tramites_vencidos"])
            messages.success(request, "Guardaste el límite de trámites vencidos de Gastos.")
            return redirect(f"{destino_parametros}#bloqueo-mora-gastos")

        if action == "actualizar_plazos_rendicion_gastos":
            form = PlazosRendicionGastosForm(request.POST)
            if not form.is_valid():
                contexto = contexto_hub_configuracion(
                    request,
                    self.actor,
                    "GASTO",
                    seccion="parametros",
                    plazos_gastos_form=form,
                )
                response = render(request, "gestion/configuracion.html", contexto, status=400)
                add_never_cache_headers(response)
                return response
            hubo_cambios = cambiar_plazos_rendicion_gastos(
                self.actor,
                dias_gracia=form.cleaned_data["dias_gracia"],
                ultimos_dias_mes=form.cleaned_data["ultimos_dias_mes"],
                dia_mes_siguiente=form.cleaned_data["dia_mes_siguiente"],
                dias_recordatorio=form.cleaned_data["dias_recordatorio"],
            )
            if hubo_cambios:
                messages.success(
                    request,
                    "Guardaste los plazos de rendición y recordatorio de Gastos "
                    "(aplican sólo a pagos nuevos).",
                )
            else:
                messages.info(
                    request,
                    "No hubo cambios en los plazos de rendición y recordatorio de Gastos.",
                )
            return redirect(f"{destino_parametros}#plazos-rendicion-gastos")

        if action == "actualizar_mora_facturacion":
            form = ConfiguracionMoraFacturacionForm(request.POST)
            if not form.is_valid():
                contexto = contexto_hub_configuracion(
                    request,
                    self.actor,
                    "GASTO",
                    seccion="parametros",
                    mora_facturacion_form=form,
                )
                response = render(request, "gestion/configuracion.html", contexto, status=400)
                add_never_cache_headers(response)
                return response
            cambiar_configuracion_mora_facturacion(self.actor, **form.cleaned_data)
            messages.success(
                request, "Guardaste la configuración del bloqueo por mora de Facturación."
            )
            return redirect(f"{destino_parametros}#bloqueo-mora-facturacion")

        response = HttpResponseBadRequest("Acción de configuración no reconocida.")
        add_never_cache_headers(response)
        return response


class CampoView(ConfiguracionView):
    def mostrar(self, request, circuito, clave, form, status=200):
        _marcar_errores_form(form)
        es_campo_base = form.original is not None
        es_protegido = bool(clave and protegido(circuito, clave))
        es_catalogo_centros = bool(
            es_campo_base and isinstance(form.original, forms.ModelChoiceField)
        )
        tipo_actual = str(form["tipo"].value() or ("base" if es_campo_base else "texto"))
        etiqueta_actual = str(form["etiqueta"].value() or "")
        ayuda_actual = str(form["ayuda"].value() or "")
        requerido_val = form["requerido"].value()
        requerido_actual = (
            requerido_val
            if isinstance(requerido_val, bool)
            else str(requerido_val).lower() in {"true", "on", "1"}
        )
        activo_val = form["activo"].value()
        activo_actual = (
            activo_val
            if isinstance(activo_val, bool)
            else str(activo_val).lower() in {"true", "on", "1"}
        )
        opciones_preview = _parsear_opciones_preview(str(form["opciones"].value() or ""))
        url_volver = f"{reverse('gestion:configuracion', args=[circuito])}?seccion=formularios"
        response = render(
            request,
            "gestion/campo.html",
            dict(
                actor=self.actor,
                circuito=circuito,
                clave=clave,
                form=form,
                es_campo_base=es_campo_base,
                es_protegido=es_protegido,
                es_catalogo_centros=es_catalogo_centros,
                tipo_actual=tipo_actual,
                etiqueta_actual=etiqueta_actual,
                ayuda_actual=ayuda_actual,
                requerido_actual=requerido_actual,
                activo_actual=activo_actual,
                opciones_preview=opciones_preview,
                url_volver=url_volver,
            ),
            status=status,
        )
        add_never_cache_headers(response)
        return response

    def get(self, request, circuito, clave=None):
        self.comprobar(circuito)
        if clave and not any(c["clave"] == clave for c in esquema_editor(circuito)[1]):
            raise Http404
        return self.mostrar(
            request, circuito, clave, CampoEdicionForm(circuito=circuito, clave=clave)
        )

    def post(self, request, circuito, clave=None):
        self.comprobar(circuito)
        if clave and not any(c["clave"] == clave for c in esquema_editor(circuito)[1]):
            raise Http404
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
        destino = f"{reverse('gestion:configuracion', args=[circuito])}?seccion=formularios"
        return redirect(destino)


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
            anio_actual = timezone.localdate().year
            return render(
                request,
                "gestion/reporte_facturacion.html",
                dict(
                    actor=self.actor,
                    anio=anio_actual,
                    cuatrimestres=range(1, 4),
                    trimestres=range(1, 5),
                    anios=range(anio_actual, 1999, -1),
                    orden="cantidad",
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
                puede_descargar_documentacion=puede_descargar_documentacion(self.actor),
                orden=orden,
            ),
        )
