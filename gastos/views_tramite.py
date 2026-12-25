"""Acciones de trámite: corrección, cierre, documentos y decisión."""

from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from documentos.policy import ArchivoInvalido
from documentos.services import (
    AlmacenamientoNoDisponible,
    DocumentoNoVisible,
    incorporar,
)
from gastos.auth import has_capability
from gastos.forms import (
    CerrarSolicitudGastoForm,
    CorregirSolicitudGastoForm,
    DecisionGastoForm,
    ReversionDecisionGastoForm,
)
from gastos.models import (
    CierreGasto,
    EstadoSolicitud,
    PagoExterno,
    RevisionDatosTransferencia,
    SolicitudGasto,
    TipoFlujoGasto,
    formatear_importe_es_ar,
)
from gastos.payments import consultar_pago_externo
from gastos.proyeccion_documental import evaluar_respaldo_vigente_reintegro
from gastos.queries import visible_expenses
from gastos.services import (
    ConcurrencyConflictError,
    ExpenseNotFoundError,
    ExpensePermissionDeniedError,
    InvalidCierreInputError,
    InvalidDecisionInputError,
    InvalidSubsanacionInputError,
    InvalidTransitionError,
    cerrar_solicitud_gasto,
    corregir_solicitud_gasto,
    decide_expense,
    evaluar_requisitos_cierre,
    obtener_observacion_pendiente,
)
from gastos.views_comunes import (
    _bandeja_param,
    _enforce_actor,
    _formulario_aporte_documental,
    _marcar_campos_invalidos,
    _url_detalle_gasto,
)
from gastos.views_detalle import _solicitud_detail_context


class SolicitudGastoCorregirView(View):
    """Permite al titular corregir el subconjunto mínimo de una solicitud observada."""

    template_name = "gastos/solicitud_corregir_form.html"
    ACCIONES_REENVIO_DESDE_DETALLE = frozenset(
        {"reenviar_desde_detalle", "reenviar_por_respaldo"}
    )

    def _solicitud_titular_autorizada(
        self, actor: Any, pk: int
    ) -> SolicitudGasto:
        solicitud = get_object_or_404(
            visible_expenses(actor).select_related("centro_costo"),
            pk=pk,
        )
        if solicitud.solicitante_id != actor.subject_id:
            raise PermissionDenied("Solo el titular de la solicitud puede corregirla.")
        if not has_capability(actor, "gastos.presentar"):
            raise PermissionDenied("El actor no posee la capacidad 'gastos.presentar'.")
        return solicitud

    def _estado_admite_subsanacion(self, solicitud: SolicitudGasto) -> bool:
        return (
            solicitud.estado == EstadoSolicitud.OBSERVADA
            and not PagoExterno.objects.filter(solicitud_id=solicitud.pk).exists()
        )

    def _render_form(
        self,
        request: HttpRequest,
        *,
        actor: Any,
        solicitud: SolicitudGasto,
        form: CorregirSolicitudGastoForm,
        status: int = 200,
    ) -> HttpResponse:
        conflicto_subsanacion = status == 409
        observacion = (
            obtener_observacion_pendiente(solicitud)
            if not conflicto_subsanacion or self._estado_admite_subsanacion(solicitud)
            else None
        )
        puede_editar = not conflicto_subsanacion or observacion is not None
        if conflicto_subsanacion and puede_editar:
            datos = form.data.copy()
            datos["version"] = str(solicitud.version)
            form = CorregirSolicitudGastoForm(data=datos, solicitud=solicitud)

        _marcar_campos_invalidos(form)
        bandeja = _bandeja_param(request)
        estado_factura_reintegro = (
            evaluar_respaldo_vigente_reintegro(solicitud)
            if solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO
            else None
        )
        falta_transferencia_reintegro = (
            solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO
            and not RevisionDatosTransferencia.objects.filter(
                solicitud_id=solicitud.pk
            ).exists()
        )
        return render(
            request,
            self.template_name,
            {
                "actor": actor,
                "solicitud": solicitud,
                "form": form,
                "ultima_observacion": observacion,
                "estado_factura_reintegro": estado_factura_reintegro,
                "falta_transferencia_reintegro": falta_transferencia_reintegro,
                "conflicto_subsanacion": conflicto_subsanacion,
                "puede_editar_subsanacion": puede_editar,
                "bandeja_actual": bandeja,
                "url_volver_detalle": _url_detalle_gasto(solicitud.pk, bandeja=bandeja),
                "url_datos_transferencia": _url_detalle_gasto(
                    solicitud.pk,
                    bandeja=bandeja,
                    abrir="transferencia",
                    fragment="datos-transferencia",
                ),
                "url_documentos": _url_detalle_gasto(
                    solicitud.pk, bandeja=bandeja, abrir="respaldo", fragment="cargar-respaldo"
                ),
            },
            status=status,
        )

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        solicitud = self._solicitud_titular_autorizada(actor, pk)
        if not self._estado_admite_subsanacion(solicitud):
            messages.info(
                request,
                "La solicitud no admite correcciones en su estado actual.",
            )
            return redirect(_url_detalle_gasto(pk, bandeja=_bandeja_param(request)))

        form = CorregirSolicitudGastoForm(
            solicitud=solicitud,
            initial={
                "version": solicitud.version,
                "concepto": solicitud.concepto,
                "monto_estimado": formatear_importe_es_ar(solicitud.monto_estimado),
                "centro_costo": solicitud.centro_costo_id,
            },
        )
        return self._render_form(request, actor=actor, solicitud=solicitud, form=form)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        if request.POST.get("accion") in self.ACCIONES_REENVIO_DESDE_DETALLE:
            return self._reenviar_desde_detalle(request, actor, pk)

        solicitud = self._solicitud_titular_autorizada(actor, pk)
        form = CorregirSolicitudGastoForm(request.POST, solicitud=solicitud)
        if not self._estado_admite_subsanacion(solicitud):
            return self._render_form(
                request,
                actor=actor,
                solicitud=solicitud,
                form=form,
                status=409,
            )

        if not form.is_valid():
            return self._render_form(
                request, actor=actor, solicitud=solicitud, form=form, status=400
            )

        try:
            corregir_solicitud_gasto(
                actor=actor,
                solicitud_id=pk,
                expected_version=form.cleaned_data["version"],
                concepto=form.cleaned_data["concepto"],
                monto_estimado=form.cleaned_data["monto_estimado"],
                centro_costo=form.cleaned_data["centro_costo"],
            )
        except ExpenseNotFoundError as exc:
            raise Http404("Solicitud inexistente o no visible.") from exc
        except ExpensePermissionDeniedError as exc:
            raise PermissionDenied(str(exc)) from exc
        except InvalidSubsanacionInputError as exc:
            form.add_error(None, str(exc))
            return self._render_form(
                request, actor=actor, solicitud=solicitud, form=form, status=400
            )
        except (ConcurrencyConflictError, InvalidTransitionError):
            solicitud = self._solicitud_titular_autorizada(actor, pk)
            return self._render_form(
                request,
                actor=actor,
                solicitud=solicitud,
                form=form,
                status=409,
            )

        messages.success(
            request,
            "Solicitud corregida y reenviada para evaluación.",
        )
        return redirect(_url_detalle_gasto(pk, bandeja=_bandeja_param(request)))

    def _reenviar_desde_detalle(
        self, request: HttpRequest, actor: Any, pk: int
    ) -> HttpResponse:
        bandeja = _bandeja_param(request)
        status = 409
        try:
            corregir_solicitud_gasto(
                actor=actor,
                solicitud_id=pk,
                expected_version=request.POST.get("version"),
                reenviar_desde_detalle=True,
            )
        except ExpenseNotFoundError as exc:
            raise Http404("Solicitud inexistente o no visible.") from exc
        except ExpensePermissionDeniedError as exc:
            raise PermissionDenied(str(exc)) from exc
        except InvalidSubsanacionInputError as exc:
            error = str(exc)
            status = 400
        except InvalidTransitionError as exc:
            error = str(exc)
        except ConcurrencyConflictError:
            error = "La solicitud cambió. Revisá el estado actual antes de volver a reenviar."
        else:
            messages.success(request, "Solicitud reenviada a revisión.")
            return redirect(_url_detalle_gasto(pk, bandeja=bandeja, fragment="top"))

        solicitud = self._solicitud_titular_autorizada(actor, pk)
        context = _solicitud_detail_context(actor, solicitud, bandeja=bandeja)
        context["error_reenvio_observada"] = error
        return render(request, "gastos/solicitud_detail.html", context, status=status)


class SolicitudGastoCerrarView(View):
    """Confirmación sensible y ejecución del cierre administrativo del gasto."""

    def _autorizar_y_cargar(
        self, request: HttpRequest, pk: int
    ) -> tuple[Any, SolicitudGasto] | tuple[HttpResponse, None]:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result, None
        actor = result
        solicitud = get_object_or_404(visible_expenses(actor), pk=pk)
        tiene_metadatos = has_capability(
            actor, "documentos.consultar_metadatos"
        ) or has_capability(actor, "documentos.ver_metadatos")
        if not has_capability(actor, "gastos.cerrar") or not tiene_metadatos:
            raise PermissionDenied(
                "No tenés las capacidades requeridas para cerrar solicitudes."
            )
        return actor, solicitud

    def _render_confirm(
        self,
        request: HttpRequest,
        *,
        actor: Any,
        solicitud: SolicitudGasto,
        form: CerrarSolicitudGastoForm,
        evaluacion: Any,
        error_cierre: str = "",
        status: int = 200,
    ) -> HttpResponse:
        pago_consulta = consultar_pago_externo(actor=actor, solicitud_id=solicitud.pk)
        pago_importes = (
            {
                "bruto": pago_consulta.monto_bruto,
                "retencion_atp": pago_consulta.monto_retencion_atp,
                "neto": pago_consulta.importe,
            }
            if pago_consulta is not None
            else None
        )
        _marcar_campos_invalidos(form)
        return render(
            request,
            "gastos/solicitud_cerrar_confirm.html",
            {
                "actor": actor,
                "solicitud": solicitud,
                "form": form,
                "evaluacion": evaluacion,
                "pago_consulta": pago_consulta,
                "pago_importes": pago_importes,
                "error_cierre": error_cierre,
                "monto_estimado_formateado": formatear_importe_es_ar(
                    solicitud.monto_estimado
                ),
            },
            status=status,
        )

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        result, solicitud = self._autorizar_y_cargar(request, pk)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        if solicitud is None:
            raise Http404("Solicitud no encontrada.")

        evaluacion = evaluar_requisitos_cierre(solicitud)
        if evaluacion.ya_cerrada:
            messages.info(request, "La solicitud ya fue cerrada administrativamente.")
            return redirect(reverse("gastos:detalle", kwargs={"pk": pk}))
        if not evaluacion.puede_cerrar:
            messages.info(
                request,
                "La solicitud aún tiene requisitos pendientes antes del cierre.",
            )
            return redirect(reverse("gastos:detalle", kwargs={"pk": pk}) + "#cierre-tramite")

        form = CerrarSolicitudGastoForm(
            initial={
                "version": solicitud.version,
                "huella_cierre": evaluacion.huella_cierre,
            }
        )
        return self._render_confirm(
            request,
            actor=actor,
            solicitud=solicitud,
            form=form,
            evaluacion=evaluacion,
        )

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        result, solicitud = self._autorizar_y_cargar(request, pk)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        if solicitud is None:
            raise Http404("Solicitud no encontrada.")

        form = CerrarSolicitudGastoForm(request.POST)
        if not form.is_valid():
            evaluacion = evaluar_requisitos_cierre(solicitud)
            return self._render_confirm(
                request,
                actor=actor,
                solicitud=solicitud,
                form=form,
                evaluacion=evaluacion,
                status=400,
            )

        try:
            cerrar_solicitud_gasto(
                actor=actor,
                solicitud_id=pk,
                expected_version=form.cleaned_data["version"],
                huella_cierre=form.cleaned_data["huella_cierre"],
                observacion=form.cleaned_data["observacion"],
            )
        except ExpenseNotFoundError as exc:
            raise Http404("Solicitud inexistente o no visible.") from exc
        except ExpensePermissionDeniedError as exc:
            raise PermissionDenied(str(exc)) from exc
        except InvalidCierreInputError as exc:
            form.add_error(None, str(exc))
            evaluacion = evaluar_requisitos_cierre(solicitud)
            return self._render_confirm(
                request,
                actor=actor,
                solicitud=solicitud,
                form=form,
                evaluacion=evaluacion,
                status=400,
            )
        except (ConcurrencyConflictError, InvalidTransitionError) as exc:
            solicitud.refresh_from_db()
            evaluacion = evaluar_requisitos_cierre(solicitud)
            return self._render_confirm(
                request,
                actor=actor,
                solicitud=solicitud,
                form=form,
                evaluacion=evaluacion,
                error_cierre=str(exc),
                status=409,
            )

        messages.success(
            request,
            "Trámite cerrado administrativamente con documentación conforme.",
        )
        return redirect(_url_detalle_gasto(pk, bandeja=_bandeja_param(request)))


class SolicitudGastoDocumentosView(View):
    """Aporta o reemplaza respaldo usando el servicio documental existente."""

    def _solicitud_autorizada(self, request: HttpRequest, pk: int) -> tuple[Any, Any]:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result, None
        actor = result
        solicitud = get_object_or_404(visible_expenses(actor), pk=pk)
        if not has_capability(actor, "documentos.incorporar"):
            raise PermissionDenied("No tenés permiso para incorporar documentos.")
        bandeja = _bandeja_param(request)
        if CierreGasto.objects.filter(solicitud_id=solicitud.pk).exists():
            if request.method == "POST":
                return (
                    HttpResponse(
                        "El trámite fue cerrado administrativamente y no admite nuevos respaldos.",
                        status=409,
                        content_type="text/plain; charset=utf-8",
                    ),
                    None,
                )
            messages.info(
                request,
                "El trámite fue cerrado y ya no admite nuevos respaldos en Gastos.",
            )
            destino = _url_detalle_gasto(
                pk, bandeja=bandeja, fragment="respaldo-documental"
            )
            return redirect(destino), None
        if solicitud.estado == EstadoSolicitud.RECHAZADA:
            destino = _url_detalle_gasto(
                pk, bandeja=bandeja, fragment="respaldo-documental"
            )
            return redirect(destino), None
        return actor, solicitud

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        result, solicitud = self._solicitud_autorizada(request, pk)
        if isinstance(result, HttpResponse):
            return result
        bandeja = _bandeja_param(request)
        if request.GET.get("cancelar") == "1":
            return redirect(
                _url_detalle_gasto(solicitud.pk, bandeja=bandeja, fragment="cargar-respaldo-titulo")
            )
        reemplaza_param = (request.GET.get("reemplaza") or "").strip()
        return redirect(
            _url_detalle_gasto(
                solicitud.pk,
                abrir="respaldo",
                reemplaza=reemplaza_param,
                bandeja=bandeja,
                fragment="cargar-respaldo",
            )
        )

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        result, solicitud = self._solicitud_autorizada(request, pk)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        bandeja = _bandeja_param(request)
        es_detalle = (request.POST.get("origen_aporte") or "").strip() == "detalle"
        form, versiones = _formulario_aporte_documental(
            actor, solicitud, data=request.POST, files=request.FILES
        )
        status = 400
        if form.is_valid():
            reemplaza_id = form.cleaned_data["reemplaza_id"]
            if reemplaza_id and not any(
                str(v.documento_id) == str(reemplaza_id) for v in versiones
            ):
                form.add_error(
                    "reemplaza_id",
                    "Seleccioná una versión vigente de este gasto o incorporá un documento nuevo.",
                )
            else:
                try:
                    incorporar(
                        actor=actor,
                        referencia=f"gastos:{solicitud.pk}",
                        archivo=form.cleaned_data["archivo"],
                        tipo=form.cleaned_data["tipo"],
                        procedencia=form.cleaned_data["procedencia"],
                        reemplaza_id=int(reemplaza_id) if reemplaza_id else None,
                    )
                except DocumentoNoVisible as exc:
                    raise Http404("La versión no está disponible para este gasto.") from exc
                except ArchivoInvalido as exc:
                    form.add_error(None, str(exc))
                except AlmacenamientoNoDisponible:
                    form.add_error(
                        None,
                        "No se pudo guardar el archivo; el documento no quedó incorporado.",
                    )
                    status = 503
                else:
                    mensaje_aporte = (
                        "El documento se incorporó. Su revisión se mantiene separada del aporte."
                    )
                    if (
                        solicitud.estado == EstadoSolicitud.OBSERVADA
                        and solicitud.solicitante_id == actor.subject_id
                    ):
                        mensaje_aporte += (
                            " La solicitud sigue Observada hasta que confirmes el reenvío."
                        )
                    messages.success(request, mensaje_aporte)
                    return redirect(
                        _url_detalle_gasto(
                            solicitud.pk,
                            bandeja=bandeja,
                            fragment="respaldo-documental" if es_detalle else "",
                        )
                    )

        context = _solicitud_detail_context(
            actor,
            solicitud,
            detalle_aporte_form=form,
            detalle_aporte_versiones=versiones,
            detalle_aporte_con_error=True,
            bandeja=bandeja,
        )
        return render(
            request,
            "gastos/solicitud_detail.html",
            context,
            status=status,
        )


class SolicitudGastoDecidirView(View):
    """Registro de la decisión humana autorizada sobre una solicitud."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        action = request.POST.get("action")
        version = request.POST.get("version")
        motivo = request.POST.get("motivo")
        confirmar_con_mora = (
            (request.POST.get("confirmar_con_mora") or "").strip().lower()
            in ("1", "true", "on", "si")
        )

        try:
            decide_expense(
                actor=actor,
                solicitud_id=pk,
                action=action,
                expected_version=version,
                motivo=motivo,
                confirmar_con_mora=confirmar_con_mora,
            )
            if action == "revertir":
                messages.success(request, "Decisión revertida.")
            url_detalle = _url_detalle_gasto(pk, bandeja=_bandeja_param(request))
            return redirect(url_detalle)
        except ExpenseNotFoundError as exc:
            raise Http404("Solicitud inexistente o no visible.") from exc
        except ExpensePermissionDeniedError as exc:
            raise PermissionDenied(str(exc)) from exc
        except InvalidDecisionInputError as exc:
            if action == "revertir":
                return self._error_reversion(request, actor, pk, error_entrada=exc)
            solicitud = visible_expenses(actor).filter(pk=pk).first()
            if solicitud:
                msg = str(exc)
                es_error_mora = getattr(exc, "campo", None) == "confirmar_con_mora"
                es_error_motivo = not es_error_mora and "motivo" in msg.lower()
                datos_form = request.POST.copy()
                if es_error_mora:
                    datos_form.pop("confirmar_con_mora", None)
                form = DecisionGastoForm(data=datos_form)
                form.is_valid()
                if es_error_mora:
                    form.add_error("confirmar_con_mora", msg)
                elif es_error_motivo:
                    form.add_error("motivo", msg)
                else:
                    form.add_error(None, msg)
                context = _solicitud_detail_context(
                    actor, solicitud, bandeja=_bandeja_param(request)
                )
                context.update(
                    {
                        "decision_form": form,
                        "error_decision": (
                            None if (es_error_motivo or es_error_mora) else msg
                        ),
                    }
                )
                return render(
                    request,
                    "gastos/solicitud_detail.html",
                    context,
                    status=400,
                )
            return HttpResponse(
                str(exc),
                status=400,
                content_type="text/plain; charset=utf-8",
            )
        except (ConcurrencyConflictError, InvalidTransitionError):
            if action == "revertir":
                return self._error_reversion(request, actor, pk)
            solicitud = get_object_or_404(visible_expenses(actor), pk=pk)
            context = _solicitud_detail_context(
                actor, solicitud, bandeja=_bandeja_param(request)
            )
            form = context["decision_form"]
            if form is not None:
                form.initial["motivo"] = motivo
            else:
                context["motivo_decision_ingresado"] = motivo
            context["error_decision"] = (
                "No se registró la decisión. Revisá el estado actual de la solicitud "
                "y las acciones disponibles."
            )
            return render(request, "gastos/solicitud_detail.html", context, status=409)

    def _error_reversion(
        self,
        request: HttpRequest,
        actor: Any,
        pk: int,
        *,
        error_entrada: InvalidDecisionInputError | None = None,
    ) -> HttpResponse:
        solicitud = get_object_or_404(visible_expenses(actor), pk=pk)
        context = _solicitud_detail_context(
            actor, solicitud, bandeja=_bandeja_param(request)
        )
        motivo = request.POST.get("motivo", "")
        form = context["reversion_form"]

        if error_entrada is not None:
            mensaje = str(error_entrada)
        elif context["tiene_cierre"]:
            mensaje = "El trámite está cerrado. No se revirtió la decisión."
        elif context["pago_consulta"] is not None:
            mensaje = "Ya hay un pago registrado. No se revirtió la decisión."
        elif form is None:
            mensaje = "El estado actual de la solicitud no permite revertir la decisión."
        else:
            mensaje = "La solicitud cambió. Revisá el estado actual antes de volver a confirmar."

        if form is not None:
            form = ReversionDecisionGastoForm(
                data={"version": solicitud.version, "motivo": motivo},
                auto_id="id_reversion_%s",
            )
            if error_entrada is not None and "motivo" in mensaje.lower():
                form.add_error("motivo", mensaje)
                mensaje = None
            context["reversion_form"] = form
        else:
            context["motivo_reversion_ingresado"] = motivo.strip()

        context["error_reversion"] = mensaje
        return render(
            request,
            "gastos/solicitud_detail.html",
            context,
            status=400 if error_entrada is not None else 409,
        )
