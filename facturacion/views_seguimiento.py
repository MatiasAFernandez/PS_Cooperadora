from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import redirect, render
from django.urls import reverse

from documentos.policy import ArchivoInvalido

from .seguimiento import (
    actualizar_respaldo,
    diagnostico,
    diagnostico_visible,
    exigir_abierta,
    exigir_no_anulada,
    puede_actualizar_respaldo,
    resolver_tramite,
    respaldo_actual,
    sucesores_respaldo,
    sucesores_respaldo_cobro,
)
from .views import (
    FacturacionView,
    _bandeja_param,
    _mensaje_archivo,
    _query_bandeja,
    _redirigir_detalle,
    _url_con_bandeja,
)
from .workflow import ConflictoConcurrenciaError


class _ArchivoRespaldoForm(forms.Form):
    archivo = forms.FileField(
        required=False,
        widget=forms.FileInput(
            attrs={
                "accept": "application/pdf,.pdf,image/jpeg,.jpg,.jpeg,image/png,.png",
                "aria-describedby": "ayuda-archivo",
            }
        ),
    )


def _campo_archivo_respaldo(*, invalido=False):
    form = _ArchivoRespaldoForm(auto_id="%s")
    if invalido:
        form.fields["archivo"].widget.attrs.update(
            {
                "aria-describedby": "ayuda-archivo archivo-error",
                "aria-invalid": "true",
            }
        )
    return form["archivo"]


class ResolverTramiteView(FacturacionView):
    def post(self, request, numero):
        solicitud = self.objeto(numero)
        bandeja = _bandeja_param(request)
        try:
            resolver_tramite(
                actor=self.actor,
                numero=numero,
                accion=request.POST.get("accion"),
                motivo=request.POST.get("motivo"),
                revision_esperada=request.POST.get("revision"),
            )
        except (ValidationError, ConflictoConcurrenciaError) as exc:
            return render(
                request,
                "facturacion/resolver_error.html",
                {
                    "actor": self.actor,
                    "solicitud": solicitud,
                    "diagnostico": diagnostico_visible(self.actor, solicitud),
                    "errores": exc.messages if isinstance(exc, ValidationError) else [str(exc)],
                    "motivo": request.POST.get("motivo", ""),
                    "accion": request.POST.get("accion", ""),
                    "bandeja_actual": bandeja,
                    "bandeja_query": _query_bandeja(bandeja),
                },
                status=409 if isinstance(exc, ConflictoConcurrenciaError) else 400,
            )
        return _redirigir_detalle(numero, bandeja)


class ActualizarRespaldoView(FacturacionView):
    def contexto(self, request, numero, clase, objeto_id):
        from django.http import Http404

        solicitud = self.objeto(numero)
        if clase not in {"comprobante", "cobro"}:
            raise Http404
        if clase == "cobro":
            exigir_no_anulada(solicitud)
        else:
            exigir_abierta(solicitud)
        if not puede_actualizar_respaldo(self.actor):
            raise PermissionDenied

        objeto = (
            (solicitud.comprobantes if clase == "comprobante" else solicitud.cobros)
            .filter(pk=objeto_id)
            .first()
        )
        if objeto is None:
            raise Http404
        anterior = respaldo_actual(objeto)
        if anterior is None:
            raise Http404
        opciones = (
            sucesores_respaldo_cobro(self.actor, anterior, solicitud=solicitud)
            if clase == "cobro"
            else sucesores_respaldo(self.actor, anterior, solicitud=solicitud)
        )
        bandeja = _bandeja_param(request)
        return dict(
            actor=self.actor,
            solicitud=solicitud,
            anterior=anterior,
            opciones=opciones,
            diagnostico=diagnostico(solicitud),
            archivo_field=_campo_archivo_respaldo(),
            bandeja_actual=bandeja,
            bandeja_query=_query_bandeja(bandeja),
        )

    def get(self, request, numero, clase, objeto_id):
        if clase == "cobro":
            url_cobro = reverse(
                "facturacion:corregir_cobro", kwargs={"numero": numero, "cobro_id": objeto_id}
            )
            return redirect(_url_con_bandeja(url_cobro, _bandeja_param(request)))
        return render(
            request,
            "facturacion/actualizar_respaldo.html",
            self.contexto(request, numero, clase, objeto_id),
        )

    def post(self, request, numero, clase, objeto_id):
        contexto = self.contexto(request, numero, clase, objeto_id)
        try:
            nuevo_id = request.POST.get("nuevo_id")
            if nuevo_id and not nuevo_id.isdecimal():
                raise ValidationError("Seleccioná la versión sucesora vigente.")
            actualizar_respaldo(
                actor=self.actor,
                numero=numero,
                clase=clase,
                objeto_id=objeto_id,
                nuevo_id=int(nuevo_id) if nuevo_id else None,
                archivo=request.FILES.get("archivo"),
                motivo=request.POST.get("motivo"),
                revision_esperada=request.POST.get("revision"),
            )
        except (ValidationError, ArchivoInvalido, ConflictoConcurrenciaError) as exc:
            if isinstance(exc, ArchivoInvalido):
                contexto["error_archivo"] = _mensaje_archivo(exc, solo_pdf=clase == "comprobante")
                contexto["archivo_field"] = _campo_archivo_respaldo(invalido=True)
            else:
                contexto["errores"] = (
                    exc.messages if isinstance(exc, ValidationError) else [str(exc)]
                )
            contexto.update(
                motivo=request.POST.get("motivo", ""),
                nuevo_id=request.POST.get("nuevo_id"),
            )
            return render(
                request,
                "facturacion/actualizar_respaldo.html",
                contexto,
                status=409 if isinstance(exc, ConflictoConcurrenciaError) else 400,
            )
        return _redirigir_detalle(numero, contexto["bandeja_actual"])
