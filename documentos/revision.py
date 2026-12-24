"""Revisión autorizada y serializada por versión, con historial append-only."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from comunes.models import Circuito
from identidad.services import has_capability

from .acceso import bloquear_facturacion_abierta, documentos_visibles
from .models import Documento, RevisionDocumento
from .services import bloquear_serie, obtener


class ConflictoRevision(Exception):
    """La versión fue reemplazada o alguien ya revisó el documento."""


def ultima_revision(documento):
    return documento.revisiones.order_by("-id").first()


def estado_revision_vigente(documento):
    if Documento.objects.filter(reemplaza=documento).exists():
        return "REEMPLAZADO"
    revision = ultima_revision(documento)
    return revision.resultado if revision else "PENDIENTE"


def version_aceptada(documento):
    """Conformidad de la versión vigente; el circuito decide qué pendiente satisface."""
    return estado_revision_vigente(documento) == RevisionDocumento.Resultado.ACEPTADO


def consultar_revision(*, actor, documento_id):
    documento = obtener(
        actor=actor, documento_id=documento_id, capacidad="documentos.consultar_metadatos"
    )
    return documento, documento.revisiones.select_related("documento__tramite_base").all()


def revisar(*, actor, documento_id, resultado, motivo, revision_esperada):
    # La autoridad de revisar es independiente de lectura, aporte y pago.
    if not has_capability(actor, "documentos.revisar"):
        raise PermissionDenied("No tenés permiso para revisar documentos.")
    documento = obtener(
        actor=actor, documento_id=documento_id, capacidad="documentos.consultar_metadatos"
    )
    if resultado not in RevisionDocumento.Resultado.values:
        raise ValidationError("Resultado de revisión inválido.")
    if not isinstance(motivo, str) or len(motivo) > 2000 or "\x00" in motivo:
        raise ValidationError("El motivo debe ser texto de hasta 2000 caracteres.")
    motivo = motivo.strip()
    if resultado != RevisionDocumento.Resultado.ACEPTADO and not motivo:
        raise ValidationError("Indicá un motivo para observar o rechazar.")
    if type(revision_esperada) is not int or revision_esperada < 0:
        raise ValidationError("Recargá la página para obtener una revisión válida.")
    with transaction.atomic():
        # Facturación se serializa con cierre antes de tomar la raíz; gastos conserva su orden.
        bloquear_facturacion_abierta(
            documento.tramite_base,
            permitir_cerrada=(
                documento.tramite_base.circuito == Circuito.FACTURACION
                and documento.tipo == Documento.Tipo.COMPROBANTE_COBRO
            ),
        )
        bloquear_serie(documento)
        if not documentos_visibles(actor).filter(pk=documento.pk).exists():
            from .acceso import DocumentoNoVisible

            raise DocumentoNoVisible("Documento inexistente o no visible.")
        actual = ultima_revision(documento)
        if Documento.objects.filter(reemplaza=documento).exists():
            raise ConflictoRevision("El documento cambió. Recargá la página.")
        if (
            documento.tramite_base.circuito == Circuito.FACTURACION
            and documento.tipo == Documento.Tipo.COMPROBANTE_COBRO
        ):
            from facturacion.models import SolicitudFacturacion
            from facturacion.seguimiento import documento_retirado_sin_uso

            solicitud = SolicitudFacturacion.objects.only(
                "pk", "tramite_base_id", "documento_comprobante_inicial_id"
            ).get(tramite_base_id=documento.tramite_base_id)
            if documento_retirado_sin_uso(solicitud, documento, refrescar=True):
                raise ConflictoRevision(
                    "Este respaldo inicial fue retirado y se conserva sólo como "
                    "evidencia histórica."
                )
        if (actual.pk if actual else 0) != revision_esperada:
            raise ConflictoRevision("El documento cambió. Recargá la página.")
        if actual and actual.resultado == resultado and actual.motivo == motivo:
            raise ConflictoRevision("Ese resultado ya está registrado.")
        # La revisión es también el hecho de historial: una sola escritura atómica.
        revision = RevisionDocumento.objects.create(
            documento=documento, resultado=resultado, motivo=motivo, actor_id=actor.subject_id
        )
        if (
            documento.tipo == Documento.Tipo.FACTURA_PROVEEDOR
            and resultado == RevisionDocumento.Resultado.OBSERVADO
            and documento.solicitud_gasto_id is not None
            and (
                actual is None
                or actual.resultado != RevisionDocumento.Resultado.OBSERVADO
            )
        ):
            from avisos.services import programar_aviso_factura_observada

            programar_aviso_factura_observada(revision.pk)
        elif (
            documento.tramite_base.circuito == Circuito.FACTURACION
            and documento.tipo == Documento.Tipo.COMPROBANTE_COBRO
            and resultado
            in {
                RevisionDocumento.Resultado.OBSERVADO,
                RevisionDocumento.Resultado.RECHAZADO,
            }
            and documento.tramite_base.solicitante_actor_id.startswith("evento:")
        ):
            from facturacion.models import SolicitudFacturacion
            from facturacion.seguimiento_eventos import (
                notificar_rechazo_cobro_evento_externo,
            )

            solicitud_ext = (
                SolicitudFacturacion.objects.select_related("tramite_base")
                .filter(tramite_base_id=documento.tramite_base_id)
                .first()
            )
            if solicitud_ext is not None:
                notificar_rechazo_cobro_evento_externo(
                    solicitud=solicitud_ext,
                    motivo=motivo,
                    actor_id=actor.subject_id,
                    origen_rechazo=(
                        "respaldo_observado"
                        if resultado == RevisionDocumento.Resultado.OBSERVADO
                        else "respaldo_rechazado"
                    ),
                    contexto_extra={"nombre_documento": documento.nombre_original},
                )
        return revision
