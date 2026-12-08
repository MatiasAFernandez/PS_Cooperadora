"""Vista de presentación de solicitudes de gasto."""

import re
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import (
    HttpRequest,
    HttpResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from comunes.models import Circuito
from documentos.models import Documento
from documentos.operaciones import operacion_documental
from documentos.policy import ArchivoInvalido, validar_archivo
from documentos.services import incorporar
from gastos.auth import has_capability
from gastos.datos_transferencia import (
    CAMPOS_BANCARIOS_TRANSFERENCIA,
    CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR,
    DatosTransferenciaInvalidInputError,
)
from gastos.forms import (
    DatosTransferenciaForm,
    RespaldoSolicitudForm,
    SolicitudGastoForm,
    parse_pk_positivo_ascii,
)
from gastos.models import (
    CentroCosto,
    ProveedorFrecuente,
    TipoFlujoGasto,
)
from gastos.proveedores_frecuentes import datos_transferencia_desde_proveedor
from gastos.services import (
    DeudaDocumentalBloqueoError,
    crear_solicitud_gasto,
    verificar_deuda_documental_solicitante,
)
from gastos.views_comunes import (
    _carga_respaldo_multiple,
    _enforce_actor,
    _marcar_campos_invalidos,
    _puede_adjuntar_respaldo,
)
from identidad.bloqueos_presentacion import permiso_para_actor


class SolicitudGastoCreateView(View):
    """Presentación de una nueva solicitud de gasto."""

    @staticmethod
    def _contexto(
        actor: Any,
        form: SolicitudGastoForm,
        datos_form: DatosTransferenciaForm,
        respaldo_form: RespaldoSolicitudForm,
        resumen_deuda: Any,
    ) -> dict[str, Any]:
        _marcar_campos_invalidos(form, datos_form, respaldo_form)
        return {
            "form": form,
            "datos_form": datos_form,
            "respaldo_form": respaldo_form,
            "actor": actor,
            "resumen_deuda": resumen_deuda,
            "puede_adjuntar_respaldo": _puede_adjuntar_respaldo(actor),
            "tiene_proveedores_frecuentes": ProveedorFrecuente.objects.filter(
                activo=True
            ).exists(),
        }

    def get(self, request: HttpRequest) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        if not has_capability(actor, "gastos.presentar"):
            raise PermissionDenied("No posee capacidad para presentar gastos.")

        permiso = permiso_para_actor(actor, Circuito.GASTO)
        resumen_deuda = verificar_deuda_documental_solicitante(
            actor, permiso=permiso, registrar=True,
        )
        if mensaje := permiso.mensaje_bloqueo_manual:
            return render(request, "comunes/presentacion_bloqueada.html", {
                "actor": actor,
                "mensaje": mensaje,
                "url_listado": "gastos:lista",
                "circuito": "Gastos",
            }, status=403)
        form = SolicitudGastoForm()
        datos_form = DatosTransferenciaForm()
        respaldo_form = RespaldoSolicitudForm()
        return render(
            request,
            "gastos/solicitud_form.html",
            self._contexto(actor, form, datos_form, respaldo_form, resumen_deuda),
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        if not has_capability(actor, "gastos.presentar"):
            raise PermissionDenied("No posee capacidad para presentar gastos.")

        if request.FILES and not _puede_adjuntar_respaldo(actor):
            raise PermissionDenied("No posee permiso para adjuntar el respaldo.")

        permiso = permiso_para_actor(actor, Circuito.GASTO)
        resumen_deuda = verificar_deuda_documental_solicitante(
            actor, permiso=permiso, registrar=True,
        )

        tiene_datos_bancarios = any(
            (request.POST.get(c) or "").strip() for c in CAMPOS_BANCARIOS_TRANSFERENCIA
        )

        cc_list = request.POST.getlist("centro_costo")
        cc_catalog_raw = ""
        cc_transfer_raw = ""
        if len(cc_list) >= 2:
            cc_catalog_raw = (cc_list[0] or "").strip()
            cc_transfer_raw = (cc_list[1] or "").strip()
        elif len(cc_list) == 1:
            val = (cc_list[0] or "").strip()
            if (
                val
                and tiene_datos_bancarios
                and not re.fullmatch(r"[+-]?\d+", val)
            ):
                cc_transfer_raw = val
            else:
                cc_catalog_raw = val

        cc = None
        centro_costo_nombre = ""
        numero_cc = parse_pk_positivo_ascii(cc_catalog_raw)
        if numero_cc is not None:
            cc = CentroCosto.objects.filter(pk=numero_cc, activo=True).first()
            if cc:
                centro_costo_nombre = cc.nombre

        solicitud_post = request.POST.copy()
        if cc is not None:
            solicitud_post["centro_costo"] = str(cc.pk)
        elif cc_catalog_raw:
            solicitud_post["centro_costo"] = cc_catalog_raw
        else:
            solicitud_post["centro_costo"] = ""

        form = SolicitudGastoForm(solicitud_post, request.FILES)

        proveedor_raw = (request.POST.get("proveedor_frecuente") or "").strip()
        conflicto_proveedor_manual = bool(proveedor_raw and tiene_datos_bancarios)
        if tiene_datos_bancarios and not conflicto_proveedor_manual:
            datos_post = request.POST.copy()
            if cc_transfer_raw and (cc is None or cc_transfer_raw != str(cc.pk)):
                datos_post["centro_costo"] = cc_transfer_raw
            elif cc is not None:
                datos_post["centro_costo"] = cc.nombre
            else:
                datos_post["centro_costo"] = ""

            datos_form = DatosTransferenciaForm(
                datos_post,
                centro_costo_default=(
                    centro_costo_nombre or CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR
                ),
            )
        elif conflicto_proveedor_manual:
            datos_form = DatosTransferenciaForm(request.POST.copy())
        else:
            datos_form = DatosTransferenciaForm({})

        respaldo_form = RespaldoSolicitudForm(request.POST, request.FILES)
        # La limpieza previa evita que full_clean descarte el error de cantidad.
        respaldo_form.is_valid()
        error_carga = (
            "Adjuntá un solo archivo de respaldo."
            if _carga_respaldo_multiple(request, form.campos_adicionales)
            else ""
        )
        if error_carga:
            respaldo_form.add_error("respaldo_archivo", error_carga)

        if permiso.manual_impide_presentar or resumen_deuda.tiene_bloqueo:
            total = len(resumen_deuda.en_mora_para_bloqueo)
            form.add_error(
                None,
                permiso.mensaje_bloqueo_manual or
                f"Presentación bloqueada: Registrás {total} compras directas "
                "con rendición de factura definitiva vencida. "
                "Debés regularizar los comprobantes pendientes antes de presentar nuevas.",
            )
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(actor, form, datos_form, respaldo_form, resumen_deuda),
                status=400,
            )

        form_valido = form.is_valid()
        if conflicto_proveedor_manual:
            form.add_error(
                "proveedor_frecuente",
                "Elegí un proveedor frecuente o cargá los datos bancarios manualmente, "
                "no ambas opciones a la vez.",
            )
            datos_valido = False
        else:
            datos_valido = datos_form.is_valid()
        if error_carga or conflicto_proveedor_manual or not (form_valido and datos_valido):
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(actor, form, datos_form, respaldo_form, resumen_deuda),
                status=400,
            )

        if not respaldo_form.is_valid():
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(actor, form, datos_form, respaldo_form, resumen_deuda),
                status=400,
            )

        archivo_subido = respaldo_form.cleaned_data.get("respaldo_archivo")
        archivo = None
        if archivo_subido:
            try:
                archivo = validar_archivo(archivo_subido)
            except ArchivoInvalido as exc:
                respaldo_form.add_error("respaldo_archivo", str(exc))
                return render(
                    request,
                    "gastos/solicitud_form.html",
                    self._contexto(actor, form, datos_form, respaldo_form, resumen_deuda),
                    status=400,
                )

        proveedor_elegido = form.cleaned_data.get("proveedor_frecuente")
        cc_validado = form.cleaned_data.get("centro_costo")
        datos_transferencia_final = (
            datos_transferencia_desde_proveedor(
                proveedor_elegido,
                cc_validado.nombre if cc_validado else "",
            )
            if proveedor_elegido is not None
            else datos_form.datos_transferencia
        )

        try:
            if archivo is None and not request.FILES:
                solicitud = crear_solicitud_gasto(
                    actor=actor,
                    concepto=form.cleaned_data["concepto"],
                    monto_estimado=form.cleaned_data["monto_estimado"],
                    unidad_requirente="",
                    tipo_flujo=form.cleaned_data.get(
                        "tipo_flujo", TipoFlujoGasto.COMPRA_DIRECTA
                    ),
                    centro_costo=form.cleaned_data.get("centro_costo"),
                    datos_transferencia=datos_transferencia_final,
                    origen_proveedor_frecuente=proveedor_elegido is not None,
                    datos_formulario=solicitud_post, archivos_formulario=request.FILES,
                )
            else:
                # El tipo se deriva de la modalidad ya validada, nunca del POST.
                tipo_respaldo = (
                    Documento.Tipo.FACTURA_PROVEEDOR
                    if form.cleaned_data.get("tipo_flujo") == TipoFlujoGasto.REINTEGRO
                    else Documento.Tipo.PRESUPUESTO_PROFORMA
                )
                with operacion_documental() as escrituras:
                    solicitud = crear_solicitud_gasto(
                        actor=actor,
                        concepto=form.cleaned_data["concepto"],
                        monto_estimado=form.cleaned_data["monto_estimado"],
                        unidad_requirente="",
                        tipo_flujo=form.cleaned_data.get(
                            "tipo_flujo", TipoFlujoGasto.COMPRA_DIRECTA
                        ),
                        centro_costo=form.cleaned_data.get("centro_costo"),
                        datos_transferencia=datos_transferencia_final,
                        origen_proveedor_frecuente=proveedor_elegido is not None,
                        datos_formulario=solicitud_post, archivos_formulario=request.FILES,
                        _escrituras=escrituras,
                    )
                    if archivo is not None:
                        procedencia_respaldo = (
                            Documento.Procedencia.INTERNO_COOPERADORA
                            if has_capability(actor, "gastos.consultar_todas")
                            else Documento.Procedencia.SOLICITANTE
                        )
                        incorporar(
                            actor=actor,
                            referencia=f"gastos:{solicitud.pk}",
                            archivo=archivo,
                            tipo=tipo_respaldo,
                            procedencia=procedencia_respaldo,
                            _escrituras=escrituras,
                        )
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
            return render(request, "gastos/solicitud_form.html",
                          self._contexto(actor, form, datos_form, respaldo_form, resumen_deuda),
                          status=400)
        except DeudaDocumentalBloqueoError as exc:
            form.add_error(None, str(exc))
            # Si había adjuntos, la operación exterior pudo revertir la observación.
            resumen_deuda = verificar_deuda_documental_solicitante(actor, registrar=True)
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(actor, form, datos_form, respaldo_form, resumen_deuda),
                status=400,
            )
        except DatosTransferenciaInvalidInputError as exc:
            datos_form.add_error(None, str(exc))
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(actor, form, datos_form, respaldo_form, resumen_deuda),
                status=400,
            )
        except ArchivoInvalido as exc:
            if archivo is None:
                raise
            respaldo_form.add_error("respaldo_archivo", str(exc))
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(actor, form, datos_form, respaldo_form, resumen_deuda),
                status=400,
            )
        except OSError:
            if archivo is None:
                raise
            respaldo_form.add_error(
                "respaldo_archivo",
                "No se pudo guardar el archivo; la solicitud no quedó presentada. "
                "Volvé a elegir el respaldo.",
            )
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(actor, form, datos_form, respaldo_form, resumen_deuda),
                status=503,
            )

        return redirect(reverse("gastos:detalle", kwargs={"pk": solicitud.pk}))


# Límite superior de un pk BigAutoField de PostgreSQL.
