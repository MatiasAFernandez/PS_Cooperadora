"""Pruebas de performance PostgreSQL (DB-02, DB-05, DB-07) y pulido funcional (FN-08, FN-09)."""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from documentos.models import RevisionDocumento
from gastos.models import (
    CierreGasto,
    EstadoSolicitud,
    SolicitudGasto,
)
from gastos.payments import registrar_pago_externo
from gastos.recordatorios_deuda import _lock_key_recordatorio
from gastos.reports import obtener_reporte_cuatrimestral_gastos
from identidad.services import Actor
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_pagos import pdf_comprobante

TZ_AR = ZoneInfo("America/Argentina/Buenos_Aires")


@pytest.mark.django_db
def test_db02_indices_rendimiento_existen_en_postgresql() -> None:
    """Los 6 índices aditivos de Etapa 4.3 existen en pg_indexes."""
    esperados = {
        "gasto_sol_estado_fecha_idx",
        "gasto_sol_fecha_id_idx",
        "gasto_pago_fecha_idx",
        "gasto_dec_sol_est_fecha_idx",
        "doc_sha256_idx",
        "ident_bloq_tit_alc_idx",
    }
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
            "AND indexname = ANY(%s)",
            [list(esperados)],
        )
        encontrados = {row[0] for row in cursor.fetchall()}
    assert encontrados == esperados


@pytest.mark.django_db
def test_db02_rangos_sargables_respetan_borde_zona_horaria_local(create_actor) -> None:
    """30/04 23:30 -03:00 (01/05 02:30 UTC) cae en C1; 01/05 00:30 -03:00 cae en C2."""
    solicitante, _ = create_actor("sol_tz_43", ["gastos.presentar"])
    gasto_c1 = crear_gasto_sintetico(
        concepto="Borde C1 23:30 AR",
        monto_estimado=Decimal("10000.00"),
        unidad_requirente="",
        solicitante=solicitante,
    )
    gasto_c2 = crear_gasto_sintetico(
        concepto="Borde C2 00:30 AR",
        monto_estimado=Decimal("25000.00"),
        unidad_requirente="",
        solicitante=solicitante,
    )
    SolicitudGasto.objects.filter(pk=gasto_c1.pk).update(
        fecha_creacion=datetime(2026, 4, 30, 23, 30, tzinfo=TZ_AR)
    )
    SolicitudGasto.objects.filter(pk=gasto_c2.pk).update(
        fecha_creacion=datetime(2026, 5, 1, 0, 30, tzinfo=TZ_AR)
    )

    rep_c1 = obtener_reporte_cuatrimestral_gastos(2026, corte="C1")
    assert rep_c1.totales.cantidad_solicitudes == 1
    assert rep_c1.totales.monto_solicitado == Decimal("10000.00")
    assert rep_c1.cuatrimestres[0].cantidad_solicitudes == 1
    assert rep_c1.cuatrimestres[1].cantidad_solicitudes == 1
    assert rep_c1.cuatrimestres[1].monto_solicitado == Decimal("25000.00")


def test_db07_advisory_lock_key_sin_colisiones_y_rango_bigint() -> None:
    """La clave de advisory lock no trunca hito ni solicitud_id y entra en bigint firmado."""
    min_bigint = -(2**63)
    max_bigint = 2**63 - 1

    k_hito_0 = _lock_key_recordatorio(42, 0)
    k_hito_256 = _lock_key_recordatorio(42, 256)
    k_sol_1 = _lock_key_recordatorio(1, 3)
    k_sol_grande = _lock_key_recordatorio(1 + (1 << 24), 3)

    assert k_hito_0 != k_hito_256
    assert k_sol_1 != k_sol_grande
    for key in (k_hito_0, k_hito_256, k_sol_1, k_sol_grande):
        assert min_bigint <= key <= max_bigint


@pytest.mark.django_db(transaction=True)
def test_db05_techo_queries_detalle_y_reporte_cuatrimestral(
    almacenamiento_temporal,
    capacidad_registrar_pago,
    create_actor,
    auth_client,
    fake_document_provider,
    monkeypatch,
    django_assert_max_num_queries,
) -> None:
    """DB-05: detalle y reporte cuatrimestral respetan techo de queries."""
    solicitante, _ = create_actor("sol_q_43", ["gastos.presentar"])
    operadora, actor_op = create_actor("op_q_43", ["gastos.decidir"])
    actor_full = Actor(
        subject_id=actor_op.subject_id,
        capabilities=actor_op.capabilities
        | {
            "gastos.registrar_pago",
            "gastos.consultar_todas",
            "gastos.cerrar",
            "documentos.incorporar",
            "documentos.consultar_metadatos",
            "documentos.ver_metadatos",
            "documentos.recuperar_contenido",
        },
    )
    gasto = crear_gasto_sintetico(
        concepto="Gasto para techo de queries",
        monto_estimado=Decimal("120000.00"),
        unidad_requirente="",
        solicitante=solicitante,
        estado=EstadoSolicitud.ACEPTADA,
    )
    registrar_pago_externo(
        actor=actor_full,
        solicitud_id=gasto.pk,
        monto_bruto="120000.00",
        monto_retencion_atp="3600.00",
        fecha_pago="2026-11-10",
        referencia_externa="",
        referencia_atp="",
        referencia_documental="doc-respaldo-sintetico",
        comprobante_bancario=pdf_comprobante("banco_q43.pdf"),
        constancia_atp=None,
        document_provider=fake_document_provider(),
    )

    monkeypatch.setattr("gastos.views_comunes.resolve_actor", lambda req: actor_full)
    client_op = auth_client(operadora)

    # Incluye +1 query de #299 (contar_rendiciones_vencidas_solicitante en detalle activo)
    # y +1 query de #300 (recordatorios_manuales para historial y estado de cooldown).
    with django_assert_max_num_queries(30):
        resp_detalle = client_op.get(reverse("gastos:detalle", kwargs={"pk": gasto.pk}))
    assert resp_detalle.status_code == 200

    with django_assert_max_num_queries(16):
        resp_reporte = client_op.get(reverse("gastos:reporte_cuatrimestral"))
    assert resp_reporte.status_code == 200


@pytest.mark.django_db
def test_fn08_alta_invalida_devuelve_400_y_decidir_preserva_bandeja(
    create_actor,
    auth_client,
) -> None:
    """FN-08: alta inválida responde 400 y decidir preserva ?bandeja= en el redirect."""
    solicitante, _ = create_actor("sol_fn08", ["gastos.presentar"])
    operadora, _ = create_actor("op_fn08", ["gastos.decidir"])

    client_sol = auth_client(solicitante)
    resp_invalida = client_sol.post(
        reverse("gastos:presentar"),
        {"concepto": "", "monto_estimado": "-5"},
    )
    assert resp_invalida.status_code == 400

    gasto = crear_gasto_sintetico(
        concepto="Gasto para preservar bandeja",
        monto_estimado=Decimal("30000.00"),
        unidad_requirente="",
        solicitante=solicitante,
    )
    client_op = auth_client(operadora)
    resp_dec = client_op.post(
        reverse("gastos:decidir", kwargs={"pk": gasto.pk}) + "?bandeja=pendientes",
        {"action": "aceptar", "version": str(gasto.version)},
    )
    assert resp_dec.status_code == 302
    assert "bandeja=pendientes" in resp_dec["Location"]


@pytest.mark.django_db(transaction=True)
def test_fn08_rectificar_es_ar_bloqueo_cierre_y_atp_tesorero_titular(
    almacenamiento_temporal,
    capacidad_registrar_pago,
    create_actor,
    auth_client,
    fake_document_provider,
    monkeypatch,
) -> None:
    """FN-08: rectificación precarga es-AR, bloquea GET si cerrado, y tesorero titular ve ATP."""
    operadora, actor_op = create_actor("op_tit_fn08", ["gastos.decidir"])
    actor_full = Actor(
        subject_id=actor_op.subject_id,
        capabilities=actor_op.capabilities
        | {
            "gastos.presentar",
            "gastos.registrar_pago",
            "gastos.consultar_todas",
            "documentos.incorporar",
            "documentos.consultar_metadatos",
            "documentos.ver_metadatos",
            "documentos.recuperar_contenido",
        },
    )
    gasto = crear_gasto_sintetico(
        concepto="Gasto propio del tesorero",
        monto_estimado=Decimal("120000.00"),
        unidad_requirente="",
        solicitante=operadora,
        estado=EstadoSolicitud.ACEPTADA,
    )
    pago = registrar_pago_externo(
        actor=actor_full,
        solicitud_id=gasto.pk,
        monto_bruto="120000.00",
        monto_retencion_atp="3600.00",
        fecha_pago="2026-11-12",
        referencia_externa="",
        referencia_atp="",
        referencia_documental="doc-respaldo-sintetico",
        comprobante_bancario=pdf_comprobante("banco_fn08.pdf"),
        constancia_atp=None,
        document_provider=fake_document_provider(),
    )

    monkeypatch.setattr("gastos.views_comunes.resolve_actor", lambda req: actor_full)
    client_op = auth_client(operadora)

    # Tesorero que además es titular del gasto sigue viendo "Constancia ATP pendiente"
    resp_det = client_op.get(reverse("gastos:detalle", kwargs={"pk": gasto.pk}))
    assert resp_det.status_code == 200
    assert any(
        p["texto"] == "Constancia ATP pendiente"
        for p in resp_det.context["detalle_pendientes"]
    )

    # GET rectificar precarga montos en formato es-AR
    resp_rect = client_op.get(reverse("gastos:pago_rectificar", kwargs={"pk": gasto.pk}))
    assert resp_rect.status_code == 200
    assert resp_rect.context["form"].initial["monto_bruto"] == "120.000,00"
    assert resp_rect.context["form"].initial["monto_retencion_atp"] == "3.600,00"

    # Si el trámite está cerrado, GET rectificar redirige al detalle
    rev_banco = RevisionDocumento.objects.create(
        documento=pago.comprobante_bancario,
        actor=operadora,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
    )
    CierreGasto.objects.create(
        solicitud=gasto,
        actor=operadora,
        pago_version=pago.version,
        documento_fiscal=pago.comprobante_bancario,
        revision_fiscal=rev_banco,
        documento_comprobante_pago=pago.comprobante_bancario,
        revision_comprobante_pago=rev_banco,
        observacion="Cierre sintético FN-08",
    )
    resp_rect_cerrado = client_op.get(
        reverse("gastos:pago_rectificar", kwargs={"pk": gasto.pk}) + "?bandeja=cerrados"
    )
    assert resp_rect_cerrado.status_code == 302
    assert "bandeja=cerrados" in resp_rect_cerrado["Location"]


@pytest.mark.django_db
def test_fn08_pago_aplica_atp_sobre_bruto_ingresado(
    settings,
    capacidad_registrar_pago,
    create_actor,
    auth_client,
    fake_document_provider,
    monkeypatch,
) -> None:
    """FN-08: aplica_atp SSR se evalúa sobre bruto_valor, no solo monto_estimado."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[])
    base_imponible = Decimal("100000.00")
    monkeypatch.setattr("gastos.views_pagos.obtener_base_imponible_atp", lambda: base_imponible)
    solicitante, _ = create_actor("sol_atp_fn08", ["gastos.presentar"])
    operadora, actor_op = create_actor("op_atp_fn08", ["gastos.decidir"])
    actor_full = Actor(
        subject_id=actor_op.subject_id,
        capabilities=actor_op.capabilities
        | {
            "gastos.registrar_pago",
            "gastos.consultar_todas",
            "documentos.incorporar",
            "documentos.ver_metadatos",
        },
    )
    gasto = crear_gasto_sintetico(
        concepto="Estimado bajo, bruto alto",
        monto_estimado=Decimal("50000.00"),
        unidad_requirente="",
        solicitante=solicitante,
        estado=EstadoSolicitud.ACEPTADA,
    )
    monkeypatch.setattr("gastos.views_comunes.resolve_actor", lambda req: actor_full)
    client_op = auth_client(operadora)

    # POST con monto_bruto > base imponible pero sin comprobante -> 400 con aplica_atp=True
    resp = client_op.post(
        reverse("gastos:pagar", kwargs={"pk": gasto.pk}),
        {
            "fecha_pago": "2026-11-15",
            "monto_bruto": "150000.00",
            "monto_retencion_atp": "0.00",
        },
    )
    assert resp.status_code == 400
    assert resp.context["base_imponible_atp"] == base_imponible
    assert resp.context["aplica_atp"] is True


@pytest.mark.django_db
def test_fn09_reporte_gastos_anio_fuera_lista_y_mes_ant_enero_y_facturacion_400(
    create_actor,
    auth_client,
    monkeypatch,
) -> None:
    """FN-09: selector año consultado, MES_ANT en enero muestra año anterior y Facturación 400."""
    operadora, actor_op = create_actor("op_fn09", ["gastos.decidir"])
    actor_full = Actor(
        subject_id=actor_op.subject_id,
        capabilities=actor_op.capabilities | {"facturacion.consultar_todas"},
    )
    monkeypatch.setattr("gastos.views_comunes.resolve_actor", lambda req: actor_full)
    monkeypatch.setattr("facturacion.views.resolve_actor", lambda req: actor_full)
    client_op = auth_client(operadora)

    resp_anio = client_op.get(reverse("gastos:reporte_cuatrimestral") + "?anio=2021")
    assert resp_anio.status_code == 200
    assert 2021 in resp_anio.context["anios_selector"]
    assert 'value="2021" selected' in resp_anio.content.decode("utf-8")

    # Simular enero 2026 con corte=MES_ANT -> período diciembre 2025
    monkeypatch.setattr(timezone, "localdate", lambda: date(2026, 1, 15))
    resp_ene = client_op.get(
        reverse("gastos:reporte_cuatrimestral") + "?anio=2026&corte=MES_ANT"
    )
    assert resp_ene.status_code == 200
    assert resp_ene.context["anio_periodo"] == 2025
    assert "Acumulado período (2025):" in resp_ene.content.decode("utf-8")

    # ReporteFacturacionView 400 conserva anios, cuatrimestres y trimestres
    resp_fact_400 = client_op.get(reverse("gestion:reporte_facturacion") + "?anio=no_es_anio")
    assert resp_fact_400.status_code == 400
    assert "anios" in resp_fact_400.context
    assert "cuatrimestres" in resp_fact_400.context
    assert "trimestres" in resp_fact_400.context
