"""Pruebas de la configuración administrable de bloqueo por mora en Gastos."""

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from comunes.models import Circuito
from gastos.models import (
    CambioLimiteMoraGastos,
    ConfiguracionMoraGastos,
    EstadoSolicitud,
    PagoExterno,
    TipoFlujoGasto,
)
from gastos.services import (
    MAX_TRAMITES_MORA_PERMITIDOS,
    cambiar_limite_mora_gastos,
    limite_mora_gastos,
    verificar_deuda_documental_solicitante,
)
from identidad.models import CambioBloqueoPresentacion, TipoCambioPermiso
from identidad.services import actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db


def _crear_compra_vencida(solicitante: Any, indice: int, dias_atras: int = 45) -> None:
    fecha_pago = timezone.localdate() - timedelta(days=dias_atras)
    solicitud = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto=f"Compra directa vencida #{indice}",
        monto_estimado=Decimal("35000.00"),
        estado=EstadoSolicitud.ACEPTADA,
    )
    solicitud.tipo_flujo = TipoFlujoGasto.COMPRA_DIRECTA
    solicitud.save(update_fields=["tipo_flujo"])
    PagoExterno.objects.create(
        solicitud=solicitud,
        importe=Decimal("35000.00"),
        moneda="ARS",
        fecha_pago=fecha_pago,
        referencia_externa=f"TRF-MORA-{indice}",
        referencia_documental=f"doc-mora-{indice}",
        huella_idempotencia=f"huella-mora-{solicitante.pk}-{indice}",
        monto_bruto=Decimal("35000.00"),
        monto_retencion_atp=Decimal("0.00"),
        referencia_atp="",
    )


def _cliente_autenticado(user: Any, *, enforce_csrf_checks: bool = False) -> Client:
    client = Client(enforce_csrf_checks=enforce_csrf_checks)
    client.force_login(user)
    return client


def _crear_configurador(create_actor: Any, username: str) -> tuple[Any, Any]:
    user, _ = create_actor(username, [])
    grupo_cfg, _ = Group.objects.get_or_create(name="gestion_configuracion")
    user.groups.add(grupo_cfg)
    return user, actor_para_usuario(user)


def test_limite_mora_gastos_default_cero_y_auditoria(create_actor: Any) -> None:
    """Default=2 sin fila; 0 se preserva sin fallback; guardar igual no duplica historial."""
    admin_user, admin_actor = _crear_configurador(create_actor, "admin_cfg_mora_srv")
    _, sin_perm_actor = create_actor("op_sin_cfg_mora", ["gastos.decidir"])

    assert limite_mora_gastos() == MAX_TRAMITES_MORA_PERMITIDOS == 2

    with pytest.raises(PermissionDenied):
        cambiar_limite_mora_gastos(sin_perm_actor, 1)

    with pytest.raises(ValidationError):
        cambiar_limite_mora_gastos(admin_actor, -1)

    # Guardar 0 (tolerancia cero) debe devolver 0 y NO caer al default 2
    cambiar_limite_mora_gastos(admin_actor, 0)
    assert limite_mora_gastos() == 0
    assert ConfiguracionMoraGastos.objects.get(pk=1).max_tramites_vencidos == 0

    # Repetir 0 no crea fila duplicada en el historial
    cambiar_limite_mora_gastos(admin_actor, 0)
    assert CambioLimiteMoraGastos.objects.count() == 1

    # Subir a 3 registra un segundo cambio ordenado del más reciente al más antiguo
    cambiar_limite_mora_gastos(admin_actor, 3)
    assert limite_mora_gastos() == 3
    assert list(
        CambioLimiteMoraGastos.objects.values_list("autor_id", "anterior", "nuevo")
    ) == [
        (admin_user.pk, 0, 3),
        (admin_user.pk, 2, 0),
    ]


def test_permisos_pestana_gastos_ui_validacion_permisos_y_efecto_real(
    create_actor: Any,
) -> None:
    """Flujo HTTP completo de Bloqueo por mora — Gastos en Hub Configuración → Parámetros."""
    solicitante, _ = create_actor(
        "solic_bloqueo_gastos_cfg", ["gastos.presentar", "gastos.consultar_propias"]
    )
    operador, _ = create_actor("op_permisos_gastos_cfg", ["gastos.decidir"])
    url_config = reverse("gestion:configuracion", args=["GASTO"])
    url_parametros = f"{url_config}?seccion=parametros"
    url_permisos = reverse("gestion:permisos")
    url_presentar = reverse("gastos:presentar")

    admin_client = _cliente_autenticado(operador)
    solic_client = _cliente_autenticado(solicitante)

    # Sin gestion.configurar: POST rechazado con 403
    assert (
        admin_client.post(
            url_config,
            {"action": "actualizar_mora_gastos", "max_tramites_vencidos": "1"},
        ).status_code
        == 403
    )

    # Habilitar grupo gestion_configuracion (concede gestion.configurar)
    grupo_cfg, _ = Group.objects.get_or_create(name="gestion_configuracion")
    operador.groups.add(grupo_cfg)

    # Un actor con sólo gestion.configurar que ingresa a /gestion/permisos/ redirige a Parámetros
    resp_redir = admin_client.get(url_permisos)
    assert resp_redir.status_code == 302
    assert resp_redir.url == url_parametros

    # GET ?seccion=parametros muestra Bloqueo por mora — Gastos con default 2 y contrato sin JS
    resp_get = admin_client.get(url_config, {"seccion": "parametros"})
    assert resp_get.status_code == 200
    assert resp_get.context["seccion"] == "parametros"
    assert resp_get.context["mora_gastos_form"]["max_tramites_vencidos"].value() == 2
    html = resp_get.content.decode("utf-8")
    assert "Bloqueo por mora — Gastos" in html
    assert '<input type="hidden" name="action" value="actualizar_mora_gastos">' in html
    assert 'name="max_tramites_vencidos"' in html

    # CSRF obligatorio en POST
    csrf_client = _cliente_autenticado(operador, enforce_csrf_checks=True)
    assert (
        csrf_client.post(
            url_config,
            {"action": "actualizar_mora_gastos", "max_tramites_vencidos": "1"},
        ).status_code
        == 403
    )

    # Entradas inválidas y acción desconocida → HTTP 400 sin crear configuración
    for valor_invalido in ("-1", "1.5", "texto", ""):
        resp_err = admin_client.post(
            url_config,
            {"action": "actualizar_mora_gastos", "max_tramites_vencidos": valor_invalido},
        )
        assert resp_err.status_code == 400
        assert resp_err.context["seccion"] == "parametros"

    assert (
        admin_client.post(
            url_config,
            {"action": "accion_desconocida", "max_tramites_vencidos": "1"},
        ).status_code
        == 400
    )
    assert not ConfiguracionMoraGastos.objects.exists()

    # Con 1 compra vencida y default 2, el solicitante todavía puede presentar
    _crear_compra_vencida(solicitante, 1)
    assert solic_client.get(url_presentar).context["resumen_deuda"].tiene_bloqueo is False

    # Cambiar límite a 0 (tolerancia cero): ahora 1 compra vencida bloquea nuevas presentaciones
    resp_cero = admin_client.post(
        url_config,
        {"action": "actualizar_mora_gastos", "max_tramites_vencidos": "0"},
    )
    assert resp_cero.status_code == 302
    assert resp_cero.url == f"{url_parametros}#bloqueo-mora-gastos"
    assert limite_mora_gastos() == 0

    resp_bloq = solic_client.get(url_presentar)
    assert resp_bloq.status_code == 200
    assert resp_bloq.context["resumen_deuda"].tiene_bloqueo is True
    assert resp_bloq.context["resumen_deuda"].max_mora_permitida == 0

    # Agregar 2 compras vencidas más (total 3) y subir límite a 3 → vuelve a habilitar
    _crear_compra_vencida(solicitante, 2)
    _crear_compra_vencida(solicitante, 3)
    resp_tres = admin_client.post(
        url_config,
        {"action": "actualizar_mora_gastos", "max_tramites_vencidos": "3"},
    )
    assert resp_tres.status_code == 302
    assert solic_client.get(url_presentar).context["resumen_deuda"].tiene_bloqueo is False

    # Bajar límite a 2 → vuelve a bloquear con 3 vencidas
    assert (
        admin_client.post(
            url_config,
            {"action": "actualizar_mora_gastos", "max_tramites_vencidos": "2"},
        ).status_code
        == 302
    )
    assert solic_client.get(url_presentar).context["resumen_deuda"].tiene_bloqueo is True

    # El historial muestra los 3 cambios en orden inverso
    assert list(CambioLimiteMoraGastos.objects.values_list("anterior", "nuevo")) == [
        (3, 2),
        (0, 3),
        (2, 0),
    ]
    html_hist = admin_client.get(url_config, {"seccion": "parametros"}).content.decode("utf-8")
    assert "Historial de cambios" in html_hist
    assert "De 3 a 2 trámites" in html_hist
    assert "De 2 a 0 trámites" in html_hist


def test_historial_limite_gastos_paginado_e_independiente_de_facturacion(
    create_actor: Any,
) -> None:
    """Más de 10 cambios paginan con mora_gastos_page en Parámetros y bloqueos."""
    admin_user, admin_actor = _crear_configurador(create_actor, "admin_pag_mora_gastos")

    for nuevo in range(1, 13):
        cambiar_limite_mora_gastos(admin_actor, nuevo)

    client = _cliente_autenticado(admin_user)
    url = reverse("gestion:configuracion", args=["GASTO"])

    p1 = client.get(url, {"seccion": "parametros"})
    assert p1.status_code == 200
    assert len(p1.context["historial_mora_gastos"]) == 10
    assert "siguiente" in p1.context["enlaces_mora_gastos"]

    p2 = client.get(url, {"seccion": "parametros", "mora_gastos_page": "2"})
    assert p2.status_code == 200
    assert p2.context["abrir_historial_mora_gastos"] is True
    assert len(p2.context["historial_mora_gastos"]) == 2
    assert "anterior" in p2.context["enlaces_mora_gastos"]


def test_cupo_temporal_prevalece_con_limite_cero_en_gastos(create_actor: Any) -> None:
    """Un cupo temporal de Gestión → Permisos habilita a presentar aun con límite 0."""
    admin_user, admin_actor = _crear_configurador(create_actor, "admin_cupo_cero")
    solicitante, solic_actor = create_actor(
        "solic_cupo_cero", ["gastos.presentar", "gastos.consultar_propias"]
    )
    cambiar_limite_mora_gastos(admin_actor, 0)
    _crear_compra_vencida(solicitante, 1)

    resumen_bloqueado = verificar_deuda_documental_solicitante(solic_actor)
    assert resumen_bloqueado.tiene_bloqueo is True

    CambioBloqueoPresentacion.objects.create(
        titular=solicitante,
        autor=admin_user,
        alcance=Circuito.GASTO,
        tipo=TipoCambioPermiso.CUPO,
        cupo=1,
        motivo="Urgencia operativa validada",
    )
    resumen_con_cupo = verificar_deuda_documental_solicitante(solic_actor)
    assert resumen_con_cupo.tiene_bloqueo is False
    assert resumen_con_cupo.cupo_restante == 1


def test_verificar_deuda_con_o_sin_vencimientos_conserva_una_sola_consulta(
    create_actor: Any,
    django_assert_num_queries: Any,
) -> None:
    """Evaluar deuda con límite en BD conserva 1 sola consulta SQL vía Subquery."""
    solicitante, solic_actor = create_actor(
        "solic_sin_vencidas_budget", ["gastos.presentar", "gastos.consultar_propias"]
    )
    ConfiguracionMoraGastos.objects.create(pk=1, max_tramites_vencidos=0)

    with django_assert_num_queries(1):
        resumen = verificar_deuda_documental_solicitante(solic_actor)

    assert resumen.tiene_bloqueo is False
    assert resumen.total_en_mora == 0

    _crear_compra_vencida(solicitante, 1)
    ConfiguracionMoraGastos.objects.filter(pk=1).update(max_tramites_vencidos=2)
    with django_assert_num_queries(1):
        resumen_uno = verificar_deuda_documental_solicitante(solic_actor)
    assert resumen_uno.tiene_bloqueo is False
    assert resumen_uno.max_mora_permitida == 2
