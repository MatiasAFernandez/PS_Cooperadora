"""Armado de paquetes ZIP documentales desde la bandeja de gastos (incluye impagas)."""

from __future__ import annotations

import csv
import io
from collections.abc import Collection
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from django.core.exceptions import PermissionDenied, SuspiciousFileOperation
from django.db.models import Q
from django.utils import timezone

from documentos.acceso import documentos_visibles
from documentos.models import Documento, RevisionDocumento
from documentos.services import DocumentoNoVisible, almacenamiento, obtener_archivo
from gastos.auth import has_capability
from gastos.forms import parse_pk_positivo_ascii
from gastos.models import EstadoSolicitud
from gastos.queries import visible_expenses
from gastos.rendicion_mensual import (
    CAT_ATP,
    CAT_BANCO,
    MAX_BYTES_RENDICION,
    SPOOL_MAX_MEM_BYTES,
    TIPOS_RESPALDO_RENDICION,
    _categoria_documento_respaldo,
    _nombre_archivo_base,
    _nombre_solicitante,
    _proveedores_por_solicitud,
    _ruta_unica,
    _segmento_carpeta_seguro,
    _ultima_revision,
    puede_descargar_rendicion_mensual,
    sanitizar_celda_csv,
)

MAX_SOLICITUDES_ZIP_BANDEJA = 250
MAX_DOCUMENTOS_ZIP_BANDEJA = 1000
MAX_BYTES_ZIP_BANDEJA = MAX_BYTES_RENDICION

MODO_ZIP_SELECCIONADAS = "seleccionadas"
MODO_ZIP_FILTRADAS = "filtradas"
MODOS_ZIP_BANDEJA = frozenset({MODO_ZIP_SELECCIONADAS, MODO_ZIP_FILTRADAS})


class ZipDocumentalBandejaError(Exception):
    """Error controlado al armar el ZIP documental desde la bandeja de gastos."""


def parsear_ids_seleccionados(valores: Collection[Any]) -> list[int]:
    """Extrae PKs positivos ASCII únicos preservando orden y descartando entradas inválidas."""
    ids: list[int] = []
    vistos: set[int] = set()
    for valor in valores:
        pk = parse_pk_positivo_ascii(valor)
        if pk is not None and pk not in vistos:
            vistos.add(pk)
            ids.append(pk)
    return ids


def _exigir_permisos_zip_bandeja(actor: Any) -> None:
    if not puede_descargar_rendicion_mensual(actor):
        raise PermissionDenied(
            "Necesitás permisos de consulta global de Gastos y recuperación de documentos "
            "para descargar paquetes documentales."
        )


def _estado_visible_solicitud(solicitud: Any, pago: Any) -> str:
    if solicitud.estado == EstadoSolicitud.ACEPTADA and pago is not None:
        return "Pagada"
    return solicitud.get_estado_display()


def generar_zip_documental_bandeja(
    actor: Any,
    solicitudes_qs: Any,
    *,
    modo: str = MODO_ZIP_SELECCIONADAS,
) -> tuple[SpooledTemporaryFile, str]:
    """Genera un ZIP documental por solicitudes (una carpeta por solicitud + indice.csv).

    Incluye solicitudes incluso sin pago registrado. Todos los trámites se intersectan
    con `visible_expenses(actor)` y todos los documentos se resuelven estrictamente
    mediante `documentos_visibles(actor)` y `obtener_archivo()`.
    """
    _exigir_permisos_zip_bandeja(actor)
    if modo not in MODOS_ZIP_BANDEJA:
        raise ZipDocumentalBandejaError("Indicá un modo válido de descarga documental.")

    solicitudes_autorizadas = solicitudes_qs.filter(
        pk__in=visible_expenses(actor).values("pk")
    ).select_related(
        "centro_costo",
        "solicitante",
        "pago_externo",
        "cierre",
    ).order_by("id")

    solicitudes = list(solicitudes_autorizadas[: MAX_SOLICITUDES_ZIP_BANDEJA + 1])
    if len(solicitudes) > MAX_SOLICITUDES_ZIP_BANDEJA:
        raise ZipDocumentalBandejaError(
            f"La selección supera el límite operativo de {MAX_SOLICITUDES_ZIP_BANDEJA} "
            "solicitudes por paquete. Acotá los filtros o elegí menos trámites."
        )
    if not solicitudes:
        raise ZipDocumentalBandejaError(
            "No se encontraron solicitudes visibles para armar el paquete documental."
        )

    solicitud_ids = [sol.pk for sol in solicitudes]
    ids_pago_docs = {
        doc_id
        for sol in solicitudes
        for pago in (getattr(sol, "pago_externo", None),)
        if pago is not None
        for doc_id in (pago.comprobante_bancario_id, pago.constancia_atp_id)
        if doc_id is not None
    }

    filtro_docs = Q(
        solicitud_gasto_id__in=solicitud_ids,
        tipo__in=TIPOS_RESPALDO_RENDICION,
    )
    if ids_pago_docs:
        filtro_docs |= Q(pk__in=ids_pago_docs)

    docs_visibles = list(
        documentos_visibles(actor)
        .filter(filtro_docs, sucesor__isnull=True)
        .prefetch_related("revisiones")
        .order_by("solicitud_gasto_id", "id")
    )

    puede_ver_metadatos = has_capability(actor, "documentos.consultar_metadatos")
    docs_por_pk: dict[int, Documento] = {}
    respaldos_por_solicitud: dict[int, list[Documento]] = {sid: [] for sid in solicitud_ids}
    revision_por_doc: dict[int, str] = {}

    for doc in docs_visibles:
        ultima = _ultima_revision(doc)
        if ultima is not None and ultima.resultado == RevisionDocumento.Resultado.RECHAZADO:
            continue
        docs_por_pk[doc.pk] = doc
        if puede_ver_metadatos:
            revision_por_doc[doc.pk] = (
                ultima.get_resultado_display() if ultima else "Sin revisión"
            )
        if (
            doc.solicitud_gasto_id in respaldos_por_solicitud
            and doc.tipo in TIPOS_RESPALDO_RENDICION
        ):
            respaldos_por_solicitud[doc.solicitud_gasto_id].append(doc)

    docs_por_solicitud: dict[int, list[tuple[str, Documento]]] = {}
    total_documentos = 0
    for sol in solicitudes:
        seleccion: list[tuple[str, Documento]] = []
        vistos: set[int] = set()
        pago = getattr(sol, "pago_externo", None)
        if pago is not None:
            for cat_pago, doc_id in (
                (CAT_BANCO, pago.comprobante_bancario_id),
                (CAT_ATP, pago.constancia_atp_id),
            ):
                if doc_id and doc_id in docs_por_pk and doc_id not in vistos:
                    doc_pago = docs_por_pk[doc_id]
                    if doc_pago.solicitud_gasto_id in (None, sol.pk):
                        vistos.add(doc_id)
                        seleccion.append((cat_pago, doc_pago))
        for doc in respaldos_por_solicitud.get(sol.pk, ()):
            if doc.pk not in vistos:
                vistos.add(doc.pk)
                seleccion.append((_categoria_documento_respaldo(doc), doc))
        docs_por_solicitud[sol.pk] = seleccion
        total_documentos += len(seleccion)

    if total_documentos > MAX_DOCUMENTOS_ZIP_BANDEJA:
        raise ZipDocumentalBandejaError(
            f"El paquete supera el límite operativo de {MAX_DOCUMENTOS_ZIP_BANDEJA} documentos. "
            "Acotá los filtros o seleccioná menos solicitudes."
        )
    if total_documentos == 0:
        raise ZipDocumentalBandejaError(
            "No hay documentos vigentes disponibles para descargar en las solicitudes elegidas."
        )

    proveedores = _proveedores_por_solicitud(solicitud_ids)
    storage = almacenamiento()
    spooled = SpooledTemporaryFile(max_size=SPOOL_MAX_MEM_BYTES, mode="w+b")
    bytes_acumulados = 0
    rutas_usadas: set[str] = set()
    filas_csv: list[list[str]] = []
    incluidos_total = 0

    try:
        with ZipFile(spooled, mode="w", compression=ZIP_STORED) as paquete:
            for sol in solicitudes:
                pago = getattr(sol, "pago_externo", None)
                cerrada = hasattr(sol, "cierre") and sol.cierre is not None
                estado_txt = _estado_visible_solicitud(sol, pago)
                fecha_sol_txt = timezone.localdate(sol.fecha_creacion).isoformat()
                fecha_pago_txt = pago.fecha_pago.isoformat() if pago is not None else ""
                centro_nombre = sol.centro_costo.nombre if sol.centro_costo else "Sin asignar"
                solicitante_nombre = _nombre_solicitante(sol)
                proveedor_nombre, cuit_proveedor = proveedores.get(sol.pk, ("", ""))
                carpeta = _segmento_carpeta_seguro(f"solicitud_{sol.pk}", f"solicitud_{sol.pk}")
                docs_sol = docs_por_solicitud.get(sol.pk, [])

                if not docs_sol:
                    filas_csv.append(
                        [
                            str(sol.pk),
                            sanitizar_celda_csv(sol.concepto),
                            sanitizar_celda_csv(estado_txt),
                            "Sí" if cerrada else "No",
                            fecha_sol_txt,
                            fecha_pago_txt,
                            sanitizar_celda_csv(sol.get_tipo_flujo_display()),
                            sanitizar_celda_csv(centro_nombre),
                            sanitizar_celda_csv(solicitante_nombre),
                            sanitizar_celda_csv(proveedor_nombre),
                            sanitizar_celda_csv(cuit_proveedor),
                            "",
                            "",
                            "",
                            "",
                            "",
                            "",
                            "Sin adjuntos vigentes",
                        ]
                    )
                    continue

                for categoria, doc in docs_sol:
                    nombre_archivo = _nombre_archivo_base(doc)
                    ruta_interna = _ruta_unica(f"{carpeta}/{nombre_archivo}", rutas_usadas)
                    archivo_en_zip = ""
                    observacion = ""
                    try:
                        doc_autorizado = obtener_archivo(actor=actor, documento_id=doc.pk)
                        if bytes_acumulados + doc_autorizado.tamano > MAX_BYTES_ZIP_BANDEJA:
                            raise ZipDocumentalBandejaError(
                                "El paquete supera el límite operativo de 100 MiB descomprimidos. "
                                "Acotá los filtros o seleccioná menos solicitudes."
                            )
                        with storage.open(doc_autorizado.archivo, "rb") as origen:
                            with paquete.open(ruta_interna, "w") as destino:
                                while chunk := origen.read(65536):
                                    bytes_acumulados += len(chunk)
                                    if bytes_acumulados > MAX_BYTES_ZIP_BANDEJA:
                                        raise ZipDocumentalBandejaError(
                                            "El paquete supera el límite operativo de 100 MiB "
                                            "descomprimidos. Acotá los filtros o seleccioná "
                                            "menos solicitudes."
                                        )
                                    destino.write(chunk)
                        archivo_en_zip = ruta_interna
                        incluidos_total += 1
                    except (DocumentoNoVisible, OSError, SuspiciousFileOperation):
                        observacion = f"No disponible: {Path(ruta_interna).name}"

                    # SPEC-013: nunca incluir CBU, alias ni correo bancario en indice.csv.
                    filas_csv.append(
                        [
                            str(sol.pk),
                            sanitizar_celda_csv(sol.concepto),
                            sanitizar_celda_csv(estado_txt),
                            "Sí" if cerrada else "No",
                            fecha_sol_txt,
                            fecha_pago_txt,
                            sanitizar_celda_csv(sol.get_tipo_flujo_display()),
                            sanitizar_celda_csv(centro_nombre),
                            sanitizar_celda_csv(solicitante_nombre),
                            sanitizar_celda_csv(proveedor_nombre),
                            sanitizar_celda_csv(cuit_proveedor),
                            sanitizar_celda_csv(doc.get_tipo_display()),
                            sanitizar_celda_csv(categoria),
                            f"v{doc.version}",
                            sanitizar_celda_csv(doc.nombre_original),
                            sanitizar_celda_csv(
                                revision_por_doc.get(doc.pk, "") if puede_ver_metadatos else ""
                            ),
                            sanitizar_celda_csv(archivo_en_zip),
                            sanitizar_celda_csv(observacion),
                        ]
                    )

            if incluidos_total == 0:
                raise ZipDocumentalBandejaError(
                    "No se pudo recuperar ningún documento vigente para las solicitudes elegidas."
                )

            buffer_csv = io.StringIO()
            escritor = csv.writer(buffer_csv, delimiter=";", lineterminator="\r\n")
            escritor.writerow(
                [
                    "solicitud_id",
                    "concepto",
                    "estado_solicitud",
                    "cerrada",
                    "fecha_solicitud",
                    "fecha_pago",
                    "modalidad",
                    "centro_costo",
                    "solicitante",
                    "proveedor",
                    "cuit_proveedor",
                    "tipo_documento",
                    "categoria",
                    "version",
                    "nombre_original",
                    "estado_revision",
                    "archivo_zip",
                    "observaciones",
                ]
            )
            escritor.writerows(filas_csv)
            paquete.writestr(
                "indice.csv",
                buffer_csv.getvalue().encode("utf-8-sig"),
                compress_type=ZIP_DEFLATED,
            )
    except Exception:
        spooled.close()
        raise

    spooled.seek(0)
    hoy = timezone.localdate()
    return spooled, f"gastos_documentos_{modo}_{hoy:%Y%m%d}.zip"
