"""Pruebas integrales del Sub-paso 2C-B: DB-03, Permisos rediseñado y Opción A en Usuarios."""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from comunes.models import Circuito
from facturacion.models import (
    ComprobanteExterno,
    ConfiguracionMoraFacturacion,
    EstadoSolicitudFacturacion,
    SolicitudFacturacion,
)
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from gastos.excepciones_deuda import otorgar_excepcion_deuda
from gastos.models import (
    ConfiguracionMoraGastos,
    EstadoSolicitud,
    PagoExterno,
    TipoFlujoGasto,
)
from gestion.permisos import (
    AccionPermiso,
    cuentas_solicitantes,
    estados_cuenta,
    evaluar_estados_cuentas,
)
from identidad.bloqueos_presentacion import ultimos_cambios
from identidad.models import CambioBloqueoPresentacion, CuentaLocal
from identidad.models import TipoCambioPermiso as Tipo
from identidad.services import Actor, actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db

SQL_ESCRITURA_RE = re.compile(r"\b(INSERT|UPDATE|DELETE|FOR\s+UPDATE)\b", re.IGNORECASE)


def _crear_cuenta_local(
    username: str,
    nombre: str,
    *,
    grupos: tuple[str, ...] = ("local_solicitante",),
    estado: str = CuentaLocal.Estado.APROBADA,
    verificado: bool = True,
    activo: bool = True,
) -> CuentaLocal:
    email = f"{username}@example.invalid"
    user = get_user_model().objects.create_user(
        username=username,
        email=email,
        password="ClaveSintetica2CB!",
        is_active=activo,
    )
    for nombre_grupo in grupos:
        grupo, _ = Group.objects.get_or_create(name=nombre_grupo)
        user.groups.add(grupo)
    return CuentaLocal.objects.create(
        user=user,
        email=email,
        nombre_completo=nombre,
        estado=estado,
        email_verificado_en=timezone.now() if verificado else None,
    )


def _cliente(user: Any) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _crear_compra_vencida(solicitante: Any, indice: int, dias_atras: int = 55) -> None:
    solicitud = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto=f"Compra vencida 2C-B #{indice}",
        monto_estimado=Decimal("18000.00"),
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    PagoExterno.objects.create(
        solicitud=solicitud,
        importe=Decimal("18000.00"),
        moneda="ARS",
        fecha_pago=timezone.localdate() - timedelta(days=dias_atras),
        referencia_externa=f"TRF-2CB-{solicitante.pk}-{indice}",
        referencia_documental=f"doc-2cb-{solicitante.pk}-{indice}",
        huella_idempotencia=f"huella-2cb-{solicitante.pk}-{indice}",
        monto_bruto=Decimal("18000.00"),
        monto_retencion_atp=Decimal("0.00"),
        referencia_atp="",
    )


def _crear_factura_sin_cobro(solicitante: Any, numero: int) -> SolicitudFacturacion:
    actor = actor_para_usuario(solicitante)
    assert actor is not None
    datos = {
        "presento_comprobante_pago": False,
        "nombre_solicitante": "Solicitante sintético 2C-B",
        "cuit_receptor": "30712345671",
        "nombre_receptor": "Organismo sintético 2C-B",
        "condicion_iva": "IVA_RESPONSABLE_INSCRIPTO",
        "email_envio_factura": "org@example.invalid",
        "detalle_factura": f"Servicio facturado #{numero}",
        "importe_factura": "100.25",
        "producto_servicio": "ANALISIS",
        "centro_costo": "GISTAQ",
        "modalidad_cobro": "CUENTA_CORRIENTE",
        "observaciones": "",
    }
    solicitud = presentar_solicitud_facturacion(
        actor=actor,
        datos=datos,
        token_presentacion=emitir_token(actor),
    )
    assert solicitud.estado == EstadoSolicitudFacturacion.PRESENTADA
    ComprobanteExterno.objects.create(
        solicitud=solicitud,
        tipo=ComprobanteExterno.Tipo.FACTURA,
        cuit_emisor="30712345671",
        letra="C",
        punto_venta=1,
        numero=numero,
        fecha_emision=timezone.localdate(),
        importe=Decimal("100.25"),
        actor=solicitante,
    )
    return solicitud


# ---------------------------------------------------------------------------
# 1. DB-03: Cero escrituras en HTTP GET + paridad 100 % con evaluación unitaria
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_db03_cero_escrituras_en_get_con_mora_gastos_y_facturacion(settings: Any) -> None:
    """GET en Permisos y Usuarios ejecuta 0 escrituras/FOR UPDATE aun con mora activa."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    admin = _crear_cuenta_local(
        "admin_2cb_db03", "Admin DB03", grupos=("local_administracion",)
    )
    titular = _crear_cuenta_local("titular_2cb_db03", "Titular Con Mora")
    ConfiguracionMoraFacturacion.objects.create(pk=1, limite_solicitudes=1)
    for i in range(3):
        _crear_compra_vencida(titular.user, i)
    _crear_factura_sin_cobro(titular.user, 101)

    client = _cliente(admin.user)
    rutas = (
        reverse("gestion:permisos"),
        reverse("gestion:permisos_solicitante", args=[titular.pk]),
        reverse("cuentas:usuarios"),
        reverse("cuentas:usuario_detalle", args=[titular.pk]),
    )
    assert CambioBloqueoPresentacion.objects.count() == 0

    for ruta in rutas:
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(ruta)
        assert resp.status_code == 200, ruta
        sqls_escritura = [
            q["sql"] for q in ctx.captured_queries if SQL_ESCRITURA_RE.search(q["sql"])
        ]
        assert sqls_escritura == [], (ruta, sqls_escritura)
        assert "no-store" in resp.headers.get("Cache-Control", "").lower()

    assert CambioBloqueoPresentacion.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_evaluar_estados_cuentas_coincide_bit_a_bit_con_estados_cuenta(settings: Any) -> None:
    """El evaluador en lote devuelve exactamente los mismos EstadoCircuito que el individual."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = True

    admin = _crear_cuenta_local(
        "admin_paridad", "Admin Paridad", grupos=("local_administracion",)
    )
    habilitado = _crear_cuenta_local("sol_hab", "Solicitante Habilitado")
    manual = _crear_cuenta_local("sol_man", "Solicitante Manual")
    mora_ambos = _crear_cuenta_local("sol_mora", "Solicitante Mora")
    con_cupo = _crear_cuenta_local("sol_cupo", "Solicitante Cupo")
    cupo_agotado = _crear_cuenta_local("sol_cupo_ag", "Solicitante Cupo Agotado")
    con_excepcion = _crear_cuenta_local("sol_exc", "Solicitante Excepcion")
    perdon_a = _crear_cuenta_local("sol_perd_a", "Solicitante Perdon A")
    perdon_b = _crear_cuenta_local("sol_perd_b", "Solicitante Perdon B")
    una_vencida = _crear_cuenta_local("sol_una_venc", "Solicitante Una Vencida")
    solo_gasto = _crear_cuenta_local(
        "sol_solo_gasto", "Solicitante Solo Gasto", grupos=("demo_solicitante",)
    )
    solo_fac = _crear_cuenta_local(
        "sol_solo_fac", "Solicitante Solo Fac", grupos=("demo_facturacion_solicitante",)
    )

    ConfiguracionMoraFacturacion.objects.create(pk=1, limite_solicitudes=1)

    CambioBloqueoPresentacion.objects.create(
        titular=manual.user,
        autor=admin.user,
        alcance=Circuito.GASTO,
        tipo=Tipo.BLOQUEO,
        motivo="Bloqueo de paridad",
    )

    for cuenta in (mora_ambos, con_cupo, con_excepcion, solo_gasto, perdon_a, perdon_b):
        for i in range(3):
            _crear_compra_vencida(cuenta.user, i)
    _crear_compra_vencida(una_vencida.user, 1)
    for cuenta in (mora_ambos, con_cupo, solo_fac, perdon_a, perdon_b):
        _crear_factura_sin_cobro(cuenta.user, cuenta.pk)

    # Dos titulares con distinto perdon_desde en el mismo lote (Gastos y Facturación)
    for circuito in (Circuito.GASTO, Circuito.FACTURACION):
        ev_a = CambioBloqueoPresentacion.objects.create(
            titular=perdon_a.user,
            autor=admin.user,
            alcance=circuito,
            tipo=Tipo.PERDON,
            motivo="Perdón posterior a deudas A",
        )
        CambioBloqueoPresentacion.objects.filter(pk=ev_a.pk).update(
            fecha=timezone.now() + timedelta(seconds=10)
        )
        ev_b = CambioBloqueoPresentacion.objects.create(
            titular=perdon_b.user,
            autor=admin.user,
            alcance=circuito,
            tipo=Tipo.PERDON,
            motivo="Perdón anterior a deudas B",
        )
        CambioBloqueoPresentacion.objects.filter(pk=ev_b.pk).update(
            fecha=timezone.now() - timedelta(days=5)
        )

    # Cupo vigente con solicitudes disponibles
    CambioBloqueoPresentacion.objects.create(
        titular=con_cupo.user,
        autor=admin.user,
        alcance=Circuito.GASTO,
        tipo=Tipo.CUPO,
        cupo=2,
        motivo="Cupo Gastos",
    )
    CambioBloqueoPresentacion.objects.create(
        titular=con_cupo.user,
        autor=admin.user,
        alcance=Circuito.FACTURACION,
        tipo=Tipo.CUPO,
        cupo=1,
        motivo="Cupo Facturación",
    )

    # Cupo agotado (1/1 usado) con motivo_habilitacion_anterior en Gastos y Facturación
    for circuito in (Circuito.GASTO, Circuito.FACTURACION):
        ev_ag = CambioBloqueoPresentacion.objects.create(
            titular=cupo_agotado.user,
            autor=admin.user,
            alcance=circuito,
            tipo=Tipo.CUPO,
            cupo=1,
            motivo="Cupo previo agotado",
        )
        CambioBloqueoPresentacion.objects.filter(pk=ev_ag.pk).update(
            fecha=timezone.now() - timedelta(hours=2)
        )
    for i in range(3):
        _crear_compra_vencida(cupo_agotado.user, i)
    _crear_factura_sin_cobro(cupo_agotado.user, cupo_agotado.pk)

    gestor = Actor(
        admin.user_id,
        frozenset({"gastos.consultar_todas", "gastos.gestionar_excepciones_deuda"}),
    )
    otorgar_excepcion_deuda(
        actor=gestor,
        titular_id=con_excepcion.user_id,
        motivo="Urgencia de paridad",
        vence_en=timezone.now() + timedelta(days=3),
    )

    actor_admin = actor_para_usuario(admin.user)
    cuentas = list(cuentas_solicitantes(actor_admin))
    assert len(cuentas) == 11

    lote = evaluar_estados_cuentas(cuentas)
    cambios = ultimos_cambios([c.pk for c in cuentas])
    esperado = [(c, estados_cuenta(c, cambios[c.pk], registrar=False)) for c in cuentas]

    assert lote == esperado
    mapa = {c.pk: ests for c, ests in lote}
    assert not any(e.bloqueado for e in mapa[habilitado.user_id])
    assert mapa[manual.user_id][0].bloqueado is True
    assert mapa[manual.user_id][1].bloqueado is False
    assert all(e.bloqueado and e.mora for e in mapa[mora_ambos.user_id])
    assert all(not e.bloqueado and e.permiso.cupo_restante > 0 for e in mapa[con_cupo.user_id])
    assert all(
        e.bloqueado
        and e.permiso.cupo_restante == 0
        and e.permiso.motivo_habilitacion_anterior == "Cupo previo agotado"
        for e in mapa[cupo_agotado.user_id]
    )
    assert not any(e.bloqueado for e in mapa[perdon_a.user_id])
    assert all(e.bloqueado and e.mora for e in mapa[perdon_b.user_id])
    assert mapa[con_excepcion.user_id][0].bloqueado is False
    assert mapa[con_excepcion.user_id][0].excepcion_urgencia_hasta is not None
    assert mapa[una_vencida.user_id][0].bloqueado is False

    # Segunda corrida con ConfiguracionMoraGastos(max_tramites_vencidos=0): tolerancia cero
    ConfiguracionMoraGastos.objects.create(pk=1, max_tramites_vencidos=0)
    lote_cero = evaluar_estados_cuentas(cuentas)
    esperado_cero = [(c, estados_cuenta(c, cambios[c.pk], registrar=False)) for c in cuentas]
    assert lote_cero == esperado_cero
    mapa_cero = {c.pk: ests for c, ests in lote_cero}
    assert mapa_cero[una_vencida.user_id][0].bloqueado is True
    assert "límite permitido: 0" in (mapa_cero[una_vencida.user_id][0].mora or "")


# ---------------------------------------------------------------------------
# 2. Paginación 25/pág, filtro estado y cota de queries O(1) sin N+1
# ---------------------------------------------------------------------------


def test_db03_paginacion_25_filtros_y_queries_o1_sin_n_mas_1(
    settings: Any,
    django_assert_max_num_queries: Any,
) -> None:
    """Permisos pagina 25/pág, soporta q/circuito/estado y mantiene queries O(1)."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    admin = _crear_cuenta_local(
        "admin_pag_o1", "Admin Paginacion", grupos=("local_administracion",)
    )
    client = _cliente(admin.user)
    url = reverse("gestion:permisos")

    # Fase 1: 3 solicitantes
    creados: list[CuentaLocal] = []
    for i in range(1, 4):
        creados.append(_crear_cuenta_local(f"sol_o1_{i:02d}", f"Solicitante O1 {i:02d}"))

    with CaptureQueriesContext(connection) as ctx_3:
        r3 = client.get(url)
    assert r3.status_code == 200
    assert len(r3.context["filas"]) == 3
    queries_con_3 = len(ctx_3.captured_queries)

    # Fase 2: escalar a 30 solicitantes (con bloqueos manuales, cupos y mora mezclados)
    for i in range(4, 31):
        creados.append(_crear_cuenta_local(f"sol_o1_{i:02d}", f"Solicitante O1 {i:02d}"))

    # Bloquear manualmente 4 solicitantes y poner 2 en mora de Gastos + 2 con cupo
    for cuenta in creados[:4]:
        CambioBloqueoPresentacion.objects.create(
            titular=cuenta.user,
            autor=admin.user,
            alcance=Circuito.GASTO,
            tipo=Tipo.BLOQUEO,
            motivo="Bloqueo lote",
        )
    for cuenta in creados[4:6]:
        for k in range(3):
            _crear_compra_vencida(cuenta.user, k)
    for cuenta in creados[6:8]:
        CambioBloqueoPresentacion.objects.create(
            titular=cuenta.user,
            autor=admin.user,
            alcance=Circuito.GASTO,
            tipo=Tipo.CUPO,
            cupo=2,
            motivo="Cupo lote",
        )

    # Página 1 = 25, Página 2 = 5, y número de queries O(1) (no escala linealmente)
    with CaptureQueriesContext(connection) as ctx_25:
        p1 = client.get(url)
    assert p1.status_code == 200
    assert p1.context["total"] == 30
    assert len(p1.context["filas"]) == 25
    assert "siguiente" in p1.context["enlaces_pagina"]
    assert "anterior" not in p1.context["enlaces_pagina"]
    queries_con_25 = len(ctx_25.captured_queries)
    # Diferencia acotada (como máximo +2 queries fijas por aparición de cupo/excepción), nunca N+1
    assert queries_con_25 <= queries_con_3 + 3, (queries_con_3, queries_con_25)

    with django_assert_max_num_queries(queries_con_25 + 1):
        p2 = client.get(url, {"page": "2"})
    assert p2.status_code == 200
    assert p2.context["total"] == 30
    assert len(p2.context["filas"]) == 5
    assert "anterior" in p2.context["enlaces_pagina"]
    assert "siguiente" not in p2.context["enlaces_pagina"]

    # Filtro estado=bloqueado (4 manuales + 2 mora = 6) y estado=habilitado (24) en O(1) queries
    with django_assert_max_num_queries(queries_con_25 + 1):
        r_bloq = client.get(url, {"estado": "bloqueado"})
    assert r_bloq.status_code == 200
    assert r_bloq.context["total"] == 6
    assert len(r_bloq.context["filas"]) == 6

    with django_assert_max_num_queries(queries_con_25 + 1):
        r_hab = client.get(url, {"estado": "habilitado"})
    assert r_hab.status_code == 200
    assert r_hab.context["total"] == 24
    assert len(r_hab.context["filas"]) == 24

    # Filtros combinados q + circuito + estado y eliminación de parámetros obsoletos
    r_combo = client.get(
        url,
        {
            "q": "Solicitante O1",
            "circuito": Circuito.GASTO,
            "estado": "habilitado",
            "bloqueos": "gastos",
            "limite_page": "3",
        },
    )
    assert r_combo.status_code == 200
    assert r_combo.context["total"] == 24
    html_combo = r_combo.content.decode("utf-8")
    assert "bloqueos=" not in html_combo
    assert "limite_page=" not in html_combo


# ---------------------------------------------------------------------------
# 3. Retiro de _configuraciones_bloqueo de Permisos y redirección de gestion.configurar
# ---------------------------------------------------------------------------


def test_retiro_configuraciones_bloqueo_titulo_y_redireccion_configurar(settings: Any) -> None:
    """Permisos ya no incluye bloqueos globales, usa marca UTN FRRe y redirige solo-configurar."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    assert not (
        Path(settings.BASE_DIR) / "templates" / "gestion" / "_configuraciones_bloqueo.html"
    ).exists()

    solo_cfg = _crear_cuenta_local(
        "solo_cfg_2cb", "Solo Configurador", grupos=("demo_administracion",)
    )
    admin_y_cfg = _crear_cuenta_local(
        "admin_y_cfg_2cb",
        "Admin y Configurador",
        grupos=("local_administracion", "demo_administracion"),
    )
    solo_admin = _crear_cuenta_local(
        "solo_admin_2cb", "Solo Admin", grupos=("local_administracion",)
    )
    url_permisos = reverse("gestion:permisos")
    url_parametros = f"{reverse('gestion:configuracion', args=['GASTO'])}?seccion=parametros"

    # Sólo gestion.configurar -> 302 a Hub Configuración → Parámetros y bloqueos
    resp_redir = _cliente(solo_cfg.user).get(url_permisos)
    assert resp_redir.status_code == 302
    assert resp_redir.url == url_parametros
    assert "no-store" in resp_redir.headers.get("Cache-Control", "").lower()

    # POST a /gestion/permisos/ ya no está permitido (405)
    assert _cliente(admin_y_cfg.user).post(url_permisos, {}).status_code == 405

    # Actor con permisos + gestion.configurar ve el enlace discreto y NO el formulario global
    resp_ambos = _cliente(admin_y_cfg.user).get(url_permisos)
    assert resp_ambos.status_code == 200
    html_ambos = resp_ambos.content.decode("utf-8")
    assert "<title>Permisos — Cooperadora UTN FRRe</title>" in html_ambos
    assert "PS Cooperadora" not in html_ambos
    assert "Límites globales de mora" in html_ambos
    assert f'href="{url_parametros}"' in html_ambos
    assert "Configuraciones de bloqueo" not in html_ambos
    assert 'name="max_tramites_vencidos"' not in html_ambos
    assert 'name="limite_solicitudes"' not in html_ambos

    # Actor sin gestion.configurar NO ve el enlace a límites globales
    html_admin = _cliente(solo_admin.user).get(url_permisos).content.decode("utf-8")
    assert "Límites globales de mora" not in html_admin


# ---------------------------------------------------------------------------
# 4. Opción A en Usuarios: ficha rica, volver=usuario seguro, pill y O(1)
# ---------------------------------------------------------------------------


def test_opcion_a_usuarios_ficha_volver_seguro_listado_y_o1(
    settings: Any,
    django_assert_max_num_queries: Any,
) -> None:
    """Usuarios muestra estado real de presentación, volver=usuario sin open redirect y O(1)."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    admin = _crear_cuenta_local(
        "admin_op_a", "Admin Opcion A", grupos=("local_administracion",)
    )
    sol_habilitado = _crear_cuenta_local("sol_op_a_hab", "Alicia Habilitada")
    sol_bloqueado = _crear_cuenta_local("sol_op_a_bloq", "Bruno Bloqueado")
    sol_mora_cupo = _crear_cuenta_local("sol_op_a_mora", "Carla Mora")
    no_solicitante = _crear_cuenta_local("op_no_sol", "Diego Operador", grupos=())

    CambioBloqueoPresentacion.objects.create(
        titular=sol_bloqueado.user,
        autor=admin.user,
        alcance=Circuito.GASTO,
        tipo=Tipo.BLOQUEO,
        motivo="Bloqueo administrativo de prueba",
    )
    for i in range(3):
        _crear_compra_vencida(sol_mora_cupo.user, i)
    CambioBloqueoPresentacion.objects.create(
        titular=sol_mora_cupo.user,
        autor=admin.user,
        alcance=Circuito.FACTURACION,
        tipo=Tipo.CUPO,
        cupo=2,
        motivo="Cupo excepcional",
    )

    client = _cliente(admin.user)

    # 1. Ficha de usuario bloqueado: estado real + link ?volver=usuario + 0 escrituras
    url_ficha_bloq = reverse("cuentas:usuario_detalle", args=[sol_bloqueado.pk])
    resp_bloq = client.get(url_ficha_bloq)
    assert resp_bloq.status_code == 200
    html_bloq = resp_bloq.content.decode("utf-8")
    assert "Permisos de presentación" in html_bloq
    assert "Bloqueo administrativo de prueba" in html_bloq
    url_gestion_desde_ficha = (
        f"{reverse('gestion:permisos_solicitante', args=[sol_bloqueado.pk])}?volver=usuario"
    )
    assert f'href="{url_gestion_desde_ficha}"' in html_bloq

    # 2. Ficha de usuario con mora en Gastos y cupo en Facturación
    resp_mora = client.get(reverse("cuentas:usuario_detalle", args=[sol_mora_cupo.pk]))
    html_mora = resp_mora.content.decode("utf-8")
    assert "Bloqueado por mora" in html_mora
    assert "Cupo temporal restante: 2 solicitudes." in html_mora

    # 3. Usuario no solicitante no muestra bloque de Permisos de presentación
    html_nosol = (
        client.get(reverse("cuentas:usuario_detalle", args=[no_solicitante.pk]))
        .content.decode("utf-8")
    )
    assert "Permisos de presentación" not in html_nosol

    # 4. Navegar a permisos_solicitante?volver=usuario -> vuelve a la ficha y muestra Ver ficha
    resp_perm_volver = client.get(url_gestion_desde_ficha)
    assert resp_perm_volver.status_code == 200
    assert resp_perm_volver.context["listado"] == url_ficha_bloq
    assert resp_perm_volver.context["texto_volver"] == "Volver a la ficha del usuario"
    html_perm_volver = resp_perm_volver.content.decode("utf-8")
    assert "Volver a la ficha del usuario" in html_perm_volver
    assert "Ver ficha de usuario" in html_perm_volver

    # 5. Valores arbitrarios de volver -> rechazados (cae a gestion:permisos, cero open redirect)
    url_perm_base = reverse("gestion:permisos_solicitante", args=[sol_bloqueado.pk])
    for valor_malo in ("https://evil.invalid", "//evil.invalid", "otro", "../altas"):
        resp_malo = client.get(url_perm_base, {"volver": valor_malo})
        assert resp_malo.status_code == 200
        assert resp_malo.context["listado"] == reverse("gestion:permisos")
        assert resp_malo.context["texto_volver"] == "Volver a permisos"
        assert "evil.invalid" not in resp_malo.content.decode("utf-8")

    # 6. Listado de usuarios: pill "Presentación bloqueada" sólo en bloqueados + O(1) queries
    with CaptureQueriesContext(connection) as ctx_chico:
        resp_u1 = client.get(reverse("cuentas:usuarios"))
    assert resp_u1.status_code == 200
    assert resp_u1.context["bloqueados_presentacion_ids"] == {
        sol_bloqueado.pk,
        sol_mora_cupo.pk,
    }
    html_u1 = resp_u1.content.decode("utf-8")
    assert html_u1.count("Presentación bloqueada") == 2
    assert sol_habilitado.nombre_completo in html_u1
    assert 'data-live-filter' in html_u1
    assert 'id="usuarios-resultados"' in html_u1
    queries_chico = len(ctx_chico.captured_queries)

    for idx in range(20):
        _crear_cuenta_local(f"sol_op_a_extra_{idx:02d}", f"Extra Opcion A {idx:02d}")

    with django_assert_max_num_queries(queries_chico + 1):
        resp_u2 = client.get(reverse("cuentas:usuarios"))
    assert resp_u2.status_code == 200
    assert len(resp_u2.context["cuentas"]) == 25


# ---------------------------------------------------------------------------
# 5. POST de PermisosSolicitanteView intacto (bloqueo, retiro, cupo, 409, demo vs local)
# ---------------------------------------------------------------------------


def test_post_permisos_solicitante_conflicto_409_y_aislamiento_demo_local(
    settings: Any,
) -> None:
    """POST conserva bloqueo/retiro/cupo, conflicto 409 con Recargar y aislamiento demo/local."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = True

    admin_local = _crear_cuenta_local(
        "admin_post_2cb", "Admin Post", grupos=("local_administracion",)
    )
    titular_local = _crear_cuenta_local("tit_post_2cb", "Titular Local")

    call_command("preparar_administrador", username="admin_demo_post_2cb")
    admin_demo = get_user_model().objects.get(username="admin_demo_post_2cb")
    titular_demo = get_user_model().objects.create_user(
        username="tit_demo_post_2cb", email="tit.demo@example.invalid"
    )
    titular_demo.groups.add(Group.objects.get_or_create(name="demo_solicitante")[0])

    c_local = _cliente(admin_local.user)
    c_demo = _cliente(admin_demo)
    url_local = reverse("gestion:permisos_solicitante", args=[titular_local.pk])
    url_demo = reverse("gestion:permisos_solicitante_demo", args=[titular_demo.pk])

    # Aislamiento demo vs local
    assert c_local.get(url_demo).status_code == 404
    assert c_demo.get(url_local).status_code == 404
    assert c_demo.get(url_demo).status_code == 200

    # Bloqueo manual -> 302
    resp_local = c_local.get(url_local)
    assert resp_local.status_code == 200
    assert b'>Bloquear solicitudes</strong>' in resp_local.content
    r_bloq = c_local.post(
        url_local,
        {
            "revision": "0",
            "gasto-accion": AccionPermiso.BLOQUEAR,
            "gasto-motivo": "Bloqueo manual 2C-B",
        },
    )
    assert r_bloq.status_code == 302

    # Conflicto 409 con revisión vieja incluye botón Recargar permisos
    r_conf = c_local.post(
        url_local,
        {
            "revision": "0",
            "gasto-accion": AccionPermiso.HABILITAR,
            "gasto-motivo": "Intento obsoleto",
        },
    )
    assert r_conf.status_code == 409
    html_conf = r_conf.content.decode("utf-8")
    assert f'<a class="btn btn-secondary" href="{url_local}">Recargar permisos</a>' in html_conf

    # Retiro válido con revisión vigente
    rev_actual = CambioBloqueoPresentacion.objects.filter(
        titular=titular_local.user, autor__isnull=False
    ).first().pk
    r_hab = c_local.post(
        url_local,
        {
            "revision": str(rev_actual),
            "gasto-accion": AccionPermiso.HABILITAR,
            "gasto-motivo": "Retiro manual 2C-B",
        },
    )
    assert r_hab.status_code == 302

    # Cupo temporal en mora de Gastos
    for i in range(3):
        _crear_compra_vencida(titular_local.user, i)
    rev_mora = CambioBloqueoPresentacion.objects.filter(
        titular=titular_local.user, autor__isnull=False
    ).first().pk
    r_cupo = c_local.post(
        url_local,
        {
            "revision": str(rev_mora),
            "gasto-accion": AccionPermiso.HABILITAR,
            "gasto-cupo": "2",
            "gasto-motivo": "Cupo temporal 2C-B",
        },
    )
    assert r_cupo.status_code == 302
    assert CambioBloqueoPresentacion.objects.filter(
        titular=titular_local.user, tipo=Tipo.CUPO, cupo=2
    ).exists()


# ---------------------------------------------------------------------------
# 6. Higiene estricta de CSS y JS
# ---------------------------------------------------------------------------


def test_higiene_css_permisos_usuarios_y_js_filtro_vivo(settings: Any) -> None:
    """0 :root, 0 !important, 0 hex, 0 --ref-, 0 dashed en CSS; 0 innerHTML en filtro_vivo.js."""
    base = Path(settings.BASE_DIR) / "static"
    for rel in ("gestion/permisos.css", "identidad/usuarios.css"):
        raw = (base / rel).read_text(encoding="utf-8")
        limpio = re.sub(r"/\*.*?\*/", "", raw, flags=re.S)
        assert ":root" not in limpio, rel
        assert "!important" not in limpio, rel
        assert "--ref-" not in limpio, rel
        assert "dashed" not in limpio, rel
        assert re.search(r"#[0-9a-fA-F]{3,8}\b", limpio) is None, rel

    js_raw = (base / "js" / "filtro_vivo.js").read_text(encoding="utf-8")
    js_sin_comentarios = re.sub(r"/\*.*?\*/|//[^\n]*", "", js_raw, flags=re.S)
    assert "innerHTML" not in js_sin_comentarios
    assert "outerHTML" not in js_sin_comentarios
    assert "insertAdjacentHTML" not in js_sin_comentarios
    assert "DOMParser" in js_sin_comentarios
    assert "AbortController" in js_sin_comentarios
    assert "replaceChildren" in js_sin_comentarios
