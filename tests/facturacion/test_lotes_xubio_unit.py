"""Pruebas unitarias sin BD ni red para Centro de Lotes Xubio y exportación Excel (#255)."""

from __future__ import annotations

import io
import math
import struct
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import openpyxl
import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.template.loader import render_to_string
from django.test import RequestFactory

from facturacion.choices import CondicionIVA
from facturacion.forms import FiltroFacturacionForm
from facturacion.lotes_xubio import (
    CLASIFICACION_ADVERTENCIA,
    CLASIFICACION_BLOQUEADA,
    CLASIFICACION_LISTA,
    _evaluar_solicitudes_para_lote,
    exigir_permiso_lotes_xubio,
    validar_parametros_lote_excel,
)
from facturacion.models import ItemLoteExportacionXubio, LoteExportacionXubio
from facturacion.xubio_excel import (
    ENCABEZADOS_CLIENTES,
    ENCABEZADOS_FACTURAS,
    generar_clientes_xlsx,
    generar_facturas_xls,
    generar_instrucciones_importacion,
    generar_zip_lote_excel,
    sanitizar_celda_texto,
)
from facturacion.xubio_mapeos import (
    MODO_IVA_EXENTO_SIN_IVA,
    MODO_IVA_GRAVADO_NETO_MAS_IVA,
    MODO_IVA_GRAVADO_PRECIO_FINAL,
    calcular_importes_excel_xubio,
    calcular_importes_iva,
    mapear_condicion_iva,
    resolver_centro_costo_xubio,
    resolver_producto_xubio,
    resumen_configuracion_xubio,
    resumen_parametros_fiscales_linea,
)
from identidad.services import Actor

CUIT_A = "30712345671"
CUIT_B = "30700000016"


# --- Lector mínimo puro de BIFF8 (.xls) para inspeccionar salida real de xlwt sin xlrd ---


def _leer_ole2_workbook_stream(data: bytes) -> bytes:
    """Extrae el stream `Workbook` de un archivo OLE2 CFBF generado por `xlwt`."""
    assert data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "Firma OLE2 BIFF8 inválida."
    sector_shift = struct.unpack_from("<H", data, 30)[0]
    sector_size = 1 << sector_shift
    first_dir_sector = struct.unpack_from("<i", data, 48)[0]

    difat = list(struct.unpack_from("<109i", data, 76))
    fat_sectors = [s for s in difat if s >= 0]
    fat: list[int] = []
    for sec in fat_sectors:
        off = (sec + 1) * sector_size
        fat.extend(struct.unpack_from(f"<{sector_size // 4}i", data, off))

    def _leer_cadena(inicio: int) -> bytes:
        out = bytearray()
        sec = inicio
        while sec >= 0 and sec not in (0xFFFFFFFE, -2, -1):
            off = (sec + 1) * sector_size
            out.extend(data[off : off + sector_size])
            sec = fat[sec]
        return bytes(out)

    dir_bytes = _leer_cadena(first_dir_sector)
    for pos in range(0, len(dir_bytes), 128):
        entry = dir_bytes[pos : pos + 128]
        name_len = struct.unpack_from("<H", entry, 64)[0]
        if name_len <= 2:
            continue
        nombre = entry[: name_len - 2].decode("utf-16le", errors="ignore")
        if nombre.lower() == "workbook":
            start_sec = struct.unpack_from("<i", entry, 116)[0]
            size = struct.unpack_from("<I", entry, 120)[0]
            return _leer_cadena(start_sec)[:size]
    raise AssertionError("No se encontró el stream Workbook en el archivo .xls.")


def _parsear_sst(payloads: list[bytes]) -> list[str]:
    """Decodifica tabla SST BIFF8 (con soporte de registros CONTINUE)."""
    stream = payloads[0]
    cont_idx = 0
    pos = 8
    total_unique = struct.unpack_from("<I", stream, 4)[0]
    cadenas: list[str] = []

    def _asegurar(n: int) -> None:
        nonlocal stream, cont_idx, pos
        if pos + n <= len(stream):
            return
        cont_idx += 1
        stream = payloads[cont_idx]
        pos = 0

    for _ in range(total_unique):
        _asegurar(3)
        char_count = struct.unpack_from("<H", stream, pos)[0]
        flags = stream[pos + 2]
        pos += 3
        rich_runs = 0
        ext_size = 0
        if flags & 0x08:
            rich_runs = struct.unpack_from("<H", stream, pos)[0]
            pos += 2
        if flags & 0x04:
            ext_size = struct.unpack_from("<I", stream, pos)[0]
            pos += 4
        is_utf16 = bool(flags & 0x01)
        partes: list[str] = []
        restantes = char_count
        while restantes > 0:
            if pos >= len(stream):
                cont_idx += 1
                stream = payloads[cont_idx]
                is_utf16 = bool(stream[0] & 0x01)
                pos = 1
            bytes_por_char = 2 if is_utf16 else 1
            disponibles = (len(stream) - pos) // bytes_por_char
            tomar = min(restantes, disponibles)
            chunk = stream[pos : pos + tomar * bytes_por_char]
            partes.append(chunk.decode("utf-16le" if is_utf16 else "latin-1"))
            pos += tomar * bytes_por_char
            restantes -= tomar
        pos += rich_runs * 4 + ext_size
        cadenas.append("".join(partes))
    return cadenas


def _decodificar_rk(rk_val: int) -> float | int:
    if rk_val & 0x02:
        val: float | int = rk_val >> 2
    else:
        val = struct.unpack("<d", struct.pack("<II", 0, rk_val & 0xFFFFFFFC))[0]
    if rk_val & 0x01:
        val = val / 100.0
    return val


def _leer_xls_biff8(data: bytes) -> tuple[list[str], dict[tuple[int, int], Any], dict[int, str]]:
    """Parsea hojas, celdas `(fila, col) -> valor` y formatos numéricos de un `.xls`."""
    wb = _leer_ole2_workbook_stream(data)
    registros: list[tuple[int, bytes]] = []
    pos = 0
    while pos + 4 <= len(wb):
        rec_id, rec_len = struct.unpack_from("<HH", wb, pos)
        registros.append((rec_id, wb[pos + 4 : pos + 4 + rec_len]))
        pos += 4 + rec_len

    hojas: list[str] = []
    sst_chunks: list[bytes] = []
    leyendo_sst = False
    formatos: dict[int, str] = {}
    xfs_fmt_idx: list[int] = []
    celdas: dict[tuple[int, int], Any] = {}
    celda_xf: dict[tuple[int, int], int] = {}

    for rec_id, payload in registros:
        if rec_id == 0x00FC:  # SST
            sst_chunks = [payload]
            leyendo_sst = True
            continue
        if rec_id == 0x003C and leyendo_sst:  # CONTINUE
            sst_chunks.append(payload)
            continue
        leyendo_sst = False

        if rec_id == 0x0085:  # BOUNDSHEET
            cch = payload[6]
            flags = payload[7]
            raw_name = payload[8 : 8 + cch * (2 if flags & 0x01 else 1)]
            hojas.append(raw_name.decode("utf-16le" if flags & 0x01 else "latin-1"))
        elif rec_id == 0x041E:  # FORMAT
            fmt_idx = struct.unpack_from("<H", payload, 0)[0]
            cch = struct.unpack_from("<H", payload, 2)[0]
            flags = payload[4]
            raw_fmt = payload[5 : 5 + cch * (2 if flags & 0x01 else 1)]
            formatos[fmt_idx] = raw_fmt.decode("utf-16le" if flags & 0x01 else "latin-1")
        elif rec_id == 0x00E0:  # XF
            xfs_fmt_idx.append(struct.unpack_from("<H", payload, 2)[0])

    sst = _parsear_sst(sst_chunks) if sst_chunks else []

    for rec_id, payload in registros:
        if rec_id == 0x00FD:  # LABELSST
            row, col, xf, sst_idx = struct.unpack_from("<HHHI", payload, 0)
            celdas[(row, col)] = sst[sst_idx]
            celda_xf[(row, col)] = xf
        elif rec_id == 0x0203:  # NUMBER
            row, col, xf, num = struct.unpack_from("<HHHd", payload, 0)
            celdas[(row, col)] = num
            celda_xf[(row, col)] = xf
        elif rec_id == 0x027E:  # RK
            row, col, xf, rk = struct.unpack_from("<HHHi", payload, 0)
            celdas[(row, col)] = _decodificar_rk(rk)
            celda_xf[(row, col)] = xf
        elif rec_id == 0x00BD:  # MULRK
            row, col_first = struct.unpack_from("<HH", payload, 0)
            col_last = struct.unpack_from("<H", payload, len(payload) - 2)[0]
            off = 4
            for col in range(col_first, col_last + 1):
                xf, rk = struct.unpack_from("<Hi", payload, off)
                celdas[(row, col)] = _decodificar_rk(rk)
                celda_xf[(row, col)] = xf
                off += 6

    fmt_por_celda: dict[int, str] = {}
    for (_, col), xf in celda_xf.items():
        if xf < len(xfs_fmt_idx):
            f_idx = xfs_fmt_idx[xf]
            if f_idx in formatos:
                fmt_por_celda[col] = formatos[f_idx]
    return hojas, celdas, fmt_por_celda


def _item_sintetico(**overrides: Any) -> SimpleNamespace:
    base = {
        "pk": 1,
        "solicitud_id": 410,
        "numero_control": 1,
        "marca_conciliacion": "COOP-SOL-410",
        "nombre_cliente_canonico": "Organización Demo S.A.",
        "cuit_receptor": CUIT_A,
        "condicion_iva_xubio": "Responsable Inscripto",
        "email_cliente": "facturas@ejemplo.invalid",
        "producto_xubio": "Servicios Cooperadora",
        "centro_costo_xubio": "GISTAQ",
        "importe_exportado": Decimal("1210.00"),
        "detalle_exportado": "Análisis de laboratorio síntesis",
        "estado": "PENDIENTE",
        "get_estado_display": lambda: "Pendiente",
        "motivo_cancelacion": "",
        "detalle_error": "",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _solicitud_sintetica(**overrides: Any) -> SimpleNamespace:
    base = {
        "pk": 410,
        "numero_visible": 410,
        "estado": "PRESENTADA",
        "get_estado_display": lambda: "Presentada",
        "nombre_receptor": "Organización Demo S.A.",
        "cuit_receptor": CUIT_A,
        "condicion_iva": CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        "get_condicion_iva_display": lambda: "IVA Responsable Inscripto",
        "email_envio_factura": "facturas@ejemplo.invalid",
        "producto_servicio": "ANALISIS",
        "get_producto_servicio_display": lambda: "Análisis",
        "centro_costo": "GISTAQ",
        "modalidad_cobro": "CUENTA_CORRIENTE",
        "get_modalidad_cobro_display": lambda: "Cuenta corriente",
        "detalle_factura": "Ensayo de materiales",
        "importe_factura": Decimal("1210.00"),
        "fecha_presentacion": datetime(2026, 12, 18, 10, 30, tzinfo=UTC),
        "tiene_factura_vigente": False,
        "en_lote_pendiente": False,
        "tiene_cobro_confirmado": False,
        "pago_inicial_sin_confirmar": False,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


# --- 1. Mapeos de las 10 CondicionIVA, productos y centros de costo ---


@pytest.mark.parametrize(
    ("condicion", "excel_esperado", "codigo_esperado"),
    [
        (CondicionIVA.IVA_RESPONSABLE_INSCRIPTO, "Responsable Inscripto", "RI"),
        (CondicionIVA.IVA_SUJETO_EXENTO, "Exento", "EX"),
        (CondicionIVA.CONSUMIDOR_FINAL, "Consumidor Final", "CF"),
        (CondicionIVA.RESPONSABLE_MONOTRIBUTO, "Monotributista", "MT"),
        (CondicionIVA.CLIENTE_EXTERIOR, "Exterior", "CE"),
        (CondicionIVA.IVA_NO_ALCANZADO, "IVA no alcanzado", "NA"),
    ],
)
def test_mapear_condicion_iva_seis_exactas(condicion, excel_esperado, codigo_esperado):
    res = mapear_condicion_iva(condicion)
    assert res.excel == excel_esperado
    assert res.codigo_api == codigo_esperado
    assert res.bloqueado is False
    assert res.advertencia is None
    assert res.desde_override is False


@pytest.mark.parametrize(
    ("condicion", "excel_propuesto", "codigo_propuesto"),
    [
        (CondicionIVA.IVA_RI_AGENTE_PERCEPCION, "Responsable Inscripto", "RI"),
        (CondicionIVA.MONOTRIBUTO_SOCIAL, "Monotributista", "MT"),
        (CondicionIVA.IVA_LIBERADO_19640, "Exento", "EX"),
    ],
)
def test_mapear_condicion_iva_tres_ambiguas_con_advertencia_y_override(
    condicion, excel_propuesto, codigo_propuesto
):
    res_sin_override = mapear_condicion_iva(condicion)
    assert res_sin_override.bloqueado is False
    assert res_sin_override.excel == excel_propuesto
    assert res_sin_override.codigo_api == codigo_propuesto
    assert res_sin_override.advertencia is not None

    # Override por código API elimina advertencia y respeta categoría exacta de Xubio
    res_override = mapear_condicion_iva(condicion, overrides={condicion: "EX"})
    assert res_override.bloqueado is False
    assert res_override.advertencia is None
    assert res_override.desde_override is True
    assert res_override.excel == "Exento"
    assert res_override.codigo_api == "EX"


def test_mapear_condicion_iva_proveedor_exterior_bloqueado_salvo_override():
    res_bloq = mapear_condicion_iva(CondicionIVA.PROVEEDOR_EXTERIOR)
    assert res_bloq.bloqueado is True
    assert res_bloq.excel is None
    assert res_bloq.motivo_bloqueo

    res_ok = mapear_condicion_iva(
        CondicionIVA.PROVEEDOR_EXTERIOR,
        overrides='{"PROVEEDOR_EXTERIOR": "Exterior"}',
    )
    assert res_ok.bloqueado is False
    assert res_ok.excel == "Exterior"
    assert res_ok.codigo_api == "CE"
    assert res_ok.desde_override is True

    res_invalido = mapear_condicion_iva(
        CondicionIVA.PROVEEDOR_EXTERIOR,
        overrides={"PROVEEDOR_EXTERIOR": "Categoria Inexistente"},
    )
    assert res_invalido.bloqueado is True
    assert res_invalido.excel is None


def test_todas_las_condiciones_iva_locales_cubiertas():
    assert len(CondicionIVA.values) == 10
    for valor in CondicionIVA.values:
        res = mapear_condicion_iva(valor)
        if valor == CondicionIVA.PROVEEDOR_EXTERIOR:
            assert res.bloqueado is True
        else:
            assert res.bloqueado is False
            assert res.excel is not None
            assert res.codigo_api is not None


def test_resolver_producto_y_centro_costo_xubio():
    res_map = resolver_producto_xubio(
        "ANALISIS",
        mapeo_productos={"ANALISIS": "Ensayos Lab"},
        producto_formulario="Fallback General",
    )
    assert res_map.bloqueado is False
    assert res_map.producto_xubio == "Ensayos Lab"
    assert res_map.origen == "mapeo"

    res_fb = resolver_producto_xubio(
        "HONORARIOS",
        mapeo_productos={"ANALISIS": "Ensayos Lab"},
        producto_formulario="Servicios Cooperadora",
    )
    assert res_fb.bloqueado is False
    assert res_fb.producto_xubio == "Servicios Cooperadora"
    assert res_fb.origen == "formulario"

    res_bloq = resolver_producto_xubio("HONORARIOS", mapeo_productos={}, producto_formulario="")
    assert res_bloq.bloqueado is True
    assert res_bloq.producto_xubio is None

    assert (
        resolver_centro_costo_xubio("GISTAQ", mapeo_centros_costo={"GISTAQ": "CC GISTAQ"})
        == "CC GISTAQ"
    )
    assert resolver_centro_costo_xubio("GISTAQ", mapeo_centros_costo={}) == ""
    assert (
        resolver_centro_costo_xubio(
            "GISTAQ", mapeo_centros_costo={"GISTAQ": "CC GISTAQ"}, incluir=False
        )
        == ""
    )


# --- 2. Cálculos exactos Decimal de los 3 modos IVA ---


def test_calcular_importes_iva_tres_modos_y_precision_decimal():
    assert calcular_importes_iva(Decimal("1210.00"), MODO_IVA_EXENTO_SIN_IVA, "21") == (
        Decimal("1210.00"),
        Decimal("1210.00"),
        Decimal("0.00"),
    )

    # Exacto: 1210.00 / 1.21 = 1000.00 + 210.00
    precio, importe, iva = calcular_importes_iva(
        Decimal("1210.00"), MODO_IVA_GRAVADO_PRECIO_FINAL, Decimal("21")
    )
    assert (precio, importe, iva) == (Decimal("1000.00"), Decimal("1000.00"), Decimal("210.00"))
    assert importe + iva == Decimal("1210.00")

    # Con redondeo: garantiza siempre importe + iva == total
    precio_r, importe_r, iva_r = calcular_importes_iva(
        Decimal("100.00"), MODO_IVA_GRAVADO_PRECIO_FINAL, Decimal("21")
    )
    assert precio_r == importe_r == Decimal("82.64")
    assert iva_r == Decimal("17.36")
    assert importe_r + iva_r == Decimal("100.00")

    # Gravado neto + IVA adicional (10,5%)
    assert calcular_importes_iva(
        Decimal("1000.00"), MODO_IVA_GRAVADO_NETO_MAS_IVA, "10,5"
    ) == (Decimal("1000.00"), Decimal("1000.00"), Decimal("105.00"))

    with pytest.raises(ValueError, match="flotantes"):
        calcular_importes_iva(1210.0, MODO_IVA_EXENTO_SIN_IVA)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Modo IVA inválido"):
        calcular_importes_iva(Decimal("100.00"), "OTRO")


@pytest.mark.parametrize(
    ("letra", "modo_iva", "total", "alicuota", "esperado"),
    [
        # Factura A: discrimina IVA (IMPORTE neto + columna IVA = Total)
        (
            "A",
            MODO_IVA_EXENTO_SIN_IVA,
            Decimal("100000.00"),
            "21",
            (Decimal("100000.00"), Decimal("100000.00"), Decimal("0.00")),
        ),
        (
            "A",
            MODO_IVA_GRAVADO_PRECIO_FINAL,
            Decimal("1210.00"),
            "21",
            (Decimal("1000.00"), Decimal("1000.00"), Decimal("210.00")),
        ),
        (
            "A",
            MODO_IVA_GRAVADO_NETO_MAS_IVA,
            Decimal("1000.00"),
            "10,5",
            (Decimal("1000.00"), Decimal("1000.00"), Decimal("105.00")),
        ),
        # Factura B: Xubio recibe precio final con IVA incluido y columna IVA = 0.00
        (
            "B",
            MODO_IVA_EXENTO_SIN_IVA,
            Decimal("100000.00"),
            "21",
            (Decimal("100000.00"), Decimal("100000.00"), Decimal("0.00")),
        ),
        (
            "B",
            MODO_IVA_GRAVADO_PRECIO_FINAL,
            Decimal("100000.00"),
            "21",
            (Decimal("100000.00"), Decimal("100000.00"), Decimal("0.00")),
        ),
        (
            "B",
            MODO_IVA_GRAVADO_NETO_MAS_IVA,
            Decimal("100000.00"),
            "21",
            (Decimal("121000.00"), Decimal("121000.00"), Decimal("0.00")),
        ),
        # Factura C y E: siempre (total, total, 0.00)
        (
            "C",
            MODO_IVA_EXENTO_SIN_IVA,
            Decimal("1210.00"),
            "21",
            (Decimal("1210.00"), Decimal("1210.00"), Decimal("0.00")),
        ),
        (
            "C",
            MODO_IVA_GRAVADO_PRECIO_FINAL,
            Decimal("1210.00"),
            "21",
            (Decimal("1210.00"), Decimal("1210.00"), Decimal("0.00")),
        ),
        (
            "C",
            MODO_IVA_GRAVADO_NETO_MAS_IVA,
            Decimal("1000.00"),
            "21",
            (Decimal("1000.00"), Decimal("1000.00"), Decimal("0.00")),
        ),
        (
            "E",
            MODO_IVA_GRAVADO_PRECIO_FINAL,
            Decimal("5000.00"),
            "21",
            (Decimal("5000.00"), Decimal("5000.00"), Decimal("0.00")),
        ),
    ],
)
def test_calcular_importes_excel_xubio_por_letra_en_los_tres_modos(
    letra, modo_iva, total, alicuota, esperado
):
    assert calcular_importes_excel_xubio(total, modo_iva, alicuota, letra=letra) == esperado
    assert calcular_importes_iva(total, modo_iva, alicuota, letra=letra) == esperado


# --- 3. Sanitización anti-Formula Injection ---


@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        ("=SUM(A1:A5)", "'=SUM(A1:A5)"),
        ("+1+2", "'+1+2"),
        ("-cmd|' /C calc'!A0", "'-cmd|' /C calc'!A0"),
        ("@HYPERLINK(\"http://x\")", "'@HYPERLINK(\"http://x\")"),
        ("\t=1+1", "'=1+1"),
        ("\r+2+2", "'+2+2"),
        ("Texto\x00con\x07control\ny salto", "Textoconcontrol y salto"),
        ("Organización Demo S.A.", "Organización Demo S.A."),
    ],
)
def test_sanitizar_celda_texto_anti_formula_injection(entrada, esperado):
    assert sanitizar_celda_texto(entrada) == esperado


# --- 4. Exportadores puros clientes_xubio.xlsx, facturas_xubio.xls y ZIP ---


def test_generar_clientes_xlsx_estructura_dedup_texto_y_sanitizacion():
    items = [
        _item_sintetico(
            numero_control=1,
            cuit_receptor=CUIT_A,
            nombre_cliente_canonico="=Empresa Peligrosa S.A.",
            condicion_iva_xubio="Responsable Inscripto",
            email_cliente="uno@ejemplo.invalid",
        ),
        # Mismo CUIT repetido: debe deduplicarse
        _item_sintetico(
            numero_control=2,
            cuit_receptor=CUIT_A,
            nombre_cliente_canonico="=Empresa Peligrosa S.A.",
            condicion_iva_xubio="Responsable Inscripto",
            email_cliente="dos@ejemplo.invalid",
        ),
        _item_sintetico(
            numero_control=3,
            cuit_receptor=CUIT_B,
            nombre_cliente_canonico="Universidad Ejemplo",
            condicion_iva_xubio="Exento",
            email_cliente="exento@ejemplo.invalid",
        ),
    ]
    ts = datetime(2026, 12, 20, 15, 0, tzinfo=UTC)
    raw_1 = generar_clientes_xlsx(items, cuenta_contable="Deudores por Venta", timestamp=ts)
    raw_2 = generar_clientes_xlsx(items, cuenta_contable="Deudores por Venta", timestamp=ts)
    assert raw_1 == raw_2  # Determinístico

    wb = openpyxl.load_workbook(io.BytesIO(raw_1))
    assert wb.sheetnames == ["Clientes"]
    ws = wb["Clientes"]

    encabezados = tuple(ws.cell(row=1, column=c).value for c in range(1, 19))
    assert encabezados == ENCABEZADOS_CLIENTES
    assert len(encabezados) == 18

    # Exactamente 2 filas de clientes (deduplicado por CUIT) + 1 encabezado = 3 filas
    assert ws.max_row == 3

    # Fila 2: CUIT_A con sanitización anti-Formula Injection y columna E texto '@'
    assert ws.cell(row=2, column=1).value == "'=Empresa Peligrosa S.A."
    assert ws.cell(row=2, column=3).value == "Responsable Inscripto"
    assert ws.cell(row=2, column=4).value == "CUIT"
    celda_cuit = ws.cell(row=2, column=5)
    assert celda_cuit.value == CUIT_A
    assert celda_cuit.data_type == "s"
    assert celda_cuit.number_format == "@"
    assert ws.cell(row=2, column=6).value == "No"
    assert ws.cell(row=2, column=7).value == "Argentina"
    assert ws.cell(row=2, column=11).value == "uno@ejemplo.invalid"
    assert ws.cell(row=2, column=14).value == "Deudores por Venta"

    # Fila 3: CUIT_B
    assert ws.cell(row=3, column=1).value == "Universidad Ejemplo"
    assert ws.cell(row=3, column=3).value == "Exento"
    assert ws.cell(row=3, column=5).value == CUIT_B
    assert ws.cell(row=3, column=5).number_format == "@"


def test_generar_facturas_xls_dos_filas_por_factura_y_sanitizacion():
    items = [
        _item_sintetico(
            numero_control=1,
            marca_conciliacion="COOP-SOL-410",
            nombre_cliente_canonico="Organización Demo S.A.",
            producto_xubio="Servicios Cooperadora",
            centro_costo_xubio="GISTAQ",
            importe_exportado=Decimal("1210.00"),
            detalle_exportado="=HYPERLINK(\"http://malicioso\")",
        ),
        _item_sintetico(
            numero_control=2,
            marca_conciliacion="COOP-SOL-411",
            nombre_cliente_canonico="+Cliente Con Mas",
            producto_xubio="-Producto Guion",
            centro_costo_xubio="",
            importe_exportado=Decimal("100.00"),
            detalle_exportado="Curso extensión",
        ),
    ]
    params = {
        "letra": "A",
        "punto_venta": 4,
        "numero_inicial": None,
        "fecha_comprobante": date(2026, 12, 20),
        "fecha_vencimiento": date(2026, 12, 30),
        "modo_iva": MODO_IVA_GRAVADO_PRECIO_FINAL,
        "alicuota_iva": "21",
        "etiqueta": "Lote Diciembre",
    }
    raw = generar_facturas_xls(items, parametros=params)
    hojas, celdas, formatos = _leer_xls_biff8(raw)

    assert hojas == ["Sheet0"]
    encabezados = tuple(celdas[(0, c)] for c in range(18))
    assert encabezados == ENCABEZADOS_FACTURAS
    assert len(encabezados) == 18

    # Total filas: 1 encabezado + 2 * 2 facturas = 5 filas (índices 0..4)
    filas_presentes = {r for r, _ in celdas}
    assert filas_presentes == {0, 1, 2, 3, 4}

    # Factura 1 — Fila 1 (Cabecera): A..J llenas, K..R vacías
    assert celdas[(1, 0)] == 1
    assert celdas[(1, 1)] == "Organización Demo S.A."
    assert celdas[(1, 2)] == 1
    assert celdas[(1, 3)] == "A-00004-00000000"
    # Fechas Excel (serial desde 1899-12-30; 2026-12-20 = 46376, 2026-12-30 = 46386)
    assert celdas[(1, 4)] == (date(2026, 12, 20) - date(1899, 12, 30)).days
    assert celdas[(1, 5)] == (date(2026, 12, 30) - date(1899, 12, 30)).days
    assert formatos[4] == "dd/mm/yyyy"
    assert formatos[5] == "dd/mm/yyyy"
    assert celdas[(1, 7)] == "Pesos Argentinos"
    assert celdas[(1, 8)] == 1
    assert celdas[(1, 9)] == "[COOP-SOL-410] Lote Diciembre"
    for col_vacia in range(10, 18):
        assert (1, col_vacia) not in celdas

    # Factura 1 — Fila 2 (Ítem): A == 1, B..J vacías, K..R llenas
    assert celdas[(2, 0)] == 1
    for col_vacia in range(1, 10):
        assert (2, col_vacia) not in celdas
    assert celdas[(2, 10)] == "Servicios Cooperadora"
    assert celdas[(2, 11)] == "GISTAQ"
    assert celdas[(2, 12)] == "'=HYPERLINK(\"http://malicioso\")"
    assert celdas[(2, 13)] == 1
    assert math.isclose(celdas[(2, 14)], 1000.00, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(celdas[(2, 15)], 0.00, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(celdas[(2, 16)], 1000.00, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(celdas[(2, 17)], 210.00, rel_tol=0, abs_tol=1e-9)

    # Factura 2 — Sanitización en cliente y producto + desglose exacto 82.64 + 17.36 = 100.00
    assert celdas[(3, 0)] == 2
    assert celdas[(3, 1)] == "'+Cliente Con Mas"
    assert celdas[(3, 9)] == "[COOP-SOL-411] Lote Diciembre"
    assert celdas[(4, 0)] == 2
    assert celdas[(4, 10)] == "'-Producto Guion"
    assert math.isclose(celdas[(4, 16)], 82.64, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(celdas[(4, 17)], 17.36, rel_tol=0, abs_tol=1e-9)

    # Numeración correlativa manual cuando se informa numero_inicial
    raw_corr = generar_facturas_xls(items, parametros={**params, "numero_inicial": 125})
    _, celdas_corr, _ = _leer_xls_biff8(raw_corr)
    assert celdas_corr[(1, 3)] == "A-00004-00000125"
    assert celdas_corr[(3, 3)] == "A-00004-00000126"


def test_generar_facturas_xls_factura_b_y_c_sin_doble_division_e_instructivo():
    item_b = _item_sintetico(
        numero_control=1,
        marca_conciliacion="COOP-SOL-501",
        nombre_cliente_canonico="Consumidor Demo",
        importe_exportado=Decimal("100000.00"),
    )
    params_b_final = {
        "letra": "B",
        "punto_venta": 1,
        "numero_inicial": None,
        "fecha_comprobante": date(2026, 12, 20),
        "fecha_vencimiento": date(2026, 12, 20),
        "modo_iva": MODO_IVA_GRAVADO_PRECIO_FINAL,
        "alicuota_iva": "21",
        "etiqueta": "Tanda Factura B",
    }
    raw_b = generar_facturas_xls([item_b], parametros=params_b_final)
    _, celdas_b, _ = _leer_xls_biff8(raw_b)
    assert celdas_b[(1, 3)] == "B-00001-00000000"
    assert math.isclose(celdas_b[(2, 14)], 100000.00, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(celdas_b[(2, 16)], 100000.00, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(celdas_b[(2, 17)], 0.00, rel_tol=0, abs_tol=1e-9)

    lote_b = SimpleNamespace(codigo_visible="LOTE-XUB-0099", etiqueta="Tanda Factura B")
    txt_b = generar_instrucciones_importacion(lote_b, [item_b], params_b_final)
    assert "Factura B — precio final con IVA incluido" in txt_b
    assert "$ 100.000,00" in txt_b
    assert "$ 82.644,63" in txt_b
    assert "$ 17.355,37" in txt_b

    # Factura B en modo GRAVADO_NETO_MAS_IVA: exporta precio final (121000.00) e IVA 0.00
    raw_b_mas = generar_facturas_xls(
        [item_b], parametros={**params_b_final, "modo_iva": MODO_IVA_GRAVADO_NETO_MAS_IVA}
    )
    _, celdas_b_mas, _ = _leer_xls_biff8(raw_b_mas)
    assert math.isclose(celdas_b_mas[(2, 14)], 121000.00, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(celdas_b_mas[(2, 16)], 121000.00, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(celdas_b_mas[(2, 17)], 0.00, rel_tol=0, abs_tol=1e-9)

    # Factura C incluso con modo gravado: nunca discrimina IVA
    raw_c = generar_facturas_xls([item_b], parametros={**params_b_final, "letra": "C"})
    _, celdas_c, _ = _leer_xls_biff8(raw_c)
    assert celdas_c[(1, 3)] == "C-00001-00000000"
    assert math.isclose(celdas_c[(2, 14)], 100000.00, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(celdas_c[(2, 16)], 100000.00, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(celdas_c[(2, 17)], 0.00, rel_tol=0, abs_tol=1e-9)


def test_generar_zip_lote_excel_idempotente_y_con_instructivo():
    items = [
        _item_sintetico(numero_control=1, marca_conciliacion="COOP-SOL-410"),
        _item_sintetico(
            numero_control=2,
            marca_conciliacion="COOP-SOL-411",
            cuit_receptor=CUIT_B,
            nombre_cliente_canonico="Instituto Demo",
            importe_exportado=Decimal("500.00"),
        ),
    ]
    lote = SimpleNamespace(
        pk=7,
        codigo_visible="LOTE-XUB-0007",
        etiqueta="Lote semanal",
        fecha_creacion=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
        parametros_json={
            "etiqueta": "Lote semanal",
            "fecha_comprobante": "2026-12-20",
            "fecha_vencimiento": "2026-12-20",
            "letra": "C",
            "punto_venta": 1,
            "numero_inicial": None,
            "modo_iva": MODO_IVA_EXENTO_SIN_IVA,
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
        },
        items=items,
    )
    zip_1 = generar_zip_lote_excel(lote)
    zip_2 = generar_zip_lote_excel(lote)
    assert zip_1 == zip_2

    with zipfile.ZipFile(io.BytesIO(zip_1), "r") as zf:
        assert zf.namelist() == [
            "clientes_xubio.xlsx",
            "facturas_xubio.xls",
            "INSTRUCCIONES_IMPORTACION.txt",
        ]
        wb = openpyxl.load_workbook(io.BytesIO(zf.read("clientes_xubio.xlsx")))
        assert wb.sheetnames == ["Clientes"]
        assert wb["Clientes"].max_row == 3

        hojas_xls, celdas_xls, _ = _leer_xls_biff8(zf.read("facturas_xubio.xls"))
        assert hojas_xls == ["Sheet0"]
        assert celdas_xls[(1, 9)] == "[COOP-SOL-410] Lote semanal"
        assert celdas_xls[(3, 9)] == "[COOP-SOL-411] Lote semanal"

        txt = zf.read("INSTRUCCIONES_IMPORTACION.txt").decode("utf-8")
        assert "LOTE-XUB-0007" in txt
        assert "1. Importar clientes primero" in txt
        assert "2. Importar comprobantes de venta" in txt
        assert "3. Emitir/obtener CAE" in txt
        assert "[COOP-SOL-410]" in txt
        assert "[COOP-SOL-411]" in txt
        assert "$ 1.710,00" in txt


# --- 5. Evaluación de vista previa, validaciones, permisos y ORM delete() sin BD ---


def test_evaluar_previsualizacion_canoniza_cuit_y_clasifica_verde_amarillo_rojo():
    params = validar_parametros_lote_excel(
        {
            "etiqueta": "Prueba",
            "fecha_comprobante": "2026-12-20",
            "fecha_vencimiento": "2026-12-20",
            "letra": "C",
            "punto_venta": "00001",
            "producto_default": "Servicios Generales",
            "modo_iva": MODO_IVA_EXENTO_SIN_IVA,
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
        }
    )
    sol_1 = _solicitud_sintetica(
        pk=10, numero_visible=10, cuit_receptor=CUIT_A, nombre_receptor="Empresa Uno SA"
    )
    sol_2 = _solicitud_sintetica(
        pk=11, numero_visible=11, cuit_receptor=CUIT_A, nombre_receptor="EMPRESA UNO S.A."
    )
    sol_3 = _solicitud_sintetica(
        pk=12,
        numero_visible=12,
        cuit_receptor=CUIT_B,
        nombre_receptor="Proveedor Externo",
        condicion_iva=CondicionIVA.PROVEEDOR_EXTERIOR,
    )

    res = _evaluar_solicitudes_para_lote(
        [sol_1, sol_2, sol_3],
        params,
        mapeo_productos={},
        mapeo_centros_costo={},
        mapeo_condicion_iva={},
    )
    assert len(res.listas) == 0
    assert len(res.con_advertencias) == 2
    assert len(res.bloqueadas) == 1
    assert res.puede_confirmar is False
    # Ambas solicitudes con CUIT_A reciben el mismo nombre canónico
    assert res.con_advertencias[0].nombre_cliente_canonico == "Empresa Uno SA"
    assert res.con_advertencias[1].nombre_cliente_canonico == "Empresa Uno SA"
    assert res.advertencias_globales

    # Sin bloqueadas y sin nombres duplicados -> clasifica en listas (verde) y puede_confirmar=True
    sol_ok = _solicitud_sintetica(
        pk=20, numero_visible=20, cuit_receptor=CUIT_B, nombre_receptor="Limpio SA"
    )
    res_ok = _evaluar_solicitudes_para_lote(
        [sol_ok],
        params,
        mapeo_productos={},
        mapeo_centros_costo={},
        mapeo_condicion_iva={},
    )
    assert len(res_ok.listas) == 1
    assert res_ok.listas[0].clasificacion == CLASIFICACION_LISTA
    assert res_ok.puede_confirmar is True
    assert res_ok.total_ars == Decimal("1210.00")


def test_homonimos_entre_cuits_distintos_desambiguacion_en_excel_y_advertencias():
    params = validar_parametros_lote_excel(
        {
            "etiqueta": "Lote Homónimos",
            "fecha_comprobante": "2026-12-20",
            "fecha_vencimiento": "2026-12-20",
            "letra": "C",
            "punto_venta": "00001",
            "producto_default": "Servicios Cooperadora",
            "modo_iva": MODO_IVA_EXENTO_SIN_IVA,
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
        }
    )
    sol_1 = _solicitud_sintetica(
        pk=51, numero_visible=51, cuit_receptor=CUIT_A, nombre_receptor="Centro Técnico Demo"
    )
    sol_2 = _solicitud_sintetica(
        pk=52, numero_visible=52, cuit_receptor=CUIT_B, nombre_receptor="centro técnico demo"
    )
    res = _evaluar_solicitudes_para_lote(
        [sol_1, sol_2],
        params,
        mapeo_productos={},
        mapeo_centros_costo={},
        mapeo_condicion_iva={},
    )
    assert res.puede_confirmar is True
    assert len(res.con_advertencias) == 2
    assert any("Homónimos detectados" in av for av in res.advertencias_globales)
    assert res.items[0].nombre_cliente_canonico == "Centro Técnico Demo (30-71234567-1)"
    assert res.items[1].nombre_cliente_canonico == "centro técnico demo (30-70000001-6)"
    assert any("Homónimo" in av for av in res.items[0].advertencias)
    assert any("Homónimo" in av for av in res.items[1].advertencias)

    # Ambos archivos exportados deben usar exactamente los nombres desambiguados
    raw_cli = generar_clientes_xlsx(res.items, cuenta_contable=params.cuenta_contable_clientes)
    wb_cli = openpyxl.load_workbook(io.BytesIO(raw_cli))
    ws_cli = wb_cli["Clientes"]
    assert ws_cli.max_row == 3
    nombres_cli = [ws_cli.cell(row=2, column=1).value, ws_cli.cell(row=3, column=1).value]
    assert nombres_cli == [
        "Centro Técnico Demo (30-71234567-1)",
        "centro técnico demo (30-70000001-6)",
    ]

    raw_fac = generar_facturas_xls(res.items, parametros=params.como_snapshot_json())
    _, celdas_fac, _ = _leer_xls_biff8(raw_fac)
    assert celdas_fac[(1, 1)] == "Centro Técnico Demo (30-71234567-1)"
    assert celdas_fac[(3, 1)] == "centro técnico demo (30-70000001-6)"

    # Respeta límite estricto de 255 caracteres en nombres extensos
    nombre_largo = "Entidad " + ("X" * 247)
    sol_l1 = _solicitud_sintetica(
        pk=61, numero_visible=61, cuit_receptor=CUIT_A, nombre_receptor=nombre_largo
    )
    sol_l2 = _solicitud_sintetica(
        pk=62, numero_visible=62, cuit_receptor=CUIT_B, nombre_receptor=nombre_largo
    )
    res_largo = _evaluar_solicitudes_para_lote(
        [sol_l1, sol_l2],
        params,
        mapeo_productos={},
        mapeo_centros_costo={},
        mapeo_condicion_iva={},
    )
    assert len(res_largo.items[0].nombre_cliente_canonico) <= 255
    assert len(res_largo.items[1].nombre_cliente_canonico) <= 255
    assert res_largo.items[0].nombre_cliente_canonico.endswith("(30-71234567-1)")
    assert res_largo.items[1].nombre_cliente_canonico.endswith("(30-70000001-6)")
    assert res_largo.items[0].nombre_cliente_canonico != res_largo.items[1].nombre_cliente_canonico


def test_guardrails_fiscales_combinaciones_incompatibles():
    base_params = {
        "fecha_comprobante": "2026-12-20",
        "fecha_vencimiento": "2026-12-20",
        "punto_venta": "00001",
        "producto_default": "Servicios Cooperadora",
        "alicuota_iva": "21",
        "cuenta_contable_clientes": "Deudores por Venta",
    }

    # 1) Factura C + modo gravado -> advertencia global y columna IVA 0.00
    params_c_grav = validar_parametros_lote_excel(
        {**base_params, "letra": "C", "modo_iva": MODO_IVA_GRAVADO_PRECIO_FINAL}
    )
    res_c = _evaluar_solicitudes_para_lote(
        [_solicitud_sintetica(pk=101, condicion_iva=CondicionIVA.CONSUMIDOR_FINAL)],
        params_c_grav,
        mapeo_productos={},
        mapeo_centros_costo={},
        mapeo_condicion_iva={},
    )
    assert any("Factura C no discrimina IVA" in av for av in res_c.advertencias_globales)
    assert res_c.items[0].iva == Decimal("0.00")
    assert res_c.items[0].importe_neto == Decimal("1210.00")

    # 2) CLIENTE_EXTERIOR en lotes A, B o C -> advertencia Factura E
    for letra in ("A", "B", "C"):
        params_ext = validar_parametros_lote_excel(
            {**base_params, "letra": letra, "modo_iva": MODO_IVA_EXENTO_SIN_IVA}
        )
        res_ext = _evaluar_solicitudes_para_lote(
            [_solicitud_sintetica(pk=102, condicion_iva=CondicionIVA.CLIENTE_EXTERIOR)],
            params_ext,
            mapeo_productos={},
            mapeo_centros_costo={},
            mapeo_condicion_iva={},
        )
        assert res_ext.items[0].clasificacion == CLASIFICACION_ADVERTENCIA
        assert any("Factura E" in av for av in res_ext.items[0].advertencias)

    # 3) Factura B + receptores típicos de Factura A
    params_b = validar_parametros_lote_excel(
        {**base_params, "letra": "B", "modo_iva": MODO_IVA_GRAVADO_PRECIO_FINAL}
    )
    for cond in (
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        CondicionIVA.IVA_RI_AGENTE_PERCEPCION,
        CondicionIVA.RESPONSABLE_MONOTRIBUTO,
        CondicionIVA.MONOTRIBUTO_SOCIAL,
    ):
        res_b = _evaluar_solicitudes_para_lote(
            [
                _solicitud_sintetica(
                    pk=103, condicion_iva=cond, importe_factura=Decimal("100000.00")
                )
            ],
            params_b,
            mapeo_productos={},
            mapeo_centros_costo={},
            mapeo_condicion_iva={},
        )
        assert res_b.items[0].clasificacion == CLASIFICACION_ADVERTENCIA
        assert any("Factura A" in av for av in res_b.items[0].advertencias)
        assert res_b.items[0].precio == Decimal("100000.00")
        assert res_b.items[0].iva == Decimal("0.00")
        assert res_b.items[0].neto_estimado == Decimal("82644.63")
        assert res_b.items[0].iva_estimado == Decimal("17355.37")

    # Factura B + Consumidor Final -> limpia (LISTA) y precio final sin doble división
    res_b_ok = _evaluar_solicitudes_para_lote(
        [
            _solicitud_sintetica(
                pk=104,
                condicion_iva=CondicionIVA.CONSUMIDOR_FINAL,
                importe_factura=Decimal("100000.00"),
            )
        ],
        params_b,
        mapeo_productos={},
        mapeo_centros_costo={},
        mapeo_condicion_iva={},
    )
    assert res_b_ok.items[0].clasificacion == CLASIFICACION_LISTA
    assert res_b_ok.iva_incluido_xls is True
    assert res_b_ok.items[0].importe_neto == Decimal("100000.00")
    assert res_b_ok.items[0].iva == Decimal("0.00")

    # 4) Factura A + receptores típicos de Factura B
    params_a = validar_parametros_lote_excel(
        {**base_params, "letra": "A", "modo_iva": MODO_IVA_GRAVADO_PRECIO_FINAL}
    )
    for cond in (
        CondicionIVA.CONSUMIDOR_FINAL,
        CondicionIVA.IVA_SUJETO_EXENTO,
        CondicionIVA.IVA_LIBERADO_19640,
        CondicionIVA.IVA_NO_ALCANZADO,
    ):
        res_a = _evaluar_solicitudes_para_lote(
            [_solicitud_sintetica(pk=105, condicion_iva=cond)],
            params_a,
            mapeo_productos={},
            mapeo_centros_costo={},
            mapeo_condicion_iva={},
        )
        assert res_a.items[0].clasificacion == CLASIFICACION_ADVERTENCIA
        assert any("Factura B" in av for av in res_a.items[0].advertencias)
        assert res_a.iva_discriminado_xls is True


def test_resumen_configuracion_xubio_sin_secretos():
    fuente = SimpleNamespace(
        XUBIO_ENABLED=True,
        XUBIO_PERMITIR_SIN_CAE=True,
        XUBIO_CLIENT_ID="cid-secreto-no-exponer",
        XUBIO_CLIENT_SECRET="csec-secreto-no-exponer",
        XUBIO_EMPRESA_ID="EMP-PRIVADA-999",
        XUBIO_CUIT_EMISOR="30700000997",
        XUBIO_EXPORT_LETRA_DEFAULT="B",
        XUBIO_EXPORT_PUNTO_VENTA_DEFAULT="5",
        XUBIO_EXPORT_MODO_IVA_DEFAULT=MODO_IVA_GRAVADO_PRECIO_FINAL,
        XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT="21",
        XUBIO_EXPORT_CUENTA_CONTABLE_CLIENTES="Deudores por Venta",
        XUBIO_EXPORT_PRODUCTO_DEFAULT="Servicios Cooperadora",
        XUBIO_MAPEO_PRODUCTOS_JSON={"ANALISIS": "Ensayos", "CURSOS": "Capacitación"},
        XUBIO_MAPEO_CENTROS_COSTO_JSON={"GISTAQ": "CC GISTAQ"},
        XUBIO_MAPEO_CONDICION_IVA_JSON={},
    )
    resumen = resumen_configuracion_xubio(fuente)
    assert resumen["api_habilitada"] is True
    assert resumen["permitir_sin_cae"] is True
    assert resumen["empresa_id_configurada"] is True
    assert resumen["cuit_emisor"] == "30-70000099-7"
    assert resumen["letra_default"] == "B"
    assert resumen["punto_venta_default"] == "00005"
    assert "Gravado precio final" in resumen["modo_iva_default"]
    assert resumen["alicuota_iva_default"] == "21"
    assert resumen["cuenta_contable_clientes"] == "Deudores por Venta"
    assert resumen["producto_default"] == "Servicios Cooperadora"
    assert resumen["cantidad_mapeo_productos"] == 2
    assert resumen["cantidad_mapeo_centros_costo"] == 1
    assert resumen["cantidad_mapeo_condicion_iva"] == 0

    texto_serializado = repr(resumen)
    assert "cid-secreto-no-exponer" not in texto_serializado
    assert "csec-secreto-no-exponer" not in texto_serializado
    assert "EMP-PRIVADA-999" not in texto_serializado
    assert "client_id" not in resumen
    assert "client_secret" not in resumen

    vacio = resumen_configuracion_xubio(SimpleNamespace())
    assert vacio["api_habilitada"] is False
    assert vacio["empresa_id_configurada"] is False
    assert vacio["cuit_emisor"] == "Sin configurar"

    linea = resumen_parametros_fiscales_linea(
        {
            "letra": "C",
            "punto_venta": "1",
            "modo_iva": MODO_IVA_EXENTO_SIN_IVA,
            "cuenta_contable_clientes": "Deudores por Venta",
        }
    )
    assert linea == "Factura C · PV 00001 · Exento / Sin IVA · Cuenta Deudores por Venta"


def test_modelos_lote_prohiben_delete_y_formatean_codigo_visible():
    lote = LoteExportacionXubio(pk=12)
    assert lote.codigo_visible == "LOTE-XUB-0012"
    with pytest.raises(IntegrityError):
        lote.delete()
    with pytest.raises(IntegrityError):
        ItemLoteExportacionXubio(pk=5).delete()


def test_validar_parametros_errores_y_permiso_servidor():
    with pytest.raises(ValidationError) as exc_info:
        validar_parametros_lote_excel(
            {
                "fecha_comprobante": "2026-12-20",
                "fecha_vencimiento": "2026-12-10",
                "letra": "12",
                "punto_venta": "0",
                "modo_iva": "INVALIDO",
                "alicuota_iva": "150",
                "cuenta_contable_clientes": "",
            }
        )
    errores = exc_info.value.message_dict
    assert "fecha_vencimiento" in errores
    assert "letra" in errores
    assert "punto_venta" in errores
    assert "modo_iva" in errores
    assert "alicuota_iva" in errores
    assert "cuenta_contable_clientes" in errores

    lector = Actor(subject_id=9, capabilities=frozenset({"facturacion.consultar_todas"}))
    with pytest.raises(PermissionDenied):
        exigir_permiso_lotes_xubio(lector)


# --- 6. Renders sintéticos de plantillas (sin JS, errores, vista previa, permisos) ---


def test_render_lista_muestra_boton_xubio_y_lotes_solo_si_puede_registrar():
    actor = Actor(
        subject_id=1,
        capabilities=frozenset(
            {"facturacion.consultar_todas", "facturacion.registrar_factura_externa"}
        ),
    )
    ctx_base = {
        "actor": actor,
        "pagina": [],
        "is_paginated": False,
        "filtro_form": FiltroFacturacionForm(),
        "filtros_query": "",
        "atencion": [],
        "resumenes": [],
        "es_operador": True,
        "puede_presentar": False,
        "ofrece_atencion": False,
        "solo_atencion": False,
        "total_atencion": 0,
        "tiene_filtros_activos": False,
        "limpiar_filtros_url": "/facturacion/",
        "url_tab_todas": "/facturacion/",
        "url_tab_atencion": "/facturacion/?atencion=1",
        "consulta_bandeja": "",
        "request": RequestFactory().get("/facturacion/"),
    }
    html_con = render_to_string(
        "facturacion/lista.html",
        {**ctx_base, "puede_registrar_comprobante": True},
    )
    assert "Xubio y lotes" in html_con
    assert 'href="/facturacion/xubio/"' in html_con

    html_sin = render_to_string(
        "facturacion/lista.html",
        {**ctx_base, "puede_registrar_comprobante": False},
    )
    assert "Xubio y lotes" not in html_sin


def test_render_xubio_lotes_pasos_vista_previa_errores_y_tabs():
    actor = Actor(
        subject_id=1,
        capabilities=frozenset(
            {"facturacion.consultar_todas", "facturacion.registrar_factura_externa"}
        ),
    )
    sol_1 = _solicitud_sintetica(pk=410, numero_visible=410, pago_inicial_sin_confirmar=True)
    sol_2 = _solicitud_sintetica(
        pk=411,
        numero_visible=411,
        cuit_receptor=CUIT_B,
        nombre_receptor="Entidad Exenta",
        condicion_iva=CondicionIVA.MONOTRIBUTO_SOCIAL,
        importe_factura=Decimal("2500.00"),
    )
    params_obj = validar_parametros_lote_excel(
        {
            "etiqueta": "Lote Diciembre",
            "fecha_comprobante": "2026-12-20",
            "fecha_vencimiento": "2026-12-20",
            "letra": "C",
            "punto_venta": "00001",
            "producto_default": "Servicios Cooperadora",
            "modo_iva": MODO_IVA_EXENTO_SIN_IVA,
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
        }
    )
    prev = _evaluar_solicitudes_para_lote(
        [sol_1, sol_2],
        params_obj,
        mapeo_productos={},
        mapeo_centros_costo={},
        mapeo_condicion_iva={},
    )
    assert prev.listas[0].clasificacion == CLASIFICACION_LISTA
    assert prev.con_advertencias[0].clasificacion == CLASIFICACION_ADVERTENCIA

    ctx = {
        "actor": actor,
        "tab_activa": "preparar",
        "url_tab_preparar": "/facturacion/xubio/",
        "url_tab_lotes": "/facturacion/xubio/?tab=lotes",
        "total_cola": 2,
        "total_lotes": 1,
        "solicitudes_cola": [sol_1, sol_2],
        "filtros": {
            "q": "",
            "fecha_desde": "",
            "fecha_hasta": "",
            "centro_costo": "",
            "producto_servicio": "",
            "modalidad_cobro": "",
            "condicion_iva": "",
            "solo_cobro_confirmado": False,
        },
        "tiene_filtros_activos": False,
        "limpiar_filtros_url": "/facturacion/xubio/",
        "opciones_centro_costo": [("GISTAQ", "GISTAQ")],
        "opciones_producto": [("ANALISIS", "Análisis")],
        "opciones_modalidad": [("CUENTA_CORRIENTE", "Cuenta corriente")],
        "opciones_condicion_iva": CondicionIVA.choices,
        "opciones_modo_iva": [(MODO_IVA_EXENTO_SIN_IVA, "Exento / Sin IVA")],
        "parametros": params_obj.como_snapshot_json(),
        "resumen_parametros_lote": (
            "Factura C · PV 00001 · Exento / Sin IVA · Cuenta Deudores por Venta"
        ),
        "sin_producto_configurado": False,
        "abrir_ajustes_fiscales": False,
        "seleccionadas_ids": {410, 411},
        "previsualizacion": prev,
        "errores_generales": [],
        "errores_campos": {},
        "request": RequestFactory().get("/facturacion/xubio/"),
    }
    # Paso 1 (sin vista previa): muestra filtros, cola y parámetros con <details> colapsado
    html_p1 = render_to_string(
        "facturacion/xubio_lotes.html",
        {**ctx, "previsualizacion": None},
    )
    assert "ui-tabs-underline fac-lote-tabs" in html_p1
    assert 'aria-current="page"' in html_p1
    assert "Preparar lote" in html_p1
    assert "Historial de lotes" in html_p1
    assert "Lotes exportados" not in html_p1
    assert "Paso 1 de 2" in html_p1
    assert "Paso 1 · Seleccionar solicitudes y parámetros" in html_p1
    assert 'id="id_filtro_iva"' in html_p1
    assert "Pago declarado sin confirmar" in html_p1
    assert "Factura C · PV 00001 · Exento / Sin IVA · Cuenta Deudores por Venta" in html_p1
    assert '<details class="ui-details fac-lote-fiscal-details">' in html_p1
    assert '<details class="ui-details fac-lote-fiscal-details" open>' not in html_p1
    assert "Ajustar parámetros fiscales para este lote (excepciones)" in html_p1
    assert "Paso 2 · Vista previa y confirmación" not in html_p1
    assert "onclick=" not in html_p1
    assert 'value="None"' not in html_p1

    # Si falta producto_default o hay error de campo -> <details> se abre en Paso 1
    html_abierto = render_to_string(
        "facturacion/xubio_lotes.html",
        {
            **ctx,
            "previsualizacion": None,
            "sin_producto_configurado": True,
            "abrir_ajustes_fiscales": True,
            "errores_campos": {"punto_venta": ["Punto de venta inválido."]},
        },
    )
    assert '<details class="ui-details fac-lote-fiscal-details" open>' in html_abierto
    assert 'aria-invalid="true"' in html_abierto

    # Paso 2 (con vista previa): excluyente — oculta filtros, cola y formulario de Paso 1
    html_p2 = render_to_string("facturacion/xubio_lotes.html", ctx)
    assert "Paso 2 de 2" in html_p2
    assert "Volver a editar selección" in html_p2
    assert "Paso 2 · Vista previa y confirmación" in html_p2
    assert 'id="id_filtro_iva"' not in html_p2
    assert "Ajustar parámetros fiscales para este lote (excepciones)" not in html_p2
    assert "COOP-SOL-410" in html_p2
    assert "30-71234567-1" in html_p2
    assert "$ 3.710,00" in html_p2
    assert "Crear lote y descargar ZIP" in html_p2
    assert "Cancelar" in html_p2
    assert "onclick=" not in html_p2

    # Vista previa Factura B gravada muestra precio final + desglose estimado Xubio
    params_b = validar_parametros_lote_excel(
        {
            "etiqueta": "Lote B",
            "fecha_comprobante": "2026-12-20",
            "fecha_vencimiento": "2026-12-20",
            "letra": "B",
            "punto_venta": "00001",
            "producto_default": "Servicios Cooperadora",
            "modo_iva": MODO_IVA_GRAVADO_PRECIO_FINAL,
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
        }
    )
    prev_b = _evaluar_solicitudes_para_lote(
        [
            _solicitud_sintetica(
                pk=415,
                numero_visible=415,
                condicion_iva=CondicionIVA.CONSUMIDOR_FINAL,
                importe_factura=Decimal("100000.00"),
            )
        ],
        params_b,
        mapeo_productos={},
        mapeo_centros_costo={},
        mapeo_condicion_iva={},
    )
    html_b = render_to_string(
        "facturacion/xubio_lotes.html",
        {**ctx, "previsualizacion": prev_b},
    )
    assert "Precio final · IVA $ 0,00" in html_b
    assert "$ 82.644,63" in html_b
    assert "$ 17.355,37" in html_b

    # Con bloqueo duro en Paso 2: NO muestra confirmar, ofrece volver a editar selección
    sol_bloq = _solicitud_sintetica(
        pk=412, numero_visible=412, condicion_iva=CondicionIVA.PROVEEDOR_EXTERIOR
    )
    prev_bloq = _evaluar_solicitudes_para_lote(
        [sol_bloq], params_obj, mapeo_productos={}, mapeo_centros_costo={}, mapeo_condicion_iva={}
    )
    assert prev_bloq.bloqueadas[0].clasificacion == CLASIFICACION_BLOQUEADA
    html_bloq = render_to_string(
        "facturacion/xubio_lotes.html",
        {
            **ctx,
            "previsualizacion": prev_bloq,
            "errores_generales": ["Seleccioná al menos una solicitud válida."],
        },
    )
    assert "Crear lote y descargar ZIP" not in html_bloq
    assert "No se puede crear el lote con solicitudes bloqueadas" in html_bloq
    assert "Volver a editar selección" in html_bloq
    assert 'role="alert"' in html_bloq
    assert "data-auto-focus-error" in html_bloq

    # Pestaña Historial de lotes: distingue claramente API vs Excel
    lote_api = SimpleNamespace(
        pk=8,
        modo="API",
        codigo_visible="LOTE-XUB-0008",
        etiqueta="Tanda API",
        fecha_creacion=datetime(2026, 12, 21, 10, 0, tzinfo=UTC),
        actor_id=1,
        total_items=2,
        items_pendientes=0,
        items_conciliados=2,
        items_cancelados=0,
        items_errores=0,
        importe_activo=Decimal("5000.00"),
        estado="CONCILIADO",
        get_estado_display=lambda: "Conciliado",
    )
    lote_excel = SimpleNamespace(
        pk=7,
        modo="EXCEL",
        codigo_visible="LOTE-XUB-0007",
        etiqueta="Tanda Excel",
        fecha_creacion=datetime(2026, 12, 20, 10, 0, tzinfo=UTC),
        actor_id=1,
        total_items=1,
        items_pendientes=1,
        items_conciliados=0,
        items_cancelados=0,
        items_errores=0,
        importe_activo=Decimal("1210.00"),
        estado="PENDIENTE_CONCILIACION",
        get_estado_display=lambda: "Pendiente de conciliación",
    )
    from django.core.paginator import Paginator

    pagina_falsa = Paginator([lote_api, lote_excel], 20).get_page(1)
    html_hist = render_to_string(
        "facturacion/xubio_lotes.html",
        {
            **ctx,
            "tab_activa": "lotes",
            "previsualizacion": None,
            "pagina_lotes": pagina_falsa,
            "is_paginated": False,
            "actores_visibles": {"1": "Operador Demo"},
        },
    )
    assert "Historial de lotes" in html_hist
    assert '<span class="badge badge-info">API</span>' in html_hist
    assert '<span class="badge badge-neutral">Excel</span>' in html_hist
    assert "/facturacion/xubio/lotes/7/descargar.zip" in html_hist
    assert "/facturacion/xubio/lotes/8/descargar.zip" not in html_hist


def test_render_xubio_lote_detalle_activo_y_cancelado():
    actor = Actor(
        subject_id=1,
        capabilities=frozenset(
            {"facturacion.consultar_todas", "facturacion.registrar_factura_externa"}
        ),
    )
    lote = SimpleNamespace(
        pk=7,
        codigo_visible="LOTE-XUB-0007",
        etiqueta="Lote diciembre",
        estado="PENDIENTE_CONCILIACION",
        get_estado_display=lambda: "Pendiente de conciliación",
        get_modo_display=lambda: "Exportación Excel",
        fecha_creacion=datetime(2026, 12, 20, 14, 15, tzinfo=UTC),
        actor_id=1,
        fecha_cancelacion=None,
        actor_cancelacion_id=None,
        motivo_cancelacion="",
    )
    item = _item_sintetico(pk=99, solicitud_id=410, numero_control=1)
    ctx = {
        "actor": actor,
        "lote": lote,
        "items": [item],
        "actores_visibles": {"1": "Operador Demo"},
        "total_items": 1,
        "cantidad_activos": 1,
        "cantidad_pendientes": 1,
        "cantidad_conciliados": 0,
        "cantidad_cancelados": 0,
        "cantidad_errores": 0,
        "clientes_unicos_activos": 1,
        "total_activos_ars": Decimal("1210.00"),
        "total_general_ars": Decimal("1210.00"),
        "tiene_pendientes": True,
        "puede_descargar": True,
        "parametros_vista": {
            "fecha_comprobante": "2026-12-20",
            "fecha_vencimiento": "2026-12-20",
            "letra": "C",
            "punto_venta_str": "00001",
            "numeracion_texto": "Automática en Xubio (00000000)",
            "modo_iva_texto": "Exento / Sin IVA",
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
            "producto_default": "Servicios Cooperadora",
            "incluir_centro_costo": True,
        },
        "errores_generales": [],
        "error_motivo_lote": "",
        "motivo_lote_valor": "",
        "item_error_id": None,
        "error_motivo_item": "",
        "motivo_item_valor": "",
        "request": RequestFactory().get("/facturacion/xubio/lotes/7/"),
    }
    html = render_to_string("facturacion/xubio_lote_detalle.html", ctx)
    assert "LOTE-XUB-0007" in html
    assert "Descargar paquete ZIP" in html
    assert "/facturacion/xubio/lotes/7/descargar.zip" in html
    assert "/facturacion/xubio/lotes/7/cancelar/" in html
    assert "COOP-SOL-410" in html
    assert "30-71234567-1" in html
    assert "$ 1.210,00" in html
    assert "font-tabular" in html
    assert "Cancelar ítems pendientes de este lote" in html
    # Solicitudes incluidas primero, antes de la tira de parámetros colapsable
    assert html.index("Solicitudes incluidas") < html.index("Ver parámetros completos del lote")
    assert '<details class="ui-details fac-lote-params-details">' in html
    assert '<details class="ui-details fac-lote-params-details" open>' not in html
    assert "snapshot congelado" not in html
    assert "comprobante_venta" not in html
    assert "onclick=" not in html

    # Con error de motivo en cancelación de lote: preserva valor y marca aria-invalid
    html_err = render_to_string(
        "facturacion/xubio_lote_detalle.html",
        {
            **ctx,
            "errores_generales": ["Indicá un motivo."],
            "error_motivo_lote": "Indicá un motivo.",
            "motivo_lote_valor": "Borrador",
        },
    )
    assert 'aria-invalid="true"' in html_err
    assert "Borrador" in html_err
    assert "data-auto-focus-error" in html_err
