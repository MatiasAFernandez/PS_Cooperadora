"""Acciones sugeridas por actor; no escriben estados ni conceden permisos."""

from calendar import monthrange
from dataclasses import dataclass

from django.conf import settings
from django.db.models import CharField, DateTimeField, Exists, F, OuterRef, Prefetch, Q, Subquery
from django.db.models.functions import Cast, Coalesce, Greatest
from django.urls import reverse
from django.utils import timezone

from documentos.models import Documento, RevisionDocumento
from documentos.revision import ultima_revision, version_aceptada
from documentos.services import documentos_visibles
from identidad.services import has_capability

from .integraciones.xubio_emision import emision_api_habilitada
from .models import (
    ActualizacionRespaldo,
    CobroExterno,
    ComprobanteExterno,
    EstadoItemLoteXubio,
    EventoFacturacion,
    ItemLoteExportacionXubio,
    ModoLoteXubio,
    RectificacionCobro,
    VerificacionCobro,
)
from .seguimiento import (
    diagnostico_visible,
    importes_cobro,
    prefetch_actualizaciones_respaldo,
    puede_actualizar_respaldo,
    respaldo_actual,
    respaldos_retirados_sin_uso,
    respaldos_solo_rectificados,
)


@dataclass(frozen=True)
class Accion:
    texto: str
    url: str
    descripcion: str = ""
    etiqueta_fila: str = ""

    @property
    def texto_fila(self) -> str:
        return self.etiqueta_fila or self.texto


def puede_tener_atencion(actor) -> bool:
    """Indica si la cuenta puede tener pendientes de facturación."""
    if has_capability(actor, "facturacion.consultar_todas"):
        return any(
            has_capability(actor, cap)
            for cap in (
                "facturacion.observar",
                "facturacion.registrar_factura_externa",
                "facturacion.verificar_cobro",
                "facturacion.cerrar",
                "documentos.revisar",
                "facturacion.registrar_cobro",
                "facturacion.actualizar_respaldo",
            )
        )
    if has_capability(actor, "facturacion.consultar_propias"):
        return has_capability(actor, "facturacion.corregir") or (
            has_capability(actor, "facturacion.informar_cobro")
            and has_capability(actor, "documentos.incorporar")
        )
    return False


def mensaje_espera(actor, solicitud, importes):
    if solicitud.estado == "ANULADA":
        return ""
    if solicitud.estado == "CERRADA":
        if (
            not has_capability(actor, "facturacion.consultar_todas")
            and solicitud.tramite_base.solicitante_actor_id == str(actor.subject_id)
            and importes["pendiente"]
        ):
            return (
                "Cooperadora está validando tus cobros. "
                "Podés consultar el avance desde esta pantalla."
            )
        return ""
    if has_capability(actor, "facturacion.consultar_todas"):
        if solicitud.estado == "OBSERVADA":
            return "El solicitante debe corregir la observación para continuar."
        if importes["hay_factura"] and not importes["registrado"] and importes["neto"] > 0:
            return "El solicitante aún no cargó el cobro correspondiente."
        if importes["hay_factura"] and importes["registrado"] < importes["neto"]:
            return "El solicitante aún debe registrar el cobro del importe restante."
    elif solicitud.tramite_base.solicitante_actor_id == str(actor.subject_id):
        if not importes["hay_factura"]:
            return (
                "Cooperadora está emitiendo la factura. "
                "Podés consultar el avance desde esta pantalla."
            )
        if importes["pendiente"]:
            return (
                "Cooperadora está validando tus cobros. "
                "Podés consultar el avance desde esta pantalla."
            )
    return ""


def acciones_inmediatas(actor, solicitud, *, comprobantes=None, cobros=None, eventos=None):
    """Orden de trabajo vigente, limitado a acciones que esta cuenta puede ejecutar."""
    if solicitud.estado == "ANULADA":
        return []

    def capacidad(codigo):
        return has_capability(actor, codigo)

    titular = solicitud.tramite_base.solicitante_actor_id == str(actor.subject_id)
    operador = capacidad("facturacion.consultar_todas") and any(
        capacidad(c)
        for c in (
            "facturacion.observar",
            "facturacion.registrar_factura_externa",
            "facturacion.verificar_cobro",
            "facturacion.cerrar",
            "documentos.revisar",
        )
    )
    if solicitud.estado == "CERRADA":
        cobros = list(solicitud.cobros.all()) if cobros is None else cobros
        acciones = []
        if operador:
            if capacidad("documentos.consultar_metadatos") and capacidad("documentos.revisar"):
                respaldos_ids = {
                    respaldo.pk
                    for cobro in cobros
                    if cobro.resultado in {"PENDIENTE", "CONFIRMADO"}
                    and (respaldo := respaldo_actual(cobro)) is not None
                }
                if respaldos_ids:
                    for documento in (
                        documentos_visibles(actor)
                        .filter(
                            pk__in=respaldos_ids,
                            tramite_base=solicitud.tramite_base,
                            tipo="COMPROBANTE_COBRO",
                            sucesor__isnull=True,
                        )
                        .prefetch_related("revisiones")
                    ):
                        if ultima_revision(documento) is None:
                            acciones.append(
                                Accion(
                                    f"Revisar {documento.get_tipo_display().lower()}",
                                    reverse("documentos:revision", args=[documento.pk]),
                                    f"{documento.nombre_original} · versión {documento.version}.",
                                    etiqueta_fila="Revisar respaldo",
                                )
                            )
            for cobro in cobros:
                if cobro.resultado not in {"PENDIENTE", "CONFIRMADO"}:
                    continue
                anterior = respaldo_actual(cobro)
                if (
                    cobro.resultado == "PENDIENTE"
                    and capacidad("facturacion.verificar_cobro")
                    and version_aceptada(anterior)
                ):
                    acciones.append(
                        Accion(
                            "Verificar ingreso",
                            reverse("facturacion:verificar_cobro", args=[solicitud.pk, cobro.pk]),
                            f"Cotejá el movimiento de la operación {cobro.numero_operacion}.",
                        )
                    )
                if puede_actualizar_respaldo(actor):
                    revision = ultima_revision(anterior)
                    if revision and revision.resultado in {"OBSERVADO", "RECHAZADO"}:
                        acciones.append(
                            Accion(
                                "Modificar cobro",
                                reverse(
                                    "facturacion:corregir_cobro", args=[solicitud.pk, cobro.pk]
                                ),
                                "Vinculá un documento de respaldo válido a la operación "
                                f"{cobro.numero_operacion}.",
                            )
                        )
            return acciones
        if (
            titular
            and capacidad("facturacion.informar_cobro")
            and capacidad("documentos.incorporar")
        ):
            from .cobros import puede_corregir_cobro

            for cobro in cobros:
                if cobro.resultado != "PENDIENTE":
                    continue
                revision = ultima_revision(respaldo_actual(cobro))
                if (
                    puede_corregir_cobro(actor, cobro)
                    and revision
                    and revision.resultado in {"OBSERVADO", "RECHAZADO"}
                ):
                    acciones.append(
                        Accion(
                            "Modificar cobro",
                            reverse("facturacion:corregir_cobro", args=[solicitud.pk, cobro.pk]),
                            "Revisá los datos y el documento de la operación "
                            f"{cobro.numero_operacion}.",
                        )
                    )
        return acciones
    detalle = reverse("facturacion:detalle", args=[solicitud.pk])
    if solicitud.estado == "OBSERVADA":
        if titular and capacidad("facturacion.corregir"):
            return [
                Accion(
                    "Corregir la solicitud observada",
                    reverse("facturacion:corregir", args=[solicitud.pk]),
                    etiqueta_fila="Corregir solicitud",
                )
            ]
        return []
    acciones = []
    comprobantes = list(solicitud.comprobantes.all()) if comprobantes is None else comprobantes
    cobros = list(solicitud.cobros.all()) if cobros is None else cobros
    importes = importes_cobro(comprobantes, cobros)
    factura, neto, cubierto = importes["hay_factura"], importes["neto"], importes["registrado"]
    if operador:
        if (
            not factura
            and capacidad("facturacion.registrar_factura_externa")
        ):
            emision_habilitada = emision_api_habilitada()
            if emision_habilitada:
                tiene_lote_pendiente = getattr(solicitud, "tiene_envio_lote_pendiente", None)
                tiene_error_api = getattr(solicitud, "tiene_error_emision_api", None)
                tiene_error_no_api = getattr(solicitud, "tiene_error_emision_no_api", None)
                if (
                    tiene_lote_pendiente is None
                    or tiene_error_api is None
                    or tiene_error_no_api is None
                ):
                    abiertos = list(
                        ItemLoteExportacionXubio.objects.filter(
                            solicitud_id=solicitud.pk,
                            estado__in=(
                                EstadoItemLoteXubio.PENDIENTE,
                                EstadoItemLoteXubio.ERROR_EMISION,
                            ),
                        ).values_list("estado", "lote__modo")
                    )
                    tiene_lote_pendiente = any(
                        est == EstadoItemLoteXubio.PENDIENTE for est, _ in abiertos
                    )
                    tiene_error_api = any(
                        est == EstadoItemLoteXubio.ERROR_EMISION and modo == ModoLoteXubio.API
                        for est, modo in abiertos
                    )
                    tiene_error_no_api = any(
                        est == EstadoItemLoteXubio.ERROR_EMISION and modo != ModoLoteXubio.API
                        for est, modo in abiertos
                    )
            else:
                tiene_lote_pendiente = False
                tiene_error_api = False
                tiene_error_no_api = False

            if (
                emision_habilitada
                and not tiene_lote_pendiente
                and not tiene_error_api
                and not tiene_error_no_api
            ):
                acciones.append(
                    Accion(
                        "Emitir factura en Xubio",
                        reverse("facturacion:emitir_xubio", args=[solicitud.pk]),
                        "Emití el comprobante en Xubio por API y vinculalo "
                        "automáticamente con la solicitud.",
                        etiqueta_fila="Emitir en Xubio",
                    )
                )
            elif emision_habilitada and not tiene_lote_pendiente and tiene_error_api:
                acciones.append(
                    Accion(
                        "Reintentar emisión en Xubio",
                        reverse("facturacion:emitir_xubio", args=[solicitud.pk]),
                        "Reintentá la emisión del comprobante en Xubio por API "
                        "sin duplicarlo.",
                        etiqueta_fila="Reintentar en Xubio",
                    )
                )
            elif getattr(settings, "XUBIO_ENABLED", False):
                acciones.append(
                    Accion(
                        "Vincular factura desde Xubio",
                        reverse("facturacion:vincular_xubio", args=[solicitud.pk]),
                        "Buscá el comprobante emitido en Xubio para vincularlo y recuperar "
                        "su PDF automáticamente.",
                        etiqueta_fila="Vincular desde Xubio",
                    )
                )
            else:
                acciones.append(
                    Accion(
                        "Registrar factura externa",
                        reverse("facturacion:registrar_comprobante", args=[solicitud.pk]),
                        "Revisá los datos en Ver detalle y registrá el comprobante emitido.",
                    )
                )
        if capacidad("documentos.consultar_metadatos") and capacidad("documentos.revisar"):
            excluidos = respaldos_solo_rectificados(cobros) | respaldos_retirados_sin_uso(
                solicitud, cobros=cobros, eventos=eventos
            )
            for documento in (
                documentos_visibles(actor)
                .filter(tramite_base=solicitud.tramite_base, sucesor__isnull=True)
                .exclude(pk__in=excluidos)
                .prefetch_related("revisiones")
            ):
                revision = ultima_revision(documento)
                if revision is None:
                    acciones.append(
                        Accion(
                            f"Revisar {documento.get_tipo_display().lower()}",
                            reverse("documentos:revision", args=[documento.pk]),
                            f"{documento.nombre_original} · versión {documento.version}.",
                            etiqueta_fila="Revisar respaldo",
                        )
                    )
                # Observado/rechazado espera un reemplazo, no otra aprobación sugerida.
        for cobro in cobros:
            if cobro.resultado == "RECTIFICADO":
                continue
            if (
                cobro.resultado == "PENDIENTE"
                and capacidad("facturacion.verificar_cobro")
                and version_aceptada(respaldo_actual(cobro))
            ):
                acciones.append(
                    Accion(
                        "Verificar ingreso",
                        reverse("facturacion:verificar_cobro", args=[solicitud.pk, cobro.pk]),
                        f"Cotejá el movimiento de la operación {cobro.numero_operacion}.",
                    )
                )
            if puede_actualizar_respaldo(actor):
                anterior = respaldo_actual(cobro)
                revision = ultima_revision(anterior)
                if revision and revision.resultado in {"OBSERVADO", "RECHAZADO"}:
                    acciones.append(
                        Accion(
                            "Modificar cobro",
                            reverse("facturacion:corregir_cobro", args=[solicitud.pk, cobro.pk]),
                            "Vinculá un documento de respaldo válido a la operación "
                            f"{cobro.numero_operacion}.",
                        )
                    )
        if puede_actualizar_respaldo(actor):
            for comprobante in comprobantes:
                documento = respaldo_actual(comprobante)
                if documento is None:
                    continue
                revision = ultima_revision(documento)
                if (revision and revision.resultado in {"OBSERVADO", "RECHAZADO"}) or (
                    Documento.objects.filter(reemplaza=documento).exists()
                ):
                    acciones.append(
                        Accion(
                            "Modificar comprobante externo",
                            reverse(
                                "facturacion:modificar_comprobante",
                                args=[solicitud.pk, comprobante.pk],
                            ),
                            "Vinculá el documento de respaldo vigente a "
                            f"{comprobante.identificacion}.",
                            etiqueta_fila="Modificar comprobante",
                        )
                    )
        if (
            solicitud.presento_comprobante_pago
            and not cobros
            and capacidad("facturacion.registrar_cobro")
            and capacidad("documentos.incorporar")
        ):
            acciones.append(
                Accion(
                    "Registrar cobro declarado",
                    reverse("facturacion:registrar_cobro", args=[solicitud.pk]),
                    "Registrá el ingreso declarado y vinculá su documento de respaldo.",
                )
            )
        if (
            factura
            and 0 < neto <= importes["confirmado"]
            and not importes["pendiente"]
            and capacidad("facturacion.cerrar")
            and capacidad("documentos.consultar_metadatos")
        ):
            diagnostico = diagnostico_visible(actor, solicitud)
            if not diagnostico["faltas_cierre"]:
                acciones.append(
                    Accion(
                        "Ir a resolución",
                        detalle + "#resolucion",
                        "El neto está cubierto y los documentos de respaldo están aceptados.",
                    )
                )
        return acciones
    if titular and capacidad("facturacion.informar_cobro") and capacidad("documentos.incorporar"):
        from .cobros import puede_corregir_cobro

        for cobro in cobros:
            if cobro.resultado == "RECTIFICADO":
                continue
            revision = ultima_revision(respaldo_actual(cobro))
            if puede_corregir_cobro(actor, cobro) and (
                cobro.resultado == "RECHAZADO"
                or (revision and revision.resultado in {"OBSERVADO", "RECHAZADO"})
            ):
                acciones.append(
                    Accion(
                        "Modificar cobro",
                        reverse("facturacion:corregir_cobro", args=[solicitud.pk, cobro.pk]),
                        f"Revisá los datos y el documento de la operación "
                        f"{cobro.numero_operacion}.",
                    )
                )
        # No pedir un segundo ingreso cuando el existente sólo espera a Cooperadora.
        if not acciones and (
            (factura and cubierto < neto) or (solicitud.presento_comprobante_pago and not cobros)
        ):
            acciones.append(
                Accion(
                    "Informar el cobro y aportar su comprobante",
                    reverse("facturacion:registrar_cobro", args=[solicitud.pk]),
                    etiqueta_fila="Informar cobro",
                )
            )
    return acciones


def proximidad_cierre(solicitud, hoy=None):
    hoy = hoy or timezone.localdate()
    limite = hoy.replace(day=monthrange(hoy.year, hoy.month)[1] - 6)
    creacion = timezone.localdate(solicitud.fecha_presentacion)
    return hoy >= limite and creacion < limite


def solicitudes_atencion(actor, visibles, *, limite: int | None = None):
    """Lista priorizada independiente de filtros; orden estable por actualización pertinente."""
    operador = has_capability(actor, "facturacion.consultar_todas")
    eventos = EventoFacturacion.objects.filter(solicitud_id=OuterRef("pk"))
    documentos = Documento.objects.filter(tramite_base_id=OuterRef("tramite_base_id"))
    cobros = CobroExterno.objects.filter(solicitud_id=OuterRef("pk"))
    if operador:
        eventos = eventos.annotate(sujeto=Cast("actor_id", CharField())).filter(
            Q(sujeto=OuterRef("tramite_base__solicitante_actor_id"))
            | Q(actor_id__isnull=True)
        )
        documentos = documentos.annotate(sujeto=Cast("autor_id", CharField())).filter(
            Q(sujeto=OuterRef("tramite_base__solicitante_actor_id"))
            | Q(autor_id__isnull=True)
        )
        cobros = cobros.annotate(sujeto=Cast("actor_id", CharField())).filter(
            Q(sujeto=OuterRef("tramite_base__solicitante_actor_id"))
            | Q(actor_id__isnull=True)
        )
    fuentes = [
        (eventos, "fecha_hora"),
        (documentos, "fecha_incorporacion"),
        (cobros, "fecha_registro"),
    ]
    if not operador:
        fuentes += [
            (
                RevisionDocumento.objects.filter(
                    documento__tramite_base_id=OuterRef("tramite_base_id")
                ),
                "fecha",
            ),
            (ComprobanteExterno.objects.filter(solicitud_id=OuterRef("pk")), "fecha_registro"),
            (VerificacionCobro.objects.filter(cobro__solicitud_id=OuterRef("pk")), "fecha"),
            (
                RectificacionCobro.objects.filter(verificacion__cobro__solicitud_id=OuterRef("pk")),
                "fecha",
            ),
        ]
    fechas = [
        Coalesce(
            Subquery(
                q.order_by("-" + campo, "-pk").values(campo)[:1], output_field=DateTimeField()
            ),
            F("fecha_presentacion"),
        )
        for q, campo in fuentes
    ]
    cobros_pendientes = CobroExterno.objects.filter(
        solicitud_id=OuterRef("pk"),
        verificacion__isnull=True,
    )
    actualizaciones_cobro = ActualizacionRespaldo.objects.filter(
        cobro__solicitud_id=OuterRef("pk"),
        cobro__sustituido=False,
        nuevo__sucesor__isnull=True,
        nuevo__revisiones__isnull=True,
    )
    envios_lote_pendientes = ItemLoteExportacionXubio.objects.filter(
        solicitud_id=OuterRef("pk"),
        estado=EstadoItemLoteXubio.PENDIENTE,
    )
    errores_emision_api = ItemLoteExportacionXubio.objects.filter(
        solicitud_id=OuterRef("pk"),
        estado=EstadoItemLoteXubio.ERROR_EMISION,
        lote__modo=ModoLoteXubio.API,
    )
    errores_emision_no_api = ItemLoteExportacionXubio.objects.filter(
        solicitud_id=OuterRef("pk"),
        estado=EstadoItemLoteXubio.ERROR_EMISION,
    ).exclude(lote__modo=ModoLoteXubio.API)
    consulta = (
        visibles.exclude(estado="ANULADA")
        .filter(
            ~Q(estado="CERRADA")
            | Exists(cobros_pendientes)
            | Exists(actualizaciones_cobro)
        )
        .annotate(
            ultima_atencion=Greatest(*fechas),
            tiene_envio_lote_pendiente=Exists(envios_lote_pendientes),
            tiene_error_emision_api=Exists(errores_emision_api),
            tiene_error_emision_no_api=Exists(errores_emision_no_api),
        )
        .prefetch_related(
            Prefetch(
                "comprobantes",
                queryset=ComprobanteExterno.objects.select_related("documento").prefetch_related(
                    prefetch_actualizaciones_respaldo()
                ),
            ),
            Prefetch(
                "cobros",
                queryset=CobroExterno.objects.select_related(
                    "documento", "verificacion__rectificacion"
                ).prefetch_related(prefetch_actualizaciones_respaldo()),
            ),
            Prefetch(
                "eventos",
                queryset=EventoFacturacion.objects.filter(tipo_evento="CORRECCION").only(
                    "id", "solicitud_id", "tipo_evento", "snapshot_datos"
                ),
                to_attr="eventos_correccion",
            ),
        )
        .order_by("-ultima_atencion", "-pk")
    )
    tarjetas = []
    for solicitud in consulta.iterator(chunk_size=25):
        acciones = acciones_inmediatas(actor, solicitud)
        if acciones:
            tarjetas.append(
                dict(
                    solicitud=solicitud,
                    accion=acciones[0],
                    fecha=solicitud.ultima_atencion,
                    cierre_mes=not operador and proximidad_cierre(solicitud),
                )
            )
            if limite is not None and len(tarjetas) == limite:
                break
    return tarjetas
