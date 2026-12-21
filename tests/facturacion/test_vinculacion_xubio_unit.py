"""Pruebas unitarias sin BD ni red para vinculación de facturas Xubio (#253)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from django.http import Http404
from django.template.loader import render_to_string
from django.test import RequestFactory

from facturacion.integraciones.xubio import (
    XubioConfig,
    XubioConfiguracionError,
    XubioDeshabilitadoError,
    XubioNoDisponibleError,
)
from facturacion.integraciones.xubio_normalizacion import (
    CandidatoComprobanteXubio,
    XubioNormalizacionError,
    normalizar_cliente,
    normalizar_comprobante_venta,
)
from facturacion.views_xubio import ReintentarPdfXubioView, VincularXubioView
from facturacion.vinculacion_xubio import (
    COINCIDENCIA_EXACTA,
    COINCIDENCIA_MARCA_SOLICITUD,
    COINCIDENCIA_OTRA,
    COINCIDENCIA_PROBABLE,
    ESTADO_LOCAL_COINCIDE_MANUAL,
    ESTADO_LOCAL_COLISION_OTRA,
    ESTADO_LOCAL_NUEVO,
    ESTADO_LOCAL_YA_VINCULADO,
    ConflictoVinculacionXubioError,
    EstadoLocalVinculacion,
    ItemListadoXubio,
    ReferenciaComprobanteLocal,
    ReferenciaVinculoLocal,
    ValidacionVinculacionXubioError,
    _obtener_candidato_desde_xubio,
    _validar_config_vinculacion,
    _validar_diagnostico_para_confirmar,
    confirmar_vinculacion_xubio,
    consultar_candidato_xubio,
    evaluar_candidato_xubio,
    listar_comprobantes_xubio,
    reintentar_pdf_xubio,
    ventana_prebusqueda_xubio,
)
from identidad.services import Actor

CUIT_EMISOR = "30700000997"
CUIT_RECEPTOR = "30700000016"
CUIT_RECEPTOR_GUIONES = "30-70000001-6"
CUIT_OTRO = "30712345671"
CUIT_INVALIDO = "30700000011"
EMPRESA_ID = "EMP_DEMO_01"


def _solicitud_falsa(**overrides: Any) -> SimpleNamespace:
    base = {
        "pk": 410,
        "numero_visible": 410,
        "estado": "PRESENTADA",
        "estado_seguimiento": "Presentada",
        "cuit_receptor": CUIT_RECEPTOR,
        "nombre_receptor": "Organización Demo S.A.",
        "nombre_solicitante": "Solicitante Demo",
        "correo_solicitante": "solicitante@ejemplo.invalid",
        "importe_factura": Decimal("45000.00"),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _candidato_valido(**overrides: Any) -> CandidatoComprobanteXubio:
    base: dict[str, Any] = {
        "transaccion_id": 9001001,
        "tipo": "FACTURA",
        "letra": "C",
        "punto_venta": 4,
        "numero": 123,
        "fecha_emision": date(2026, 12, 18),
        "importe": Decimal("45000.00"),
        "moneda_codigo": "ARS",
        "empresa_xubio_id": EMPRESA_ID,
        "cuit_emisor": CUIT_EMISOR,
        "external_id": "EXT-DEMO-01",
        "cliente_id": 500,
        "cuit_receptor_xubio": CUIT_RECEPTOR,
        "nombre_receptor_xubio": "Organización Demo S.A.",
        "categoria_fiscal_xubio": "Responsable Inscripto",
        "cae": "76500000000123",
        "cae_vencimiento": date(2026, 12, 28),
        "punto_venta_electronico": True,
    }
    base.update(overrides)
    return CandidatoComprobanteXubio(**base)


def _config_valida(**overrides: Any) -> XubioConfig:
    base: dict[str, Any] = {
        "enabled": True,
        "api_base_url": "https://xubio.com/API/1.1",
        "allowed_hosts": ("xubio.com", "main.xubio.com"),
        "client_id": "cid-sintetico",
        "client_secret": "csec-sintetico",
        "empresa_id": EMPRESA_ID,
        "cuit_emisor": CUIT_EMISOR,
        "timeout_seconds": 20,
        "permitir_sin_cae": False,
    }
    base.update(overrides)
    return XubioConfig(**base)


def _actor_falso(*caps: str) -> Actor:
    return Actor(
        subject_id=42,
        capabilities=frozenset(caps),
        email_registrado="operador@ejemplo.invalid",
    )


# --- Diagnóstico puro del candidato (sin BD) ---


def test_evaluar_candidato_coincidencia_exacta():
    diag = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(),
        candidato=_candidato_valido(),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    assert diag.estado_local == ESTADO_LOCAL_NUEVO
    assert diag.puede_confirmar is True
    assert diag.bloqueos == ()
    assert diag.advertencias == ()
    assert diag.diferencia_importe == Decimal("0.00")
    assert diag.requiere_confirmacion_diferencia is False
    assert diag.requiere_confirmacion_enlace_manual is False
    assert diag.sin_cae_permitido is False


@pytest.mark.parametrize(
    ("cambios_cand", "cambios_sol", "anulado", "permitir_sin_cae", "codigo_esperado"),
    [
        ({"tipo": "Recibo (no admitido)"}, {}, False, False, "TIPO_NO_ADMITIDO"),
        ({"moneda_codigo": "USD"}, {}, False, False, "MONEDA_NO_ADMITIDA"),
        ({"cuit_emisor": CUIT_OTRO}, {}, False, False, "EMISOR_INCOMPATIBLE"),
        ({"cuit_receptor_xubio": CUIT_OTRO}, {}, False, False, "DISCREPANCIA_RECEPTOR"),
        ({"cuit_receptor_xubio": None}, {}, False, False, "DISCREPANCIA_RECEPTOR"),
        ({"cae": None}, {}, False, False, "CAE_OBLIGATORIO"),
        ({}, {}, True, False, "COMPROBANTE_ANULADO"),
        ({}, {"estado": "CERRADA"}, False, False, "SOLICITUD_NO_ABIERTA"),
        ({}, {"estado": "ANULADA"}, False, False, "SOLICITUD_NO_ABIERTA"),
    ],
)
def test_evaluar_candidato_bloqueos_duros(
    cambios_cand, cambios_sol, anulado, permitir_sin_cae, codigo_esperado
):
    diag = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(**cambios_sol),
        candidato=_candidato_valido(**cambios_cand),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        permitir_sin_cae=permitir_sin_cae,
        anulado=anulado,
    )
    assert diag.puede_confirmar is False
    assert codigo_esperado in diag.codigos_bloqueo

    with pytest.raises(ValidacionVinculacionXubioError) as exc_info:
        _validar_diagnostico_para_confirmar(
            diag,
            confirmar_diferencia_importe=True,
            motivo_diferencia="Motivo cualquiera",
            confirmar_enlace_manual=True,
        )
    assert exc_info.value.codigo == codigo_esperado


def test_evaluar_candidato_sin_cae_habilitado_en_entorno_ensayo():
    diag = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(),
        candidato=_candidato_valido(cae=None, cae_vencimiento=None, punto_venta_electronico=False),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        permitir_sin_cae=True,
    )
    assert diag.puede_confirmar is True
    assert diag.sin_cae_permitido is True
    assert "SIN_CAE_ENSAYO" in diag.codigos_advertencia


def test_evaluar_candidato_diferencia_importe_exige_confirmacion_y_motivo():
    diag = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(importe_factura=Decimal("45000.00")),
        candidato=_candidato_valido(importe=Decimal("42500.00")),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    assert diag.puede_confirmar is True
    assert diag.diferencia_importe == Decimal("-2500.00")
    assert diag.requiere_confirmacion_diferencia is True
    assert "DIFERENCIA_IMPORTE" in diag.codigos_advertencia

    with pytest.raises(ValidacionVinculacionXubioError) as exc_sin_check:
        _validar_diagnostico_para_confirmar(
            diag,
            confirmar_diferencia_importe=False,
            motivo_diferencia="",
            confirmar_enlace_manual=False,
        )
    assert exc_sin_check.value.codigo == "DIFERENCIA_IMPORTE_SIN_CONFIRMAR"
    assert "confirmar_diferencia_importe" in exc_sin_check.value.message_dict
    assert "motivo_diferencia" in exc_sin_check.value.message_dict

    with pytest.raises(ValidacionVinculacionXubioError) as exc_largo:
        _validar_diagnostico_para_confirmar(
            diag,
            confirmar_diferencia_importe=True,
            motivo_diferencia="x" * 2001,
            confirmar_enlace_manual=False,
        )
    assert exc_largo.value.codigo == "MOTIVO_DIFERENCIA_OBLIGATORIO"

    motivo = _validar_diagnostico_para_confirmar(
        diag,
        confirmar_diferencia_importe=True,
        motivo_diferencia="  Descuento acordado por nota interna.  ",
        confirmar_enlace_manual=False,
    )
    assert motivo == "Descuento acordado por nota interna."


def test_evaluar_candidato_enlace_manual_colisiones_y_notas():
    manual_sin_pdf = ReferenciaComprobanteLocal(
        pk=77,
        solicitud_id=410,
        tipo="FACTURA",
        cuit_emisor=CUIT_EMISOR,
        letra="C",
        punto_venta=4,
        numero=123,
        fecha_emision=date(2026, 12, 18),
        importe=Decimal("45000.00"),
        procedencia="EXTERNO_XUBIO",
        tiene_pdf=False,
        vinculo_tecnico=None,
    )
    diag_manual = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(),
        candidato=_candidato_valido(),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        estado_local=EstadoLocalVinculacion(
            factura_vigente_solicitud=manual_sin_pdf,
            comprobante_misma_identidad=manual_sin_pdf,
        ),
    )
    assert diag_manual.estado_local == ESTADO_LOCAL_COINCIDE_MANUAL
    assert diag_manual.puede_confirmar is True
    assert diag_manual.requiere_confirmacion_enlace_manual is True
    assert diag_manual.comprobante_local_id == 77
    assert diag_manual.comprobante_local_tiene_pdf is False

    with pytest.raises(ValidacionVinculacionXubioError) as exc_manual:
        _validar_diagnostico_para_confirmar(
            diag_manual,
            confirmar_diferencia_importe=False,
            motivo_diferencia="",
            confirmar_enlace_manual=False,
        )
    assert exc_manual.value.codigo == "ENLACE_MANUAL_SIN_CONFIRMAR"

    # Misma solicitud, ya vinculado técnicamente
    vinc_misma = ReferenciaVinculoLocal(
        pk=10,
        comprobante_id=77,
        solicitud_id=410,
        empresa_xubio_id=EMPRESA_ID,
        recurso_xubio="comprobanteVentaBean",
        transaccion_id=9001001,
        identidad_fiscal=(CUIT_EMISOR, "FACTURA", "C", 4, 123),
        estado_pdf="DESCARGADO",
    )
    diag_ya = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(),
        candidato=_candidato_valido(),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        estado_local=EstadoLocalVinculacion(vinculo_misma_clave=vinc_misma),
    )
    assert diag_ya.estado_local == ESTADO_LOCAL_YA_VINCULADO
    assert diag_ya.ya_vinculado is True
    assert diag_ya.puede_confirmar is False

    # Colisión técnica en otra solicitud -> 409 ConflictoVinculacionXubioError
    vinc_otra = ReferenciaVinculoLocal(
        pk=11,
        comprobante_id=88,
        solicitud_id=999,
        empresa_xubio_id=EMPRESA_ID,
        recurso_xubio="comprobanteVentaBean",
        transaccion_id=9001001,
        identidad_fiscal=(CUIT_EMISOR, "FACTURA", "C", 4, 123),
        estado_pdf="DESCARGADO",
    )
    diag_col = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(),
        candidato=_candidato_valido(),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        estado_local=EstadoLocalVinculacion(vinculo_misma_clave=vinc_otra),
    )
    assert diag_col.estado_local == ESTADO_LOCAL_COLISION_OTRA
    assert diag_col.puede_confirmar is False
    with pytest.raises(ConflictoVinculacionXubioError) as exc_col:
        _validar_diagnostico_para_confirmar(
            diag_col,
            confirmar_diferencia_importe=False,
            motivo_diferencia="",
            confirmar_enlace_manual=False,
        )
    assert exc_col.value.codigo == "COMPROBANTE_YA_VINCULADO"

    # Otra factura distinta en la misma solicitud -> YA_TIENE_FACTURA (409)
    otra_factura = ReferenciaComprobanteLocal(
        pk=78,
        solicitud_id=410,
        tipo="FACTURA",
        cuit_emisor=CUIT_EMISOR,
        letra="C",
        punto_venta=4,
        numero=999,
        fecha_emision=date(2026, 12, 10),
        importe=Decimal("45000.00"),
        procedencia="EXTERNO_XUBIO",
        tiene_pdf=True,
    )
    diag_otra_fac = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(),
        candidato=_candidato_valido(),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        estado_local=EstadoLocalVinculacion(factura_vigente_solicitud=otra_factura),
    )
    assert "YA_TIENE_FACTURA" in diag_otra_fac.codigos_bloqueo
    with pytest.raises(ConflictoVinculacionXubioError) as exc_fac:
        _validar_diagnostico_para_confirmar(
            diag_otra_fac,
            confirmar_diferencia_importe=False,
            motivo_diferencia="",
            confirmar_enlace_manual=False,
        )
    assert exc_fac.value.codigo == "YA_TIENE_FACTURA"

    # Nota de crédito sin factura -> bloqueo; con factura compatible -> OK sin warning de importe
    nc = _candidato_valido(tipo="NOTA_CREDITO", numero=200, importe=Decimal("5000.00"))
    diag_nc_sin = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(),
        candidato=nc,
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    assert "FALTA_FACTURA_ORIGEN" in diag_nc_sin.codigos_bloqueo

    diag_nc_ok = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(),
        candidato=nc,
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        estado_local=EstadoLocalVinculacion(factura_vigente_solicitud=otra_factura),
    )
    assert diag_nc_ok.puede_confirmar is True
    assert diag_nc_ok.requiere_confirmacion_diferencia is False


# --- Normalización "CUIT" mayúsculas + consulta externa con fallback cliente / PV ---


def test_fallback_cuit_mayusculas_y_cliente_en_obtener_candidato():
    class ClienteFalso:
        def __init__(self) -> None:
            self.llamadas: list[tuple[str, Any]] = []

        def obtener_comprobante_venta(self, tx_id: int) -> dict[str, Any]:
            self.llamadas.append(("obtener_comprobante_venta", tx_id))
            return {
                "transaccionid": tx_id,
                "tipo": 1,
                "numeroDocumento": "C-00004-00000123",
                "fecha": "2026-12-18",
                "importetotal": Decimal("45000.00"),
                "moneda": {"ID": -2, "codigo": "PESOS_ARGENTINOS"},
                "puntoVenta": {"ID": 14, "nombre": "PV 00004"},
                "cliente": {"ID": 500, "nombre": "Organización Demo S.A."},
                "CAE": "76500000000123",
            }

        def obtener_cliente(self, cli_id: int) -> dict[str, Any]:
            self.llamadas.append(("obtener_cliente", cli_id))
            return {
                "cliente_id": cli_id,
                "nombre": "Organización Demo S.A.",
                "CUIT": CUIT_RECEPTOR_GUIONES,
                "identificacionTributaria": {"codigo": "80", "nombre": "CUIT"},
            }

        def listar_puntos_venta(self) -> list[dict[str, Any]]:
            self.llamadas.append(("listar_puntos_venta", None))
            return [
                {
                    "puntoVentaId": 14,
                    "nombre": "PV 00004",
                    "puntoVenta": "00004",
                    "factElectronicaConXB": 1,
                }
            ]

    cliente = ClienteFalso()
    candidato, anulado = _obtener_candidato_desde_xubio(
        transaccion_id=9001001,
        cliente=cliente,
        config=_config_valida(),
    )
    assert anulado is False
    assert candidato.cuit_receptor_xubio == CUIT_RECEPTOR
    assert candidato.punto_venta_electronico is True
    assert cliente.llamadas == [
        ("obtener_comprobante_venta", 9001001),
        ("obtener_cliente", 500),
        ("listar_puntos_venta", None),
    ]

    # También valida CUIL por nombre y mantiene estricto validar_cuit
    cli_cuil = normalizar_cliente(
        {
            "cliente_id": 600,
            "nombre": "Persona Demo",
            "CUIT": CUIT_OTRO,
            "identificacionTributaria": {"codigo": "86", "nombre": "CUIL"},
        }
    )
    assert cli_cuil.cuit == CUIT_OTRO

    with pytest.raises(XubioNormalizacionError):
        normalizar_comprobante_venta(
            {
                "transaccionid": 9001009,
                "tipo": 1,
                "numeroDocumento": "C-00004-00000129",
                "fecha": "2026-12-18",
                "importetotal": Decimal("100.00"),
                "moneda": -2,
                "cliente": {
                    "ID": 601,
                    "nombre": "Inválido",
                    "CUIT": CUIT_INVALIDO,
                    "identificacionTributaria": {"codigo": "80", "nombre": "CUIT"},
                },
            }
        )


def test_obtener_candidato_construye_preview_bloqueado_para_recibo_y_dolares():
    class ClienteReciboUsd:
        def obtener_comprobante_venta(self, tx_id: int) -> dict[str, Any]:
            return {
                "transaccionid": tx_id,
                "tipo": 4,
                "numeroDocumento": "X-00004-00000010",
                "fecha": "2026-12-18",
                "importetotal": Decimal("1000.00"),
                "moneda": {"ID": -3, "codigo": "DOLARES"},
                "puntoVenta": {"ID": 14, "factElectronicaConXB": 1},
                "cliente": {"ID": 500, "nombre": "Demo", "CUIT": CUIT_RECEPTOR_GUIONES},
                "CAE": "76500000000123",
            }

    candidato, _ = _obtener_candidato_desde_xubio(
        transaccion_id=9001010,
        cliente=ClienteReciboUsd(),
        config=_config_valida(),
    )
    diag = evaluar_candidato_xubio(
        solicitud=_solicitud_falsa(),
        candidato=candidato,
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    assert diag.puede_confirmar is False
    assert {"TIPO_NO_ADMITIDO", "MONEDA_NO_ADMITIDA"} <= diag.codigos_bloqueo


# --- Deshabilitado por defecto, configuración obligatoria y rutas opt-in sin BD ---


def test_servicios_y_vistas_cortan_en_seco_con_xubio_deshabilitado(settings, monkeypatch):
    settings.XUBIO_ENABLED = False
    actor = _actor_falso(
        "facturacion.consultar_todas",
        "facturacion.registrar_factura_externa",
        "documentos.incorporar",
    )

    class ClienteNoDebeLlamarse:
        def __getattr__(self, nombre: str):
            raise AssertionError(f"No debe invocar Xubio con XUBIO_ENABLED=False ({nombre})")

    cliente_trampa = ClienteNoDebeLlamarse()

    with pytest.raises(XubioDeshabilitadoError):
        consultar_candidato_xubio(
            actor=actor, numero_publico=1, transaccion_id=9001001, cliente=cliente_trampa
        )
    with pytest.raises(XubioDeshabilitadoError):
        listar_comprobantes_xubio(actor=actor, numero_publico=1, cliente=cliente_trampa)
    with pytest.raises(XubioDeshabilitadoError):
        confirmar_vinculacion_xubio(
            actor=actor,
            numero_publico=1,
            transaccion_id=9001001,
            revision_esperada="rev-1",
            cliente=cliente_trampa,
        )
    with pytest.raises(XubioDeshabilitadoError):
        reintentar_pdf_xubio(
            actor=actor,
            numero_publico=1,
            comprobante_id=10,
            revision_esperada="rev-1",
            cliente=cliente_trampa,
        )

    # Las vistas devuelven 404 sin tocar BD ni Xubio cuando XUBIO_ENABLED=False.
    monkeypatch.setattr("facturacion.views.resolve_actor", lambda req: actor)
    rf = RequestFactory()
    with pytest.raises(Http404):
        VincularXubioView.as_view()(rf.get("/facturacion/1/comprobantes/xubio/"), numero=1)
    with pytest.raises(Http404):
        VincularXubioView.as_view()(rf.post("/facturacion/1/comprobantes/xubio/"), numero=1)
    with pytest.raises(Http404):
        ReintentarPdfXubioView.as_view()(
            rf.post("/facturacion/1/comprobantes/10/xubio/pdf/"), numero=1, comprobante_id=10
        )


def test_validar_config_vinculacion_exige_empresa_y_cuit_emisor():
    with pytest.raises(XubioConfiguracionError):
        _validar_config_vinculacion(_config_valida(empresa_id=None))
    with pytest.raises(XubioConfiguracionError):
        _validar_config_vinculacion(_config_valida(cuit_emisor=None))
    with pytest.raises(XubioConfiguracionError):
        _validar_config_vinculacion(_config_valida(cuit_emisor=CUIT_INVALIDO))


def test_listar_comprobantes_xubio_filtro_q_y_orden_coincidencias(settings, monkeypatch):
    settings.XUBIO_ENABLED = True
    clave_idem = "11111111-2222-3333-4444-555555555555"
    solicitud = _solicitud_falsa(
        pk=410,
        cuit_receptor=CUIT_RECEPTOR,
        nombre_receptor="Organización Demo S.A.",
        importe_factura=Decimal("45000.00"),
        clave_idempotencia=clave_idem,
    )
    actor = _actor_falso("facturacion.consultar_todas", "facturacion.registrar_factura_externa")
    monkeypatch.setattr("facturacion.vinculacion_xubio.autorizar_registro", lambda a, n: solicitud)

    crudos = [
        # Reciente pero sin coincidencia (OTRA — distinto CUIT incluso con mismo importe)
        {
            "transaccionid": 9001001,
            "tipo": 1,
            "numeroDocumento": "B-00001-00000099",
            "fecha": "2026-12-20",
            "importetotal": Decimal("45000.00"),
            "moneda": -2,
            "cliente": {"ID": 10, "nombre": "Otra Entidad SRL", "CUIT": CUIT_OTRO},
            "descripcion": "Servicio mensual",
        },
        # Probable por importe exacto sin CUIT informado
        {
            "transaccionid": 9001002,
            "tipo": 1,
            "numeroDocumento": "B-00001-00000005",
            "fecha": "2026-12-17",
            "importetotal": Decimal("45000.00"),
            "moneda": -2,
            "cliente": {"ID": 11, "nombre": "Empresa Tercera SA"},
        },
        # Probable por mismo CUIT (importe distinto)
        {
            "transaccionid": 9001003,
            "tipo": 1,
            "numeroDocumento": "B-00001-00000006",
            "fecha": "2026-12-19",
            "importetotal": Decimal("30000.00"),
            "moneda": -2,
            "cliente": {
                "ID": 12,
                "nombre": "Organización Demo S.A.",
                "CUIT": CUIT_RECEPTOR_GUIONES,
            },
        },
        # Coincidencia exacta por mismo CUIT + mismo importe (sin marca)
        {
            "transaccionid": 9001007,
            "tipo": 1,
            "numeroDocumento": "B-00001-00000007",
            "fecha": "2026-12-14",
            "importetotal": Decimal("45000.00"),
            "moneda": -2,
            "cliente": {
                "ID": 12,
                "nombre": "Organización Demo S.A.",
                "CUIT": CUIT_RECEPTOR_GUIONES,
            },
        },
        # Marca de solicitud por [COOP-SOL-410] en observaciones (fecha más antigua)
        {
            "transaccionid": 9001004,
            "tipo": 1,
            "numeroDocumento": "C-00004-00000123",
            "fecha": "2026-12-15",
            "importetotal": Decimal("45000.00"),
            "moneda": -2,
            "cliente": {"ID": 12, "nombre": "Organización Demo S.A."},
            "observaciones": "[COOP-SOL-410] Lote diciembre",
        },
        # Marca de solicitud por externalId == clave_idempotencia (más reciente que la marca)
        {
            "transaccionid": 9001005,
            "tipo": 1,
            "numeroDocumento": "C-00004-00000124",
            "fecha": "2026-12-16",
            "importetotal": Decimal("45000.00"),
            "moneda": -2,
            "cliente": {"ID": 12, "nombre": "Organización Demo S.A."},
            "externalId": clave_idem,
        },
        # Recibo no admitido con mismo importe: queda OTRA
        {
            "transaccionid": 9001006,
            "tipo": 4,
            "numeroDocumento": "X-00001-00000001",
            "fecha": "2026-12-21",
            "importetotal": Decimal("45000.00"),
            "moneda": -2,
            "cliente": {"ID": 12, "nombre": "Organización Demo S.A."},
        },
    ]

    class ClienteListadoFalso:
        config = _config_valida()

        def listar_comprobantes_venta(self, fecha_desde=None, fecha_hasta=None):
            return list(crudos)

    cliente = ClienteListadoFalso()
    todos = listar_comprobantes_xubio(actor=actor, numero_publico=410, cliente=cliente)
    assert [it.transaccion_id for it in todos] == [
        9001005,  # MARCA_SOLICITUD (externalId, 2026-12-16)
        9001004,  # MARCA_SOLICITUD ([COOP-SOL-410], 2026-12-15)
        9001007,  # EXACTA (mismo CUIT + mismo importe, 2026-12-14)
        9001003,  # PROBABLE (mismo CUIT, 2026-12-19)
        9001002,  # PROBABLE (importe sin CUIT, 2026-12-17)
        9001006,  # OTRA (no admitido, 2026-12-21)
        9001001,  # OTRA (CUIT distinto, 2026-12-20)
    ]
    assert todos[0].coincidencia == COINCIDENCIA_MARCA_SOLICITUD
    assert todos[1].coincidencia == COINCIDENCIA_MARCA_SOLICITUD
    assert todos[2].coincidencia == COINCIDENCIA_EXACTA
    assert todos[3].coincidencia == COINCIDENCIA_PROBABLE
    assert todos[4].coincidencia == COINCIDENCIA_PROBABLE
    assert todos[5].coincidencia == COINCIDENCIA_OTRA
    assert todos[5].admitido is False
    assert todos[6].coincidencia == COINCIDENCIA_OTRA

    # Filtro q por número de comprobante
    por_num = listar_comprobantes_xubio(
        actor=actor, numero_publico=410, q="B-00001-00000006", cliente=cliente
    )
    assert [it.transaccion_id for it in por_num] == [9001003]

    # Filtro q por CUIT con guiones o sin guiones
    por_cuit_g = listar_comprobantes_xubio(
        actor=actor, numero_publico=410, q=CUIT_RECEPTOR_GUIONES, cliente=cliente
    )
    por_cuit_d = listar_comprobantes_xubio(
        actor=actor, numero_publico=410, q=CUIT_RECEPTOR, cliente=cliente
    )
    assert [it.transaccion_id for it in por_cuit_g] == [9001007, 9001003]
    assert [it.transaccion_id for it in por_cuit_d] == [9001007, 9001003]

    # Filtro q por observaciones / marca
    por_obs = listar_comprobantes_xubio(
        actor=actor, numero_publico=410, q="COOP-SOL-410", cliente=cliente
    )
    assert [it.transaccion_id for it in por_obs] == [9001004]

    # Filtro q por nombre sin tilde
    por_nom = listar_comprobantes_xubio(
        actor=actor, numero_publico=410, q="otra entidad", cliente=cliente
    )
    assert [it.transaccion_id for it in por_nom] == [9001001]


def test_ventana_prebusqueda_y_vista_prebusqueda_automatica_resiliente(settings, monkeypatch):
    # Ventana acotada: 7 días antes de fecha_presentacion, tope 30 días
    d1, h1 = ventana_prebusqueda_xubio(
        _solicitud_falsa(fecha_presentacion=datetime(2026, 12, 15, 10, 0)),
        hoy=date(2026, 12, 20),
    )
    assert (d1, h1) == (date(2026, 12, 8), date(2026, 12, 20))

    d2, h2 = ventana_prebusqueda_xubio(
        _solicitud_falsa(fecha_presentacion=datetime(2026, 10, 1, 10, 0)),
        hoy=date(2026, 12, 20),
    )
    assert (d2, h2) == (date(2026, 11, 20), date(2026, 12, 20))

    d3, h3 = ventana_prebusqueda_xubio(
        _solicitud_falsa(fecha_presentacion=None),
        hoy=date(2026, 12, 20),
    )
    assert (d3, h3) == (date(2026, 11, 20), date(2026, 12, 20))

    # Pre-búsqueda automática en VincularXubioView.get, resiliencia ante error y respeto de buscar=0
    settings.XUBIO_ENABLED = True
    actor = _actor_falso("facturacion.consultar_todas", "facturacion.registrar_factura_externa")
    solicitud = _solicitud_falsa(
        fecha_presentacion=datetime(2026, 12, 15, 10, 0),
        comprobantes=SimpleNamespace(filter=lambda **kw: SimpleNamespace(first=lambda: None)),
    )
    monkeypatch.setattr("facturacion.views.resolve_actor", lambda req: actor)
    monkeypatch.setattr("facturacion.views_xubio.autorizar_registro", lambda a, n: solicitud)
    monkeypatch.setattr(
        "facturacion.views_xubio.diagnostico",
        lambda sol: {"revision": "rev-auto-1"},
    )
    monkeypatch.setattr(VincularXubioView, "obtener_cliente", lambda self: None)

    llamadas_listado: list[dict[str, Any]] = []

    def _listar_ok(**kwargs):
        llamadas_listado.append(kwargs)
        return [
            ItemListadoXubio(
                transaccion_id=9001004,
                tipo_texto="Factura",
                numero_documento="C-00004-00000123",
                fecha="2026-12-18",
                nombre_cliente="Organización Demo S.A.",
                importe=Decimal("45000.00"),
                moneda="PESOS_ARGENTINOS",
                admitido=True,
                cuit_cliente=CUIT_RECEPTOR,
                coincidencia=COINCIDENCIA_MARCA_SOLICITUD,
                motivo_coincidencia="Marca [COOP-SOL-410]",
            )
        ]

    monkeypatch.setattr("facturacion.views_xubio.listar_comprobantes_xubio", _listar_ok)
    rf = RequestFactory()

    # 1) GET limpio dispara pre-búsqueda automática acotada y muestra «Marca de solicitud»
    resp_auto = VincularXubioView.as_view()(
        rf.get("/facturacion/410/comprobantes/xubio/"), numero=410
    )
    assert resp_auto.status_code == 200
    assert len(llamadas_listado) == 1
    assert llamadas_listado[0]["fecha_desde"] is not None
    assert llamadas_listado[0]["fecha_hasta"] is not None
    html_auto = resp_auto.content.decode()
    assert "Marca de solicitud" in html_auto
    assert "C-00004-00000123" in html_auto

    # 2) GET con buscar=0 omite la pre-búsqueda automática (cero llamadas)
    resp_cero = VincularXubioView.as_view()(
        rf.get("/facturacion/410/comprobantes/xubio/?buscar=0"), numero=410
    )
    assert resp_cero.status_code == 200
    assert len(llamadas_listado) == 1
    assert "Buscar comprobantes en Xubio" in resp_cero.content.decode()

    # 3) Error en pre-búsqueda inicial NO devuelve 500: muestra aviso + reintentar + atajo manual
    def _listar_fallo(**kwargs):
        raise XubioNoDisponibleError("Xubio tardó demasiado en responder.")

    monkeypatch.setattr("facturacion.views_xubio.listar_comprobantes_xubio", _listar_fallo)
    resp_err = VincularXubioView.as_view()(
        rf.get("/facturacion/410/comprobantes/xubio/"), numero=410
    )
    assert resp_err.status_code == 200
    html_err = resp_err.content.decode()
    assert "No pudimos consultar Xubio en este momento" in html_err
    assert "Xubio tardó demasiado en responder." in html_err
    assert "Reintentar búsqueda" in html_err
    assert "Registrar manualmente" in html_err
    assert 'id="id_q"' in html_err


# --- Renders sintéticos de plantillas (comprobantes.html y vincular_xubio.html) ---


def _comprobante_falso(*, con_pdf: bool, vinculo: Any = None) -> SimpleNamespace:
    doc = (
        SimpleNamespace(pk=55, nombre_original="xubio-C-00004-00000123.pdf", version=1)
        if con_pdf
        else None
    )
    return SimpleNamespace(
        pk=10,
        tipo="FACTURA",
        identificacion="Factura C 00004-00000123",
        get_tipo_display="Factura",
        cuit_emisor=CUIT_EMISOR,
        fecha_emision=date(2026, 12, 18),
        origen_mostrado="Xubio",
        factura_origen_id=None,
        importe=Decimal("45000.00"),
        estado_revision="PENDIENTE" if con_pdf else None,
        respaldo_vinculado=doc,
        vinculo_xubio_vigente=vinculo,
        ultimo_envio=None,
        actor_id=42,
        fecha_registro=datetime(2026, 12, 18, 12, 0, 0),
        form_envio=SimpleNamespace(
            destinatario=SimpleNamespace(as_field_group="<input name='destinatario'>"),
            fecha_envio=SimpleNamespace(as_field_group="<input name='fecha_envio'>"),
        ),
    )


def test_render_comprobantes_opt_in_deshabilitado_vs_habilitado():
    vinculo_pendiente = SimpleNamespace(estado_pdf="PENDIENTE_REINTENTO", cae="")
    comp = _comprobante_falso(con_pdf=False, vinculo=vinculo_pendiente)
    base_ctx = {
        "solicitud": _solicitud_falsa(),
        "comprobantes": [comp],
        "factura_vigente": comp,
        "diagnostico": {"terminal": False, "revision": "rev-abc-123"},
        "puede_registrar_comprobante": True,
        "puede_incorporar_documentos": True,
        "puede_descargar": True,
        "puede_ver_revision": True,
        "puede_revisar_documentos": True,
        "puede_actualizar_respaldo": True,
        "es_titular": False,
        "actores_visibles": {"42": "Operador Demo"},
        "request": RequestFactory().get("/facturacion/410/"),
    }

    # Con XUBIO_ENABLED=False: no muestra enlaces ni botón de reintento Xubio
    html_off = render_to_string(
        "facturacion/comprobantes.html",
        {**base_ctx, "xubio_enabled": False},
    )
    assert "Vincular desde Xubio" not in html_off
    assert "Reintentar descarga de PDF desde Xubio" not in html_off

    # Con XUBIO_ENABLED=True: muestra enlace primario Xubio, manual secundario, badges y reintento
    html_on = render_to_string(
        "facturacion/comprobantes.html",
        {**base_ctx, "xubio_enabled": True},
    )
    assert "Vincular desde Xubio" in html_on
    assert 'class="btn btn-primary btn-row" href="/facturacion/410/comprobantes/xubio/"' in html_on
    assert (
        'class="btn btn-secondary btn-row" href="/facturacion/410/comprobantes/nuevo/"' in html_on
    )
    assert "/facturacion/410/comprobantes/xubio/" in html_on
    assert "Reintentar descarga de PDF desde Xubio" in html_on
    assert "/facturacion/410/comprobantes/10/xubio/pdf/" in html_on
    assert 'name="revision" value="rev-abc-123"' in html_on
    assert "PDF pendiente de reintento" in html_on
    assert "Sin CAE (ensayo)" in html_on

    # Con PDF ya vinculado o trámite terminal: oculta el botón de reintento
    comp_con_pdf = _comprobante_falso(
        con_pdf=True,
        vinculo=SimpleNamespace(estado_pdf="DESCARGADO", cae="765"),
    )
    html_con_pdf = render_to_string(
        "facturacion/comprobantes.html",
        {**base_ctx, "comprobantes": [comp_con_pdf], "xubio_enabled": True},
    )
    assert "Reintentar descarga de PDF desde Xubio" not in html_con_pdf
    assert "Sin CAE (ensayo)" not in html_con_pdf

    html_terminal = render_to_string(
        "facturacion/comprobantes.html",
        {
            **base_ctx,
            "diagnostico": {"terminal": True, "revision": "rev-abc-123"},
            "xubio_enabled": True,
        },
    )
    assert "Vincular desde Xubio" not in html_terminal
    assert "Reintentar descarga de PDF desde Xubio" not in html_terminal


def test_render_vincular_xubio_pasos_estados_accesibilidad_y_sin_js():
    actor = _actor_falso("facturacion.consultar_todas", "facturacion.registrar_factura_externa")
    solicitud = _solicitud_falsa()
    valores_base = {
        "confirmar_diferencia_importe": False,
        "motivo_diferencia": "",
        "confirmar_enlace_manual": False,
        "recuperar_pdf": True,
        "guardar_sin_pdf_si_falla": False,
        "aceptar_respaldo": False,
    }
    ctx_comun = {
        "actor": actor,
        "solicitud": solicitud,
        "factura_vigente": None,
        "puede_incorporar_documentos": True,
        "puede_aceptar": True,
        "revision_solicitud": "rev-1",
        "transaccion_id_valor": "9001001",
        "q": "",
        "fecha_desde": "2026-12-01",
        "fecha_hasta": "2026-12-20",
        "listado_xubio": [
            ItemListadoXubio(
                transaccion_id=9001001,
                tipo_texto="Factura",
                numero_documento="C-00004-00000123",
                fecha="2026-12-18",
                nombre_cliente="Organización Demo S.A.",
                importe=Decimal("45000.00"),
                moneda="PESOS_ARGENTINOS",
                admitido=True,
                cuit_cliente=CUIT_RECEPTOR,
                descripcion="[COOP-SOL-410] Lote demo",
                coincidencia=COINCIDENCIA_MARCA_SOLICITUD,
                motivo_coincidencia="Marca [COOP-SOL-410]",
            ),
            ItemListadoXubio(
                transaccion_id=9001004,
                tipo_texto="Factura",
                numero_documento="B-00001-00000007",
                fecha="2026-12-18",
                nombre_cliente="Organización Demo S.A.",
                importe=Decimal("45000.00"),
                moneda="PESOS_ARGENTINOS",
                admitido=True,
                cuit_cliente=CUIT_RECEPTOR,
                coincidencia=COINCIDENCIA_EXACTA,
                motivo_coincidencia="Coincide CUIT e importe",
            ),
            ItemListadoXubio(
                transaccion_id=9001003,
                tipo_texto="Factura",
                numero_documento="B-00001-00000006",
                fecha="2026-12-18",
                nombre_cliente="Organización Demo S.A.",
                importe=Decimal("30000.00"),
                moneda="PESOS_ARGENTINOS",
                admitido=True,
                cuit_cliente=CUIT_RECEPTOR,
                coincidencia=COINCIDENCIA_PROBABLE,
                motivo_coincidencia="Coincide CUIT",
            ),
            ItemListadoXubio(
                transaccion_id=9001002,
                tipo_texto="Recibo (no admitido)",
                numero_documento="X-00004-00000001",
                fecha="2026-12-18",
                nombre_cliente="Demo",
                importe=Decimal("1000.00"),
                moneda="PESOS_ARGENTINOS",
                admitido=False,
            ),
        ],
        "busqueda_ejecutada": True,
        "prebusqueda_automatica": True,
        "tiene_coincidencias_solicitud": True,
        "error_prebusqueda_xubio": "",
        "url_volver_listado": "/facturacion/410/comprobantes/xubio/",
        "url_reintentar_busqueda": "/facturacion/410/comprobantes/xubio/",
        "abrir_busqueda_tecnica": False,
        "errores_generales": [],
        "errores_campos": {},
        "error_pdf_reintentable": False,
        "valores_confirmacion": valores_base,
    }

    # Paso 1 humano sin Paso 2: botón primario humano + coincidencias + ID avanzado colapsado
    html_paso1 = render_to_string(
        "facturacion/vincular_xubio.html",
        {**ctx_comun, "diagnostico_candidato": None, "transaccion_id_valor": ""},
    )
    assert "Paso 1 de 2" in html_paso1
    assert 'id="id_q"' in html_paso1
    assert "Buscar comprobantes en Xubio" in html_paso1
    assert "Marca de solicitud" in html_paso1
    assert "Coincidencia exacta" in html_paso1
    assert "Coincidencia probable" in html_paso1
    assert "Revisar y vincular" in html_paso1
    assert "?transaccion_id=9001001" in html_paso1
    assert "Búsqueda avanzada por ID de transacción en Xubio" in html_paso1
    assert '<details class="ui-details fac-xubio-busqueda">' in html_paso1
    assert '<details class="ui-details fac-xubio-busqueda" open>' not in html_paso1

    # Estado vacío orientador cuando no hay coincidencias
    html_vacio = render_to_string(
        "facturacion/vincular_xubio.html",
        {
            **ctx_comun,
            "diagnostico_candidato": None,
            "listado_xubio": [],
            "tiene_coincidencias_solicitud": False,
        },
    )
    assert (
        "Todavía no encontramos una factura en Xubio para este CUIT en este período." in html_vacio
    )
    assert "Ampliar fechas" in html_vacio
    assert "Ir a Xubio y lotes" in html_vacio
    assert "Registrar manualmente" in html_vacio

    # Cuando falla transaccion_id -> bloque avanzado se abre automáticamente
    html_err_tx = render_to_string(
        "facturacion/vincular_xubio.html",
        {
            **ctx_comun,
            "diagnostico_candidato": None,
            "transaccion_id_valor": "abc",
            "abrir_busqueda_tecnica": True,
            "errores_campos": {"transaccion_id": ["Indicá un ID entero positivo."]},
        },
    )
    assert '<details class="ui-details fac-xubio-busqueda" open>' in html_err_tx

    # Paso 2 exclusivo: oculta buscador de Paso 1 y ofrece volver a elegir otro comprobante
    diag_ok = evaluar_candidato_xubio(
        solicitud=solicitud,
        candidato=_candidato_valido(cae=None, cae_vencimiento=None, punto_venta_electronico=False),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
        permitir_sin_cae=True,
    )
    html_ok = render_to_string(
        "facturacion/vincular_xubio.html",
        {**ctx_comun, "diagnostico_candidato": diag_ok},
    )
    assert "Paso 2 de 2" in html_ok
    assert "Elegir otro comprobante" in html_ok
    assert 'id="id_q"' not in html_ok
    assert "CUIT / CUIL" in html_ok
    assert "30-70000001-6" in html_ok
    assert "$ 45.000,00" in html_ok
    assert "font-tabular" in html_ok
    assert "Confirmar vinculación" in html_ok
    assert "Cancelar" in html_ok
    assert 'id="id_aceptar_respaldo"' in html_ok
    assert "Sin CAE (ensayo)" in html_ok
    assert "externalId" not in html_ok
    assert "EXTERNO_XUBIO" not in html_ok
    assert "SPEC-018" not in html_ok
    # Conformidad nunca viene premarcada ni manipulada por JS
    assert "onclick=" not in html_ok
    assert "aceptar_respaldo" in html_ok
    idx_aceptar = html_ok.index('id="id_aceptar_respaldo"')
    assert "checked" not in html_ok[idx_aceptar : idx_aceptar + 160]

    # Sin permiso puede_aceptar: oculta checkbox de conformidad
    html_sin_rev = render_to_string(
        "facturacion/vincular_xubio.html",
        {**ctx_comun, "puede_aceptar": False, "diagnostico_candidato": diag_ok},
    )
    assert 'id="id_aceptar_respaldo"' not in html_sin_rev

    # Bloqueo duro (receptor distinto): muestra bloqueo y NO renderiza Confirmar vinculación
    diag_bloqueado = evaluar_candidato_xubio(
        solicitud=solicitud,
        candidato=_candidato_valido(cuit_receptor_xubio=CUIT_OTRO),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    html_bloq = render_to_string(
        "facturacion/vincular_xubio.html",
        {**ctx_comun, "diagnostico_candidato": diag_bloqueado},
    )
    assert 'role="alert"' in html_bloq
    assert "No se puede vincular este comprobante" in html_bloq
    assert "Confirmar vinculación" not in html_bloq

    # Advertencia por diferencia de importe con error de campo y aria-invalid
    diag_diff = evaluar_candidato_xubio(
        solicitud=solicitud,
        candidato=_candidato_valido(importe=Decimal("42500.00")),
        revision_solicitud="rev-1",
        cuit_emisor_esperado=CUIT_EMISOR,
        empresa_xubio_id=EMPRESA_ID,
    )
    html_diff = render_to_string(
        "facturacion/vincular_xubio.html",
        {
            **ctx_comun,
            "diagnostico_candidato": diag_diff,
            "errores_campos": {
                "confirmar_diferencia_importe": ["Confirmá explícitamente la diferencia."],
                "motivo_diferencia": ["Indicá un motivo."],
            },
            "valores_confirmacion": {**valores_base, "motivo_diferencia": "Borrador conservado"},
        },
    )
    assert "-$ 2.500,00" in html_diff
    assert 'id="id_motivo_diferencia"' in html_diff
    assert 'aria-invalid="true"' in html_diff
    assert "Borrador conservado" in html_diff
    assert "data-auto-focus-error" in html_diff

    # Error PDF reintentable muestra recuperación con guardar_sin_pdf_si_falla
    html_pdf_err = render_to_string(
        "facturacion/vincular_xubio.html",
        {
            **ctx_comun,
            "diagnostico_candidato": None,
            "errores_generales": ["No se pudo descargar el PDF."],
            "error_pdf_reintentable": True,
        },
    )
    assert "Falló la descarga del PDF desde Xubio" in html_pdf_err
    assert 'name="guardar_sin_pdf_si_falla"' in html_pdf_err
