"""Pruebas unitarias puras (sin BD) para importación masiva de solicitudes (#264)."""

from __future__ import annotations

import csv
import io
import uuid
import zipfile
from decimal import Decimal
from types import SimpleNamespace

import openpyxl
import pytest
from django.core.exceptions import ValidationError

from facturacion.importacion_solicitudes import (
    CLASIFICACION_BLOQUEADA,
    CLASIFICACION_LISTA,
    COLUMNAS_PLANTILLA,
    MAX_ARCHIVO_IMPORTACION,
    MAX_FILAS_IMPORTACION,
    CatalogosImportacion,
    catalogos_por_defecto,
    derivar_token_fila,
    firmar_vista_previa,
    generar_plantilla_csv,
    generar_plantilla_xlsx,
    parsear_cuit_celda,
    parsear_importe_celda,
    parsear_y_validar_archivo,
    resolver_nombre_solicitante_por_defecto,
    verificar_vista_previa_firmada,
)
from facturacion.workflow import verificar_token
from identidad.services import Actor


def _archivo_memoria(contenido: bytes, nombre: str) -> io.BytesIO:
    buf = io.BytesIO(contenido)
    buf.name = nombre
    return buf


def _fila_valida(**overrides) -> dict[str, object]:
    base: dict[str, object] = {
        "nombre_receptor": "Empresa Sintética SRL",
        "cuit_receptor": "30712345671",
        "condicion_iva": "IVA_RESPONSABLE_INSCRIPTO",
        "email_envio_factura": "facturas@empresa.invalid",
        "producto_servicio": "ANALISIS",
        "centro_costo": "GISTAQ",
        "modalidad_cobro": "CUENTA_CORRIENTE",
        "importe_factura": "150000.50",
        "detalle_factura": "Análisis de muestra sintética",
        "observaciones": "",
        "nombre_solicitante": "",
    }
    base.update(overrides)
    return base


def _crear_csv_bytes(
    filas: list[dict[str, object]],
    *,
    columnas: tuple[str, ...] = COLUMNAS_PLANTILLA,
    delimiter: str = ";",
    bom: bool = True,
) -> bytes:
    buf = io.StringIO()
    escritor = csv.writer(buf, delimiter=delimiter, lineterminator="\r\n")
    escritor.writerow(list(columnas))
    for fila in filas:
        escritor.writerow([fila.get(col, "") for col in columnas])
    return buf.getvalue().encode("utf-8-sig" if bom else "utf-8")


def _crear_xlsx_bytes(
    filas: list[dict[str, object]],
    *,
    columnas: tuple[str, ...] = COLUMNAS_PLANTILLA,
) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Solicitudes"
    ws.append(list(columnas))
    for fila in filas:
        ws.append([fila.get(col, "") for col in columnas])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_generar_plantilla_csv_utf8_bom_y_encabezados():
    crudo = generar_plantilla_csv()
    assert crudo.startswith(b"\xef\xbb\xbf")
    texto = crudo.decode("utf-8-sig")
    filas = list(csv.reader(io.StringIO(texto), delimiter=";"))
    assert filas == [list(COLUMNAS_PLANTILLA)]


def test_generar_plantilla_xlsx_dos_hojas_catalogos_activos_sin_opcion_35_y_sanitizada():
    cats_custom = CatalogosImportacion(
        condicion_iva=(("IVA_RESPONSABLE_INSCRIPTO", "IVA Responsable Inscripto"),),
        producto_servicio=(("=P1", "=Formula peligrosa"), ("ANALISIS", "Análisis")),
        centro_costo=(("GISTAQ", "GISTAQ"),),
        modalidad_cobro=(("CUENTA_CORRIENTE", "Cuenta corriente"),),
    )
    crudo = generar_plantilla_xlsx(cats_custom)
    wb = openpyxl.load_workbook(io.BytesIO(crudo), data_only=False)
    try:
        assert wb.sheetnames == ["Solicitudes", "Referencia"]
        ws_carga = wb["Solicitudes"]
        assert [c.value for c in ws_carga[1]] == list(COLUMNAS_PLANTILLA)
        assert ws_carga.cell(row=2, column=2).number_format == "@"

        ws_ref = wb["Referencia"]
        valores_ref = [
            str(celda)
            for fila in ws_ref.iter_rows(values_only=True)
            for celda in fila
            if celda is not None
        ]
        assert any("'=P1" == v for v in valores_ref)
        assert any("'=Formula peligrosa" == v for v in valores_ref)
    finally:
        wb.close()

    # Catálogo por defecto excluye OPCION_35
    crudo_default = generar_plantilla_xlsx()
    wb_def = openpyxl.load_workbook(io.BytesIO(crudo_default), data_only=True)
    try:
        texto_ref = "\n".join(
            str(c)
            for fila in wb_def["Referencia"].iter_rows(values_only=True)
            for c in fila
            if c is not None
        )
        assert "OPCION_35" not in texto_ref
        assert "Opción 35" not in texto_ref
        assert "IVA_RESPONSABLE_INSCRIPTO" in texto_ref
        assert "GISTAQ" in texto_ref
    finally:
        wb_def.close()


@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        ("30712345671", "30712345671"),
        ("30-71234567-1", "30712345671"),
        (30712345671, "30712345671"),
        (30712345671.0, "30712345671"),
        (Decimal("30712345671"), "30712345671"),
    ],
)
def test_parsear_cuit_celda_validos(entrada, esperado):
    assert parsear_cuit_celda(entrada) == esperado


@pytest.mark.parametrize(
    "entrada",
    [
        None,
        "",
        "   ",
        "12345678",  # DNI solo
        "30712345670",  # dígito verificador inválido
        "30-71234567-0",
        "30.71234567.1",
        "30 71234567 1",
        "30712345671.5",
        30712345671.5,
        "=30712345671",
        True,
    ],
)
def test_parsear_cuit_celda_invalidos(entrada):
    with pytest.raises(ValueError):
        parsear_cuit_celda(entrada)


@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        (100, Decimal("100.00")),
        (Decimal("150000.5"), Decimal("150000.50")),
        (1500.25, Decimal("1500.25")),
        (0.01, Decimal("0.01")),
        ("150000", Decimal("150000.00")),
        ("150000.50", Decimal("150000.50")),
        ("150000,50", Decimal("150000.50")),
        ("$ 150.000,50", Decimal("150000.50")),
        ("$150.000,5", Decimal("150000.50")),
        ("1.500.000", Decimal("1500000.00")),
        ("150,000.50", Decimal("150000.50")),
        ("9999999999.99", Decimal("9999999999.99")),
    ],
)
def test_parsear_importe_celda_exacto(entrada, esperado):
    res = parsear_importe_celda(entrada)
    assert isinstance(res, Decimal)
    assert res == esperado


@pytest.mark.parametrize(
    "entrada",
    [
        None,
        "",
        "   ",
        "$",
        True,
        False,
        0,
        "0",
        "0.00",
        -100,
        "-100",
        "=100",
        "+100",
        100.125,
        "100.125",
        "100,125",
        "1.234",  # ambiguo
        "1,234",  # ambiguo
        "150.00,50",  # mal agrupado
        "10000000000.00",  # excede max_digits=12
        float("nan"),
        float("inf"),
        "abc",
    ],
)
def test_parsear_importe_celda_rechaza_invalidos_y_ambiguos(entrada):
    with pytest.raises(ValueError):
        parsear_importe_celda(entrada)


def test_parsear_csv_y_xlsx_aceptan_etiquetas_sin_tildes_y_nombre_solicitante_opcional():
    fila = _fila_valida(
        cuit_receptor="30-71234567-1",
        condicion_iva="iva responsable inscripto",
        producto_servicio="analisis",
        centro_costo="capacitacion",
        modalidad_cobro="cuenta corriente (aun no se cobro la factura que se va a emitir)",
        importe_factura="$ 150.000,50",
        nombre_solicitante="",
        observaciones="",
    )
    csv_file = _archivo_memoria(_crear_csv_bytes([fila], delimiter=","), "lote.csv")
    nombre, formato, filas = parsear_y_validar_archivo(
        csv_file,
        nombre_solicitante_default="Ana Gómez",
    )
    assert nombre == "lote.csv"
    assert formato == "CSV"
    assert len(filas) == 1
    f0 = filas[0]
    assert f0.clasificacion == CLASIFICACION_LISTA
    assert f0.numero_fila == 2
    assert f0.cuit_receptor == "30712345671"
    assert f0.condicion_iva == "IVA_RESPONSABLE_INSCRIPTO"
    assert f0.producto_servicio == "ANALISIS"
    assert f0.centro_costo == "CAPACITACION"
    assert f0.modalidad_cobro == "CUENTA_CORRIENTE"
    assert f0.importe_factura == Decimal("150000.50")
    assert f0.nombre_solicitante == "Ana Gómez"

    # Mismo caso en XLSX con float de Excel en importe e int en CUIT
    fila_xlsx = _fila_valida(
        cuit_receptor=30712345671,
        importe_factura=150000.5,
        nombre_solicitante="Carlos Pérez",
    )
    xlsx_file = _archivo_memoria(_crear_xlsx_bytes([fila_xlsx]), "lote.xlsx")
    _, formato_x, filas_x = parsear_y_validar_archivo(
        xlsx_file,
        nombre_solicitante_default="Ana Gómez",
    )
    assert formato_x == "XLSX"
    assert filas_x[0].clasificacion == CLASIFICACION_LISTA
    assert filas_x[0].importe_factura == Decimal("150000.50")
    assert filas_x[0].nombre_solicitante == "Carlos Pérez"


def test_catalogos_rechaza_opcion_35_y_respeta_config_dinamica():
    fila_35 = _fila_valida(centro_costo="OPCION_35")
    fila_35_lbl = _fila_valida(centro_costo="Opción 35")
    _, _, filas = parsear_y_validar_archivo(
        _archivo_memoria(_crear_csv_bytes([fila_35, fila_35_lbl]), "cc.csv"),
        nombre_solicitante_default="Ana",
    )
    assert all(f.clasificacion == CLASIFICACION_BLOQUEADA for f in filas)
    assert all("Centro de costo" in " ".join(f.errores) for f in filas)

    # Catálogo dinámico personalizado
    cats_dinamicos = CatalogosImportacion(
        condicion_iva=catalogos_por_defecto().condicion_iva,
        producto_servicio=(("SERV_CUSTOM", "Servicio Personalizado"),),
        centro_costo=(("CC_CUSTOM", "Centro Especial"),),
        modalidad_cobro=catalogos_por_defecto().modalidad_cobro,
    )
    fila_custom = _fila_valida(
        producto_servicio="servicio personalizado",
        centro_costo="Centro Especial",
    )
    _, _, filas_dyn = parsear_y_validar_archivo(
        _archivo_memoria(_crear_csv_bytes([fila_custom]), "dyn.csv"),
        catalogos=cats_dinamicos,
        nombre_solicitante_default="Ana",
    )
    assert filas_dyn[0].clasificacion == CLASIFICACION_LISTA
    assert filas_dyn[0].producto_servicio == "SERV_CUSTOM"
    assert filas_dyn[0].centro_costo == "CC_CUSTOM"


@pytest.mark.parametrize("prefijo", ["=", "+", "-", "@", "\t", "\r", "  ="])
def test_formula_injection_rechazada_en_celdas_de_texto(prefijo):
    fila = _fila_valida(nombre_receptor=f"{prefijo}HYPERLINK(\"http://x.invalid\",\"clic\")")
    _, _, filas = parsear_y_validar_archivo(
        _archivo_memoria(_crear_csv_bytes([fila]), "inj.csv"),
        nombre_solicitante_default="Ana",
    )
    assert filas[0].clasificacion == CLASIFICACION_BLOQUEADA
    assert any("fórmula" in e.lower() for e in filas[0].errores)


def test_formula_real_en_xlsx_rechazada():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(list(COLUMNAS_PLANTILLA))
    fila = _fila_valida(detalle_factura="=SUM(1,2)", importe_factura="=100+50")
    ws.append([fila[col] for col in COLUMNAS_PLANTILLA])
    out = io.BytesIO()
    wb.save(out)

    _, _, filas = parsear_y_validar_archivo(
        _archivo_memoria(out.getvalue(), "formulas.xlsx"),
        nombre_solicitante_default="Ana",
    )
    assert len(filas) == 1
    assert filas[0].clasificacion == CLASIFICACION_BLOQUEADA
    texto_err = " ".join(filas[0].errores).lower()
    assert "fórmula" in texto_err


def test_limites_extension_tamano_filas_nulos_y_zip_bomb():
    with pytest.raises(ValidationError, match="Formato no admitido"):
        parsear_y_validar_archivo(_archivo_memoria(b"abc", "archivo.xls"))

    grande = b"a" * (MAX_ARCHIVO_IMPORTACION + 1)
    with pytest.raises(ValidationError, match="2 MiB"):
        parsear_y_validar_archivo(_archivo_memoria(grande, "grande.csv"))

    with pytest.raises(ValidationError, match="nulos"):
        parsear_y_validar_archivo(_archivo_memoria(b"a;b\x00c\n", "nulo.csv"))

    muchas = [_fila_valida(detalle_factura=f"Det {i}") for i in range(MAX_FILAS_IMPORTACION + 1)]
    with pytest.raises(ValidationError, match=str(MAX_FILAS_IMPORTACION)):
        parsear_y_validar_archivo(
            _archivo_memoria(_crear_csv_bytes(muchas), "muchas.csv"),
            nombre_solicitante_default="Ana",
        )

    # ZIP bomb simulada (expansión > 16 MiB en pocos KB comprimidos)
    buf_zip = io.BytesIO()
    with zipfile.ZipFile(buf_zip, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sheet1.xml", b"0" * (17 * 1024 * 1024))
    with pytest.raises(ValidationError, match="expandido"):
        parsear_y_validar_archivo(_archivo_memoria(buf_zip.getvalue(), "bomba.xlsx"))

    # XLSX corrupto
    with pytest.raises(ValidationError, match="dañado"):
        parsear_y_validar_archivo(_archivo_memoria(b"no-es-un-zip", "corrupto.xlsx"))


def test_resolver_nombre_solicitante_por_defecto_prioridad_y_longitud():
    actor = Actor(subject_id=7, capabilities=frozenset(), email_registrado="sol@example.invalid")
    u_full = SimpleNamespace(get_full_name=lambda: "  María   Elena  ", username="melena")
    assert resolver_nombre_solicitante_por_defecto(user=u_full, actor=actor) == "María Elena"

    u_user = SimpleNamespace(get_full_name=lambda: "   ", username="demo_a")
    assert resolver_nombre_solicitante_por_defecto(user=u_user, actor=actor) == "demo_a"

    u_vacio = SimpleNamespace(get_full_name=lambda: "", username="")
    assert (
        resolver_nombre_solicitante_por_defecto(user=u_vacio, actor=actor)
        == "sol@example.invalid"
    )

    u_largo = SimpleNamespace(get_full_name=lambda: "A" * 260, username="x")
    assert len(resolver_nombre_solicitante_por_defecto(user=u_largo, actor=actor)) == 200


def test_firma_vista_previa_y_token_deterministico_fila():
    actor_a = Actor(subject_id=10, capabilities=frozenset({"facturacion.presentar"}))
    actor_b = Actor(subject_id=20, capabilities=frozenset({"facturacion.presentar"}))
    _, _, filas = parsear_y_validar_archivo(
        _archivo_memoria(_crear_csv_bytes([_fila_valida()]), "ok.csv"),
        nombre_solicitante_default="Ana",
    )
    lote_uuid = uuid.uuid4()
    token_prev = firmar_vista_previa(
        actor=actor_a,
        lote_uuid=lote_uuid,
        nombre_archivo="ok.csv",
        filas_validas=filas,
    )

    lote_rec, arch_rec, mapa_rec = verificar_vista_previa_firmada(
        actor=actor_a, preview_token=token_prev
    )
    assert lote_rec == lote_uuid
    assert arch_rec == "ok.csv"
    assert list(mapa_rec) == [2]

    # Rechaza otro actor
    with pytest.raises(ValidationError, match="otra cuenta"):
        verificar_vista_previa_firmada(actor=actor_b, preview_token=token_prev)

    # Rechaza alteración
    with pytest.raises(ValidationError, match="alterada"):
        verificar_vista_previa_firmada(actor=actor_a, preview_token=token_prev + "x")

    # Rechaza expiración
    with pytest.raises(ValidationError, match="venció"):
        verificar_vista_previa_firmada(actor=actor_a, preview_token=token_prev, max_age=-1)

    # Token determinístico por fila compatible con workflow.verificar_token
    t1 = derivar_token_fila(actor_a, lote_uuid, 2)
    t2 = derivar_token_fila(actor_a, lote_uuid, 2)
    t3 = derivar_token_fila(actor_a, lote_uuid, 3)
    assert t1 == t2
    assert t1 != t3
    clave = verificar_token(actor_a, t1)
    assert clave == uuid.uuid5(lote_uuid, "fila:2")
