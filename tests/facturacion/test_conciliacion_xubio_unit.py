"""Pruebas unitarias sin BD ni red para Conciliación Masiva Xubio (API y CSV, #256)."""

from __future__ import annotations

import io
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import QueryDict
from django.template.loader import render_to_string
from django.test import RequestFactory

from facturacion.conciliacion_xubio import (
    CLASIFICACION_ADVERTENCIA,
    CLASIFICACION_BLOQUEADA,
    CLASIFICACION_LISTA,
    CLASIFICACION_SIN_COINCIDENCIA,
    CLASIFICACION_YA_VINCULADA,
    ESTADO_RESULTADO_ERROR,
    ESTADO_RESULTADO_VINCULADA,
    ESTADO_RESULTADO_YA_VINCULADA,
    MARCA_AMBIGUA,
    MARCA_AUSENTE,
    MARCA_ENCONTRADA,
    MAX_BYTES_CSV_XUBIO,
    MAX_FILAS_CSV_XUBIO,
    MAX_TANDA_CONCILIACION_API,
    FilaFacturaCsvXubio,
    ResultadoEjecucionConciliacion,
    ResultadoItemConciliacion,
    ResultadoMarcaSolicitud,
    ResultadoPrevisualizacionConciliacion,
    ResumenLoteActualizado,
    SeleccionConciliacionApi,
    clasificar_candidato_api,
    clasificar_fila_csv,
    ejecutar_conciliacion_api,
    ejecutar_conciliacion_csv,
    extraer_marca_solicitud,
    parsear_factura_csv_xubio,
    parsear_fecha_csv_xubio,
    parsear_importe_csv_xubio,
    parsear_tipo_csv_xubio,
    validar_cuit_emisor_conciliacion,
    validar_moneda_csv_xubio,
)
from facturacion.integraciones.xubio_normalizacion import CandidatoComprobanteXubio
from facturacion.views_conciliacion_xubio import (
    _parsear_selecciones_api_post,
    _parsear_selecciones_csv_post,
)
from facturacion.vinculacion_xubio import (
    EstadoLocalVinculacion,
    ReferenciaComprobanteLocal,
    ReferenciaVinculoLocal,
    evaluar_candidato_xubio,
)
from identidad.services import Actor

CUIT_EMISOR = "30700000997"
CUIT_RECEPTOR = "30712345671"
CUIT_OTRO = "30700000016"
EMPRESA_ID = "EMP_DEMO_01"

CSV_HEADERS = (
    "NUMERODOCUMENTO;TIPOFACTURA;FECHA;IMPORTETOTAL;MONEDA;DESCRIPCION;ORGANIZACIONNOMBRE"
)


def _solicitud_sintetica(**overrides: Any) -> SimpleNamespace:
    base = {
        "pk": 410,
        "numero_visible": 410,
        "estado": "PRESENTADA",
        "get_estado_display": lambda: "Presentada",
        "cuit_receptor": CUIT_RECEPTOR,
        "nombre_receptor": "Organización Demo S.A.",
        "importe_factura": Decimal("18500.00"),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _candidato_sintetico(**overrides: Any) -> CandidatoComprobanteXubio:
    base: dict[str, Any] = {
        "transaccion_id": 9001001,
        "tipo": "FACTURA",
        "letra": "C",
        "punto_venta": 4,
        "numero": 123,
        "fecha_emision": date(2026, 12, 18),
        "importe": Decimal("18500.00"),
        "moneda_codigo": "ARS",
        "empresa_xubio_id": EMPRESA_ID,
        "cuit_emisor": CUIT_EMISOR,
        "cuit_receptor_xubio": CUIT_RECEPTOR,
        "nombre_receptor_xubio": "Organización Demo S.A.",
        "cae": "76500000000123",
        "cae_vencimiento": date(2026, 12, 28),
        "punto_venta_electronico": True,
    }
    base.update(overrides)
    return CandidatoComprobanteXubio(**base)


def _item_lote_sintetico(estado: str = "PENDIENTE", lote_id: int = 7) -> SimpleNamespace:
    return SimpleNamespace(
        lote_id=lote_id,
        lote=SimpleNamespace(pk=lote_id, codigo_visible=f"LOTE-XUB-{lote_id:04d}"),
        estado=estado,
    )


def _csv_bytes(*filas: str, bom: bool = False) -> bytes:
    contenido = "\r\n".join([CSV_HEADERS, *filas]) + "\r\n"
    cod = "utf-8-sig" if bom else "utf-8"
    return contenido.encode(cod)


# --- 1. Extractor puro de marca [COOP-SOL-<id>] ---


def test_extraer_marca_solicitud_valida_repetida_ausente_y_ambigua():
    # Válida simple
    r_ok = extraer_marca_solicitud("[COOP-SOL-410] Lote diciembre")
    assert r_ok.estado == MARCA_ENCONTRADA
    assert r_ok.solicitud_id == 410
    assert r_ok.ids_encontrados == (410,)
    assert r_ok.marca_texto == "[COOP-SOL-410]"

    # Mismo ID repetido en descripcion y observaciones -> NO ambigua
    r_rep = extraer_marca_solicitud(
        "Ref [COOP-SOL-410]",
        "[COOP-SOL-410] Nota adicional",
    )
    assert r_rep.estado == MARCA_ENCONTRADA
    assert r_rep.solicitud_id == 410

    # Ausente: sin marca, sin corchetes, minúsculas, cero o None
    for texto in (
        None,
        "",
        "Factura sin marca",
        "COOP-SOL-410",
        "[coop-sol-410]",
        "[COOP-SOL-]",
        "[COOP-SOL-0]",
        "[COOP-SOL-12A]",
    ):
        r_aus = extraer_marca_solicitud(texto)
        assert r_aus.estado == MARCA_AUSENTE
        assert r_aus.solicitud_id is None
        assert r_aus.marca_texto == ""

    # Ambigua: múltiples IDs distintos en un mismo texto o entre campos
    r_amb_1 = extraer_marca_solicitud("[COOP-SOL-410] y [COOP-SOL-411]")
    assert r_amb_1.estado == MARCA_AMBIGUA
    assert r_amb_1.solicitud_id is None
    assert r_amb_1.ids_encontrados == (410, 411)
    assert r_amb_1.marca_texto == ""

    r_amb_2 = extraer_marca_solicitud("[COOP-SOL-412]", "[COOP-SOL-410]")
    assert r_amb_2.estado == MARCA_AMBIGUA
    assert r_amb_2.solicitud_id is None
    assert r_amb_2.ids_encontrados == (410, 412)


# --- 2. Parseo defensivo de Factura.csv ---


@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        ("18500", Decimal("18500.00")),
        ("18500.00", Decimal("18500.00")),
        ("18500.5", Decimal("18500.50")),
        ("18500,00", Decimal("18500.00")),
        ("18500,5", Decimal("18500.50")),
        ("18.500,00", Decimal("18500.00")),
        ("1.234.567,89", Decimal("1234567.89")),
        ("18,500.00", Decimal("18500.00")),
        ("0.01", Decimal("0.01")),
        (Decimal("125.50"), Decimal("125.50")),
    ],
)
def test_parsear_importe_csv_exacto_sin_float(entrada, esperado):
    res = parsear_importe_csv_xubio(entrada)
    assert isinstance(res, Decimal)
    assert res == esperado


@pytest.mark.parametrize(
    "entrada_invalida",
    [
        18500.0,  # float prohibido
        True,
        None,
        "",
        "0.00",
        "-100.00",
        "18.500",  # ambiguo (miles vs decimal de 3 dígitos)
        "18,500",  # ambiguo
        "18500.123",  # más de 2 decimales
        "18.50,00",  # agrupamiento inválido
        "$ 18.500,00",
        "abc",
        "NaN",
        "10000000000.00",  # supera máximo
    ],
)
def test_parsear_importe_csv_rechaza_ambiguos_y_float(entrada_invalida):
    with pytest.raises(ValueError):
        parsear_importe_csv_xubio(entrada_invalida)


def test_parsear_fechas_tipos_moneda_y_cuit_emisor():
    assert parsear_fecha_csv_xubio("18/12/2026") == date(2026, 12, 18)
    assert parsear_fecha_csv_xubio("2026-12-18") == date(2026, 12, 18)
    for mala in ("", "31/02/2026", "2026/12/18", "18-12-2026", "hoy"):
        with pytest.raises(ValueError):
            parsear_fecha_csv_xubio(mala)

    assert parsear_tipo_csv_xubio("Factura") == ("FACTURA", None)
    assert parsear_tipo_csv_xubio("Factura C") == ("FACTURA", "C")
    assert parsear_tipo_csv_xubio("Nota de Crédito C") == ("NOTA_CREDITO", "C")
    assert parsear_tipo_csv_xubio("Nota de Débito B") == ("NOTA_DEBITO", "B")
    assert parsear_tipo_csv_xubio("1") == ("FACTURA", None)
    for mal_tipo in ("", "Recibo", "Presupuesto", "Informe Diario", "4", "5"):
        with pytest.raises(ValueError):
            parsear_tipo_csv_xubio(mal_tipo)

    assert validar_moneda_csv_xubio("Pesos Argentinos") == "ARS"
    assert validar_moneda_csv_xubio("ARS") == "ARS"
    assert validar_moneda_csv_xubio("PESOS_ARGENTINOS") == "ARS"
    for mala_moneda in ("USD", "Dólares", "EUR", ""):
        with pytest.raises(ValueError):
            validar_moneda_csv_xubio(mala_moneda)

    assert validar_cuit_emisor_conciliacion("30-70000099-7") == CUIT_EMISOR
    assert validar_cuit_emisor_conciliacion(CUIT_EMISOR) == CUIT_EMISOR
    with pytest.raises(ValidationError):
        validar_cuit_emisor_conciliacion("30-70000099-9")


def test_parsear_factura_csv_utf8_bom_fechas_importes_y_filas_corruptas():
    datos = _csv_bytes(
        "C-00004-00000123;Factura C;18/12/2026;18.500,00;Pesos Argentinos;"
        "[COOP-SOL-410] Lote Dic;Organización Demo S.A.",
        "C-00004-00000124;Factura;2026-12-19;25000.00;ARS;"
        "[COOP-SOL-411] Ensayo;Cliente Dos SRL",
        # Fila corrupta: moneda USD, importe ambiguo y tipo Recibo (aislada en errores)
        "INVALIDO;Recibo;31/02/2026;18.500;USD;[COOP-SOL-412];Malo SA",
        # Fila con letra inconsistente entre TIPOFACTURA y NUMERODOCUMENTO
        "C-00004-00000125;Factura A;18/12/2026;1000.00;ARS;[COOP-SOL-413];Inconsistente SA",
        bom=True,
    )
    filas = parsear_factura_csv_xubio(io.BytesIO(datos))
    assert len(filas) == 4

    f1, f2, f3, f4 = filas
    assert f1.errores == ()
    assert f1.numero_fila == 2
    assert (f1.tipo, f1.letra, f1.punto_venta, f1.numero) == ("FACTURA", "C", 4, 123)
    assert f1.fecha_emision == date(2026, 12, 18)
    assert f1.importe == Decimal("18500.00")
    assert f1.moneda_codigo == "ARS"
    assert f1.marca.solicitud_id == 410

    assert f2.errores == ()
    assert f2.fecha_emision == date(2026, 12, 19)
    assert f2.importe == Decimal("25000.00")
    assert f2.marca.solicitud_id == 411

    codigos_f3 = {e.codigo for e in f3.errores}
    assert {
        "TIPO_NO_ADMITIDO",
        "NUMERO_DOCUMENTO_INVALIDO",
        "FECHA_INVALIDA",
        "IMPORTE_INVALIDO",
        "MONEDA_NO_ADMITIDA",
    } <= codigos_f3

    assert {e.codigo for e in f4.errores} == {"LETRA_INCONSISTENTE"}


def test_parsear_factura_csv_limites_tamano_filas_encabezados_y_encoding():
    # Exceso de tamaño (> 2 MB)
    grande = b"a" * (MAX_BYTES_CSV_XUBIO + 1)
    with pytest.raises(ValidationError, match="2 MB"):
        parsear_factura_csv_xubio(io.BytesIO(grande))

    # Exceso de filas (> 1000)
    fila_ok = "C-00001-00000001;Factura;2026-12-18;100.00;ARS;[COOP-SOL-1];Demo"
    muchas = _csv_bytes(*([fila_ok] * (MAX_FILAS_CSV_XUBIO + 1)))
    with pytest.raises(ValidationError, match="1000"):
        parsear_factura_csv_xubio(io.BytesIO(muchas))

    # Faltan columnas obligatorias (o separador coma en vez de ';')
    coma = b"NUMERODOCUMENTO,TIPOFACTURA,FECHA\nC-00001-00000001,Factura,2026-12-18\n"
    with pytest.raises(ValidationError, match="Faltan columnas obligatorias"):
        parsear_factura_csv_xubio(coma)

    # Encoding no UTF-8
    with pytest.raises(ValidationError, match="UTF-8"):
        parsear_factura_csv_xubio(b"\xff\xfe" + CSV_HEADERS.encode("latin-1"))

    # Sin filas de datos
    with pytest.raises(ValidationError, match="no tiene filas"):
        parsear_factura_csv_xubio((CSV_HEADERS + "\r\n").encode("utf-8"))


# --- 3. Clasificación semáforo verde / amarillo / neutro / rojo (API y CSV) ---


def test_clasificacion_semaforo_api_todos_los_estados():
    sol_ok = _solicitud_sintetica(pk=410, estado="PRESENTADA", importe_factura=Decimal("18500.00"))
    cand_ok = _candidato_sintetico(importe=Decimal("18500.00"))
    marca_ok = extraer_marca_solicitud("[COOP-SOL-410]")

    # 1) LISTA (verde)
    diag_ok = evaluar_candidato_xubio(
        solicitud=sol_ok,
        candidato=cand_ok,
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    it_verde = clasificar_candidato_api(
        indice=0,
        candidato=cand_ok,
        transaccion_id=9001001,
        descripcion_origen="[COOP-SOL-410]",
        marca=marca_ok,
        origen_emparejamiento="MARCA",
        solicitud=sol_ok,
        diagnostico_candidato=diag_ok,
        item_lote=_item_lote_sintetico("PENDIENTE"),
    )
    assert it_verde.clasificacion == CLASIFICACION_LISTA
    assert it_verde.seleccionable is True
    assert it_verde.payload_post != ""

    # 2) ADVERTENCIA: diferencia de importe
    cand_dif = _candidato_sintetico(importe=Decimal("17000.00"))
    diag_dif = evaluar_candidato_xubio(
        solicitud=sol_ok,
        candidato=cand_dif,
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    it_dif = clasificar_candidato_api(
        indice=1,
        candidato=cand_dif,
        transaccion_id=9001002,
        descripcion_origen="[COOP-SOL-410]",
        marca=marca_ok,
        origen_emparejamiento="MARCA",
        solicitud=sol_ok,
        diagnostico_candidato=diag_dif,
    )
    assert it_dif.clasificacion == CLASIFICACION_ADVERTENCIA
    assert it_dif.requiere_confirmacion_diferencia is True
    assert it_dif.diferencia_importe == Decimal("-1500.00")
    assert it_dif.seleccionable is True

    # 3) ADVERTENCIA: enlace manual previa y sin CAE en modo ensayo
    comp_manual = ReferenciaComprobanteLocal(
        pk=55,
        solicitud_id=410,
        tipo="FACTURA",
        cuit_emisor=CUIT_EMISOR,
        letra="C",
        punto_venta=4,
        numero=123,
        fecha_emision=date(2026, 12, 18),
        importe=Decimal("18500.00"),
        procedencia="EXTERNO_XUBIO",
        tiene_pdf=False,
    )
    cand_sin_cae = _candidato_sintetico(cae=None, cae_vencimiento=None)
    diag_manual = evaluar_candidato_xubio(
        solicitud=sol_ok,
        candidato=cand_sin_cae,
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        permitir_sin_cae=True,
        estado_local=EstadoLocalVinculacion(
            factura_vigente_solicitud=comp_manual,
            comprobante_misma_identidad=comp_manual,
        ),
    )
    it_manual = clasificar_candidato_api(
        indice=2,
        candidato=cand_sin_cae,
        transaccion_id=9001003,
        descripcion_origen="[COOP-SOL-410]",
        marca=marca_ok,
        origen_emparejamiento="MARCA",
        solicitud=sol_ok,
        diagnostico_candidato=diag_manual,
    )
    assert it_manual.clasificacion == CLASIFICACION_ADVERTENCIA
    assert it_manual.requiere_confirmacion_enlace_manual is True
    assert it_manual.sin_cae_permitido is True

    # 4) YA_VINCULADA con ítem de lote PENDIENTE -> permite sincronizar
    vinc_local = ReferenciaVinculoLocal(
        pk=77,
        comprobante_id=55,
        solicitud_id=410,
        empresa_xubio_id=EMPRESA_ID,
        recurso_xubio="comprobanteVentaBean",
        transaccion_id=9001001,
        identidad_fiscal=(CUIT_EMISOR, "FACTURA", "C", 4, 123),
        estado_pdf="DESCARGADO",
    )
    diag_ya = evaluar_candidato_xubio(
        solicitud=sol_ok,
        candidato=cand_ok,
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        estado_local=EstadoLocalVinculacion(vinculo_misma_clave=vinc_local),
    )
    it_ya_sync = clasificar_candidato_api(
        indice=3,
        candidato=cand_ok,
        transaccion_id=9001001,
        descripcion_origen="[COOP-SOL-410]",
        marca=marca_ok,
        origen_emparejamiento="MARCA",
        solicitud=sol_ok,
        diagnostico_candidato=diag_ya,
        item_lote=_item_lote_sintetico("PENDIENTE"),
    )
    assert it_ya_sync.clasificacion == CLASIFICACION_YA_VINCULADA
    assert it_ya_sync.puede_sincronizar_item_lote is True
    assert it_ya_sync.seleccionable is True

    it_ya_conc = clasificar_candidato_api(
        indice=4,
        candidato=cand_ok,
        transaccion_id=9001001,
        descripcion_origen="[COOP-SOL-410]",
        marca=marca_ok,
        origen_emparejamiento="MARCA",
        solicitud=sol_ok,
        diagnostico_candidato=diag_ya,
        item_lote=_item_lote_sintetico("CONCILIADO"),
    )
    assert it_ya_conc.clasificacion == CLASIFICACION_YA_VINCULADA
    assert it_ya_conc.puede_sincronizar_item_lote is False
    assert it_ya_conc.seleccionable is False

    # 5) BLOQUEADA: solicitud OBSERVADA (bloqueo estricto en conciliación masiva)
    sol_obs = _solicitud_sintetica(
        pk=410, estado="OBSERVADA", get_estado_display=lambda: "Observada"
    )
    diag_obs = evaluar_candidato_xubio(
        solicitud=sol_obs,
        candidato=cand_ok,
        revision_solicitud="rev-obs",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    it_obs = clasificar_candidato_api(
        indice=5,
        candidato=cand_ok,
        transaccion_id=9001004,
        descripcion_origen="[COOP-SOL-410]",
        marca=marca_ok,
        origen_emparejamiento="MARCA",
        solicitud=sol_obs,
        diagnostico_candidato=diag_obs,
    )
    assert it_obs.clasificacion == CLASIFICACION_BLOQUEADA
    assert "SOLICITUD_OBSERVADA" in it_obs.codigos_bloqueo
    assert it_obs.seleccionable is False

    # 6) BLOQUEADA: marca ambigua y SIN_COINCIDENCIA: sin marca
    it_amb = clasificar_candidato_api(
        indice=6,
        candidato=cand_ok,
        transaccion_id=9001005,
        descripcion_origen="[COOP-SOL-410] [COOP-SOL-411]",
        marca=extraer_marca_solicitud("[COOP-SOL-410] [COOP-SOL-411]"),
        origen_emparejamiento="AMBIGUO",
        solicitud=None,
        diagnostico_candidato=None,
    )
    assert it_amb.clasificacion == CLASIFICACION_BLOQUEADA
    assert "MARCA_AMBIGUA" in it_amb.codigos_bloqueo
    assert it_amb.seleccionable is False

    it_sin = clasificar_candidato_api(
        indice=7,
        candidato=cand_ok,
        transaccion_id=9001006,
        descripcion_origen="Sin marca alguna",
        marca=ResultadoMarcaSolicitud(MARCA_AUSENTE, None),
        origen_emparejamiento="NINGUNO",
        solicitud=None,
        diagnostico_candidato=None,
    )
    assert it_sin.clasificacion == CLASIFICACION_SIN_COINCIDENCIA
    assert it_sin.es_bloqueada is True
    assert it_sin.seleccionable is False

    # 7) BLOQUEADA: CUIT distinto y falta CAE en producción
    cand_mal = _candidato_sintetico(cuit_receptor_xubio=CUIT_OTRO, cae=None)
    diag_mal = evaluar_candidato_xubio(
        solicitud=sol_ok,
        candidato=cand_mal,
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        permitir_sin_cae=False,
    )
    it_mal = clasificar_candidato_api(
        indice=8,
        candidato=cand_mal,
        transaccion_id=9001007,
        descripcion_origen="[COOP-SOL-410]",
        marca=marca_ok,
        origen_emparejamiento="MARCA",
        solicitud=sol_ok,
        diagnostico_candidato=diag_mal,
    )
    assert it_mal.clasificacion == CLASIFICACION_BLOQUEADA
    assert {"DISCREPANCIA_RECEPTOR", "CAE_OBLIGATORIO"} <= it_mal.codigos_bloqueo


def test_clasificacion_semaforo_csv_todos_los_estados():
    sol_ok = _solicitud_sintetica(pk=410, estado="PRESENTADA", importe_factura=Decimal("18500.00"))
    fila_ok = parsear_factura_csv_xubio(
        _csv_bytes(
            "C-00004-00000123;Factura C;18/12/2026;18.500,00;Pesos Argentinos;"
            "[COOP-SOL-410];Organización Demo S.A."
        )
    )[0]

    # LISTA (verde)
    it_verde = clasificar_fila_csv(
        indice=0,
        fila=fila_ok,
        cuit_emisor=CUIT_EMISOR,
        solicitud=sol_ok,
        revision_solicitud="rev-csv-1",
        estado_local=EstadoLocalVinculacion(),
        item_lote=_item_lote_sintetico("PENDIENTE"),
    )
    assert it_verde.clasificacion == CLASIFICACION_LISTA
    assert it_verde.seleccionable is True
    assert it_verde.payload_post != ""

    # ADVERTENCIA (diferencia importe)
    sol_dif = _solicitud_sintetica(pk=410, importe_factura=Decimal("20000.00"))
    it_adv = clasificar_fila_csv(
        indice=1,
        fila=fila_ok,
        cuit_emisor=CUIT_EMISOR,
        solicitud=sol_dif,
        revision_solicitud="rev-csv-2",
        estado_local=EstadoLocalVinculacion(),
    )
    assert it_adv.clasificacion == CLASIFICACION_ADVERTENCIA
    assert it_adv.requiere_confirmacion_diferencia is True
    assert it_adv.diferencia_importe == Decimal("-1500.00")

    # YA_VINCULADA con ítem pendiente -> sincronizable
    comp_mismo = ReferenciaComprobanteLocal(
        pk=88,
        solicitud_id=410,
        tipo="FACTURA",
        cuit_emisor=CUIT_EMISOR,
        letra="C",
        punto_venta=4,
        numero=123,
        fecha_emision=date(2026, 12, 18),
        importe=Decimal("18500.00"),
        procedencia="EXTERNO_XUBIO",
        tiene_pdf=False,
    )
    it_ya = clasificar_fila_csv(
        indice=2,
        fila=fila_ok,
        cuit_emisor=CUIT_EMISOR,
        solicitud=sol_ok,
        revision_solicitud="rev-csv-3",
        estado_local=EstadoLocalVinculacion(
            factura_vigente_solicitud=comp_mismo,
            comprobante_misma_identidad=comp_mismo,
        ),
        item_lote=_item_lote_sintetico("PENDIENTE"),
    )
    assert it_ya.clasificacion == CLASIFICACION_YA_VINCULADA
    assert it_ya.puede_sincronizar_item_lote is True
    assert it_ya.seleccionable is True

    # BLOQUEADA: colisión con otra solicitud y solicitud OBSERVADA
    comp_otra = ReferenciaComprobanteLocal(
        pk=89,
        solicitud_id=999,
        tipo="FACTURA",
        cuit_emisor=CUIT_EMISOR,
        letra="C",
        punto_venta=4,
        numero=123,
        fecha_emision=date(2026, 12, 18),
        importe=Decimal("18500.00"),
        procedencia="EXTERNO_XUBIO",
        tiene_pdf=False,
    )
    it_col = clasificar_fila_csv(
        indice=3,
        fila=fila_ok,
        cuit_emisor=CUIT_EMISOR,
        solicitud=sol_ok,
        revision_solicitud="rev-csv-4",
        estado_local=EstadoLocalVinculacion(comprobante_misma_identidad=comp_otra),
    )
    assert it_col.clasificacion == CLASIFICACION_BLOQUEADA
    assert "COMPROBANTE_YA_VINCULADO" in it_col.codigos_bloqueo
    assert it_col.seleccionable is False

    sol_obs = _solicitud_sintetica(pk=410, estado="OBSERVADA")
    it_obs = clasificar_fila_csv(
        indice=4,
        fila=fila_ok,
        cuit_emisor=CUIT_EMISOR,
        solicitud=sol_obs,
        revision_solicitud="rev-csv-5",
        estado_local=EstadoLocalVinculacion(),
    )
    assert it_obs.clasificacion == CLASIFICACION_BLOQUEADA
    assert "SOLICITUD_OBSERVADA" in it_obs.codigos_bloqueo

    # SIN_COINCIDENCIA: sin marca
    fila_sin = FilaFacturaCsvXubio(
        numero_fila=5,
        numero_documento_raw="C-00004-00000129",
        tipo_raw="Factura C",
        fecha_raw="18/12/2026",
        importe_raw="18500.00",
        moneda_raw="ARS",
        descripcion="Sin marca",
        organizacion_nombre="Demo",
        marca=ResultadoMarcaSolicitud(MARCA_AUSENTE, None),
        tipo="FACTURA",
        letra="C",
        punto_venta=4,
        numero=129,
        fecha_emision=date(2026, 12, 18),
        importe=Decimal("18500.00"),
        moneda_codigo="ARS",
    )
    it_sin = clasificar_fila_csv(
        indice=5,
        fila=fila_sin,
        cuit_emisor=CUIT_EMISOR,
        solicitud=None,
    )
    assert it_sin.clasificacion == CLASIFICACION_SIN_COINCIDENCIA
    assert it_sin.seleccionable is False


# --- 4. Tope de 20 ítems en tanda API, permisos en servidor y parsers POST ---


def test_tope_20_tanda_api_y_permisos_sin_bd(settings):
    settings.XUBIO_ENABLED = True
    actor_op = Actor(
        subject_id=1,
        capabilities=frozenset(
            {
                "facturacion.consultar_todas",
                "facturacion.registrar_factura_externa",
                "documentos.incorporar",
            }
        ),
    )
    actor_sin_doc = Actor(
        subject_id=2,
        capabilities=frozenset(
            {"facturacion.consultar_todas", "facturacion.registrar_factura_externa"}
        ),
    )
    actor_lector = Actor(subject_id=3, capabilities=frozenset({"facturacion.consultar_todas"}))

    # 21 selecciones -> excede MAX_TANDA_CONCILIACION_API (20)
    veintiuno = [
        SeleccionConciliacionApi(solicitud_id=100 + i, transaccion_id=9000 + i, revision="r")
        for i in range(MAX_TANDA_CONCILIACION_API + 1)
    ]
    with pytest.raises(ValidationError, match="20"):
        ejecutar_conciliacion_api(actor_op, selecciones=veintiuno)

    # 0 selecciones -> error
    with pytest.raises(ValidationError, match="al menos un comprobante"):
        ejecutar_conciliacion_api(actor_op, selecciones=[])

    # Sin permiso facturacion.registrar_factura_externa -> PermissionDenied
    with pytest.raises(PermissionDenied):
        ejecutar_conciliacion_api(actor_lector, selecciones=veintiuno[:1])
    with pytest.raises(PermissionDenied):
        ejecutar_conciliacion_csv(actor_lector, filas_seleccionadas=[], cuit_emisor=CUIT_EMISOR)

    # Sin documentos.incorporar con recuperar_pdf=True -> PermissionDenied
    with pytest.raises(PermissionDenied):
        ejecutar_conciliacion_api(actor_sin_doc, selecciones=veintiuno[:1], recuperar_pdf=True)

    # Conformidad documental sin permiso o sin recuperar_pdf
    with pytest.raises(PermissionDenied):
        ejecutar_conciliacion_api(
            actor_op,
            selecciones=veintiuno[:1],
            recuperar_pdf=True,
            aceptar_respaldo=True,
        )

    actor_revisor = Actor(
        subject_id=4,
        capabilities=frozenset(
            {
                "facturacion.consultar_todas",
                "facturacion.registrar_factura_externa",
                "documentos.incorporar",
                "documentos.revisar",
                "documentos.consultar_metadatos",
            }
        ),
    )
    with pytest.raises(ValidationError, match="conformidad documental"):
        ejecutar_conciliacion_api(
            actor_revisor,
            selecciones=veintiuno[:1],
            recuperar_pdf=False,
            aceptar_respaldo=True,
        )


def test_parsear_selecciones_post_api_y_csv():
    qd_api = QueryDict(mutable=True)
    qd_api.appendlist(
        "seleccion_api",
        json.dumps({"k": "api_0", "s": 410, "t": 9001001, "r": "rev-1"}),
    )
    qd_api["confirmar_diferencia_api_0"] = "on"
    qd_api["motivo_diferencia_api_0"] = "Bonificación aplicada"
    qd_api["confirmar_enlace_manual_api_0"] = "on"

    sels_api = _parsear_selecciones_api_post(qd_api)
    assert len(sels_api) == 1
    assert sels_api[0].solicitud_id == 410
    assert sels_api[0].transaccion_id == 9001001
    assert sels_api[0].confirmar_diferencia_importe is True
    assert sels_api[0].motivo_diferencia == "Bonificación aplicada"
    assert sels_api[0].confirmar_enlace_manual is True

    qd_csv = QueryDict(mutable=True)
    qd_csv.appendlist(
        "seleccion_csv",
        json.dumps(
            {
                "k": "csv_0",
                "f": 2,
                "s": 410,
                "tp": "FACTURA",
                "l": "C",
                "pv": 4,
                "n": 123,
                "fe": "2026-12-18",
                "im": "18500.00",
                "r": "rev-csv",
            }
        ),
    )
    qd_csv["confirmar_diferencia_csv_0"] = "on"
    qd_csv["motivo_diferencia_csv_0"] = "Ajuste acordado"

    sels_csv = _parsear_selecciones_csv_post(qd_csv)
    assert len(sels_csv) == 1
    assert sels_csv[0].importe == Decimal("18500.00")
    assert sels_csv[0].fecha_emision == date(2026, 12, 18)
    assert sels_csv[0].confirmar_diferencia_importe is True
    assert sels_csv[0].motivo_diferencia == "Ajuste acordado"

    qd_mal = QueryDict(mutable=True)
    qd_mal.appendlist("seleccion_csv", "no-es-json")
    with pytest.raises(ValidationError):
        _parsear_selecciones_csv_post(qd_mal)


# --- 5. Renders sintéticos de xubio_conciliar.html, xubio_lotes.html y xubio_lote_detalle.html ---


def _ctx_conciliar_base(**overrides: Any) -> dict[str, Any]:
    actor = Actor(
        subject_id=1,
        capabilities=frozenset(
            {
                "facturacion.consultar_todas",
                "facturacion.registrar_factura_externa",
                "documentos.incorporar",
            }
        ),
    )
    lote = SimpleNamespace(
        pk=7,
        codigo_visible="LOTE-XUB-0007",
        etiqueta="Lote diciembre",
        items_pendientes=2,
        total_items=3,
    )
    base: dict[str, Any] = {
        "actor": actor,
        "tab_activa": "conciliar",
        "url_tab_preparar": "/facturacion/xubio/",
        "url_tab_lotes": "/facturacion/xubio/?tab=lotes",
        "url_tab_conciliar": "/facturacion/xubio/conciliar/",
        "url_cancelar": "/facturacion/xubio/?tab=lotes",
        "total_cola": 4,
        "total_lotes": 2,
        "total_pendientes_conciliacion": 2,
        "xubio_enabled": True,
        "puede_incorporar_documentos": True,
        "puede_aceptar": False,
        "max_tanda_api": MAX_TANDA_CONCILIACION_API,
        "lotes_disponibles": [lote],
        "lote_seleccionado": None,
        "lote_id_valor": "",
        "fecha_desde": "2026-12-01",
        "fecha_hasta": "2026-12-20",
        "cuit_emisor": CUIT_EMISOR,
        "opciones_api": {
            "recuperar_pdf": True,
            "guardar_sin_pdf_si_falla": True,
            "aceptar_respaldo": False,
        },
        "previsualizacion": None,
        "resultado_ejecucion": None,
        "errores_generales": [],
        "errores_campos": {},
        "request": RequestFactory().get("/facturacion/xubio/conciliar/"),
    }
    base.update(overrides)
    return base


def test_render_xubio_conciliar_api_on_y_api_off():
    html_on = render_to_string("facturacion/xubio_conciliar.html", _ctx_conciliar_base())
    assert "ui-tabs-underline fac-lote-tabs" in html_on
    assert "Historial de lotes" in html_on
    assert "Conciliar facturas" in html_on
    assert 'aria-current="page"' in html_on
    assert "Paso 1 de 3" in html_on
    assert "Conciliar desde API de Xubio" in html_on
    assert '<details class="ui-details fac-conc-csv-details">' in html_on
    assert '<details class="ui-details fac-conc-csv-details" open>' not in html_on
    assert "Alternativa sin PDF: conciliar desde archivo Factura.csv" in html_on
    assert "fac-conc-csv-fields" in html_on
    assert "fac-conc-csv-file" in html_on
    assert 'accept=".csv,text/csv"' in html_on
    assert "Previsualizar desde API" in html_on
    assert "Previsualizar Factura.csv" in html_on
    assert "Cancelar" in html_on
    assert "onclick=" not in html_on
    assert 'value="None"' not in html_on

    # Con error en CSV: <details> CSV se auto-abre
    html_csv_err = render_to_string(
        "facturacion/xubio_conciliar.html",
        _ctx_conciliar_base(
            abrir_conciliacion_csv=True,
            errores_campos={"archivo_csv": ["Adjuntá un archivo Factura.csv."]},
        ),
    )
    assert '<details class="ui-details fac-conc-csv-details" open>' in html_csv_err

    # Con XUBIO_ENABLED=False: CSV directo en primer plano (sin <details> colapsado ni API)
    html_off = render_to_string(
        "facturacion/xubio_conciliar.html",
        _ctx_conciliar_base(xubio_enabled=False),
    )
    assert "Previsualizar desde API" not in html_off
    assert "fac-conc-csv-details" not in html_off
    assert "La consulta por API de Xubio está deshabilitada" in html_off
    assert "Conciliar desde archivo CSV" in html_off
    assert "fac-conc-csv-file" in html_off
    assert 'type="file"' in html_off
    assert "onclick=" not in html_off


def test_render_xubio_conciliar_vista_previa_y_resultados():
    sol_ok = _solicitud_sintetica(pk=410, importe_factura=Decimal("18500.00"))
    sol_dif = _solicitud_sintetica(pk=411, numero_visible=411, importe_factura=Decimal("20000.00"))
    cand_ok = _candidato_sintetico(transaccion_id=9001001, importe=Decimal("18500.00"))
    cand_dif = _candidato_sintetico(
        transaccion_id=9001002, numero=124, importe=Decimal("18500.00")
    )

    diag_ok = evaluar_candidato_xubio(
        solicitud=sol_ok,
        candidato=cand_ok,
        revision_solicitud="rev-410",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    diag_dif = evaluar_candidato_xubio(
        solicitud=sol_dif,
        candidato=cand_dif,
        revision_solicitud="rev-411",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    it_lista = clasificar_candidato_api(
        indice=0,
        candidato=cand_ok,
        transaccion_id=9001001,
        descripcion_origen="[COOP-SOL-410]",
        marca=extraer_marca_solicitud("[COOP-SOL-410]"),
        origen_emparejamiento="MARCA",
        solicitud=sol_ok,
        diagnostico_candidato=diag_ok,
        item_lote=_item_lote_sintetico("PENDIENTE"),
    )
    it_adv = clasificar_candidato_api(
        indice=1,
        candidato=cand_dif,
        transaccion_id=9001002,
        descripcion_origen="[COOP-SOL-411]",
        marca=extraer_marca_solicitud("[COOP-SOL-411]"),
        origen_emparejamiento="MARCA",
        solicitud=sol_dif,
        diagnostico_candidato=diag_dif,
    )
    it_bloq = clasificar_candidato_api(
        indice=2,
        candidato=cand_ok,
        transaccion_id=9001003,
        descripcion_origen="Sin marca",
        marca=ResultadoMarcaSolicitud(MARCA_AUSENTE, None),
        origen_emparejamiento="NINGUNO",
        solicitud=None,
        diagnostico_candidato=None,
    )

    prev = ResultadoPrevisualizacionConciliacion(
        modo="API",
        items=(it_lista, it_adv, it_bloq),
        listas=(it_lista,),
        con_advertencias=(it_adv,),
        ya_vinculadas=(),
        bloqueadas=(it_bloq,),
        sin_coincidencia=(it_bloq,),
        cuit_emisor=CUIT_EMISOR,
        total_origen=3,
        limite_tanda=MAX_TANDA_CONCILIACION_API,
    )
    html_prev = render_to_string(
        "facturacion/xubio_conciliar.html",
        _ctx_conciliar_base(previsualizacion=prev),
    )
    assert "Paso 2 de 3" in html_prev
    assert "Cambiar criterios" in html_prev
    assert "Vista previa de conciliación" in html_prev
    assert "Tope por tanda API" in html_prev
    assert "30-71234567-1" in html_prev
    assert "$ 18.500,00" in html_prev
    assert "Confirmo diferencia de importe" in html_prev
    assert "motivo_diferencia_api_1" in html_prev
    assert "fac-conc-options-panel" in html_prev
    assert "Confirmar conciliación (API)" in html_prev
    # Paso 2 exclusivo: oculta formularios de entrada de Paso 1
    assert "Previsualizar desde API" not in html_prev
    assert "Previsualizar Factura.csv" not in html_prev
    assert "onclick=" not in html_prev

    # Render de resultados con PDF descargado + PDF pendiente de reintento + error aislado
    res_ejec = ResultadoEjecucionConciliacion(
        modo="API",
        resultados=(
            ResultadoItemConciliacion(
                indice=0,
                modo="API",
                estado=ESTADO_RESULTADO_VINCULADA,
                solicitud_id=410,
                transaccion_id=9001001,
                comprobante_id=501,
                comprobante_identificacion="Factura C 00004-00000123",
                importe=Decimal("18500.00"),
                estado_pdf="DESCARGADO",
                documento_id=701,
                lote_actualizado_id=7,
                lote_codigo="LOTE-XUB-0007",
                lote_estado="CONCILIADO_PARCIAL",
                revision_actual="rev-nuevo-1",
                mensaje="Comprobante vinculado desde Xubio.",
            ),
            ResultadoItemConciliacion(
                indice=1,
                modo="API",
                estado=ESTADO_RESULTADO_VINCULADA,
                solicitud_id=411,
                transaccion_id=9001002,
                comprobante_id=502,
                comprobante_identificacion="Factura C 00004-00000124",
                importe=Decimal("20000.00"),
                estado_pdf="PENDIENTE_REINTENTO",
                documento_id=None,
                lote_actualizado_id=7,
                lote_codigo="LOTE-XUB-0007",
                lote_estado="CONCILIADO_PARCIAL",
                revision_actual="rev-nuevo-2",
                mensaje="El comprobante se vinculó sin PDF porque falló la descarga.",
            ),
            ResultadoItemConciliacion(
                indice=2,
                modo="API",
                estado=ESTADO_RESULTADO_ERROR,
                solicitud_id=412,
                transaccion_id=9001003,
                codigo_error="SOLICITUD_OBSERVADA",
                mensaje="La solicitud cambió a estado Observada.",
            ),
            ResultadoItemConciliacion(
                indice=3,
                modo="API",
                estado=ESTADO_RESULTADO_YA_VINCULADA,
                solicitud_id=413,
                transaccion_id=9001004,
                comprobante_id=504,
                comprobante_identificacion="Factura C 00004-00000125",
                importe=Decimal("10000.00"),
                estado_pdf="DESCARGADO",
                mensaje="Ya vinculada a esta solicitud; estado de lote sincronizado.",
            ),
        ),
        total_procesados=4,
        vinculados=2,
        pdfs_descargados=1,
        pdfs_pendientes_reintento=1,
        pdfs_omitidos=0,
        ya_vinculados=1,
        errores=1,
        lotes_actualizados=(
            ResumenLoteActualizado(
                lote_id=7,
                codigo_visible="LOTE-XUB-0007",
                estado="CONCILIADO_PARCIAL",
                estado_display="Conciliado parcial",
            ),
        ),
    )
    html_res = render_to_string(
        "facturacion/xubio_conciliar.html",
        _ctx_conciliar_base(resultado_ejecucion=res_ejec),
    )
    assert "Paso 3 de 3" in html_res
    assert "Resultado de la conciliación" in html_res
    assert "Nueva conciliación" in html_res
    assert "Ver historial de lotes" in html_res
    assert "LOTE-XUB-0007" in html_res
    assert "Conciliado parcial" in html_res
    assert "Reintentar PDF" in html_res
    assert "/facturacion/411/comprobantes/502/xubio/pdf/" in html_res
    assert 'value="rev-nuevo-2"' in html_res
    assert "/facturacion/410/" in html_res
    assert "PDF descargado" in html_res
    assert "PDF pendiente de reintento" in html_res
    assert "Error aislado" in html_res
    # Paso 3 exclusivo: oculta formularios de Paso 1 y vista previa de Paso 2
    assert "Previsualizar desde API" not in html_res
    assert "Vista previa de conciliación" not in html_res
    assert "onclick=" not in html_res


def test_render_acceso_conciliar_en_lotes_y_detalle():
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
    ctx_det = {
        "actor": actor,
        "lote": lote,
        "items": [],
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
            "producto_default": "",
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
    html_con = render_to_string("facturacion/xubio_lote_detalle.html", ctx_det)
    assert "Conciliar este lote" in html_con
    assert "/facturacion/xubio/conciliar/?lote_id=7" in html_con

    html_sin = render_to_string(
        "facturacion/xubio_lote_detalle.html",
        {**ctx_det, "tiene_pendientes": False, "cantidad_pendientes": 0},
    )
    assert "Conciliar este lote" not in html_sin

    # Verificar que SimpleUploadedFile funciona con parsear_factura_csv_xubio
    subido = SimpleUploadedFile(
        "Factura.csv",
        _csv_bytes("C-00004-00000123;Factura C;18/12/2026;18500.00;ARS;[COOP-SOL-410];Demo"),
        content_type="text/csv",
    )
    assert len(parsear_factura_csv_xubio(subido)) == 1
