from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render

from .envios import (
    EnvioCorreoDeshabilitadoError,
    EnvioCorreoFacturaError,
    EnvioForm,
    confirmar_recepcion,
    declarar_envio,
    enviar_comprobante_por_correo,
)
from .models import ComprobanteExterno, EnvioComprobante
from .permissions import ObjetoNoVisibleError
from .views import (
    FacturacionView,
    _bandeja_param,
    _query_bandeja,
    _redirigir_detalle,
    _url_detalle,
)


class DeclararEnvioView(FacturacionView):
    def post(self, request, numero, comprobante_id):
        solicitud = self.objeto(numero)
        bandeja = _bandeja_param(request)
        comprobante = ComprobanteExterno.objects.filter(
            pk=comprobante_id, solicitud=solicitud
        ).first()
        if comprobante is None:
            raise ObjetoNoVisibleError
        try:
            declarar_envio(
                actor=self.actor,
                comprobante=comprobante,
                datos={**request.POST.dict(), "enviado": True},
            )
        except ValidationError as exc:
            if hasattr(exc, "message_dict"):
                mensaje_error = "; ".join(
                    str(msg) for msgs in exc.message_dict.values() for msg in msgs
                )
            elif hasattr(exc, "messages") and exc.messages:
                mensaje_error = " ".join(str(msg) for msg in exc.messages)
            else:
                mensaje_error = str(exc)
            return render(
                request,
                "facturacion/envio_error.html",
                {
                    "actor": self.actor,
                    "solicitud": solicitud,
                    "form": EnvioForm(request.POST),
                    "error": mensaje_error,
                    "comprobante": comprobante,
                    "bandeja_actual": bandeja,
                    "bandeja_query": _query_bandeja(bandeja),
                },
                status=400,
            )
        return _redirigir_detalle(numero, bandeja)


class EnviarComprobanteCorreoView(FacturacionView):
    """Envía por correo un comprobante vigente con su PDF adjunto (POST exclusivo)."""

    http_method_names = ["post"]

    def post(self, request, numero, comprobante_id):
        bandeja = _bandeja_param(request)
        destino = _url_detalle(numero, bandeja, fragment=f"comprobante-{comprobante_id}")
        try:
            registro = enviar_comprobante_por_correo(
                actor=self.actor,
                numero=numero,
                comprobante_id=comprobante_id,
                destinatario=request.POST.get("destinatario", ""),
                nota_adicional=request.POST.get("nota_adicional", ""),
            )
        except EnvioCorreoDeshabilitadoError as exc:
            return render(
                request,
                "facturacion/error.html",
                {
                    "actor": self.actor,
                    "error": str(exc),
                },
                status=503,
            )
        except EnvioCorreoFacturaError as exc:
            messages.error(request, str(exc))
            return redirect(destino)

        if registro.estado == EnvioComprobante.Estado.ENVIADO:
            messages.success(
                request,
                f"{registro.comprobante.identificacion} enviada por correo a "
                f"{registro.destinatario} con PDF adjunto.",
            )
        else:
            messages.error(
                request,
                f"No se pudo enviar el correo a {registro.destinatario}: "
                f"{registro.detalle_error} Podés reintentar el envío desde el detalle.",
            )
        return redirect(destino)


class ConfirmarRecepcionView(FacturacionView):
    def post(self, request, numero, envio_id):
        confirmar_recepcion(actor=self.actor, numero=numero, envio_id=envio_id)
        return _redirigir_detalle(numero, _bandeja_param(request))
