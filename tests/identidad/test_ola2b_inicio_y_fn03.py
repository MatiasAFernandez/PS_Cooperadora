"""Pruebas funcionales del Bloque 2B: Inicio dinámico, UX-11, UX-19, queries y FN-03."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from avisos.models import Aviso, TipoAviso
from documentos.revision import revisar
from facturacion.cobros import registrar_cobro, verificar_cobro
from facturacion.comprobantes import registrar_comprobante
from facturacion.models import ComprobanteExterno
from facturacion.seguimiento import diagnostico, resolver_tramite
from facturacion.workflow import (
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from gastos.models import DecisionGasto, EstadoSolicitud, PagoExterno, TipoFlujoGasto
from identidad.datos_usuarios import editar_datos_cuenta, generar_referencia_edicion
from identidad.inicio import contexto_inicio
from identidad.models import CambioDatosCuentaLocal, CuentaLocal
from identidad.services import Actor, actor_para_usuario
from identidad.tokens_local import token_recuperacion_local
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db(transaction=True)

User = get_user_model()
CLAVE_SINTETICA = "Clave-Sintetica-Ola2B-2026!"


def _crear_cuenta_local(
    username: str,
    nombre: str,
    *,
    area: str = "",
    grupos: tuple[str, ...] = (),
    estado: str = CuentaLocal.Estado.APROBADA,
    verificado: bool = True,
    first_name: str | None = None,
    last_name: str = "",
) -> CuentaLocal:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.invalid",
        password=CLAVE_SINTETICA,
        first_name=nombre if first_name is None else first_name,
        last_name=last_name,
        is_active=True,
    )
    for nombre_grupo in grupos:
        grupo, _ = Group.objects.get_or_create(name=nombre_grupo)
        user.groups.add(grupo)
    return CuentaLocal.objects.create(
        user=user,
        email=user.email,
        nombre_completo=nombre,
        area_habitual=area,
        estado=estado,
        email_verificado_en=timezone.now() if verificado else None,
    )


def _datos_facturacion_sinteticos() -> dict[str, Any]:
    return {
        "presento_comprobante_pago": False,
        "nombre_solicitante": "Solicitante Sintético 2B",
        "cuit_receptor": "30712345671",
        "nombre_receptor": "Receptor Sintético 2B",
        "condicion_iva": "IVA_RESPONSABLE_INSCRIPTO",
        "email_envio_factura": "receptor.2b@example.invalid",
        "detalle_factura": "Servicio sintético de laboratorio",
        "importe_factura": "15000.00",
        "producto_servicio": "ANALISIS",
        "centro_costo": "GISTAQ",
        "modalidad_cobro": "CUENTA_CORRIENTE",
        "observaciones": "Datos sintéticos 2B",
    }


def _registrar_pago_sin_factura(solicitud: Any, sufijo: str) -> PagoExterno:
    return PagoExterno.objects.create(
        solicitud=solicitud,
        importe=solicitud.monto_estimado,
        monto_bruto=solicitud.monto_estimado,
        monto_retencion_atp=Decimal("0.00"),
        moneda="ARS",
        fecha_pago=date(2026, 11, 10),
        referencia_externa=f"REF-2B-{sufijo}",
        referencia_documental=f"doc-ref-2b-{sufijo}",
        huella_idempotencia=f"huella-2b-{sufijo}",
    )


def _crear_facturacion(user: Any) -> Any:
    actor = actor_para_usuario(user)
    assert actor is not None
    return presentar_solicitud_facturacion(
        actor=actor,
        datos=_datos_facturacion_sinteticos(),
        token_presentacion=emitir_token(actor),
    )


def _extraer_referencia(html: str) -> str:
    match = re.search(r'name="referencia"\s+value="([^"]*)"', html)
    assert match is not None
    return match.group(1)


def test_inicio_perfiles_encabezado_ctas_kpis_y_ux11(settings: Any) -> None:
    """Comprueba Solicitante, Cooperadora, Admin puro, Configurador, Sin circuitos y Admin full."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    sol = _crear_cuenta_local(
        "sol_2b",
        "Ing. Lucía Méndez",
        area="Departamento Sistemas",
        grupos=("local_solicitante",),
    )
    coop = _crear_cuenta_local(
        "coop_2b",
        "Cdor. Martín Ríos",
        area="Tesorería",
        grupos=(
            "demo_operadora",
            "demo_gastos_pago",
            "demo_facturacion_operadora",
            "demo_documentos_metadatos",
            "demo_documentos_aporte",
        ),
    )
    admin_puro = _crear_cuenta_local(
        "admin_puro_2b",
        "Lic. Carla Vega",
        area="Administración",
        grupos=("local_administracion",),
    )
    solo_config = _crear_cuenta_local(
        "config_2b",
        "Ing. Diego Sosa",
        area="",
        grupos=("demo_administracion",),
    )
    sin_circ = _crear_cuenta_local(
        "sin_circ_2b",
        "Téc. Paula Cruz",
        grupos=(),
    )
    admin_full = _crear_cuenta_local(
        "admin_full_2b",
        "Mg. Roberto Díaz",
        area="Dirección",
        grupos=(
            "local_administracion",
            "demo_administracion",
            "demo_operadora",
            "demo_gastos_pago",
            "demo_facturacion_operadora",
            "demo_documentos_metadatos",
            "demo_documentos_aporte",
        ),
    )

    # 1. Solicitante puro
    c_sol = Client()
    c_sol.force_login(sol.user)
    resp_sol = c_sol.get(reverse("cuentas:inicio"))
    assert resp_sol.status_code == 200
    html_sol = resp_sol.content.decode("utf-8")
    assert "Solicitante · Departamento Sistemas" in html_sol
    assert '<h1 id="inicio-titulo">Hola, Ing. Lucía Méndez</h1>' in html_sol
    assert "Elegí el módulo al que querés acceder." not in html_sol
    assert 'class="inicio-header-actions"' not in html_sol
    assert f'href="{reverse("gastos:lista")}" class="inicio-card' in html_sol
    assert f'href="{reverse("facturacion:lista")}" class="inicio-card' in html_sol
    assert "Tu situación hoy" in html_sol
    assert len(resp_sol.context["kpis_inicio"]) == 4
    assert [k["clave"] for k in resp_sol.context["kpis_inicio"]] == [
        "gastos_en_curso",
        "gastos_observados",
        "gastos_facturas_pendientes",
        "facturacion_en_curso",
    ]
    assert len(resp_sol.context["tarjetas_inicio"]) == 4
    assert "inicio-grid--four" in html_sol
    assert f'href="{reverse("cuentas:estado")}" class="inicio-card' in html_sol
    assert f'href="{reverse("cuentas:cambiar_clave")}" class="inicio-card' not in html_sol
    assert resp_sol.context["sin_circuitos_operativos"] is False

    # 2. Cooperadora / Tesorería
    c_coop = Client()
    c_coop.force_login(coop.user)
    resp_coop = c_coop.get(reverse("cuentas:inicio"))
    assert resp_coop.status_code == 200
    html_coop = resp_coop.content.decode("utf-8")
    assert "Cooperadora · Tesorería" in html_coop
    assert 'class="inicio-header-actions"' not in html_coop
    assert f'href="{reverse("gastos:lista")}" class="inicio-card' in html_coop
    assert [k["clave"] for k in resp_coop.context["kpis_inicio"]] == [
        "gastos_por_decidir",
        "gastos_listos_para_pagar",
        "gastos_facturas_pendientes",
        "facturacion_por_emitir",
    ]
    assert len(resp_coop.context["tarjetas_inicio"]) == 6
    assert 'title="Reportes"' in html_coop
    assert '<span class="app-nl">Reportes</span>' in html_coop
    assert '<span class="app-nl">Reporte</span>' not in html_coop

    # 3. Administrador puro (no duplica "Administración · Administración", sidebar = Administración)
    c_adm = Client()
    c_adm.force_login(admin_puro.user)
    resp_adm = c_adm.get(reverse("cuentas:inicio"))
    assert resp_adm.status_code == 200
    html_adm = resp_adm.content.decode("utf-8")
    assert resp_adm.context["perfil_eyebrow"] == "Administración"
    assert "Administración · Administración" not in html_adm
    assert '<span class="app-user-role">Administración</span>' in html_adm
    assert '<span class="app-account-role-tag">Administración</span>' in html_adm
    assert f'href="{reverse("cuentas:altas")}" class="btn btn-primary"' in html_adm
    assert [k["clave"] for k in resp_adm.context["kpis_inicio"]] == [
        "cuentas_altas_pendientes",
        "cuentas_usuarios_activos",
    ]
    titulos_adm = [t["titulo"] for t in resp_adm.context["tarjetas_inicio"]]
    assert titulos_adm == ["Solicitudes de cuenta", "Usuarios", "Permisos", "Mi cuenta"]
    assert "Usuarios locales" not in html_adm
    assert f'href="{reverse("gestion:permisos")}"' in html_adm
    assert resp_adm.context["sin_circuitos_operativos"] is False
    assert reverse("avisos:lista") not in html_adm

    # 4. Configurador puro (no dispara sin_circuitos_operativos, sidebar = Administración)
    c_cfg = Client()
    c_cfg.force_login(solo_config.user)
    resp_cfg = c_cfg.get(reverse("cuentas:inicio"))
    assert resp_cfg.status_code == 200
    html_cfg = resp_cfg.content.decode("utf-8")
    assert resp_cfg.context["sin_circuitos_operativos"] is False
    assert '<span class="app-user-role">Administración</span>' in html_cfg
    assert resp_cfg.context["kpis_inicio"] == []
    assert "Tu situación hoy" not in html_cfg
    assert [t["titulo"] for t in resp_cfg.context["tarjetas_inicio"]] == [
        "Permisos",
        "Configuración",
        "Mi cuenta",
    ]

    # 5. Perfil sin circuitos
    c_sin = Client()
    c_sin.force_login(sin_circ.user)
    resp_sin = c_sin.get(reverse("cuentas:inicio"))
    assert resp_sin.status_code == 200
    html_sin = resp_sin.content.decode("utf-8")
    assert resp_sin.context["sin_circuitos_operativos"] is True
    assert resp_sin.context["kpis_inicio"] == []
    assert "Tu situación hoy" not in html_sin
    assert resp_sin.context["accion_primaria"] is None
    assert "inicio-grid--few" in html_sin
    assert [t["titulo"] for t in resp_sin.context["tarjetas_inicio"]] == ["Mi cuenta"]
    assert "todavía no tiene circuitos operativos asignados" in html_sin

    # 6. Admin completo: 9 tarjetas exactas (grilla 3×3), 3 grupos alineados, tope 4 KPIs
    c_full = Client()
    c_full.force_login(admin_full.user)
    resp_full = c_full.get(reverse("cuentas:inicio"))
    assert resp_full.status_code == 200
    html_full = resp_full.content.decode("utf-8")
    assert 'class="inicio-header-actions"' not in html_full
    tarjetas_full = resp_full.context["tarjetas_inicio"]
    assert len(tarjetas_full) == 9
    assert "inicio-grid--few" not in html_full
    assert "inicio-grid--four" not in html_full
    assert {t["grupo"] for t in tarjetas_full} == {"Trámites", "Gestión", "Cuenta"}
    assert [t["titulo"] for t in tarjetas_full] == [
        "Solicitudes de gasto",
        "Solicitudes de facturación",
        "Solicitudes de cuenta",
        "Usuarios",
        "Reportes",
        "Permisos",
        "Configuración",
        "Avisos",
        "Mi cuenta",
    ]
    assert len(resp_full.context["kpis_inicio"]) == 4
    assert [k["clave"] for k in resp_full.context["kpis_inicio"]] == [
        "gastos_por_decidir",
        "gastos_listos_para_pagar",
        "facturacion_por_emitir",
        "cuentas_altas_pendientes",
    ]


def test_aislamiento_estricto_ux19_y_deeplinks_http_200(settings: Any) -> None:
    """Verifica aislamiento, UX-19 (neutro en 0 / acento en > 0) y deep-links HTTP 200."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = True

    sol_a = _crear_cuenta_local("sol_a_2b", "Ana Aislada", grupos=("local_solicitante",))
    sol_b = _crear_cuenta_local("sol_b_2b", "Bruno Ajeno", grupos=("local_solicitante",))
    sol_solo_gastos = _crear_cuenta_local(
        "sol_gastos_2b",
        "Sofía Solo Gastos",
        grupos=("demo_solicitante",),
    )
    coop = _crear_cuenta_local(
        "coop_iso_2b",
        "Operadora Global",
        grupos=(
            "demo_operadora",
            "demo_gastos_pago",
            "demo_facturacion_operadora",
            "demo_documentos_metadatos",
            "demo_documentos_aporte",
        ),
    )
    admin = _crear_cuenta_local("adm_iso_2b", "Admin Aislado", grupos=("local_administracion",))

    # Estado inicial en 0: ningún KPI muestra alerta/acento activo (UX-19)
    c_sol_a = Client()
    c_sol_a.force_login(sol_a.user)
    resp_cero = c_sol_a.get(reverse("cuentas:inicio"))
    html_cero = resp_cero.content.decode("utf-8")
    assert all(k["valor"] == 0 and k["tono"] == "neutral" for k in resp_cero.context["kpis_inicio"])
    assert "inicio-kpi--warn" not in html_cero
    assert "inicio-kpi--brand" not in html_cero
    assert "inicio-kpi-dot" not in html_cero

    # Crear registros ajenos (sol_b) + cuenta pendiente de alta
    gasto_b_pres = crear_gasto_sintetico(
        solicitante=sol_b.user,
        concepto="Ajeno presentada 2B",
        estado=EstadoSolicitud.PRESENTADA,
    )
    crear_gasto_sintetico(
        solicitante=sol_b.user,
        concepto="Ajeno observada 2B",
        estado=EstadoSolicitud.OBSERVADA,
    )
    gasto_b_acept = crear_gasto_sintetico(
        solicitante=sol_b.user,
        concepto="Ajeno aceptada sin pago 2B",
        estado=EstadoSolicitud.ACEPTADA,
    )
    gasto_b_deuda = crear_gasto_sintetico(
        solicitante=sol_b.user,
        concepto="Ajeno compra pagada sin factura 2B",
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    _registrar_pago_sin_factura(gasto_b_deuda, "ajeno-1")
    _crear_facturacion(sol_b.user)
    _crear_cuenta_local(
        "pend_alta_2b",
        "Aspirante Pendiente 2B",
        estado=CuentaLocal.Estado.PENDIENTE,
        verificado=True,
    )

    # sol_a sigue viendo 0 en todos sus contadores (aislamiento total respecto de sol_b y altas)
    resp_a_aislado = c_sol_a.get(reverse("cuentas:inicio"))
    kpis_a_aislado = {k["clave"]: k for k in resp_a_aislado.context["kpis_inicio"]}
    assert kpis_a_aislado["gastos_en_curso"]["valor"] == 0
    assert kpis_a_aislado["gastos_observados"]["valor"] == 0
    assert kpis_a_aislado["gastos_facturas_pendientes"]["valor"] == 0
    assert kpis_a_aislado["facturacion_en_curso"]["valor"] == 0
    assert "cuentas_altas_pendientes" not in kpis_a_aislado

    # Ahora crear registros propios para sol_a
    gasto_a_obs = crear_gasto_sintetico(
        solicitante=sol_a.user,
        concepto="Propio observado 2B",
        estado=EstadoSolicitud.OBSERVADA,
    )
    gasto_a_deuda = crear_gasto_sintetico(
        solicitante=sol_a.user,
        concepto="Propio deuda factura 2B",
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    _registrar_pago_sin_factura(gasto_a_deuda, "propio-1")
    _crear_facturacion(sol_a.user)

    resp_a_activo = c_sol_a.get(reverse("cuentas:inicio"))
    html_a_activo = resp_a_activo.content.decode("utf-8")
    kpis_a = {k["clave"]: k for k in resp_a_activo.context["kpis_inicio"]}
    assert kpis_a["gastos_en_curso"]["valor"] == 2
    assert kpis_a["gastos_en_curso"]["tono"] == "neutral"
    assert kpis_a["gastos_observados"]["valor"] == 1
    assert kpis_a["gastos_observados"]["tono"] == "warn"
    assert kpis_a["gastos_facturas_pendientes"]["valor"] == 1
    assert kpis_a["gastos_facturas_pendientes"]["tono"] == "warn"
    assert kpis_a["facturacion_en_curso"]["valor"] == 1
    assert "inicio-kpi--warn" in html_a_activo
    assert "inicio-kpi-dot" in html_a_activo

    # Seguir TODOS los deep-links de sol_a -> HTTP 200 y filtro efectivo
    for kpi in resp_a_activo.context["kpis_inicio"]:
        r = c_sol_a.get(kpi["url"])
        assert r.status_code == 200, kpi
    resp_obs = c_sol_a.get(kpis_a["gastos_observados"]["url"])
    assert gasto_a_obs.concepto in resp_obs.content.decode("utf-8")
    assert "Ajeno observada 2B" not in resp_obs.content.decode("utf-8")

    # Cooperadora ve conteos globales reales y todos sus deep-links devuelven HTTP 200
    c_coop = Client()
    c_coop.force_login(coop.user)
    resp_coop = c_coop.get(reverse("cuentas:inicio"))
    kpis_coop = {k["clave"]: k for k in resp_coop.context["kpis_inicio"]}
    assert kpis_coop["gastos_por_decidir"]["valor"] == 1
    assert kpis_coop["gastos_por_decidir"]["tono"] == "warn"
    assert kpis_coop["gastos_listos_para_pagar"]["valor"] == 1
    assert kpis_coop["gastos_listos_para_pagar"]["tono"] == "brand"
    assert kpis_coop["gastos_facturas_pendientes"]["valor"] == 2
    assert kpis_coop["gastos_facturas_pendientes"]["tono"] == "warn"
    assert kpis_coop["facturacion_por_emitir"]["valor"] == 2
    assert kpis_coop["facturacion_por_emitir"]["tono"] == "warn"

    for kpi in resp_coop.context["kpis_inicio"]:
        r = c_coop.get(kpi["url"])
        assert r.status_code == 200, kpi
    html_decidir = c_coop.get(kpis_coop["gastos_por_decidir"]["url"]).content.decode()
    html_pagar = c_coop.get(kpis_coop["gastos_listos_para_pagar"]["url"]).content.decode()
    assert gasto_b_pres.concepto in html_decidir
    assert gasto_b_acept.concepto in html_pagar

    # Admin puro ve altas pendientes y usuarios activos, y sus deep-links dan HTTP 200
    c_adm = Client()
    c_adm.force_login(admin.user)
    resp_adm = c_adm.get(reverse("cuentas:inicio"))
    kpis_adm = {k["clave"]: k for k in resp_adm.context["kpis_inicio"]}
    assert kpis_adm["cuentas_altas_pendientes"]["valor"] == 1
    assert kpis_adm["cuentas_altas_pendientes"]["tono"] == "warn"
    assert kpis_adm["cuentas_usuarios_activos"]["valor"] >= 5
    for kpi in resp_adm.context["kpis_inicio"]:
        r = c_adm.get(kpi["url"])
        assert r.status_code == 200, kpi
    html_altas = c_adm.get(kpis_adm["cuentas_altas_pendientes"]["url"]).content.decode()
    assert "Aspirante Pendiente 2B" in html_altas

    # Solicitante solo-Gastos incluye KPI "Avisos sin leer" con aviso realmente autorizado
    gasto_sg = crear_gasto_sintetico(
        solicitante=sol_solo_gastos.user,
        concepto="Gasto propio con decisión 2B",
        estado=EstadoSolicitud.ACEPTADA,
    )
    decision_sg = DecisionGasto.objects.create(
        solicitud=gasto_sg,
        autor=coop.user,
        motivo="Aprobación sintética 2B",
        estado_anterior=EstadoSolicitud.PRESENTADA,
        estado_resultante=EstadoSolicitud.ACEPTADA,
    )
    Aviso.objects.create(
        destinatario=sol_solo_gastos.user,
        tipo=TipoAviso.DECISION_SOLICITUD_GASTO,
        solicitud_id=gasto_sg.pk,
        decision_id=decision_sg.pk,
    )
    c_sg = Client()
    c_sg.force_login(sol_solo_gastos.user)
    resp_sg = c_sg.get(reverse("cuentas:inicio"))
    html_sg = resp_sg.content.decode("utf-8")
    kpis_sg = {k["clave"]: k for k in resp_sg.context["kpis_inicio"]}
    assert "avisos_sin_leer" in kpis_sg
    assert kpis_sg["avisos_sin_leer"]["valor"] == 1
    assert kpis_sg["avisos_sin_leer"]["tono"] == "brand"
    assert kpis_sg["avisos_sin_leer"]["estado_texto"] == "Sin leer"
    tarjeta_avisos = next(
        t for t in resp_sg.context["tarjetas_inicio"] if t["titulo"] == "Avisos"
    )
    assert tarjeta_avisos["badge"] == 1
    assert 'aria-label="1 pendiente"' in html_sg

    resp_avisos = c_sg.get(kpis_sg["avisos_sin_leer"]["url"])
    assert resp_avisos.status_code == 200
    assert resp_avisos.context["total"] == 1
    assert f"#{gasto_sg.pk}" in resp_avisos.content.decode("utf-8")


def test_perfiles_parciales_lectura_coincidencia_1a1_h2_postergada_y_cta_pago(
    settings: Any,
) -> None:
    """Valida coincidencia 1:1 en operadora sin pago y lectura, H2, POSTERGADA y CTA de pago."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    sol = _crear_cuenta_local("sol_parc_2b", "Sol Parcial", grupos=("local_solicitante",))
    op_sin_pago = _crear_cuenta_local(
        "op_sin_pago_2b",
        "Operadora Sin Pago",
        grupos=("demo_operadora",),
    )
    lectura = _crear_cuenta_local(
        "lectura_2b",
        "Consulta Global",
        area="Cooperadora",
        grupos=("demo_lectura",),
    )
    solo_pago = _crear_cuenta_local(
        "solo_pago_2b",
        "Solo Pago Aislado",
        grupos=("demo_gastos_pago",),
    )

    # 1 PRESENTADA ajena, 1 POSTERGADA ajena, 1 PRESENTADA propia del operador (H2)
    crear_gasto_sintetico(
        solicitante=sol.user,
        concepto="Ajena presentada parcial",
        estado=EstadoSolicitud.PRESENTADA,
    )
    crear_gasto_sintetico(
        solicitante=sol.user,
        concepto="Ajena postergada parcial",
        estado=EstadoSolicitud.POSTERGADA,
    )
    crear_gasto_sintetico(
        solicitante=op_sin_pago.user,
        concepto="Propia del operador H2",
        estado=EstadoSolicitud.PRESENTADA,
    )
    # 2 ACEPTADA: una sin pago y otra con PagoExterno (ambas con estado == "aceptada")
    crear_gasto_sintetico(
        solicitante=sol.user,
        concepto="Aceptada sin pago parcial",
        estado=EstadoSolicitud.ACEPTADA,
    )
    g_pagada = crear_gasto_sintetico(
        solicitante=sol.user,
        concepto="Aceptada con pago parcial",
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    _registrar_pago_sin_factura(g_pagada, "parc-1")

    # Operadora con gastos.decidir pero SIN capacidad completa de pago
    c_op = Client()
    c_op.force_login(op_sin_pago.user)
    resp_op = c_op.get(reverse("cuentas:inicio"))
    kpis_op = {k["clave"]: k for k in resp_op.context["kpis_inicio"]}
    assert "gastos_listos_para_pagar" not in kpis_op
    # presentada + postergada ajenas (excluye propia por H2)
    assert kpis_op["gastos_por_decidir"]["valor"] == 2
    assert kpis_op["gastos_por_decidir"]["tono"] == "warn"
    assert kpis_op["gastos_aceptados"]["valor"] == 2  # ambas aceptadas (con y sin pago)
    assert kpis_op["gastos_aceptados"]["tono"] == "neutral"

    resp_dec = c_op.get(kpis_op["gastos_por_decidir"]["url"])
    assert resp_dec.status_code == 200
    assert resp_dec.context["page_obj"].paginator.count == kpis_op["gastos_por_decidir"]["valor"]

    resp_acep_op = c_op.get(kpis_op["gastos_aceptados"]["url"])
    assert resp_acep_op.status_code == 200
    assert resp_acep_op.context["page_obj"].paginator.count == kpis_op["gastos_aceptados"]["valor"]

    # Lectura global (sin decidir ni pagar): todos los KPIs neutros, 1:1 y eyebrow sin duplicar
    c_lec = Client()
    c_lec.force_login(lectura.user)
    resp_lec = c_lec.get(reverse("cuentas:inicio"))
    html_lec = resp_lec.content.decode("utf-8")
    assert resp_lec.context["perfil_eyebrow"] == "Cooperadora · Consulta"
    assert 'class="inicio-header-actions"' not in html_lec
    assert "Cooperadora · Cooperadora" not in html_lec
    kpis_lec = {k["clave"]: k for k in resp_lec.context["kpis_inicio"]}
    assert "gastos_listos_para_pagar" not in kpis_lec
    assert all(k["tono"] == "neutral" for k in resp_lec.context["kpis_inicio"])
    assert "Por revisar" not in html_lec
    assert "Por pagar" not in html_lec
    assert "Por rendir" not in html_lec
    assert kpis_lec["gastos_presentados"]["valor"] == 2
    assert kpis_lec["gastos_aceptados"]["valor"] == 2
    assert kpis_lec["gastos_facturas_pendientes"]["valor"] == 1

    resp_pres_lec = c_lec.get(kpis_lec["gastos_presentados"]["url"])
    assert resp_pres_lec.status_code == 200
    assert (
        resp_pres_lec.context["page_obj"].paginator.count
        == kpis_lec["gastos_presentados"]["valor"]
    )
    resp_acep_lec = c_lec.get(kpis_lec["gastos_aceptados"]["url"])
    assert resp_acep_lec.status_code == 200
    assert (
        resp_acep_lec.context["page_obj"].paginator.count
        == kpis_lec["gastos_aceptados"]["valor"]
    )

    # Perfil demo_gastos_pago aislado sin consulta de listado: CTA primario va a catálogos
    c_pago = Client()
    c_pago.force_login(solo_pago.user)
    resp_pago = c_pago.get(reverse("cuentas:inicio"))
    assert resp_pago.status_code == 200
    assert resp_pago.context["accion_primaria"]["url"] == reverse("gastos:gestion_catalogos")


def test_solo_facturacion_global_operadora_y_lectura_por_emitir_y_en_curso(
    settings: Any,
    tmp_path: Path,
) -> None:
    """Facturación global: en_curso incluye PRESENTADA + OBSERVADA y excluye CERRADA/ANULADA."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "privado_2b"

    sol = _crear_cuenta_local("sol_fac_2b", "Sol Fac 2B", grupos=("local_solicitante",))
    fac_op = _crear_cuenta_local(
        "fac_op_2b",
        "Operadora Fac 2B",
        grupos=("demo_facturacion_operadora",),
    )
    fac_resol = _crear_cuenta_local(
        "fac_resol_2b",
        "Resolución Fac 2B",
        grupos=(
            "demo_facturacion_operadora",
            "demo_verificacion_cobros",
            "demo_resolucion_facturacion",
            "demo_documentos_aporte",
            "demo_documentos_revision",
            "demo_documentos_metadatos",
            "demo_documentos_descarga",
        ),
    )
    fac_lec = _crear_cuenta_local(
        "fac_lec_2b",
        "Lectura Fac 2B",
        grupos=("demo_facturacion_lectura",),
    )

    def _pdf() -> SimpleUploadedFile:
        return SimpleUploadedFile("sintetico.pdf", b"%PDF-1.7\nFicticio\n%%EOF", "application/pdf")

    actor_sol = actor_para_usuario(sol.user)
    actor_op = actor_para_usuario(fac_op.user)
    actor_resol = actor_para_usuario(fac_resol.user)
    assert actor_sol is not None and actor_op is not None and actor_resol is not None

    # 1. PRESENTADA sin factura
    _crear_facturacion(sol.user)
    # 2. PRESENTADA con factura emitida
    s_con_fac = _crear_facturacion(sol.user)
    ComprobanteExterno.objects.create(
        solicitud=s_con_fac,
        tipo=ComprobanteExterno.Tipo.FACTURA,
        cuit_emisor="30712345671",
        letra="A",
        punto_venta=1,
        numero=101,
        fecha_emision=date(2026, 11, 15),
        importe=Decimal("15000.00"),
        procedencia="EXTERNO_XUBIO",
        origen_aclaracion="",
        actor=fac_op.user,
    )
    # 3. OBSERVADA
    s_obs = _crear_facturacion(sol.user)
    observar_solicitud_facturacion(
        actor=actor_op,
        numero_publico=s_obs.pk,
        motivo="Precisar detalle sintético 2B",
        version_esperada=s_obs.version_concurrencia,
    )
    # 4. CERRADA mediante el flujo real de Facturación (no debe contarse en por_emitir ni en_curso)
    s_cerrada = _crear_facturacion(sol.user)
    comp_cierre = registrar_comprobante(
        actor=actor_resol,
        numero_publico=s_cerrada.pk,
        archivo_pdf=_pdf(),
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "A",
            "punto_venta": "1",
            "numero": "102",
            "fecha_emision": "2026-11-15",
            "importe": "15000.00",
        },
    )
    cobro_cierre = registrar_cobro(
        actor=actor_sol,
        numero=s_cerrada.pk,
        archivo=_pdf(),
        datos={
            "medio": "BNA_COMUN",
            "numero_operacion": "OP-CIERRE-2B",
            "fecha_operacion": "2026-11-16",
            "importe": "15000.00",
        },
    )
    revisar(
        actor=actor_resol,
        documento_id=comp_cierre.documento.pk,
        resultado="ACEPTADO",
        motivo="",
        revision_esperada=0,
    )
    revisar(
        actor=actor_resol,
        documento_id=cobro_cierre.documento.pk,
        resultado="ACEPTADO",
        motivo="",
        revision_esperada=0,
    )
    verificar_cobro(
        actor=actor_resol,
        numero=s_cerrada.pk,
        cobro_id=cobro_cierre.pk,
        datos={"resultado": "CONFIRMADO"},
    )
    resolver_tramite(
        actor=actor_resol,
        numero=s_cerrada.pk,
        accion="cerrar",
        revision_esperada=diagnostico(s_cerrada)["revision"],
        motivo="Cierre sintético 2B",
    )
    # 5. ANULADA (tampoco debe contarse)
    s_anulada = _crear_facturacion(sol.user)
    resolver_tramite(
        actor=actor_resol,
        numero=s_anulada.pk,
        accion="anular",
        revision_esperada=diagnostico(s_anulada)["revision"],
        motivo="Anulación sintética 2B",
    )

    # Operadora sólo-Facturación
    c_op = Client()
    c_op.force_login(fac_op.user)
    resp_op = c_op.get(reverse("cuentas:inicio"))
    kpis_op = {k["clave"]: k for k in resp_op.context["kpis_inicio"]}
    assert kpis_op["facturacion_por_emitir"]["valor"] == 1
    assert kpis_op["facturacion_por_emitir"]["tono"] == "warn"
    assert kpis_op["facturacion_por_emitir"]["estado_texto"] == "Por emitir"
    assert kpis_op["facturacion_en_curso"]["valor"] == 3
    assert kpis_op["facturacion_en_curso"]["tono"] == "neutral"
    resp_emitir_op = c_op.get(kpis_op["facturacion_por_emitir"]["url"])
    assert resp_emitir_op.status_code == 200
    assert resp_emitir_op.context["pagina"].paginator.count == 1

    # Lectura sólo-Facturación: mismos conteos exactos, todos con tono neutro
    c_lec = Client()
    c_lec.force_login(fac_lec.user)
    resp_lec = c_lec.get(reverse("cuentas:inicio"))
    kpis_lec = {k["clave"]: k for k in resp_lec.context["kpis_inicio"]}
    assert kpis_lec["facturacion_por_emitir"]["valor"] == 1
    assert kpis_lec["facturacion_por_emitir"]["tono"] == "neutral"
    assert kpis_lec["facturacion_por_emitir"]["estado_texto"] == "Ver listado"
    assert kpis_lec["facturacion_en_curso"]["valor"] == 3
    assert kpis_lec["facturacion_en_curso"]["tono"] == "neutral"
    resp_emitir_lec = c_lec.get(kpis_lec["facturacion_por_emitir"]["url"])
    assert resp_emitir_lec.status_code == 200
    assert resp_emitir_lec.context["pagina"].paginator.count == 1


def test_contexto_inicio_soporta_subject_id_none(settings: Any) -> None:
    """Manejo defensivo si Actor.subject_id es None: sin excepciones y conteos en 0."""
    settings.LOCAL_IDENTITY_ENABLED = True
    req = RequestFactory().get(reverse("identidad:inicio"))
    req.user = SimpleNamespace(
        is_authenticated=True,
        get_full_name=lambda: "Usuario Sin Subject",
        get_username=lambda: "sin_subject",
    )
    actor_none = Actor(
        subject_id=None,  # type: ignore[arg-type]
        capabilities=frozenset({"gastos.consultar_propias", "facturacion.consultar_propias"}),
    )
    ctx = contexto_inicio(req, actor_none, acceso_local=False)
    assert ctx["nombre_saludo"] == "Usuario Sin Subject"
    assert all(k["valor"] == 0 for k in ctx["kpis_inicio"])  # type: ignore[union-attr]


def test_inicio_sin_n_mas_1_en_consultas(
    settings: Any,
    django_assert_max_num_queries: Any,
) -> None:
    """GET /cuentas/ ejecuta consultas O(1) independientes del volumen de registros."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    sol = _crear_cuenta_local("sol_q_2b", "Sol Queries", grupos=("local_solicitante",))
    admin_full = _crear_cuenta_local(
        "adm_q_2b",
        "Admin Queries",
        grupos=(
            "local_administracion",
            "demo_administracion",
            "demo_operadora",
            "demo_gastos_pago",
            "demo_facturacion_operadora",
            "demo_documentos_metadatos",
            "demo_documentos_aporte",
        ),
    )

    for idx in range(6):
        g = crear_gasto_sintetico(
            solicitante=sol.user,
            concepto=f"Gasto volumen #{idx}",
            estado=EstadoSolicitud.ACEPTADA if idx % 2 == 0 else EstadoSolicitud.PRESENTADA,
        )
        if idx == 0:
            _registrar_pago_sin_factura(g, f"vol-{idx}")
        _crear_facturacion(sol.user)
        _crear_cuenta_local(
            f"pend_vol_{idx}",
            f"Pendiente Volumen {idx}",
            estado=CuentaLocal.Estado.PENDIENTE,
        )

    c_sol = Client()
    c_sol.force_login(sol.user)
    with django_assert_max_num_queries(9):
        resp_s = c_sol.get(reverse("cuentas:inicio"))
    assert resp_s.status_code == 200

    c_full = Client()
    c_full.force_login(admin_full.user)
    with django_assert_max_num_queries(10):
        resp_f = c_full.get(reverse("cuentas:inicio"))
    assert resp_f.status_code == 200


def test_fn03_sincronizacion_atomica_http_menu_inicio_y_busqueda_gastos(settings: Any) -> None:
    """FN-03: editar nombre sincroniza User.first_name/last_name, Inicio, menú y /gastos/?q=."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    admin = _crear_cuenta_local(
        "admin_fn03",
        "Admin FN03",
        grupos=("local_administracion",),
    )
    titular = _crear_cuenta_local(
        "titular_fn03",
        "Nombre Anterior Sintético",
        area="Laboratorio",
        grupos=("local_solicitante",),
        first_name="Nombre Anterior",
        last_name="Apellido Viejo",
    )
    operadora = _crear_cuenta_local(
        "op_fn03",
        "Operadora FN03",
        grupos=("demo_operadora",),
    )
    gasto = crear_gasto_sintetico(
        solicitante=titular.user,
        concepto="Insumos de verificación FN03",
        estado=EstadoSolicitud.PRESENTADA,
    )

    c_admin = Client()
    c_admin.force_login(admin.user)
    url_editar = reverse("cuentas:usuario_editar", args=[titular.pk])
    referencia = _extraer_referencia(c_admin.get(url_editar).content.decode("utf-8"))

    # Token de recuperación previo sigue vigente tras editar nombre (no rota nonce_verificacion)
    token_previo = token_recuperacion_local.make_token(titular.user)
    nonce_previo = titular.nonce_verificacion

    resp = c_admin.post(
        url_editar,
        {
            "nombre_completo": "  Valeria Renombrada FN03  ",
            "area_habitual": "Laboratorio",
            "cuit_cuil": "",
            "legajo": "",
            "referencia": referencia,
        },
    )
    assert resp.status_code == 302

    titular.refresh_from_db()
    titular.user.refresh_from_db()
    assert titular.nombre_completo == "Valeria Renombrada FN03"
    assert titular.user.first_name == "Valeria Renombrada FN03"
    assert titular.user.last_name == ""
    assert titular.user.get_full_name() == "Valeria Renombrada FN03"
    assert titular.nonce_verificacion == nonce_previo
    assert token_recuperacion_local.check_token(titular.user, token_previo) is True

    # Saludo de Inicio y menú de cuenta del titular reflejan el nuevo nombre
    c_titular = Client()
    c_titular.force_login(titular.user)
    html_inicio = c_titular.get(reverse("cuentas:inicio")).content.decode("utf-8")
    assert '<h1 id="inicio-titulo">Hola, Valeria Renombrada FN03</h1>' in html_inicio
    assert '<span class="app-user-name">Valeria Renombrada FN03</span>' in html_inicio
    assert "Apellido Viejo" not in html_inicio

    # Búsqueda ?q= en /gastos/ encuentra por el nombre nuevo y no por el anterior
    c_op = Client()
    c_op.force_login(operadora.user)
    html_nuevo = c_op.get(reverse("gastos:lista"), {"q": "Valeria Renombrada FN03"}).content.decode(
        "utf-8"
    )
    assert gasto.concepto in html_nuevo
    html_viejo = c_op.get(reverse("gastos:lista"), {"q": "Apellido Viejo"}).content.decode("utf-8")
    assert gasto.concepto not in html_viejo

    # Límite exacto de 150 caracteres en nombre_completo sincronizado con User.first_name
    titular.user.refresh_from_db()
    token_antes_150 = token_recuperacion_local.make_token(titular.user)
    nombre_150 = "A" * 150
    actor_admin = actor_para_usuario(admin.user)
    assert actor_admin is not None
    editar_datos_cuenta(
        actor_admin,
        titular.pk,
        {
            "nombre_completo": nombre_150,
            "area_habitual": "Laboratorio",
            "cuit_cuil": "",
            "legajo": "",
        },
        generar_referencia_edicion(titular),
    )
    titular.refresh_from_db()
    titular.user.refresh_from_db()
    assert titular.nombre_completo == nombre_150
    assert titular.user.first_name == nombre_150
    assert titular.user.last_name == ""
    assert token_recuperacion_local.check_token(titular.user, token_antes_150) is True


def test_fn03_noop_sin_escrituras_y_defensa_cuenta_sin_user(
    monkeypatch: Any,
) -> None:
    """FN-03: no-op no escribe en BD y una cuenta con user=None no lanza error."""
    cuenta = _crear_cuenta_local(
        "noop_fn03",
        "Nombre Inmutable",
        area="Compras",
        first_name="Nombre Inmutable",
        last_name="",
    )
    admin = _crear_cuenta_local("admin_noop_fn03", "Admin Noop", grupos=("local_administracion",))
    actor = Actor(
        subject_id=admin.user.pk,
        capabilities=frozenset({"identidad.administrar_cuentas"}),
    )
    referencia = generar_referencia_edicion(cuenta)

    # No-op: solo SELECT FOR UPDATE dentro de la transacción, cero UPDATE/INSERT
    with CaptureQueriesContext(connection) as capturadas:
        res_cuenta, evento = editar_datos_cuenta(
            actor,
            cuenta.pk,
            {
                "nombre_completo": "  Nombre Inmutable  ",
                "area_habitual": "Compras",
                "cuit_cuil": "",
                "legajo": "",
            },
            referencia,
        )
    sqls = [q["sql"].strip().upper() for q in capturadas]
    assert not any(sql.startswith(("UPDATE", "INSERT", "DELETE")) for sql in sqls), sqls
    assert sum(1 for sql in sqls if sql.startswith("SELECT")) == 1, sqls
    assert res_cuenta.pk == cuenta.pk
    assert evento is None
    assert CambioDatosCuentaLocal.objects.count() == 0

    # Caso defensivo cuenta.user_id is None / cuenta.user is None
    guardados: list[list[str]] = []

    class _CuentaSinUser:
        pk = 99999
        user_id = None
        user = None
        nombre_completo = "Anterior Sin User"
        area_habitual = ""
        cuit_cuil = ""
        legajo = ""

        def save(self, *, update_fields: list[str]) -> None:
            guardados.append(list(update_fields))

    falsa = _CuentaSinUser()
    ref_falsa = generar_referencia_edicion(falsa)  # type: ignore[arg-type]

    class _FakeQS:
        def get(self, *, pk: int) -> _CuentaSinUser:
            assert pk == falsa.pk
            return falsa

    monkeypatch.setattr(CuentaLocal.objects, "select_for_update", lambda: _FakeQS())
    monkeypatch.setattr(
        CambioDatosCuentaLocal.objects,
        "create",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )

    actualizada, ev_falso = editar_datos_cuenta(
        actor,
        falsa.pk,
        {
            "nombre_completo": "Nuevo Sin User",
            "area_habitual": "",
            "cuit_cuil": "",
            "legajo": "",
        },
        ref_falsa,
    )
    assert actualizada.nombre_completo == "Nuevo Sin User"
    assert guardados == [["nombre_completo"]]
    assert ev_falso is not None
    assert ev_falso.cambios == {
        "nombre_completo": {"anterior": "Anterior Sin User", "nuevo": "Nuevo Sin User"}
    }


def test_higiene_css_inicio() -> None:
    """static/identidad/inicio.css no tiene :root, !important, --ref- ni hex hardcodeados."""
    ruta = Path(settings.BASE_DIR) / "static" / "identidad" / "inicio.css"
    contenido = ruta.read_text(encoding="utf-8")
    sin_comentarios = re.sub(r"/\*.*?\*/", "", contenido, flags=re.S)
    assert ":root" not in sin_comentarios
    assert "!important" not in sin_comentarios
    assert "--ref-" not in sin_comentarios
    assert re.search(r"#[0-9a-fA-F]{3,8}\b", sin_comentarios) is None
    for token in (
        "var(--bg-surface)",
        "var(--border-subtle)",
        "var(--st-warning-dot)",
        "var(--st-warning-fg)",
        "var(--brand-link)",
        "var(--brand-ring)",
        "prefers-reduced-motion",
    ):
        assert token in sin_comentarios, token
