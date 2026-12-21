"""Pruebas de integración PostgreSQL para vinculación Xubio y PDF privado (#253).

Cubren los 4 ejemplos del contrato `docs/contracts/vinculacion-factura-xubio.md`,
conformidad conjunta vs PENDIENTE en SPEC-007, concurrencia 409, idempotencia de
Operación C, corrección con preservación de vínculo, SQL triggers y opt-in.
"""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from threading import Barrier
from typing import Any

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client
from django.urls import reverse

from documentos.models import Documento
from documentos.revision import estado_revision_vigente
from facturacion.comprobantes import corregir_comprobante, registrar_comprobante
from facturacion.integraciones.xubio import (
    PdfDescargadoXubio,
    XubioConfig,
    XubioDeshabilitadoError,
    XubioNoDisponibleError,
    XubioPdfError,
)
from facturacion.models import (
    ActualizacionRespaldo,
    CobroExterno,
    ComprobanteExterno,
    VinculoComprobanteXubio,
)
from facturacion.seguimiento import diagnostico, respaldo_actual
from facturacion.vinculacion_xubio import (
    ESTADO_LOCAL_COINCIDE_MANUAL,
    ESTADO_LOCAL_COLISION_OTRA,
    ESTADO_LOCAL_NUEVO,
    ConflictoVinculacionXubioError,
    ValidacionVinculacionXubioError,
    confirmar_vinculacion_xubio,
    consultar_candidato_xubio,
    reintentar_pdf_xubio,
)
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from tests.facturacion.test_cierre import cobro, operador, resolver

pytestmark = pytest.mark.django_db(transaction=True)

CUIT_EMISOR = "30700000997"
CUIT_RECEPTOR = "30712345671"
CUIT_RECEPTOR_GUIONES = "30-71234567-1"
CUIT_OTRO = "30700000016"
EMPRESA_ID = "EMP_DEMO_01"
PDF_BYTES = b"%PDF-1.7\nFactura sintetica Xubio\n%%EOF"


def _pdf_descargado(contenido: bytes = PDF_BYTES) -> PdfDescargadoXubio:
    return PdfDescargadoXubio(
        contenido=contenido,
        sha256=hashlib.sha256(contenido).hexdigest(),
        tamano_bytes=len(contenido),
        content_type="application/pdf",
    )


def _config_xubio(settings, *, permitir_sin_cae: bool = False) -> XubioConfig:
    settings.XUBIO_ENABLED = True
    settings.XUBIO_EMPRESA_ID = EMPRESA_ID
    settings.XUBIO_CUIT_EMISOR = CUIT_EMISOR
    settings.XUBIO_CLIENT_ID = "cid-sintetico"
    settings.XUBIO_CLIENT_SECRET = "csec-sintetico"
    settings.XUBIO_PERMITIR_SIN_CAE = permitir_sin_cae
    return XubioConfig(
        enabled=True,
        api_base_url="https://xubio.com/API/1.1",
        allowed_hosts=("xubio.com", "main.xubio.com"),
        client_id="cid-sintetico",
        client_secret="csec-sintetico",
        empresa_id=EMPRESA_ID,
        cuit_emisor=CUIT_EMISOR,
        timeout_seconds=20,
        permitir_sin_cae=permitir_sin_cae,
    )


def _payload_venta(
    *,
    transaccion_id: int = 9001001,
    tipo: int = 1,
    numero_doc: str = "C-00004-00000123",
    fecha: str = "2026-12-18",
    importe: Decimal = Decimal("45000.00"),
    moneda: Any = None,
    cuit_cliente: str | None = CUIT_RECEPTOR_GUIONES,
    cae: str | None = "76500000000123",
    cae_vto: str | None = "2026-12-28",
    fact_electronica: int = 1,
) -> dict[str, Any]:
    cliente: dict[str, Any] = {
        "ID": 500,
        "nombre": "Receptor ficticio",
        "categoriaFiscal": {"ID": 1, "nombre": "Responsable Inscripto", "codigo": "RI"},
    }
    if cuit_cliente is not None:
        cliente["CUIT"] = cuit_cliente
        cliente["identificacionTributaria"] = {"codigo": "80", "nombre": "CUIT"}
    else:
        cliente["identificacionTributaria"] = {"codigo": "99", "nombre": "Sin identificar"}

    return {
        "transaccionid": transaccion_id,
        "tipo": tipo,
        "numeroDocumento": numero_doc,
        "fecha": fecha,
        "importetotal": importe,
        "moneda": moneda
        if moneda is not None
        else {"ID": -2, "nombre": "Pesos Argentinos", "codigo": "PESOS_ARGENTINOS"},
        "puntoVenta": {
            "ID": 14,
            "nombre": "PV 00004",
            "factElectronicaConXB": fact_electronica,
        },
        "cliente": cliente,
        "CAE": cae,
        "fechaVtoCae": cae_vto,
        "externalId": f"EXT-{transaccion_id}",
    }


class ClienteXubioIntegracionFalso:
    """Doble de cliente Xubio que además verifica cero HTTP dentro de transacciones SQL."""

    def __init__(
        self,
        config: XubioConfig,
        *,
        comprobantes: dict[int, dict[str, Any]] | None = None,
        clientes: dict[int, dict[str, Any]] | None = None,
        pdf_resultado: PdfDescargadoXubio | Exception | None = None,
        listado: list[dict[str, Any]] | None = None,
    ) -> None:
        self.config = config
        self.comprobantes = dict(comprobantes or {})
        self.clientes = dict(clientes or {})
        self.pdf_resultado = pdf_resultado if pdf_resultado is not None else _pdf_descargado()
        self.listado = list(listado or [])
        self.llamadas: list[tuple[str, Any]] = []

    def _afirmar_fuera_de_transaccion(self, metodo: str) -> None:
        assert not connection.in_atomic_block, (
            f"Llamada HTTP a Xubio ({metodo}) prohibida dentro de transacción SQL abierta."
        )

    def listar_comprobantes_venta(self, fecha_desde=None, fecha_hasta=None):
        self._afirmar_fuera_de_transaccion("listar_comprobantes_venta")
        self.llamadas.append(("listar_comprobantes_venta", (fecha_desde, fecha_hasta)))
        return list(self.listado)

    def listar_puntos_venta(self):
        self._afirmar_fuera_de_transaccion("listar_puntos_venta")
        self.llamadas.append(("listar_puntos_venta", None))
        return [
            {
                "puntoVentaId": 14,
                "nombre": "PV 00004",
                "puntoVenta": "00004",
                "factElectronicaConXB": 1,
            }
        ]

    def obtener_comprobante_venta(self, transaccion_id: int):
        self._afirmar_fuera_de_transaccion("obtener_comprobante_venta")
        self.llamadas.append(("obtener_comprobante_venta", transaccion_id))
        return dict(self.comprobantes[transaccion_id])

    def obtener_cliente(self, cliente_id: int):
        self._afirmar_fuera_de_transaccion("obtener_cliente")
        self.llamadas.append(("obtener_cliente", cliente_id))
        return dict(self.clientes[cliente_id])

    def descargar_pdf_comprobante(self, transaccion_id: int, tipo_impresion: int = 1):
        self._afirmar_fuera_de_transaccion("descargar_pdf_comprobante")
        self.llamadas.append(("descargar_pdf_comprobante", transaccion_id))
        if isinstance(self.pdf_resultado, Exception):
            raise self.pdf_resultado
        return self.pdf_resultado


def _crear_solicitud(escenario, datos, *, importe: str = "45000.00"):
    return presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos={**datos, "importe_factura": importe},
        token_presentacion=emitir_token(escenario.actores["a"]),
    )


# --- Ejemplo 1: Coincidencia válida + PDF privado + conformidad conjunta vs PENDIENTE ---


def test_ejemplo_1_coincidencia_valida_pdf_pendiente_vs_conformidad_y_cierre(
    escenario, datos, settings
):
    cfg = _config_xubio(settings)
    sol_pend = _crear_solicitud(escenario, datos, importe="45000.00")
    cliente = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={9001001: _payload_venta(transaccion_id=9001001, importe=Decimal("45000.00"))},
    )

    diag = consultar_candidato_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol_pend.pk,
        transaccion_id=9001001,
        cliente=cliente,
    )
    assert diag.estado_local == ESTADO_LOCAL_NUEVO
    assert diag.puede_confirmar is True
    assert ComprobanteExterno.todos.count() == 0
    assert VinculoComprobanteXubio.objects.count() == 0

    res = confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol_pend.pk,
        transaccion_id=9001001,
        revision_esperada=diag.revision_solicitud,
        recuperar_pdf=True,
        aceptar_respaldo=False,
        cliente=cliente,
    )
    assert res.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO
    assert res.documento is not None
    assert res.comprobante.procedencia == "EXTERNO_XUBIO"
    assert res.vinculo.empresa_xubio_id == EMPRESA_ID
    assert res.vinculo.transaccion_id == 9001001
    assert res.vinculo.cae == "76500000000123"
    assert estado_revision_vigente(res.documento) == "PENDIENTE"
    assert CobroExterno.todos.filter(solicitud=sol_pend).count() == 0
    sol_pend.refresh_from_db()
    assert sol_pend.estado == "PRESENTADA"
    # PDF PENDIENTE impide el cierre según SPEC-007
    assert diagnostico(sol_pend)["faltas_documentales"]
    cobro(escenario, sol_pend, importe="45000.00", operacion="COB-EJ1-A")
    with pytest.raises(ValidationError):
        resolver(escenario, sol_pend)

    # Segunda solicitud: conformidad conjunta autorizada deja PDF ACEPTADO y permite cierre SPEC-007
    sol_ok = _crear_solicitud(escenario, datos, importe="45000.00")
    cliente_2 = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={
            9001011: _payload_venta(
                transaccion_id=9001011,
                numero_doc="C-00004-00000124",
                importe=Decimal("45000.00"),
            )
        },
    )
    op = operador(escenario)
    res_ok = confirmar_vinculacion_xubio(
        actor=op,
        numero_publico=sol_ok.pk,
        transaccion_id=9001011,
        revision_esperada=diagnostico(sol_ok)["revision"],
        recuperar_pdf=True,
        aceptar_respaldo=True,
        cliente=cliente_2,
    )
    assert estado_revision_vigente(res_ok.documento) == "ACEPTADO"
    assert not diagnostico(sol_ok)["faltas_documentales"]
    cobro(escenario, sol_ok, importe="45000.00", operacion="COB-EJ1-B")
    resolver(escenario, sol_ok)
    sol_ok.refresh_from_db()
    assert sol_ok.estado == "CERRADA"


# --- Ejemplo 2A y 2B: Bloqueos duros (receptor, moneda, tipo, CAE) y diferencia de importe ---


@pytest.mark.parametrize(
    ("overrides", "codigo"),
    [
        ({"cuit_cliente": CUIT_OTRO}, "DISCREPANCIA_RECEPTOR"),
        ({"cuit_cliente": None}, "DISCREPANCIA_RECEPTOR"),
        ({"moneda": {"ID": -3, "codigo": "DOLARES"}}, "MONEDA_NO_ADMITIDA"),
        ({"tipo": 4, "numero_doc": "X-00004-00000125"}, "TIPO_NO_ADMITIDO"),
        ({"cae": None, "cae_vto": None}, "CAE_OBLIGATORIO"),
    ],
)
def test_ejemplo_2a_bloqueos_duros_sin_escrituras_ni_descarga_pdf(
    escenario, datos, settings, overrides, codigo
):
    cfg = _config_xubio(settings, permitir_sin_cae=False)
    sol = _crear_solicitud(escenario, datos, importe="45000.00")
    cliente = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={9001002: _payload_venta(transaccion_id=9001002, **overrides)},
        clientes={
            500: {
                "cliente_id": 500,
                "nombre": "Consumidor Final",
                "identificacionTributaria": {"codigo": "99", "nombre": "Sin identificar"},
            }
        },
    )

    with pytest.raises(ValidacionVinculacionXubioError) as exc_info:
        confirmar_vinculacion_xubio(
            actor=escenario.actores["o"],
            numero_publico=sol.pk,
            transaccion_id=9001002,
            revision_esperada=diagnostico(sol)["revision"],
            recuperar_pdf=True,
            cliente=cliente,
        )
    assert exc_info.value.codigo == codigo
    assert not any(m == "descargar_pdf_comprobante" for m, _ in cliente.llamadas)
    assert ComprobanteExterno.todos.count() == 0
    assert VinculoComprobanteXubio.objects.count() == 0
    assert Documento.objects.count() == 0


def test_ejemplo_2b_diferencia_importe_requiere_confirmacion_y_motivo(escenario, datos, settings):
    cfg = _config_xubio(settings)
    sol = _crear_solicitud(escenario, datos, importe="45000.00")
    cliente = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={
            9001003: _payload_venta(
                transaccion_id=9001003,
                numero_doc="C-00004-00000126",
                importe=Decimal("42500.00"),
            )
        },
    )
    rev = diagnostico(sol)["revision"]

    with pytest.raises(ValidacionVinculacionXubioError) as exc_info:
        confirmar_vinculacion_xubio(
            actor=escenario.actores["o"],
            numero_publico=sol.pk,
            transaccion_id=9001003,
            revision_esperada=rev,
            confirmar_diferencia_importe=False,
            motivo_diferencia="",
            recuperar_pdf=False,
            cliente=cliente,
        )
    assert exc_info.value.codigo == "DIFERENCIA_IMPORTE_SIN_CONFIRMAR"
    assert ComprobanteExterno.todos.count() == 0

    res = confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        transaccion_id=9001003,
        revision_esperada=rev,
        confirmar_diferencia_importe=True,
        motivo_diferencia="Bonificación institucional aplicada al facturar.",
        recuperar_pdf=False,
        cliente=cliente,
    )
    assert res.comprobante.importe == Decimal("42500.00")
    assert res.estado_pdf == VinculoComprobanteXubio.EstadoPdf.OMITIDO
    assert "Bonificación institucional" in res.comprobante.motivo_correccion
    assert "Bonificación institucional" in res.vinculo.motivo_diferencia
    assert diagnostico(sol)["neto"] == Decimal("42500.00")


# --- Ejemplo 3A: Enlace manual + primer PDF trazable (sin ActualizacionRespaldo anterior=NULL) ---


def test_ejemplo_3a_enlace_manual_sin_pdf_incorpora_primer_pdf_por_sucesor(
    escenario, datos, settings
):
    cfg = _config_xubio(settings)
    sol = _crear_solicitud(escenario, datos, importe="45000.00")
    manual = registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": "4",
            "numero": "124",
            "fecha_emision": "2026-12-18",
            "importe": "45000.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=None,
    )
    cliente = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={
            9001004: _payload_venta(
                transaccion_id=9001004,
                numero_doc="C-00004-00000124",
                importe=Decimal("45000.00"),
            )
        },
    )

    diag = consultar_candidato_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        transaccion_id=9001004,
        cliente=cliente,
    )
    assert diag.estado_local == ESTADO_LOCAL_COINCIDE_MANUAL
    assert diag.requiere_confirmacion_enlace_manual is True

    with pytest.raises(ValidacionVinculacionXubioError) as exc_sin:
        confirmar_vinculacion_xubio(
            actor=escenario.actores["o"],
            numero_publico=sol.pk,
            transaccion_id=9001004,
            revision_esperada=diag.revision_solicitud,
            confirmar_enlace_manual=False,
            recuperar_pdf=True,
            cliente=cliente,
        )
    assert exc_sin.value.codigo == "ENLACE_MANUAL_SIN_CONFIRMAR"

    res = confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        transaccion_id=9001004,
        revision_esperada=diag.revision_solicitud,
        confirmar_enlace_manual=True,
        recuperar_pdf=True,
        cliente=cliente,
    )
    assert res.enlazado_a_manual is True
    assert res.comprobante.reemplaza_id == manual.pk
    assert res.comprobante.documento_id == res.documento.pk
    assert res.vinculo.comprobante_id == res.comprobante.pk
    assert res.vinculo.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO
    manual.refresh_from_db()
    assert manual.sustituido is True
    assert sol.comprobantes.count() == 1
    assert ActualizacionRespaldo.objects.count() == 0


def test_ejemplo_3a_enlace_manual_con_pdf_existente_no_duplica_factura_ni_archivo(
    escenario, datos, settings
):
    cfg = _config_xubio(settings)
    sol = _crear_solicitud(escenario, datos, importe="45000.00")
    manual = registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": "4",
            "numero": "130",
            "fecha_emision": "2026-12-18",
            "importe": "45000.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=SimpleUploadedFile("manual.pdf", PDF_BYTES, "application/pdf"),
    )
    docs_antes = Documento.objects.count()
    cliente = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={
            9001030: _payload_venta(
                transaccion_id=9001030,
                numero_doc="C-00004-00000130",
                importe=Decimal("45000.00"),
            )
        },
    )
    res = confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        transaccion_id=9001030,
        revision_esperada=diagnostico(sol)["revision"],
        confirmar_enlace_manual=True,
        recuperar_pdf=True,
        cliente=cliente,
    )
    assert res.comprobante.pk == manual.pk
    assert res.vinculo.comprobante_id == manual.pk
    assert Documento.objects.count() == docs_antes
    assert ComprobanteExterno.todos.filter(solicitud=sol).count() == 1
    assert not any(m == "descargar_pdf_comprobante" for m, _ in cliente.llamadas)


# --- Ejemplo 3B: Colisión en otra solicitud (409) y huella obsoleta (409) ---


def test_ejemplo_3b_colision_en_otra_solicitud_y_huella_obsoleta(escenario, datos, settings):
    cfg = _config_xubio(settings)
    sol_1 = _crear_solicitud(escenario, datos, importe="45000.00")
    sol_2 = _crear_solicitud(escenario, datos, importe="45000.00")
    cliente = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={9001001: _payload_venta(transaccion_id=9001001, importe=Decimal("45000.00"))},
    )

    rev_1 = diagnostico(sol_1)["revision"]
    confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol_1.pk,
        transaccion_id=9001001,
        revision_esperada=rev_1,
        recuperar_pdf=True,
        cliente=cliente,
    )
    docs_antes = Documento.objects.count()
    cliente.llamadas.clear()

    # Huella obsoleta en sol_1 -> 409 sin llamadas HTTP
    with pytest.raises(ConflictoVinculacionXubioError) as exc_rev:
        confirmar_vinculacion_xubio(
            actor=escenario.actores["o"],
            numero_publico=sol_1.pk,
            transaccion_id=9001001,
            revision_esperada=rev_1,
            recuperar_pdf=True,
            cliente=cliente,
        )
    assert exc_rev.value.codigo == "REVISION_OBSOLETA"
    assert cliente.llamadas == []

    # Colisión en sol_2: Operación A detecta colisión y Operación B da 409 sin descargar PDF
    diag_2 = consultar_candidato_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol_2.pk,
        transaccion_id=9001001,
        cliente=cliente,
    )
    assert diag_2.estado_local == ESTADO_LOCAL_COLISION_OTRA
    assert diag_2.puede_confirmar is False

    cliente.llamadas.clear()
    with pytest.raises(ConflictoVinculacionXubioError) as exc_col:
        confirmar_vinculacion_xubio(
            actor=escenario.actores["o"],
            numero_publico=sol_2.pk,
            transaccion_id=9001001,
            revision_esperada=diag_2.revision_solicitud,
            recuperar_pdf=True,
            cliente=cliente,
        )
    assert exc_col.value.codigo == "COMPROBANTE_YA_VINCULADO"
    assert not any(m == "descargar_pdf_comprobante" for m, _ in cliente.llamadas)
    assert Documento.objects.count() == docs_antes
    assert sol_2.comprobantes.count() == 0


# --- Ejemplo 4: Fallo PDF -> PENDIENTE_REINTENTO -> Operación C idempotente sin reemitir ---


def test_ejemplo_4_fallo_pdf_pendiente_reintento_y_operacion_c_idempotente(
    escenario, datos, settings
):
    cfg = _config_xubio(settings)
    sol = _crear_solicitud(escenario, datos, importe="45000.00")
    cliente_fallo = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={
            9001005: _payload_venta(
                transaccion_id=9001005,
                numero_doc="C-00004-00000125",
                importe=Decimal("45000.00"),
            )
        },
        pdf_resultado=XubioNoDisponibleError("Timeout 504 al descargar PDF."),
    )
    rev_0 = diagnostico(sol)["revision"]

    # Con guardar_sin_pdf_si_falla=False: falla limpio sin persistir nada
    with pytest.raises(XubioNoDisponibleError):
        confirmar_vinculacion_xubio(
            actor=escenario.actores["o"],
            numero_publico=sol.pk,
            transaccion_id=9001005,
            revision_esperada=rev_0,
            recuperar_pdf=True,
            guardar_sin_pdf_si_falla=False,
            cliente=cliente_fallo,
        )
    assert ComprobanteExterno.todos.count() == 0
    assert VinculoComprobanteXubio.objects.count() == 0
    assert Documento.objects.count() == 0

    # Con guardar_sin_pdf_si_falla=True: persiste PENDIENTE_REINTENTO sin Documento vacío ni urlPdf
    res_pend = confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        transaccion_id=9001005,
        revision_esperada=rev_0,
        recuperar_pdf=True,
        guardar_sin_pdf_si_falla=True,
        cliente=cliente_fallo,
    )
    assert res_pend.comprobante.documento_id is None
    assert res_pend.documento is None
    assert res_pend.estado_pdf == VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO
    assert Documento.objects.count() == 0
    assert not diagnostico(sol)["faltas_documentales"]
    rev_1 = diagnostico(sol)["revision"]
    assert rev_1 != rev_0

    # Operación C con huella obsoleta -> 409 sin descargar PDF
    cliente_ok = ClienteXubioIntegracionFalso(cfg, pdf_resultado=_pdf_descargado(PDF_BYTES))
    with pytest.raises(ConflictoVinculacionXubioError):
        reintentar_pdf_xubio(
            actor=escenario.actores["o"],
            numero_publico=sol.pk,
            comprobante_id=res_pend.comprobante.pk,
            revision_esperada=rev_0,
            cliente=cliente_ok,
        )
    assert cliente_ok.llamadas == []

    # Operación C falla descarga -> no altera comprobante ni deja archivos
    cliente_err_c = ClienteXubioIntegracionFalso(
        cfg, pdf_resultado=XubioPdfError("Binario corrupto.")
    )
    with pytest.raises(XubioPdfError):
        reintentar_pdf_xubio(
            actor=escenario.actores["o"],
            numero_publico=sol.pk,
            comprobante_id=res_pend.comprobante.pk,
            revision_esperada=rev_1,
            cliente=cliente_err_c,
        )
    assert Documento.objects.count() == 0
    assert diagnostico(sol)["revision"] == rev_1

    # Operación C exitosa: sólo descargar_pdf_comprobante(9001005), sucesor + DESCARGADO
    res_c = reintentar_pdf_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        comprobante_id=res_pend.comprobante.pk,
        revision_esperada=rev_1,
        cliente=cliente_ok,
    )
    assert cliente_ok.llamadas == [("descargar_pdf_comprobante", 9001005)]
    assert res_c.ya_vinculado is False
    assert res_c.codigo == "DESCARGADO"
    assert res_c.comprobante.reemplaza_id == res_pend.comprobante.pk
    assert res_c.documento is not None
    assert estado_revision_vigente(res_c.documento) == "PENDIENTE"
    assert res_c.vinculo.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO
    assert res_c.vinculo.vigente is True
    res_pend.vinculo.refresh_from_db()
    assert res_pend.vinculo.vigente is False
    res_pend.comprobante.refresh_from_db()
    assert res_pend.comprobante.sustituido is True
    rev_2 = diagnostico(sol)["revision"]
    assert rev_2 != rev_1
    assert diagnostico(sol)["faltas_documentales"]

    # Repetición idempotente sobre sucesor e ID previo: cero HTTP y cero duplicados
    cliente_ok.llamadas.clear()
    docs_tras_c = Documento.objects.count()
    rep_1 = reintentar_pdf_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        comprobante_id=res_c.comprobante.pk,
        revision_esperada=rev_2,
        cliente=cliente_ok,
    )
    rep_2 = reintentar_pdf_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        comprobante_id=res_pend.comprobante.pk,
        revision_esperada=rev_1,
        cliente=cliente_ok,
    )
    assert rep_1.ya_vinculado is True and rep_1.codigo == "PDF_YA_VINCULADO"
    assert rep_2.ya_vinculado is True and rep_2.codigo == "PDF_YA_VINCULADO"
    assert rep_1.documento.pk == res_c.documento.pk
    assert rep_2.documento.pk == res_c.documento.pk
    assert cliente_ok.llamadas == []
    assert Documento.objects.count() == docs_tras_c


# --- Preservación del vínculo al corregir comprobante e inmutabilidad SQL/ORM ---


def test_corregir_comprobante_preserva_vinculo_y_sql_protege_inmutabilidad(
    escenario, datos, settings
):
    cfg = _config_xubio(settings, permitir_sin_cae=True)
    sol = _crear_solicitud(escenario, datos, importe="45000.00")
    cliente = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={
            9001050: _payload_venta(
                transaccion_id=9001050,
                numero_doc="C-00004-00000150",
                importe=Decimal("45000.00"),
                cae=None,
                cae_vto=None,
                fact_electronica=0,
            )
        },
    )
    res = confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        transaccion_id=9001050,
        revision_esperada=diagnostico(sol)["revision"],
        recuperar_pdf=False,
        cliente=cliente,
    )
    previo = res.comprobante
    vinc_previo = res.vinculo

    # No permite cambiar procedencia a EXTERNO_OTRO en un comprobante vinculado con Xubio
    with pytest.raises(ValidationError):
        corregir_comprobante(
            actor=escenario.actores["o"],
            numero=sol.pk,
            comprobante_id=previo.pk,
            datos={
                "cuit_emisor": CUIT_EMISOR,
                "letra": "C",
                "punto_venta": "4",
                "numero": "151",
                "fecha_emision": "2026-12-18",
                "importe": "45000.00",
                "procedencia": "EXTERNO_OTRO",
                "origen_aclaracion": "Otro",
                "motivo": "Intento cambio origen",
                "revision": diagnostico(sol)["revision"],
            },
            archivo_pdf=SimpleUploadedFile("otro.pdf", PDF_BYTES, "application/pdf"),
        )

    # Corregir conservando origen Xubio preserva el vínculo en el sucesor
    corregido = corregir_comprobante(
        actor=escenario.actores["o"],
        numero=sol.pk,
        comprobante_id=previo.pk,
        datos={
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": "4",
            "numero": "151",
            "fecha_emision": "2026-12-18",
            "importe": "45000.00",
            "procedencia": "EXTERNO_XUBIO",
            "origen_aclaracion": "",
            "motivo": "Ajuste sintético de numeración",
            "revision": diagnostico(sol)["revision"],
        },
    )
    vinc_previo.refresh_from_db()
    assert vinc_previo.vigente is False
    vinc_nuevo = corregido.vinculo_xubio
    assert vinc_nuevo.vigente is True
    assert vinc_nuevo.empresa_xubio_id == EMPRESA_ID
    assert vinc_nuevo.transaccion_id == 9001050
    assert vinc_nuevo.estado_pdf == VinculoComprobanteXubio.EstadoPdf.OMITIDO

    # Inmutabilidad ORM y triggers SQL
    with pytest.raises(IntegrityError):
        vinc_nuevo.save()
    with pytest.raises(IntegrityError):
        vinc_nuevo.delete()
    with pytest.raises(IntegrityError), transaction.atomic():
        VinculoComprobanteXubio.objects.filter(pk=vinc_nuevo.pk).update(transaccion_id=9999)
    with pytest.raises(IntegrityError), transaction.atomic():
        VinculoComprobanteXubio.objects.filter(pk=vinc_nuevo.pk).update(vigente=False)


# --- Permisos, vistas HTTP y XUBIO_ENABLED=False ---


def test_permisos_y_deshabilitado_en_servicios_y_vistas_http(
    escenario, datos, settings, monkeypatch
):
    sol = _crear_solicitud(escenario, datos, importe="45000.00")

    # Con XUBIO_ENABLED=False: detalle sin botones Xubio, rutas 404 y servicio corta en seco
    settings.XUBIO_ENABLED = False
    cli_op = Client()
    cli_op.force_login(escenario.usuarios["o"])
    resp_det_off = cli_op.get(reverse("facturacion:detalle", args=[sol.pk]))
    assert resp_det_off.status_code == 200
    assert "Vincular desde Xubio" not in resp_det_off.content.decode()
    assert cli_op.get(reverse("facturacion:vincular_xubio", args=[sol.pk])).status_code == 404
    assert (
        cli_op.post(reverse("facturacion:reintentar_pdf_xubio", args=[sol.pk, 999])).status_code
        == 404
    )
    with pytest.raises(XubioDeshabilitadoError):
        consultar_candidato_xubio(
            actor=escenario.actores["o"], numero_publico=sol.pk, transaccion_id=9001001
        )

    # Con XUBIO_ENABLED=True: denegación a solicitante, lector y usuario sólo con facturacion.cerrar
    cfg = _config_xubio(settings)
    cliente_falso = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={
            9001060: _payload_venta(
                transaccion_id=9001060,
                numero_doc="C-00004-00000160",
                importe=Decimal("45000.00"),
            )
        },
        listado=[
            _payload_venta(
                transaccion_id=9001060,
                numero_doc="C-00004-00000160",
                importe=Decimal("45000.00"),
            )
        ],
    )
    monkeypatch.setattr(
        "facturacion.views_xubio.VincularXubioView.obtener_cliente",
        lambda self: cliente_falso,
    )
    monkeypatch.setattr(
        "facturacion.views_xubio.ReintentarPdfXubioView.obtener_cliente",
        lambda self: cliente_falso,
    )

    for usuario_key, codigo_http in (("a", 403), ("b", 404), ("l", 403)):
        c_web = Client()
        c_web.force_login(escenario.usuarios[usuario_key])
        resp_den = c_web.get(reverse("facturacion:vincular_xubio", args=[sol.pk]))
        assert resp_den.status_code == codigo_http
    assert cliente_falso.llamadas == []

    solo_cierre = replace(
        escenario.actores["l"],
        capabilities=frozenset(
            {"facturacion.consultar_todas", "facturacion.cerrar", "facturacion.anular"}
        ),
    )
    with pytest.raises(PermissionDenied):
        consultar_candidato_xubio(
            actor=solo_cierre,
            numero_publico=sol.pk,
            transaccion_id=9001060,
            cliente=cliente_falso,
        )

    sin_incorporar = replace(
        escenario.actores["o"],
        capabilities=escenario.actores["o"].capabilities - {"documentos.incorporar"},
    )
    with pytest.raises(PermissionDenied):
        confirmar_vinculacion_xubio(
            actor=sin_incorporar,
            numero_publico=sol.pk,
            transaccion_id=9001060,
            revision_esperada=diagnostico(sol)["revision"],
            recuperar_pdf=True,
            cliente=cliente_falso,
        )
    assert cliente_falso.llamadas == []

    # Flujo HTTP completo: detalle -> listado -> vista previa -> confirmar sin PDF -> reintentar PDF
    resp_det_on = cli_op.get(reverse("facturacion:detalle", args=[sol.pk]))
    assert "Vincular desde Xubio" in resp_det_on.content.decode()

    url_vinc = reverse("facturacion:vincular_xubio", args=[sol.pk])
    resp_list = cli_op.get(url_vinc, {"buscar": "1", "fecha_desde": "2026-12-01"})
    assert resp_list.status_code == 200
    assert "C-00004-00000160" in resp_list.content.decode()

    resp_prev = cli_op.get(url_vinc, {"transaccion_id": "9001060"})
    assert resp_prev.status_code == 200
    assert "Confirmar vinculación" in resp_prev.content.decode()

    resp_post = cli_op.post(
        url_vinc,
        {
            "transaccion_id": "9001060",
            "revision": diagnostico(sol)["revision"],
        },
    )
    assert resp_post.status_code == 302
    comp_sin_pdf = sol.comprobantes.get()
    assert comp_sin_pdf.documento_id is None
    assert comp_sin_pdf.vinculo_xubio.estado_pdf == VinculoComprobanteXubio.EstadoPdf.OMITIDO

    resp_det_reintento = cli_op.get(reverse("facturacion:detalle", args=[sol.pk]))
    assert "Reintentar descarga de PDF desde Xubio" in resp_det_reintento.content.decode()

    url_pdf = reverse("facturacion:reintentar_pdf_xubio", args=[sol.pk, comp_sin_pdf.pk])
    resp_pdf = cli_op.post(url_pdf, {"revision": diagnostico(sol)["revision"]})
    assert resp_pdf.status_code == 302
    comp_con_pdf = sol.comprobantes.get()
    assert respaldo_actual(comp_con_pdf) is not None
    assert comp_con_pdf.vinculo_xubio.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO


def test_doble_vinculacion_concurrente_crea_un_unico_comprobante_y_vinculo(
    escenario, datos, settings
):
    cfg = _config_xubio(settings)
    sol = _crear_solicitud(escenario, datos, importe="45000.00")
    rev = diagnostico(sol)["revision"]
    barrera = Barrier(2)

    def _correr(_idx: int) -> str:
        cliente = ClienteXubioIntegracionFalso(
            cfg,
            comprobantes={
                9001070: _payload_venta(
                    transaccion_id=9001070,
                    numero_doc="C-00004-00000170",
                    importe=Decimal("45000.00"),
                )
            },
        )
        barrera.wait(timeout=10)
        try:
            confirmar_vinculacion_xubio(
                actor=escenario.actores["o"],
                numero_publico=sol.pk,
                transaccion_id=9001070,
                revision_esperada=rev,
                recuperar_pdf=True,
                cliente=cliente,
            )
            return "ok"
        except ConflictoVinculacionXubioError:
            return "conflicto"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        resultados = sorted(pool.map(_correr, (1, 2)))

    assert resultados == ["conflicto", "ok"]
    assert ComprobanteExterno.todos.filter(solicitud=sol).count() == 1
    assert (
        VinculoComprobanteXubio.objects.filter(
            comprobante__solicitud=sol, vigente=True
        ).count()
        == 1
    )
    assert Documento.objects.filter(tramite_base=sol.tramite_base).count() == 1


def test_operacion_c_conformidad_conjunta_y_operacion_manual_independiente(
    escenario, datos, settings
):
    cfg = _config_xubio(settings)
    sol = _crear_solicitud(escenario, datos, importe="45000.00")
    cliente = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={
            9001080: _payload_venta(
                transaccion_id=9001080,
                numero_doc="C-00004-00000180",
                importe=Decimal("45000.00"),
            )
        },
    )
    res_sin_pdf = confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        transaccion_id=9001080,
        revision_esperada=diagnostico(sol)["revision"],
        recuperar_pdf=False,
        cliente=cliente,
    )
    # Operador sin documentos.revisar no puede aceptar al reintentar PDF
    with pytest.raises(PermissionDenied):
        reintentar_pdf_xubio(
            actor=escenario.actores["o"],
            numero_publico=sol.pk,
            comprobante_id=res_sin_pdf.comprobante.pk,
            revision_esperada=diagnostico(sol)["revision"],
            aceptar_respaldo=True,
            cliente=cliente,
        )
    # Operador con permiso de revisión sí deja el PDF ACEPTADO y cierra SPEC-007
    res_c = reintentar_pdf_xubio(
        actor=operador(escenario),
        numero_publico=sol.pk,
        comprobante_id=res_sin_pdf.comprobante.pk,
        revision_esperada=diagnostico(sol)["revision"],
        aceptar_respaldo=True,
        cliente=cliente,
    )
    assert estado_revision_vigente(res_c.documento) == "ACEPTADO"
    cobro(escenario, sol, importe="45000.00", operacion="COB-EJ4-C")
    resolver(escenario, sol)
    sol.refresh_from_db()
    assert sol.estado == "CERRADA"

    # Con XUBIO_ENABLED=False, el registro manual sin PDF y cierre siguen 100% operativos
    settings.XUBIO_ENABLED = False
    sol_manual = _crear_solicitud(escenario, datos, importe="45000.00")
    registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=sol_manual.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": "4",
            "numero": "181",
            "fecha_emision": "2026-12-18",
            "importe": "45000.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=None,
    )
    cobro(escenario, sol_manual, importe="45000.00", operacion="COB-MANUAL-OFF")
    resolver(escenario, sol_manual)
    sol_manual.refresh_from_db()
    assert sol_manual.estado == "CERRADA"


def test_operacion_c_en_nota_tras_sustituir_factura_y_ajuste_pdf_manual(
    escenario, datos, settings
):
    cfg = _config_xubio(settings)
    sol = _crear_solicitud(escenario, datos, importe="45000.00")
    cliente_fallo = ClienteXubioIntegracionFalso(
        cfg,
        comprobantes={
            9001090: _payload_venta(
                transaccion_id=9001090,
                tipo=1,
                numero_doc="C-00004-00000190",
                importe=Decimal("45000.00"),
            ),
            9001091: _payload_venta(
                transaccion_id=9001091,
                tipo=3,
                numero_doc="C-00004-00000191",
                importe=Decimal("5000.00"),
            ),
        },
        pdf_resultado=XubioNoDisponibleError("Timeout al descargar PDF."),
    )
    res_fac = confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        transaccion_id=9001090,
        revision_esperada=diagnostico(sol)["revision"],
        recuperar_pdf=True,
        guardar_sin_pdf_si_falla=True,
        cliente=cliente_fallo,
    )
    assert res_fac.estado_pdf == VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO

    res_nota = confirmar_vinculacion_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        transaccion_id=9001091,
        revision_esperada=diagnostico(sol)["revision"],
        recuperar_pdf=True,
        guardar_sin_pdf_si_falla=True,
        cliente=cliente_fallo,
    )
    assert res_nota.comprobante.tipo == "NOTA_CREDITO"
    assert res_nota.comprobante.factura_origen_id == res_fac.comprobante.pk

    # Sustituye la factura aportando PDF manual: PENDIENTE_REINTENTO pasa a OMITIDO
    fac_sucesora = corregir_comprobante(
        actor=escenario.actores["o"],
        numero=sol.pk,
        comprobante_id=res_fac.comprobante.pk,
        datos={
            "cuit_emisor": CUIT_EMISOR,
            "letra": "C",
            "punto_venta": "4",
            "numero": "190",
            "fecha_emision": "2026-12-18",
            "importe": "45000.00",
            "procedencia": "EXTERNO_XUBIO",
            "origen_aclaracion": "",
            "motivo": "Adjunto manual de la factura",
            "revision": diagnostico(sol)["revision"],
        },
        archivo_pdf=SimpleUploadedFile("factura_manual.pdf", PDF_BYTES, "application/pdf"),
    )
    res_fac.comprobante.refresh_from_db()
    assert res_fac.comprobante.sustituido is True
    assert fac_sucesora.vinculo_xubio.estado_pdf == VinculoComprobanteXubio.EstadoPdf.OMITIDO

    # Operación C en la nota debe resolver la factura vigente (fac_sucesora) ante el trigger SQL
    cliente_ok = ClienteXubioIntegracionFalso(cfg, pdf_resultado=_pdf_descargado(PDF_BYTES))
    res_nota_pdf = reintentar_pdf_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        comprobante_id=res_nota.comprobante.pk,
        revision_esperada=diagnostico(sol)["revision"],
        cliente=cliente_ok,
    )
    assert res_nota_pdf.ya_vinculado is False
    assert res_nota_pdf.comprobante.reemplaza_id == res_nota.comprobante.pk
    assert res_nota_pdf.comprobante.factura_origen_id == fac_sucesora.pk
    assert res_nota_pdf.documento is not None
    assert res_nota_pdf.vinculo.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO


def test_vincular_xubio_paso_1_humano_cero_http_en_get_y_busqueda_q(
    escenario, datos, settings, monkeypatch
):
    cfg = _config_xubio(settings)
    sol = _crear_solicitud(escenario, datos, importe="45000.00")

    payload_marca = {
        **_payload_venta(
            transaccion_id=9002001,
            numero_doc="B-00001-00000006",
            fecha="2026-12-15",
            importe=Decimal("45000.00"),
        ),
        "observaciones": f"[COOP-SOL-{sol.pk}] Tanda prueba",
    }
    payload_exacto = _payload_venta(
        transaccion_id=9002002,
        numero_doc="B-00001-00000007",
        fecha="2026-12-18",
        importe=Decimal("45000.00"),
    )
    payload_probable = _payload_venta(
        transaccion_id=9002004,
        numero_doc="B-00001-00000009",
        fecha="2026-12-19",
        importe=Decimal("30000.00"),
    )
    payload_otro = _payload_venta(
        transaccion_id=9002003,
        numero_doc="B-00001-00000008",
        fecha="2026-12-20",
        importe=Decimal("12000.00"),
        cuit_cliente="30-70000001-6",
    )
    payload_otro["cliente"]["nombre"] = "Otra Razón Social"

    cliente_falso = ClienteXubioIntegracionFalso(
        cfg,
        listado=[payload_otro, payload_probable, payload_exacto, payload_marca],
    )
    monkeypatch.setattr(
        "facturacion.views_xubio.VincularXubioView.obtener_cliente",
        lambda self: cliente_falso,
    )

    cli_op = Client()
    cli_op.force_login(escenario.usuarios["o"])
    url_vinc = reverse("facturacion:vincular_xubio", args=[sol.pk])

    # GET limpio ejecuta pre-búsqueda automática acotada (7 días antes a hoy, máx. 30d)
    resp_inicial = cli_op.get(url_vinc)
    assert resp_inicial.status_code == 200
    assert len(cliente_falso.llamadas) == 1
    assert cliente_falso.llamadas[0][0] == "listar_comprobantes_venta"
    html_inicial = resp_inicial.content.decode()
    assert "Paso 1 de 2" in html_inicial
    assert 'id="id_q"' in html_inicial
    assert "Buscar comprobantes en Xubio" in html_inicial
    assert "Marca de solicitud" in html_inicial
    assert "Coincidencia exacta" in html_inicial
    assert "Coincidencia probable" in html_inicial
    assert "Revisar y vincular" in html_inicial
    assert html_inicial.index("B-00001-00000006") < html_inicial.index("B-00001-00000007")
    assert html_inicial.index("B-00001-00000007") < html_inicial.index("B-00001-00000009")
    assert html_inicial.index("B-00001-00000009") < html_inicial.index("B-00001-00000008")
    assert '<details class="ui-details fac-xubio-busqueda">' in html_inicial
    assert '<details class="ui-details fac-xubio-busqueda" open>' not in html_inicial

    # GET con buscar=0 respeta omisión de pre-búsqueda (cero llamadas HTTP)
    cliente_falso.llamadas.clear()
    resp_cero = cli_op.get(url_vinc, {"buscar": "0"})
    assert resp_cero.status_code == 200
    assert cliente_falso.llamadas == []

    # Búsqueda humana explícita con buscar=1 ordena MARCA -> EXACTA -> PROBABLE -> OTRA
    resp_todos = cli_op.get(url_vinc, {"buscar": "1"})
    assert resp_todos.status_code == 200
    html_todos = resp_todos.content.decode()
    assert "Marca de solicitud" in html_todos
    assert "Coincidencia exacta" in html_todos
    assert "Coincidencia probable" in html_todos
    assert "Revisar y vincular" in html_todos
    assert html_todos.index("B-00001-00000006") < html_todos.index("B-00001-00000007")
    assert html_todos.index("B-00001-00000007") < html_todos.index("B-00001-00000009")
    assert html_todos.index("B-00001-00000009") < html_todos.index("B-00001-00000008")

    # Filtro q por número de comprobante
    resp_q = cli_op.get(url_vinc, {"buscar": "1", "q": "B-00001-00000006"})
    assert resp_q.status_code == 200
    html_q = resp_q.content.decode()
    assert "B-00001-00000006" in html_q
    assert "B-00001-00000008" not in html_q

    # Error en pre-búsqueda inicial NO devuelve 500: muestra aviso + reintentar + atajo manual
    cliente_error = ClienteXubioIntegracionFalso(cfg, listado=[])

    def _fallar_listado(fecha_desde=None, fecha_hasta=None):
        raise XubioNoDisponibleError("Timeout en listado Xubio.")

    cliente_error.listar_comprobantes_venta = _fallar_listado  # type: ignore[method-assign]
    monkeypatch.setattr(
        "facturacion.views_xubio.VincularXubioView.obtener_cliente",
        lambda self: cliente_error,
    )
    resp_resiliente = cli_op.get(url_vinc)
    assert resp_resiliente.status_code == 200
    html_res = resp_resiliente.content.decode()
    assert "No pudimos consultar Xubio en este momento" in html_res
    assert "Reintentar búsqueda" in html_res
    assert "Registrar manualmente" in html_res
    monkeypatch.setattr(
        "facturacion.views_xubio.VincularXubioView.obtener_cliente",
        lambda self: cliente_falso,
    )

    # Error en transaccion_id abre automáticamente el bloque avanzado
    resp_err = cli_op.get(url_vinc, {"transaccion_id": "abc"})
    assert resp_err.status_code == 400
    assert '<details class="ui-details fac-xubio-busqueda" open>' in resp_err.content.decode()
