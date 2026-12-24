"""Datos de transferencia de una solicitud de gasto."""

from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from gastos.auth import has_capability
from gastos.datos_transferencia import (
    DatosTransferenciaBloqueadaError,
    DatosTransferenciaInvalidInputError,
    DatosTransferenciaNotFoundError,
    DatosTransferenciaPermissionDeniedError,
    centro_costo_transferencia_por_defecto,
    puede_editar_datos_transferencia,
    registrar_revision_datos_transferencia,
)
from gastos.forms import DatosTransferenciaForm
from gastos.models import EstadoSolicitud, TipoFlujoGasto
from gastos.queries import visible_expenses
from gastos.views_comunes import (
    _bandeja_param,
    _enforce_actor,
    _pago_externo_registrado,
    _url_detalle_gasto,
)
from gastos.views_detalle import _solicitud_detail_context


@method_decorator(never_cache, name="dispatch")
class SolicitudGastoDatosTransferenciaView(View):
    """Agrega o corrige los datos de transferencia del titular.

    La ruta exige visibilidad del gasto, titularidad y ``gastos.presentar``. El
    servicio revalida y serializa la escritura con el pago sobre la misma fila
    del gasto. Un GET autorizado consolida el recorrido en el detalle con el
    panel inline abierto; un POST bloqueado conserva lo ingresado y responde 409
    sin escribir.
    """

    def _solicitud_autorizada(
        self, request: HttpRequest, pk: int
    ) -> tuple[Any, Any]:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result, None
        actor = result
        solicitud = get_object_or_404(visible_expenses(actor), pk=pk)
        if (
            solicitud.solicitante_id != actor.subject_id
            or not has_capability(actor, "gastos.presentar")
        ):
            raise PermissionDenied(
                "Sólo el titular con capacidad para presentar gastos puede "
                "informar estos datos."
            )
        return actor, solicitud

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        result, solicitud = self._solicitud_autorizada(request, pk)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        bandeja = _bandeja_param(request)

        pago_registrado = _pago_externo_registrado(solicitud)
        if not puede_editar_datos_transferencia(
            actor,
            solicitud,
            pago_registrado=pago_registrado,
        ):
            if pago_registrado:
                messages.info(
                    request,
                    "La solicitud ya tiene un pago registrado; en esta demo los "
                    "datos de transferencia no se corrigen después del pago.",
                )
            elif solicitud.estado == EstadoSolicitud.RECHAZADA:
                messages.info(
                    request,
                    "La solicitud fue rechazada y no admite nuevos datos de "
                    "transferencia.",
                )
            else:
                raise PermissionDenied(
                    "No podés modificar los datos de transferencia de este gasto."
                )
            return redirect(_url_detalle_gasto(solicitud.pk, bandeja=bandeja))

        return redirect(
            _url_detalle_gasto(
                solicitud.pk,
                abrir="transferencia",
                bandeja=bandeja,
                fragment="datos-transferencia",
            )
        )

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        result, solicitud = self._solicitud_autorizada(request, pk)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        bandeja = _bandeja_param(request)

        centro_costo_default = ""
        if not request.POST.get("centro_costo", "").strip():
            centro_costo_default = centro_costo_transferencia_por_defecto(solicitud)
        admite_proveedor_frecuente = (
            solicitud.tipo_flujo == TipoFlujoGasto.COMPRA_DIRECTA
        )
        form = DatosTransferenciaForm(
            request.POST,
            centro_costo_default=centro_costo_default,
            incluir_proveedor_frecuente=admite_proveedor_frecuente,
        )
        status = 400
        if form.is_valid():
            try:
                revision = registrar_revision_datos_transferencia(
                    actor=actor,
                    solicitud_id=solicitud.pk,
                    datos=form.datos_transferencia,
                    origen_proveedor_frecuente=form.origen_proveedor_frecuente,
                )
            except DatosTransferenciaNotFoundError as exc:
                raise Http404("Solicitud inexistente o no visible.") from exc
            except DatosTransferenciaPermissionDeniedError as exc:
                raise PermissionDenied(str(exc)) from exc
            except DatosTransferenciaBloqueadaError as exc:
                solicitud.refresh_from_db()
                form.add_error(None, str(exc))
                status = 409
            except DatosTransferenciaInvalidInputError as exc:
                form.add_error(None, str(exc))
                status = 400
            else:
                if revision.solicitud.estado == EstadoSolicitud.OBSERVADA:
                    mensaje_guardado = (
                        f"Datos de transferencia guardados como revisión "
                        f"{revision.numero_revision}. La solicitud sigue Observada "
                        "hasta que confirmes el reenvío."
                    )
                else:
                    mensaje_guardado = (
                        f"Datos de transferencia guardados como revisión "
                        f"{revision.numero_revision}. No modifican el pago ni el "
                        "estado de la solicitud."
                    )
                messages.success(request, mensaje_guardado)
                return redirect(_url_detalle_gasto(solicitud.pk, bandeja=bandeja))

        context = _solicitud_detail_context(
            actor,
            solicitud,
            detalle_datos_transferencia_form=form,
            detalle_datos_transferencia_con_error=True,
            bandeja=bandeja,
        )
        return render(
            request,
            "gastos/solicitud_detail.html",
            context,
            status=status,
        )
