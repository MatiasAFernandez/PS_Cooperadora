"""Exportadores puros Excel/ZIP compatibles con la importación masiva de Xubio (#255).

- Clientes `.xlsx` (`openpyxl`, hoja `Clientes`, 18 columnas exactas `A..R`).
- Comprobantes de Venta `.xls` Formato 2003 (`xlwt`, hoja `Sheet0`, 18 columnas exactas `A..R`,
  2 filas por factura unidas por `NUMERODECONTROL`).
- Paquete ZIP determinístico e idempotente con `INSTRUCCIONES_IMPORTACION.txt`.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import openpyxl
import xlwt
from openpyxl.styles import Font
from openpyxl.xml.functions import tostring as openpyxl_xml_tostring

from .xubio_mapeos import (
    MODO_IVA_EXENTO_SIN_IVA,
    MODOS_IVA_ETIQUETAS,
    calcular_importes_excel_xubio,
    calcular_importes_iva,
)

ENCABEZADOS_CLIENTES: tuple[str, ...] = (
    "Nombre*",
    "Código",
    "Condición IVA*",
    "Tipo de identificación*",
    "Número de identificación",
    "Es proveedor",
    "País*",
    "Provincia",
    "Localidad",
    "Domicilio",
    "Mail",
    "CC",
    "CCO",
    "Cuenta contable*",
    "Lista de precios",
    "Teléfono",
    "CBU",
    "Observaciones",
)

ENCABEZADOS_FACTURAS: tuple[str, ...] = (
    "NUMERODECONTROL",
    "CLIENTE",
    "TIPO",
    "NUMERO",
    "FECHA",
    "VENCIMIENTODELCOBRO",
    "COMPROBANTEASOCIADO",
    "MONEDA",
    "COTIZACION",
    "OBSERVACIONES",
    "PRODUCTOSERVICIO",
    "CENTRODECOSTO",
    "PRODUCTOOBSERVACION",
    "CANTIDAD",
    "PRECIO",
    "DESCUENTO",
    "IMPORTE",
    "IVA",
)

_PREFIJOS_PELIGROSOS_BRUTO = ("=", "+", "-", "@", "\t", "\r")
_PREFIJOS_PELIGROSOS_LIMPIO = ("=", "+", "-", "@")
_TIMESTAMP_FIJO = datetime(2026, 1, 1, 0, 0, 0)
_ZIP_DATE_FIJO = (2026, 1, 1, 0, 0, 0)


def sanitizar_celda_texto(valor: object, *, max_len: int | None = None) -> str:
    """Neutraliza Excel/CSV Formula Injection y elimina caracteres de control en texto libre."""
    if valor is None:
        return ""
    bruto = str(valor)
    necesita_prefijo = bool(bruto) and bruto[0] in _PREFIJOS_PELIGROSOS_BRUTO
    limpio = (
        bruto.replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\t", " ")
    )
    limpio = "".join(ch for ch in limpio if ord(ch) >= 32 and ord(ch) != 127)
    limpio = limpio.strip()
    if not limpio:
        return ""
    if necesita_prefijo or limpio[0] in _PREFIJOS_PELIGROSOS_LIMPIO:
        limpio = f"'{limpio}"
    if max_len is not None and len(limpio) > max_len:
        limpio = limpio[:max_len]
    return limpio


def _obtener_attr(obj: Any, nombre: str, default: Any = "") -> Any:
    if isinstance(obj, Mapping):
        return obj.get(nombre, default)
    return getattr(obj, nombre, default)


def _normalizar_fecha(valor: object, *, nombre: str) -> date:
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    if isinstance(valor, str) and valor.strip():
        return date.fromisoformat(valor.strip())
    raise ValueError(f"{nombre} debe ser una fecha válida (YYYY-MM-DD).")


def _normalizar_timestamp_naive(valor: datetime | None) -> datetime:
    if valor is None:
        return _TIMESTAMP_FIJO
    if valor.tzinfo is not None:
        valor = valor.astimezone(UTC).replace(tzinfo=None)
    return valor.replace(microsecond=0)


def _zip_date_tuple(valor: datetime | None) -> tuple[int, int, int, int, int, int]:
    dt = _normalizar_timestamp_naive(valor)
    if dt.year < 1980:
        return _ZIP_DATE_FIJO
    return (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)


def _formatear_ars_texto(valor: Decimal) -> str:
    cuantizado = valor.quantize(Decimal("0.01"))
    entero, decimales = f"{cuantizado.copy_abs():,.2f}".split(".")
    prefijo = "-$ " if cuantizado < 0 else "$ "
    return f"{prefijo}{entero.replace(',', '.')},{decimales}"


def generar_clientes_xlsx(
    items: Iterable[Any],
    *,
    cuenta_contable: str,
    timestamp: datetime | None = None,
) -> bytes:
    """Genera `clientes_xubio.xlsx` (`openpyxl`, hoja `Clientes`, 18 columnas A..R)."""
    wb = openpyxl.Workbook()
    dt_fijo = _normalizar_timestamp_naive(timestamp)
    wb.properties.created = dt_fijo
    wb.properties.modified = dt_fijo
    wb.properties.creator = "PS_Cooperadora"
    wb.properties.lastModifiedBy = "PS_Cooperadora"

    ws = wb.active
    ws.title = "Clientes"
    ws.append(list(ENCABEZADOS_CLIENTES))

    fuente_encabezado = Font(bold=True)
    for celda in ws[1]:
        celda.font = fuente_encabezado

    cuenta_limpia = sanitizar_celda_texto(cuenta_contable)
    cuits_vistos: set[str] = set()
    fila_actual = 2

    for item in items:
        cuit_raw = str(_obtener_attr(item, "cuit_receptor", "") or "").strip()
        cuit_digitos = "".join(ch for ch in cuit_raw if ch.isdigit())
        if not cuit_digitos or cuit_digitos in cuits_vistos:
            continue
        cuits_vistos.add(cuit_digitos)

        nombre = sanitizar_celda_texto(_obtener_attr(item, "nombre_cliente_canonico", ""))
        condicion_iva = sanitizar_celda_texto(_obtener_attr(item, "condicion_iva_xubio", ""))
        email = sanitizar_celda_texto(_obtener_attr(item, "email_cliente", ""))

        valores = (
            nombre,          # A: Nombre*
            None,            # B: Código
            condicion_iva,   # C: Condición IVA*
            "CUIT",          # D: Tipo de identificación*
            cuit_digitos,    # E: Número de identificación (11 dígitos sin guiones, texto @)
            "No",            # F: Es proveedor
            "Argentina",     # G: País*
            None,            # H: Provincia
            None,            # I: Localidad
            None,            # J: Domicilio
            email,           # K: Mail
            None,            # L: CC
            None,            # M: CCO
            cuenta_limpia,   # N: Cuenta contable*
            None,            # O: Lista de precios
            None,            # P: Teléfono
            None,            # Q: CBU
            None,            # R: Observaciones
        )
        for col_idx, val in enumerate(valores, start=1):
            celda = ws.cell(row=fila_actual, column=col_idx, value=val)
            if col_idx == 5:
                celda.number_format = "@"
        fila_actual += 1

    anchos = {
        "A": 34,
        "C": 24,
        "D": 22,
        "E": 24,
        "F": 14,
        "G": 14,
        "K": 30,
        "N": 24,
    }
    for col_letra, ancho in anchos.items():
        ws.column_dimensions[col_letra].width = ancho

    crudo = io.BytesIO()
    wb.save(crudo)
    wb.properties.created = dt_fijo
    wb.properties.modified = dt_fijo
    core_xml = openpyxl_xml_tostring(wb.properties.to_tree())
    fecha_zip = _zip_date_tuple(dt_fijo)

    salida = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(crudo.getvalue()), mode="r") as origen,
        zipfile.ZipFile(salida, mode="w", compression=zipfile.ZIP_DEFLATED) as destino,
    ):
        for entrada in origen.infolist():
            datos = core_xml if entrada.filename == "docProps/core.xml" else origen.read(entrada)
            info = zipfile.ZipInfo(filename=entrada.filename, date_time=fecha_zip)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            destino.writestr(info, datos)
    return salida.getvalue()


def generar_facturas_xls(
    items: Iterable[Any],
    *,
    parametros: Mapping[str, Any],
) -> bytes:
    """Genera `facturas_xubio.xls` (`xlwt`, hoja `Sheet0`, 18 columnas A..R, 2 filas/factura)."""
    letra = str(parametros.get("letra") or "C").strip().upper()
    if len(letra) != 1 or not ("A" <= letra <= "Z"):
        raise ValueError("La letra del comprobante debe ser una letra A–Z.")

    pv_raw = parametros.get("punto_venta", 1)
    punto_venta = int(str(pv_raw).strip())
    if not (1 <= punto_venta <= 99999):
        raise ValueError("El punto de venta debe estar entre 1 y 99999.")

    num_inicial_raw = parametros.get("numero_inicial")
    numero_inicial: int | None
    if num_inicial_raw is None or str(num_inicial_raw).strip() == "":
        numero_inicial = None
    else:
        numero_inicial = int(str(num_inicial_raw).strip())
        if not (1 <= numero_inicial <= 99999999):
            raise ValueError("El número inicial debe estar entre 1 y 99999999.")

    fecha_comprobante = _normalizar_fecha(
        parametros.get("fecha_comprobante"), nombre="fecha_comprobante"
    )
    fecha_vencimiento_raw = parametros.get("fecha_vencimiento") or fecha_comprobante
    fecha_vencimiento = _normalizar_fecha(fecha_vencimiento_raw, nombre="fecha_vencimiento")

    modo_iva = str(parametros.get("modo_iva") or MODO_IVA_EXENTO_SIN_IVA).strip()
    alicuota_iva = parametros.get("alicuota_iva", "21")
    etiqueta_limpia = sanitizar_celda_texto(parametros.get("etiqueta") or "")

    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("Sheet0")

    estilo_encabezado = xlwt.easyxf("font: bold on;")
    estilo_fecha = xlwt.easyxf(num_format_str="dd/mm/yyyy")
    estilo_numero = xlwt.easyxf(num_format_str="0.00")

    for col_idx, titulo in enumerate(ENCABEZADOS_FACTURAS):
        ws.write(0, col_idx, titulo, estilo_encabezado)

    fila = 1
    for idx, item in enumerate(items):
        numero_control = int(_obtener_attr(item, "numero_control", idx + 1))
        marca = sanitizar_celda_texto(_obtener_attr(item, "marca_conciliacion", ""))
        cliente = sanitizar_celda_texto(_obtener_attr(item, "nombre_cliente_canonico", ""))
        producto = sanitizar_celda_texto(_obtener_attr(item, "producto_xubio", ""))
        centro_costo = sanitizar_celda_texto(_obtener_attr(item, "centro_costo_xubio", ""))
        detalle = sanitizar_celda_texto(_obtener_attr(item, "detalle_exportado", ""))
        importe_exportado = _obtener_attr(item, "importe_exportado")

        numero_seq = 0 if numero_inicial is None else numero_inicial + idx
        if numero_seq > 99999999:
            raise ValueError("La numeración correlativa excede el máximo de 8 dígitos (99999999).")
        numero_formateado = f"{letra}-{punto_venta:05d}-{numero_seq:08d}"

        obs_base = f"[{marca}] {etiqueta_limpia}".strip() if marca else etiqueta_limpia
        observaciones = sanitizar_celda_texto(obs_base)

        precio, importe, iva = calcular_importes_excel_xubio(
            importe_exportado, modo_iva, alicuota_iva, letra=letra
        )

        # Fila 1 (Cabecera): A..J llenas, K..R vacías
        ws.write(fila, 0, numero_control)
        ws.write(fila, 1, cliente)
        ws.write(fila, 2, 1)
        ws.write(fila, 3, numero_formateado)
        ws.write(fila, 4, fecha_comprobante, estilo_fecha)
        ws.write(fila, 5, fecha_vencimiento, estilo_fecha)
        ws.write(fila, 6, "")
        ws.write(fila, 7, "Pesos Argentinos")
        ws.write(fila, 8, 1)
        ws.write(fila, 9, observaciones)
        fila += 1

        # Fila 2 (Ítem): A = mismo NUMERODECONTROL, B..J vacías, K..R llenas
        ws.write(fila, 0, numero_control)
        ws.write(fila, 10, producto)
        ws.write(fila, 11, centro_costo)
        ws.write(fila, 12, detalle)
        ws.write(fila, 13, 1)
        ws.write(fila, 14, precio, estilo_numero)
        ws.write(fila, 15, Decimal("0.00"), estilo_numero)
        ws.write(fila, 16, importe, estilo_numero)
        ws.write(fila, 17, iva, estilo_numero)
        fila += 1

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def generar_instrucciones_importacion(
    lote: Any,
    items: list[Any],
    parametros: Mapping[str, Any],
) -> str:
    """Genera `INSTRUCCIONES_IMPORTACION.txt` con los pasos 1 -> 2 -> 3 y resumen del lote."""
    codigo = _obtener_attr(lote, "codigo_visible", "LOTE-XUB-0000")
    etiqueta = str(_obtener_attr(lote, "etiqueta", "") or "").strip()
    letra = str(parametros.get("letra") or "C").strip().upper()
    pv = int(str(parametros.get("punto_venta") or 1).strip())
    num_inicial = parametros.get("numero_inicial")
    numeracion = (
        f"Correlativa desde {int(num_inicial):08d}"
        if num_inicial not in (None, "")
        else "Automática en Xubio (00000000)"
    )
    fecha_comp = str(parametros.get("fecha_comprobante") or "")
    fecha_vto = str(parametros.get("fecha_vencimiento") or fecha_comp)
    modo_iva = str(parametros.get("modo_iva") or MODO_IVA_EXENTO_SIN_IVA)
    modo_iva_texto = MODOS_IVA_ETIQUETAS.get(modo_iva, modo_iva)
    alicuota = str(parametros.get("alicuota_iva") or "21")
    cuenta = str(parametros.get("cuenta_contable_clientes") or "Deudores por Venta")

    cuits_unicos = {
        str(_obtener_attr(it, "cuit_receptor", "")).strip()
        for it in items
        if _obtener_attr(it, "cuit_receptor", "")
    }
    total_solicitado = sum(
        (Decimal(str(_obtener_attr(it, "importe_exportado", "0.00"))) for it in items),
        Decimal("0.00"),
    )
    total_importe_xls = Decimal("0.00")
    total_iva_xls = Decimal("0.00")
    total_neto_estimado = Decimal("0.00")
    total_iva_estimado = Decimal("0.00")
    es_factura_a_gravada = letra == "A" and modo_iva != MODO_IVA_EXENTO_SIN_IVA
    es_factura_b_gravada = letra == "B" and modo_iva != MODO_IVA_EXENTO_SIN_IVA

    for it in items:
        imp_item = _obtener_attr(it, "importe_exportado", "0.00")
        _, imp, iva = calcular_importes_excel_xubio(
            imp_item,
            modo_iva,
            alicuota,
            letra=letra,
        )
        total_importe_xls += imp
        total_iva_xls += iva
        if es_factura_b_gravada:
            _, neto_est, iva_est = calcular_importes_iva(
                imp_item,
                modo_iva,
                alicuota,
                letra="A",
            )
            total_neto_estimado += neto_est
            total_iva_estimado += iva_est

    total_facturado = total_importe_xls + total_iva_xls
    if es_factura_a_gravada:
        tratamiento_iva_xls = (
            "Factura A — IVA discriminado en facturas_xubio.xls "
            "(IMPORTE neto + columna IVA = Total)"
        )
    elif es_factura_b_gravada:
        tratamiento_iva_xls = (
            "Factura B — precio final con IVA incluido en PRECIO/IMPORTE y columna IVA $ 0,00 "
            "(Xubio desglosa el IVA internamente según la alícuota del producto)"
        )
    else:
        tratamiento_iva_xls = (
            f"Factura {letra} — exento / sin discriminar IVA en facturas_xubio.xls "
            "(PRECIO = IMPORTE = total, columna IVA $ 0,00)"
        )

    lineas = [
        f"INSTRUCCIONES DE IMPORTACIÓN EN XUBIO — {codigo}",
        "=" * 64,
        "",
        "RESUMEN DEL LOTE",
        f"- Código de lote: {codigo}",
    ]
    if etiqueta:
        lineas.append(f"- Etiqueta: {etiqueta}")
    lineas.extend(
        [
            f"- Comprobantes incluidos: {len(items)}",
            f"- Clientes únicos (por CUIT): {len(cuits_unicos)}",
            f"- Letra / Punto de venta: {letra}-{pv:05d}",
            f"- Numeración: {numeracion}",
            f"- Fecha comprobante / Vencimiento: {fecha_comp} / {fecha_vto}",
            f"- Modo IVA: {modo_iva_texto}",
            f"- Alícuota IVA configurada: {alicuota} %",
            f"- Tratamiento IVA en .xls: {tratamiento_iva_xls}",
            f"- Cuenta contable de clientes: {cuenta}",
            f"- Total importe solicitudes: {_formatear_ars_texto(total_solicitado)}",
        ]
    )
    if es_factura_a_gravada:
        lineas.extend(
            [
                f"- Total neto exportado (.xls): {_formatear_ars_texto(total_importe_xls)}",
                f"- Total IVA discriminado exportado (.xls): {_formatear_ars_texto(total_iva_xls)}",
                f"- Total general (neto + IVA): {_formatear_ars_texto(total_facturado)}",
            ]
        )
    elif es_factura_b_gravada:
        lineas.extend(
            [
                "- Total exportado en .xls (precio final con IVA incluido): "
                f"{_formatear_ars_texto(total_importe_xls)}",
                f"- Total columna IVA en .xls: {_formatear_ars_texto(total_iva_xls)}",
                f"- Desglose informativo estimado ({alicuota} % en Xubio): "
                f"Neto {_formatear_ars_texto(total_neto_estimado)} + "
                f"IVA incluido {_formatear_ars_texto(total_iva_estimado)}",
            ]
        )
    else:
        lineas.extend(
            [
                f"- Total importe exportado (.xls): {_formatear_ars_texto(total_importe_xls)}",
                f"- Total IVA exportado (.xls): {_formatear_ars_texto(total_iva_xls)}",
                f"- Total general (sin discriminar IVA): {_formatear_ars_texto(total_facturado)}",
            ]
        )
    lineas.extend(
        [
            "",
            "PASOS DE IMPORTACIÓN (ORDEN OBLIGATORIO 1 -> 2 -> 3)",
            "1. Importar clientes primero: en Xubio ir a Ventas > Clientes > Importar y subir",
            "   el archivo «clientes_xubio.xlsx» (hoja «Clientes»). Si un cliente ya existe",
            "   con el mismo nombre exacto, Xubio omite o conserva el registro existente.",
            "2. Importar comprobantes de venta: en Xubio ir a Ventas > Comprobantes de Venta >",
            "   Importar y subir el archivo «facturas_xubio.xls» (hoja «Sheet0», Excel 2003).",
            "   Verificá que el punto de venta y el producto/servicio existan en Xubio.",
            "3. Emitir/obtener CAE en Xubio y registrar o conciliar los comprobantes emitidos",
            "   en PS_Cooperadora usando la marca [COOP-SOL-<id>] impresa en OBSERVACIONES.",
            "",
            "IMPORTANTE (ANTI-DUPLICADO)",
            "- No importes este mismo paquete ZIP más de una vez en Xubio.",
            "- Mientras las solicitudes sigan pendientes en este lote, no aparecen en la cola",
            "  para evitar generar un segundo lote por error. Si necesitás regenerar el lote,",
            "  cancelá primero los ítems pendientes desde PS_Cooperadora indicando el motivo.",
            "",
            "DETALLE DE MARCAS DE CONCILIACIÓN",
        ]
    )
    for it in items:
        ctrl = _obtener_attr(it, "numero_control", "")
        marca = _obtener_attr(it, "marca_conciliacion", "")
        cliente = _obtener_attr(it, "nombre_cliente_canonico", "")
        cuit = _obtener_attr(it, "cuit_receptor", "")
        imp = Decimal(str(_obtener_attr(it, "importe_exportado", "0.00")))
        lineas.append(
            f"- Control #{ctrl} | [{marca}] | {cliente} (CUIT {cuit}) | {_formatear_ars_texto(imp)}"
        )
    return "\r\n".join(lineas) + "\r\n"


def _resolver_items_lote(lote: Any, items: Iterable[Any] | None) -> list[Any]:
    if items is not None:
        return list(items)
    relacion = _obtener_attr(lote, "items", ())
    if hasattr(relacion, "exclude"):
        return list(relacion.exclude(estado="CANCELADO").order_by("numero_control", "id"))
    return [it for it in relacion if _obtener_attr(it, "estado", "PENDIENTE") != "CANCELADO"]


def generar_zip_lote_excel(lote: Any, *, items: Iterable[Any] | None = None) -> bytes:
    """Empaqueta `clientes_xubio.xlsx`, `facturas_xubio.xls` e `INSTRUCCIONES_IMPORTACION.txt`."""
    parametros = dict(_obtener_attr(lote, "parametros_json", {}) or {})
    if "etiqueta" not in parametros:
        parametros["etiqueta"] = _obtener_attr(lote, "etiqueta", "") or ""
    cuenta_contable = str(
        parametros.get("cuenta_contable_clientes") or "Deudores por Venta"
    ).strip()
    lista_items = _resolver_items_lote(lote, items)
    if not lista_items:
        raise ValueError("El lote no contiene ítems activos para exportar.")

    fecha_creacion = _obtener_attr(lote, "fecha_creacion", None)
    clientes_bytes = generar_clientes_xlsx(
        lista_items,
        cuenta_contable=cuenta_contable,
        timestamp=fecha_creacion,
    )
    facturas_bytes = generar_facturas_xls(lista_items, parametros=parametros)
    instrucciones_bytes = generar_instrucciones_importacion(
        lote, lista_items, parametros
    ).encode("utf-8")

    fecha_zip = _zip_date_tuple(fecha_creacion)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for nombre, contenido in (
            ("clientes_xubio.xlsx", clientes_bytes),
            ("facturas_xubio.xls", facturas_bytes),
            ("INSTRUCCIONES_IMPORTACION.txt", instrucciones_bytes),
        ):
            info = zipfile.ZipInfo(filename=nombre, date_time=fecha_zip)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, contenido)
    return buffer.getvalue()
