"""Armado de paquetes de rendición contable de gastos (ZIP + CSV + XLSX)."""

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
from django.db.models import F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce, Replace
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from documentos.acceso import documentos_visibles
from documentos.models import Documento, RevisionDocumento
from documentos.services import DocumentoNoVisible, almacenamiento, obtener_archivo
from gastos.auth import has_capability
from gastos.models import (
    PagoExterno,
    ProveedorFrecuente,
    RevisionDatosTransferencia,
    TipoFlujoGasto,
)

CERO = Decimal("0.00")
MAX_PAGOS_RENDICION = 500
MAX_BYTES_RENDICION = 100 * 1024 * 1024  # 100 MiB descomprimidos
SPOOL_MAX_MEM_BYTES = 10 * 1024 * 1024  # 10 MiB en RAM antes de volcar a temporal

MODO_PERIODO_MES = "mes"
MODO_PERIODO_RANGO = "rango"
MODOS_PERIODO_VALIDOS = frozenset({MODO_PERIODO_MES, MODO_PERIODO_RANGO})

ALCANCE_PAGADOS = "pagados"
ALCANCE_CERRADOS = "cerrados"
ALCANCES_VALIDOS = frozenset({ALCANCE_PAGADOS, ALCANCE_CERRADOS})

ESTADO_DOC_TODOS = "todos"
ESTADO_DOC_COMPLETOS = "completos"
ESTADO_DOC_CON_FALTANTES = "con_faltantes"
ESTADOS_DOC_OPCIONES = (
    (ESTADO_DOC_TODOS, "Todos"),
    (ESTADO_DOC_COMPLETOS, "Solo documentación completa"),
    (ESTADO_DOC_CON_FALTANTES, "Solo con faltantes documentales"),
)
ESTADOS_DOC_VALIDOS = frozenset(clave for clave, _ in ESTADOS_DOC_OPCIONES)

MODALIDADES_VALIDAS = frozenset(TipoFlujoGasto.values)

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
CAT_FACTURA_PROVEEDOR = "factura_proveedor"
CAT_OTROS_RESPALDOS = "otros_respaldos"
CAT_RESPALDOS = "respaldos"  # Alias retrocompatible -> factura_proveedor + otros_respaldos

CATEGORIAS_OPCIONES = (
    (CAT_BANCO, "Comprobantes bancarios"),
    (CAT_ATP, "Constancias ATP"),
    (CAT_FACTURA_PROVEEDOR, "Facturas de proveedor"),
    (CAT_OTROS_RESPALDOS, "Presupuestos, tickets y anexos"),
)
CATEGORIAS_TODAS = tuple(clave for clave, _ in CATEGORIAS_OPCIONES)
CATEGORIAS_VALIDAS = frozenset(CATEGORIAS_TODAS)
CARPETA_POR_CATEGORIA = {
    CAT_BANCO: "comprobantes_bancarios",
    CAT_ATP: "constancias_atp",
    CAT_FACTURA_PROVEEDOR: "facturas_proveedor",
    CAT_OTROS_RESPALDOS: "otros_respaldos",
}

TIPOS_OTROS_RESPALDOS = (
    Documento.Tipo.PRESUPUESTO_PROFORMA,
    Documento.Tipo.TICKET_NO_FISCAL,
    Documento.Tipo.ANEXO_SOLICITUD,
)
TIPOS_RESPALDO_RENDICION = (
    Documento.Tipo.FACTURA_PROVEEDOR,
    *TIPOS_OTROS_RESPALDOS,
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
_FORMATO_MONEDA_ARS = "$ #,##0.00"


class RendicionMensualError(Exception):
    """Error controlado al consultar o generar la rendición contable."""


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
            "para acceder a la rendición contable."
        )


def normalizar_categorias_incluir(incluir: Collection[str] | None) -> list[str]:
    """Normaliza categorías de inclusión manteniendo retrocompatibilidad con `respaldos`."""
    if incluir is None:
        return list(CATEGORIAS_TODAS)
    expandidas: set[str] = set()
    for item in incluir:
        if item == CAT_RESPALDOS:
            expandidas.add(CAT_FACTURA_PROVEEDOR)
            expandidas.add(CAT_OTROS_RESPALDOS)
        elif item in CATEGORIAS_VALIDAS:
            expandidas.add(item)
    return [cat for cat in CATEGORIAS_TODAS if cat in expandidas]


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


def _ruta_unica(base: str, rutas_usadas: set[str]) -> str:
    """Asegura unicidad de ruta interna en el ZIP sin colisiones case-insensitive."""
    candidato = base
    contador = 2
    while candidato.lower() in rutas_usadas:
        ruta_path = Path(base)
        parent = ruta_path.parent.as_posix()
        prefijo = "" if parent in ("", ".") else f"{parent}/"
        candidato = f"{prefijo}{ruta_path.stem}_{contador}{ruta_path.suffix}"
        contador += 1
    rutas_usadas.add(candidato.lower())
    return candidato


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

    return _ruta_unica(base, rutas_usadas)


def _validar_opciones(
    *,
    anio: int | None = None,
    mes: int | None = None,
    modo_periodo: str = MODO_PERIODO_MES,
    fecha_desde: date | None = None,
    fecha_hasta: date | None = None,
    alcance: str = ALCANCE_PAGADOS,
    organizacion: str = ORG_FECHA,
    incluir: Collection[str] | None = None,
    centro_costo_id: int | None = None,
    solicitante_id: int | None = None,
    proveedor: str = "",
    modalidad: str = "",
    solo_atp: bool = False,
    estado_documental: str = ESTADO_DOC_TODOS,
) -> dict[str, Any]:
    modo_norm = modo_periodo if modo_periodo in MODOS_PERIODO_VALIDOS else MODO_PERIODO_MES
    if modo_norm == MODO_PERIODO_RANGO:
        if fecha_desde is None or fecha_hasta is None:
            raise RendicionMensualError("Indicá fecha desde y fecha hasta para el rango.")
        if fecha_desde > fecha_hasta:
            raise RendicionMensualError(
                "La fecha desde no puede ser posterior a la fecha hasta."
            )
        inicio, fin = fecha_desde, fecha_hasta
        anio_res = inicio.year
        mes_res = inicio.month
    else:
        if anio is None or mes is None or not (1 <= anio <= 9999 and 1 <= mes <= 12):
            raise RendicionMensualError("Indicá un mes y año válidos.")
        ultimo_dia = calendar.monthrange(anio, mes)[1]
        inicio, fin = date(anio, mes, 1), date(anio, mes, ultimo_dia)
        anio_res, mes_res = anio, mes

    alcance_norm = alcance if alcance in ALCANCES_VALIDOS else ALCANCE_PAGADOS
    org_norm = organizacion if organizacion in ORGANIZACIONES_VALIDAS else ORG_FECHA
    modalidad_norm = modalidad if modalidad in MODALIDADES_VALIDAS else ""
    estado_doc_norm = (
        estado_documental if estado_documental in ESTADOS_DOC_VALIDOS else ESTADO_DOC_TODOS
    )

    if solicitante_id is not None and (
        isinstance(solicitante_id, bool)
        or not isinstance(solicitante_id, int)
        or solicitante_id <= 0
    ):
        raise RendicionMensualError("Seleccioná un solicitante válido.")
    proveedor_norm = (proveedor or "").strip()[:200]

    if incluir is None:
        categorias = CATEGORIAS_TODAS
    else:
        categorias = tuple(normalizar_categorias_incluir(incluir))
        if not categorias:
            raise RendicionMensualError(
                "Seleccioná al menos un tipo de documento para incluir en el paquete."
            )

    return {
        "modo_periodo": modo_norm,
        "anio": anio_res,
        "mes": mes_res,
        "inicio": inicio,
        "fin": fin,
        "alcance": alcance_norm,
        "organizacion": org_norm,
        "categorias": categorias,
        "centro_costo_id": centro_costo_id,
        "solicitante_id": solicitante_id,
        "proveedor": proveedor_norm,
        "modalidad": modalidad_norm,
        "solo_atp": bool(solo_atp),
        "estado_documental": estado_doc_norm,
    }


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


def _categoria_documento_respaldo(doc: Documento) -> str:
    if doc.tipo == Documento.Tipo.FACTURA_PROVEEDOR:
        return CAT_FACTURA_PROVEEDOR
    if doc.tipo == Documento.Tipo.COMPROBANTE_PAGO:
        return CAT_BANCO
    if doc.tipo == Documento.Tipo.CONSTANCIA_RETENCION_ATP:
        return CAT_ATP
    return CAT_OTROS_RESPALDOS


def _proveedores_por_solicitud(solicitud_ids: list[int]) -> dict[int, tuple[str, str]]:
    """Devuelve (titular_nombre, identificacion) de la última revisión por solicitud.

    SPEC-013: nunca consulta ni expone `cbu_alias` ni `correo_comprobante`.
    """
    if not solicitud_ids:
        return {}
    resultado: dict[int, tuple[str, str]] = {}
    revisiones = (
        RevisionDatosTransferencia.objects.filter(solicitud_id__in=solicitud_ids)
        .only("solicitud_id", "titular_nombre", "identificacion", "numero_revision")
        .order_by("solicitud_id", "-numero_revision", "-pk")
    )
    for rev in revisiones:
        if rev.solicitud_id not in resultado:
            resultado[rev.solicitud_id] = (
                (rev.titular_nombre or "").strip(),
                (rev.identificacion or "").strip(),
            )
    return resultado


def _ultima_revision(doc: Documento) -> RevisionDocumento | None:
    revisiones = list(doc.revisiones.all())
    if not revisiones:
        return None
    return max(revisiones, key=lambda rev: (rev.fecha, rev.id))


def _evaluar_estado_documental(
    pago: PagoExterno,
    *,
    banco_vigente: Documento | None,
    atp_vigente: Documento | None,
    facturas_vigentes: list[Documento],
) -> dict[str, Any]:
    return _construir_estado_documental(
        requiere_atp=pago.monto_retencion_atp > CERO,
        tiene_banco=banco_vigente is not None,
        tiene_factura=bool(facturas_vigentes),
        tiene_atp=atp_vigente is not None,
    )


def _construir_estado_documental(
    *,
    requiere_atp: bool,
    tiene_banco: bool,
    tiene_factura: bool,
    tiene_atp: bool,
) -> dict[str, Any]:
    if not requiere_atp:
        estado_atp = "no_aplica"
        texto_atp_csv = "No aplica"
    elif tiene_atp:
        estado_atp = "disponible"
        texto_atp_csv = "Sí"
    else:
        estado_atp = "faltante"
        texto_atp_csv = "No"

    faltantes: list[str] = []
    if not tiene_banco:
        faltantes.append("Comprobante bancario")
    if not tiene_factura:
        faltantes.append("Factura de proveedor")
    if requiere_atp and not tiene_atp:
        faltantes.append("Constancia ATP")

    return {
        "tiene_comprobante_bancario": tiene_banco,
        "tiene_factura_proveedor": tiene_factura,
        "tiene_constancia_atp": tiene_atp,
        "estado_atp": estado_atp,
        "texto_atp_csv": texto_atp_csv,
        "faltantes_documentales": faltantes,
        "documentacion_completa": not faltantes,
    }


def _normalizar_cuit_digitos(texto: str) -> str:
    """Extrae dígitos de un CUIT/CUIL ignorando prefijo CUIT/CUIL, guiones, puntos y espacios."""
    sin_prefijo = re.sub(r"^(?:cuit|cuil)\s*[:.]?\s*", "", (texto or "").strip(), flags=re.I)
    limpio = re.sub(r"[\s.\-/]", "", sin_prefijo)
    if len(limpio) >= 3 and limpio.isascii() and limpio.isdigit():
        return limpio
    return ""


def _expresion_cuit_limpio(expr: Any) -> Any:
    return Replace(
        Replace(
            Replace(
                Replace(expr, Value("-"), Value("")),
                Value("."),
                Value(""),
            ),
            Value(" "),
            Value(""),
        ),
        Value("/"),
        Value(""),
    )


def _filtrar_pagos_por_proveedor(qs: Any, proveedor: str) -> Any:
    """Filtra pagos por titular/CUIT de la última revisión o catálogo frecuente (SPEC-013 safe)."""
    consulta = (proveedor or "").strip()
    if not consulta:
        return qs

    ultima_transferencia = RevisionDatosTransferencia.objects.filter(
        solicitud_id=OuterRef("solicitud_id")
    ).order_by("-numero_revision", "-pk")
    qs = qs.alias(
        prov_nombre_vigente=Coalesce(
            Subquery(ultima_transferencia.values("titular_nombre")[:1]), Value("")
        ),
        prov_cuit_vigente=Coalesce(
            Subquery(ultima_transferencia.values("identificacion")[:1]), Value("")
        ),
        prov_cuit_limpio=_expresion_cuit_limpio(
            Coalesce(Subquery(ultima_transferencia.values("identificacion")[:1]), Value(""))
        ),
    )

    criterio = Q(prov_nombre_vigente__icontains=consulta) | Q(
        prov_cuit_vigente__icontains=consulta
    )
    digitos = _normalizar_cuit_digitos(consulta)
    if digitos:
        criterio |= Q(prov_cuit_limpio__icontains=digitos)

    # Incluye coincidencias del catálogo frecuente (sólo nombre e identificación, nunca CBU/correo).
    pf_qs = ProveedorFrecuente.objects.alias(
        cuit_limpio=_expresion_cuit_limpio(Coalesce(F("identificacion"), Value("")))
    )
    pf_crit = Q(nombre__icontains=consulta) | Q(identificacion__icontains=consulta)
    if digitos:
        pf_crit |= Q(cuit_limpio__icontains=digitos)
    for pf_nombre, pf_ident in pf_qs.filter(pf_crit).values_list("nombre", "identificacion"):
        nombre_limpio = (pf_nombre or "").strip()
        if nombre_limpio:
            criterio |= Q(prov_nombre_vigente__iexact=nombre_limpio)
        pf_digitos = _normalizar_cuit_digitos(pf_ident)
        if pf_digitos:
            criterio |= Q(prov_cuit_limpio=pf_digitos)

    return qs.filter(criterio)


def _pagos_y_contexto_rendicion(
    *,
    inicio: date,
    fin: date,
    alcance: str,
    categorias: tuple[str, ...] = CATEGORIAS_TODAS,
    centro_costo_id: int | None = None,
    solicitante_id: int | None = None,
    proveedor: str = "",
    modalidad: str = "",
    solo_atp: bool = False,
    estado_documental: str = ESTADO_DOC_TODOS,
) -> tuple[
    list[PagoExterno],
    dict[int, list[tuple[str, Documento]]],
    dict[int, dict[str, Any]],
    dict[int, tuple[str, str]],
]:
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
    if centro_costo_id is not None:
        qs = qs.filter(solicitud__centro_costo_id=centro_costo_id)
    if solicitante_id is not None:
        qs = qs.filter(solicitud__solicitante_id=solicitante_id)
    if proveedor:
        qs = _filtrar_pagos_por_proveedor(qs, proveedor)
    if modalidad:
        qs = qs.filter(solicitud__tipo_flujo=modalidad)
    if solo_atp:
        qs = qs.filter(monto_retencion_atp__gt=CERO)

    pagos = list(qs[: MAX_PAGOS_RENDICION + 1])
    if len(pagos) > MAX_PAGOS_RENDICION:
        raise RendicionMensualError(
            f"El período supera el límite operativo de {MAX_PAGOS_RENDICION} pagos por paquete."
        )
    if not pagos:
        return [], {}, {}, {}

    solicitud_ids = [pago.solicitud_id for pago in pagos]
    facturas_por_solicitud: dict[int, list[Documento]] = {sid: [] for sid in solicitud_ids}
    otros_por_solicitud: dict[int, list[Documento]] = {sid: [] for sid in solicitud_ids}

    # Vigencia y última revisión para comprobantes bancarios y constancias ATP.
    ids_pago_docs = {
        doc_id
        for pago in pagos
        for doc_id in (pago.comprobante_bancario_id, pago.constancia_atp_id)
        if doc_id is not None
    }
    docs_pago_validos: dict[int, Documento] = {}
    if ids_pago_docs:
        for doc in (
            Documento.objects.filter(pk__in=ids_pago_docs, sucesor__isnull=True)
            .prefetch_related("revisiones")
        ):
            ultima = _ultima_revision(doc)
            if ultima is not None and ultima.resultado == RevisionDocumento.Resultado.RECHAZADO:
                continue
            docs_pago_validos[doc.pk] = doc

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
        ultima = _ultima_revision(doc)
        if ultima is not None and ultima.resultado == RevisionDocumento.Resultado.RECHAZADO:
            continue
        sid = doc.solicitud_gasto_id
        if sid not in facturas_por_solicitud:
            continue
        if doc.tipo == Documento.Tipo.FACTURA_PROVEEDOR:
            facturas_por_solicitud[sid].append(doc)
        else:
            otros_por_solicitud[sid].append(doc)

    pagos_filtrados: list[PagoExterno] = []
    estados_por_pago: dict[int, dict[str, Any]] = {}
    docs_por_pago: dict[int, list[tuple[str, Documento]]] = {}

    for pago in pagos:
        banco_vigente = (
            docs_pago_validos.get(pago.comprobante_bancario_id)
            if pago.comprobante_bancario_id
            else None
        )
        atp_vigente = (
            docs_pago_validos.get(pago.constancia_atp_id)
            if pago.constancia_atp_id
            else None
        )
        estado_doc = _evaluar_estado_documental(
            pago,
            banco_vigente=banco_vigente,
            atp_vigente=atp_vigente,
            facturas_vigentes=facturas_por_solicitud.get(pago.solicitud_id, []),
        )
        if estado_documental == ESTADO_DOC_COMPLETOS and not estado_doc["documentacion_completa"]:
            continue
        if estado_documental == ESTADO_DOC_CON_FALTANTES and estado_doc["documentacion_completa"]:
            continue

        pagos_filtrados.append(pago)
        estados_por_pago[pago.pk] = estado_doc

        seleccion: list[tuple[str, Documento]] = []
        vistos: set[int] = set()
        candidatos: list[tuple[str, Documento | None]] = []
        if CAT_BANCO in categorias:
            candidatos.append((CAT_BANCO, banco_vigente))
        if CAT_ATP in categorias:
            candidatos.append((CAT_ATP, atp_vigente))
        if CAT_FACTURA_PROVEEDOR in categorias:
            for doc in facturas_por_solicitud.get(pago.solicitud_id, ()):
                candidatos.append((CAT_FACTURA_PROVEEDOR, doc))
        if CAT_OTROS_RESPALDOS in categorias:
            for doc in otros_por_solicitud.get(pago.solicitud_id, ()):
                candidatos.append((CAT_OTROS_RESPALDOS, doc))
        for cat, doc in candidatos:
            if doc is not None and doc.pk not in vistos:
                vistos.add(doc.pk)
                seleccion.append((cat, doc))
        docs_por_pago[pago.pk] = seleccion

    proveedores = _proveedores_por_solicitud([pago.solicitud_id for pago in pagos_filtrados])
    return pagos_filtrados, docs_por_pago, estados_por_pago, proveedores


def _etiqueta_periodo(modo_periodo: str, anio: int, mes: int, inicio: date, fin: date) -> str:
    if modo_periodo == MODO_PERIODO_RANGO:
        return f"{inicio:%d/%m/%Y} al {fin:%d/%m/%Y}"
    return f"{MESES_ES[mes - 1]} {anio}"


def resumen_rendicion_mensual(
    actor: Any,
    *,
    anio: int | None = None,
    mes: int | None = None,
    modo_periodo: str = MODO_PERIODO_MES,
    fecha_desde: date | None = None,
    fecha_hasta: date | None = None,
    alcance: str = ALCANCE_PAGADOS,
    organizacion: str = ORG_FECHA,
    incluir: Collection[str] | None = None,
    centro_costo_id: int | None = None,
    solicitante_id: int | None = None,
    proveedor: str = "",
    modalidad: str = "",
    solo_atp: bool = False,
    estado_documental: str = ESTADO_DOC_TODOS,
) -> dict[str, Any]:
    """Calcula la vista previa del paquete contable sin abrir archivos binarios en disco."""
    _exigir_permisos_rendicion(actor)
    opts = _validar_opciones(
        anio=anio,
        mes=mes,
        modo_periodo=modo_periodo,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
        alcance=alcance,
        organizacion=organizacion,
        incluir=incluir,
        centro_costo_id=centro_costo_id,
        solicitante_id=solicitante_id,
        proveedor=proveedor,
        modalidad=modalidad,
        solo_atp=solo_atp,
        estado_documental=estado_documental,
    )
    pagos, docs_por_pago, estados_por_pago, proveedores = _pagos_y_contexto_rendicion(
        inicio=opts["inicio"],
        fin=opts["fin"],
        alcance=opts["alcance"],
        categorias=opts["categorias"],
        centro_costo_id=opts["centro_costo_id"],
        solicitante_id=opts["solicitante_id"],
        proveedor=opts["proveedor"],
        modalidad=opts["modalidad"],
        solo_atp=opts["solo_atp"],
        estado_documental=opts["estado_documental"],
    )

    total_bruto = CERO
    total_atp = CERO
    total_neto = CERO
    cantidad_cerrados = 0
    cantidad_documentos = 0
    cantidad_completos = 0
    cantidad_con_faltantes = 0
    filas = []

    for pago in pagos:
        sol = pago.solicitud
        cerrada = hasattr(sol, "cierre") and sol.cierre is not None
        if cerrada:
            cantidad_cerrados += 1
        docs = docs_por_pago.get(pago.pk, [])
        estado_doc = estados_por_pago[pago.pk]
        if estado_doc["documentacion_completa"]:
            cantidad_completos += 1
        else:
            cantidad_con_faltantes += 1
        proveedor_nombre, cuit_proveedor = proveedores.get(sol.pk, ("", ""))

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
                "proveedor": proveedor_nombre,
                "cuit_proveedor": cuit_proveedor,
                "referencia_bancaria": pago.referencia_externa or "",
                "referencia_atp": pago.referencia_atp or "",
                "concepto": sol.concepto,
                "cerrada": cerrada,
                "monto_bruto": pago.monto_bruto,
                "monto_retencion_atp": pago.monto_retencion_atp,
                "monto_neto": pago.importe,
                "cantidad_documentos": len(docs),
                "tiene_comprobante_bancario": estado_doc["tiene_comprobante_bancario"],
                "tiene_factura_proveedor": estado_doc["tiene_factura_proveedor"],
                "tiene_constancia_atp": estado_doc["tiene_constancia_atp"],
                "estado_atp": estado_doc["estado_atp"],
                "faltantes_documentales": estado_doc["faltantes_documentales"],
                "documentacion_completa": estado_doc["documentacion_completa"],
            }
        )

    return {
        "modo_periodo": opts["modo_periodo"],
        "anio": opts["anio"],
        "mes": opts["mes"],
        "mes_nombre": MESES_ES[opts["mes"] - 1],
        "periodo_etiqueta": _etiqueta_periodo(
            opts["modo_periodo"], opts["anio"], opts["mes"], opts["inicio"], opts["fin"]
        ),
        "inicio": opts["inicio"],
        "fin": opts["fin"],
        "alcance": opts["alcance"],
        "organizacion": opts["organizacion"],
        "incluir": list(opts["categorias"]),
        "centro_costo_id": opts["centro_costo_id"],
        "solicitante_id": opts["solicitante_id"],
        "proveedor": opts["proveedor"],
        "modalidad": opts["modalidad"],
        "solo_atp": opts["solo_atp"],
        "estado_documental": opts["estado_documental"],
        "cantidad_pagos": len(pagos),
        "cantidad_cerrados": cantidad_cerrados,
        "cantidad_completos": cantidad_completos,
        "cantidad_con_faltantes": cantidad_con_faltantes,
        "cantidad_documentos": cantidad_documentos,
        "total_bruto": total_bruto,
        "total_atp": total_atp,
        "total_neto": total_neto,
        "filas": filas,
    }


def _formato_decimal_csv(valor: Decimal) -> str:
    """Formato decimal con coma para compatibilidad directa con Excel en español (AR)."""
    return f"{valor:.2f}".replace(".", ",")


def _generar_xlsx_resumen(
    filas_datos: list[dict[str, Any]],
    *,
    periodo_etiqueta: str,
    total_bruto: Decimal,
    total_atp: Decimal,
    total_neto: Decimal,
) -> bytes:
    """Genera `resumen_rendicion.xlsx` con formato moneda ARS, totales y anti-Formula Injection."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Rendición contable"

    encabezados = [
        "Solicitud",
        "Fecha de pago",
        "Modalidad",
        "Estado",
        "Cerrada",
        "Centro de costo",
        "Solicitante",
        "Proveedor",
        "CUIT proveedor",
        "Concepto",
        "Referencia bancaria",
        "Referencia ATP",
        "Monto bruto (ARS)",
        "Retención ATP (ARS)",
        "Neto transferido (ARS)",
        "Comprobante bancario",
        "Factura de proveedor",
        "Constancia ATP",
        "Faltantes documentales",
        "Archivos incluidos",
        "Observaciones",
    ]
    ws.append(encabezados)

    header_fill = PatternFill(start_color="EDF3F8", end_color="EDF3F8", fill_type="solid")
    header_font = Font(bold=True, color="111827")
    thin_side = Side(style="thin", color="D5D5CE")
    header_border = Border(bottom=Side(style="medium", color="184C7B"))
    total_border = Border(top=Side(style="medium", color="184C7B"), bottom=thin_side)
    total_fill = PatternFill(start_color="FAFAFA", end_color="FAFAFA", fill_type="solid")
    total_font = Font(bold=True, color="111827")

    for col_idx in range(1, len(encabezados) + 1):
        celda = ws.cell(row=1, column=col_idx)
        celda.font = header_font
        celda.fill = header_fill
        celda.border = header_border
        celda.alignment = Alignment(vertical="center")

    ws.freeze_panes = "A2"

    columnas_moneda = {13, 14, 15}
    for fila in filas_datos:
        valores = [
            fila["solicitud_id"],
            fila["fecha_pago"].isoformat(),
            sanitizar_celda_csv(fila["modalidad"]),
            sanitizar_celda_csv(fila["estado_solicitud"]),
            fila["cerrada"],
            sanitizar_celda_csv(fila["centro_costo"]),
            sanitizar_celda_csv(fila["solicitante"]),
            sanitizar_celda_csv(fila["proveedor"]),
            sanitizar_celda_csv(fila["cuit_proveedor"]),
            sanitizar_celda_csv(fila["concepto"]),
            sanitizar_celda_csv(fila["referencia_bancaria"]),
            sanitizar_celda_csv(fila["referencia_atp"]),
            fila["monto_bruto"],
            fila["monto_retencion_atp"],
            fila["monto_neto"],
            fila["tiene_comprobante_bancario"],
            fila["tiene_factura_proveedor"],
            fila["tiene_constancia_atp"],
            sanitizar_celda_csv(fila["faltantes_documentales"]),
            sanitizar_celda_csv(fila["archivos_incluidos"]),
            sanitizar_celda_csv(fila["observaciones"]),
        ]
        ws.append(valores)
        row_num = ws.max_row
        for col_idx in columnas_moneda:
            celda = ws.cell(row=row_num, column=col_idx)
            celda.number_format = _FORMATO_MONEDA_ARS

    fila_totales = [
        f"Totales ({sanitizar_celda_csv(periodo_etiqueta)})",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
        f"{len(filas_datos)} pago(s)",
        "",
        "",
        total_bruto,
        total_atp,
        total_neto,
        "",
        "",
        "",
        "",
        "",
        "",
    ]
    ws.append(fila_totales)
    row_tot = ws.max_row
    for col_idx in range(1, len(encabezados) + 1):
        celda = ws.cell(row=row_tot, column=col_idx)
        celda.font = total_font
        celda.fill = total_fill
        celda.border = total_border
        if col_idx in columnas_moneda:
            celda.number_format = _FORMATO_MONEDA_ARS

    for col_idx in range(1, len(encabezados) + 1):
        col_letter = get_column_letter(col_idx)
        max_len = len(str(encabezados[col_idx - 1]))
        for row_idx in range(2, ws.max_row + 1):
            val = ws.cell(row=row_idx, column=col_idx).value
            if val is not None:
                if col_idx in columnas_moneda and isinstance(val, Decimal):
                    largo = len(f"$ {val:,.2f}")
                else:
                    largo = len(str(val))
                if largo > max_len:
                    max_len = largo
        ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 42)

    salida = io.BytesIO()
    wb.save(salida)
    return salida.getvalue()


def generar_zip_rendicion_mensual(
    actor: Any,
    *,
    anio: int | None = None,
    mes: int | None = None,
    modo_periodo: str = MODO_PERIODO_MES,
    fecha_desde: date | None = None,
    fecha_hasta: date | None = None,
    alcance: str = ALCANCE_PAGADOS,
    organizacion: str = ORG_FECHA,
    incluir: Collection[str] | None = None,
    centro_costo_id: int | None = None,
    solicitante_id: int | None = None,
    proveedor: str = "",
    modalidad: str = "",
    solo_atp: bool = False,
    estado_documental: str = ESTADO_DOC_TODOS,
) -> tuple[SpooledTemporaryFile, str]:
    """Genera paquete ZIP con respaldos autorizados, indice.csv y resumen_rendicion.xlsx."""
    _exigir_permisos_rendicion(actor)
    opts = _validar_opciones(
        anio=anio,
        mes=mes,
        modo_periodo=modo_periodo,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
        alcance=alcance,
        organizacion=organizacion,
        incluir=incluir,
        centro_costo_id=centro_costo_id,
        solicitante_id=solicitante_id,
        proveedor=proveedor,
        modalidad=modalidad,
        solo_atp=solo_atp,
        estado_documental=estado_documental,
    )
    pagos, docs_por_pago, estados_por_pago, proveedores = _pagos_y_contexto_rendicion(
        inicio=opts["inicio"],
        fin=opts["fin"],
        alcance=opts["alcance"],
        categorias=opts["categorias"],
        centro_costo_id=opts["centro_costo_id"],
        solicitante_id=opts["solicitante_id"],
        proveedor=opts["proveedor"],
        modalidad=opts["modalidad"],
        solo_atp=opts["solo_atp"],
        estado_documental=opts["estado_documental"],
    )
    if not pagos:
        raise RendicionMensualError("No hay pagos registrados para el período y filtros elegidos.")

    storage = almacenamiento()
    spooled = SpooledTemporaryFile(max_size=SPOOL_MAX_MEM_BYTES, mode="w+b")
    bytes_acumulados = 0
    rutas_usadas: set[str] = set()
    filas_csv: list[list[str]] = []
    filas_xlsx: list[dict[str, Any]] = []
    total_bruto = CERO
    total_atp = CERO
    total_neto = CERO

    try:
        with ZipFile(spooled, mode="w", compression=ZIP_STORED) as paquete:
            for pago in pagos:
                sol = pago.solicitud
                cerrada = hasattr(sol, "cierre") and sol.cierre is not None
                estado_doc = estados_por_pago[pago.pk]
                proveedor_nombre, cuit_proveedor = proveedores.get(sol.pk, ("", ""))
                incluidos: list[str] = []
                observaciones: list[str] = []
                categorias_intentadas: set[str] = set()
                categorias_recuperadas: set[str] = set()

                for categoria, doc in docs_por_pago.get(pago.pk, []):
                    categorias_intentadas.add(categoria)
                    ruta_interna = _ruta_interna_zip(
                        pago=pago,
                        categoria=categoria,
                        doc=doc,
                        organizacion=opts["organizacion"],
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
                        categorias_recuperadas.add(categoria)
                    except (DocumentoNoVisible, OSError):
                        observaciones.append(f"No disponible: {Path(ruta_interna).name}")

                # Si falló la recuperación de una categoría obligatoria, reflejarlo en CSV/XLSX.
                tiene_banco_eff = estado_doc["tiene_comprobante_bancario"] and not (
                    CAT_BANCO in categorias_intentadas and CAT_BANCO not in categorias_recuperadas
                )
                tiene_factura_eff = estado_doc["tiene_factura_proveedor"] and not (
                    CAT_FACTURA_PROVEEDOR in categorias_intentadas
                    and CAT_FACTURA_PROVEEDOR not in categorias_recuperadas
                )
                tiene_atp_eff = estado_doc["tiene_constancia_atp"] and not (
                    CAT_ATP in categorias_intentadas and CAT_ATP not in categorias_recuperadas
                )
                estado_doc_eff = _construir_estado_documental(
                    requiere_atp=pago.monto_retencion_atp > CERO,
                    tiene_banco=tiene_banco_eff,
                    tiene_factura=tiene_factura_eff,
                    tiene_atp=tiene_atp_eff,
                )

                total_bruto += pago.monto_bruto
                total_atp += pago.monto_retencion_atp
                total_neto += pago.importe

                centro_nombre = sol.centro_costo.nombre if sol.centro_costo else "Sin asignar"
                solicitante_nombre = _nombre_solicitante(sol)
                faltantes_txt = ", ".join(estado_doc_eff["faltantes_documentales"])
                incluidos_txt = " | ".join(incluidos)
                obs_txt = " | ".join(observaciones)
                tiene_banco_txt = "Sí" if estado_doc_eff["tiene_comprobante_bancario"] else "No"
                tiene_fact_txt = "Sí" if estado_doc_eff["tiene_factura_proveedor"] else "No"
                tiene_atp_txt = estado_doc_eff["texto_atp_csv"]

                # SPEC-013: nunca incluir CBU, alias ni correo bancario en indice.csv ni xlsx.
                filas_csv.append(
                    [
                        str(sol.pk),
                        pago.fecha_pago.isoformat(),
                        sanitizar_celda_csv(sol.get_tipo_flujo_display()),
                        sanitizar_celda_csv(sol.get_estado_display()),
                        "Sí" if cerrada else "No",
                        sanitizar_celda_csv(centro_nombre),
                        sanitizar_celda_csv(solicitante_nombre),
                        sanitizar_celda_csv(proveedor_nombre),
                        sanitizar_celda_csv(cuit_proveedor),
                        sanitizar_celda_csv(sol.concepto),
                        sanitizar_celda_csv(pago.referencia_externa or ""),
                        sanitizar_celda_csv(pago.referencia_atp or ""),
                        _formato_decimal_csv(pago.monto_bruto),
                        _formato_decimal_csv(pago.monto_retencion_atp),
                        _formato_decimal_csv(pago.importe),
                        tiene_banco_txt,
                        tiene_fact_txt,
                        tiene_atp_txt,
                        sanitizar_celda_csv(faltantes_txt),
                        sanitizar_celda_csv(incluidos_txt),
                        sanitizar_celda_csv(obs_txt),
                    ]
                )
                filas_xlsx.append(
                    {
                        "solicitud_id": sol.pk,
                        "fecha_pago": pago.fecha_pago,
                        "modalidad": sol.get_tipo_flujo_display(),
                        "estado_solicitud": sol.get_estado_display(),
                        "cerrada": "Sí" if cerrada else "No",
                        "centro_costo": centro_nombre,
                        "solicitante": solicitante_nombre,
                        "proveedor": proveedor_nombre,
                        "cuit_proveedor": cuit_proveedor,
                        "concepto": sol.concepto,
                        "referencia_bancaria": pago.referencia_externa or "",
                        "referencia_atp": pago.referencia_atp or "",
                        "monto_bruto": pago.monto_bruto,
                        "monto_retencion_atp": pago.monto_retencion_atp,
                        "monto_neto": pago.importe,
                        "tiene_comprobante_bancario": tiene_banco_txt,
                        "tiene_factura_proveedor": tiene_fact_txt,
                        "tiene_constancia_atp": tiene_atp_txt,
                        "faltantes_documentales": faltantes_txt,
                        "archivos_incluidos": incluidos_txt,
                        "observaciones": obs_txt,
                    }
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
                    "proveedor",
                    "cuit_proveedor",
                    "concepto",
                    "referencia_bancaria",
                    "referencia_atp",
                    "monto_bruto_ars",
                    "retencion_atp_ars",
                    "neto_transferido_ars",
                    "tiene_comprobante_bancario",
                    "tiene_factura_proveedor",
                    "tiene_constancia_atp",
                    "faltantes_documentales",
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

            periodo_etiqueta = _etiqueta_periodo(
                opts["modo_periodo"], opts["anio"], opts["mes"], opts["inicio"], opts["fin"]
            )
            xlsx_bytes = _generar_xlsx_resumen(
                filas_xlsx,
                periodo_etiqueta=periodo_etiqueta,
                total_bruto=total_bruto,
                total_atp=total_atp,
                total_neto=total_neto,
            )
            paquete.writestr(
                "resumen_rendicion.xlsx",
                xlsx_bytes,
                compress_type=ZIP_DEFLATED,
            )
    except Exception:
        spooled.close()
        raise

    spooled.seek(0)
    sufijo = "_cerrados" if opts["alcance"] == ALCANCE_CERRADOS else ""
    if opts["modo_periodo"] == MODO_PERIODO_RANGO:
        nombre_zip = (
            f"rendicion_gastos_{opts['inicio']:%Y%m%d}_{opts['fin']:%Y%m%d}{sufijo}.zip"
        )
    else:
        nombre_zip = f"rendicion_gastos_{opts['anio']}_{opts['mes']:02d}{sufijo}.zip"
    return spooled, nombre_zip


def documentos_descargables_solicitud(
    actor: Any, solicitud: Any
) -> list[tuple[str, Documento, str]]:
    """Lista los documentos vigentes no rechazados y visibles para descarga ZIP individual."""
    if actor is None or not has_capability(actor, "documentos.recuperar_contenido"):
        return []

    puede_ver_metadatos_revision = has_capability(actor, "documentos.consultar_metadatos")
    candidatos_raw: list[tuple[str, Documento]] = []
    vistos: set[int] = set()
    revision_por_doc: dict[int, str] = {}

    pago = getattr(solicitud, "pago_externo", None)
    if pago is not None:
        ids_pago = [
            doc_id
            for doc_id in (pago.comprobante_bancario_id, pago.constancia_atp_id)
            if doc_id is not None
        ]
        docs_pago_vigentes: dict[int, Documento] = {}
        if ids_pago:
            for doc in (
                Documento.objects.filter(pk__in=ids_pago, sucesor__isnull=True)
                .prefetch_related("revisiones")
            ):
                ultima = _ultima_revision(doc)
                if ultima is not None and ultima.resultado == RevisionDocumento.Resultado.RECHAZADO:
                    continue
                docs_pago_vigentes[doc.pk] = doc
                if puede_ver_metadatos_revision:
                    revision_por_doc[doc.pk] = (
                        ultima.get_resultado_display() if ultima else "Sin revisión"
                    )
        for cat_pago, doc_id in (
            (CAT_BANCO, pago.comprobante_bancario_id),
            (CAT_ATP, pago.constancia_atp_id),
        ):
            if doc_id and doc_id in docs_pago_vigentes and doc_id not in vistos:
                vistos.add(doc_id)
                candidatos_raw.append((cat_pago, docs_pago_vigentes[doc_id]))

    respaldos_vigentes = (
        Documento.objects.filter(
            solicitud_gasto_id=solicitud.pk,
            sucesor__isnull=True,
            tipo__in=TIPOS_RESPALDO_RENDICION,
        )
        .prefetch_related("revisiones")
        .order_by("id")
    )
    for doc in respaldos_vigentes:
        ultima = _ultima_revision(doc)
        if ultima is not None and ultima.resultado == RevisionDocumento.Resultado.RECHAZADO:
            continue
        if puede_ver_metadatos_revision:
            revision_por_doc[doc.pk] = (
                ultima.get_resultado_display() if ultima else "Sin revisión"
            )
        if doc.pk not in vistos:
            vistos.add(doc.pk)
            candidatos_raw.append((_categoria_documento_respaldo(doc), doc))

    if not candidatos_raw:
        return []

    ids_candidatos = [doc.pk for _, doc in candidatos_raw]
    ids_visibles = set(
        documentos_visibles(actor).filter(pk__in=ids_candidatos).values_list("pk", flat=True)
    )
    return [
        (cat, doc, revision_por_doc.get(doc.pk, "") if puede_ver_metadatos_revision else "")
        for cat, doc in candidatos_raw
        if doc.pk in ids_visibles
    ]


def generar_zip_documentos_solicitud(
    actor: Any, solicitud: Any
) -> tuple[SpooledTemporaryFile, str]:
    """Genera el ZIP individual `gasto_<id>_documentos.zip` con docs vigentes e `indice.csv`."""
    if actor is None or not has_capability(actor, "documentos.recuperar_contenido"):
        raise PermissionDenied("No tenés permiso para descargar documentos.")

    docs = documentos_descargables_solicitud(actor, solicitud)
    if not docs:
        raise RendicionMensualError(
            "No hay documentos vigentes disponibles para descargar en este trámite."
        )

    puede_ver_proveedor = bool(
        actor.subject_id == solicitud.solicitante_id
        or has_capability(actor, "gastos.registrar_pago")
        or puede_descargar_rendicion_mensual(actor)
    )
    proveedor_nombre, cuit_proveedor = (
        _proveedores_por_solicitud([solicitud.pk]).get(solicitud.pk, ("", ""))
        if puede_ver_proveedor
        else ("", "")
    )
    centro_nombre = solicitud.centro_costo.nombre if solicitud.centro_costo else "Sin asignar"
    pago = getattr(solicitud, "pago_externo", None)

    storage = almacenamiento()
    spooled = SpooledTemporaryFile(max_size=SPOOL_MAX_MEM_BYTES, mode="w+b")
    bytes_acumulados = 0
    rutas_usadas: set[str] = set()
    filas_csv: list[list[str]] = []
    incluidos_count = 0

    try:
        with ZipFile(spooled, mode="w", compression=ZIP_STORED) as paquete:
            for categoria, doc, estado_revision in docs:
                carpeta = CARPETA_POR_CATEGORIA.get(categoria, "documentos")
                nombre_base = _nombre_archivo_base(doc)
                ruta_interna = _ruta_unica(f"{carpeta}/{nombre_base}", rutas_usadas)
                observacion = ""
                archivo_en_zip = ""
                try:
                    doc_autorizado = obtener_archivo(actor=actor, documento_id=doc.pk)
                    if bytes_acumulados + doc_autorizado.tamano > MAX_BYTES_RENDICION:
                        raise RendicionMensualError(
                            "El paquete supera el límite operativo de 100 MiB."
                        )
                    with storage.open(doc_autorizado.archivo, "rb") as origen:
                        with paquete.open(ruta_interna, "w") as destino:
                            while chunk := origen.read(65536):
                                bytes_acumulados += len(chunk)
                                if bytes_acumulados > MAX_BYTES_RENDICION:
                                    raise RendicionMensualError(
                                        "El paquete supera el límite operativo de 100 MiB."
                                    )
                                destino.write(chunk)
                    archivo_en_zip = ruta_interna
                    incluidos_count += 1
                except (DocumentoNoVisible, OSError):
                    observacion = f"No disponible: {Path(ruta_interna).name}"

                # SPEC-013: nunca incluir CBU, alias ni correo bancario.
                filas_csv.append(
                    [
                        str(solicitud.pk),
                        sanitizar_celda_csv(solicitud.concepto),
                        sanitizar_celda_csv(solicitud.get_tipo_flujo_display()),
                        sanitizar_celda_csv(solicitud.get_estado_display()),
                        sanitizar_celda_csv(centro_nombre),
                        sanitizar_celda_csv(proveedor_nombre),
                        sanitizar_celda_csv(cuit_proveedor),
                        pago.fecha_pago.isoformat() if pago is not None else "",
                        sanitizar_celda_csv(doc.get_tipo_display()),
                        sanitizar_celda_csv(categoria),
                        f"v{doc.version}",
                        sanitizar_celda_csv(doc.nombre_original),
                        sanitizar_celda_csv(estado_revision),
                        sanitizar_celda_csv(archivo_en_zip),
                        sanitizar_celda_csv(observacion),
                    ]
                )

            if incluidos_count == 0:
                raise RendicionMensualError(
                    "No se pudo recuperar ningún documento vigente para este trámite."
                )

            buffer_csv = io.StringIO()
            escritor = csv.writer(buffer_csv, delimiter=";", lineterminator="\r\n")
            escritor.writerow(
                [
                    "solicitud_id",
                    "concepto",
                    "modalidad",
                    "estado_solicitud",
                    "centro_costo",
                    "proveedor",
                    "cuit_proveedor",
                    "fecha_pago",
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
    return spooled, f"gasto_{solicitud.pk}_documentos.zip"
