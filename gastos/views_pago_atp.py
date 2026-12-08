"""Constancia de retención ATP posterior al pago."""

from decimal import Decimal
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

from documentos.services import AlmacenamientoNoDisponible
from gastos.auth import has_capability
from gastos.forms import ConstanciaATPForm
from gastos.models import PagoExterno
from gastos.payments import (
    PaymentConflictError,
    PaymentExpenseNotFoundError,
    PaymentInvalidInputError,
    PaymentPermissionDeniedError,
    incorporar_constancia_atp_posterior,
)
from gastos.queries import visible_expenses
from gastos.views_comunes import (
    _bandeja_param,
    _enforce_actor,
    _url_detalle_gasto,
)


@method_decorator(never_cache, name="dispatch")
class SolicitudGastoPagoATPView(View):
    """Incorporación posterior de la constancia ATP pendiente."""

    template_name = "gastos/pago_atp_form.html"

    def _solicitud_autorizada(
        self, request: HttpRequest, pk: int
    ) -> tuple[Any, Any, Any]:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result, None, None
        actor = result
        solicitud = get_object_or_404(visible_expenses(actor), pk=pk)
        if not has_capability(actor, "gastos.registrar_pago"):
            raise PermissionDenied("No posee capacidad para incorporar la constancia ATP.")
        pago = PagoExterno.objects.filter(solicitud=solicitud).first()
        if pago is None:
            raise Http404("La solicitud no tiene un pago registrado.")
        if pago.monto_retencion_atp <= Decimal("0.00") or pago.constancia_atp_id is not None:
            return (
                redirect(_url_detalle_gasto(solicitud.pk, bandeja=_bandeja_param(request))),
                None,
                None,
            )
        if not has_capability(actor, "documentos.incorporar") or not has_capability(
            actor, "gastos.consultar_todas"
        ):
            raise PermissionDenied(
                "No posee las capacidades documentales para incorporar la constancia ATP."
            )
        return actor, solicitud, pago

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        actor, solicitud, pago = self._solicitud_autorizada(request, pk)
        if isinstance(actor, HttpResponse):
            return actor
        form = ConstanciaATPForm(initial={"version_esperada": pago.version})
        return render(
            request,
            self.template_name,
            self._contexto(actor, solicitud, pago, form),
        )

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        actor, solicitud, pago = self._solicitud_autorizada(request, pk)
        if isinstance(actor, HttpResponse):
            return actor
        form = ConstanciaATPForm(request.POST, request.FILES)
        if not form.is_valid():
            return render(
                request,
                self.template_name,
                self._contexto(actor, solicitud, pago, form),
                status=400,
            )
        try:
            pago = incorporar_constancia_atp_posterior(
                actor=actor,
                solicitud_id=solicitud.pk,
                version_esperada=form.cleaned_data["version_esperada"],
                motivo=form.cleaned_data["motivo"],
                constancia_atp=form.cleaned_data["constancia_atp"],
            )
        except PaymentExpenseNotFoundError as exc:
            raise Http404("Solicitud inexistente o no visible.") from exc
        except PaymentPermissionDeniedError as exc:
            raise PermissionDenied(str(exc)) from exc
        except PaymentConflictError as exc:
            form.add_error(None, str(exc))
            pago.refresh_from_db()
            return render(
                request,
                self.template_name,
                self._contexto(actor, solicitud, pago, form),
                status=409,
            )
        except PaymentInvalidInputError as exc:
            form.add_error(None, str(exc))
            return render(
                request,
                self.template_name,
                self._contexto(actor, solicitud, pago, form),
                status=400,
            )
        except AlmacenamientoNoDisponible:
            form.add_error(
                None,
                "No se pudo guardar la constancia; el pago conserva su pendiente. "
                "Volvé a elegir el archivo.",
            )
            return render(
                request,
                self.template_name,
                self._contexto(actor, solicitud, pago, form),
                status=503,
            )
        except OSError:
            form.add_error(
                None,
                "No se pudo guardar la constancia; el pago conserva su pendiente. "
                "Volvé a elegir el archivo.",
            )
            return render(
                request,
                self.template_name,
                self._contexto(actor, solicitud, pago, form),
                status=503,
            )
        messages.success(
            request,
            "Constancia ATP incorporada. El pendiente documental quedó resuelto; "
            "esto no cierra el trámite.",
        )
        return redirect(_url_detalle_gasto(solicitud.pk, bandeja=_bandeja_param(request)))

    @staticmethod
    def _contexto(
        actor: Any,
        solicitud: Any,
        pago: PagoExterno,
        form: ConstanciaATPForm,
    ) -> dict[str, Any]:
        return {
            "solicitud": solicitud,
            "pago": pago,
            "form": form,
            "actor": actor,
            "tramite_id": f"gastos:{solicitud.pk}",
            "puede_descargar_documentos": has_capability(
                actor, "documentos.recuperar_contenido"
            ),
        }
