"""Proyección documental de Gastos para detalle y revisión.

Reutiliza la consulta autorizada de documentos y los hechos inmutables de
revisión. No registra revisiones, no modifica pagos ni trámites y no expone
referencias internas de versión, serie, archivo o hash.
"""

from dataclasses import dataclass
from datetime import datetime

from django.db.models import Exists, OuterRef, Prefetch, Q, Subquery

from comunes.contracts import EventoHistorialDTO
from comunes.models import Circuito
from documentos.acceso import (
    adjuntos_gastos_visibles,
    documentos_visibles,
    puede_consultar_adjuntos_gastos,
)
from documentos.models import Documento, RevisionDocumento
from gastos.auth import has_capability
from gastos.models import CierreGasto, EstadoSolicitud, SolicitudGasto, TipoFlujoGasto
from identidad.services import Actor

CAPACIDAD_CONSULTA_DOCUMENTAL = "documentos.consultar_metadatos"
TIPO_EVENTO_APORTE = "aporte_documental"


@dataclass(frozen=True, slots=True)
class RevisionDocumentalProyectada:
    resultado: str
    resultado_mostrado: str
    motivo: str
    actor_id: int
    fecha: datetime


@dataclass(frozen=True, slots=True)
class VersionDocumentalProyectada:
    documento_id: int
    tipo: str
    tipo_mostrado: str
    nombre: str
    version: int
    actor_id: int
    fecha_incorporacion: datetime
    vigente: bool
    revisiones: tuple[RevisionDocumentalProyectada, ...]

    @property
    def revision_actual(self) -> RevisionDocumentalProyectada | None:
        return self.revisiones[-1] if self.revisiones else None


@dataclass(frozen=True, slots=True)
class ProyeccionDocumental:
    versiones: tuple[VersionDocumentalProyectada, ...]
    eventos: tuple[EventoHistorialDTO, ...]


TIPOS_RESPALDO_COMERCIAL = (
    Documento.Tipo.FACTURA_PROVEEDOR,
    Documento.Tipo.PRESUPUESTO_PROFORMA,
    Documento.Tipo.TICKET_NO_FISCAL,
)


def condicion_revision_documental_pendiente(actor: Actor) -> Q | None:
    """Identifica gastos abiertos con algún respaldo vigente aún sin dictamen."""
    if not (
        has_capability(actor, "documentos.revisar")
        and has_capability(actor, CAPACIDAD_CONSULTA_DOCUMENTAL)
        and (
            has_capability(actor, "gastos.consultar_todas")
            or has_capability(actor, "gastos.consultar_propias")
        )
    ):
        return None
    revisiones = RevisionDocumento.objects.filter(documento_id=OuterRef("pk"))
    respaldos_pendientes = documentos_visibles(actor).filter(
        solicitud_gasto_id=OuterRef("pk"),
        tramite_base__circuito=Circuito.GASTO,
        tipo__in=TIPOS_RESPALDO_COMERCIAL,
        sucesor__isnull=True,
    ).filter(~Exists(revisiones))
    return (
        Q(cierre__isnull=True)
        & ~Q(estado=EstadoSolicitud.RECHAZADA)
        & Q(Exists(respaldos_pendientes))
    )


@dataclass(frozen=True, slots=True)
class EstadoRespaldoReintegro:
    """Estado de la factura de proveedor vigente en una solicitud de reintegro."""

    estado: str
    documento_id: int | None
    valido_para_subsanar: bool
    etiqueta_estado: str
    mensaje_ayuda: str
    mensaje_error: str


def evaluar_respaldo_vigente_reintegro(
    solicitud: SolicitudGasto, *, bloquear: bool = False
) -> EstadoRespaldoReintegro:
    """Distingue estado documental de la factura del proveedor en un reintegro.

    Nunca trata una versión reemplazada (`sucesor__isnull=False`) como vigente ni
    asimila una factura pendiente de revisión a una factura rechazada.
    """
    ids_pago = _ids_vinculados_pago(solicitud.pk)
    base_qs = Documento.objects.filter(
        Q(solicitud_gasto_id=solicitud.pk)
        | Q(solicitud_gasto_id__isnull=True, tramite_base_id=solicitud.tramite_base_id),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
    )
    if ids_pago:
        base_qs = base_qs.exclude(pk__in=ids_pago)

    if bloquear:
        from documentos.services import bloquear_serie

        series_vistas: set[str] = set()
        for doc in sorted(base_qs.only("pk", "serie"), key=lambda d: str(d.serie)):
            serie_str = str(doc.serie)
            if serie_str not in series_vistas:
                series_vistas.add(serie_str)
                bloquear_serie(doc)

    docs = list(
        base_qs.annotate(
            reemplazada=Exists(Documento.objects.filter(reemplaza=OuterRef("pk")))
        )
        .prefetch_related(
            Prefetch(
                "revisiones",
                queryset=RevisionDocumento.objects.order_by("fecha", "id"),
                to_attr="revisiones_ordenadas",
            )
        )
        .order_by("fecha_incorporacion", "pk")
    )

    if not docs:
        return EstadoRespaldoReintegro(
            estado="ausente",
            documento_id=None,
            valido_para_subsanar=False,
            etiqueta_estado="Sin factura del proveedor",
            mensaje_ayuda=(
                "Este reintegro todavía no tiene una factura del proveedor vigente. "
                "Cargala desde Respaldo comercial en el detalle antes de reenviar."
            ),
            mensaje_error=(
                "Este reintegro no tiene una factura del proveedor vigente. "
                "Cargá la factura desde Respaldo comercial en el detalle antes de reenviar."
            ),
        )

    vigentes = [doc for doc in docs if not doc.reemplazada]
    if not vigentes:
        return EstadoRespaldoReintegro(
            estado="reemplazada",
            documento_id=None,
            valido_para_subsanar=False,
            etiqueta_estado="Factura anterior reemplazada",
            mensaje_ayuda=(
                "Las versiones anteriores de la factura fueron reemplazadas y no hay una "
                "factura vigente. Cargá una factura vigente desde Respaldo comercial."
            ),
            mensaje_error=(
                "No hay una factura del proveedor vigente para este reintegro. "
                "Cargá una factura vigente desde Respaldo comercial antes de reenviar."
            ),
        )

    aceptada = None
    pendiente = None
    observada = None
    rechazada = None
    for doc in reversed(vigentes):
        revs = getattr(doc, "revisiones_ordenadas", ())
        if not revs:
            pendiente = pendiente or doc
            continue
        resultado = revs[-1].resultado
        if resultado == RevisionDocumento.Resultado.ACEPTADO:
            aceptada = aceptada or doc
        elif resultado == RevisionDocumento.Resultado.OBSERVADO:
            observada = observada or doc
        elif resultado == RevisionDocumento.Resultado.RECHAZADO:
            rechazada = rechazada or doc

    if aceptada is not None:
        return EstadoRespaldoReintegro(
            estado="aceptada",
            documento_id=aceptada.pk,
            valido_para_subsanar=True,
            etiqueta_estado="Aceptada",
            mensaje_ayuda=(
                "Ya tenés una factura del proveedor vigente aceptada. "
                "No necesitás volver a subirla para corregir otros datos."
            ),
            mensaje_error="",
        )
    if pendiente is not None:
        return EstadoRespaldoReintegro(
            estado="pendiente_revision",
            documento_id=pendiente.pk,
            valido_para_subsanar=True,
            etiqueta_estado="Pendiente de revisión",
            mensaje_ayuda=(
                "Ya tenés una factura del proveedor vigente pendiente de revisión. "
                "No necesitás volver a subirla para corregir otros datos."
            ),
            mensaje_error="",
        )
    if observada is not None:
        return EstadoRespaldoReintegro(
            estado="observada",
            documento_id=observada.pk,
            valido_para_subsanar=False,
            etiqueta_estado="Observada",
            mensaje_ayuda=(
                "La factura del proveedor vigente fue observada. Reemplazala desde "
                "Respaldo comercial en el detalle antes de reenviar la solicitud."
            ),
            mensaje_error=(
                "La factura del proveedor vigente fue observada. Reemplazala desde "
                "Respaldo comercial en el detalle antes de reenviar la solicitud."
            ),
        )
    return EstadoRespaldoReintegro(
        estado="rechazada",
        documento_id=rechazada.pk if rechazada is not None else vigentes[-1].pk,
        valido_para_subsanar=False,
        etiqueta_estado="Rechazada",
        mensaje_ayuda=(
            "La factura del proveedor vigente fue rechazada. Reemplazala desde "
            "Respaldo comercial en el detalle antes de reenviar la solicitud."
        ),
        mensaje_error=(
            "La factura del proveedor vigente fue rechazada. Reemplazala desde "
            "Respaldo comercial en el detalle antes de reenviar la solicitud."
        ),
    )


def respaldos_comerciales_posteriores(
    actor: Actor, solicitud: SolicitudGasto, fecha_observacion: datetime
) -> tuple[Documento, ...]:
    """Devuelve respaldos comerciales vigentes posteriores a la observación.

    En ``REINTEGRO`` admite exclusivamente ``FACTURA_PROVEEDOR`` vigente pendiente o
    aceptada. En ``COMPRA_DIRECTA`` conserva el criterio vigente: presupuesto/proforma,
    factura o ticket comercial vigente posterior a la observación.
    """
    qs = documentos_visibles(actor).filter(
        tramite_base_id=solicitud.tramite_base_id,
        fecha_incorporacion__gt=fecha_observacion,
        sucesor__isnull=True,
    )
    if solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO:
        ultima_revision = RevisionDocumento.objects.filter(
            documento_id=OuterRef("pk")
        ).order_by("-id")
        qs = (
            qs.filter(tipo=Documento.Tipo.FACTURA_PROVEEDOR)
            .alias(ultimo_resultado=Subquery(ultima_revision.values("resultado")[:1]))
            .filter(
                Q(ultimo_resultado__isnull=True)
                | Q(ultimo_resultado=RevisionDocumento.Resultado.ACEPTADO)
            )
        )
    else:
        qs = qs.filter(tipo__in=TIPOS_RESPALDO_COMERCIAL)
    return tuple(qs.order_by("fecha_incorporacion", "pk"))


def hay_respaldo_comercial_posterior(
    actor: Actor, solicitud: SolicitudGasto, fecha_observacion: datetime
) -> bool:
    """Comprueba la incorporación de una versión comercial vigente tras la observación."""
    return bool(respaldos_comerciales_posteriores(actor, solicitud, fecha_observacion))


def proyectar_archivos_repetidos(
    actor: Actor | None, documento: Documento
) -> tuple[tuple[int, ...], bool]:
    """Proyecta solicitudes con un respaldo comercial de idéntico contenido.

    El documento de origen ya fue autorizado por la vista de revisión. Sólo
    considera respaldos comerciales vigentes de Gastos y devuelve como máximo
    tres solicitudes, junto con la marca de que existe al menos una cuarta.
    No excluye solicitudes cerradas: el contenido idéntico sigue siendo una
    coincidencia.
    """
    if (
        documento.tipo not in TIPOS_RESPALDO_COMERCIAL
        or documento.solicitud_gasto_id is None
        or not documento.sha256
        or documento.tramite_base.circuito != Circuito.GASTO
    ):
        return (), False

    ids_solicitudes = tuple(
        documentos_visibles(actor)
        .filter(
            sha256=documento.sha256,
            tramite_base__circuito=Circuito.GASTO,
            tipo__in=TIPOS_RESPALDO_COMERCIAL,
            sucesor__isnull=True,
        )
        .exclude(solicitud_gasto_id=documento.solicitud_gasto_id)
        .order_by("-solicitud_gasto_id")
        .values_list("solicitud_gasto_id", flat=True)
        .distinct()[:4]
    )
    return ids_solicitudes[:3], len(ids_solicitudes) > 3


@dataclass(frozen=True, slots=True)
class RespaldoTitularProyectado:
    documento_id: int
    tipo: str
    tipo_mostrado: str
    nombre: str
    fecha: datetime
    estado_revision: str
    resultado: str | None
    motivo: str | None
    puede_reemplazar: bool = False
    version: int = 1


def _proyectar_revision(revision: RevisionDocumento) -> RevisionDocumentalProyectada:
    return RevisionDocumentalProyectada(
        resultado=revision.resultado,
        resultado_mostrado=revision.get_resultado_display(),
        motivo=revision.motivo,
        actor_id=revision.actor_id,
        fecha=revision.fecha,
    )


def _evento_aporte(documento: Documento) -> EventoHistorialDTO:
    detalle = (
        f"{documento.get_tipo_display()} — {documento.nombre_original} — "
        f"versión {documento.version}."
    )
    return EventoHistorialDTO(
        evento_id=documento.pk,
        tramite_ref=f"gastos:{documento.solicitud_gasto_id}",
        tipo_evento=TIPO_EVENTO_APORTE,
        actor_id=str(documento.autor_id),
        fecha_hora=documento.fecha_incorporacion,
        estado_resultante="APORTADO",
        motivo_o_detalle=detalle,
    )


def _ids_vinculados_pago(gasto_pk: int) -> set[int]:
    ids: set[int] = set()
    from gastos.models import PagoExterno

    pago = (
        PagoExterno.objects.filter(solicitud_id=gasto_pk)
        .select_related("original")
        .prefetch_related("cambios")
        .first()
    )
    if pago is not None:
        if pago.comprobante_bancario_id:
            ids.add(pago.comprobante_bancario_id)
        if pago.constancia_atp_id:
            ids.add(pago.constancia_atp_id)
        original = getattr(pago, "original", None)
        if original is not None:
            if original.comprobante_bancario_id:
                ids.add(original.comprobante_bancario_id)
            if original.constancia_atp_id:
                ids.add(original.constancia_atp_id)
        for cambio in pago.cambios.all():
            if cambio.documento_anterior_id:
                ids.add(cambio.documento_anterior_id)
            if cambio.documento_nuevo_id:
                ids.add(cambio.documento_nuevo_id)
    return ids


def proyectar_documentos(
    actor: Actor | None, gasto: SolicitudGasto, *, incluir_lectura_gastos: bool = False
) -> ProyeccionDocumental | None:
    """Proyecta versiones con revisiones según la capacidad del actor.

    El detalle puede pedir la lectura acotada de adjuntos. En ese caso la
    proyección contiene versiones visibles, sin hechos ni motivos de revisión.
    """
    puede_ver_metadatos = has_capability(actor, CAPACIDAD_CONSULTA_DOCUMENTAL)
    if puede_ver_metadatos:
        qs = documentos_visibles(actor)
    elif incluir_lectura_gastos and puede_consultar_adjuntos_gastos(actor):
        qs = adjuntos_gastos_visibles(actor)
    else:
        return None

    ids_vinculados_pago = _ids_vinculados_pago(gasto.pk)
    qs = qs.filter(solicitud_gasto_id=gasto.pk)
    if ids_vinculados_pago:
        qs = qs.exclude(pk__in=ids_vinculados_pago)

    qs = qs.annotate(
        reemplazada=Exists(Documento.objects.filter(reemplaza=OuterRef("pk")))
    ).order_by("fecha_incorporacion", "pk")
    if puede_ver_metadatos:
        qs = qs.prefetch_related(
            Prefetch(
                "revisiones",
                queryset=RevisionDocumento.objects.select_related(
                    "documento__tramite_base"
                ).order_by("fecha", "id"),
                to_attr="revisiones_proyectadas",
            )
        )

    versiones: list[VersionDocumentalProyectada] = []
    eventos: list[EventoHistorialDTO] = []
    for documento in qs:
        revisiones = documento.revisiones_proyectadas if puede_ver_metadatos else ()
        versiones.append(
            VersionDocumentalProyectada(
                documento_id=documento.pk,
                tipo=documento.tipo,
                tipo_mostrado=documento.get_tipo_display(),
                nombre=documento.nombre_original,
                version=documento.version,
                actor_id=documento.autor_id,
                fecha_incorporacion=documento.fecha_incorporacion,
                vigente=not documento.reemplazada,
                revisiones=tuple(_proyectar_revision(revision) for revision in revisiones),
            )
        )
        if puede_ver_metadatos:
            eventos.append(_evento_aporte(documento))
            eventos.extend(revision.como_historial() for revision in revisiones)

    return ProyeccionDocumental(tuple(versiones), tuple(eventos))


def proyectar_respaldos_titular(
    actor: Actor | None, gasto: SolicitudGasto
) -> list[RespaldoTitularProyectado] | None:
    """Proyecta metadatos mínimos de respaldos comerciales vigentes para su titular.

    Autoriza únicamente la titularidad del gasto y la consulta en documentos_visibles.
    Sólo incluye FACTURA_PROVEEDOR, PRESUPUESTO_PROFORMA y TICKET_NO_FISCAL.
    Metadatos mínimos: tipo, nombre, fecha, estado de última revisión y motivo
    cuando la versión fue observada o rechazada. No expone historial, revisiones
    previas, enlaces de descarga ni referencias internas.
    Devuelve None si no aplica, o una lista (vacía si no tiene documentos).
    """
    if actor is None or getattr(actor, "subject_id", None) != gasto.solicitante_id:
        return None

    ids_vinculados_pago = _ids_vinculados_pago(gasto.pk)

    qs = (
        documentos_visibles(actor)
        .filter(
            solicitud_gasto_id=gasto.pk,
            tipo__in=TIPOS_RESPALDO_COMERCIAL,
        )
    )
    if ids_vinculados_pago:
        qs = qs.exclude(pk__in=ids_vinculados_pago)

    documentos = list(
        qs.annotate(
            reemplazada=Exists(Documento.objects.filter(reemplaza=OuterRef("pk")))
        )
        .filter(reemplazada=False)
        .prefetch_related(
            Prefetch(
                "revisiones",
                queryset=RevisionDocumento.objects.order_by("fecha", "id"),
                to_attr="revisiones_proyectadas",
            )
        )
        .order_by("fecha_incorporacion", "pk")
    )

    puede_incorporar = (
        has_capability(actor, "documentos.incorporar")
        and gasto.estado != EstadoSolicitud.RECHAZADA
        and not CierreGasto.objects.filter(solicitud_id=gasto.pk).exists()
    )
    respaldos: list[RespaldoTitularProyectado] = []
    for doc in documentos:
        revisiones = getattr(doc, "revisiones_proyectadas", ())
        if revisiones:
            ultima = revisiones[-1]
            resultado = ultima.resultado
            estado_revision = ultima.get_resultado_display()
            motivo = (
                ultima.motivo
                if ultima.resultado
                in (
                    RevisionDocumento.Resultado.OBSERVADO,
                    RevisionDocumento.Resultado.RECHAZADO,
                )
                else None
            )
        else:
            resultado = None
            estado_revision = "Pendiente de revisión"
            motivo = None

        puede_reemplazar = bool(
            puede_incorporar
            and doc.autor_id == actor.subject_id
            and doc.procedencia == Documento.Procedencia.SOLICITANTE
            and doc.procedencia != Documento.Procedencia.INTERNO_COOPERADORA
            and resultado
            in (
                RevisionDocumento.Resultado.OBSERVADO,
                RevisionDocumento.Resultado.RECHAZADO,
            )
            and doc.tipo in TIPOS_RESPALDO_COMERCIAL
        )

        respaldos.append(
            RespaldoTitularProyectado(
                documento_id=doc.pk,
                tipo=doc.tipo,
                tipo_mostrado=doc.get_tipo_display(),
                nombre=doc.nombre_original,
                fecha=doc.fecha_incorporacion,
                estado_revision=estado_revision,
                resultado=resultado,
                motivo=motivo,
                puede_reemplazar=puede_reemplazar,
                version=doc.version,
            )
        )

    return respaldos


def obtener_versiones_reemplazables_titular(
    actor: Actor | None,
    gasto: SolicitudGasto,
    combinaciones: dict[str, tuple[str, ...]],
) -> tuple[VersionDocumentalProyectada, ...]:
    """Obtiene opciones de reemplazo para versiones observadas o rechazadas del titular.

    Excluye archivos aportados por Cooperadora, versiones aceptadas o pendientes,
    versiones ya reemplazadas y tipos no permitidos por combinaciones actuales
    para el actor.
    """
    if actor is None or getattr(actor, "subject_id", None) != gasto.solicitante_id:
        return ()
    if not has_capability(actor, "documentos.incorporar"):
        return ()

    ids_vinculados_pago = _ids_vinculados_pago(gasto.pk)

    qs = (
        documentos_visibles(actor)
        .filter(
            solicitud_gasto_id=gasto.pk,
            autor_id=actor.subject_id,
            procedencia=Documento.Procedencia.SOLICITANTE,
            tipo__in=tuple(combinaciones),
        )
        .exclude(procedencia=Documento.Procedencia.INTERNO_COOPERADORA)
    )
    if ids_vinculados_pago:
        qs = qs.exclude(pk__in=ids_vinculados_pago)

    documentos = list(
        qs.annotate(
            reemplazada=Exists(Documento.objects.filter(reemplaza=OuterRef("pk")))
        )
        .filter(reemplazada=False)
        .prefetch_related(
            Prefetch(
                "revisiones",
                queryset=RevisionDocumento.objects.order_by("fecha", "id"),
                to_attr="revisiones_proyectadas",
            )
        )
        .order_by("fecha_incorporacion", "pk")
    )

    versiones: list[VersionDocumentalProyectada] = []
    for doc in documentos:
        revs = getattr(doc, "revisiones_proyectadas", ())
        if not revs:
            continue
        ultima = revs[-1]
        if ultima.resultado not in (
            RevisionDocumento.Resultado.OBSERVADO,
            RevisionDocumento.Resultado.RECHAZADO,
        ):
            continue

        rev_proyectada = RevisionDocumentalProyectada(
            resultado=ultima.resultado,
            resultado_mostrado=ultima.get_resultado_display(),
            motivo=ultima.motivo,
            actor_id=ultima.actor_id,
            fecha=ultima.fecha,
        )
        versiones.append(
            VersionDocumentalProyectada(
                documento_id=doc.pk,
                tipo=doc.tipo,
                tipo_mostrado=doc.get_tipo_display(),
                nombre=doc.nombre_original,
                version=doc.version,
                actor_id=doc.autor_id,
                fecha_incorporacion=doc.fecha_incorporacion,
                vigente=True,
                revisiones=(rev_proyectada,),
            )
        )

    return tuple(versiones)
