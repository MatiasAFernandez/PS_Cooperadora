"""Vistas para el circuito de gastos."""

import re
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce, Concat, Lower, NullIf, Replace, Trim
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
    QueryDict,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.decorators.cache import never_cache

from comunes.actores import presentar_historial, resolver_actores_visibles
from comunes.models import Circuito
from documentos.acceso import adjuntos_gastos_visibles
from documentos.models import Documento
from documentos.operaciones import operacion_documental
from documentos.policy import ArchivoInvalido, validar_archivo
from documentos.services import (
    TIPOS_POR_CIRCUITO,
    AlmacenamientoNoDisponible,
    DocumentoNoVisible,
    incorporar,
)
from gastos.auth import has_capability, resolve_actor
from gastos.catalogos_oficiales import palabras_clave_centro_costo
from gastos.contracts import (
    DocumentVerificationError,
    OpcionDocumental,
    tipos_documento_admitidos_para_flujo,
)
from gastos.datos_transferencia import (
    CAMPOS_BANCARIOS_TRANSFERENCIA,
    CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR,
    DatosTransferenciaBloqueadaError,
    DatosTransferenciaInvalidInputError,
    DatosTransferenciaNotFoundError,
    DatosTransferenciaPermissionDeniedError,
    centro_costo_transferencia_por_defecto,
    consultar_revisiones_datos_transferencia,
    datos_de_revision,
    puede_editar_datos_transferencia,
    puede_ver_bancarios_revision,
    registrar_revision_datos_transferencia,
)
from gastos.document_provider import cargar_proveedor_documental
from gastos.envio_proveedor import (
    EnvioComprobanteProveedorForm,
    correo_proveedor_sugerido,
)
from gastos.excepciones_deuda import puede_gestionar_excepciones_deuda
from gastos.forms import (
    CentroCostoEdicionForm,
    CentroCostoForm,
    CerrarSolicitudGastoForm,
    ConstanciaATPForm,
    CorregirSolicitudGastoForm,
    DatosTransferenciaForm,
    DecisionGastoForm,
    DocumentoGastoForm,
    FiltroEstadoGastoForm,
    PagoExternoForm,
    ParametrosATPForm,
    RectificacionPagoForm,
    RespaldoSolicitudForm,
    ReversionDecisionGastoForm,
    SolicitudGastoForm,
    parse_pk_positivo_ascii,
)
from gastos.models import (
    CentroCosto,
    CierreGasto,
    DecisionGasto,
    EnvioComprobanteProveedor,
    EstadoSolicitud,
    EventoPagoExterno,
    PagoExterno,
    ProveedorFrecuente,
    RevisionDatosTransferencia,
    SolicitudGasto,
    TipoFlujoGasto,
    formatear_importe_es_ar,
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
    derivar_categoria_respaldo,
    incorporar_constancia_atp_posterior,
    rectificar_pago_externo,
    registrar_pago_externo,
)
from gastos.proveedores_frecuentes import (
    ProveedorFrecuenteForm,
    datos_transferencia_desde_proveedor,
)
from gastos.proyeccion_documental import (
    TIPOS_RESPALDO_COMERCIAL,
    obtener_versiones_reemplazables_titular,
    proyectar_documentos,
    proyectar_respaldos_titular,
)
from gastos.queries import visible_expenses
from gastos.rendicion_mensual import puede_descargar_rendicion_mensual
from gastos.reportes_historicos import resumen_historicos_activos
from gastos.reports import (
    obtener_pendientes_actuales_gastos,
    obtener_reporte_cuatrimestral_gastos,
)
from gastos.services import (
    ConcurrencyConflictError,
    DeudaDocumentalBloqueoError,
    ExpenseNotFoundError,
    ExpensePermissionDeniedError,
    InvalidCierreInputError,
    InvalidDecisionInputError,
    InvalidSubsanacionInputError,
    InvalidTransitionError,
    actualizar_base_imponible_atp,
    can_decide_expense,
    cerrar_solicitud_gasto,
    corregir_solicitud_gasto,
    crear_solicitud_gasto,
    decide_expense,
    evaluar_requisitos_cierre,
    obtener_base_imponible_atp,
    obtener_deuda_documental_por_titular,
    puede_cerrar_solicitud,
    puede_corregir_solicitud,
    verificar_deuda_documental_solicitante,
)
from identidad.bloqueos_presentacion import permiso_para_actor


def _enforce_actor(request: HttpRequest) -> Any:
    """Verifica la presencia de un actor activo.

    Si no hay actor:
    - Con un adaptador habilitado: redirige al acceso configurado.
    - Sin adaptadores habilitados: deniega con 403 Forbidden sin ofrecer login.
    """
    actor = resolve_actor(request)
    if actor is not None:
        return actor

    demo_enabled = getattr(settings, "DEMO_IDENTITY_ENABLED", False)
    if demo_enabled or getattr(settings, "LOCAL_IDENTITY_ENABLED", False):
        return redirect_to_login(request.get_full_path())

    raise PermissionDenied("El acceso a trámites no está habilitado.")


def _pago_externo_registrado(solicitud: Any) -> bool:
    """Indica si el gasto visible ya posee un pago externo persistido."""
    return PagoExterno.objects.filter(solicitud_id=solicitud.pk).exists()


def _servicio_pago_no_disponible() -> HttpResponse:
    """Respuesta genérica fail-closed cuando falta el proveedor o su listado."""
    return HttpResponse(
        "El registro de pago no está disponible en este entorno.",
        status=503,
        content_type="text/plain; charset=utf-8",
    )


def _listar_opciones_documentales(
    proveedor: Any, actor: Any, solicitud: Any
) -> list[OpcionDocumental] | None:
    """Consulta y valida el listado seguro del proveedor para el gasto visible."""
    tipos_admitidos = tipos_documento_admitidos_para_flujo(
        getattr(solicitud, "tipo_flujo", None)
    )
    try:
        opciones = list(
            proveedor.listar_opciones_para_pago(
                actor=actor,
                gasto=solicitud,
                tipos_admitidos=tipos_admitidos,
            )
        )
    except Exception:
        # Un listado que falla no habilita ningún registro: fail-closed (503).
        return None

    referencias: set[str] = set()
    for opcion in opciones:
        referencia = getattr(opcion, "referencia_documental", None)
        tipo = getattr(opcion, "tipo_documento", None)
        etiqueta = getattr(opcion, "etiqueta", None)
        if not isinstance(referencia, str) or not referencia.strip():
            return None
        if "\x00" in referencia or len(referencia) > 255 or referencia in referencias:
            return None
        if tipo not in tipos_admitidos:
            return None
        if not isinstance(etiqueta, str) or not etiqueta.strip():
            return None
        referencias.add(referencia)

    return opciones


def _cargar_opciones_documentales(
    actor: Any, solicitud: Any
) -> tuple[Any, list[OpcionDocumental]] | None:
    """Carga el proveedor de servidor y su listado seguro de opciones.

    Devuelve `None` (fail-closed) si el proveedor no está configurado, no cumple
    el puerto, lanza un error o entrega opciones que no respetan el contrato.
    El proveedor proviene exclusivamente de la configuración de servidor,
    nunca del POST.
    """
    proveedor = cargar_proveedor_documental()
    if proveedor is None:
        return None

    opciones = _listar_opciones_documentales(proveedor, actor, solicitud)
    if opciones is None:
        return None

    return proveedor, opciones


def _combinaciones_documentales_para_aporte(
    actor: Any, solicitud: Any = None
) -> dict[str, tuple[str, ...]]:
    """Limita las opciones visibles a respaldos comerciales ya admitidos."""
    combinaciones = TIPOS_POR_CIRCUITO[Circuito.GASTO]
    personal = has_capability(actor, "gastos.consultar_todas")
    es_solicitante_propio = (
        solicitud is not None
        and actor is not None
        and getattr(solicitud, "solicitante_id", None) is not None
        and solicitud.solicitante_id == actor.subject_id
    )
    resultado: dict[str, tuple[str, ...]] = {}
    for tipo, procedencias in combinaciones.items():
        if tipo not in TIPOS_RESPALDO_COMERCIAL:
            continue
        if (
            tipo == Documento.Tipo.PRESUPUESTO_PROFORMA
            and (
                getattr(solicitud, "tipo_flujo", None) == TipoFlujoGasto.REINTEGRO
                or (personal and not es_solicitante_propio)
            )
        ):
            continue
        permitidas = tuple(
            procedencia
            for procedencia in sorted(procedencias)
            if (
                procedencia != Documento.Procedencia.SOLICITANTE
                if personal
                else procedencia == Documento.Procedencia.SOLICITANTE
            )
        )
        if permitidas:
            resultado[tipo] = permitidas
    return resultado


_PROYECCION_NO_PROVISTA = object()


def _formulario_aporte_documental(
    actor: Any,
    solicitud: Any,
    *,
    data: Any = None,
    files: Any = None,
    preseleccionar_reemplaza_id: Any = None,
    proyeccion: Any = _PROYECCION_NO_PROVISTA,
) -> tuple[DocumentoGastoForm, tuple[Any, ...]]:
    """Arma opciones de reemplazo sólo desde la proyección documental autorizada."""
    combinaciones = _combinaciones_documentales_para_aporte(actor, solicitud)
    if has_capability(actor, "gastos.consultar_todas"):
        if proyeccion is _PROYECCION_NO_PROVISTA:
            proyeccion = proyectar_documentos(actor, solicitud)
        versiones_reemplazables = (
            tuple(
                version
                for version in proyeccion.versiones
                if version.vigente and version.tipo in combinaciones
            )
            if proyeccion is not None
            else ()
        )
    elif actor is not None and getattr(actor, "subject_id", None) == solicitud.solicitante_id:
        versiones_reemplazables = obtener_versiones_reemplazables_titular(
            actor, solicitud, combinaciones
        )
    else:
        versiones_reemplazables = ()

    initial = {}
    if preseleccionar_reemplaza_id is not None and data is None:
        version_preseleccionada = next(
            (
                v
                for v in versiones_reemplazables
                if str(v.documento_id) == str(preseleccionar_reemplaza_id)
            ),
            None,
        )
        if version_preseleccionada is not None:
            initial["reemplaza_id"] = str(version_preseleccionada.documento_id)
            initial["tipo"] = version_preseleccionada.tipo

    form = DocumentoGastoForm(
        data=data,
        files=files,
        initial=initial or None,
        combinaciones_documentales=combinaciones,
        versiones_reemplazables=versiones_reemplazables,
    )
    return form, versiones_reemplazables


def _bandeja_param(request: HttpRequest) -> str:
    """Lee el parámetro de retorno de bandeja desde POST o GET."""
    return (request.POST.get("bandeja") or request.GET.get("bandeja") or "").strip()


def _url_detalle_gasto(
    pk: int,
    *,
    bandeja: str = "",
    abrir: str = "",
    reemplaza: str = "",
    fragment: str = "",
) -> str:
    """Arma la URL del detalle preservando parámetros de apertura/retorno y ancla."""
    url = reverse("gastos:detalle", kwargs={"pk": pk})
    params: dict[str, str] = {}
    if abrir:
        params["abrir"] = abrir
    if reemplaza:
        params["reemplaza"] = reemplaza
    if bandeja:
        params["bandeja"] = bandeja
    if params:
        url = f"{url}?{urlencode(params)}"
    if fragment:
        url = f"{url}#{fragment}"
    return url


def _puede_adjuntar_respaldo(actor: Any) -> bool:
    """Adjuntar exige aporte documental y visibilidad propia o global."""
    return has_capability(actor, "documentos.incorporar") and (
        has_capability(actor, "gastos.consultar_propias")
        or has_capability(actor, "gastos.consultar_todas")
    )


def _carga_respaldo_multiple(request: HttpRequest, adicionales=()) -> bool:
    """El alta acepta a lo sumo un archivo en el campo acordado."""
    if not request.FILES:
        return False
    return (
        not set(request.FILES).issubset({"respaldo_archivo", *adicionales})
        or any(len(request.FILES.getlist(k)) != 1 for k in request.FILES)
    )


def _marcar_campos_invalidos(*formularios: Any) -> None:
    """Agrega aria-invalid y aria-describedby a campos visibles con errores."""
    for formulario in formularios:
        if formulario is None or not getattr(formulario, "errors", None):
            continue
        for nombre in formulario.errors:
            if nombre in formulario.fields:
                campo = formulario.fields[nombre]
                campo.widget.attrs["aria-invalid"] = "true"
                id_campo = formulario[nombre].id_for_label
                if id_campo:
                    actual = campo.widget.attrs.get("aria-describedby", "")
                    id_err = f"{id_campo}_error"
                    if id_err not in actual.split():
                        campo.widget.attrs["aria-describedby"] = f"{actual} {id_err}".strip()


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
_MAX_ID_SOLICITUD_GASTO = 9_223_372_036_854_775_807


def _numero_de_solicitud_buscado(texto: str) -> int | None:
    """Extrae un número de solicitud sólo si es seguro para el pk BigAutoField."""
    digitos = texto[1:] if texto.startswith("#") else texto
    if len(digitos) > 19 or not (digitos.isascii() and digitos.isdigit()):
        return None
    numero = int(digitos)
    if not numero or numero > _MAX_ID_SOLICITUD_GASTO:
        return None
    return numero


def _digitos_identificacion_buscados(texto: str) -> str | None:
    """Normaliza una consulta tipo CUIT/CUIL quitando guiones, puntos y espacios."""
    limpio = re.sub(r"[\s.\-/]", "", texto)
    if len(limpio) >= 3 and limpio.isascii() and limpio.isdigit():
        return limpio
    return None


def _construir_query_bandeja(
    parametros: QueryDict,
    *,
    incluir_atencion: bool = False,
    estados_compatibles: set[str] | None = None,
    pendientes_compatibles: set[str] | None = None,
    campos_excluidos: set[str] | None = None,
) -> QueryDict:
    """Arma parámetros de la bandeja sin paginación, vacíos ni criterios incompatibles."""
    excluidos = campos_excluidos or set()
    limpios = QueryDict(mutable=True)
    if incluir_atencion:
        limpios["atencion"] = "1"
    for campo in ("q", "estado", "pendiente", "periodo", "dia", "mes", "anio"):
        if campo in excluidos:
            continue
        valor = parametros.get(campo, "")
        if not valor or (campo == "q" and not valor.strip()):
            continue
        if (
            campo == "estado"
            and estados_compatibles is not None
            and valor not in estados_compatibles
        ):
            continue
        if (
            campo == "pendiente"
            and pendientes_compatibles is not None
            and valor not in pendientes_compatibles
        ):
            continue
        limpios[campo] = valor
    periodo = limpios.get("periodo", "")
    activos_fecha = {"dia": {"dia"}, "mes": {"mes", "anio"}, "anio": {"anio"}}.get(
        periodo, set()
    )
    for campo_fecha in {"dia", "mes", "anio"} - activos_fecha:
        limpios.pop(campo_fecha, None)
    return limpios


class SolicitudGastoListView(View):
    """Listado de solicitudes de gasto visibles para el actor (panel compacto Master-Detail)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        puede_decidir = has_capability(actor, "gastos.decidir")
        puede_registrar_pago = has_capability(actor, "gastos.registrar_pago")
        puede_pagar = puede_registrar_pago and all(
            has_capability(actor, capacidad)
            for capacidad in (
                "gastos.consultar_todas",
                "documentos.ver_metadatos",
                "documentos.incorporar",
            )
        )
        es_operador = puede_decidir or puede_registrar_pago
        puede_presentar = has_capability(actor, "gastos.presentar")
        puede_incorporar = has_capability(actor, "documentos.incorporar")
        ofrece_atencion = puede_decidir or puede_pagar or puede_presentar

        resumen_deuda = verificar_deuda_documental_solicitante(actor) if puede_presentar else None
        deuda_por_solicitud = (
            {item.solicitud_id: item for item in resumen_deuda.solicitudes_pendientes}
            if resumen_deuda else {}
        )

        en_revision = Q(estado__in=(EstadoSolicitud.PRESENTADA, EstadoSolicitud.POSTERGADA))
        sin_pago = Q(estado=EstadoSolicitud.ACEPTADA, pago_externo__isnull=True)
        sin_atp = Q(
            estado=EstadoSolicitud.ACEPTADA,
            pago_externo__monto_retencion_atp__gt=0,
            pago_externo__constancia_atp__isnull=True,
        )
        condiciones_pendiente: dict[str, Q] = {}
        atencion = Q(pk__in=[])
        if puede_decidir:
            decision = en_revision & ~Q(solicitante_id=actor.subject_id)
            condiciones_pendiente["decision"] = decision
            atencion |= decision
        if puede_pagar:
            condiciones_pendiente["pago"] = sin_pago
            condiciones_pendiente["atp"] = sin_atp
            atencion |= sin_pago | sin_atp
        if puede_presentar:
            deuda_q = Q(pk__in=deuda_por_solicitud)
            subsanacion_q = Q(
                estado=EstadoSolicitud.OBSERVADA,
                solicitante_id=actor.subject_id,
                cierre__isnull=True,
            )
            condiciones_pendiente["deuda"] = deuda_q
            condiciones_pendiente["subsanacion"] = subsanacion_q
            atencion |= deuda_q | subsanacion_q

        cualquier_pendiente = Q(pk__in=[])
        for condicion in condiciones_pendiente.values():
            cualquier_pendiente |= condicion
        if condiciones_pendiente:
            condiciones_pendiente["cualquiera"] = cualquier_pendiente

        base_solicitudes = visible_expenses(actor)
        total_atencion = (
            base_solicitudes.filter(atencion).count() if ofrece_atencion else 0
        )

        motivo = DecisionGasto.objects.filter(
            solicitud_id=OuterRef("pk"), estado_resultante=OuterRef("estado")
        ).order_by("-fecha", "-pk").values("motivo")[:1]
        ultima_transferencia = RevisionDatosTransferencia.objects.filter(
            solicitud_id=OuterRef("pk")
        ).order_by("-numero_revision", "-pk")
        solicitudes = base_solicitudes.select_related(
            "centro_costo", "pago_externo", "cierre", "solicitante"
        ).annotate(
            motivo_bandeja=Subquery(motivo),
            proveedor_titular_vigente=Subquery(ultima_transferencia.values("titular_nombre")[:1]),
            proveedor_cuit_vigente=Subquery(ultima_transferencia.values("identificacion")[:1]),
        )
        solo_atencion = request.GET.get("atencion") == "1"
        if solo_atencion:
            solicitudes = solicitudes.filter(atencion)
        opciones_pendiente = [
            (clave, etiqueta)
            for clave, etiqueta in (
                ("decision", "Pendiente de decisión"),
                ("subsanacion", "Observada para corregir"),
                ("pago", "Sin pago registrado"),
                ("atp", "Constancia ATP pendiente"),
                ("deuda", "Factura pendiente"),
            )
            if clave in condiciones_pendiente
        ]
        filtro_form = FiltroEstadoGastoForm(
            request.GET,
            pendientes=opciones_pendiente,
            incluir_proveedor=puede_registrar_pago or puede_presentar,
        )
        if filtro_form.is_valid():
            solicitudes = filtro_form.filtrar_fecha(solicitudes, "fecha_creacion")
            estado = filtro_form.cleaned_data["estado"]
            if estado == "pagada":
                solicitudes = solicitudes.filter(
                    estado=EstadoSolicitud.ACEPTADA, pago_externo__isnull=False
                )
            elif estado:
                solicitudes = solicitudes.filter(estado=estado)
            texto = filtro_form.cleaned_data["q"]
            if texto:
                nombre_completo = Trim(
                    Concat("solicitante__first_name", Value(" "), "solicitante__last_name")
                )
                solicitudes = solicitudes.alias(
                    nombre_solicitante=Coalesce(
                        NullIf(nombre_completo, Value("")), "solicitante__username"
                    )
                )
                criterio = Q(concepto__icontains=texto) | Q(nombre_solicitante__icontains=texto)
                numero = _numero_de_solicitud_buscado(texto)
                if numero is not None:
                    criterio |= Q(pk=numero)

                correo = Q(solicitante__email__icontains=texto)
                if not puede_registrar_pago:
                    # Mismo alcance que el correo del solicitante en el detalle.
                    correo_visible = Q(solicitante_id=actor.subject_id)
                    if puede_decidir:
                        correo_visible |= condiciones_pendiente["decision"]
                    correo &= correo_visible

                # SPEC-013: buscar por proveedor/CUIT solo sobre revisiones visibles
                # (titular propio o gastos.registrar_pago), nunca por CBU ni correo bancario.
                criterio_proveedor = Q(proveedor_titular_vigente__icontains=texto) | Q(
                    proveedor_cuit_vigente__icontains=texto
                )
                digitos_cuit = _digitos_identificacion_buscados(texto)
                if digitos_cuit:
                    solicitudes = solicitudes.alias(
                        proveedor_cuit_limpio=Replace(
                            Replace(
                                Replace(
                                    Coalesce(
                                        Subquery(ultima_transferencia.values("identificacion")[:1]),
                                        Value(""),
                                    ),
                                    Value("-"),
                                    Value(""),
                                ),
                                Value("."),
                                Value(""),
                            ),
                            Value(" "),
                            Value(""),
                        )
                    )
                    criterio_proveedor |= Q(proveedor_cuit_limpio__icontains=digitos_cuit)
                if not puede_registrar_pago:
                    criterio_proveedor &= Q(solicitante_id=actor.subject_id)

                solicitudes = solicitudes.filter(criterio | correo | criterio_proveedor)
            pendiente = filtro_form.cleaned_data["pendiente"]
            if pendiente:
                solicitudes = solicitudes.filter(condiciones_pendiente[pendiente])
        else:
            solicitudes = solicitudes.none()

        paginator = Paginator(solicitudes, 25)
        page_number = request.GET.get("page") or request.GET.get("pagina")
        page_obj = paginator.get_page(page_number)

        for s in page_obj:
            puede_ver_proveedor_fila = (
                puede_registrar_pago or s.solicitante_id == actor.subject_id
            )
            s.proveedor_visible_bandeja = (
                s.proveedor_titular_vigente
                if puede_ver_proveedor_fila and s.proveedor_titular_vigente
                else ""
            )
            s.proveedor_cuit_visible_bandeja = (
                s.proveedor_cuit_vigente
                if puede_ver_proveedor_fila and s.proveedor_cuit_vigente
                else ""
            )
            s.accion_bandeja = "Ver detalle"
            s.ancla_bandeja = ""
            s.pendiente_bandeja = ""
            s.cerrada_bandeja = getattr(s, "cierre", None) is not None
            s.pagada_bandeja = (
                s.estado == EstadoSolicitud.ACEPTADA
                and getattr(s, "pago_externo", None) is not None
            )
            if s.cerrada_bandeja:
                continue
            s.deuda_documental_bandeja = deuda_por_solicitud.get(s.pk)
            if s.deuda_documental_bandeja:
                s.pendiente_bandeja = "Factura pendiente"
                if puede_incorporar:
                    s.accion_bandeja = "Adjuntar factura"
                    s.ancla_bandeja = "#cargar-respaldo"
                else:
                    s.ancla_bandeja = "#seguimiento-factura"
            elif s.estado == EstadoSolicitud.OBSERVADA and s.solicitante_id == actor.subject_id:
                s.pendiente_bandeja = "Observada para corregir"
                s.accion_bandeja = "Corregir solicitud" if puede_presentar else "Ver detalle"
                s.ancla_bandeja = "#observacion-solicitud"
            elif puede_decidir and s.solicitante_id != actor.subject_id and s.estado in (
                EstadoSolicitud.PRESENTADA, EstadoSolicitud.POSTERGADA,
            ):
                s.pendiente_bandeja = "Pendiente de decisión"
                s.accion_bandeja = "Revisar solicitud"
                s.ancla_bandeja = "#decision-solicitud"
            elif puede_pagar and s.estado == EstadoSolicitud.ACEPTADA:
                pago = getattr(s, "pago_externo", None)
                if pago is None:
                    s.pendiente_bandeja = "Sin pago registrado"
                    s.accion_bandeja = "Revisar pago"
                    s.ancla_bandeja = "#pago-externo"
                elif pago.constancia_atp_pendiente:
                    s.pendiente_bandeja = "Constancia ATP pendiente"
                    s.accion_bandeja = "Ver pago"
                    s.ancla_bandeja = "#pago-externo"

        parametros = request.GET.copy()
        parametros.pop("page", None)
        parametros.pop("pagina", None)

        campos_con_error = set(filtro_form.errors.keys())
        if campos_con_error & {"periodo", "dia", "mes", "anio"}:
            campos_con_error |= {"periodo", "dia", "mes", "anio"}

        estados_compatibles_atencion: set[str] = set()
        pendientes_compatibles_atencion: set[str] = set()
        if puede_decidir:
            estados_compatibles_atencion.update(
                {EstadoSolicitud.PRESENTADA, EstadoSolicitud.POSTERGADA}
            )
            pendientes_compatibles_atencion.add("decision")
        if puede_pagar:
            estados_compatibles_atencion.update({EstadoSolicitud.ACEPTADA, "pagada"})
            pendientes_compatibles_atencion.update({"pago", "atp"})
        if puede_presentar:
            estados_compatibles_atencion.update(
                {EstadoSolicitud.OBSERVADA, EstadoSolicitud.ACEPTADA, "pagada"}
            )
            pendientes_compatibles_atencion.update({"subsanacion", "deuda"})
        if pendientes_compatibles_atencion and "cualquiera" in condiciones_pendiente:
            pendientes_compatibles_atencion.add("cualquiera")

        base_url = reverse("gastos:lista")
        query_criterios = _construir_query_bandeja(parametros)
        tiene_filtros_activos = bool(query_criterios) or bool(filtro_form.errors)
        limpiar_filtros_url = f"{base_url}?atencion=1" if solo_atencion else base_url

        query_tab_todas = _construir_query_bandeja(
            parametros, campos_excluidos=campos_con_error
        )
        query_tab_atencion = _construir_query_bandeja(
            parametros,
            incluir_atencion=True,
            estados_compatibles=estados_compatibles_atencion,
            pendientes_compatibles=pendientes_compatibles_atencion,
            campos_excluidos=campos_con_error,
        )
        url_tab_todas = (
            f"{base_url}?{query_tab_todas.urlencode()}" if query_tab_todas else base_url
        )
        url_tab_atencion = f"{base_url}?{query_tab_atencion.urlencode()}"

        return render(
            request,
            "gastos/solicitud_list.html",
            {
                "solicitudes": page_obj,
                "page_obj": page_obj,
                "is_paginated": page_obj.has_other_pages(),
                "filtros_query": parametros.urlencode(),
                "actor": actor,
                "filtro_form": filtro_form,
                "resumen_deuda": resumen_deuda,
                "es_operador": es_operador,
                "puede_presentar": puede_presentar,
                "solo_atencion": solo_atencion,
                "ofrece_atencion": ofrece_atencion,
                "total_atencion": total_atencion,
                "tiene_filtros_activos": tiene_filtros_activos,
                "limpiar_filtros_url": limpiar_filtros_url,
                "url_tab_todas": url_tab_todas,
                "url_tab_atencion": url_tab_atencion,
                "consulta_bandeja": request.GET.urlencode(),
            },
        )


class DeudaDocumentalGastosView(View):
    """Rendiciones pendientes de compras directas para la consulta global."""

    def get(self, request: HttpRequest) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        if not has_capability(actor, "gastos.consultar_todas"):
            raise PermissionDenied("No tenés permiso para consultar rendiciones por titular.")

        titulares = obtener_deuda_documental_por_titular()
        return render(
            request,
            "gastos/deuda_documental.html",
            {
                "actor": actor,
                "titulares": titulares,
                "puede_gestionar_excepciones": puede_gestionar_excepciones_deuda(actor),
                "total_pendientes": sum(len(titular.tramites) for titular in titulares),
                "total_vencidas": sum(titular.total_vencidas for titular in titulares),
            },
        )


class ReporteCuatrimestralGastosView(View):
    """Vista de agregación directiva de montos solicitados y erogados (GAST-R08)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        if not has_capability(actor, "gastos.consultar_todas"):
            raise PermissionDenied(
                "No posee capacidad para consultar el reporte directivo de gastos."
            )

        anio_param = request.GET.get("anio") or request.GET.get("year")
        anio = None
        if anio_param:
            try:
                anio = int(anio_param)
            except (ValueError, TypeError):
                anio = None

        corte = request.GET.get("corte") or "ANIO"
        modalidad = request.GET.get("modalidad") or ""
        centros_costo_opciones = list(CentroCosto.objects.order_by(Lower("nombre"), "pk"))
        for centro in centros_costo_opciones:
            centro.palabras_clave_busqueda = palabras_clave_centro_costo(centro.codigo)
        centro_param = request.GET.get("centro_costo", "").strip()
        centro_costo_id = next(
            (centro.pk for centro in centros_costo_opciones if str(centro.pk) == centro_param),
            None,
        )
        mostrar_sin_actividad = request.GET.get("sin_actividad") == "1"
        reporte = obtener_reporte_cuatrimestral_gastos(
            anio,
            corte=corte,
            modalidad=modalidad,
            centro_costo_id=centro_costo_id,
        )
        centros_costo_top = sorted(
            (centro for centro in reporte.centros_costo if centro.monto_erogado_bruto > 0),
            key=lambda centro: (
                -centro.monto_erogado_bruto,
                centro.nombre.casefold(),
                centro.centro_costo_id or 0,
            ),
        )[:6]
        centros_costo_tabla = [
            centro
            for centro in reporte.centros_costo
            if centro.cantidad_solicitudes
            or centro.cantidad_pagos
            or (centro.centro_costo_id is not None and (mostrar_sin_actividad or centro_costo_id))
        ]

        max_bruto_cuatrimestre = max(
            (c.monto_erogado_bruto for c in reporte.cuatrimestres),
            default=Decimal("0.00"),
        )
        mitad_bruto_cuatrimestre = (max_bruto_cuatrimestre / Decimal("2")).quantize(
            Decimal("0.01")
        )

        anios_selector = tuple(
            sorted(set(reporte.anios_disponibles) | {reporte.anio}, reverse=True)
        )
        if reporte.corte == "MES_ANT":
            hoy_local = timezone.localdate()
            anio_periodo = (hoy_local.replace(day=1) - timezone.timedelta(days=1)).year
        else:
            anio_periodo = reporte.anio

        return render(
            request,
            "gastos/reporte_cuatrimestral.html",
            {
                "actor": actor,
                "reporte": reporte,
                "anio_seleccionado": reporte.anio,
                "anios_selector": anios_selector,
                "anio_periodo": anio_periodo,
                "corte": reporte.corte,
                "modalidad": reporte.modalidad,
                "centro_costo_seleccionado": str(centro_costo_id) if centro_costo_id else "",
                "centros_costo_opciones": centros_costo_opciones,
                "centros_costo_top": centros_costo_top,
                "centros_costo_tabla": centros_costo_tabla,
                "mostrar_sin_actividad": mostrar_sin_actividad,
                "periodo_label": reporte.periodo_label,
                "pendientes_actuales": obtener_pendientes_actuales_gastos(),
                "historicos_resumen": resumen_historicos_activos(),
                "puede_descargar_rendicion": puede_descargar_rendicion_mensual(actor),
                "max_bruto_cuatrimestre": max_bruto_cuatrimestre,
                "mitad_bruto_cuatrimestre": mitad_bruto_cuatrimestre,
            },
        )


def _solicitud_detail_context(
    actor: Any,
    solicitud: Any,
    detalle_aporte_form: DocumentoGastoForm | None = None,
    detalle_aporte_versiones: tuple[Any, ...] | None = None,
    detalle_aporte_con_error: bool = False,
    preseleccionar_reemplaza_id: Any = None,
    detalle_datos_transferencia_form: DatosTransferenciaForm | None = None,
    detalle_datos_transferencia_con_error: bool = False,
    abrir_transferencia: bool = False,
    abrir_respaldo: bool = False,
    bandeja: str = "",
) -> dict[str, Any]:
    """Construye el contexto compartido por el detalle y sus errores de decisión."""
    decisiones = list(solicitud.decisiones.order_by("fecha", "id"))
    if "pago_externo" in solicitud._state.fields_cache:
        pago_obj = solicitud._state.fields_cache["pago_externo"]
    else:
        pago_obj = PagoExterno.objects.filter(solicitud_id=solicitud.pk).first()
    pago_consulta = (
        consultar_pago_externo(actor=actor, solicitud_id=solicitud.pk)
        if pago_obj is not None
        else None
    )
    cronologia = [decision.como_historial() for decision in decisiones]
    if pago_consulta is not None:
        evento_pago = (
            EventoPagoExterno.objects.filter(pago_id=pago_consulta.id)
            .select_related("pago__solicitud")
            .defer("pago__referencia_documental", "pago__huella_idempotencia")
            .first()
        )
        if evento_pago is not None:
            cronologia.append(evento_pago.como_historial())
    puede_ver_revision_documental = has_capability(actor, "documentos.consultar_metadatos")
    puede_descargar_documentos = has_capability(actor, "documentos.recuperar_contenido")
    proyeccion_documental = proyectar_documentos(actor, solicitud, incluir_lectura_gastos=True)
    ids_adjuntos_lector = frozenset()
    if not puede_descargar_documentos:
        ids_adjuntos_lector = frozenset(
            adjuntos_gastos_visibles(actor)
            .filter(solicitud_gasto_id=solicitud.pk)
            .values_list("pk", flat=True)
        )
    puede_descargar_constancia_atp = bool(
        pago_consulta
        and pago_consulta.constancia_atp_id
        and (
            puede_descargar_documentos
            or pago_consulta.constancia_atp_id in ids_adjuntos_lector
        )
    )
    if proyeccion_documental is not None:
        cronologia.extend(proyeccion_documental.eventos)
    subsanaciones = solicitud.subsanaciones.select_related(
        "centro_costo_anterior", "centro_costo_nuevo"
    ).order_by("fecha", "id")
    cronologia.extend(subsanacion.como_historial() for subsanacion in subsanaciones)
    if "cierre" in solicitud._state.fields_cache:
        cierre = solicitud._state.fields_cache["cierre"]
    else:
        cierre = (
            CierreGasto.objects.filter(solicitud_id=solicitud.pk)
            .select_related(
                "actor",
                "documento_fiscal",
                "revision_fiscal",
                "documento_comprobante_pago",
                "revision_comprobante_pago",
                "documento_constancia_atp",
                "revision_constancia_atp",
            )
            .first()
        )
    tiene_cierre = cierre is not None
    if cierre is not None:
        cronologia.append(cierre.como_historial())
    cronologia.sort(
        key=lambda evento: (
            evento.fecha_hora is None,
            evento.fecha_hora,
            evento.evento_id,
        )
    )

    tiene_pago_persistido = pago_obj is not None
    acciones_decision = {
        act
        for act in ("aceptar", "observar", "postergar", "rechazar")
        if can_decide_expense(
            actor,
            solicitud,
            act,
            ya_visible=True,
            tiene_pago=tiene_pago_persistido,
            tiene_cierre=tiene_cierre,
        )
    }
    can_decide = bool(acciones_decision)
    decision_form = (
        DecisionGastoForm(initial={"version": solicitud.version}) if can_decide else None
    )
    reversion_form = (
        ReversionDecisionGastoForm(
            initial={"version": solicitud.version},
            auto_id="id_reversion_%s",
        )
        if can_decide_expense(
            actor,
            solicitud,
            "revertir",
            ya_visible=True,
            tiene_pago=tiene_pago_persistido,
            tiene_cierre=tiene_cierre,
        )
        else None
    )
    # Acción de pago: requiere ambos permisos, estado aceptado y ausencia de pago.
    # El detalle no lista opciones; el formulario de pago comprueba el respaldo
    # habilitado y explica el bloqueo y el camino según permisos.
    mostrar_estado_registro_pago = (
        pago_consulta is None
        and solicitud.estado == EstadoSolicitud.ACEPTADA
    )
    pago_permiso_registrar = (
        mostrar_estado_registro_pago
        and has_capability(actor, "gastos.registrar_pago")
    )
    pago_permiso_metadatos = (
        mostrar_estado_registro_pago
        and has_capability(actor, "documentos.ver_metadatos")
    )
    pago_permiso_incorporar = (
        mostrar_estado_registro_pago
        and has_capability(actor, "documentos.incorporar")
    )
    pago_permiso_consulta_global = (
        mostrar_estado_registro_pago
        and has_capability(actor, "gastos.consultar_todas")
    )
    puede_registrar_pago = (
        mostrar_estado_registro_pago
        and pago_permiso_registrar
        and pago_permiso_metadatos
        and pago_permiso_incorporar
        and pago_permiso_consulta_global
    )
    pago_provider_configurado = (
        cargar_proveedor_documental() is not None if puede_registrar_pago else False
    )
    pago_sin_respaldo_confirmado = False
    if puede_registrar_pago and pago_provider_configurado:
        carga = _cargar_opciones_documentales(actor, solicitud)
        if carga is not None:
            _, opciones_pago = carga
            pago_sin_respaldo_confirmado = len(opciones_pago) == 0

    respaldo_categoria = None
    if pago_consulta is not None and puede_ver_revision_documental:
        carga = _cargar_opciones_documentales(actor, solicitud)
        if carga is not None:
            _, opciones = carga
            referencia_doc = pago_obj.referencia_documental if pago_obj is not None else None
            respaldo_categoria = derivar_categoria_respaldo(referencia_doc, opciones)

    revisiones_datos_transferencia = consultar_revisiones_datos_transferencia(
        actor, solicitud.pk
    )
    datos_transferencia_actual = (
        revisiones_datos_transferencia[-1] if revisiones_datos_transferencia else None
    )
    datos_transferencia_historial = (
        tuple(reversed(revisiones_datos_transferencia[:-1]))
        if revisiones_datos_transferencia
        else ()
    )
    pago_registrado = pago_consulta is not None
    puede_editar_datos = (
        revisiones_datos_transferencia is not None
        and puede_editar_datos_transferencia(
            actor, solicitud, pago_registrado=pago_registrado
        )
    )

    factura_vigente = None
    if proyeccion_documental is not None:
        facturas_proyectadas = [
            version
            for version in reversed(proyeccion_documental.versiones)
            if version.vigente and version.tipo == Documento.Tipo.FACTURA_PROVEEDOR
        ]
        for version in facturas_proyectadas:
            if (
                version.revision_actual is not None
                and version.revision_actual.resultado == "ACEPTADO"
            ):
                factura_vigente = version
                break
        if factura_vigente is None and facturas_proyectadas:
            factura_vigente = facturas_proyectadas[0]

    def importe_ars(valor: Decimal | None) -> str:
        if valor is None:
            return "—"
        return "$ " + f"{valor:,.2f}".translate(str.maketrans(",.", ".,"))

    solicitante = solicitud.solicitante
    detalle_es_solicitante = actor.subject_id == solicitud.solicitante_id
    detalle_actor_registra_pago = has_capability(actor, "gastos.registrar_pago")
    detalle_solicitante = {
        "nombre": solicitante.get_full_name().strip() or solicitante.get_username(),
        "correo": (
            solicitante.email
            if detalle_es_solicitante
            or can_decide
            or detalle_actor_registra_pago
            else ""
        ),
    }
    detalle_respaldos_titular = (
        proyectar_respaldos_titular(actor, solicitud)
        if detalle_es_solicitante
        else None
    )
    tiene_respaldo_titular_observado_o_rechazado = any(
        respaldo.resultado in ("OBSERVADO", "RECHAZADO")
        for respaldo in (detalle_respaldos_titular or ())
    )
    tiene_respaldo_titular_para_corregir = any(
        respaldo.resultado in ("OBSERVADO", "RECHAZADO")
        and respaldo.puede_reemplazar
        for respaldo in (detalle_respaldos_titular or ())
    )
    versiones_vigentes = (
        tuple(v for v in proyeccion_documental.versiones if v.vigente)
        if proyeccion_documental is not None
        else ()
    )
    if proyeccion_documental is not None:
        sin_revision = [v for v in versiones_vigentes if v.revision_actual is None]
        con_revision = [v for v in versiones_vigentes if v.revision_actual is not None]
        sin_revision.sort(
            key=lambda v: (v.fecha_incorporacion, v.documento_id),
            reverse=True,
        )
        con_revision.sort(
            key=lambda v: (v.fecha_incorporacion, v.documento_id),
            reverse=True,
        )
        detalle_versiones_actuales = tuple(sin_revision + con_revision)
    else:
        detalle_versiones_actuales = ()
    tiene_revision_pendiente_u_observada = any(
        v.revision_actual is None
        or v.revision_actual.resultado == "OBSERVADO"
        or "observ" in v.revision_actual.resultado_mostrado.lower()
        for v in versiones_vigentes
    )
    tiene_revision_rechazada = any(
        v.revision_actual is not None
        and (
            v.revision_actual.resultado == "RECHAZADO"
            or "rechaz" in v.revision_actual.resultado_mostrado.lower()
        )
        for v in versiones_vigentes
    )
    detalle_pendientes = []
    if can_decide:
        detalle_pendientes.append(("Pendiente de decisión", "#decision-solicitud"))
    if solicitud.estado == EstadoSolicitud.OBSERVADA and detalle_es_solicitante:
        detalle_pendientes.append(("Observada para corregir", "#observacion-solicitud"))
    if solicitud.estado == EstadoSolicitud.ACEPTADA:
        if pago_consulta is None:
            detalle_pendientes.append(("Sin pago registrado", "#pago-externo"))
        if pago_sin_respaldo_confirmado:
            detalle_pendientes.append(("Falta respaldo comercial", "#respaldo-documental"))
        if (
            pago_consulta
            and pago_consulta.constancia_atp_pendiente
            and (not detalle_es_solicitante or detalle_actor_registra_pago)
        ):
            detalle_pendientes.append(("Constancia ATP pendiente", "#pago-externo"))
        if respaldo_categoria == "presupuesto" and proyeccion_documental is not None:
            if factura_vigente is None:
                detalle_pendientes.append(("Falta factura definitiva", "#seguimiento-factura"))
            elif factura_vigente.revision_actual is None:
                detalle_pendientes.append(("Factura en revisión", "#seguimiento-factura"))
    if detalle_es_solicitante and tiene_respaldo_titular_para_corregir:
        detalle_pendientes.append(
            ("Respaldo observado o rechazado para corregir", "#respaldo-documental")
        )
    elif detalle_es_solicitante and tiene_respaldo_titular_observado_o_rechazado:
        detalle_pendientes.append(
            ("Respaldo observado o rechazado", "#respaldo-documental")
        )
    elif puede_ver_revision_documental and (
        tiene_revision_pendiente_u_observada or tiene_revision_rechazada
    ):
        detalle_pendientes.append(("Revisión documental pendiente", "#respaldo-documental"))

    evidencia_documental_suficiente = (
        factura_vigente is not None
        and factura_vigente.revision_actual is not None
        and factura_vigente.revision_actual.resultado == "ACEPTADO"
    )
    detalle_al_dia = bool(
        solicitud.estado == EstadoSolicitud.ACEPTADA
        and pago_consulta is not None
        and pago_consulta.tiene_comprobante_bancario
        and not pago_consulta.es_registro_legado
        and not pago_consulta.constancia_atp_pendiente
        and proyeccion_documental is not None
        and len(versiones_vigentes) > 0
        and not tiene_revision_pendiente_u_observada
        and not tiene_revision_rechazada
        and evidencia_documental_suficiente
        and len(detalle_pendientes) == 0
    )

    if tiene_cierre:
        detalle_pendientes = []

    evaluacion_cierre = evaluar_requisitos_cierre(
        solicitud,
        pago=pago_obj,
        pago_verificado=True,
        tiene_cierre=tiene_cierre,
    )
    puede_cerrar = puede_cerrar_solicitud(
        actor,
        solicitud,
        evaluacion_cierre=evaluacion_cierre,
        ya_visible=True,
    )
    tiene_permiso_cerrar = has_capability(actor, "gastos.cerrar")
    tiene_permiso_metadatos_cierre = puede_ver_revision_documental or has_capability(
        actor, "documentos.ver_metadatos"
    )
    respaldo_cerrado = solicitud.estado == EstadoSolicitud.RECHAZADA or tiene_cierre
    puede_incorporar_documentos = not respaldo_cerrado and has_capability(
        actor, "documentos.incorporar"
    )
    mostrar_visor_documental = (
        puede_descargar_constancia_atp
        or bool(
            pago_consulta and pago_consulta.comprobante_bancario_id and puede_descargar_documentos
        )
        or (puede_descargar_documentos and puede_incorporar_documentos)
        or any(
            puede_descargar_documentos or version.documento_id in ids_adjuntos_lector
            for version in detalle_versiones_actuales
        )
    )
    if puede_incorporar_documentos:
        if detalle_aporte_form is None or detalle_aporte_versiones is None:
            form_aporte, vers_aporte = _formulario_aporte_documental(
                actor,
                solicitud,
                preseleccionar_reemplaza_id=preseleccionar_reemplaza_id,
                proyeccion=proyeccion_documental if puede_ver_revision_documental else None,
            )
            if detalle_aporte_form is None:
                detalle_aporte_form = form_aporte
            if detalle_aporte_versiones is None:
                detalle_aporte_versiones = vers_aporte
    else:
        detalle_aporte_form = None
        detalle_aporte_versiones = None
        detalle_aporte_con_error = False

    if detalle_datos_transferencia_form is None and puede_editar_datos:
        detalle_datos_transferencia_form = DatosTransferenciaForm(
            initial=(
                datos_de_revision(
                    datos_transferencia_actual,
                    incluir_bancarios=puede_ver_bancarios_revision(
                        actor, datos_transferencia_actual
                    ),
                )
                if datos_transferencia_actual is not None
                else {}
            ),
            incluir_proveedor_frecuente=True,
        )

    tiene_proveedores_frecuentes = (
        ProveedorFrecuente.objects.filter(activo=True).exists()
        if puede_editar_datos
        else False
    )
    _marcar_campos_invalidos(detalle_aporte_form, detalle_datos_transferencia_form)

    cambios_pago = consultar_cambios_pago(actor, solicitud.pk) if pago_consulta else ()
    envios_proveedor: tuple[EnvioComprobanteProveedor, ...] = ()
    envio_proveedor_form: EnvioComprobanteProveedorForm | None = None
    puede_enviar_comprobante_proveedor = bool(
        pago_consulta is not None
        and detalle_actor_registra_pago
        and (pago_consulta.comprobante_bancario_id or pago_consulta.constancia_atp_id)
    )
    if pago_consulta is not None and detalle_actor_registra_pago:
        envios_proveedor = tuple(
            EnvioComprobanteProveedor.objects.filter(pago__solicitud_id=solicitud.pk).order_by(
                "-enviado_en", "-pk"
            )
        )
        if puede_enviar_comprobante_proveedor and puede_descargar_documentos:
            correo_sugerido = (
                (datos_transferencia_actual.correo_comprobante or "").strip()
                if datos_transferencia_actual is not None
                else (
                    ""
                    if revisiones_datos_transferencia is not None
                    else correo_proveedor_sugerido(solicitud)
                )
            )
            envio_proveedor_form = EnvioComprobanteProveedorForm(
                initial={
                    "correo_destino": correo_sugerido,
                    "incluir_comprobante_bancario": bool(pago_consulta.comprobante_bancario_id),
                    "incluir_constancia_atp": bool(pago_consulta.constancia_atp_id),
                }
            )
    actor_ids: list[object] = [evento.actor_id for evento in cronologia]
    if proyeccion_documental is not None:
        actor_ids.extend(v.actor_id for v in proyeccion_documental.versiones)
    if pago_consulta is not None and pago_consulta.actor_id is not None:
        actor_ids.append(pago_consulta.actor_id)
    actor_ids.extend(cambio.actor_id for cambio in cambios_pago)
    actor_ids.extend(envio.enviado_por_id for envio in envios_proveedor)
    if revisiones_datos_transferencia:
        actor_ids.extend(rev.actor_id for rev in revisiones_datos_transferencia)
    if cierre is not None:
        actor_ids.append(cierre.actor_id)
    actores_visibles = resolver_actores_visibles(
        actor_ids,
        puede_ver_internos=has_capability(actor, "gastos.consultar_todas"),
        titular_actor_id=solicitud.solicitante_id,
    )

    return {
        "solicitud": solicitud,
        "detalle_solicitante": detalle_solicitante,
        "detalle_es_solicitante": detalle_es_solicitante,
        "detalle_actor_registra_pago": detalle_actor_registra_pago,
        "detalle_al_dia": detalle_al_dia,
        "detalle_importes": {
            "estimado": importe_ars(solicitud.monto_estimado),
            "bruto": importe_ars(pago_consulta.monto_bruto if pago_consulta else None),
            "retencion": importe_ars(pago_consulta.monto_retencion_atp if pago_consulta else None),
            "neto": importe_ars(pago_consulta.importe if pago_consulta else None),
        },
        "detalle_pendientes": [
            {"texto": texto, "ancla": ancla} for texto, ancla in detalle_pendientes
        ],
        "puede_ver_revision_documental": puede_ver_revision_documental,
        "detalle_puede_revisar": has_capability(actor, "documentos.revisar"),
        "actor": actor,
        "actores_visibles": actores_visibles,
        "bandeja_actual": bandeja,
        "tramite_id": f"gastos:{solicitud.pk}",
        "decisiones": decisiones,
        "ultima_decision": decisiones[-1] if decisiones else None,
        "pago_consulta": pago_consulta,
        "cronologia": cronologia,
        "cronologia_presentacion": presentar_historial(
            cronologia,
            actores_visibles,
        ),
        "can_decide": can_decide,
        "acciones_decision": acciones_decision,
        "decision_form": decision_form,
        "reversion_form": reversion_form,
        "mostrar_estado_registro_pago": mostrar_estado_registro_pago,
        "puede_registrar_pago": puede_registrar_pago,
        "pago_permiso_registrar": pago_permiso_registrar,
        "pago_permiso_metadatos": pago_permiso_metadatos,
        "pago_permiso_incorporar": pago_permiso_incorporar,
        "pago_permiso_consulta_global": pago_permiso_consulta_global,
        "pago_provider_configurado": pago_provider_configurado,
        "pago_sin_respaldo_confirmado": pago_sin_respaldo_confirmado,
        "puede_rectificar_pago": (
            pago_consulta is not None
            and not tiene_cierre
            and has_capability(actor, "gastos.registrar_pago")
        ),
        "puede_incorporar_atp": (
            pago_consulta is not None
            and not tiene_cierre
            and pago_consulta.constancia_atp_pendiente
            and has_capability(actor, "gastos.registrar_pago")
            and has_capability(actor, "documentos.incorporar")
            and has_capability(actor, "gastos.consultar_todas")
        ),
        "puede_descargar_documentos": puede_descargar_documentos,
        "ids_adjuntos_lector": ids_adjuntos_lector,
        "puede_descargar_constancia_atp": puede_descargar_constancia_atp,
        "mostrar_visor_documental": mostrar_visor_documental,
        "cambios_pago": cambios_pago,
        "envios_proveedor": envios_proveedor,
        "ultimo_envio_proveedor": envios_proveedor[0] if envios_proveedor else None,
        "puede_enviar_comprobante_proveedor": puede_enviar_comprobante_proveedor,
        "envio_proveedor_form": envio_proveedor_form,
        "respaldo_categoria": respaldo_categoria,
        "datos_transferencia": revisiones_datos_transferencia,
        "datos_transferencia_autorizado": revisiones_datos_transferencia is not None,
        "datos_transferencia_actual": datos_transferencia_actual,
        "datos_transferencia_historial": datos_transferencia_historial,
        "puede_ver_bancarios_catalogo": detalle_actor_registra_pago,
        "puede_editar_datos_transferencia": puede_editar_datos,
        "tiene_proveedores_frecuentes": tiene_proveedores_frecuentes,
        "detalle_datos_transferencia_form": detalle_datos_transferencia_form,
        "detalle_datos_transferencia_con_error": bool(
            detalle_datos_transferencia_con_error
        ),
        "abrir_transferencia": bool(abrir_transferencia) and puede_editar_datos,
        "mostrar_seguimiento_factura": pago_consulta is not None and puede_ver_revision_documental,
        "factura_vigente": factura_vigente,
        "puede_incorporar_documentos": puede_incorporar_documentos,
        "respaldo_cerrado": respaldo_cerrado,
        "detalle_aporte_form": detalle_aporte_form,
        "detalle_aporte_versiones": detalle_aporte_versiones,
        "detalle_aporte_con_error": bool(detalle_aporte_con_error),
        "abrir_respaldo": bool(abrir_respaldo) and bool(detalle_aporte_form),
        "detalle_respaldos_titular": detalle_respaldos_titular,
        "preseleccionar_reemplaza_id": preseleccionar_reemplaza_id,
        "puede_ver_documentos": proyeccion_documental is not None,
        "versiones_documentales": (
            proyeccion_documental.versiones
            if proyeccion_documental is not None
            else None
        ),
        "detalle_versiones_actuales": detalle_versiones_actuales,
        "puede_corregir_solicitud": puede_corregir_solicitud(actor, solicitud),
        "es_titular_observada_sin_permiso": (
            solicitud.estado == EstadoSolicitud.OBSERVADA
            and detalle_es_solicitante
            and not has_capability(actor, "gastos.presentar")
        ),
        "cierre_gasto": cierre,
        "tiene_cierre": tiene_cierre,
        "cierre_actor_nombre": (
            actores_visibles.get(
                str(cierre.actor_id),
                cierre.actor.get_full_name().strip() or cierre.actor.get_username(),
            )
            if cierre is not None
            else ""
        ),
        "evaluacion_cierre": evaluacion_cierre,
        "puede_cerrar_solicitud": puede_cerrar,
        "tiene_permiso_cerrar": tiene_permiso_cerrar,
        "tiene_permiso_metadatos_cierre": tiene_permiso_metadatos_cierre,
    }


@method_decorator(never_cache, name="dispatch")
class SolicitudGastoDetailView(View):
    """Detalle de una solicitud de gasto visible para el actor."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        # Aislamiento estricto: 404 para inexistentes o ajenas no visibles
        solicitud = get_object_or_404(
            visible_expenses(actor).select_related(
                "solicitante",
                "centro_costo",
                "tramite_base",
                "pago_externo",
                "cierre",
                "cierre__actor",
                "cierre__documento_fiscal",
                "cierre__revision_fiscal",
                "cierre__documento_comprobante_pago",
                "cierre__revision_comprobante_pago",
                "cierre__documento_constancia_atp",
                "cierre__revision_constancia_atp",
            ),
            pk=pk,
        )
        reemplaza_param = request.GET.get("reemplaza")
        abrir_param = (request.GET.get("abrir") or "").strip().lower()
        return render(
            request,
            "gastos/solicitud_detail.html",
            _solicitud_detail_context(
                actor,
                solicitud,
                preseleccionar_reemplaza_id=reemplaza_param,
                abrir_transferencia=(abrir_param == "transferencia"),
                abrir_respaldo=(abrir_param == "respaldo"),
                bandeja=_bandeja_param(request),
            ),
        )


class SolicitudGastoCorregirView(View):
    """Permite al titular corregir el subconjunto mínimo de una solicitud observada."""

    template_name = "gastos/solicitud_corregir_form.html"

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

    def _ultima_observacion(self, solicitud: SolicitudGasto) -> DecisionGasto | None:
        return (
            solicitud.decisiones.filter(estado_resultante=EstadoSolicitud.OBSERVADA)
            .order_by("-fecha", "-id")
            .first()
        )

    def _render_form(
        self,
        request: HttpRequest,
        *,
        actor: Any,
        solicitud: SolicitudGasto,
        form: CorregirSolicitudGastoForm,
        error_subsanacion: str | None = None,
        status: int = 200,
    ) -> HttpResponse:
        _marcar_campos_invalidos(form)
        return render(
            request,
            self.template_name,
            {
                "actor": actor,
                "solicitud": solicitud,
                "form": form,
                "ultima_observacion": self._ultima_observacion(solicitud),
                "error_subsanacion": error_subsanacion,
            },
            status=status,
        )

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        solicitud = self._solicitud_titular_autorizada(actor, pk)
        tiene_pago = PagoExterno.objects.filter(solicitud_id=solicitud.pk).exists()
        if solicitud.estado != EstadoSolicitud.OBSERVADA or tiene_pago:
            messages.info(
                request,
                "La solicitud no admite correcciones en su estado actual.",
            )
            return redirect(reverse("gastos:detalle", kwargs={"pk": pk}))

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

        solicitud = self._solicitud_titular_autorizada(actor, pk)
        form = CorregirSolicitudGastoForm(request.POST, solicitud=solicitud)
        tiene_pago = PagoExterno.objects.filter(solicitud_id=solicitud.pk).exists()
        if solicitud.estado != EstadoSolicitud.OBSERVADA or tiene_pago:
            return self._render_form(
                request,
                actor=actor,
                solicitud=solicitud,
                form=form,
                error_subsanacion=(
                    "No se pudo reenviar la solicitud porque su estado actual no admite "
                    "subsanación."
                ),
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
            solicitud.refresh_from_db()
            return self._render_form(
                request,
                actor=actor,
                solicitud=solicitud,
                form=form,
                error_subsanacion=(
                    "La solicitud cambió mientras editabas. Revisá el estado actual "
                    "y volvé a intentar sin sobrescribir otros cambios."
                ),
                status=409,
            )

        messages.success(
            request,
            "Solicitud corregida y reenviada para evaluación.",
        )
        return redirect(_url_detalle_gasto(pk, bandeja=_bandeja_param(request)))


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
        form = DatosTransferenciaForm(
            request.POST,
            centro_costo_default=centro_costo_default,
            incluir_proveedor_frecuente=True,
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
                form.add_error(None, str(exc))
                status = 409
            except DatosTransferenciaInvalidInputError as exc:
                form.add_error(None, str(exc))
                status = 400
            else:
                messages.success(
                    request,
                    f"Datos de transferencia guardados como revisión "
                    f"{revision.numero_revision}. No modifican el pago ni el "
                    "estado de la solicitud.",
                )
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
        reemplaza_param = (request.GET.get("reemplaza") or "").strip()
        bandeja = _bandeja_param(request)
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
                    messages.success(
                        request,
                        "El documento se incorporó. Su revisión se mantiene separada del aporte.",
                    )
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

        try:
            decide_expense(
                actor=actor,
                solicitud_id=pk,
                action=action,
                expected_version=version,
                motivo=motivo,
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
                es_error_motivo = "motivo" in msg.lower()
                form = DecisionGastoForm(data=request.POST)
                form.is_valid()
                form.add_error("motivo" if es_error_motivo else None, msg)
                context = _solicitud_detail_context(
                    actor, solicitud, bandeja=_bandeja_param(request)
                )
                context.update(
                    {
                        "decision_form": form,
                        "error_decision": None if es_error_motivo else msg,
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
        formulario_habilitado = has_capability(
            actor, "documentos.incorporar"
        ) and has_capability(actor, "gastos.consultar_todas")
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
                "atp_decision": "ahora",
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

        atp_despues = form.cleaned_data.get("atp_decision") == "despues"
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
                incorporar_atp_despues=atp_despues,
                document_provider=proveedor,
            )
        except PaymentExpenseNotFoundError as exc:
            raise Http404("Solicitud inexistente o no visible.") from exc
        except PaymentPermissionDeniedError as exc:
            raise PermissionDenied(str(exc)) from exc
        except PaymentInvalidInputError as exc:
            msg = str(exc)
            form.add_error(None, msg)
            if "retención debe ser menor" in msg.lower():
                form.add_error("monto_retencion_atp", msg)
            return render(
                request,
                self.template_name,
                self._contexto_pago(actor, solicitud, form, opciones),
                status=400,
            )
        except PaymentInvalidExpenseStateError:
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
                incorporar_atp_despues=True,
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
            if form.files.get("constancia_atp") is not None:
                resumen_atp = "Adjunta"
            elif form["atp_decision"].value() == "despues":
                resumen_atp = "Pendiente de aporte"
            else:
                resumen_atp = "Pendiente de adjuntar"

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
            "datos_transferencia_actual": datos_actuales,
            "beneficiario": (
                datos_actuales.titular_nombre if datos_actuales is not None else ""
            ),
            "puede_ver_datos_banco": datos_actuales is not None,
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


def _puede_administrar_catalogos(actor: Any) -> bool:
    """Verifica si el actor posee facultades para administrar catálogos y parámetros."""
    if actor is None:
        return False
    return (
        has_capability(actor, "gastos.decidir")
        or has_capability(actor, "gastos.registrar_pago")
        or has_capability(actor, "gestion.configurar")
    )


def _puede_administrar_proveedores_frecuentes(actor: Any) -> bool:
    """Sólo perfiles con gastos.registrar_pago acceden a datos bancarios del catálogo (SPEC-013)."""
    if actor is None:
        return False
    return has_capability(actor, "gastos.registrar_pago")


def contexto_catalogos(
    actor,
    *,
    incluir_centros: bool = True,
    incluir_proveedores: bool = True,
    incluir_atp: bool = True,
):
    centros = (
        CentroCosto.objects.all().order_by(Lower("nombre"), "pk")
        if incluir_centros
        else CentroCosto.objects.none()
    )
    centro_form = CentroCostoForm() if incluir_centros else None
    puede_proveedores = _puede_administrar_proveedores_frecuentes(actor)
    proveedores = (
        ProveedorFrecuente.objects.all().order_by(Lower("nombre"), "pk")
        if incluir_proveedores and puede_proveedores
        else ProveedorFrecuente.objects.none()
    )
    proveedor_form = (
        ProveedorFrecuenteForm() if incluir_proveedores and puede_proveedores else None
    )
    atp_form = (
        ParametrosATPForm(
            initial={
                "base_imponible_atp": obtener_base_imponible_atp(),
            }
        )
        if incluir_atp
        else None
    )
    return dict(
        actor=actor,
        centros_costo=centros,
        centro_form=centro_form,
        puede_administrar_proveedores=puede_proveedores,
        proveedores_frecuentes=proveedores,
        proveedor_form=proveedor_form,
        atp_form=atp_form,
    )


def _resolver_retorno_catalogos_detalle(
    request: HttpRequest,
    actor: Any,
    *,
    seccion_defecto: str = "centros",
) -> tuple[str, bool, str]:
    """Devuelve (url_destino, desde_configuracion, seccion) validando `next` de forma estricta."""
    default_url = reverse("gastos:gestion_catalogos")
    raw_next = request.POST.get("next", "").strip()
    if not raw_next or not has_capability(actor, "gestion.configurar"):
        return default_url, False, seccion_defecto
    if not url_has_allowed_host_and_scheme(
        raw_next,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return default_url, False, seccion_defecto
    parsed = urlsplit(raw_next)
    config_gasto_path = reverse("gestion:configuracion", args=["GASTO"])
    if parsed.scheme or parsed.netloc or parsed.path != config_gasto_path:
        return default_url, False, seccion_defecto
    raw_seccion = parse_qs(parsed.query).get("seccion", [""])[0].strip().lower()
    if raw_seccion in {"centros", "proveedores", "parametros"}:
        if raw_seccion == "proveedores" and not _puede_administrar_proveedores_frecuentes(actor):
            seccion_final = seccion_defecto
        else:
            seccion_final = raw_seccion
    else:
        seccion_final = seccion_defecto
    return f"{config_gasto_path}?seccion={seccion_final}", True, seccion_final


def _resolver_retorno_catalogos(
    request: HttpRequest,
    actor: Any,
    *,
    seccion_defecto: str = "centros",
) -> tuple[str, bool]:
    """Devuelve (url_destino, desde_configuracion) validando `next` de forma estricta."""
    destino, desde_config, _ = _resolver_retorno_catalogos_detalle(
        request, actor, seccion_defecto=seccion_defecto
    )
    return destino, desde_config


def _render_error_catalogos(
    request: HttpRequest,
    actor: Any,
    contexto_catalogos_error: dict[str, Any],
    *,
    seccion_defecto: str = "centros",
) -> HttpResponse:
    """Re-renderiza Hub de Configuración o Catálogos según el origen del POST."""
    _destino, desde_configuracion, _seccion_destino = _resolver_retorno_catalogos_detalle(
        request, actor, seccion_defecto=seccion_defecto
    )
    _marcar_campos_invalidos(
        contexto_catalogos_error.get("centro_form"),
        contexto_catalogos_error.get("proveedor_form"),
        contexto_catalogos_error.get("atp_form"),
        contexto_catalogos_error.get("centro_edicion_form"),
        contexto_catalogos_error.get("proveedor_edicion_form"),
    )
    if desde_configuracion:
        from gestion.views import contexto_hub_configuracion

        contexto = contexto_hub_configuracion(
            request,
            actor,
            "GASTO",
            seccion=seccion_defecto,
            overrides=contexto_catalogos_error,
        )
        response = render(request, "gestion/configuracion.html", contexto, status=400)
        add_never_cache_headers(response)
        return response
    base_catalogos = contexto_catalogos(actor)
    base_catalogos.update(contexto_catalogos_error)
    response = render(
        request,
        "gastos/gestion_catalogos.html",
        base_catalogos,
        status=400,
    )
    add_never_cache_headers(response)
    return response


@method_decorator(never_cache, name="dispatch")
class GestionCatalogosView(View):
    """Administración de catálogos (centros de costo) y parámetros de Cooperadora."""

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        if not _puede_administrar_catalogos(actor):
            raise PermissionDenied("No posee permisos para administrar catálogos y parámetros.")
        self.actor = actor
        return super().dispatch(request, *args, **kwargs)

    def get(self, request: HttpRequest) -> HttpResponse:
        response = render(request, "gastos/gestion_catalogos.html", contexto_catalogos(self.actor))
        add_never_cache_headers(response)
        return response

    def post(self, request: HttpRequest) -> HttpResponse:
        action = request.POST.get("action", "").strip()
        centros = CentroCosto.objects.all().order_by(Lower("nombre"), "pk")
        seccion_defecto = "parametros" if action == "actualizar_atp" else "centros"
        destino, _ = _resolver_retorno_catalogos(
            request, self.actor, seccion_defecto=seccion_defecto
        )

        if action == "crear_centro":
            centro_form = CentroCostoForm(request.POST)
            atp_form = ParametrosATPForm(
                initial={
                    "base_imponible_atp": obtener_base_imponible_atp(),
                }
            )
            if centro_form.is_valid():
                try:
                    centro_form.save()
                except ValidationError as exc:
                    centro_form.add_error(None, exc)
                else:
                    messages.success(
                        request,
                        f"Centro de costo '{centro_form.instance.nombre}' creado exitosamente.",
                    )
                    return redirect(destino)
            return _render_error_catalogos(
                request,
                self.actor,
                {
                    "centros_costo": centros,
                    "centro_form": centro_form,
                    "atp_form": atp_form,
                },
                seccion_defecto="centros",
            )

        if action == "editar_centro":
            try:
                centro_id = int(request.POST.get("centro_id", ""))
            except ValueError as exc:
                raise Http404("Centro de costo no encontrado.") from exc
            centro = get_object_or_404(CentroCosto, pk=centro_id)
            edicion_form = CentroCostoEdicionForm(
                request.POST, instance=centro, auto_id=f"id_centro_{centro.pk}_%s"
            )
            if edicion_form.is_valid():
                try:
                    edicion_form.save()
                except ValidationError as exc:
                    edicion_form.add_error(None, exc)
                else:
                    messages.success(request, "Nombre del centro de costo actualizado.")
                    return redirect(destino)
            return _render_error_catalogos(
                request,
                self.actor,
                {
                    "centros_costo": centros,
                    "centro_form": CentroCostoForm(),
                    "atp_form": ParametrosATPForm(
                        initial={
                            "base_imponible_atp": obtener_base_imponible_atp(),
                        }
                    ),
                    "centro_editado_id": centro.pk,
                    "centro_edicion_form": edicion_form,
                },
                seccion_defecto="centros",
            )

        if action == "actualizar_atp":
            atp_form = ParametrosATPForm(request.POST)
            centro_form = CentroCostoForm()
            if atp_form.is_valid():
                try:
                    actualizar_base_imponible_atp(
                        base_imponible=atp_form.cleaned_data["base_imponible_atp"],
                        actor=self.actor,
                    )
                except ValidationError as exc:
                    atp_form.add_error("base_imponible_atp", exc)
                else:
                    messages.success(
                        request,
                        "Parámetro de retención ATP actualizado exitosamente.",
                    )
                    return redirect(destino)
            return _render_error_catalogos(
                request,
                self.actor,
                {
                    "centros_costo": centros,
                    "centro_form": centro_form,
                    "atp_form": atp_form,
                },
                seccion_defecto="parametros",
            )

        return redirect(destino)


def _espera_json(request: HttpRequest) -> bool:
    """Detecta peticiones AJAX/JSON progresivas para responder JsonResponse."""
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept.lower()


def _resolver_actor_toggle(request: HttpRequest) -> tuple[Any, HttpResponse | None]:
    """Resuelve actor en vistas toggle; devuelve 401 JSON ante sesión expirada en AJAX."""
    if _espera_json(request):
        actor = resolve_actor(request)
        if actor is None:
            return None, JsonResponse(
                {"ok": False, "error": "Sesión expirada. Volvé a iniciar sesión."},
                status=401,
            )
        return actor, None
    result = _enforce_actor(request)
    if isinstance(result, HttpResponse):
        return None, result
    return result, None


def _parsear_estado_activo_destino(request: HttpRequest) -> bool | None:
    """Interpreta el estado destino explícito (`activo` = '1' o '0') para toggles idempotentes."""
    raw = request.POST.get("activo", "").strip()
    if raw == "1":
        return True
    if raw == "0":
        return False
    return None


class CentroCostoToggleActivoView(View):
    """Activa o desactiva (baja lógica) de forma idempotente un centro de costo existente."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        espera_json = _espera_json(request)
        actor, respuesta_auth = _resolver_actor_toggle(request)
        if respuesta_auth is not None:
            return respuesta_auth

        if not _puede_administrar_catalogos(actor):
            if espera_json:
                return JsonResponse(
                    {"ok": False, "error": "No tenés permiso para administrar catálogos."},
                    status=403,
                )
            raise PermissionDenied("No posee permisos para administrar catálogos.")

        estado_destino = _parsear_estado_activo_destino(request)
        if estado_destino is None:
            if espera_json:
                return JsonResponse(
                    {"ok": False, "error": "Estado destino inválido."},
                    status=400,
                )
            return HttpResponseBadRequest("Estado destino inválido.")

        if espera_json:
            centro = CentroCosto.objects.filter(pk=pk).first()
            if centro is None:
                return JsonResponse(
                    {"ok": False, "error": "Centro de costo no encontrado."},
                    status=404,
                )
        else:
            centro = get_object_or_404(CentroCosto, pk=pk)

        hubo_cambio = centro.activo != estado_destino
        if hubo_cambio:
            centro.activo = estado_destino
            centro.save(update_fields=["activo"])
            estado_desc = "activado" if centro.activo else "desactivado"
            mensaje = f"Centro de costo '{centro.nombre}' {estado_desc}."
        else:
            estado_actual = "activo" if centro.activo else "inactivo"
            mensaje = f"El centro de costo '{centro.nombre}' ya se encontraba {estado_actual}."

        if espera_json:
            return JsonResponse(
                {
                    "ok": True,
                    "id": centro.pk,
                    "activo": centro.activo,
                    "nombre": centro.nombre,
                    "cambio": hubo_cambio,
                    "mensaje": mensaje,
                },
                status=200,
            )

        messages.info(request, mensaje)
        destino, _ = _resolver_retorno_catalogos(request, actor, seccion_defecto="centros")
        return redirect(destino)

