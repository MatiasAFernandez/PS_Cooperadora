"""Pruebas exhaustivas de Issue #298: plazos configurables de rendición y recordatorio en Gastos."""

from __future__ import annotations

import os
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.urls import reverse

from comunes.models import Circuito
from gastos.models import (
    CambioPlazosRendicionGastos,
    ConfiguracionPlazosRendicionGastos,
    EstadoSolicitud,
    PagoExterno,
    RecordatorioDeudaEnviado,
    TipoFlujoGasto,
)
from gastos.payments import rectificar_pago_externo, registrar_pago_externo
from gastos.recordatorios_deuda import ejecutar_recordatorios_deuda
from gastos.services import (
    PlazosRendicionGastos,
    calcular_vencimiento_rendicion,
    cambiar_plazos_rendicion_gastos,
    evaluar_mora_gastos_en_lote,
    obtener_deuda_documental_por_titular,
    plazos_rendicion_gastos,
    verificar_deuda_documental_solicitante,
)
from identidad.bloqueos_presentacion import permiso_para_actor
from identidad.services import Actor, actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import activar_identidad_local, asegurar_cuenta_local
from tests.soporte_pagos import pdf_comprobante

User = get_user_model()


def _cliente_autenticado(user: Any, *, enforce_csrf_checks: bool = False) -> Client:
    client = Client(enforce_csrf_checks=enforce_csrf_checks)
    client.force_login(user)
    return client


def _crear_configurador(create_actor: Any, username: str) -> tuple[Any, Any]:
    user, _ = create_actor(username, [])
    grupo_cfg, _ = Group.objects.get_or_create(name="gestion_configuracion")
    user.groups.add(grupo_cfg)
    return user, actor_para_usuario(user)


def _actor_pagador_completo(create_actor: Any, username: str) -> tuple[Any, Actor]:
    user, base_actor = create_actor(username, ["gastos.decidir"])
    actor_full = Actor(
        subject_id=base_actor.subject_id,
        capabilities=base_actor.capabilities
        | {
            "gastos.registrar_pago",
            "gastos.consultar_todas",
            "documentos.incorporar",
            "documentos.consultar_metadatos",
            "documentos.recuperar_contenido",
        },
    )
    return user, actor_full


def _registrar_compra_directa_pagada(
    *,
    solicitante: Any,
    pagador_actor: Actor,
    fake_document_provider: Any,
    concepto: str,
    fecha_pago: str,
    monto_bruto: str = "40000.00",
) -> tuple[Any, PagoExterno]:
    solicitud = crear_gasto_sintetico(
        concepto=concepto,
        monto_estimado=Decimal(monto_bruto),
        unidad_requirente="",
        solicitante=solicitante,
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    pago = registrar_pago_externo(
        actor=pagador_actor,
        solicitud_id=solicitud.pk,
        monto_bruto=monto_bruto,
        monto_retencion_atp="0.00",
        fecha_pago=fecha_pago,
        referencia_externa=f"TRF-{uuid.uuid4().hex[:8].upper()}",
        referencia_documental=f"doc-respaldo-{uuid.uuid4().hex[:8]}",
        comprobante_bancario=pdf_comprobante(f"comprobante_{uuid.uuid4().hex[:6]}.pdf"),
        document_provider=fake_document_provider(),
    )
    return solicitud, pago


# ---------------------------------------------------------------------------
# 1. Migración 0023 ida y vuelta + backfill + CheckConstraints SQL
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_migracion_0023_ida_y_vuelta_y_backfill_pagos_preexistentes() -> None:
    """Migra 0023 -> 0022 -> 0023 en PostgreSQL y congela pagos previos con 15/7/15/3."""
    mig_previa = [("gastos", "0022_indices_rendimiento_gastos")]
    mig_nueva = [("gastos", "0023_plazos_rendicion_configurables")]

    executor = MigrationExecutor(connection)
    finales = executor.loader.graph.leaf_nodes()
    executor.migrate(mig_previa)
    try:
        executor.loader.build_graph()
        old_apps = executor.loader.project_state(mig_previa).apps
        OldUser = old_apps.get_model("auth", "User")
        OldTramiteBase = old_apps.get_model("comunes", "TramiteBase")
        OldSolicitud = old_apps.get_model("gastos", "SolicitudGasto")
        OldPago = old_apps.get_model("gastos", "PagoExterno")

        user = OldUser.objects.create(username="sol_mig_0023", email="mig23@example.invalid")
        tb_ordinario = OldTramiteBase.objects.create(
            circuito="GASTO",
            numero_publico=990231,
            solicitante_actor_id=str(user.pk),
            centro_costo_codigo="cc-mig",
        )
        sol_ordinario = OldSolicitud.objects.create(
            id=990231,
            tramite_base=tb_ordinario,
            concepto="Pago previo ordinario",
            monto_estimado=Decimal("10000.00"),
            solicitante=user,
            estado="aceptada",
            tipo_flujo="COMPRA_DIRECTA",
            version=1,
        )
        pago_ord = OldPago.objects.create(
            solicitud=sol_ordinario,
            importe=Decimal("10000.00"),
            monto_bruto=Decimal("10000.00"),
            monto_retencion_atp=Decimal("0.00"),
            moneda="ARS",
            fecha_pago=date(2026, 10, 10),
            referencia_externa="TRF-MIG-ORD",
            referencia_documental="doc-mig-ord",
            huella_idempotencia="a" * 64,
            version=1,
        )

        tb_fin_mes = OldTramiteBase.objects.create(
            circuito="GASTO",
            numero_publico=990232,
            solicitante_actor_id=str(user.pk),
            centro_costo_codigo="cc-mig",
        )
        sol_fin_mes = OldSolicitud.objects.create(
            id=990232,
            tramite_base=tb_fin_mes,
            concepto="Pago previo fin de mes",
            monto_estimado=Decimal("15000.00"),
            solicitante=user,
            estado="aceptada",
            tipo_flujo="COMPRA_DIRECTA",
            version=1,
        )
        pago_fin = OldPago.objects.create(
            solicitud=sol_fin_mes,
            importe=Decimal("15000.00"),
            monto_bruto=Decimal("15000.00"),
            monto_retencion_atp=Decimal("0.00"),
            moneda="ARS",
            fecha_pago=date(2026, 10, 25),
            referencia_externa="TRF-MIG-FIN",
            referencia_documental="doc-mig-fin",
            huella_idempotencia="b" * 64,
            version=1,
        )
        MigrationExecutor(connection).migrate(mig_nueva)
    finally:
        MigrationExecutor(connection).migrate(finales)

    pago_ord_post = PagoExterno.objects.get(pk=pago_ord.pk)
    assert (
        pago_ord_post.rendicion_dias_gracia,
        pago_ord_post.rendicion_ultimos_dias_mes,
        pago_ord_post.rendicion_dia_mes_siguiente,
        pago_ord_post.rendicion_dias_recordatorio,
        pago_ord_post.fecha_vencimiento_rendicion,
    ) == (15, 7, 15, 3, date(2026, 10, 25))

    pago_fin_post = PagoExterno.objects.get(pk=pago_fin.pk)
    assert (
        pago_fin_post.rendicion_dias_gracia,
        pago_fin_post.rendicion_ultimos_dias_mes,
        pago_fin_post.rendicion_dia_mes_siguiente,
        pago_fin_post.rendicion_dias_recordatorio,
        pago_fin_post.fecha_vencimiento_rendicion,
    ) == (15, 7, 15, 3, date(2026, 11, 15))


@pytest.mark.django_db
def test_check_constraints_sql_configuracion_y_snapshot_pago(create_actor: Any) -> None:
    """PostgreSQL rechaza con IntegrityError rangos inválidos, snapshot parcial y fecha < pago."""
    base_cfg = {
        "pk": 1,
        "dias_gracia": 15,
        "ultimos_dias_mes": 7,
        "dia_mes_siguiente": 15,
        "dias_recordatorio": 3,
    }
    casos_config_invalidos = [
        {**base_cfg, "pk": 2},
        {**base_cfg, "dias_gracia": 0},
        {**base_cfg, "dias_gracia": 366},
        {**base_cfg, "ultimos_dias_mes": 0},
        {**base_cfg, "ultimos_dias_mes": 29},
        {**base_cfg, "dia_mes_siguiente": 0},
        {**base_cfg, "dia_mes_siguiente": 29},
        {**base_cfg, "dias_recordatorio": 0},
        {**base_cfg, "dias_recordatorio": 31},
    ]
    for kwargs in casos_config_invalidos:
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                ConfiguracionPlazosRendicionGastos.objects.create(**kwargs)

    solicitante, _ = create_actor("sol_check_298", ["gastos.presentar"])

    def _crear_pago_raw(**extra: Any) -> PagoExterno:
        sol = crear_gasto_sintetico(
            solicitante=solicitante,
            concepto=f"Check SQL {uuid.uuid4().hex[:6]}",
            monto_estimado=Decimal("12000.00"),
            estado=EstadoSolicitud.ACEPTADA,
        )
        return PagoExterno.objects.create(
            solicitud=sol,
            importe=Decimal("12000.00"),
            monto_bruto=Decimal("12000.00"),
            monto_retencion_atp=Decimal("0.00"),
            moneda="ARS",
            fecha_pago=date(2026, 10, 15),
            referencia_externa="TRF-CHK",
            referencia_documental=f"doc-chk-{uuid.uuid4().hex[:6]}",
            huella_idempotencia=uuid.uuid4().hex + uuid.uuid4().hex,
            **extra,
        )

    # Todos nulos: permitido para fixtures legados
    pago_legado = _crear_pago_raw()
    assert pago_legado.fecha_vencimiento_rendicion is None

    # Todos completos y válidos: permitido
    pago_ok = _crear_pago_raw(
        rendicion_dias_gracia=15,
        rendicion_ultimos_dias_mes=7,
        rendicion_dia_mes_siguiente=15,
        rendicion_dias_recordatorio=3,
        fecha_vencimiento_rendicion=date(2026, 10, 30),
    )
    assert pago_ok.fecha_vencimiento_rendicion == date(2026, 10, 30)

    casos_pago_invalidos = [
        # Snapshot parcial (sólo un campo no nulo)
        {"rendicion_dias_gracia": 15},
        {"fecha_vencimiento_rendicion": date(2026, 10, 30)},
        # Snapshot parcial (falta fecha_vencimiento_rendicion)
        {
            "rendicion_dias_gracia": 15,
            "rendicion_ultimos_dias_mes": 7,
            "rendicion_dia_mes_siguiente": 15,
            "rendicion_dias_recordatorio": 3,
        },
        # Rangos inválidos
        {
            "rendicion_dias_gracia": 366,
            "rendicion_ultimos_dias_mes": 7,
            "rendicion_dia_mes_siguiente": 15,
            "rendicion_dias_recordatorio": 3,
            "fecha_vencimiento_rendicion": date(2026, 10, 30),
        },
        {
            "rendicion_dias_gracia": 15,
            "rendicion_ultimos_dias_mes": 29,
            "rendicion_dia_mes_siguiente": 15,
            "rendicion_dias_recordatorio": 3,
            "fecha_vencimiento_rendicion": date(2026, 10, 30),
        },
        {
            "rendicion_dias_gracia": 15,
            "rendicion_ultimos_dias_mes": 7,
            "rendicion_dia_mes_siguiente": 29,
            "rendicion_dias_recordatorio": 3,
            "fecha_vencimiento_rendicion": date(2026, 10, 30),
        },
        {
            "rendicion_dias_gracia": 15,
            "rendicion_ultimos_dias_mes": 7,
            "rendicion_dia_mes_siguiente": 15,
            "rendicion_dias_recordatorio": 31,
            "fecha_vencimiento_rendicion": date(2026, 10, 30),
        },
        # fecha_vencimiento_rendicion < fecha_pago
        {
            "rendicion_dias_gracia": 15,
            "rendicion_ultimos_dias_mes": 7,
            "rendicion_dia_mes_siguiente": 15,
            "rendicion_dias_recordatorio": 3,
            "fecha_vencimiento_rendicion": date(2026, 10, 14),
        },
    ]
    for extra in casos_pago_invalidos:
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                _crear_pago_raw(**extra)


# ---------------------------------------------------------------------------
# 2. Permisos, CSRF, validación, auditoría, historial paginado y regla más favorable
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_permisos_csrf_validacion_auditoria_y_paginacion_plazos(create_actor: Any) -> None:
    """Cubre servicio + UI HTTP (403, CSRF, 400, sin cambios, auditoría y paginación)."""
    operador, op_actor = create_actor("op_plazos_298", ["gastos.decidir"])
    url_config = reverse("gestion:configuracion", args=["GASTO"])
    url_parametros = f"{url_config}?seccion=parametros"

    # Servicio sin permiso -> PermissionDenied
    with pytest.raises(PermissionDenied):
        cambiar_plazos_rendicion_gastos(
            op_actor,
            dias_gracia=20,
            ultimos_dias_mes=5,
            dia_mes_siguiente=18,
            dias_recordatorio=5,
        )

    client = _cliente_autenticado(operador)
    # HTTP POST sin gestion.configurar -> 403
    assert (
        client.post(
            url_config,
            {
                "action": "actualizar_plazos_rendicion_gastos",
                "dias_gracia": "20",
                "ultimos_dias_mes": "5",
                "dia_mes_siguiente": "18",
                "dias_recordatorio": "5",
            },
        ).status_code
        == 403
    )

    # Conceder gestion.configurar
    grupo_cfg, _ = Group.objects.get_or_create(name="gestion_configuracion")
    operador.groups.add(grupo_cfg)
    admin_actor = actor_para_usuario(operador)

    # Servicio rechaza tipos/rangos inválidos (incluye bool)
    base_srv = {
        "dias_gracia": 15,
        "ultimos_dias_mes": 7,
        "dia_mes_siguiente": 15,
        "dias_recordatorio": 3,
    }
    for bad_kwargs in (
        {**base_srv, "dias_gracia": True},
        {**base_srv, "dias_gracia": 0},
        {**base_srv, "dias_gracia": 366},
        {**base_srv, "ultimos_dias_mes": 29},
        {**base_srv, "dia_mes_siguiente": 29},
        {**base_srv, "dias_recordatorio": 31},
    ):
        with pytest.raises(ValidationError):
            cambiar_plazos_rendicion_gastos(admin_actor, **bad_kwargs)

    # GET inicial muestra defaults 15/7/15/3 y nota de pagos nuevos + fecha más favorable
    resp_get = client.get(url_config, {"seccion": "parametros"})
    assert resp_get.status_code == 200
    html_get = resp_get.content.decode("utf-8")
    assert 'id="plazos-rendicion-gastos"' in html_get
    assert "Plazos de rendición y recordatorio — Gastos" in html_get
    assert "15 d · últimos 7 d → día 15 · aviso 3 d" in html_get
    assert "pagos nuevos" in html_get
    assert "fecha más favorable" in html_get
    assert 'value="actualizar_plazos_rendicion_gastos"' in html_get

    # CSRF obligatorio en POST
    csrf_client = _cliente_autenticado(operador, enforce_csrf_checks=True)
    assert (
        csrf_client.post(
            url_config,
            {
                "action": "actualizar_plazos_rendicion_gastos",
                "dias_gracia": "20",
                "ultimos_dias_mes": "5",
                "dia_mes_siguiente": "18",
                "dias_recordatorio": "5",
            },
        ).status_code
        == 403
    )

    # POST inválido -> HTTP 400 conservando valores y aria-invalid="true"
    resp_400 = client.post(
        url_config,
        {
            "action": "actualizar_plazos_rendicion_gastos",
            "dias_gracia": "400",
            "ultimos_dias_mes": "0",
            "dia_mes_siguiente": "29",
            "dias_recordatorio": "31",
        },
    )
    assert resp_400.status_code == 400
    html_400 = resp_400.content.decode("utf-8")
    assert 'aria-invalid="true"' in html_400
    assert 'value="400"' in html_400
    assert 'value="29"' in html_400
    assert 'value="31"' in html_400
    assert not ConfiguracionPlazosRendicionGastos.objects.exists()

    # Guardado sin cambios -> 302 con mensaje informativo y sin filas de auditoría
    resp_igual = client.post(
        url_config,
        {
            "action": "actualizar_plazos_rendicion_gastos",
            "dias_gracia": "15",
            "ultimos_dias_mes": "7",
            "dia_mes_siguiente": "15",
            "dias_recordatorio": "3",
        },
        follow=True,
    )
    assert resp_igual.status_code == 200
    assert "No hubo cambios en los plazos" in resp_igual.content.decode("utf-8")
    assert CambioPlazosRendicionGastos.objects.count() == 0

    # Guardado con cambio real -> PRG a #plazos-rendicion-gastos + auditoría
    resp_ok = client.post(
        url_config,
        {
            "action": "actualizar_plazos_rendicion_gastos",
            "dias_gracia": "25",
            "ultimos_dias_mes": "5",
            "dia_mes_siguiente": "20",
            "dias_recordatorio": "7",
        },
    )
    assert resp_ok.status_code == 302
    assert resp_ok.url == f"{url_parametros}#plazos-rendicion-gastos"
    assert plazos_rendicion_gastos() == PlazosRendicionGastos(25, 5, 20, 7)
    assert CambioPlazosRendicionGastos.objects.count() == 1
    cambio = CambioPlazosRendicionGastos.objects.get()
    assert cambio.autor_id == operador.pk
    assert (
        cambio.dias_gracia_anterior,
        cambio.ultimos_dias_mes_anterior,
        cambio.dia_mes_siguiente_anterior,
        cambio.dias_recordatorio_anterior,
    ) == (15, 7, 15, 3)
    assert (
        cambio.dias_gracia_nuevo,
        cambio.ultimos_dias_mes_nuevo,
        cambio.dia_mes_siguiente_nuevo,
        cambio.dias_recordatorio_nuevo,
    ) == (25, 5, 20, 7)

    # Generar 11 cambios adicionales (total 12) para verificar paginación plazos_gastos_page
    for idx in range(1, 12):
        assert (
            cambiar_plazos_rendicion_gastos(
                admin_actor,
                dias_gracia=25 + idx,
                ultimos_dias_mes=5,
                dia_mes_siguiente=20,
                dias_recordatorio=7,
            )
            is True
        )
    assert CambioPlazosRendicionGastos.objects.count() == 12

    p1 = client.get(url_config, {"seccion": "parametros"})
    assert p1.status_code == 200
    assert len(p1.context["historial_plazos_gastos"]) == 10
    assert "siguiente" in p1.context["enlaces_plazos_gastos"]
    assert p1.context["abrir_historial_plazos_gastos"] is False

    p2 = client.get(url_config, {"seccion": "parametros", "plazos_gastos_page": "2"})
    assert p2.status_code == 200
    assert len(p2.context["historial_plazos_gastos"]) == 2
    assert "anterior" in p2.context["enlaces_plazos_gastos"]
    assert p2.context["abrir_historial_plazos_gastos"] is True
    assert "#plazos-rendicion-gastos" in p2.content.decode("utf-8")


@pytest.mark.django_db
def test_regla_fecha_mas_favorable_desde_bd(create_actor: Any) -> None:
    """Comprueba plazo general > día del mes siguiente y viceversa usando config en BD."""
    _, admin_actor = _crear_configurador(create_actor, "admin_favorable_298")

    # Plazo general (25d) > día mes siguiente (10): 2026-10-29 + 25 = 2026-11-23 > 2026-11-10
    cambiar_plazos_rendicion_gastos(
        admin_actor,
        dias_gracia=25,
        ultimos_dias_mes=5,
        dia_mes_siguiente=10,
        dias_recordatorio=4,
    )
    plazos_1 = plazos_rendicion_gastos()
    assert calcular_vencimiento_rendicion(date(2026, 10, 29), plazos_1) == date(2026, 11, 23)
    # Fuera de ventana de últimos 5 días (31 - 5 = 26 -> día 26 no entra)
    assert calcular_vencimiento_rendicion(date(2026, 10, 26), plazos_1) == date(2026, 11, 20)

    # Día mes siguiente (25) > plazo general (10d): 2026-10-29 + 10 = 2026-11-08 < 2026-11-25
    cambiar_plazos_rendicion_gastos(
        admin_actor,
        dias_gracia=10,
        ultimos_dias_mes=7,
        dia_mes_siguiente=25,
        dias_recordatorio=2,
    )
    plazos_2 = plazos_rendicion_gastos()
    assert calcular_vencimiento_rendicion(date(2026, 10, 29), plazos_2) == date(2026, 11, 25)
    # Fuera de ventana de últimos 7 días (31 - 7 = 24 -> día 24 no entra)
    assert calcular_vencimiento_rendicion(date(2026, 10, 24), plazos_2) == date(2026, 11, 3)


# ---------------------------------------------------------------------------
# 3. Escenario clave: pagos antes y después del cambio, rectificación e inmutabilidad
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_pagos_antes_y_despues_de_cambiar_configuracion_mora_y_recordatorios(
    almacenamiento_temporal: Any,
    create_actor: Any,
    fake_document_provider: Any,
    settings: Any,
    django_assert_num_queries: Any,
) -> None:
    """Pago A conserva 15/7/15/3 y Pago B aplica 25/5/20/7 en mora, lote y recordatorios."""
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.GASTOS_RENDICION_DIAS_GRACIA = 15
    settings.GASTOS_RENDICION_ULTIMOS_DIAS_MES = 7
    settings.GASTOS_RENDICION_DIA_MES_SIGUIENTE = 15
    settings.GASTOS_RENDICION_RECORDATORIO_DIAS = 3

    _, admin_actor = _crear_configurador(create_actor, "admin_ab_298")
    _, pagador_actor = _actor_pagador_completo(create_actor, "pagador_ab_298")
    sol_a, actor_a = create_actor(
        "sol_pago_a_298", ["gastos.presentar"], email="titular.a@frre.utn.test"
    )
    sol_b, actor_b = create_actor(
        "sol_pago_b_298", ["gastos.presentar"], email="titular.b@frre.utn.test"
    )

    # Pago A bajo 15/7/15/3 (2026-10-26 cae en últimos 7d de oct -> vence 2026-11-15, aviso 3d)
    gasto_a, pago_a = _registrar_compra_directa_pagada(
        solicitante=sol_a,
        pagador_actor=pagador_actor,
        fake_document_provider=fake_document_provider,
        concepto="Compra A bajo 15/7/15/3",
        fecha_pago="2026-10-26",
    )
    assert (
        pago_a.rendicion_dias_gracia,
        pago_a.rendicion_ultimos_dias_mes,
        pago_a.rendicion_dia_mes_siguiente,
        pago_a.rendicion_dias_recordatorio,
        pago_a.fecha_vencimiento_rendicion,
    ) == (15, 7, 15, 3, date(2026, 11, 15))

    # Cooperadora cambia la configuración a 25/5/20/7
    assert (
        cambiar_plazos_rendicion_gastos(
            admin_actor,
            dias_gracia=25,
            ultimos_dias_mes=5,
            dia_mes_siguiente=20,
            dias_recordatorio=7,
        )
        is True
    )

    # Pago B bajo 25/5/20/7 con misma fecha 2026-10-26 (fuera de últimos 5d -> 2026-11-20, aviso 7d)
    gasto_b, pago_b = _registrar_compra_directa_pagada(
        solicitante=sol_b,
        pagador_actor=pagador_actor,
        fake_document_provider=fake_document_provider,
        concepto="Compra B bajo 25/5/20/7",
        fecha_pago="2026-10-26",
    )
    assert (
        pago_b.rendicion_dias_gracia,
        pago_b.rendicion_ultimos_dias_mes,
        pago_b.rendicion_dia_mes_siguiente,
        pago_b.rendicion_dias_recordatorio,
        pago_b.fecha_vencimiento_rendicion,
    ) == (25, 5, 20, 7, date(2026, 11, 20))

    # 1) verificar_deuda_documental_solicitante al 2026-11-16 (A vencida, B en plazo) en 1 query
    fecha_eval = date(2026, 11, 16)
    with django_assert_num_queries(1):
        res_a = verificar_deuda_documental_solicitante(actor_a, fecha_referencia=fecha_eval)
    with django_assert_num_queries(1):
        res_b = verificar_deuda_documental_solicitante(actor_b, fecha_referencia=fecha_eval)

    assert res_a.solicitudes_pendientes[0].fecha_vencimiento == date(2026, 11, 15)
    assert res_a.total_en_mora == 1
    assert res_b.solicitudes_pendientes[0].fecha_vencimiento == date(2026, 11, 20)
    assert res_b.total_en_mora == 0

    # 2) evaluar_mora_gastos_en_lote con limite_mora=0: bloquea A, no bloquea B, sin query extra
    permisos = {
        sol_a.pk: permiso_para_actor(actor_a, Circuito.GASTO),
        sol_b.pk: permiso_para_actor(actor_b, Circuito.GASTO),
    }
    # Con límite explícito y pagos con snapshot: 1 sola query (0 queries a ConfiguracionPlazos)
    with django_assert_num_queries(1):
        lote = evaluar_mora_gastos_en_lote(
            permisos, fecha_referencia=fecha_eval, limite_mora=0
        )
    assert lote[sol_a.pk][0] is not None
    assert lote[sol_b.pk][0] is None

    # 3) obtener_deuda_documental_por_titular al 2026-11-16: A primero (vencida), B segundo
    with django_assert_num_queries(1):
        por_titular = obtener_deuda_documental_por_titular(fecha_referencia=fecha_eval)
    assert [t.titular_id for t in por_titular] == [sol_a.pk, sol_b.pk]
    assert por_titular[0].tramites[0].fecha_vencimiento == date(2026, 11, 15)
    assert por_titular[0].tramites[0].en_mora is True
    assert por_titular[1].tramites[0].fecha_vencimiento == date(2026, 11, 20)
    assert por_titular[1].tramites[0].en_mora is False

    # 4) Recordatorios: el 2026-11-13 faltan 2d para A (<=3, hito 3) y 7d para B (<=7, hito 7)
    #    Primero probamos el 2026-11-11: faltan 4d para A (>3 -> NO dispara) y 9d para B (>7 -> NO)
    res_11 = ejecutar_recordatorios_deuda(fecha_referencia=date(2026, 11, 11))
    assert res_11.candidatos == 0
    assert res_11.enviados == 0

    # El 2026-11-13: A dispara con su hito 3 y B dispara con su hito 7
    res_13 = ejecutar_recordatorios_deuda(fecha_referencia=date(2026, 11, 13))
    assert res_13.candidatos == 2
    assert res_13.enviados == 2
    assert RecordatorioDeudaEnviado.objects.filter(solicitud=gasto_a, dias_antes=3).exists()
    assert RecordatorioDeudaEnviado.objects.filter(solicitud=gasto_b, dias_antes=7).exists()
    assert len(mail.outbox) == 2

    # Override explícito (--dias-antes 10) conserva ventana 10 pero usa cada vencimiento congelado
    res_override = ejecutar_recordatorios_deuda(
        dias_anticipacion=10, fecha_referencia=date(2026, 11, 13)
    )
    assert res_override.dias_anticipacion == 10
    assert res_override.enviados == 2
    assert RecordatorioDeudaEnviado.objects.filter(solicitud=gasto_a, dias_antes=10).exists()
    assert RecordatorioDeudaEnviado.objects.filter(solicitud=gasto_b, dias_antes=10).exists()


@pytest.mark.django_db(transaction=True)
def test_rectificar_fecha_pago_recalcula_con_reglas_congeladas_del_propio_pago(
    almacenamiento_temporal: Any,
    create_actor: Any,
    fake_document_provider: Any,
) -> None:
    """Al rectificar fecha_pago de Pago A tras cambio global, usa 15/7/15/3 de A y no 25/5/20/7."""
    _, admin_actor = _crear_configurador(create_actor, "admin_rect_298")
    _, pagador_actor = _actor_pagador_completo(create_actor, "pagador_rect_298")
    sol_user, _ = create_actor("sol_rect_298", ["gastos.presentar"])

    gasto_a, pago_a = _registrar_compra_directa_pagada(
        solicitante=sol_user,
        pagador_actor=pagador_actor,
        fake_document_provider=fake_document_provider,
        concepto="Compra A para rectificación",
        fecha_pago="2026-10-26",
    )
    assert pago_a.fecha_vencimiento_rendicion == date(2026, 11, 15)

    # Cambiar configuración global a 25/5/20/7
    cambiar_plazos_rendicion_gastos(
        admin_actor,
        dias_gracia=25,
        ultimos_dias_mes=5,
        dia_mes_siguiente=20,
        dias_recordatorio=7,
    )

    # Rectificar fecha_pago de A a 2026-10-10 -> 2026-10-10 + 15d = 2026-10-25 (no +25d)
    pago_rect_1 = rectificar_pago_externo(
        actor=pagador_actor,
        solicitud_id=gasto_a.pk,
        version_esperada=pago_a.version,
        motivo="Corrección de fecha real de transferencia",
        fecha_pago="2026-10-10",
        monto_bruto="40000.00",
        monto_retencion_atp="0.00",
        referencia_externa=pago_a.referencia_externa,
    )
    assert pago_rect_1.fecha_vencimiento_rendicion == date(2026, 10, 25)
    assert (
        pago_rect_1.rendicion_dias_gracia,
        pago_rect_1.rendicion_ultimos_dias_mes,
        pago_rect_1.rendicion_dia_mes_siguiente,
        pago_rect_1.rendicion_dias_recordatorio,
    ) == (15, 7, 15, 3)

    # Rectificar a 2026-10-25 (entra en últimos 7d congelados, fuera de últimos 5d globales)
    pago_rect_2 = rectificar_pago_externo(
        actor=pagador_actor,
        solicitud_id=gasto_a.pk,
        version_esperada=pago_rect_1.version,
        motivo="Nueva corrección de fecha según extracto",
        fecha_pago="2026-10-25",
        monto_bruto="40000.00",
        monto_retencion_atp="0.00",
        referencia_externa=pago_a.referencia_externa,
    )
    assert pago_rect_2.fecha_vencimiento_rendicion == date(2026, 11, 15)


@pytest.mark.django_db(transaction=True)
def test_inmutabilidad_cuatro_reglas_congeladas_en_update_bulk_update_y_save(
    almacenamiento_temporal: Any,
    create_actor: Any,
    fake_document_provider: Any,
) -> None:
    """Impide sobrescribir cualquiera de las 4 reglas congeladas una vez fijadas."""
    _, pagador_actor = _actor_pagador_completo(create_actor, "pagador_inmut_298")
    sol_user, _ = create_actor("sol_inmut_298", ["gastos.presentar"])

    _, pago = _registrar_compra_directa_pagada(
        solicitante=sol_user,
        pagador_actor=pagador_actor,
        fake_document_provider=fake_document_provider,
        concepto="Compra inmutable #298",
        fecha_pago="2026-10-15",
    )

    for campo, nuevo_val in (
        ("rendicion_dias_gracia", 30),
        ("rendicion_ultimos_dias_mes", 4),
        ("rendicion_dia_mes_siguiente", 22),
        ("rendicion_dias_recordatorio", 9),
    ):
        with pytest.raises(IntegrityError):
            PagoExterno.objects.filter(pk=pago.pk).update(**{campo: nuevo_val})

        pago_fresh = PagoExterno.objects.get(pk=pago.pk)
        setattr(pago_fresh, campo, nuevo_val)
        with pytest.raises(IntegrityError):
            PagoExterno.objects.bulk_update([pago_fresh], [campo])

        with pytest.raises(IntegrityError):
            pago_fresh.save()

        with pytest.raises(ValidationError):
            pago_fresh.clean()


# ---------------------------------------------------------------------------
# 4. Prueba E2E de navegador Chromium headless (1280×800, 390×844, teclado y sin JS)
# ---------------------------------------------------------------------------


def _lanzar_navegador(p: Any) -> Any:
    exe = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", "").strip()
    if exe:
        return p.chromium.launch(executable_path=exe, headless=True)
    for kwargs in (
        {"headless": True},
        {"channel": "chrome", "headless": True},
        {"channel": "msedge", "headless": True},
    ):
        try:
            return p.chromium.launch(**kwargs)
        except Exception:
            continue
    return p.chromium.launch(headless=True)


def _crear_contexto(
    browser: Any,
    live_server: Any,
    session_id: str,
    *,
    width: int,
    height: int,
    color_scheme: str = "light",
    java_script_enabled: bool = True,
) -> Any:
    host = live_server.url.split("://")[1].split(":")[0]
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=color_scheme,
        java_script_enabled=java_script_enabled,
    )
    context.route("https://fonts.googleapis.com/**", lambda route: route.abort())
    context.route("https://fonts.gstatic.com/**", lambda route: route.abort())
    context.add_cookies(
        [{"name": "sessionid", "value": session_id, "domain": host, "path": "/"}]
    )
    return context


@pytest.mark.django_db(transaction=True)
def test_e2e_browser_plazos_rendicion_configurables_desktop_movil_teclado_y_sin_js(
    live_server: Any,
    settings: Any,
) -> None:
    """Verifica #plazos-rendicion-gastos en 1280×800, 390×844, teclado y sin JS."""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    activar_identidad_local(settings)

    user = User.objects.create_user(
        username="admin_e2e_298",
        email="admin.298@example.invalid",
        password="ClaveSintetica298!",
        first_name="Laura",
        last_name="Tesorera",
    )
    asegurar_cuenta_local(user)
    user.groups.add(Group.objects.get_or_create(name="gestion_configuracion")[0])

    client = Client()
    client.force_login(user)
    session_id = client.cookies["sessionid"].value
    url = f"{live_server.url}{reverse('gestion:configuracion', args=['GASTO'])}?seccion=parametros"

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1) Escritorio 1280×800 (claro/oscuro): 0 overflow, controles 32–36px, teclado
            for esquema in ("light", "dark"):
                ctx = _crear_contexto(
                    browser,
                    live_server,
                    session_id,
                    width=1280,
                    height=800,
                    color_scheme=esquema,
                )
                page = ctx.new_page()
                errores: list[Any] = []
                page.on("pageerror", lambda err, bag=errores: bag.append(err))

                resp = page.goto(url, wait_until="domcontentloaded")
                assert resp is not None and resp.status == 200
                assert page.locator("#plazos-rendicion-gastos").is_visible()

                overflow = page.evaluate(
                    "() => document.documentElement.scrollWidth"
                    " > document.documentElement.clientWidth"
                )
                assert overflow is False, esquema

                if esquema == "light":
                    alturas_desk = page.evaluate(
                        """() => {
                            const sec = document.querySelector('#plazos-rendicion-gastos');
                            const sel = 'input[type="number"], button[type="submit"]';
                            const ctrls = sec.querySelectorAll(sel);
                            return Array.from(ctrls).map(el => el.getBoundingClientRect().height);
                        }"""
                    )
                    assert len(alturas_desk) == 5
                    assert all(32.0 <= h <= 38.0 for h in alturas_desk), alturas_desk

                    # Navegación por teclado: foco en primer input, Tab recorre los 4 y Enter envía
                    page.locator("#id_dias_gracia").focus()
                    page.keyboard.press("Control+A")
                    page.keyboard.type("22")
                    page.keyboard.press("Tab")
                    assert page.evaluate("() => document.activeElement.id") == "id_ultimos_dias_mes"
                    page.keyboard.press("Control+A")
                    page.keyboard.type("6")
                    page.keyboard.press("Tab")
                    active_3 = page.evaluate("() => document.activeElement.id")
                    assert active_3 == "id_dia_mes_siguiente"
                    page.keyboard.press("Control+A")
                    page.keyboard.type("18")
                    page.keyboard.press("Tab")
                    active_4 = page.evaluate("() => document.activeElement.id")
                    assert active_4 == "id_dias_recordatorio"
                    page.keyboard.press("Control+A")
                    page.keyboard.type("5")
                    with page.expect_navigation(wait_until="domcontentloaded"):
                        page.keyboard.press("Enter")

                    assert "22 d · últimos 6 d → día 18 · aviso 5 d" in page.locator(
                        "#plazos-rendicion-gastos"
                    ).inner_text()

                    # Abrir historial por teclado (Enter sobre summary)
                    summary = page.locator("#plazos-rendicion-gastos details > summary")
                    summary.focus()
                    page.keyboard.press("Enter")
                    assert (
                        page.locator("#plazos-rendicion-gastos details").get_attribute("open")
                        is not None
                    )

                assert errores == [], (esquema, errores)
                ctx.close()

            # 2) Móvil 390×844 (claro/oscuro): 0 overflow y controles >= 44px
            for esquema in ("light", "dark"):
                ctx_mob = _crear_contexto(
                    browser,
                    live_server,
                    session_id,
                    width=390,
                    height=844,
                    color_scheme=esquema,
                )
                page_mob = ctx_mob.new_page()
                resp = page_mob.goto(url, wait_until="domcontentloaded")
                assert resp is not None and resp.status == 200

                # Abrir historial en móvil y verificar que no haya overflow
                page_mob.locator("#plazos-rendicion-gastos details > summary").click()
                overflow_mob = page_mob.evaluate(
                    "() => document.documentElement.scrollWidth"
                    " > document.documentElement.clientWidth"
                )
                assert overflow_mob is False, esquema

                alturas_mob = page_mob.evaluate(
                    """() => {
                        const sec = document.querySelector('#plazos-rendicion-gastos');
                        const ctrls = sec.querySelectorAll(
                            'input[type="number"], button[type="submit"], details > summary'
                        );
                        return Array.from(ctrls).map(el => el.getBoundingClientRect().height);
                    }"""
                )
                assert len(alturas_mob) == 6
                assert all(h >= 44.0 for h in alturas_mob), alturas_mob
                ctx_mob.close()

            # 3) Sin JavaScript: error 400 preserva valores + aria-invalid y guardado válido PRG
            ctx_nojs = _crear_contexto(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                java_script_enabled=False,
            )
            page_nojs = ctx_nojs.new_page()
            page_nojs.goto(url, wait_until="domcontentloaded")

            page_nojs.locator("#id_dias_gracia").fill("500")
            with page_nojs.expect_navigation(wait_until="domcontentloaded"):
                page_nojs.locator("#plazos-rendicion-gastos button[type='submit']").click()
            assert page_nojs.locator("#id_dias_gracia").get_attribute("aria-invalid") == "true"
            assert page_nojs.locator("#id_dias_gracia").input_value() == "500"

            page_nojs.locator("#id_dias_gracia").fill("25")
            page_nojs.locator("#id_ultimos_dias_mes").fill("5")
            page_nojs.locator("#id_dia_mes_siguiente").fill("20")
            page_nojs.locator("#id_dias_recordatorio").fill("7")
            with page_nojs.expect_navigation(wait_until="domcontentloaded"):
                page_nojs.locator("#plazos-rendicion-gastos button[type='submit']").click()

            texto_nojs = page_nojs.locator("#plazos-rendicion-gastos").inner_text()
            assert "25 d · últimos 5 d → día 20 · aviso 7 d" in texto_nojs
            details_nojs = page_nojs.locator("#plazos-rendicion-gastos details")
            assert details_nojs.get_attribute("open") is None
            page_nojs.locator("#plazos-rendicion-gastos details > summary").click()
            assert details_nojs.get_attribute("open") is not None
            ctx_nojs.close()
        finally:
            browser.close()

    assert plazos_rendicion_gastos() == PlazosRendicionGastos(25, 5, 20, 7)
