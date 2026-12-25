"""Registro y rectificación del pago externo."""

from decimal import Decimal, InvalidOperation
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
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from comunes.actores import resolver_actores_visibles
from documentos.services import AlmacenamientoNoDisponible
from gastos.auth import has_capability
from gastos.contracts import (
    DocumentVerificationError,
    OpcionDocumental,
)
from gastos.datos_transferencia import (
    MENSAJE_REINTEGRO_SIN_TRANSFERENCIA_PAGO,
    consultar_revisiones_datos_transferencia,
)
from gastos.forms import (
    PagoExternoForm,
    RectificacionPagoForm,
)
from gastos.models import (
    CierreGasto,
    EstadoSolicitud,
    PagoExterno,
    RevisionDatosTransferencia,
    TipoFlujoGasto,
)
from gastos.payments import (
    PaymentConflictError,
    PaymentExpenseNotFoundError,
    PaymentInvalidExpenseStateError,
    PaymentInvalidInputError,
    PaymentPermissionDeniedError,
    PaymentVersionConflictError,
    consultar_cambios_pago,
    consultar_pago_externo,
    rectificar_pago_externo,
    registrar_pago_externo,
)
from gastos.queries import visible_expenses
from gastos.services import (
    contar_rendiciones_vencidas_solicitante,
    obtener_base_imponible_atp,
)
from gastos.views_comunes import (
    _bandeja_param,
    _cargar_opciones_documentales,
    _enforce_actor,
    _listar_opciones_documentales,
    _pago_externo_registrado,
    _servicio_pago_no_disponible,
    _url_detalle_gasto,
)
from gastos.views_detalle import _solicitud_detail_context


@method_decorator(never_cache, name="dispatch")
class SolicitudGastoPagoView(View):
    """Formulario y registro documentado del pago externo de una solicitud aceptada.

    Orden de comprobaciones:
    1. Identidad de sesión y visibilidad del gasto (404 antes de permisos).
    2. ``gastos.registrar_pago`` (403).
    3. Para un alta nueva, además ``documentos.ver_metadatos`` (listado C01),
       ``documentos.incorporar`` y ``gastos.consultar_todas`` (clasificación
       documental vigente). No se concede ninguna capacidad por abrir el formulario.
    4. Un reenvío sobre un pago existente sólo reautoriza el registro de pago y
       se resuelve contra la representación original del alta, sin C01 ni proveedor.
    5. La carga de archivos la orquesta el servicio con ``operacion_documental``.
    """

    template_name = "gastos/pago_form.html"

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        solicitud = get_object_or_404(visible_expenses(actor), pk=pk)
        if not has_capability(actor, "gastos.registrar_pago"):
            raise PermissionDenied("No posee capacidad para registrar pagos.")

        if _pago_externo_registrado(solicitud) or solicitud.estado != EstadoSolicitud.ACEPTADA:
            return redirect(reverse("gastos:detalle", kwargs={"pk": solicitud.pk}))

        if not has_capability(actor, "documentos.ver_metadatos"):
            raise PermissionDenied(
                "No posee capacidad para consultar metadatos documentales."
            )
        falta_transferencia_reintegro = (
            solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO
            and not RevisionDatosTransferencia.objects.filter(
                solicitud_id=solicitud.pk
            ).exists()
        )
        formulario_habilitado = (
            has_capability(actor, "documentos.incorporar")
            and has_capability(actor, "gastos.consultar_todas")
            and not falta_transferencia_reintegro
        )
        carga = _cargar_opciones_documentales(actor, solicitud)
        if carga is None:
            return _servicio_pago_no_disponible()
        _, opciones = carga

        monto_estimado = solicitud.monto_estimado or Decimal("0.00")
        form = PagoExternoForm(
            opciones_documentales=opciones,
            initial={
                "fecha_pago": timezone.localdate().isoformat(),
                "monto_bruto": self._fmt_ar(monto_estimado),
                "monto_retencion_atp": "0,00",
            },
        )
        return render(
            request,
            self.template_name,
            self._contexto_pago(
                actor,
                solicitud,
                form,
                opciones,
                formulario_habilitado=formulario_habilitado,
            ),
        )

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        solicitud = get_object_or_404(visible_expenses(actor), pk=pk)
        if not has_capability(actor, "gastos.registrar_pago"):
            raise PermissionDenied("No posee capacidad para registrar pagos.")

        # Reenvío sobre un pago ya persistido: idempotencia contra el alta original.
        if _pago_externo_registrado(solicitud):
            return self._reenviar_pago_existente(request, actor, solicitud)

        if solicitud.estado != EstadoSolicitud.ACEPTADA:
            form = PagoExternoForm(request.POST, request.FILES, opciones_documentales=[])
            form.add_error(
                None,
                "La solicitud ya no está en un estado que permita registrar un pago.",
            )
            return render(
                request,
                self.template_name,
                self._contexto_pago(
                    actor,
                    solicitud,
                    form,
                    [],
                    formulario_habilitado=False,
                ),
                status=409,
            )

        self._exigir_capacidades_documentales(actor)

        carga = _cargar_opciones_documentales(actor, solicitud)
        if carga is None:
            reenvio = self._reenviar_si_aparecio_pago(request, actor, solicitud)
            if reenvio is not None:
                return reenvio
            return _servicio_pago_no_disponible()
        proveedor, opciones = carga

        falta_transferencia_reintegro = (
            solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO
            and not RevisionDatosTransferencia.objects.filter(
                solicitud_id=solicitud.pk
            ).exists()
        )
        if falta_transferencia_reintegro:
            form = PagoExternoForm(
                request.POST, request.FILES, opciones_documentales=opciones
            )
            form.add_error(None, MENSAJE_REINTEGRO_SIN_TRANSFERENCIA_PAGO)
            return render(
                request,
                self.template_name,
                self._contexto_pago(
                    actor,
                    solicitud,
                    form,
                    opciones,
                    formulario_habilitado=False,
                ),
                status=409,
            )

        form = PagoExternoForm(
            request.POST, request.FILES, opciones_documentales=opciones
        )
        if not form.is_valid():
            reenvio = self._reenviar_si_aparecio_pago(request, actor, solicitud)
            if reenvio is not None:
                return reenvio
            return render(
                request,
                self.template_name,
                self._contexto_pago(actor, solicitud, form, opciones),
                status=400,
            )

        reenvio = self._reenviar_si_aparecio_pago(request, actor, solicitud)
        if reenvio is not None:
            return reenvio

        confirmar_con_mora = (
            (request.POST.get("confirmar_con_mora") or "").strip().lower()
            in ("1", "true", "on", "si")
        )

        try:
            registrar_pago_externo(
                actor=actor,
                solicitud_id=solicitud.pk,
                monto_bruto=form.cleaned_data["monto_bruto"],
                monto_retencion_atp=form.cleaned_data["monto_retencion_atp"],
                fecha_pago=form.cleaned_data["fecha_pago"],
                referencia_externa=form.cleaned_data["referencia_externa"],
                referencia_documental=form.cleaned_data["referencia_documental"],
                referencia_atp=form.cleaned_data["referencia_atp"],
                comprobante_bancario=form.cleaned_data.get("comprobante_bancario"),
                constancia_atp=form.cleaned_data.get("constancia_atp"),
                document_provider=proveedor,
                confirmar_con_mora=confirmar_con_mora,
            )
        except PaymentExpenseNotFoundError as exc:
            raise Http404("Solicitud inexistente o no visible.") from exc
        except PaymentPermissionDeniedError as exc:
            raise PermissionDenied(str(exc)) from exc
        except PaymentInvalidInputError as exc:
            msg = str(exc)
            form.add_error(None, msg)
            msg_lower = msg.lower()
            if getattr(exc, "campo", None) == "confirmar_con_mora":
                form.add_error("confirmar_con_mora", msg)
            elif "retención debe ser menor" in msg_lower:
                form.add_error("monto_retencion_atp", msg)
            elif "constancia atp" in msg_lower:
                form.add_error("constancia_atp", msg)
            elif "referencia atp" in msg_lower:
                form.add_error("referencia_atp", msg)
            elif "comprobante bancario" in msg_lower:
                form.add_error("comprobante_bancario", msg)
            return render(
                request,
                self.template_name,
                self._contexto_pago(actor, solicitud, form, opciones),
                status=400,
            )
        except PaymentInvalidExpenseStateError as exc:
            msg_estado = str(exc)
            form.add_error(
                None,
                msg_estado
                if "transferencia" in msg_estado.lower()
                else "La solicitud ya no está en un estado que permita registrar un pago.",
            )
            return render(
                request,
                self.template_name,
                self._contexto_pago(
                    actor,
                    solicitud,
                    form,
                    opciones,
                    formulario_habilitado=False,
                ),
                status=409,
            )
        except PaymentConflictError as exc:
            return HttpResponse(
                str(exc),
                status=409,
                content_type="text/plain; charset=utf-8",
            )
        except DocumentVerificationError:
            opciones_actualizadas = _listar_opciones_documentales(
                proveedor, actor, solicitud
            )
            if opciones_actualizadas is not None:
                opciones = opciones_actualizadas
                form = PagoExternoForm(
                    request.POST,
                    request.FILES,
                    opciones_documentales=opciones_actualizadas,
                )
            form.add_error(None, "No se pudo verificar el respaldo comercial del pago.")
            return render(
                request,
                self.template_name,
                self._contexto_pago(actor, solicitud, form, opciones),
                status=409,
            )
        except AlmacenamientoNoDisponible:
            form.add_error(
                None,
                "No se pudo guardar la documentación del pago; no quedó registrado. "
                "Volvé a elegir el archivo.",
            )
            return render(
                request,
                self.template_name,
                self._contexto_pago(actor, solicitud, form, opciones),
                status=503,
            )
        except OSError:
            form.add_error(
                None,
                "No se pudo guardar la documentación del pago; no quedó registrado. "
                "Volvé a elegir el archivo.",
            )
            return render(
                request,
                self.template_name,
                self._contexto_pago(actor, solicitud, form, opciones),
                status=503,
            )

        messages.success(
            request,
            "Pago externo registrado. El comprobante bancario queda disponible "
            "según tus permisos documentales.",
        )
        return redirect(_url_detalle_gasto(solicitud.pk, bandeja=_bandeja_param(request)))

    @staticmethod
    def _exigir_capacidades_documentales(actor: Any) -> None:
        if not has_capability(actor, "documentos.ver_metadatos"):
            raise PermissionDenied(
                "No posee capacidad para consultar metadatos documentales."
            )
        if not has_capability(actor, "documentos.incorporar"):
            raise PermissionDenied("No posee capacidad para incorporar documentos.")
        if not has_capability(actor, "gastos.consultar_todas"):
            raise PermissionDenied(
                "La incorporación del comprobante exige consulta global de gastos."
            )

    def _reenviar_pago_existente(
        self, request: HttpRequest, actor: Any, solicitud: Any
    ) -> HttpResponse:
        """Resuelve un reenvío de alta sin proveedor ni C01.

        La comparación autoritativa usa la representación original del alta. Un
        reenvío idéntico redirige sin escribir documentos ni eventos; datos
        distintos responden 409. No se exige volver a adjuntar el PDF ni elegir
        la constancia ATP para reconocer una respuesta perdida.
        """
        try:
            registrar_pago_externo(
                actor=actor,
                solicitud_id=solicitud.pk,
                importe=request.POST.get("importe") or None,
                monto_bruto=request.POST.get("monto_bruto") or None,
                monto_retencion_atp=(
                    request.POST.get("monto_retencion_atp") or Decimal("0.00")
                ),
                fecha_pago=request.POST.get("fecha_pago"),
                referencia_externa=request.POST.get("referencia_externa", ""),
                referencia_documental=request.POST.get("referencia_documental"),
                referencia_atp=request.POST.get("referencia_atp", ""),
                document_provider=None,
            )
        except PaymentExpenseNotFoundError as exc:
            raise Http404("Solicitud inexistente o no visible.") from exc
        except PaymentPermissionDeniedError as exc:
            raise PermissionDenied(str(exc)) from exc
        except PaymentInvalidInputError as exc:
            context = _solicitud_detail_context(
                actor, solicitud, bandeja=_bandeja_param(request)
            )
            context["error_pago"] = str(exc)
            return render(
                request,
                "gastos/solicitud_detail.html",
                context,
                status=400,
            )
        except (PaymentInvalidExpenseStateError, PaymentConflictError) as exc:
            return HttpResponse(
                str(exc),
                status=409,
                content_type="text/plain; charset=utf-8",
            )
        except DocumentVerificationError:
            return HttpResponse(
                "No se pudo verificar el respaldo comercial del pago.",
                status=409,
                content_type="text/plain; charset=utf-8",
            )
        return redirect(_url_detalle_gasto(solicitud.pk, bandeja=_bandeja_param(request)))

    def _reenviar_si_aparecio_pago(
        self, request: HttpRequest, actor: Any, solicitud: Any
    ) -> HttpResponse | None:
        """Reconoce un pago confirmado durante la ventana de una salida preliminar."""
        if not _pago_externo_registrado(solicitud):
            return None
        return self._reenviar_pago_existente(request, actor, solicitud)

    @staticmethod
    def _fmt_ar(dec: Decimal | None) -> str:
        if dec is None:
            return "—"
        partes = f"{dec:.2f}".split(".")
        entero = f"{int(partes[0]):,}".replace(",", ".")
        return f"{entero},{partes[1]}"

    @staticmethod
    def _contexto_pago(
        actor: Any,
        solicitud: Any,
        form: PagoExternoForm,
        opciones: list[OpcionDocumental],
        *,
        formulario_habilitado: bool = True,
    ) -> dict[str, Any]:
        base_imponible = obtener_base_imponible_atp()
        mora_solicitante_vencidas = contar_rendiciones_vencidas_solicitante(
            solicitud.solicitante_id,
            excluir_solicitud_id=solicitud.pk,
        )
        puede_consultar_deuda_documental = has_capability(actor, "gastos.consultar_todas")
        revisiones = consultar_revisiones_datos_transferencia(actor, solicitud.pk) or ()
        datos_actuales = revisiones[-1] if revisiones else None

        solicitante_usuario = getattr(solicitud, "solicitante", None)
        solicitante_nombre = ""
        solicitante_email = ""
        if solicitante_usuario is not None:
            if hasattr(solicitante_usuario, "get_full_name"):
                solicitante_nombre = solicitante_usuario.get_full_name().strip()
            if not solicitante_nombre:
                solicitante_nombre = getattr(solicitante_usuario, "username", "")
            solicitante_email = getattr(solicitante_usuario, "email", "") or ""
        solicitante_display = solicitante_nombre or "Solicitante no informado"

        def _decimal_formulario(valor: Any) -> Decimal | None:
            if valor in (None, ""):
                return None
            texto = str(valor).strip()
            if texto.startswith("$"):
                texto = texto[1:].strip()
            if "." in texto and "," in texto:
                pos_punto = texto.rfind(".")
                pos_coma = texto.rfind(",")
                if pos_coma > pos_punto:
                    texto = texto.replace(".", "").replace(",", ".")
                else:
                    texto = texto.replace(",", "")
            elif "," in texto:
                texto = texto.replace(",", ".")
            elif texto.count(".") > 1:
                texto = texto.replace(".", "")
            try:
                numero = Decimal(texto)
            except (ValueError, InvalidOperation):
                return None
            return numero if numero.is_finite() else None

        bruto_valor = _decimal_formulario(form["monto_bruto"].value())
        if bruto_valor is None:
            bruto_valor = solicitud.monto_estimado
        aplica_atp = bruto_valor is not None and bruto_valor >= base_imponible
        retencion_raw = form["monto_retencion_atp"].value()
        if form.is_bound and retencion_raw in (None, ""):
            retencion_valor = None
        else:
            retencion_valor = _decimal_formulario(retencion_raw)
            if retencion_valor is None and not form.is_bound:
                retencion_valor = Decimal("0.00")
        neto_inicial = (
            bruto_valor - retencion_valor
            if bruto_valor is not None
            and retencion_valor is not None
            and bruto_valor > retencion_valor
            else None
        )
        if retencion_valor is None:
            resumen_atp = "Por definir"
            mostrar_atp = False
        elif retencion_valor == Decimal("0.00"):
            resumen_atp = "No aplica"
            mostrar_atp = False
        else:
            mostrar_atp = True
            resumen_atp = "Pendiente de aporte"

        respaldo_seleccionado_etiqueta = ""
        if opciones:
            valor_sel = form["referencia_documental"].value()
            opcion_sel = next(
                (o for o in opciones if o.referencia_documental == valor_sel),
                None,
            )
            if opcion_sel is None and opciones:
                opcion_sel = opciones[0]
            if opcion_sel is not None:
                respaldo_seleccionado_etiqueta = PagoExternoForm._etiqueta_opcion(opcion_sel)

        fecha_raw = str(form["fecha_pago"].value() or "").strip()
        fecha_partes = fecha_raw.split("-")
        fecha_inicial_legible = (
            f"{fecha_partes[2]}/{fecha_partes[1]}/{fecha_partes[0]}"
            if len(fecha_partes) == 3 and all(p.isdigit() for p in fecha_partes)
            else "—"
        )

        return {
            "solicitud": solicitud,
            "solicitante_nombre": solicitante_display,
            "solicitante_email": solicitante_email,
            "actor": actor,
            "form": form,
            "fecha_inicial_legible": fecha_inicial_legible,
            "opciones_documentales": opciones,
            "respaldo_seleccionado_etiqueta": respaldo_seleccionado_etiqueta,
            "formulario_habilitado": formulario_habilitado,
            "puede_incorporar_documentos": has_capability(
                actor, "documentos.incorporar"
            ),
            "tramite_id": f"gastos:{solicitud.pk}",
            "base_imponible_atp": base_imponible,
            "base_imponible_atp_formateada": SolicitudGastoPagoView._fmt_ar(base_imponible),
            "aplica_atp": aplica_atp,
            "bruto_inicial": bruto_valor,
            "retencion_inicial": retencion_valor,
            "neto_inicial": neto_inicial,
            "monto_estimado_formateado": SolicitudGastoPagoView._fmt_ar(
                solicitud.monto_estimado
            ),
            "mostrar_atp_inicial": mostrar_atp,
            "resumen_atp_inicial": resumen_atp,
            "constancia_atp_enviada": bool(form.files.get("constancia_atp")),
            "datos_transferencia_actual": datos_actuales,
            "falta_transferencia_reintegro": bool(
                solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO
                and datos_actuales is None
            ),
            "beneficiario": (
                datos_actuales.titular_nombre if datos_actuales is not None else ""
            ),
            "puede_ver_datos_banco": datos_actuales is not None,
            "mora_solicitante_vencidas": mora_solicitante_vencidas,
            "puede_consultar_deuda_documental": puede_consultar_deuda_documental,
        }


@method_decorator(never_cache, name="dispatch")
class SolicitudGastoPagoRectificarView(View):
    """Rectificación autorizada de datos y comprobante, con versión esperada."""

    template_name = "gastos/pago_rectificacion.html"

    def _solicitud_autorizada(
        self, request: HttpRequest, pk: int
    ) -> tuple[Any, Any, Any]:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result, None, None
        actor = result
        solicitud = get_object_or_404(visible_expenses(actor), pk=pk)
        if not has_capability(actor, "gastos.registrar_pago"):
            raise PermissionDenied("No posee capacidad para rectificar pagos.")
        pago = PagoExterno.objects.filter(solicitud=solicitud).first()
        if pago is None:
            raise Http404("La solicitud no tiene un pago registrado.")
        return actor, solicitud, pago

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        actor, solicitud, pago = self._solicitud_autorizada(request, pk)
        if isinstance(actor, HttpResponse):
            return actor
        if CierreGasto.objects.filter(solicitud_id=solicitud.pk).exists():
            messages.info(
                request,
                "La solicitud ya fue cerrada administrativamente y el pago no puede rectificarse.",
            )
            return redirect(_url_detalle_gasto(solicitud.pk, bandeja=_bandeja_param(request)))
        return render(
            request,
            self.template_name,
            self._contexto(actor, solicitud, pago, self._formulario(pago)),
        )

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        actor, solicitud, pago = self._solicitud_autorizada(request, pk)
        if isinstance(actor, HttpResponse):
            return actor
        form = RectificacionPagoForm(request.POST, request.FILES)
        if not form.is_valid():
            return render(
                request,
                self.template_name,
                self._contexto(actor, solicitud, pago, form),
                status=400,
            )
        try:
            pago = rectificar_pago_externo(
                actor=actor,
                solicitud_id=solicitud.pk,
                version_esperada=form.cleaned_data["version_esperada"],
                motivo=form.cleaned_data["motivo"],
                fecha_pago=form.cleaned_data["fecha_pago"],
                monto_bruto=form.cleaned_data["monto_bruto"],
                monto_retencion_atp=form.cleaned_data["monto_retencion_atp"],
                referencia_externa=form.cleaned_data["referencia_externa"],
                referencia_atp=form.cleaned_data["referencia_atp"],
                comprobante_bancario=form.cleaned_data.get("comprobante_bancario"),
            )
        except PaymentExpenseNotFoundError as exc:
            raise Http404("Solicitud inexistente o no visible.") from exc
        except PaymentPermissionDeniedError as exc:
            raise PermissionDenied(str(exc)) from exc
        except PaymentVersionConflictError as exc:
            form.add_error(None, str(exc))
            pago.refresh_from_db()
            return render(
                request,
                self.template_name,
                self._contexto(actor, solicitud, pago, form),
                status=409,
            )
        except PaymentConflictError as exc:
            form.add_error(None, str(exc))
            return render(
                request,
                self.template_name,
                self._contexto(actor, solicitud, pago, form),
                status=409,
            )
        except PaymentInvalidInputError as exc:
            msg = str(exc)
            form.add_error(None, msg)
            if "referencia atp" in msg.lower():
                form.add_error("referencia_atp", msg)
            return render(
                request,
                self.template_name,
                self._contexto(actor, solicitud, pago, form),
                status=400,
            )
        except AlmacenamientoNoDisponible:
            form.add_error(
                None,
                "No se pudo guardar el comprobante; el pago conserva su versión anterior. "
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
                "No se pudo guardar el comprobante; el pago conserva su versión anterior. "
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
            f"Pago rectificado a la versión {pago.version}. La historia anterior "
            "se conserva.",
        )
        return redirect(_url_detalle_gasto(solicitud.pk, bandeja=_bandeja_param(request)))

    @staticmethod
    def _formulario(pago: PagoExterno) -> RectificacionPagoForm:
        return RectificacionPagoForm(
            initial={
                "version_esperada": pago.version,
                "fecha_pago": pago.fecha_pago.isoformat(),
                "monto_bruto": SolicitudGastoPagoView._fmt_ar(pago.monto_bruto),
                "monto_retencion_atp": SolicitudGastoPagoView._fmt_ar(pago.monto_retencion_atp),
                "referencia_externa": pago.referencia_externa,
                "referencia_atp": pago.referencia_atp,
            }
        )

    @staticmethod
    def _contexto(
        actor: Any,
        solicitud: Any,
        pago: PagoExterno,
        form: RectificacionPagoForm,
    ) -> dict[str, Any]:
        revisiones = consultar_revisiones_datos_transferencia(actor, solicitud.pk) or ()
        cambios_pago = consultar_cambios_pago(actor, solicitud.pk)
        actores_visibles = resolver_actores_visibles(
            (cambio.actor_id for cambio in cambios_pago),
            puede_ver_internos=has_capability(actor, "gastos.consultar_todas"),
            titular_actor_id=solicitud.solicitante_id,
        )
        return {
            "solicitud": solicitud,
            "pago": pago,
            "pago_consulta": consultar_pago_externo(actor, solicitud.pk),
            "form": form,
            "actor": actor,
            "actores_visibles": actores_visibles,
            "datos_transferencia_actual": revisiones[-1] if revisiones else None,
            "cambios_pago": cambios_pago,
            "puede_descargar_documentos": has_capability(
                actor, "documentos.recuperar_contenido"
            ),
            "tramite_id": f"gastos:{solicitud.pk}",
        }
