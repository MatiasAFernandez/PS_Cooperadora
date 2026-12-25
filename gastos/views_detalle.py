"""Detalle de una solicitud de gasto y su contexto."""

from decimal import Decimal
from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from comunes.actores import presentar_historial, resolver_actores_visibles
from documentos.acceso import adjuntos_gastos_visibles
from documentos.models import Documento, RevisionDocumento
from gastos.auth import has_capability
from gastos.datos_transferencia import (
    consultar_revisiones_datos_transferencia,
    datos_de_revision,
    puede_editar_datos_transferencia,
    puede_ver_bancarios_revision,
)
from gastos.document_provider import cargar_proveedor_documental
from gastos.envio_proveedor import (
    EnvioComprobanteProveedorForm,
    correo_proveedor_sugerido,
)
from gastos.forms import (
    DatosTransferenciaForm,
    DecisionGastoForm,
    DocumentoGastoForm,
    ReversionDecisionGastoForm,
)
from gastos.models import (
    CierreGasto,
    EnvioComprobanteProveedor,
    EstadoCorreoRecordatorioManual,
    EstadoSolicitud,
    EventoPagoExterno,
    PagoExterno,
    RevisionDatosTransferencia,
    TipoFlujoGasto,
)
from gastos.payments import (
    consultar_cambios_pago,
    consultar_pago_externo,
    derivar_categoria_respaldo,
)
from gastos.pendientes_solicitante import (
    ETIQUETA_FALTA_RESPALDO,
    ETIQUETA_FALTAN_DATOS_TRANSFERENCIA,
    evaluar_informacion_pendiente_solicitante,
)
from gastos.proveedores_frecuentes import catalogo_proveedores_verificacion
from gastos.proyeccion_documental import (
    TIPOS_RESPALDO_COMERCIAL,
    proyectar_documentos,
    proyectar_respaldos_titular,
)
from gastos.queries import visible_expenses
from gastos.recordatorio_manual import (
    RecordatorioManualCooldownError,
    RecordatorioManualInputError,
    RecordatorioManualNoElegibleError,
    enviar_recordatorio_manual_gasto,
    evaluar_contexto_recordatorio_manual,
)
from gastos.rendicion_mensual import documentos_descargables_solicitud
from gastos.services import (
    EvidenciaReenvioObservada,
    ExpenseNotFoundError,
    ExpensePermissionDeniedError,
    can_decide_expense,
    contar_rendiciones_vencidas_solicitante,
    evaluar_evidencia_reenvio_observada,
    evaluar_requisitos_cierre,
    puede_cerrar_solicitud,
    puede_corregir_solicitud,
)
from gastos.views_comunes import (
    _bandeja_param,
    _cargar_opciones_documentales,
    _enforce_actor,
    _formulario_aporte_documental,
    _marcar_campos_invalidos,
    _url_detalle_gasto,
)
from identidad.datos_bancarios import datos_bancarios_para_precarga


def _resumen_cambios_observada(
    evidencia: EvidenciaReenvioObservada,
) -> tuple[dict[str, Any], ...]:
    """Resume cambios posteriores a la observación sin exponer datos bancarios adicionales."""
    cambios: list[dict[str, Any]] = []
    if evidencia.revision_transferencia is not None:
        rev = evidencia.revision_transferencia
        detalle = (
            f"informados (revisión {rev.numero_revision})"
            if rev.numero_revision == 1
            else f"actualizados (revisión {rev.numero_revision})"
        )
        cambios.append(
            {
                "tipo": "transferencia",
                "titulo": "Datos de transferencia",
                "detalle": detalle,
                "fecha": rev.fecha_hora,
            }
        )
    for doc in evidencia.respaldos_comerciales:
        cambios.append(
            {
                "tipo": "respaldo",
                "titulo": (
                    "Respaldo comercial reemplazado"
                    if doc.reemplaza_id is not None
                    else "Respaldo comercial incorporado"
                ),
                "detalle": f"{doc.get_tipo_display()} — {doc.nombre_original}",
                "fecha": doc.fecha_incorporacion,
            }
        )
    return tuple(cambios)


def _borrador_datos_transferencia_conflicto(
    form: DatosTransferenciaForm | None,
) -> dict[str, Any] | None:
    """Arma un borrador de sólo lectura ante 409 sin exponer bancarios de catálogo."""
    if form is None or not getattr(form, "is_bound", False):
        return None
    if getattr(form, "origen_proveedor_frecuente", False):
        proveedor = (getattr(form, "cleaned_data", None) or {}).get("proveedor_frecuente")
        if proveedor is None:
            return None
        return {
            "origen_proveedor_frecuente": True,
            "proveedor_etiqueta": str(proveedor),
            "titular_nombre": proveedor.nombre,
            "identificacion": proveedor.identificacion,
            "cbu_alias": proveedor.cbu_alias,
            "correo_comprobante": proveedor.correo_comprobante,
        }
    datos = {
        campo: (form.data.get(form.add_prefix(campo)) or "").strip()
        for campo in ("titular_nombre", "identificacion", "cbu_alias", "correo_comprobante")
    }
    if not any(datos.values()):
        return None
    return {
        "origen_proveedor_frecuente": False,
        "proveedor_etiqueta": "",
        **datos,
    }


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
    precargar_bancarios: bool = False,
    bandeja: str = "",
    error_recordatorio_manual: str = "",
    abrir_recordatorio_manual: bool = False,
    motivo_recordatorio_ingresado: str = "",
    nota_recordatorio_ingresada: str = "",
) -> dict[str, Any]:
    """Construye el contexto compartido por el detalle y sus errores de decisión."""
    decisiones = list(solicitud.decisiones.order_by("fecha", "id"))
    ultima_decision = decisiones[-1] if decisiones else None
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
    detalle_puede_revisar = has_capability(actor, "documentos.revisar")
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
    revisiones_transferencia_historial = (
        revisiones_datos_transferencia
        if revisiones_datos_transferencia is not None
        else tuple(
            RevisionDatosTransferencia.objects.filter(solicitud_id=solicitud.pk)
            .only("id", "solicitud_id", "numero_revision", "actor_id", "fecha_hora")
            .order_by("numero_revision")
        )
    )
    cronologia.extend(
        revision.como_historial() for revision in revisiones_transferencia_historial
    )
    recordatorios_manuales = list(
        solicitud.recordatorios_manuales.order_by("creado_en", "pk")
    )
    cronologia.extend(
        recordatorio.como_historial() for recordatorio in recordatorios_manuales
    )
    cronologia.sort(
        key=lambda evento: (
            evento.fecha_hora is None,
            evento.fecha_hora,
            evento.evento_id,
        )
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
    puede_consultar_todas_gastos = has_capability(actor, "gastos.consultar_todas")
    solicitud_activa = (
        solicitud.estado != EstadoSolicitud.RECHAZADA and not tiene_cierre
    )
    mora_solicitante_vencidas = (
        contar_rendiciones_vencidas_solicitante(
            solicitud.solicitante_id,
            excluir_solicitud_id=solicitud.pk,
        )
        if (
            solicitud_activa
            and not detalle_es_solicitante
            and (
                can_decide
                or detalle_actor_registra_pago
                or puede_consultar_todas_gastos
            )
        )
        else 0
    )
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
    elif puede_ver_revision_documental and any(
        v.tipo in TIPOS_RESPALDO_COMERCIAL
        and v.revision_actual is not None
        and v.revision_actual.resultado in (
            RevisionDocumento.Resultado.OBSERVADO, RevisionDocumento.Resultado.RECHAZADO,
        )
        for v in versiones_vigentes
    ):
        detalle_pendientes.append(("Respaldo observado o rechazado", "#respaldo-documental"))
    if (
        detalle_puede_revisar
        and puede_ver_revision_documental
        and not tiene_cierre
        and solicitud.estado != EstadoSolicitud.RECHAZADA
        and any(
            v.tipo in TIPOS_RESPALDO_COMERCIAL and v.revision_actual is None
            for v in versiones_vigentes
        )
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

    if detalle_es_solicitante:
        if proyeccion_documental is not None:
            tiene_respaldo_comercial_detalle = any(
                v.vigente and v.tipo in TIPOS_RESPALDO_COMERCIAL
                for v in proyeccion_documental.versiones
            )
        elif detalle_respaldos_titular is not None:
            tiene_respaldo_comercial_detalle = bool(detalle_respaldos_titular)
        else:
            tiene_respaldo_comercial_detalle = (
                Documento.objects.filter(
                    tipo__in=TIPOS_RESPALDO_COMERCIAL,
                    sucesor__isnull=True,
                )
                .filter(
                    Q(solicitud_gasto_id=solicitud.pk)
                    | Q(
                        solicitud_gasto_id__isnull=True,
                        tramite_base_id=solicitud.tramite_base_id,
                    )
                )
                .exists()
            )
    else:
        tiene_respaldo_comercial_detalle = True

    info_pendiente = evaluar_informacion_pendiente_solicitante(
        es_solicitante=detalle_es_solicitante,
        tipo_flujo=solicitud.tipo_flujo,
        estado=solicitud.estado,
        tiene_pago=tiene_pago_persistido,
        tiene_cierre=tiene_cierre,
        tiene_respaldo_comercial=tiene_respaldo_comercial_detalle,
        tiene_datos_transferencia=datos_transferencia_actual is not None,
    )
    url_base_detalle = _url_detalle_gasto(solicitud.pk, bandeja=bandeja)
    sep_detalle = "&" if "?" in url_base_detalle else "?"
    informacion_pendiente_solicitante: list[dict[str, str]] = []
    if info_pendiente.falta_respaldo:
        ancla_respaldo = (
            "#cargar-respaldo"
            if (puede_incorporar_documentos and detalle_aporte_form is not None)
            else "#respaldo-documental"
        )
        if not any(texto == ETIQUETA_FALTA_RESPALDO for texto, _ in detalle_pendientes):
            detalle_pendientes.append((ETIQUETA_FALTA_RESPALDO, ancla_respaldo))
        informacion_pendiente_solicitante.append(
            {
                "clave": "respaldo",
                "titulo": "Respaldo comercial",
                "descripcion": (
                    "Todavía no adjuntaste un presupuesto, proforma o factura del proveedor."
                ),
                "accion_texto": (
                    "Cargar respaldo comercial"
                    if (puede_incorporar_documentos and detalle_aporte_form is not None)
                    else ""
                ),
                "accion_url": (
                    f"{url_base_detalle}{sep_detalle}abrir=respaldo#cargar-respaldo"
                    if (puede_incorporar_documentos and detalle_aporte_form is not None)
                    else ""
                ),
                "accion_attr": "respaldo",
            }
        )
    if info_pendiente.faltan_datos_transferencia:
        ancla_transf = (
            "#editar-datos-transferencia" if puede_editar_datos else "#datos-transferencia"
        )
        detalle_pendientes.append((ETIQUETA_FALTAN_DATOS_TRANSFERENCIA, ancla_transf))
        informacion_pendiente_solicitante.append(
            {
                "clave": "transferencia",
                "titulo": "Datos de transferencia",
                "descripcion": (
                    "Todavía no informaste los datos bancarios o proveedor frecuente para la "
                    "transferencia."
                ),
                "accion_texto": "Agregar datos de transferencia" if puede_editar_datos else "",
                "accion_url": (
                    f"{url_base_detalle}{sep_detalle}abrir=transferencia#editar-datos-transferencia"
                    if puede_editar_datos
                    else ""
                ),
                "accion_attr": "transferencia",
            }
        )

    admite_proveedor_frecuente = solicitud.tipo_flujo == TipoFlujoGasto.COMPRA_DIRECTA
    es_reintegro_editable = bool(
        puede_editar_datos and solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO
    )
    datos_bancarios_personales = (
        datos_bancarios_para_precarga(actor) if es_reintegro_editable else None
    )
    precarga_bancarios_aplicada = False
    if detalle_datos_transferencia_form is None and puede_editar_datos:
        if (
            precargar_bancarios
            and es_reintegro_editable
            and datos_bancarios_personales is not None
        ):
            initial_transferencia = dict(datos_bancarios_personales)
            abrir_transferencia = True
            precarga_bancarios_aplicada = True
        elif datos_transferencia_actual is not None:
            initial_transferencia = datos_de_revision(
                datos_transferencia_actual,
                incluir_bancarios=puede_ver_bancarios_revision(
                    actor, datos_transferencia_actual
                ),
            )
        else:
            initial_transferencia = {}
        detalle_datos_transferencia_form = DatosTransferenciaForm(
            initial=initial_transferencia,
            incluir_proveedor_frecuente=admite_proveedor_frecuente,
        )

    proveedores_frecuentes_datos = (
        catalogo_proveedores_verificacion()
        if (admite_proveedor_frecuente and puede_editar_datos)
        else {}
    )
    tiene_proveedores_frecuentes = bool(proveedores_frecuentes_datos)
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
    puede_corregir = puede_corregir_solicitud(actor, solicitud)
    observacion_vigente = (
        ultima_decision
        if (
            puede_corregir
            and ultima_decision is not None
            and ultima_decision.estado_resultante == EstadoSolicitud.OBSERVADA
            and not any(s.decision_observacion_id == ultima_decision.pk for s in subsanaciones)
        )
        else None
    )
    evidencia_reenvio_observada = (
        evaluar_evidencia_reenvio_observada(actor, solicitud, observacion_vigente)
        if observacion_vigente is not None
        else EvidenciaReenvioObservada()
    )
    puede_reenviar_observada = evidencia_reenvio_observada.puede_reenviar
    resumen_cambios_observada = _resumen_cambios_observada(evidencia_reenvio_observada)
    bloqueo_factura_reintegro_observada = (
        evidencia_reenvio_observada.estado_factura_reintegro
        if evidencia_reenvio_observada.bloqueada_por_factura_reintegro
        else None
    )
    bloqueo_transferencia_reintegro_observada = (
        evidencia_reenvio_observada.bloqueada_por_transferencia_reintegro
    )
    pago_falta_transferencia_reintegro = bool(
        puede_registrar_pago
        and solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO
        and datos_transferencia_actual is None
    )

    documentos_zip = (
        documentos_descargables_solicitud(actor, solicitud)
        if puede_descargar_documentos
        else []
    )
    cantidad_documentos_zip = len(documentos_zip)
    puede_descargar_zip_solicitud = cantidad_documentos_zip > 0
    recordatorio_manual = evaluar_contexto_recordatorio_manual(
        actor,
        solicitud,
        recordatorios_manuales=recordatorios_manuales,
        ya_visible=True,
        tiene_pago=tiene_pago_persistido,
        tiene_cierre=tiene_cierre,
        tiene_datos_transferencia=bool(revisiones_transferencia_historial),
        versiones_documentales_con_revision=(
            versiones_vigentes
            if (proyeccion_documental is not None and puede_ver_revision_documental)
            else None
        ),
    )

    return {
        "solicitud": solicitud,
        "detalle_solicitante": detalle_solicitante,
        "detalle_es_solicitante": detalle_es_solicitante,
        "detalle_actor_registra_pago": detalle_actor_registra_pago,
        "mora_solicitante_vencidas": mora_solicitante_vencidas,
        "puede_consultar_deuda_documental": puede_consultar_todas_gastos,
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
        "informacion_pendiente_solicitante": informacion_pendiente_solicitante,
        "puede_ver_revision_documental": puede_ver_revision_documental,
        "detalle_puede_revisar": detalle_puede_revisar,
        "actor": actor,
        "actores_visibles": actores_visibles,
        "bandeja_actual": bandeja,
        "url_detalle_con_bandeja": _url_detalle_gasto(solicitud.pk, bandeja=bandeja),
        "tramite_id": f"gastos:{solicitud.pk}",
        "decisiones": decisiones,
        "ultima_decision": ultima_decision,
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
        "pago_falta_transferencia_reintegro": pago_falta_transferencia_reintegro,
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
        "puede_descargar_zip_solicitud": puede_descargar_zip_solicitud,
        "cantidad_documentos_zip": cantidad_documentos_zip,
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
        "puede_ver_bancarios_catalogo": (
            detalle_es_solicitante or detalle_actor_registra_pago
        ),
        "puede_editar_datos_transferencia": puede_editar_datos,
        "datos_bancarios_personales": datos_bancarios_personales,
        "precarga_bancarios_aplicada": precarga_bancarios_aplicada,
        "url_precarga_bancarios_detalle": (
            f"{url_base_detalle}{sep_detalle}abrir=transferencia&precargar_bancarios=1"
            "#editar-datos-transferencia"
            if es_reintegro_editable
            else ""
        ),
        "tiene_proveedores_frecuentes": tiene_proveedores_frecuentes,
        "proveedores_frecuentes_datos": proveedores_frecuentes_datos,
        "detalle_datos_transferencia_form": detalle_datos_transferencia_form,
        "detalle_datos_transferencia_con_error": bool(
            detalle_datos_transferencia_con_error
        ),
        "borrador_datos_transferencia_conflicto": (
            _borrador_datos_transferencia_conflicto(detalle_datos_transferencia_form)
            if detalle_datos_transferencia_con_error and not puede_editar_datos
            else None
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
        "puede_corregir_solicitud": puede_corregir,
        "evidencia_reenvio_observada": evidencia_reenvio_observada,
        "puede_reenviar_observada": puede_reenviar_observada,
        "resumen_cambios_observada": resumen_cambios_observada,
        "bloqueo_factura_reintegro_observada": bloqueo_factura_reintegro_observada,
        "bloqueo_transferencia_reintegro_observada": bloqueo_transferencia_reintegro_observada,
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
        "recordatorio_manual": recordatorio_manual,
        "error_recordatorio_manual": error_recordatorio_manual,
        "abrir_recordatorio_manual": bool(abrir_recordatorio_manual or error_recordatorio_manual),
        "motivo_recordatorio_ingresado": motivo_recordatorio_ingresado,
        "nota_recordatorio_ingresada": nota_recordatorio_ingresada,
    }


def _cargar_solicitud_detalle(actor: Any, pk: int) -> Any:
    return get_object_or_404(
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


@method_decorator(never_cache, name="dispatch")
class SolicitudGastoDetailView(View):
    """Detalle de una solicitud de gasto visible para el actor."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        # Aislamiento estricto: 404 para inexistentes o ajenas no visibles
        solicitud = _cargar_solicitud_detalle(actor, pk)
        reemplaza_param = request.GET.get("reemplaza")
        abrir_param = (request.GET.get("abrir") or "").strip().lower()
        precargar_param = (request.GET.get("precargar_bancarios") or "").strip() == "1"
        return render(
            request,
            "gastos/solicitud_detail.html",
            _solicitud_detail_context(
                actor,
                solicitud,
                preseleccionar_reemplaza_id=reemplaza_param,
                abrir_transferencia=(abrir_param == "transferencia"),
                abrir_respaldo=(abrir_param == "respaldo"),
                precargar_bancarios=precargar_param,
                bandeja=_bandeja_param(request),
            ),
        )


@method_decorator(never_cache, name="dispatch")
class SolicitudGastoRecordatorioManualView(View):
    """Dispara un recordatorio manual desde Cooperadora sobre pendientes vigentes (POST)."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        bandeja = _bandeja_param(request)
        motivo_ingresado = (request.POST.get("motivo_pendiente") or "").strip()
        nota_ingresada = request.POST.get("nota_opcional", "")

        try:
            recordatorio = enviar_recordatorio_manual_gasto(
                actor,
                pk,
                motivo_pendiente=motivo_ingresado or None,
                nota_opcional=nota_ingresada,
            )
        except ExpenseNotFoundError as exc:
            raise Http404(str(exc)) from exc
        except ExpensePermissionDeniedError as exc:
            raise PermissionDenied(str(exc)) from exc
        except RecordatorioManualInputError as exc:
            solicitud = _cargar_solicitud_detalle(actor, pk)
            return render(
                request,
                "gastos/solicitud_detail.html",
                _solicitud_detail_context(
                    actor,
                    solicitud,
                    bandeja=bandeja,
                    error_recordatorio_manual=str(exc),
                    abrir_recordatorio_manual=True,
                    motivo_recordatorio_ingresado=motivo_ingresado,
                    nota_recordatorio_ingresada=nota_ingresada,
                ),
                status=400,
            )
        except (RecordatorioManualNoElegibleError, RecordatorioManualCooldownError) as exc:
            solicitud = _cargar_solicitud_detalle(actor, pk)
            return render(
                request,
                "gastos/solicitud_detail.html",
                _solicitud_detail_context(
                    actor,
                    solicitud,
                    bandeja=bandeja,
                    error_recordatorio_manual=str(exc),
                    abrir_recordatorio_manual=True,
                    motivo_recordatorio_ingresado=motivo_ingresado,
                    nota_recordatorio_ingresada=nota_ingresada,
                ),
                status=409,
            )

        if recordatorio.estado_correo == EstadoCorreoRecordatorioManual.ENVIADO:
            messages.success(
                request,
                "Recordatorio enviado al solicitante por aviso interno y correo electrónico.",
            )
        elif recordatorio.estado_correo == EstadoCorreoRecordatorioManual.DESHABILITADO:
            messages.success(
                request,
                "Recordatorio enviado al solicitante por aviso interno "
                "(el envío por correo electrónico está deshabilitado).",
            )
        elif recordatorio.estado_correo == EstadoCorreoRecordatorioManual.SIN_CORREO:
            messages.warning(
                request,
                "Recordatorio enviado al solicitante por aviso interno; "
                "la cuenta no tiene un correo electrónico válido registrado.",
            )
        else:
            messages.warning(
                request,
                "Recordatorio enviado al solicitante por aviso interno, "
                "pero no se pudo entregar el correo electrónico.",
            )
        return redirect(
            _url_detalle_gasto(
                pk,
                bandeja=bandeja,
                fragment="recordatorio-manual-gasto",
            )
        )
