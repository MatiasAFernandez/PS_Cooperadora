"""Descarga ZIP documental desde la bandeja /facturacion/ por solicitud y categorías."""

import csv
import io
from collections import defaultdict
from tempfile import SpooledTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

from django.core.exceptions import PermissionDenied
from django.db.models import F, Prefetch, Q
from django.http import QueryDict
from django.utils import timezone

from documentos.acceso import documentos_visibles
from documentos.models import Documento
from documentos.services import almacenamiento

from . import descarga_documental
from .atencion import puede_tener_atencion, solicitudes_atencion
from .consultas import filtrar_solicitudes
from .descarga_documental import (
    EXTENSIONES,
    DescargaDocumentalError,
    _respaldos_actuales,
    puede_descargar_documentacion,
)
from .forms import FiltroFacturacionForm
from .models import CobroExterno, ComprobanteExterno, EventoFacturacion
from .permissions import filtrar_solicitudes_visibles
from .seguimiento import (
    prefetch_actualizaciones_respaldo,
    respaldos_retirados_sin_uso,
    respaldos_solo_rectificados,
)

MAX_SOLICITUDES = 250
MAX_DOCUMENTOS = descarga_documental.MAX_DOCUMENTOS
MAX_BYTES = descarga_documental.MAX_BYTES
MAX_BYTES_EN_MEMORIA = descarga_documental.MAX_BYTES_EN_MEMORIA

CATEGORIAS_ZIP: tuple[tuple[str, str], ...] = (
    ("facturas", "Facturas emitidas"),
    ("notas", "Notas de crédito y débito"),
    ("comprobantes_pago", "Comprobantes de pago"),
    ("pdf_resumen", "PDF resumen de cada solicitud"),
)
CATEGORIAS_VALIDAS = frozenset(clave for clave, _ in CATEGORIAS_ZIP)
MODOS_VALIDOS = frozenset({"seleccionadas", "filtradas"})

COLUMNAS_INDICE_CSV = (
    "solicitud",
    "fecha_presentacion",
    "estado",
    "solicitante",
    "receptor",
    "cuit_receptor",
    "centro_costo",
    "evento",
    "categoria",
    "tipo",
    "version",
    "archivo",
)

_CATEGORIA_POR_TIPO = {
    Documento.Tipo.FACTURA_EMITIDA_XUBIO: "facturas",
    Documento.Tipo.NOTA_CREDITO_XUBIO: "notas",
    Documento.Tipo.NOTA_DEBITO_XUBIO: "notas",
    Documento.Tipo.COMPROBANTE_COBRO: "comprobantes_pago",
}
_PREFIJOS_FORMULA_CSV = ("=", "+", "-", "@", "\t", "\r")
_MAX_BIGINT = 9_223_372_036_854_775_807


def sanitizar_celda_csv(valor) -> str:
    """Neutraliza prefijos peligrosos contra CSV formula injection."""
    texto = "" if valor is None else str(valor)
    if texto and (
        texto[0] in _PREFIJOS_FORMULA_CSV
        or texto.lstrip(" ")[0:1] in _PREFIJOS_FORMULA_CSV
    ):
        return f"'{texto}"
    return texto


def validar_categorias(categorias) -> frozenset[str]:
    if categorias is None:
        return CATEGORIAS_VALIDAS
    seleccion = [categorias] if isinstance(categorias, str) else list(categorias)
    limpias = [str(item).strip() for item in seleccion if str(item).strip()]
    if not limpias:
        raise DescargaDocumentalError(
            "Seleccioná al menos una categoría para incluir en el ZIP."
        )
    invalidas = [item for item in limpias if item not in CATEGORIAS_VALIDAS]
    if invalidas:
        raise DescargaDocumentalError(
            "Seleccionaste una categoría inválida para la descarga."
        )
    return frozenset(limpias)


def _parsear_ids_solicitudes(solicitud_ids) -> list[int]:
    if solicitud_ids is None:
        return []
    crudos = [solicitud_ids] if isinstance(solicitud_ids, int | str) else list(solicitud_ids)
    ids: list[int] = []
    vistos: set[int] = set()
    for raw in crudos:
        if isinstance(raw, bool):
            continue
        texto = str(raw).strip()
        if not texto or not texto.isascii() or not texto.isdigit():
            continue
        numero = int(texto)
        if numero < 1 or numero > _MAX_BIGINT or numero in vistos:
            continue
        vistos.add(numero)
        ids.append(numero)
    return ids


def _normalizar_filtros(filtros) -> QueryDict:
    if isinstance(filtros, QueryDict):
        return filtros.copy()
    salida = QueryDict(mutable=True)
    if isinstance(filtros, dict):
        for clave, valor in filtros.items():
            if valor is None:
                continue
            if isinstance(valor, list | tuple):
                for item in valor:
                    if item is not None:
                        salida.appendlist(str(clave), str(item))
            else:
                salida[str(clave)] = str(valor)
    return salida


def _prefetches_solicitud(*, incluir_eventos_correccion: bool):
    prefetches = [
        "comprobantes",
        Prefetch(
            "cobros",
            queryset=CobroExterno.objects.select_related(
                "verificacion__rectificacion"
            ).prefetch_related(prefetch_actualizaciones_respaldo()),
        ),
    ]
    if incluir_eventos_correccion:
        prefetches.append(
            Prefetch(
                "eventos",
                queryset=EventoFacturacion.objects.filter(tipo_evento="CORRECCION").only(
                    "id", "solicitud_id", "tipo_evento", "snapshot_datos"
                ),
                to_attr="eventos_correccion",
            )
        )
    return prefetches


def _resolver_solicitudes(
    actor,
    *,
    modo: str,
    solicitud_ids,
    filtros,
    incluir_eventos_correccion: bool,
):
    visibles = filtrar_solicitudes_visibles(actor)
    prefetches = _prefetches_solicitud(
        incluir_eventos_correccion=incluir_eventos_correccion,
    )

    if modo == "seleccionadas":
        ids = _parsear_ids_solicitudes(solicitud_ids)
        if not ids:
            raise DescargaDocumentalError(
                "Seleccioná al menos una solicitud válida para descargar."
            )
        if len(ids) > MAX_SOLICITUDES:
            raise DescargaDocumentalError(
                f"Podés descargar como máximo {MAX_SOLICITUDES} solicitudes por ZIP."
            )
        solicitudes = list(
            visibles.filter(pk__in=ids)
            .prefetch_related(*prefetches)
            .order_by("pk")[: MAX_SOLICITUDES + 1]
        )
        if not solicitudes:
            raise DescargaDocumentalError(
                "Ninguna de las solicitudes seleccionadas está disponible para descargar."
            )
        if len(solicitudes) > MAX_SOLICITUDES:
            raise DescargaDocumentalError(
                f"Podés descargar como máximo {MAX_SOLICITUDES} solicitudes por ZIP."
            )
        return solicitudes

    parametros = _normalizar_filtros(filtros)
    solo_atencion = parametros.get("atencion") == "1"
    filtro = FiltroFacturacionForm(parametros, incluir_eventos=True)
    if not filtro.is_valid():
        raise DescargaDocumentalError(
            "Los filtros activos no son válidos. Corregilos antes de descargar el ZIP."
        )
    consulta = filtrar_solicitudes(visibles, filtro, por_circuito=True)

    if solo_atencion:
        atencion = solicitudes_atencion(actor, visibles) if puede_tener_atencion(actor) else []
        pks_filtrados = set(consulta.values_list("pk", flat=True)) if atencion else set()
        pks_atencion = [
            tarjeta["solicitud"].pk
            for tarjeta in atencion
            if tarjeta["solicitud"].pk in pks_filtrados
        ]
        if not pks_atencion:
            raise DescargaDocumentalError(
                "No hay solicitudes que coincidan con los filtros activos."
            )
        if len(pks_atencion) > MAX_SOLICITUDES:
            raise DescargaDocumentalError(
                f"El filtro supera el máximo de {MAX_SOLICITUDES} solicitudes por ZIP. "
                "Acotá la búsqueda."
            )
        return list(
            visibles.filter(pk__in=pks_atencion)
            .prefetch_related(*prefetches)
            .order_by("pk")
        )

    solicitudes = list(
        consulta.prefetch_related(*prefetches).order_by("pk")[: MAX_SOLICITUDES + 1]
    )
    if not solicitudes:
        raise DescargaDocumentalError(
            "No hay solicitudes que coincidan con los filtros activos."
        )
    if len(solicitudes) > MAX_SOLICITUDES:
        raise DescargaDocumentalError(
            f"El filtro supera el máximo de {MAX_SOLICITUDES} solicitudes por ZIP. "
            "Acotá la búsqueda."
        )
    return solicitudes


def _documentos_por_categorias(actor, solicitudes, categorias: frozenset[str]):
    solicitud_ids = [solicitud.pk for solicitud in solicitudes]
    condicion = Q(pk__in=[])

    if "facturas" in categorias:
        facturas_qs = ComprobanteExterno.objects.filter(
            solicitud_id__in=solicitud_ids,
            tipo=ComprobanteExterno.Tipo.FACTURA,
        )
        condicion |= Q(
            tipo=Documento.Tipo.FACTURA_EMITIDA_XUBIO,
            pk__in=_respaldos_actuales(facturas_qs, "comprobante").filter(
                respaldo_id__isnull=False
            ),
        )

    if "notas" in categorias:
        notas_qs = ComprobanteExterno.objects.filter(
            solicitud_id__in=solicitud_ids,
            tipo__in=(ComprobanteExterno.Tipo.CREDITO, ComprobanteExterno.Tipo.DEBITO),
        )
        condicion |= Q(
            tipo__in=(Documento.Tipo.NOTA_CREDITO_XUBIO, Documento.Tipo.NOTA_DEBITO_XUBIO),
            pk__in=_respaldos_actuales(notas_qs, "comprobante").filter(
                respaldo_id__isnull=False
            ),
        )

    if "comprobantes_pago" in categorias:
        cobros_qs = CobroExterno.objects.filter(
            solicitud_id__in=solicitud_ids,
            verificacion__rectificacion__isnull=True,
        )
        excluidos_cobro: set[int] = set()
        for solicitud in solicitudes:
            cobros_sol = list(solicitud.cobros.all())
            excluidos_cobro |= respaldos_retirados_sin_uso(solicitud, cobros=cobros_sol)
            excluidos_cobro |= respaldos_solo_rectificados(cobros_sol)

        condicion_pago = Q(
            tipo=Documento.Tipo.COMPROBANTE_COBRO,
            pk__in=_respaldos_actuales(cobros_qs, "cobro").filter(
                respaldo_id__isnull=False
            ),
        ) | Q(
            tipo=Documento.Tipo.COMPROBANTE_COBRO,
            pk=F("tramite_base__solicitud_facturacion__documento_comprobante_inicial_id"),
            sucesor__isnull=True,
        )
        if excluidos_cobro:
            condicion_pago &= ~Q(pk__in=excluidos_cobro)
        condicion |= condicion_pago

    return (
        documentos_visibles(actor)
        .filter(tramite_base__solicitud_facturacion__pk__in=solicitud_ids)
        .filter(condicion)
        .order_by("tramite_base__numero_publico", "pk")
        .values_list(
            "tramite_base__solicitud_facturacion__pk",
            "pk",
            "tipo",
            "version",
            "formato",
            "archivo",
            "tamano",
        )
    )


def _generar_pdf_resumen(solicitud) -> bytes:
    from . import exportacion

    return exportacion.generar_pdf(solicitud, numero_visible=solicitud.pk)


def _fila_indice(solicitud, *, categoria: str, tipo: str, version, archivo: str) -> list[str]:
    fecha_local = timezone.localtime(solicitud.fecha_presentacion).date().isoformat()
    evento_nombre = solicitud.evento_publico.nombre if solicitud.evento_publico_id else ""
    valores = (
        solicitud.pk,
        fecha_local,
        solicitud.estado_seguimiento,
        solicitud.nombre_solicitante,
        solicitud.nombre_receptor,
        solicitud.cuit_receptor,
        solicitud.centro_costo or "",
        evento_nombre,
        categoria,
        tipo,
        version,
        archivo,
    )
    return [sanitizar_celda_csv(valor) for valor in valores]


def generar_zip_bandeja(
    actor,
    *,
    modo: str,
    categorias=None,
    solicitud_ids=None,
    filtros=None,
):
    """Genera un ZIP por solicitud y categorías respetando permisos y topes defensivos."""
    if not puede_descargar_documentacion(actor):
        raise PermissionDenied(
            "Necesitás consulta global de Facturación y descarga documental."
        )
    if modo not in MODOS_VALIDOS:
        raise DescargaDocumentalError("Indicá un modo de descarga válido.")

    categorias_limpias = validar_categorias(categorias)
    solicitudes = _resolver_solicitudes(
        actor,
        modo=modo,
        solicitud_ids=solicitud_ids,
        filtros=filtros,
        incluir_eventos_correccion="comprobantes_pago" in categorias_limpias,
    )

    incluir_pdf = "pdf_resumen" in categorias_limpias
    cantidad_pdfs = len(solicitudes) if incluir_pdf else 0
    if cantidad_pdfs > MAX_DOCUMENTOS:
        raise DescargaDocumentalError(
            f"El paquete supera los {MAX_DOCUMENTOS} archivos. Acotá la selección o las categorías."
        )

    categorias_almacenadas = categorias_limpias - {"pdf_resumen"}
    if categorias_almacenadas:
        cupo_docs = MAX_DOCUMENTOS - cantidad_pdfs
        consulta_docs = _documentos_por_categorias(actor, solicitudes, categorias_almacenadas)
        documentos = list(consulta_docs[: cupo_docs + 1])
    else:
        documentos = []

    total_archivos = len(documentos) + cantidad_pdfs
    if total_archivos == 0:
        raise DescargaDocumentalError(
            "No hay documentación para descargar con la selección y categorías elegidas."
        )
    if total_archivos > MAX_DOCUMENTOS:
        raise DescargaDocumentalError(
            f"El paquete supera los {MAX_DOCUMENTOS} archivos. Acotá la selección o las categorías."
        )
    if sum(fila[-1] for fila in documentos) > MAX_BYTES:
        raise DescargaDocumentalError(
            "El paquete supera los 100 MiB. Acotá la selección o las categorías."
        )

    docs_por_solicitud: dict[int, list[tuple]] = defaultdict(list)
    for fila in documentos:
        docs_por_solicitud[fila[0]].append(fila)

    indice = io.StringIO()
    escritor = csv.writer(indice, delimiter=";", lineterminator="\r\n")
    escritor.writerow(COLUMNAS_INDICE_CSV)
    storage = almacenamiento()
    archivo_zip = SpooledTemporaryFile(max_size=MAX_BYTES_EN_MEMORIA, mode="w+b")
    bytes_leidos = 0
    try:
        with ZipFile(archivo_zip, "w") as paquete:
            for solicitud in solicitudes:
                for _, pk, tipo, version, formato, ruta, tamano in docs_por_solicitud.get(
                    solicitud.pk, ()
                ):
                    extension = EXTENSIONES.get(formato, "bin")
                    nombre = (
                        f"solicitud_{solicitud.pk}/{tipo.lower()}_{pk}_v{version}.{extension}"
                    )
                    bytes_previos = bytes_leidos
                    with storage.open(ruta, "rb") as origen, paquete.open(nombre, "w") as destino:
                        while fragmento := origen.read(65536):
                            bytes_leidos += len(fragmento)
                            if bytes_leidos > MAX_BYTES:
                                raise DescargaDocumentalError(
                                    "El paquete supera los 100 MiB. "
                                    "Acotá la selección o las categorías."
                                )
                            destino.write(fragmento)
                    if bytes_leidos - bytes_previos != tamano:
                        raise DescargaDocumentalError(
                            "Un archivo tiene un tamaño inesperado. Volvé a intentar la descarga."
                        )
                    escritor.writerow(
                        _fila_indice(
                            solicitud,
                            categoria=_CATEGORIA_POR_TIPO.get(tipo, tipo.lower()),
                            tipo=tipo,
                            version=version,
                            archivo=nombre,
                        )
                    )

                if incluir_pdf:
                    pdf_bytes = _generar_pdf_resumen(solicitud)
                    bytes_leidos += len(pdf_bytes)
                    if bytes_leidos > MAX_BYTES:
                        raise DescargaDocumentalError(
                            "El paquete supera los 100 MiB. Acotá la selección o las categorías."
                        )
                    nombre_pdf = f"solicitud_{solicitud.pk}/resumen_solicitud_{solicitud.pk}.pdf"
                    paquete.writestr(nombre_pdf, pdf_bytes)
                    escritor.writerow(
                        _fila_indice(
                            solicitud,
                            categoria="pdf_resumen",
                            tipo="PDF_RESUMEN",
                            version=solicitud.version_concurrencia,
                            archivo=nombre_pdf,
                        )
                    )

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

    nombre_zip = f"facturacion_documentacion_{modo}_{timezone.localdate().isoformat()}.zip"
    return archivo_zip, nombre_zip
