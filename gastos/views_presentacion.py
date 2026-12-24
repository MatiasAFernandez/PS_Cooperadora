"""Vista de presentación de solicitudes de gasto."""

import re
from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import (
    HttpRequest,
    HttpResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from comunes.models import Circuito
from documentos.policy import ArchivoInvalido, validar_archivo
from gastos.auth import has_capability
from gastos.datos_transferencia import (
    CAMPOS_BANCARIOS_TRANSFERENCIA,
    CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR,
    MENSAJE_PROVEEDOR_FRECUENTE_SOLO_COMPRA_DIRECTA,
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
    TipoFlujoGasto,
)
from gastos.pendientes_solicitante import mensaje_confirmacion_presentacion
from gastos.proveedores_frecuentes import (
    catalogo_proveedores_verificacion,
    datos_transferencia_desde_proveedor,
)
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
from identidad.datos_bancarios import datos_bancarios_para_precarga


@method_decorator(never_cache, name="dispatch")
class SolicitudGastoCreateView(View):
    """Presentación de una nueva solicitud de gasto."""

    @staticmethod
    def _contexto(
        actor: Any,
        form: SolicitudGastoForm,
        datos_form: DatosTransferenciaForm,
        respaldo_form: RespaldoSolicitudForm,
        resumen_deuda: Any,
        *,
        tiene_centros_activos: bool,
        datos_bancarios_personales: dict[str, str] | None = None,
        precarga_bancarios_aplicada: bool = False,
    ) -> dict[str, Any]:
        _marcar_campos_invalidos(form, datos_form, respaldo_form)
        modalidad_actual = (
            form["tipo_flujo"].value() or TipoFlujoGasto.COMPRA_DIRECTA
        )
        proveedores_datos = catalogo_proveedores_verificacion()
        if datos_bancarios_personales is None:
            datos_bancarios_personales = datos_bancarios_para_precarga(actor)
        return {
            "form": form,
            "datos_form": datos_form,
            "respaldo_form": respaldo_form,
            "actor": actor,
            "resumen_deuda": resumen_deuda,
            "puede_adjuntar_respaldo": _puede_adjuntar_respaldo(actor),
            "respaldo_archivo_enviado": bool(
                respaldo_form.files and "respaldo_archivo" in respaldo_form.files
            ),
            "tiene_centros_activos": tiene_centros_activos,
            "modalidad_seleccionada": modalidad_actual,
            "tiene_proveedores_frecuentes": bool(proveedores_datos),
            "proveedores_frecuentes_datos": proveedores_datos,
            "datos_bancarios_personales": datos_bancarios_personales,
            "precarga_bancarios_aplicada": bool(
                precarga_bancarios_aplicada
                and modalidad_actual == TipoFlujoGasto.REINTEGRO
                and datos_bancarios_personales is not None
            ),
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
        tiene_centros_activos = CentroCosto.objects.filter(activo=True).exists()
        puede_adjuntar = _puede_adjuntar_respaldo(actor)
        tipo_flujo_get = (request.GET.get("tipo_flujo") or "").strip()
        modalidad_inicial = (
            TipoFlujoGasto.REINTEGRO
            if tipo_flujo_get == TipoFlujoGasto.REINTEGRO
            else TipoFlujoGasto.COMPRA_DIRECTA
        )
        datos_bancarios_personales = datos_bancarios_para_precarga(actor)
        precargar_solicitado = (
            (request.GET.get("precargar_bancarios") or "").strip() == "1"
        )
        aplicar_precarga = bool(
            modalidad_inicial == TipoFlujoGasto.REINTEGRO
            and precargar_solicitado
            and datos_bancarios_personales is not None
        )
        form = SolicitudGastoForm(initial={"tipo_flujo": modalidad_inicial})
        datos_form = DatosTransferenciaForm(
            initial=dict(datos_bancarios_personales) if aplicar_precarga else None
        )
        respaldo_form = RespaldoSolicitudForm(
            tipo_flujo=modalidad_inicial,
            puede_adjuntar=puede_adjuntar,
        )
        return render(
            request,
            "gastos/solicitud_form.html",
            self._contexto(
                actor,
                form,
                datos_form,
                respaldo_form,
                resumen_deuda,
                tiene_centros_activos=tiene_centros_activos,
                datos_bancarios_personales=datos_bancarios_personales,
                precarga_bancarios_aplicada=aplicar_precarga,
            ),
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        if not has_capability(actor, "gastos.presentar"):
            raise PermissionDenied("No posee capacidad para presentar gastos.")

        puede_adjuntar = _puede_adjuntar_respaldo(actor)
        if request.FILES and not puede_adjuntar:
            raise PermissionDenied("No posee permiso para adjuntar el respaldo.")

        permiso = permiso_para_actor(actor, Circuito.GASTO)
        resumen_deuda = verificar_deuda_documental_solicitante(
            actor, permiso=permiso, registrar=True,
        )
        tiene_centros_activos = CentroCosto.objects.filter(activo=True).exists()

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

        tipo_flujo_raw = (
            (request.POST.get("tipo_flujo") or "").strip() or TipoFlujoGasto.COMPRA_DIRECTA
        )
        es_reintegro = tipo_flujo_raw == TipoFlujoGasto.REINTEGRO
        proveedor_raw = (request.POST.get("proveedor_frecuente") or "").strip()
        proveedor_prohibido_reintegro = bool(es_reintegro and proveedor_raw)
        conflicto_proveedor_manual = bool(
            not es_reintegro and proveedor_raw and tiene_datos_bancarios
        )
        if es_reintegro:
            datos_post = request.POST.copy()
            if tiene_datos_bancarios:
                if cc_transfer_raw and (cc is None or cc_transfer_raw != str(cc.pk)):
                    datos_post["centro_costo"] = cc_transfer_raw
                elif cc is not None:
                    datos_post["centro_costo"] = cc.nombre
                else:
                    datos_post["centro_costo"] = ""
            else:
                datos_post["centro_costo"] = ""
            datos_form = DatosTransferenciaForm(
                datos_post,
                centro_costo_default=(
                    centro_costo_nombre or CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR
                ),
                obligatorio=True,
            )
        elif tiene_datos_bancarios and not conflicto_proveedor_manual:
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

        respaldo_form = RespaldoSolicitudForm(
            request.POST,
            request.FILES,
            tipo_flujo=tipo_flujo_raw,
            puede_adjuntar=puede_adjuntar,
        )
        # La limpieza previa evita que full_clean descarte el error de cantidad.
        respaldo_valido = respaldo_form.is_valid()
        error_carga = (
            "Adjuntá un solo archivo de respaldo."
            if _carga_respaldo_multiple(request, form.campos_adicionales)
            else ""
        )
        if error_carga:
            respaldo_form.add_error("respaldo_archivo", error_carga)
            respaldo_valido = False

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
                self._contexto(
                    actor,
                    form,
                    datos_form,
                    respaldo_form,
                    resumen_deuda,
                    tiene_centros_activos=tiene_centros_activos,
                ),
                status=400,
            )

        if tipo_flujo_raw == TipoFlujoGasto.REINTEGRO and not puede_adjuntar:
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(
                    actor,
                    form,
                    datos_form,
                    respaldo_form,
                    resumen_deuda,
                    tiene_centros_activos=tiene_centros_activos,
                ),
                status=403,
            )

        form_valido = form.is_valid()
        if not tiene_centros_activos:
            if "centro_costo" in form.errors:
                form.errors["centro_costo"] = form.error_class(
                    [
                        "No hay centros de costo activos configurados. Solicitá a Cooperadora "
                        "la configuración de un centro de costo antes de presentar."
                    ]
                )
            else:
                form.add_error(
                    "centro_costo",
                    "No hay centros de costo activos configurados. Solicitá a Cooperadora "
                    "la configuración de un centro de costo antes de presentar.",
                )
            form_valido = False

        if proveedor_prohibido_reintegro:
            form.add_error(
                "proveedor_frecuente",
                MENSAJE_PROVEEDOR_FRECUENTE_SOLO_COMPRA_DIRECTA,
            )
        if conflicto_proveedor_manual:
            form.add_error(
                "proveedor_frecuente",
                "Elegí un proveedor frecuente o cargá los datos bancarios manualmente, "
                "no ambas opciones a la vez.",
            )
            datos_valido = False
        else:
            datos_valido = datos_form.is_valid()
        archivo = None
        if respaldo_valido:
            archivo_subido = respaldo_form.cleaned_data.get("respaldo_archivo")
            if archivo_subido:
                try:
                    archivo = validar_archivo(archivo_subido)
                except ArchivoInvalido as exc:
                    respaldo_form.add_error("respaldo_archivo", str(exc))
                    respaldo_valido = False

        if (
            error_carga
            or conflicto_proveedor_manual
            or proveedor_prohibido_reintegro
            or not (form_valido and datos_valido and respaldo_valido)
        ):
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(
                    actor,
                    form,
                    datos_form,
                    respaldo_form,
                    resumen_deuda,
                    tiene_centros_activos=tiene_centros_activos,
                ),
                status=400,
            )

        tipo_flujo_validado = form.cleaned_data.get(
            "tipo_flujo", TipoFlujoGasto.COMPRA_DIRECTA
        )
        proveedor_elegido = (
            None
            if tipo_flujo_validado == TipoFlujoGasto.REINTEGRO
            else form.cleaned_data.get("proveedor_frecuente")
        )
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
            solicitud = crear_solicitud_gasto(
                actor=actor,
                concepto=form.cleaned_data["concepto"],
                monto_estimado=form.cleaned_data["monto_estimado"],
                unidad_requirente="",
                tipo_flujo=tipo_flujo_validado,
                centro_costo=cc_validado,
                datos_transferencia=datos_transferencia_final,
                origen_proveedor_frecuente=proveedor_elegido is not None,
                respaldo_archivo=archivo,
                tipo_respaldo=respaldo_form.cleaned_data.get("tipo_respaldo_efectivo"),
                datos_formulario=solicitud_post,
                archivos_formulario=request.FILES,
            )
        except ValidationError as exc:
            if hasattr(exc, "message_dict"):
                for campo, errores in exc.message_dict.items():
                    for error in errores:
                        if campo in respaldo_form.fields:
                            respaldo_form.add_error(campo, error)
                        elif campo in form.fields:
                            form.add_error(campo, error)
                        elif campo in datos_form.fields:
                            datos_form.add_error(campo, error)
                        else:
                            form.add_error(None, error)
            else:
                form.add_error(None, " ".join(exc.messages))
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(
                    actor,
                    form,
                    datos_form,
                    respaldo_form,
                    resumen_deuda,
                    tiene_centros_activos=CentroCosto.objects.filter(activo=True).exists(),
                ),
                status=400,
            )
        except DeudaDocumentalBloqueoError as exc:
            form.add_error(None, str(exc))
            # Si había adjuntos, la operación exterior pudo revertir la observación.
            resumen_deuda = verificar_deuda_documental_solicitante(actor, registrar=True)
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(
                    actor,
                    form,
                    datos_form,
                    respaldo_form,
                    resumen_deuda,
                    tiene_centros_activos=tiene_centros_activos,
                ),
                status=400,
            )
        except DatosTransferenciaInvalidInputError as exc:
            datos_form.add_error(None, str(exc))
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(
                    actor,
                    form,
                    datos_form,
                    respaldo_form,
                    resumen_deuda,
                    tiene_centros_activos=tiene_centros_activos,
                ),
                status=400,
            )
        except ArchivoInvalido as exc:
            if archivo is None:
                raise
            respaldo_form.add_error("respaldo_archivo", str(exc))
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(
                    actor,
                    form,
                    datos_form,
                    respaldo_form,
                    resumen_deuda,
                    tiene_centros_activos=tiene_centros_activos,
                ),
                status=400,
            )
        except OSError:
            if archivo is None and not request.FILES:
                raise
            respaldo_form.add_error(
                "respaldo_archivo",
                "No se pudo guardar el archivo; la solicitud no quedó presentada. "
                "Volvé a elegir el respaldo.",
            )
            return render(
                request,
                "gastos/solicitud_form.html",
                self._contexto(
                    actor,
                    form,
                    datos_form,
                    respaldo_form,
                    resumen_deuda,
                    tiene_centros_activos=tiene_centros_activos,
                ),
                status=503,
            )

        nivel_msg, texto_msg = mensaje_confirmacion_presentacion(
            tipo_flujo=solicitud.tipo_flujo,
            tiene_respaldo=archivo is not None,
            tiene_datos_transferencia=datos_transferencia_final is not None,
        )
        getattr(messages, nivel_msg)(request, texto_msg)
        return redirect(reverse("gastos:detalle", kwargs={"pk": solicitud.pk}))


# Límite superior de un pk BigAutoField de PostgreSQL.
