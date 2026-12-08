"""Armado de paquetes mensuales de rendición de gastos (ZIP + indice.csv)."""

from __future__ import annotations

import calendar
import csv
import io
import re
import unicodedata
from collections.abc import Collection
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from django.core.exceptions import PermissionDenied
from django.utils import timezone

from documentos.models import Documento, RevisionDocumento
from documentos.services import DocumentoNoVisible, almacenamiento, obtener_archivo
from gastos.auth import has_capability
from gastos.models import PagoExterno

CERO = Decimal("0.00")
MAX_PAGOS_RENDICION = 500
MAX_BYTES_RENDICION = 100 * 1024 * 1024  # 100 MiB descomprimidos
SPOOL_MAX_MEM_BYTES = 10 * 1024 * 1024  # 10 MiB en RAM antes de volcar a temporal

ALCANCE_PAGADOS = "pagados"
ALCANCE_CERRADOS = "cerrados"
ALCANCES_VALIDOS = frozenset({ALCANCE_PAGADOS, ALCANCE_CERRADOS})

ORG_FECHA = "fecha"
ORG_CENTRO_COSTO = "centro_costo"
ORG_SOLICITANTE = "solicitante"
ORG_TIPO_DOCUMENTO = "tipo_documento"
ORGANIZACIONES_OPCIONES = (
    (ORG_FECHA, "Por fecha de pago (predeterminado)"),
    (ORG_CENTRO_COSTO, "Por centro de costo"),
    (ORG_SOLICITANTE, "Por solicitante"),
    (ORG_TIPO_DOCUMENTO, "Por tipo de documento"),
)
ORGANIZACIONES_VALIDAS = frozenset(clave for clave, _ in ORGANIZACIONES_OPCIONES)

CAT_BANCO = "banco"
CAT_ATP = "atp"
CAT_RESPALDOS = "respaldos"
CATEGORIAS_OPCIONES = (
    (CAT_BANCO, "Comprobantes bancarios"),
    (CAT_ATP, "Constancias ATP"),
    (CAT_RESPALDOS, "Facturas y respaldos comerciales"),
)
CATEGORIAS_TODAS = tuple(clave for clave, _ in CATEGORIAS_OPCIONES)
CATEGORIAS_VALIDAS = frozenset(CATEGORIAS_TODAS)
CARPETA_POR_CATEGORIA = {
    CAT_BANCO: "comprobantes_bancarios",
    CAT_ATP: "constancias_atp",
    CAT_RESPALDOS: "facturas_y_respaldos",
}

TIPOS_RESPALDO_RENDICION = (
    Documento.Tipo.FACTURA_PROVEEDOR,
    Documento.Tipo.PRESUPUESTO_PROFORMA,
    Documento.Tipo.TICKET_NO_FISCAL,
    Documento.Tipo.ANEXO_SOLICITUD,
)

MESES_ES = (
    "Enero",
    "Febrero",
    "Marzo",
    "Abril",
    "Mayo",
    "Junio",
    "Julio",
    "Agosto",
    "Septiembre",
    "Octubre",
    "Noviembre",
    "Diciembre",
)

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_NOMBRE_NO_SEGURO = re.compile(r"[^A-Za-z0-9._-]+")


class RendicionMensualError(Exception):
    """Error controlado al consultar o generar la rendición mensual."""


def puede_descargar_rendicion_mensual(actor: Any) -> bool:
    """Exige lectura global de Gastos y capacidad explícita de recuperación documental."""
    return bool(
        actor is not None
        and has_capability(actor, "gastos.consultar_todas")
        and has_capability(actor, "documentos.recuperar_contenido")
    )


def _exigir_permisos_rendicion(actor: Any) -> None:
    if not puede_descargar_rendicion_mensual(actor):
        raise PermissionDenied(
            "Necesitás permisos de consulta global de Gastos y recuperación de documentos "
            "para acceder a la rendición mensual."
        )


def sanitizar_celda_csv(valor: Any) -> str:
    """Neutraliza formula injection en Excel/LibreOffice y limpia saltos de línea."""
    texto = str(valor if valor is not None else "")
    texto = " ".join(texto.replace("\r", " ").replace("\n", " ").split())
    if not texto:
        return ""
    if texto[0] in _FORMULA_PREFIXES or texto.lstrip()[0] in _FORMULA_PREFIXES:
        return f"'{texto}"
    return texto


def _segmento_carpeta_seguro(texto: str, respaldo: str) -> str:
    """Convierte un nombre legible en un segmento de carpeta ASCII seguro anti zip-slip."""
    normalizado = unicodedata.normalize("NFKD", str(texto or ""))
    sin_acentos = normalizado.encode("ascii", "ignore").decode("ascii")
    limpio = _NOMBRE_NO_SEGURO.sub("_", sin_acentos).replace("..", "_").strip("._")
    if len(limpio) > 48:
        limpio = limpio[:48].rstrip("._")
    return limpio or respaldo


def _nombre_solicitante(sol: Any) -> str:
    usuario = getattr(sol, "solicitante", None)
    if usuario is None:
        return "Sin solicitante"
    nombre = usuario.get_full_name().strip() if hasattr(usuario, "get_full_name") else ""
    if nombre:
        return nombre
    return getattr(usuario, "username", "") or f"Solicitante {sol.solicitante_id}"


def _nombre_archivo_base(doc: Documento) -> str:
    """Construye un nombre de archivo seguro sin ruta para un documento."""
    crudo = Path(doc.nombre_original or f"documento_{doc.pk}").name
    normalizado = unicodedata.normalize("NFKD", crudo)
    sin_acentos = normalizado.encode("ascii", "ignore").decode("ascii")
    limpio = _NOMBRE_NO_SEGURO.sub("_", sin_acentos).replace("..", "_").strip("._")
    limpio = limpio or f"documento_{doc.pk}"
    if len(limpio) > 80:
        stem = Path(limpio).stem[:64]
        suffix = Path(limpio).suffix[:16]
        limpio = f"{stem}{suffix}"
    return f"{doc.tipo.lower()}_v{doc.version}_{limpio}"


def _ruta_interna_zip(
    *,
    pago: PagoExterno,
    categoria: str,
    doc: Documento,
    organizacion: str,
    rutas_usadas: set[str],
) -> str:
    """Arma una ruta interna única y segura dentro del ZIP según la organización elegida."""
    sol = pago.solicitud
    prefijo_gasto = f"{pago.fecha_pago:%Y-%m-%d}_gasto_{sol.pk:04d}"
    nombre_archivo = _nombre_archivo_base(doc)

    if organizacion == ORG_CENTRO_COSTO:
        centro = sol.centro_costo.nombre if sol.centro_costo else "Sin asignar"
        carpeta = f"{_segmento_carpeta_seguro(centro, 'Sin_asignar')}/{prefijo_gasto}"
        base = f"{carpeta}/{nombre_archivo}"
    elif organizacion == ORG_SOLICITANTE:
        solicitante = _nombre_solicitante(sol)
        carpeta = f"{_segmento_carpeta_seguro(solicitante, 'Sin_solicitante')}/{prefijo_gasto}"
        base = f"{carpeta}/{nombre_archivo}"
    elif organizacion == ORG_TIPO_DOCUMENTO:
        carpeta = CARPETA_POR_CATEGORIA.get(categoria, "documentos")
        base = f"{carpeta}/{prefijo_gasto}_{nombre_archivo}"
    else:
        base = f"{prefijo_gasto}/{nombre_archivo}"

    candidato = base
    contador = 2
    while candidato.lower() in rutas_usadas:
        ruta_path = Path(base)
        candidato = f"{ruta_path.parent.as_posix()}/{ruta_path.stem}_{contador}{ruta_path.suffix}"
        contador += 1
    rutas_usadas.add(candidato.lower())
    return candidato


def _validar_opciones(
    anio: int,
    mes: int,
    alcance: str,
    organizacion: str = ORG_FECHA,
    incluir: Collection[str] | None = None,
) -> tuple[date, date, str, str, tuple[str, ...]]:
    if not (1 <= anio <= 9999 and 1 <= mes <= 12):
        raise RendicionMensualError("Indicá un mes y año válidos.")
    alcance_norm = alcance if alcance in ALCANCES_VALIDOS else ALCANCE_PAGADOS
    org_norm = organizacion if organizacion in ORGANIZACIONES_VALIDAS else ORG_FECHA
    if incluir is None:
        categorias = CATEGORIAS_TODAS
    else:
        categorias = tuple(cat for cat in CATEGORIAS_TODAS if cat in incluir)
        if not categorias:
            raise RendicionMensualError(
                "Seleccioná al menos un tipo de documento para incluir en el paquete."
            )
    ultimo_dia = calendar.monthrange(anio, mes)[1]
    return date(anio, mes, 1), date(anio, mes, ultimo_dia), alcance_norm, org_norm, categorias


def periodo_inicial_rendicion() -> tuple[int, int]:
    """Devuelve (anio, mes) del último pago registrado o del mes calendario actual."""
    ultima_fecha = (
        PagoExterno.objects.order_by("-fecha_pago").values_list("fecha_pago", flat=True).first()
    )
    if ultima_fecha is not None:
        return ultima_fecha.year, ultima_fecha.month
    hoy = timezone.localdate()
    return hoy.year, hoy.month


def anios_disponibles_rendicion() -> list[int]:
    """Años con pagos registrados más el año calendario actual, ordenados descendentemente."""
    hoy = timezone.localdate()
    anios = {hoy.year}
    for fecha in PagoExterno.objects.dates("fecha_pago", "year"):
        anios.add(fecha.year)
    return sorted(anios, reverse=True)


def _pagos_y_documentos_mes(
    *,
    inicio: date,
    fin: date,
    alcance: str,
    categorias: tuple[str, ...] = CATEGORIAS_TODAS,
) -> tuple[list[PagoExterno], dict[int, list[tuple[str, Documento]]]]:
    qs = (
        PagoExterno.objects.filter(fecha_pago__range=(inicio, fin))
        .select_related(
            "solicitud",
            "solicitud__centro_costo",
            "solicitud__solicitante",
            "solicitud__cierre",
            "comprobante_bancario",
            "constancia_atp",
        )
        .order_by("fecha_pago", "solicitud_id", "id")
    )
    if alcance == ALCANCE_CERRADOS:
        qs = qs.filter(solicitud__cierre__isnull=False)
    pagos = list(qs[: MAX_PAGOS_RENDICION + 1])
    if len(pagos) > MAX_PAGOS_RENDICION:
        raise RendicionMensualError(
            f"El período supera el límite operativo de {MAX_PAGOS_RENDICION} pagos por paquete."
        )
    if not pagos:
        return [], {}

    solicitud_ids = [pago.solicitud_id for pago in pagos]
    respaldos_por_solicitud: dict[int, list[Documento]] = {sid: [] for sid in solicitud_ids}
    if CAT_RESPALDOS in categorias:
        respaldos = (
            Documento.objects.filter(
                solicitud_gasto_id__in=solicitud_ids,
                sucesor__isnull=True,
                tipo__in=TIPOS_RESPALDO_RENDICION,
            )
            .prefetch_related("revisiones")
            .order_by("solicitud_gasto_id", "id")
        )
        for doc in respaldos:
            revisiones = list(doc.revisiones.all())
            ultima = max(revisiones, key=lambda rev: rev.id) if revisiones else None
            if ultima is not None and ultima.resultado == RevisionDocumento.Resultado.RECHAZADO:
                continue
            if doc.solicitud_gasto_id in respaldos_por_solicitud:
                respaldos_por_solicitud[doc.solicitud_gasto_id].append(doc)

    docs_por_pago: dict[int, list[tuple[str, Documento]]] = {}
    for pago in pagos:
        seleccion: list[tuple[str, Documento]] = []
        vistos: set[int] = set()
        candidatos: list[tuple[str, Documento | None]] = []
        if CAT_BANCO in categorias:
            candidatos.append((CAT_BANCO, pago.comprobante_bancario))
        if CAT_ATP in categorias:
            candidatos.append((CAT_ATP, pago.constancia_atp))
        if CAT_RESPALDOS in categorias:
            for doc in respaldos_por_solicitud.get(pago.solicitud_id, ()):
                candidatos.append((CAT_RESPALDOS, doc))
        for cat, doc in candidatos:
            if doc is not None and doc.pk not in vistos:
                vistos.add(doc.pk)
                seleccion.append((cat, doc))
        docs_por_pago[pago.pk] = seleccion
    return pagos, docs_por_pago


def resumen_rendicion_mensual(
    actor: Any,
    *,
    anio: int,
    mes: int,
    alcance: str = ALCANCE_PAGADOS,
    organizacion: str = ORG_FECHA,
    incluir: Collection[str] | None = None,
) -> dict[str, Any]:
    """Calcula la vista previa del paquete mensual sin abrir archivos binarios en disco."""
    _exigir_permisos_rendicion(actor)
    inicio, fin, alcance_norm, org_norm, categorias = _validar_opciones(
        anio, mes, alcance, organizacion, incluir
    )
    pagos, docs_por_pago = _pagos_y_documentos_mes(
        inicio=inicio,
        fin=fin,
        alcance=alcance_norm,
        categorias=categorias,
    )

    total_bruto = CERO
    total_atp = CERO
    total_neto = CERO
    cantidad_cerrados = 0
    cantidad_documentos = 0
    filas = []

    for pago in pagos:
        sol = pago.solicitud
        cerrada = hasattr(sol, "cierre") and sol.cierre is not None
        if cerrada:
            cantidad_cerrados += 1
        docs = docs_por_pago.get(pago.pk, [])
        cantidad_documentos += len(docs)
        total_bruto += pago.monto_bruto
        total_atp += pago.monto_retencion_atp
        total_neto += pago.importe
        filas.append(
            {
                "solicitud_id": sol.pk,
                "fecha_pago": pago.fecha_pago,
                "modalidad": sol.get_tipo_flujo_display(),
                "centro_costo": sol.centro_costo.nombre if sol.centro_costo else "Sin asignar",
                "solicitante": _nombre_solicitante(sol),
                "concepto": sol.concepto,
                "cerrada": cerrada,
                "monto_bruto": pago.monto_bruto,
                "monto_retencion_atp": pago.monto_retencion_atp,
                "monto_neto": pago.importe,
                "cantidad_documentos": len(docs),
            }
        )

    return {
        "anio": anio,
        "mes": mes,
        "mes_nombre": MESES_ES[mes - 1],
        "inicio": inicio,
        "fin": fin,
        "alcance": alcance_norm,
        "organizacion": org_norm,
        "incluir": list(categorias),
        "cantidad_pagos": len(pagos),
        "cantidad_cerrados": cantidad_cerrados,
        "cantidad_documentos": cantidad_documentos,
        "total_bruto": total_bruto,
        "total_atp": total_atp,
        "total_neto": total_neto,
        "filas": filas,
    }


def _formato_decimal_csv(valor: Decimal) -> str:
    """Formato decimal con coma para compatibilidad directa con Excel en español (AR)."""
    return f"{valor:.2f}".replace(".", ",")


def generar_zip_rendicion_mensual(
    actor: Any,
    *,
    anio: int,
    mes: int,
    alcance: str = ALCANCE_PAGADOS,
    organizacion: str = ORG_FECHA,
    incluir: Collection[str] | None = None,
) -> tuple[SpooledTemporaryFile, str]:
    """Genera un paquete ZIP en disco/memoria acotada con indice.csv y respaldos autorizados."""
    _exigir_permisos_rendicion(actor)
    inicio, fin, alcance_norm, org_norm, categorias = _validar_opciones(
        anio, mes, alcance, organizacion, incluir
    )
    pagos, docs_por_pago = _pagos_y_documentos_mes(
        inicio=inicio,
        fin=fin,
        alcance=alcance_norm,
        categorias=categorias,
    )
    if not pagos:
        raise RendicionMensualError("No hay pagos registrados para el período y alcance elegidos.")

    storage = almacenamiento()
    spooled = SpooledTemporaryFile(max_size=SPOOL_MAX_MEM_BYTES, mode="w+b")
    bytes_acumulados = 0
    rutas_usadas: set[str] = set()
    filas_csv: list[list[str]] = []

    try:
        with ZipFile(spooled, mode="w", compression=ZIP_STORED) as paquete:
            for pago in pagos:
                sol = pago.solicitud
                cerrada = hasattr(sol, "cierre") and sol.cierre is not None
                incluidos: list[str] = []
                observaciones: list[str] = []

                for categoria, doc in docs_por_pago.get(pago.pk, []):
                    ruta_interna = _ruta_interna_zip(
                        pago=pago,
                        categoria=categoria,
                        doc=doc,
                        organizacion=org_norm,
                        rutas_usadas=rutas_usadas,
                    )
                    try:
                        doc_autorizado = obtener_archivo(actor=actor, documento_id=doc.pk)
                        if bytes_acumulados + doc_autorizado.tamano > MAX_BYTES_RENDICION:
                            raise RendicionMensualError(
                                "El paquete supera el límite de 100 MiB. Probá filtrando solo "
                                "trámites cerrados o seleccionando menos tipos de documentos."
                            )
                        with storage.open(doc_autorizado.archivo, "rb") as origen:
                            with paquete.open(ruta_interna, "w") as destino:
                                while chunk := origen.read(65536):
                                    bytes_acumulados += len(chunk)
                                    if bytes_acumulados > MAX_BYTES_RENDICION:
                                        raise RendicionMensualError(
                                            "El paquete supera el límite de 100 MiB. Probá "
                                            "filtrando solo trámites cerrados o seleccionando "
                                            "menos tipos de documentos."
                                        )
                                    destino.write(chunk)
                        incluidos.append(ruta_interna)
                    except (DocumentoNoVisible, OSError):
                        observaciones.append(f"No disponible: {Path(ruta_interna).name}")

                # SPEC-013: nunca incluir CBU, alias ni correo bancario en indice.csv.
                filas_csv.append(
                    [
                        str(sol.pk),
                        pago.fecha_pago.isoformat(),
                        sanitizar_celda_csv(sol.get_tipo_flujo_display()),
                        sanitizar_celda_csv(sol.get_estado_display()),
                        "Sí" if cerrada else "No",
                        sanitizar_celda_csv(
                            sol.centro_costo.nombre if sol.centro_costo else "Sin asignar"
                        ),
                        sanitizar_celda_csv(_nombre_solicitante(sol)),
                        sanitizar_celda_csv(sol.concepto),
                        _formato_decimal_csv(pago.monto_bruto),
                        _formato_decimal_csv(pago.monto_retencion_atp),
                        _formato_decimal_csv(pago.importe),
                        sanitizar_celda_csv(" | ".join(incluidos)),
                        sanitizar_celda_csv(" | ".join(observaciones)),
                    ]
                )

            buffer_csv = io.StringIO()
            escritor = csv.writer(buffer_csv, delimiter=";", lineterminator="\r\n")
            escritor.writerow(
                [
                    "solicitud_id",
                    "fecha_pago",
                    "modalidad",
                    "estado_solicitud",
                    "cerrada",
                    "centro_costo",
                    "solicitante",
                    "concepto",
                    "monto_bruto_ars",
                    "retencion_atp_ars",
                    "neto_transferido_ars",
                    "archivos_incluidos",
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
    sufijo = "_cerrados" if alcance_norm == ALCANCE_CERRADOS else ""
    nombre_zip = f"rendicion_gastos_{anio}_{mes:02d}{sufijo}.zip"
    return spooled, nombre_zip
