"""Vista HTTP para el envío manual de comprobantes de pago al proveedor."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views import View

from gastos.auth import has_capability
from gastos.envio_proveedor import (
    EnvioComprobanteProveedorForm,
    EnvioProveedorError,
    EnvioProveedorNotFoundError,
    enviar_comprobantes_al_proveedor,
)
from gastos.models import EnvioComprobanteProveedor
from gastos.views_comunes import _bandeja_param, _enforce_actor, _url_detalle_gasto


class SolicitudGastoEnviarProveedorView(View):
    """Dispara manualmente el envío de comprobantes al proveedor (POST exclusivo)."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        if not has_capability(actor, "gastos.registrar_pago"):
            raise PermissionDenied(
                "No tenés permiso para enviar comprobantes de pago al proveedor."
            )

        bandeja = _bandeja_param(request)
        destino = _url_detalle_gasto(pk, bandeja=bandeja, fragment="pago-externo")
        form = EnvioComprobanteProveedorForm(request.POST)
        if not form.is_valid():
            errores = "; ".join(
                str(err)
                for lista in form.errors.values()
                for err in lista
            )
            messages.error(
                request,
                f"No se pudo enviar el correo al proveedor: {errores}",
            )
            return redirect(destino)

        try:
            registro = enviar_comprobantes_al_proveedor(
                actor=actor,
                solicitud_id=pk,
                correo_destino=form.cleaned_data["correo_destino"],
                incluir_comprobante_bancario=form.cleaned_data["incluir_comprobante_bancario"],
                incluir_constancia_atp=form.cleaned_data["incluir_constancia_atp"],
            )
        except EnvioProveedorNotFoundError as exc:
            raise Http404(str(exc)) from exc
        except EnvioProveedorError as exc:
            messages.error(request, str(exc))
            return redirect(destino)

        if registro.estado == EnvioComprobanteProveedor.Estado.ENVIADO:
            messages.success(
                request,
                f"Comprobantes enviados al proveedor ({registro.correo_destino}).",
            )
        else:
            messages.error(
                request,
                f"El envío a {registro.correo_destino} falló: {registro.detalle_error}",
            )
        return redirect(destino or reverse("gastos:detalle", kwargs={"pk": pk}))
