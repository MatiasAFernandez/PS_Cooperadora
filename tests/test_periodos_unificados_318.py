"""Pruebas de Issue #318: períodos unificados, filtros avanzados por fecha y reportes."""
# ruff: noqa: F811

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import pytest
from django.test import Client
from django.urls import reverse

from comunes.filtros import FiltroFechaForm
from documentos.models import RevisionDocumento
from facturacion.cobros import registrar_cobro, verificar_cobro
from facturacion.consultas import filtrar_solicitudes
from facturacion.forms import FiltroFacturacionForm
from facturacion.models import SolicitudFacturacion
from facturacion.views import _sanitizar_bandeja as sanitizar_bandeja_facturacion
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from gastos.forms import FiltroEstadoGastoForm
from gastos.models import (
    CentroCosto,
    CierreGasto,
    EstadoSolicitud,
    PagoExterno,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.models_historicos import (
    IndiceIPCMensual,
    LoteImportacionHistorica,
    RegistroGastoHistorico,
)
from gastos.payments import registrar_pago_externo
from gastos.reportes_historicos import contexto_reporte_historico
from gastos.reports import obtener_reporte_cuatrimestral_gastos
from gastos.views_comunes import _sanitizar_bandeja as sanitizar_bandeja_gastos
from gestion.reportes import reporte_facturacion
from identidad.services import Actor
from tests.facturacion.conftest import datos, escenario  # noqa: F401
from tests.facturacion.test_cierre import aceptar, factura, operador, pdf, resolver
from tests.gastos.conftest import (  # noqa: F401
    almacenamiento_temporal,
    auth_client,
    capacidad_registrar_pago,
    create_actor,
    demo_groups,
    enable_local_identity,
    fake_document_provider,
)
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_pagos import pdf_comprobante

pytestmark = pytest.mark.django_db(transaction=True)

SIN_DESBORDE = "document.documentElement.scrollWidth <= document.documentElement.clientWidth"


# ---------------------------------------------------------------------------
# 1. Componente compartido FiltroFechaForm
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("datos", "esperado"),
    [
        ({}, None),
        ({"periodo": ""}, None),
        ({"periodo": "dia", "dia": "2026-04-15"}, (date(2026, 4, 15), date(2026, 4, 16))),
        ({"periodo": "mes", "mes": 12, "anio": 2026}, (date(2026, 12, 1), date(2027, 1, 1))),
        (
            {"periodo": "trimestre", "trimestre": 1, "anio": 2026},
            (date(2026, 1, 1), date(2026, 4, 1)),
        ),
        (
            {"periodo": "trimestre", "trimestre": 2, "anio": 2026},
            (date(2026, 4, 1), date(2026, 7, 1)),
        ),
        (
            {"periodo": "trimestre", "trimestre": 3, "anio": 2026},
            (date(2026, 7, 1), date(2026, 10, 1)),
        ),
        (
            {"periodo": "trimestre", "trimestre": 4, "anio": 2026},
            (date(2026, 10, 1), date(2027, 1, 1)),
        ),
        (
            {"periodo": "cuatrimestre", "cuatrimestre": 1, "anio": 2026},
            (date(2026, 1, 1), date(2026, 5, 1)),
        ),
        (
            {"periodo": "cuatrimestre", "cuatrimestre": 2, "anio": 2026},
            (date(2026, 5, 1), date(2026, 9, 1)),
        ),
        (
            {"periodo": "cuatrimestre", "cuatrimestre": 3, "anio": 2026},
            (date(2026, 9, 1), date(2027, 1, 1)),
        ),
        (
            {"periodo": "semestre", "semestre": 1, "anio": 2026},
            (date(2026, 1, 1), date(2026, 7, 1)),
        ),
        (
            {"periodo": "semestre", "semestre": 2, "anio": 2026},
            (date(2026, 7, 1), date(2027, 1, 1)),
        ),
        ({"periodo": "anio", "anio": 2026}, (date(2026, 1, 1), date(2027, 1, 1))),
        (
            {"periodo": "rango", "fecha_desde": "2026-03-01", "fecha_hasta": "2026-03-31"},
            (date(2026, 3, 1), date(2026, 4, 1)),
        ),
        (
            {"periodo": "rango", "fecha_desde": "2026-06-10", "fecha_hasta": "2026-06-10"},
            (date(2026, 6, 10), date(2026, 6, 11)),
        ),
    ],
)
def test_filtro_fecha_form_todos_los_periodos_validos(datos, esperado):
    form = FiltroFechaForm(datos)
    assert form.is_valid(), form.errors
    assert form.rango_fechas() == esperado


@pytest.mark.parametrize(
    "datos",
    [
        {"periodo": "dia"},
        {"periodo": "dia", "dia": "9999-12-31"},
        {"periodo": "dia", "dia": "no-es-fecha"},
        {"periodo": "mes", "mes": 10},
        {"periodo": "mes", "mes": 13, "anio": 2026},
        {"periodo": "trimestre", "trimestre": 5, "anio": 2026},
        {"periodo": "trimestre", "trimestre": 1},
        {"periodo": "cuatrimestre", "cuatrimestre": 4, "anio": 2026},
        {"periodo": "cuatrimestre", "cuatrimestre": 2},
        {"periodo": "semestre", "semestre": 3, "anio": 2026},
        {"periodo": "semestre", "semestre": 1},
        {"periodo": "anio"},
        {"periodo": "anio", "anio": 9999},
        {"periodo": "rango", "fecha_desde": "2026-05-10", "fecha_hasta": "2026-05-01"},
        {"periodo": "rango", "fecha_desde": "2026-05-10"},
        {"periodo": "rango", "fecha_hasta": "2026-05-10"},
        {"periodo": "rango", "fecha_desde": "2026-05-01", "fecha_hasta": "9999-12-31"},
        {"periodo": "rango", "fecha_desde": "invalida", "fecha_hasta": "2026-05-10"},
        {"periodo": "inexistente"},
    ],
)
def test_filtro_fecha_form_rechaza_entradas_invalidas_sin_500(datos):
    form = FiltroFechaForm(datos)
    assert not form.is_valid()
    assert form.rango_fechas() is None


def test_filtro_fecha_form_limpia_subcampos_inactivos():
    form = FiltroFechaForm(
        {
            "periodo": "semestre",
            "semestre": "2",
            "anio": "2026",
            "dia": "fecha-basura",
            "fecha_desde": "9999-12-31",
            "fecha_hasta": "basura",
            "mes": "99",
        }
    )
    assert form.is_valid(), form.errors
    assert form.rango_fechas() == (date(2026, 7, 1), date(2027, 1, 1))


# ---------------------------------------------------------------------------
# 2. Bandejas /gastos/ y /facturacion/: tipo_fecha, Exists sin duplicados, querystring
# ---------------------------------------------------------------------------


def test_gastos_bandeja_tipo_fecha_y_preservacion_querystring(
    almacenamiento_temporal,
    capacidad_registrar_pago,
    create_actor,
    auth_client,
    fake_document_provider,
    monkeypatch,
):
    solicitante, _ = create_actor("sol_318_g", ["gastos.presentar"])
    operadora, actor_op = create_actor("op_318_g", ["gastos.decidir"])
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
    monkeypatch.setattr("gastos.views_comunes.resolve_actor", lambda req: actor_full)

    # Gasto A: presentado en enero 2026, pagado en mayo 2026, cerrado en septiembre 2026
    g_a = crear_gasto_sintetico(
        concepto="Gasto Alfa 318",
        monto_estimado=Decimal("50000.00"),
        solicitante=solicitante,
        estado=EstadoSolicitud.ACEPTADA,
    )
    SolicitudGasto.objects.filter(pk=g_a.pk).update(
        fecha_creacion=datetime(2026, 1, 15, 14, 0, tzinfo=UTC)
    )
    pago_a = registrar_pago_externo(
        actor=actor_full,
        solicitud_id=g_a.pk,
        monto_bruto="50000.00",
        monto_retencion_atp="0.00",
        fecha_pago="2026-05-20",
        referencia_externa="TRF-318-A",
        referencia_atp="",
        referencia_documental="doc-318-a",
        comprobante_bancario=pdf_comprobante("banco_318_a.pdf"),
        constancia_atp=None,
        document_provider=fake_document_provider(),
    )
    rev_a = RevisionDocumento.objects.create(
        documento=pago_a.comprobante_bancario,
        actor=operadora,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
    )
    with patch(
        "django.utils.timezone.now",
        return_value=datetime(2026, 9, 10, 15, 0, tzinfo=UTC),
    ):
        CierreGasto.objects.create(
            solicitud=g_a,
            actor=operadora,
            pago_version=pago_a.version,
            documento_fiscal=pago_a.comprobante_bancario,
            revision_fiscal=rev_a,
            documento_comprobante_pago=pago_a.comprobante_bancario,
            revision_comprobante_pago=rev_a,
            observacion="Cierre 318",
        )

    # Gasto B: presentado en julio 2026, sin pago ni cierre
    g_b = crear_gasto_sintetico(
        concepto="Gasto Beta 318",
        monto_estimado=Decimal("30000.00"),
        solicitante=solicitante,
        estado=EstadoSolicitud.PRESENTADA,
    )
    SolicitudGasto.objects.filter(pk=g_b.pk).update(
        fecha_creacion=datetime(2026, 7, 10, 14, 0, tzinfo=UTC)
    )

    client = auth_client(operadora)
    url = reverse("gastos:lista")

    # Presentación (T1 2026 -> sólo Gasto A)
    r_pres = client.get(url, {"periodo": "trimestre", "trimestre": "1", "anio": "2026"})
    assert r_pres.status_code == 200
    assert [s.pk for s in r_pres.context["solicitudes"]] == [g_a.pk]

    # Pago (T2 2026 -> sólo Gasto A por fecha_pago=2026-05-20)
    r_pago = client.get(
        url,
        {
            "periodo": "trimestre",
            "trimestre": "2",
            "anio": "2026",
            "tipo_fecha": "pago",
        },
    )
    assert r_pago.status_code == 200
    assert [s.pk for s in r_pago.context["solicitudes"]] == [g_a.pk]

    # Cierre (C3 2026 -> sólo Gasto A por fecha_cierre=2026-09-10)
    r_cierre = client.get(
        url,
        {
            "periodo": "cuatrimestre",
            "cuatrimestre": "3",
            "anio": "2026",
            "tipo_fecha": "cierre",
        },
    )
    assert r_cierre.status_code == 200
    assert [s.pk for s in r_cierre.context["solicitudes"]] == [g_a.pk]

    # Rango de fechas en presentación (Julio 2026 -> sólo Gasto B)
    r_rango = client.get(
        url,
        {
            "periodo": "rango",
            "fecha_desde": "2026-07-01",
            "fecha_hasta": "2026-07-31",
            "tipo_fecha": "presentacion",
        },
    )
    assert r_rango.status_code == 200
    assert [s.pk for s in r_rango.context["solicitudes"]] == [g_b.pk]

    # Preservación de querystring en tabs, paginación y ?bandeja=
    r_preserv = client.get(
        url,
        {
            "periodo": "rango",
            "fecha_desde": "2026-05-01",
            "fecha_hasta": "2026-05-31",
            "tipo_fecha": "pago",
        },
    )
    assert r_preserv.status_code == 200
    tab_atencion_qs = dict(parse_qsl(urlsplit(r_preserv.context["url_tab_atencion"]).query))
    assert tab_atencion_qs == {
        "atencion": "1",
        "tipo_fecha": "pago",
        "periodo": "rango",
        "fecha_desde": "2026-05-01",
        "fecha_hasta": "2026-05-31",
    }
    bandeja_qs = dict(parse_qsl(r_preserv.context["consulta_bandeja"]))
    assert bandeja_qs["tipo_fecha"] == "pago"
    assert bandeja_qs["fecha_desde"] == "2026-05-01"
    assert bandeja_qs["fecha_hasta"] == "2026-05-31"
    pag_qs = dict(parse_qsl(r_preserv.context["filtros_query"]))
    assert pag_qs["tipo_fecha"] == "pago"
    assert pag_qs["periodo"] == "rango"
    assert pag_qs["fecha_desde"] == "2026-05-01"
    assert pag_qs["fecha_hasta"] == "2026-05-31"

    # Sanitización contra open-redirect en gastos
    assert sanitizar_bandeja_gastos("//evil.example/x") == ""
    assert sanitizar_bandeja_gastos("https://evil.example") == ""
    assert sanitizar_bandeja_gastos("periodo=rango&fecha_desde=2026-01-01&evil=1") == (
        "periodo=rango&fecha_desde=2026-01-01"
    )
    assert not FiltroEstadoGastoForm({"tipo_fecha": "invalido"}).is_valid()


def test_facturacion_bandeja_tipo_fecha_exists_sin_duplicados_y_bandeja(escenario, datos):
    def presentar_en(fecha_iso, receptor):
        with patch(
            "facturacion.workflow.timezone.now",
            return_value=datetime.fromisoformat(fecha_iso),
        ):
            return presentar_solicitud_facturacion(
                actor=escenario.actores["a"],
                datos=dict(datos, nombre_receptor=receptor),
                token_presentacion=emitir_token(escenario.actores["a"]),
            )

    s1 = presentar_en("2026-01-10T12:00:00-03:00", "Receptor Uno 318")
    s2 = presentar_en("2026-08-15T12:00:00-03:00", "Receptor Dos 318")

    # s1 tiene 2 comprobantes vigentes en mayo 2026 (Factura + Nota de débito) -> NO debe duplicar
    f1 = factura(escenario, s1, numero=31801, importe="100.25", fecha_emision="2026-05-12")
    nd1 = factura(
        escenario,
        s1,
        tipo="NOTA_DEBITO",
        numero=31802,
        importe="20.00",
        fecha_emision="2026-05-12",
    )
    aceptar(escenario, f1.documento)
    aceptar(escenario, nd1.documento)

    # s1 tiene 2 cobros vigentes en junio 2026 -> NO debe duplicar
    op = operador(escenario)
    for importe_c, op_num in (("60.25", "OP-318-1"), ("60.00", "OP-318-2")):
        c = registrar_cobro(
            actor=escenario.actores["a"],
            numero=s1.pk,
            datos={
                "medio": "NBCH",
                "numero_operacion": op_num,
                "fecha_operacion": "2026-06-18",
                "importe": importe_c,
            },
            archivo=pdf(),
        )
        aceptar(escenario, c.documento)
        verificar_cobro(
            actor=op, numero=s1.pk, cobro_id=c.pk, datos={"resultado": "CONFIRMADO"}
        )

    # s1 se cierra con fecha_hora en noviembre 2026
    with patch(
        "django.utils.timezone.now",
        return_value=datetime(2026, 11, 5, 15, 0, tzinfo=UTC),
    ):
        resolver(escenario, s1)

    qs = SolicitudFacturacion.objects.operativas()

    # Emisión en mayo 2026: s1 aparece EXACTAMENTE 1 vez (Exists sin duplicados)
    form_emision = FiltroFacturacionForm(
        {"periodo": "mes", "mes": "5", "anio": "2026", "tipo_fecha": "emision"}
    )
    res_emision = list(filtrar_solicitudes(qs, form_emision, por_circuito=True))
    assert [s.pk for s in res_emision] == [s1.pk]

    # Cobro en semestre 1 2026: s1 aparece EXACTAMENTE 1 vez (Exists sin duplicados)
    form_cobro = FiltroFacturacionForm(
        {"periodo": "semestre", "semestre": "1", "anio": "2026", "tipo_fecha": "cobro"}
    )
    res_cobro = list(filtrar_solicitudes(qs, form_cobro, por_circuito=True))
    assert [s.pk for s in res_cobro] == [s1.pk]

    # Cierre en T4 2026: sólo s1
    form_cierre = FiltroFacturacionForm(
        {"periodo": "trimestre", "trimestre": "4", "anio": "2026", "tipo_fecha": "cierre"}
    )
    res_cierre = list(filtrar_solicitudes(qs, form_cierre, por_circuito=True))
    assert [s.pk for s in res_cierre] == [s1.pk]

    # Presentación en semestre 2 2026: sólo s2
    form_pres = FiltroFacturacionForm(
        {"periodo": "semestre", "semestre": "2", "anio": "2026", "tipo_fecha": "presentacion"}
    )
    res_pres = list(filtrar_solicitudes(qs, form_pres, por_circuito=True))
    assert [s.pk for s in res_pres] == [s2.pk]

    # Vista HTTP: preserva parámetros en tabs, paginación y ?bandeja=
    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    url = reverse("facturacion:lista")
    resp = cliente.get(
        url,
        {
            "periodo": "rango",
            "fecha_desde": "2026-05-01",
            "fecha_hasta": "2026-05-31",
            "tipo_fecha": "emision",
        },
    )
    assert resp.status_code == 200
    assert [s.pk for s in resp.context["pagina"]] == [s1.pk]
    tab_qs = dict(parse_qsl(urlsplit(resp.context["url_tab_atencion"]).query))
    assert tab_qs == {
        "atencion": "1",
        "tipo_fecha": "emision",
        "periodo": "rango",
        "fecha_desde": "2026-05-01",
        "fecha_hasta": "2026-05-31",
    }
    assert "tipo_fecha=emision" in resp.context["consulta_bandeja"]
    assert "fecha_desde=2026-05-01" in resp.context["consulta_bandeja"]
    pag_fac_qs = dict(parse_qsl(resp.context["filtros_query"]))
    assert pag_fac_qs["tipo_fecha"] == "emision"
    assert pag_fac_qs["periodo"] == "rango"
    assert pag_fac_qs["fecha_desde"] == "2026-05-01"
    assert pag_fac_qs["fecha_hasta"] == "2026-05-31"
    assert sanitizar_bandeja_facturacion("//evil.example") == ""
    assert (
        sanitizar_bandeja_facturacion(
            "tipo_fecha=cobro&periodo=semestre&semestre=1&anio=2026&hack=1"
        )
        == "tipo_fecha=cobro&periodo=semestre&semestre=1&anio=2026"
    )


# ---------------------------------------------------------------------------
# 3. Reportes directivos e históricos
# ---------------------------------------------------------------------------


def test_reporte_ejecucion_gastos_cortes_ampliados_rango_y_techo_queries(
    create_actor, auth_client, django_assert_max_num_queries
):
    solicitante, _ = create_actor("sol_rep318", ["gastos.presentar"])
    directivo, _ = create_actor("dir_rep318", ["gastos.consultar_todas"])
    centro = CentroCosto.objects.create(codigo="CC-318", nombre="Centro 318")

    def crear_mov(fecha_str, monto, flujo=TipoFlujoGasto.COMPRA_DIRECTA):
        f = date.fromisoformat(fecha_str)
        g = crear_gasto_sintetico(
            concepto=f"Mov {fecha_str}",
            monto_estimado=Decimal(monto),
            solicitante=solicitante,
            estado=EstadoSolicitud.ACEPTADA,
            centro_costo=centro,
            tipo_flujo=flujo,
        )
        SolicitudGasto.objects.filter(pk=g.pk).update(
            fecha_creacion=datetime(f.year, f.month, f.day, 15, 0, tzinfo=UTC)
        )
        PagoExterno.objects.create(
            solicitud=g,
            monto_bruto=Decimal(monto),
            monto_retencion_atp=Decimal("0.00"),
            importe=Decimal(monto),
            fecha_pago=f,
            referencia_documental=f"doc-318-{g.pk}",
            huella_idempotencia=f"{g.pk:064x}",
        )

    crear_mov("2026-02-10", "10000.00", TipoFlujoGasto.COMPRA_DIRECTA)
    crear_mov("2026-05-15", "20000.00", TipoFlujoGasto.REINTEGRO)
    crear_mov("2026-08-20", "30000.00", TipoFlujoGasto.COMPRA_DIRECTA)
    crear_mov("2026-11-05", "40000.00", TipoFlujoGasto.REINTEGRO)

    with django_assert_max_num_queries(9):
        rep_t1 = obtener_reporte_cuatrimestral_gastos(2026, corte="T1")
    assert rep_t1.totales.monto_erogado_bruto == Decimal("10000.00")
    assert obtener_reporte_cuatrimestral_gastos(
        2026, corte="T2"
    ).totales.monto_erogado_bruto == Decimal("20000.00")
    assert obtener_reporte_cuatrimestral_gastos(
        2026, corte="T3"
    ).totales.monto_erogado_bruto == Decimal("30000.00")
    assert obtener_reporte_cuatrimestral_gastos(
        2026, corte="T4"
    ).totales.monto_erogado_bruto == Decimal("40000.00")
    assert obtener_reporte_cuatrimestral_gastos(
        2026, corte="S1"
    ).totales.monto_erogado_bruto == Decimal("30000.00")
    assert obtener_reporte_cuatrimestral_gastos(
        2026, corte="S2"
    ).totales.monto_erogado_bruto == Decimal("70000.00")
    assert obtener_reporte_cuatrimestral_gastos(
        2026, corte="MES", mes=8
    ).totales.monto_erogado_bruto == Decimal("30000.00")
    assert obtener_reporte_cuatrimestral_gastos(
        2026, corte="DIA", dia=date(2026, 5, 15)
    ).totales.monto_erogado_bruto == Decimal("20000.00")
    assert obtener_reporte_cuatrimestral_gastos(
        2026,
        corte="RANGO",
        fecha_desde=date(2026, 5, 1),
        fecha_hasta=date(2026, 8, 31),
    ).totales.monto_erogado_bruto == Decimal("50000.00")

    client = auth_client(directivo)
    url = reverse("gastos:reporte_cuatrimestral")
    # Calentar auth y validar techo <= 16 queries con RANGO
    with django_assert_max_num_queries(16):
        resp = client.get(
            url,
            {
                "anio": "2026",
                "corte": "RANGO",
                "fecha_desde": "2026-05-01",
                "fecha_hasta": "2026-08-31",
            },
        )
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "fecha_desde=2026-05-01&amp;fecha_hasta=2026-08-31&amp;modalidad=COMPRA_DIRECTA" in html

    # Rango invertido -> 400 sin 500
    resp_inv = client.get(
        url,
        {"corte": "RANGO", "fecha_desde": "2026-09-01", "fecha_hasta": "2026-05-01"},
    )
    assert resp_inv.status_code == 400
    assert 'role="alert"' in resp_inv.content.decode("utf-8")

    # Solicitante sin permiso -> 403
    assert auth_client(solicitante).get(url, {"corte": "S1"}).status_code == 403


def test_reporte_facturacion_semestre_mes_dia_rango_y_permisos(escenario, datos):
    fechas = [
        "2026-02-05T12:00:00-03:00",
        "2026-04-12T12:00:00-03:00",
        "2026-04-25T12:00:00-03:00",
        "2026-10-10T12:00:00-03:00",
    ]
    for fecha_iso in fechas:
        with patch(
            "facturacion.workflow.timezone.now",
            return_value=datetime.fromisoformat(fecha_iso),
        ):
            presentar_solicitud_facturacion(
                actor=escenario.actores["a"],
                datos=datos,
                token_presentacion=emitir_token(escenario.actores["a"]),
            )

    s1 = reporte_facturacion(2026, semestre=1)
    assert s1["cantidad"] == 3
    assert len(s1["periodos"]) == 6

    s2 = reporte_facturacion(2026, semestre=2)
    assert s2["cantidad"] == 1
    assert len(s2["periodos"]) == 6

    abril = reporte_facturacion(2026, mes=4)
    assert abril["cantidad"] == 2
    assert len(abril["periodos"]) == 4

    dia = reporte_facturacion(2026, dia=date(2026, 4, 12))
    assert dia["cantidad"] == 1
    assert len(dia["periodos"]) == 1

    rango_corto = reporte_facturacion(
        fecha_desde=date(2026, 4, 10), fecha_hasta=date(2026, 4, 14)
    )
    assert rango_corto["cantidad"] == 1
    assert len(rango_corto["periodos"]) == 5

    rango_meses = reporte_facturacion(
        fecha_desde=date(2026, 2, 1), fecha_hasta=date(2026, 5, 31)
    )
    assert rango_meses["cantidad"] == 3
    assert len(rango_meses["periodos"]) == 4

    rango_anios = reporte_facturacion(
        fecha_desde=date(2025, 1, 1), fecha_hasta=date(2026, 12, 31)
    )
    assert rango_anios["cantidad"] == 4
    assert len(rango_anios["periodos"]) == 2

    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    url = reverse("gestion:reporte_facturacion")
    assert cliente.get(url, {"anio": 2026, "semestre": 1}).status_code == 200
    assert cliente.get(url, {"anio": 2026, "mes": 4}).status_code == 200
    assert cliente.get(url, {"dia": "2026-04-12"}).status_code == 200
    assert (
        cliente.get(url, {"fecha_desde": "2026-02-01", "fecha_hasta": "2026-05-31"}).status_code
        == 200
    )

    # Inválidos -> 400
    for params in (
        {"semestre": "3"},
        {"mes": "13"},
        {"dia": "9999-12-31"},
        {"fecha_desde": "2026-06-01", "fecha_hasta": "2026-05-01"},
        {"fecha_desde": "2026-06-01"},
        {"semestre": "1", "mes": "4"},
    ):
        assert cliente.get(url, params).status_code == 400

    # Permisos 403
    cliente.force_login(escenario.usuarios["a"])
    assert cliente.get(url, {"anio": 2026, "semestre": 1}).status_code == 403


def test_reporte_historico_rango_fechas_ipc_correos_y_permisos(create_actor, auth_client):
    solicitante, _ = create_actor("sol_hist318", ["gastos.presentar"])
    directivo, _ = create_actor("dir_hist318", ["gastos.consultar_todas"])
    centro = CentroCosto.objects.create(codigo="CH-318", nombre="Centro Histórico 318")

    lote = LoteImportacionHistorica.objects.create(
        circuito="GASTO",
        nombre_archivo="hist_318.csv",
        sha256_archivo="a" * 64,
        estado=LoteImportacionHistorica.Estado.ACTIVO,
        fecha_minima=date(2024, 1, 10),
        fecha_maxima=date(2024, 6, 30),
        filas_leidas=2,
        filas_importadas=2,
        filas_duplicadas=0,
        filas_error=0,
        importado_por=directivo,
    )
    RegistroGastoHistorico.objects.create(
        lote=lote,
        huella_fila="h1" + "0" * 62,
        fecha=date(2024, 1, 15),
        anio=2024,
        mes=1,
        importe_nominal=Decimal("100.00"),
        centro_costo=centro,
        correo_solicitante="persona.318@example.test",
    )
    RegistroGastoHistorico.objects.create(
        lote=lote,
        huella_fila="h2" + "0" * 62,
        fecha=date(2024, 3, 20),
        anio=2024,
        mes=3,
        importe_nominal=Decimal("200.00"),
        centro_costo=centro,
        correo_solicitante="persona.318@example.test",
    )

    # Solicitud viva en agosto 2024 (después del corte)
    g_vivo = crear_gasto_sintetico(
        concepto="Vivo 318",
        monto_estimado=Decimal("300.00"),
        solicitante=solicitante,
        centro_costo=centro,
        estado=EstadoSolicitud.PRESENTADA,
    )
    SolicitudGasto.objects.filter(pk=g_vivo.pk).update(
        fecha_creacion=datetime(2024, 8, 10, 15, 0, tzinfo=UTC)
    )

    # IPC completo sólo para enero y marzo 2024 (falta agosto)
    IndiceIPCMensual.objects.create(anio=2024, mes=1, indice_nivel=Decimal("50.0000"))
    IndiceIPCMensual.objects.create(anio=2024, mes=3, indice_nivel=Decimal("100.0000"))

    # Rango ene..mar -> IPC completo -> pesos constantes (100*2 + 200*1 = 400)
    rep_ipc = contexto_reporte_historico(
        {"fecha_desde": date(2024, 1, 1), "fecha_hasta": date(2024, 3, 31)}
    )
    assert rep_ipc["moneda"] == "constante"
    assert rep_ipc["fallback_nominal"] is False
    assert rep_ipc["cantidad"] == 2
    assert rep_ipc["total"] == Decimal("400.00")
    assert rep_ipc["correos"][0]["etiqueta"] == "persona.318@example.test"

    # Rango mar..sep -> incluye agosto sin IPC -> fallback nominal (200 + 300 = 500)
    rep_fb = contexto_reporte_historico(
        {"fecha_desde": date(2024, 3, 1), "fecha_hasta": date(2024, 9, 30)}
    )
    assert rep_fb["moneda"] == "nominal"
    assert rep_fb["fallback_nominal"] is True
    assert rep_fb["cantidad"] == 2
    assert rep_fb["total"] == Decimal("500.00")

    url = reverse("gestion:reporte_historico")
    client_dir = auth_client(directivo)
    resp_ok = client_dir.get(url, {"fecha_desde": "2024-01-01", "fecha_hasta": "2024-03-31"})
    assert resp_ok.status_code == 200
    assert resp_ok.context["periodo_rapido"] == "manual"
    assert resp_ok.context["abrir_mas_filtros"] is True

    resp_bad = client_dir.get(url, {"fecha_desde": "2024-09-01", "fecha_hasta": "2024-01-01"})
    assert resp_bad.status_code == 400

    assert auth_client(solicitante).get(url).status_code == 403


# ---------------------------------------------------------------------------
# 4. Playwright Chromium (1280x800, 390x844, teclado, sin JS)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ancho", "alto", "js_enabled"),
    [
        (1280, 800, True),
        (390, 844, True),
        (1280, 800, False),
        (390, 844, False),
    ],
)
def test_navegador_chromium_periodos_bandejas_y_reportes(
    live_server,
    settings,
    escenario,
    datos,
    create_actor,
    auth_client,
    ancho,
    alto,
    js_enabled,
):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    # Operador con permisos en ambos circuitos y reportes (gastos_operacion + facturacion_operacion)
    usuario = escenario.usuarios["o"]
    centro = CentroCosto.objects.create(
        codigo=f"PW318-{ancho}-{int(js_enabled)}", nombre="Centro Navegador 318"
    )
    gasto = crear_gasto_sintetico(
        concepto="Gasto Navegador 318",
        monto_estimado=Decimal("45000.00"),
        solicitante=escenario.usuarios["a"],
        estado=EstadoSolicitud.ACEPTADA,
        centro_costo=centro,
    )
    SolicitudGasto.objects.filter(pk=gasto.pk).update(
        fecha_creacion=datetime(2026, 4, 15, 15, 0, tzinfo=UTC)
    )
    PagoExterno.objects.create(
        solicitud=gasto,
        monto_bruto=Decimal("45000.00"),
        monto_retencion_atp=Decimal("0.00"),
        importe=Decimal("45000.00"),
        fecha_pago=date(2026, 5, 10),
        referencia_documental=f"doc-pw318-{gasto.pk}",
        huella_idempotencia=f"{gasto.pk:064x}",
    )
    with patch(
        "facturacion.workflow.timezone.now",
        return_value=datetime(2026, 4, 15, 12, 0, tzinfo=UTC),
    ):
        presentar_solicitud_facturacion(
            actor=escenario.actores["a"],
            datos=datos,
            token_presentacion=emitir_token(escenario.actores["a"]),
        )

    cliente = auth_client(usuario)
    sesion = settings.SESSION_COOKIE_NAME
    cookie = {"name": sesion, "value": cliente.cookies[sesion].value, "url": live_server.url}

    def _lanzar_chromium(pw):
        for kwargs in (
            {"headless": True},
            {"channel": "chrome", "headless": True},
            {"channel": "msedge", "headless": True},
        ):
            try:
                return pw.chromium.launch(**kwargs)
            except Exception:
                continue
        return pw.chromium.launch(headless=True)

    with sync_playwright() as playwright:
        navegador = _lanzar_chromium(playwright)
        pagina = navegador.new_page(
            viewport={"width": ancho, "height": alto},
            has_touch=ancho == 390,
            java_script_enabled=js_enabled,
        )
        pagina.context.add_cookies([cookie])

        # 1) Bandeja /gastos/: período rango + tipo_fecha pago + preservación en tab
        assert pagina.goto(live_server.url + reverse("gastos:lista")).status == 200
        assert pagina.evaluate(SIN_DESBORDE)

        periodo_sel = pagina.locator("#id_periodo")
        altura_ctrl = periodo_sel.bounding_box()["height"]
        if ancho == 390:
            assert altura_ctrl >= 44
        else:
            assert 32 <= altura_ctrl <= 36

        if js_enabled:
            assert pagina.locator("#id_fecha_desde").is_hidden()
        else:
            assert pagina.locator("#id_fecha_desde").is_visible()

        periodo_sel.select_option("rango")
        assert pagina.locator("#id_fecha_desde").is_visible()
        assert pagina.locator("#id_fecha_hasta").is_visible()
        pagina.locator("#id_fecha_desde").fill("2026-05-01")
        pagina.locator("#id_fecha_hasta").fill("2026-05-31")

        # Abrir Filtros avanzados por teclado (Enter) y elegir tipo_fecha=pago
        summary_av = pagina.locator(".bandeja-avanzados-summary")
        summary_av.focus()
        assert summary_av.evaluate("el => el === document.activeElement")
        pagina.keyboard.press("Enter")
        assert pagina.locator("#id_tipo_fecha").is_visible()
        pagina.locator("#id_tipo_fecha").select_option("pago")

        pagina.locator(".bandeja-btn-filtrar").click()
        pagina.wait_for_url("**/*tipo_fecha=pago*")
        assert "periodo=rango" in pagina.url
        assert "fecha_desde=2026-05-01" in pagina.url
        assert "Gasto Navegador 318" in pagina.locator("[data-bandeja-resultados]").inner_text()
        assert pagina.evaluate(SIN_DESBORDE)

        # Al cambiar de pestaña a Requieren atención se preservan período y tipo_fecha
        tab_atencion = pagina.locator('[data-bandeja-tab="atencion"]')
        if tab_atencion.count():
            href_tab = tab_atencion.get_attribute("href")
            assert "tipo_fecha=pago" in href_tab
            assert "periodo=rango" in href_tab

        # 2) Bandeja /facturacion/: trimestre + tipo_fecha presentacion
        assert pagina.goto(live_server.url + reverse("facturacion:lista")).status == 200
        assert pagina.evaluate(SIN_DESBORDE)
        pagina.locator("#id_periodo").select_option("trimestre")
        pagina.locator("#id_trimestre").select_option("2")
        pagina.locator("#id_anio").fill("2026")
        pagina.locator(".bandeja-btn-filtrar").click()
        pagina.wait_for_url("**/*periodo=trimestre*")
        assert "trimestre=2" in pagina.url
        assert pagina.evaluate(SIN_DESBORDE)

        # 3) Reporte Ejecución de Gastos (RANGO)
        assert (
            pagina.goto(
                live_server.url
                + reverse("gastos:reporte_cuatrimestral")
                + "?anio=2026&corte=RANGO&fecha_desde=2026-05-01&fecha_hasta=2026-05-31"
            ).status
            == 200
        )
        assert pagina.evaluate(SIN_DESBORDE)
        assert "Rango personalizado" in pagina.locator("#periodSummaryTxt").inner_text()

        # 4) Reporte Facturación (semestre + rango)
        assert (
            pagina.goto(
                live_server.url
                + reverse("gestion:reporte_facturacion")
                + "?anio=2026&semestre=1"
            ).status
            == 200
        )
        assert pagina.evaluate(SIN_DESBORDE)
        assert "1° semestre 2026" in pagina.locator(".control-meta").inner_text()

        # 5) Reporte Histórico de Gastos (fecha_desde / fecha_hasta)
        assert (
            pagina.goto(
                live_server.url
                + reverse("gestion:reporte_historico")
                + "?fecha_desde=2026-01-01&fecha_hasta=2026-12-31"
            ).status
            == 200
        )
        assert pagina.evaluate(SIN_DESBORDE)
        assert pagina.locator("#id_fecha_desde").is_visible()

        navegador.close()
