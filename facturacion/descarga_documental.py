"""Paquete de respaldos vigentes de las solicitudes de facturación del período."""

import csv
import io
from datetime import timedelta
from tempfile import SpooledTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

from django.core.exceptions import PermissionDenied
from django.db.models import BigIntegerField, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce, TruncDate

from documentos.acceso import documentos_visibles
from documentos.models import Documento
from documentos.services import almacenamiento
from identidad.services import has_capability

from .consultas import solicitudes_presentadas_entre
from .models import (
    ActualizacionRespaldo,
    CobroExterno,
    ComprobanteExterno,
    EstadoSolicitudFacturacion,
)

MAX_DOCUMENTOS = 1000
MAX_BYTES = 100 * 1024 * 1024
MAX_BYTES_EN_MEMORIA = 10 * 1024 * 1024
EXTENSIONES = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png"}
TIPOS_RESPALDO = (
    Documento.Tipo.ANEXO_SOLICITUD,
    Documento.Tipo.FACTURA_EMITIDA_XUBIO,
    Documento.Tipo.NOTA_CREDITO_XUBIO,
    Documento.Tipo.NOTA_DEBITO_XUBIO,
    Documento.Tipo.COMPROBANTE_COBRO,
)


class DescargaDocumentalError(Exception):
    """El período no se puede entregar como un paquete completo."""


def puede_descargar_documentacion(actor):
    return has_capability(actor, "facturacion.consultar_todas") and has_capability(
        actor, "documentos.recuperar_contenido"
    )


def _respaldos_actuales(registros, relacion):
    ultima_version = (
        ActualizacionRespaldo.objects.filter(**{f"{relacion}_id": OuterRef("pk")})
        .order_by("-pk")
        .values("nuevo_id")[:1]
    )
    return registros.order_by().annotate(
        respaldo_id=Coalesce(
            Subquery(ultima_version), F("documento_id"), output_field=BigIntegerField(),
        )
    ).values("respaldo_id")


def _documentos_del_periodo(actor, inicio, fin):
    solicitudes = solicitudes_presentadas_entre(inicio, fin).exclude(
        estado=EstadoSolicitudFacturacion.ANULADA,
    )
    comprobantes = ComprobanteExterno.objects.filter(solicitud__in=solicitudes)
    cobros = CobroExterno.objects.filter(
        solicitud__in=solicitudes, verificacion__rectificacion__isnull=True,
    )
    return (
        documentos_visibles(actor)
        .filter(tramite_base__solicitud_facturacion__in=solicitudes, tipo__in=TIPOS_RESPALDO)
        .filter(
            Q(tipo=Documento.Tipo.ANEXO_SOLICITUD, sucesor__isnull=True)
            | Q(pk=F("tramite_base__solicitud_facturacion__documento_comprobante_inicial_id"))
            | Q(pk__in=_respaldos_actuales(comprobantes, "comprobante"))
            | Q(pk__in=_respaldos_actuales(cobros, "cobro"))
        )
        .order_by("tramite_base__numero_publico", "pk")
        .values_list(
            "tramite_base__numero_publico",
            TruncDate("tramite_base__solicitud_facturacion__fecha_presentacion"),
            "pk", "tipo", "version", "formato", "archivo", "tamano",
        )
    )


def validar_periodo_documental(desde, hasta):
    if not (2000 <= desde.year <= hasta.year <= 2100 and 0 <= (hasta - desde).days <= 365):
        raise DescargaDocumentalError("Elegí un rango de hasta 366 días entre 2000 y 2100.")


def generar_zip_documentacion(actor, *, desde, hasta):
    if not puede_descargar_documentacion(actor):
        raise PermissionDenied("Necesitás consulta global de Facturación y descarga documental.")
    validar_periodo_documental(desde, hasta)
    consulta = _documentos_del_periodo(actor, desde, hasta + timedelta(days=1))
    documentos = list(consulta[:MAX_DOCUMENTOS + 1])
    if not documentos:
        raise DescargaDocumentalError("No hay documentación para las fechas seleccionadas.")
    if len(documentos) > MAX_DOCUMENTOS:
        raise DescargaDocumentalError("El período supera los 1.000 documentos. Acotá las fechas.")
    if sum(fila[-1] for fila in documentos) > MAX_BYTES:
        raise DescargaDocumentalError("El paquete supera los 100 MiB. Acotá las fechas.")

    indice = io.StringIO()
    escritor = csv.writer(indice, delimiter=";", lineterminator="\r\n")
    escritor.writerow(["solicitud", "fecha_presentacion", "tipo", "version", "archivo"])
    storage = almacenamiento()
    archivo_zip = SpooledTemporaryFile(max_size=MAX_BYTES_EN_MEMORIA, mode="w+b")
    bytes_leidos = 0
    try:
        with ZipFile(archivo_zip, "w") as paquete:
            for numero, fecha, pk, tipo, version, formato, ruta, tamano in documentos:
                extension = EXTENSIONES.get(formato, "bin")
                nombre = f"solicitud_{numero}/{tipo.lower()}_{pk}_v{version}.{extension}"
                bytes_previos = bytes_leidos
                with storage.open(ruta, "rb") as origen, paquete.open(nombre, "w") as destino:
                    while fragmento := origen.read(65536):
                        bytes_leidos += len(fragmento)
                        if bytes_leidos > MAX_BYTES:
                            raise DescargaDocumentalError(
                                "El paquete supera los 100 MiB. Acotá las fechas."
                            )
                        destino.write(fragmento)
                if bytes_leidos - bytes_previos != tamano:
                    raise DescargaDocumentalError(
                        "Un archivo tiene un tamaño inesperado. Volvé a intentar la descarga."
                    )
                escritor.writerow([numero, fecha.isoformat(), tipo, version, nombre])
            paquete.writestr("indice.csv", indice.getvalue().encode("utf-8-sig"), ZIP_DEFLATED)
        archivo_zip.seek(0)
    except OSError as exc:
        archivo_zip.close()
        raise DescargaDocumentalError(
            "No se pudo leer toda la documentación. Volvé a intentar la descarga."
        ) from exc
    except Exception:
        archivo_zip.close()
        raise
    return archivo_zip, f"documentacion_facturacion_{desde.isoformat()}_{hasta.isoformat()}.zip"
