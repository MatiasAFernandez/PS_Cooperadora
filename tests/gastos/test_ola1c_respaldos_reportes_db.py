"""Pruebas focales del Bloque 1C: UX-12, UX-13, UX-19, DB-01 y DB-04."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DataError, IntegrityError, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from documentos.models import Documento
from documentos.revision import revisar
from documentos.services import incorporar
from gastos.contracts import OpcionDocumental
from gastos.models import (
    CentroCosto,
    DecisionGasto,
    EstadoSolicitud,
    PagoExterno,
    PagoExternoOriginal,
    SolicitudGasto,
    SubsanacionGasto,
    TipoFlujoGasto,
)
from gastos.reports import (
    obtener_anios_disponibles_gastos,
    obtener_reporte_cuatrimestral_gastos,
)
from gastos.services import crear_solicitud_gasto
from gestion.models import ConfiguracionFormulario
from identidad.services import Actor
from tests.soporte_gastos import asegurar_centro_costo_activo, crear_gasto_sintetico

pytestmark = pytest.mark.django_db(transaction=True)


def _pdf_sintetico(nombre: str = "respaldo-1c.pdf") -> SimpleUploadedFile:
    return SimpleUploadedFile(
        nombre,
        b"%PDF-1.7\nContenido sintetico Bloque 1C\n%%EOF",
        "application/pdf",
    )


def _grupos(usuario: Any, *nombres: str) -> None:
    for nombre in nombres:
        usuario.groups.add(Group.objects.get_or_create(name=nombre)[0])


def _crear_solicitud_con_fecha(
    solicitante: Any,
    concepto: str,
    monto_estimado: Decimal,
    fecha: date,
    *,
    tipo_flujo: str = TipoFlujoGasto.COMPRA_DIRECTA,
    centro_costo: CentroCosto | None = None,
    estado: str = EstadoSolicitud.ACEPTADA,
) -> SolicitudGasto:
    solicitud = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto=concepto,
        monto_estimado=monto_estimado,
        estado=estado,
        tipo_flujo=tipo_flujo,
        centro_costo=centro_costo,
    )
    dt = datetime(fecha.year, fecha.month, fecha.day, 12, 0, tzinfo=UTC)
    SolicitudGasto.objects.filter(pk=solicitud.pk).update(fecha_creacion=dt)
    solicitud.refresh_from_db()
    return solicitud


def _crear_pago_con_fecha(
    solicitud: SolicitudGasto,
    fecha_pago: date,
    monto_bruto: Decimal,
    monto_retencion_atp: Decimal = Decimal("0.00"),
) -> PagoExterno:
    neto = monto_bruto - monto_retencion_atp
    return PagoExterno.objects.create(
        solicitud=solicitud,
        importe=neto,
        moneda="ARS",
        fecha_pago=fecha_pago,
        referencia_externa=f"TRF-{uuid.uuid4().hex[:6].upper()}",
        referencia_documental=f"doc-{uuid.uuid4().hex[:8]}",
        huella_idempotencia=uuid.uuid4().hex,
        monto_bruto=monto_bruto,
        monto_retencion_atp=monto_retencion_atp,
        referencia_atp="ATP-1C" if monto_retencion_atp > 0 else "",
    )


# --------------------------------------------------------------------------- #
# UX-12: Migración a comunes/selector_comprobante.html y limpieza CSS/JS
# --------------------------------------------------------------------------- #


def test_ux12_presentar_detalle_y_documentos_usan_selector_comprobante_sin_sd_dropzone(
    create_actor: Any,
    tmp_path: Path,
    settings: Any,
) -> None:
    """Las 3 vistas de respaldo renderizan selector_comprobante sin .sd-dropzone ni duplicados."""
    settings.DOCUMENTOS_STORAGE_ROOT = str(tmp_path)
    solicitante, _ = create_actor("sol_ux12", ["gastos.presentar"])
    _grupos(solicitante, "documentos_aporte")

    operador, _ = create_actor("op_ux12", ["gastos.decidir"])
    _grupos(
        operador,
        "documentos_aporte",
        "documentos_metadatos",
        "documentos_descarga",
    )

    gasto = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto="Respaldo UX-12",
        monto_estimado=Decimal("25000.00"),
        estado=EstadoSolicitud.PRESENTADA,
    )

    client = Client()

    # 1. /gastos/presentar/
    client.force_login(solicitante)
    resp_pres = client.get(reverse("gastos:presentar"))
    assert resp_pres.status_code == 200
    html_pres = resp_pres.content.decode("utf-8")

    assert 'id="ns-respaldo-selector"' in html_pres
    assert "data-selector-comprobante" in html_pres
    assert "data-file-drop-custom" in html_pres
    assert 'id="visor-documento-dialogo"' in html_pres
    assert "selector_comprobante.css" in html_pres
    assert "selector_comprobante.js" in html_pres
    assert "visor_documentos.css" in html_pres
    assert "visor_documentos.js" in html_pres
    assert "solicitud_respaldo.js" in html_pres
    assert "documento_aporte.js" not in html_pres
    assert "sd-dropzone" not in html_pres
    assert "data-aporte-upload" not in html_pres
    assert "sd-file-card" not in html_pres
    assert "sd-ready-chip" not in html_pres
    for etiqueta in ("Ver archivo", "Descargar", "Cambiar", "Quitar"):
        assert etiqueta in html_pres

    # Reenvío fallido en /gastos/presentar/ con archivo pasa aviso_perdida sin duplicarlo
    centro = asegurar_centro_costo_activo()
    resp_pres_err = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "",
            "monto_estimado": "15000,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": str(centro.pk),
            "tipo_respaldo": Documento.Tipo.PRESUPUESTO_PROFORMA,
            "respaldo_archivo": _pdf_sintetico("presupuesto-err.pdf"),
        },
    )
    assert resp_pres_err.status_code == 400
    html_pres_err = resp_pres_err.content.decode("utf-8")
    assert "data-sc-aviso-perdida" in html_pres_err
    assert html_pres_err.count("Volvé a elegir el archivo antes de enviar.") == 1

    # Sin permiso de aporte documental, /gastos/presentar/ no renderiza el diálogo del visor
    sol_sin_aporte, _ = create_actor("sol_sin_aporte_ux12", ["gastos.presentar"])
    client.force_login(sol_sin_aporte)
    html_sin_aporte = client.get(reverse("gastos:presentar")).content.decode("utf-8")
    assert 'id="ns-respaldo-selector"' not in html_sin_aporte
    assert 'id="visor-documento-dialogo"' not in html_sin_aporte

    # 2. /gastos/<id>/ (operador con descarga + aporte: visor único sin duplicar)
    client.force_login(operador)
    resp_det = client.get(reverse("gastos:detalle", kwargs={"pk": gasto.pk}))
    assert resp_det.status_code == 200
    html_det = resp_det.content.decode("utf-8")

    assert 'id="sd-respaldo-selector"' in html_det
    assert "data-selector-comprobante" in html_det
    assert "data-file-drop-custom" in html_det
    assert "selector_comprobante.css" in html_det
    assert "selector_comprobante.js" in html_det
    assert "documento_aporte.js" in html_det
    assert "data-aporte-cancelar" in html_det
    assert html_det.count('id="visor-documento-dialogo"') == 1
    assert html_det.count("visor_documentos.css") == 1
    assert html_det.count("visor_documentos.js") == 1
    assert "sd-dropzone" not in html_det
    assert "data-aporte-upload" not in html_det

    # 3. /gastos/<id>/documentos/ redirige 302 al detalle abriendo #cargar-respaldo
    url_doc = reverse("gastos:documentos", kwargs={"pk": gasto.pk})
    resp_doc_redir = client.get(url_doc)
    assert resp_doc_redir.status_code == 302
    assert resp_doc_redir.url == (
        f"{reverse('gastos:detalle', kwargs={'pk': gasto.pk})}?abrir=respaldo#cargar-respaldo"
    )
    resp_doc = client.get(url_doc, follow=True)
    assert resp_doc.status_code == 200
    html_doc = resp_doc.content.decode("utf-8")

    assert 'id="cargar-respaldo" class="sd-details sd-details-aporte" open' in html_doc
    assert 'id="sd-respaldo-selector"' in html_doc
    assert "data-selector-comprobante" in html_doc
    assert "data-file-drop-custom" in html_doc
    assert html_doc.count('id="visor-documento-dialogo"') == 1
    assert "visor_documentos.css" in html_doc
    assert "selector_comprobante.css" in html_doc
    assert "visor_documentos.js" in html_doc
    assert "selector_comprobante.js" in html_doc
    assert "documento_aporte.js" in html_doc
    assert "sd-dropzone" not in html_doc
    assert "data-aporte-upload" not in html_doc
    for etiqueta in ("Ver archivo", "Descargar", "Cambiar", "Quitar"):
        assert etiqueta in html_doc


def test_ux12_css_y_js_locales_limpios_sin_dropzone_duplicado() -> None:
    """solicitud_detail.css y documento_aporte.js ya no contienen código del dropzone viejo."""
    base = Path(settings.BASE_DIR)

    css_sd = (base / "static" / "gastos" / "css" / "solicitud_detail.css").read_text(
        encoding="utf-8"
    )
    css_sin_comentarios = re.sub(r"/\*.*?\*/", "", css_sd, flags=re.S)
    for token_muerto in (
        ".sd-dropzone",
        ".sd-aporte-upload",
        ".sd-file-card",
        ".sd-file-icon",
        ".sd-file-info",
        ".sd-file-name",
        ".sd-file-meta",
        ".sd-ready-chip",
        ".sd-file-actions",
        "is-aporte-enhanced",
        ":root",
        "!important",
    ):
        assert token_muerto not in css_sin_comentarios

    js_aporte = (base / "static" / "gastos" / "js" / "documento_aporte.js").read_text(
        encoding="utf-8"
    )
    assert "inicializarCancelarInline" in js_aporte
    assert "inicializarFiltroReemplazo" in js_aporte
    assert "[data-aporte-cancelar]" in js_aporte
    assert "[data-aporte-reemplazo]" in js_aporte
    for fn_duplicada in ("inicializarWrapper", "formatearTamano", "esArchivoValido"):
        assert fn_duplicada not in js_aporte
    assert len(js_aporte.splitlines()) < 100


# --------------------------------------------------------------------------- #
# UX-13 y UX-19: Reportes de gastos, PENDIENTES HOY y formato {{ valor|ars }}
# --------------------------------------------------------------------------- #


def test_ux19_pendientes_hoy_neutro_con_cero_y_alerta_con_pendientes(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """PENDIENTES HOY es neutro con 0 pendientes y rojo de alerta cuando hay >= 1 factura o ATP."""
    directivo, _ = create_actor("dir_ux19", ["gastos.consultar_todas"])
    solicitante, _ = create_actor("sol_ux19", ["gastos.presentar"])
    client = auth_client(directivo)
    url = reverse("gastos:reporte_cuatrimestral")

    # Caso 1: 0 pendientes -> tarjeta neutra sin alert-card ni is-err
    html_cero = client.get(url, {"anio": 2026}).content.decode("utf-8")
    assert '<div class="card kpi" id="kpiPendCard">' in html_cero
    assert 'alert-card is-err" id="kpiPendCard"' not in html_cero
    assert '<span class="status-pill status-neutral">Alcance global</span>' in html_cero
    assert '<span class="status-pill status-error">Alcance global</span>' not in html_cero

    # Micro-pulidos P2 en reporte_cuatrimestral.html
    assert "Bruto pagado" in html_cero
    assert "Bruto Pagado" not in html_cero
    assert '<th scope="row" data-label="Total">TOTAL DEL PERÍODO</th>' in html_cero

    # Caso 2: >= 1 pendiente por factura definitiva (compra directa pagada sin factura)
    gasto_cd = _crear_solicitud_con_fecha(
        solicitante,
        "Compra directa sin factura UX-19",
        Decimal("50000.00"),
        date(2026, 3, 10),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    _crear_pago_con_fecha(gasto_cd, date(2026, 3, 15), Decimal("50000.00"))

    html_factura = client.get(url, {"anio": 2026}).content.decode("utf-8")
    assert '<div class="card kpi alert-card is-err" id="kpiPendCard">' in html_factura
    assert '<span class="status-pill status-error">Alcance global</span>' in html_factura

    # Caso 3: 0 pendientes de factura, >= 1 pendiente de constancia ATP (reintegro con ATP)
    PagoExterno.objects.all().delete()
    gasto_re = _crear_solicitud_con_fecha(
        solicitante,
        "Reintegro con ATP pendiente UX-19",
        Decimal("100000.00"),
        date(2026, 4, 10),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )
    _crear_pago_con_fecha(
        gasto_re,
        date(2026, 4, 15),
        Decimal("100000.00"),
        monto_retencion_atp=Decimal("3500.00"),
    )

    html_atp = client.get(url, {"anio": 2026}).content.decode("utf-8")
    assert '<div class="card kpi alert-card is-err" id="kpiPendCard">' in html_atp
    assert '<span class="status-pill status-error">Alcance global</span>' in html_atp


def test_ux13_reporte_css_hbar_sin_monospace_y_ocultar_imprimir_sin_js() -> None:
    """reporte_cuatrimestral.css quita monospace en .hbar-label b y oculta .top-acts sin JS."""
    css = (
        Path(settings.BASE_DIR) / "static" / "css" / "reporte_cuatrimestral.css"
    ).read_text(encoding="utf-8")
    bloque_hbar = re.search(r"\.rep-wrap\s+\.hbar-label\s+b\s*\{([^}]*)\}", css)
    assert bloque_hbar is not None
    reglas_hbar = bloque_hbar.group(1)
    assert "font-family" not in reglas_hbar
    assert "var(--font-mono)" not in reglas_hbar
    assert "font-size" not in reglas_hbar
    assert "color: var(--ink-strong)" in reglas_hbar
    assert "font-weight: var(--font-semibold)" in reglas_hbar

    assert "html:not(.js) .rep-wrap .top-acts" in css
    assert ".rep-wrap .kpi.alert-card.is-err .kpi-pend-count" in css


def test_ux13_formato_ars_en_bandeja_cierre_y_pago_form_sin_peso_guion(
    create_actor: Any,
    settings: Any,
    fake_document_provider: Any,
    tmp_path: Path,
) -> None:
    """_bandeja_fila, solicitud_cerrar_confirm y pago_form usan |ars y nunca muestran '$ —'."""
    settings.DOCUMENTOS_STORAGE_ROOT = str(tmp_path)
    solicitante, _ = create_actor("sol_ux13", ["gastos.presentar"])
    operador, _ = create_actor("op_ux13", ["gastos.decidir"])
    _grupos(
        operador,
        "gastos_pago",
        "gastos_cierre",
        "documentos_aporte",
        "documentos_metadatos",
        "documentos_descarga",
    )

    gasto = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto="Equipamiento laboratorio UX-13",
        monto_estimado=Decimal("195000.00"),
        estado=EstadoSolicitud.ACEPTADA,
    )

    client = Client()
    client.force_login(operador)

    # 1. _bandeja_fila.html en /gastos/: monto formateado como $ 195.000,00 en fila y diálogo
    resp_lista = client.get(reverse("gastos:lista"))
    assert resp_lista.status_code == 200
    html_lista = resp_lista.content.decode("utf-8")
    assert html_lista.count("$ 195.000,00") >= 2

    # 2. pago_form.html en /gastos/<id>/pagar/: GET inicial y POST con retención vacía/inválida
    opcion = OpcionDocumental(
        referencia_documental="doc-ux13-1",
        tipo_documento="factura",
        etiqueta="Factura UX-13",
    )
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[opcion])

    url_pagar = reverse("gastos:pagar", kwargs={"pk": gasto.pk})
    resp_pago_get = client.get(url_pagar)
    assert resp_pago_get.status_code == 200
    html_pago_get = resp_pago_get.content.decode("utf-8")
    assert 'id="rp-sum-bruto">$ 195.000,00</dd>' in html_pago_get
    assert 'id="rp-sum-retencion">$ 0,00</dd>' in html_pago_get
    assert 'id="rp-sum-neto">$ 195.000,00</dd>' in html_pago_get
    assert 'value="$ 195.000,00"' in html_pago_get
    assert "$ —" not in html_pago_get

    # POST inválido con retención vacía (retencion_inicial=None y neto_inicial=None)
    resp_pago_vacio = client.post(
        url_pagar,
        {
            "monto_bruto": "195000.00",
            "monto_retencion_atp": "",
            "fecha_pago": "",
            "referencia_documental": "doc-ux13-1",
        },
    )
    assert resp_pago_vacio.status_code == 400
    html_pago_vacio = resp_pago_vacio.content.decode("utf-8")
    assert "$ —" not in html_pago_vacio
    assert 'id="rp-sum-retencion">—</dd>' in html_pago_vacio
    assert 'id="rp-sum-neto">—</dd>' in html_pago_vacio
    assert 'value="—"' in html_pago_vacio

    # POST inválido con retención >= bruto (neto_inicial=None)
    resp_pago_mayor = client.post(
        url_pagar,
        {
            "monto_bruto": "195000.00",
            "monto_retencion_atp": "195000.00",
            "fecha_pago": "2026-10-14",
            "referencia_documental": "doc-ux13-1",
        },
    )
    assert resp_pago_mayor.status_code == 400
    html_pago_mayor = resp_pago_mayor.content.decode("utf-8")
    assert "$ —" not in html_pago_mayor
    assert 'id="rp-sum-retencion">$ 195.000,00</dd>' in html_pago_mayor
    assert 'id="rp-sum-neto">—</dd>' in html_pago_mayor

    # 3. solicitud_cerrar_confirm.html en /gastos/<id>/cerrar/
    actor_full = Actor(
        subject_id=operador.pk,
        capabilities=frozenset(
            {
                "gastos.consultar_todas",
                "gastos.registrar_pago",
                "documentos.incorporar",
                "documentos.consultar_metadatos",
                "documentos.revisar",
            }
        ),
    )
    doc_f = incorporar(
        actor=actor_full,
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf_sintetico("fac-ux13.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
    )
    revisar(
        actor=actor_full,
        documento_id=doc_f.pk,
        resultado="ACEPTADO",
        motivo="",
        revision_esperada=0,
    )
    doc_p = incorporar(
        actor=actor_full,
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf_sintetico("banco-ux13.pdf"),
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
    )
    revisar(
        actor=actor_full,
        documento_id=doc_p.pk,
        resultado="ACEPTADO",
        motivo="",
        revision_esperada=0,
    )
    doc_atp = incorporar(
        actor=actor_full,
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf_sintetico("atp-ux13.pdf"),
        tipo=Documento.Tipo.CONSTANCIA_RETENCION_ATP,
        procedencia=Documento.Procedencia.EXTERNO_ATP,
    )
    revisar(
        actor=actor_full,
        documento_id=doc_atp.pk,
        resultado="ACEPTADO",
        motivo="",
        revision_esperada=0,
    )
    PagoExterno.objects.create(
        solicitud=gasto,
        monto_bruto=Decimal("195000.00"),
        monto_retencion_atp=Decimal("6825.00"),
        importe=Decimal("188175.00"),
        referencia_documental=str(doc_f.referencia_version),
        comprobante_bancario=doc_p,
        constancia_atp=doc_atp,
        fecha_pago=date(2026, 10, 14),
        huella_idempotencia="huella-ux13-cierre",
    )

    resp_cerrar = client.get(reverse("gastos:cerrar", kwargs={"pk": gasto.pk}))
    assert resp_cerrar.status_code == 200
    html_cerrar = resp_cerrar.content.decode("utf-8")
    assert '<dd class="font-tabular">$ 195.000,00</dd>' in html_cerrar
    assert "Bruto $ 195.000,00 · Retención ATP $ 6.825,00 · Neto $ 188.175,00" in html_cerrar


# --------------------------------------------------------------------------- #
# DB-01: Constraints PostgreSQL anti-NaN / cota superior y validación en servicio
# --------------------------------------------------------------------------- #


def test_db01_postgresql_rechaza_nan_y_desborde_en_modelos_monetarios(
    create_actor: Any,
) -> None:
    """INSERT/UPDATE SQL directos con NaN o > 9999999999.99 fallan en PostgreSQL."""
    solicitante, _ = create_actor("sol_db01", ["gastos.presentar"])
    operador, _ = create_actor("op_db01", ["gastos.decidir"])

    solicitud = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto="Solicitud DB-01",
        monto_estimado=Decimal("1000.00"),
        estado=EstadoSolicitud.ACEPTADA,
    )
    pago = PagoExterno.objects.create(
        solicitud=solicitud,
        monto_bruto=Decimal("1000.00"),
        monto_retencion_atp=Decimal("100.00"),
        importe=Decimal("900.00"),
        referencia_documental="doc-db01",
        fecha_pago=date(2026, 10, 14),
        huella_idempotencia="huella-db01",
    )
    PagoExternoOriginal.objects.create(
        pago=pago,
        importe=Decimal("900.00"),
        monto_bruto=Decimal("1000.00"),
        monto_retencion_atp=Decimal("100.00"),
        moneda="ARS",
        fecha_pago=date(2026, 10, 14),
        referencia_documental="doc-db01",
    )
    decision = DecisionGasto.objects.create(
        solicitud=solicitud,
        autor=operador,
        motivo="Obs DB-01",
        estado_anterior=EstadoSolicitud.PRESENTADA,
        estado_resultante=EstadoSolicitud.OBSERVADA,
    )
    subsanacion = SubsanacionGasto.objects.create(
        solicitud=solicitud,
        decision_observacion=decision,
        autor=solicitante,
        concepto_anterior="Solicitud DB-01",
        concepto_nuevo="Solicitud DB-01 corregida",
        monto_anterior=Decimal("1000.00"),
        monto_nuevo=Decimal("1200.00"),
    )

    # 1. NaN rechazado estrictamente con IntegrityError por los CHECK constraints
    sentencias_nan = [
        (
            "UPDATE gastos_solicitudgasto SET monto_estimado = 'NaN'::numeric WHERE id = %s",
            [solicitud.pk],
        ),
        (
            "UPDATE gastos_pagoexterno "
            "SET importe = 'NaN'::numeric, monto_bruto = 'NaN'::numeric, "
            "monto_retencion_atp = 'NaN'::numeric WHERE id = %s",
            [pago.pk],
        ),
        (
            "UPDATE gastos_pagoexternooriginal "
            "SET importe = 'NaN'::numeric, monto_bruto = 'NaN'::numeric, "
            "monto_retencion_atp = 'NaN'::numeric WHERE pago_id = %s",
            [pago.pk],
        ),
        (
            "UPDATE gastos_subsanaciongasto SET monto_anterior = 'NaN'::numeric WHERE id = %s",
            [subsanacion.pk],
        ),
        (
            "UPDATE gastos_subsanaciongasto SET monto_nuevo = 'NaN'::numeric WHERE id = %s",
            [subsanacion.pk],
        ),
        (
            "INSERT INTO gastos_subsanaciongasto "
            "(solicitud_id, decision_observacion_id, autor_id, fecha, "
            "concepto_anterior, concepto_nuevo, monto_anterior, monto_nuevo, "
            "estado_anterior, estado_resultante) "
            "VALUES (%s, %s, %s, NOW(), 'A', 'B', 'NaN'::numeric, "
            "100.00, 'observada', 'presentada')",
            [solicitud.pk, decision.pk, solicitante.pk],
        ),
    ]
    for sql, params in sentencias_nan:
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(sql, params)

    # 2. Valores > 9999999999.99 rechazados en PostgreSQL (DataError por numeric(12,2) / CHECK)
    sentencias_exceso = [
        (
            "UPDATE gastos_solicitudgasto SET monto_estimado = 10000000000.00 WHERE id = %s",
            [solicitud.pk],
        ),
        (
            "UPDATE gastos_pagoexterno "
            "SET importe = 10000000000.00, monto_bruto = 10000000000.00, "
            "monto_retencion_atp = 0.00 WHERE id = %s",
            [pago.pk],
        ),
        (
            "UPDATE gastos_pagoexternooriginal "
            "SET importe = 10000000000.00, monto_bruto = 10000000000.00, "
            "monto_retencion_atp = 0.00 WHERE pago_id = %s",
            [pago.pk],
        ),
        (
            "UPDATE gastos_subsanaciongasto SET monto_anterior = 10000000000.00 WHERE id = %s",
            [subsanacion.pk],
        ),
        (
            "UPDATE gastos_subsanaciongasto SET monto_nuevo = 10000000000.00 WHERE id = %s",
            [subsanacion.pk],
        ),
    ]
    for sql, params in sentencias_exceso:
        with pytest.raises((IntegrityError, DataError)):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(sql, params)


@pytest.mark.parametrize(
    "monto_invalido",
    [
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        float("nan"),
        float("inf"),
        -1,
        0,
        Decimal("-1.00"),
        Decimal("0.00"),
        Decimal("0.001"),
        Decimal("10.001"),
        "1500.555",
        10.125,
        Decimal("10.000"),
        "1.250,50",
        True,
        False,
        None,
        "",
        "no-es-numero",
        Decimal("10000000000.00"),
        "10000000000.00",
    ],
)
def test_db01_crear_solicitud_gasto_rechaza_montos_invalidos_sin_config_revision(
    create_actor: Any,
    monto_invalido: Any,
) -> None:
    """Con config_revision == 0, crear_solicitud_gasto rechaza NaN/Inf/negativos/bool/exceso."""
    ConfiguracionFormulario.objects.filter(circuito="GASTO").delete()
    _, actor = create_actor("sol_srv_db01", ["gastos.presentar"])
    centro = asegurar_centro_costo_activo()

    with pytest.raises(ValidationError):
        crear_solicitud_gasto(
            actor=actor,
            concepto="Prueba monto inválido",
            monto_estimado=monto_invalido,
            centro_costo=centro,
        )
    assert SolicitudGasto.objects.count() == 0


@pytest.mark.parametrize("monto_valido", [Decimal("1500.50"), 1500, "2500.75", "1500.5"])
def test_db01_crear_solicitud_gasto_acepta_decimal_int_y_str_validos(
    create_actor: Any,
    monto_valido: Any,
) -> None:
    """Con config_revision == 0, crear_solicitud_gasto acepta Decimal, int y str válidos."""
    ConfiguracionFormulario.objects.filter(circuito="GASTO").delete()
    _, actor = create_actor(f"sol_ok_{str(monto_valido).replace('.', '_')}", ["gastos.presentar"])
    centro = asegurar_centro_costo_activo()

    solicitud = crear_solicitud_gasto(
        actor=actor,
        concepto="Compra válida DB-01",
        monto_estimado=monto_valido,
        centro_costo=centro,
    )
    esperado = Decimal(str(monto_valido)).quantize(Decimal("0.01"))
    assert solicitud.pk is not None
    assert solicitud.monto_estimado == esperado
    assert solicitud.monto_estimado.as_tuple().exponent == -2


# --------------------------------------------------------------------------- #
# DB-04: .distinct() en años disponibles y consolidación C1–C3
# --------------------------------------------------------------------------- #


def test_db04_anios_disponibles_usa_select_distinct(create_actor: Any) -> None:
    """obtener_anios_disponibles_gastos usa SELECT DISTINCT en ambas consultas."""
    user, _ = create_actor("sol_db04_anios", ["gastos.presentar"])
    for dia in (5, 10, 15):
        s = _crear_solicitud_con_fecha(
            user, f"Gasto 2025-{dia}", Decimal("1000.00"), date(2025, 3, dia)
        )
        _crear_pago_con_fecha(s, date(2025, 3, dia + 1), Decimal("1000.00"))
    s_2026 = _crear_solicitud_con_fecha(user, "Gasto 2026", Decimal("2000.00"), date(2026, 2, 1))
    _crear_pago_con_fecha(s_2026, date(2026, 2, 5), Decimal("2000.00"))

    with CaptureQueriesContext(connection) as ctx:
        anios = obtener_anios_disponibles_gastos()

    assert len(ctx.captured_queries) == 2
    for query in ctx.captured_queries:
        sql_upper = query["sql"].upper()
        assert "SELECT DISTINCT" in sql_upper
    assert 2025 in anios
    assert 2026 in anios
    assert len(anios) == len(set(anios))
    assert list(anios) == sorted(anios, reverse=True)


def test_db04_reporte_cuatrimestral_consolida_c1_c3_con_exactitud_y_techo_queries(
    create_actor: Any,
    auth_client: Any,
    django_assert_max_num_queries: Any,
) -> None:
    """La consolidación C1–C3 preserva exactitud en todos los filtros y reduce el total de SQL."""
    user, _ = create_actor("sol_db04_rep", ["gastos.presentar"])
    directivo, _ = create_actor("dir_db04_rep", ["gastos.consultar_todas"])

    cc_a = CentroCosto.objects.create(codigo="cc-db04-a", nombre="Centro A DB04")
    cc_b = CentroCosto.objects.create(codigo="cc-db04-b", nombre="Centro B DB04")

    # C1: Compra directa en Centro A + Reintegro en Centro B
    s_c1_a = _crear_solicitud_con_fecha(
        user,
        "C1 CD A",
        Decimal("10000.00"),
        date(2026, 2, 10),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=cc_a,
    )
    _crear_pago_con_fecha(s_c1_a, date(2026, 2, 15), Decimal("10000.00"))

    s_c1_b = _crear_solicitud_con_fecha(
        user,
        "C1 Reint B",
        Decimal("25000.00"),
        date(2026, 4, 20),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=cc_b,
    )
    _crear_pago_con_fecha(
        s_c1_b, date(2026, 4, 25), Decimal("25000.00"), monto_retencion_atp=Decimal("500.00")
    )

    # C2: Compra directa en Centro A con ATP + solicitud sin pagar
    s_c2_a = _crear_solicitud_con_fecha(
        user,
        "C2 CD A",
        Decimal("100000.00"),
        date(2026, 6, 1),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=cc_a,
    )
    _crear_pago_con_fecha(
        s_c2_a, date(2026, 6, 10), Decimal("100000.00"), monto_retencion_atp=Decimal("3500.00")
    )
    _crear_solicitud_con_fecha(
        user,
        "C2 sin pago",
        Decimal("12000.00"),
        date(2026, 7, 15),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=cc_a,
    )

    # C3: Reintegro en Centro A
    s_c3_a = _crear_solicitud_con_fecha(
        user,
        "C3 Reint A",
        Decimal("40000.00"),
        date(2026, 11, 2),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=cc_a,
    )
    _crear_pago_con_fecha(s_c3_a, date(2026, 11, 10), Decimal("40000.00"))

    # Registro de otro año (2025) que no debe filtrarse en C1–C3 de 2026
    s_2025 = _crear_solicitud_con_fecha(
        user, "Otro anio 2025", Decimal("99999.00"), date(2025, 3, 1), centro_costo=cc_a
    )
    _crear_pago_con_fecha(s_2025, date(2025, 3, 5), Decimal("99999.00"))

    # Techo estricto: antes eran 13 consultas; consolidado son 9
    with django_assert_max_num_queries(9):
        rep_anual = obtener_reporte_cuatrimestral_gastos(2026)

    c1, c2, c3 = rep_anual.cuatrimestres
    assert (c1.cantidad_solicitudes, c1.monto_solicitado) == (2, Decimal("35000.00"))
    assert (
        c1.cantidad_pagos,
        c1.monto_erogado_bruto,
        c1.monto_retencion_atp,
        c1.monto_neto_transferido,
    ) == (
        2,
        Decimal("35000.00"),
        Decimal("500.00"),
        Decimal("34500.00"),
    )
    assert (c2.cantidad_solicitudes, c2.monto_solicitado) == (2, Decimal("112000.00"))
    assert (
        c2.cantidad_pagos,
        c2.monto_erogado_bruto,
        c2.monto_retencion_atp,
        c2.monto_neto_transferido,
    ) == (
        1,
        Decimal("100000.00"),
        Decimal("3500.00"),
        Decimal("96500.00"),
    )
    assert (c3.cantidad_solicitudes, c3.monto_solicitado) == (1, Decimal("40000.00"))
    assert (
        c3.cantidad_pagos,
        c3.monto_erogado_bruto,
        c3.monto_retencion_atp,
        c3.monto_neto_transferido,
    ) == (
        1,
        Decimal("40000.00"),
        Decimal("0.00"),
        Decimal("40000.00"),
    )

    # Filtro combinado: corte C2 + modalidad COMPRA_DIRECTA + centro_costo_id cc_a
    with django_assert_max_num_queries(9):
        rep_filtrado = obtener_reporte_cuatrimestral_gastos(
            2026,
            corte="C2",
            modalidad=TipoFlujoGasto.COMPRA_DIRECTA,
            centro_costo_id=cc_a.pk,
        )

    assert rep_filtrado.totales.cantidad_solicitudes == 2
    assert rep_filtrado.totales.monto_erogado_bruto == Decimal("100000.00")
    assert rep_filtrado.cuatrimestres[0].monto_erogado_bruto == Decimal("10000.00")
    assert rep_filtrado.cuatrimestres[1].monto_erogado_bruto == Decimal("100000.00")
    assert rep_filtrado.cuatrimestres[2].monto_erogado_bruto == Decimal("0.00")

    # Techo acotado también en la vista HTTP completa ReporteCuatrimestralGastosView
    client = auth_client(directivo)
    url = reverse("gastos:reporte_cuatrimestral")
    # Calentar sesión/auth y medir el techo de la vista completa
    with django_assert_max_num_queries(18):
        resp = client.get(url, {"anio": "2026"})
    assert resp.status_code == 200


def test_db04_bordes_cuatrimestres_bisiesto_y_anio_sin_registros(
    create_actor: Any,
    django_assert_max_num_queries: Any,
) -> None:
    """Verifica bordes 29/02, 30/04, 01/05, 31/08, 01/09 en año bisiesto y año sin registros."""
    user, _ = create_actor("sol_db04_bordes", ["gastos.presentar"])

    # Año bisiesto 2024: bordes exactos de C1, C2 y C3
    casos = [
        ("Bisiesto 29/02", Decimal("1100.00"), date(2024, 2, 29)),
        ("Fin C1 30/04", Decimal("2200.00"), date(2024, 4, 30)),
        ("Inicio C2 01/05", Decimal("3300.00"), date(2024, 5, 1)),
        ("Fin C2 31/08", Decimal("4400.00"), date(2024, 8, 31)),
        ("Inicio C3 01/09", Decimal("5500.00"), date(2024, 9, 1)),
    ]
    for concepto, monto, fecha in casos:
        sol = _crear_solicitud_con_fecha(user, concepto, monto, fecha)
        _crear_pago_con_fecha(sol, fecha, monto)

    with django_assert_max_num_queries(9):
        rep_2024 = obtener_reporte_cuatrimestral_gastos(2024)

    c1, c2, c3 = rep_2024.cuatrimestres
    assert (c1.cantidad_solicitudes, c1.monto_solicitado) == (2, Decimal("3300.00"))
    assert (c1.cantidad_pagos, c1.monto_erogado_bruto) == (2, Decimal("3300.00"))
    assert (c2.cantidad_solicitudes, c2.monto_solicitado) == (2, Decimal("7700.00"))
    assert (c2.cantidad_pagos, c2.monto_erogado_bruto) == (2, Decimal("7700.00"))
    assert (c3.cantidad_solicitudes, c3.monto_solicitado) == (1, Decimal("5500.00"))
    assert (c3.cantidad_pagos, c3.monto_erogado_bruto) == (1, Decimal("5500.00"))

    # Año sin registros: todos los cuatrimestres y totales en Decimal("0.00") y conteo 0
    with django_assert_max_num_queries(9):
        rep_vacio = obtener_reporte_cuatrimestral_gastos(2023)

    for cuatrimestre in rep_vacio.cuatrimestres:
        assert cuatrimestre.cantidad_solicitudes == 0
        assert cuatrimestre.monto_solicitado == Decimal("0.00")
        assert cuatrimestre.cantidad_pagos == 0
        assert cuatrimestre.monto_erogado_bruto == Decimal("0.00")
        assert cuatrimestre.monto_retencion_atp == Decimal("0.00")
        assert cuatrimestre.monto_neto_transferido == Decimal("0.00")
    assert rep_vacio.totales.cantidad_solicitudes == 0
    assert rep_vacio.totales.monto_solicitado == Decimal("0.00")
    assert rep_vacio.totales.monto_erogado_bruto == Decimal("0.00")
