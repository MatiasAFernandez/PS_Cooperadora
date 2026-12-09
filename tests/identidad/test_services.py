"""CT-01 a CT-03: sesión local y capacidades resueltas en servidor."""

from dataclasses import FrozenInstanceError

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, RequestFactory
from django.urls import reverse

from identidad.models import CuentaLocal
from identidad.services import (
    Actor,
    actor_para_usuario,
    has_capability,
    resolve_actor,
    usuarios_con_capacidad,
)
from tests.soporte_identidad import asegurar_cuenta_local

CLAVE_SINTETICA = "solo-prueba-local"
CAPACIDADES_SOLICITANTE = frozenset({"gastos.presentar", "gastos.consultar_propias"})


@pytest.fixture
def solicitante(db, settings):
    settings.LOCAL_IDENTITY_ENABLED = True
    user = get_user_model().objects.create_user("solicitante", password=CLAVE_SINTETICA)
    user.groups.add(Group.objects.get_or_create(name="gastos_solicitante")[0])
    return asegurar_cuenta_local(user)


def _request_con_sesion(client: Client):
    request = RequestFactory().get(reverse("cuentas:inicio"))
    request.session = client.session
    return request


def test_ct01_solo_sesion_valida_y_cuenta_activa_producen_actor(solicitante, client) -> None:
    user = solicitante.user
    assert resolve_actor(_request_con_sesion(client)) is None
    assert not client.login(username=user.username, password="incorrecta")
    assert resolve_actor(_request_con_sesion(client)) is None

    assert client.login(username=user.username, password=CLAVE_SINTETICA)
    actor = resolve_actor(_request_con_sesion(client))
    assert actor == Actor(
        subject_id=user.pk,
        capabilities=CAPACIDADES_SOLICITANTE,
        email_registrado=solicitante.email,
    )
    with pytest.raises(FrozenInstanceError):
        actor.subject_id = 999
    with pytest.raises(AttributeError):
        actor.capabilities.add("gastos.decidir")

    client.logout()
    assert resolve_actor(_request_con_sesion(client)) is None

    client.force_login(user)
    user.is_active = False
    user.save(update_fields=["is_active"])
    assert resolve_actor(_request_con_sesion(client)) is None
    assert not client.login(username=user.username, password=CLAVE_SINTETICA)


@pytest.mark.parametrize("local_habilitada", [True, False])
def test_ct02_rutas_demo_retiradas(client, settings, local_habilitada) -> None:
    settings.LOCAL_IDENTITY_ENABLED = local_habilitada
    settings.DEBUG = False

    for url in ("/demo/", "/demo/acceso/"):
        response = client.get(url)
        assert response.status_code == 404
        destino = reverse("cuentas:login" if local_habilitada else "portada")
        assert f'href="{destino}" class="btn btn-primary"' in response.content.decode()


def test_ct02_acceso_local_deshabilitado_invalida_la_sesion(solicitante, client, settings) -> None:
    client.force_login(solicitante.user)
    assert resolve_actor(_request_con_sesion(client)) is not None

    settings.LOCAL_IDENTITY_ENABLED = False
    assert actor_para_usuario(solicitante.user) is None
    assert resolve_actor(_request_con_sesion(client)) is None
    assert not usuarios_con_capacidad("gastos.presentar").exists()
    assert client.get(reverse("gastos:lista")).status_code == 403


@pytest.mark.parametrize(
    "estado", [None, CuentaLocal.Estado.APROBADA, CuentaLocal.Estado.PENDIENTE]
)
def test_capacidades_requieren_cuenta_aprobada_y_correo_verificado(solicitante, estado) -> None:
    user = get_user_model().objects.create_user("cuenta_no_operativa")
    user.groups.set(solicitante.user.groups.all())
    if estado is not None:
        CuentaLocal.objects.create(
            user=user,
            nombre_completo="Cuenta no operativa",
            email="cuenta.no.operativa@example.invalid",
            estado=estado,
            email_verificado_en=(
                solicitante.email_verificado_en if estado == CuentaLocal.Estado.PENDIENTE else None
            ),
        )

    assert actor_para_usuario(user) is None
    elegibles = usuarios_con_capacidad("gastos.presentar").values_list("pk", flat=True)
    assert list(elegibles) == [solicitante.user_id]


def test_ct02_datos_del_cliente_y_grupos_desconocidos_no_conceden_capacidades(
    solicitante, client
) -> None:
    client.force_login(solicitante.user)
    url = reverse("cuentas:inicio")
    response = client.get(
        f"{url}?subject_id=999&capabilities=gastos.decidir",
        HTTP_X_USER="otro_usuario",
        HTTP_X_GROUPS="gastos_operacion",
    )
    assert response.status_code == 200
    actor = response.context["actor"]
    assert actor.subject_id == solicitante.user_id
    assert not has_capability(actor, "gastos.decidir")
    assert has_capability(actor, "gastos.presentar")
    assert not has_capability(actor, "gastos.no_existe")
    assert not has_capability(None, "gastos.presentar")

    form_request = RequestFactory().post(
        url, {"subject_id": "999", "capabilities": "gastos.decidir"}
    )
    form_request.session = client.session
    assert resolve_actor(form_request) == actor

    solicitante.user.groups.add(Group.objects.create(name="grupo_desconocido"))
    assert resolve_actor(_request_con_sesion(client)).capabilities == actor.capabilities

    # Los atributos de la solicitud tampoco reemplazan una sesión verificada.
    request = RequestFactory().get(f"{url}?subject_id=999")
    request.actor = Actor(subject_id=999, capabilities=frozenset({"gastos.decidir"}))
    request.user = solicitante.user
    assert resolve_actor(request) is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("grupo", "capacidades"),
    [
        ("gastos_solicitante", CAPACIDADES_SOLICITANTE),
        ("gastos_operacion", {"gastos.consultar_todas", "gastos.decidir"}),
        ("gastos_lectura", {"gastos.consultar_todas", "gastos.consultar_adjuntos"}),
    ],
)
def test_perfiles_locales_tienen_solo_las_capacidades_de_su_grupo(
    settings, grupo, capacidades
) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True
    user = get_user_model().objects.create_user("perfil")
    asegurar_cuenta_local(user)
    user.groups.add(Group.objects.get_or_create(name=grupo)[0])

    actor = actor_para_usuario(user)
    assert actor is not None
    assert actor.capabilities == capacidades


@pytest.mark.django_db
def test_ct03_staff_superusuario_y_cuenta_sin_grupo_no_tienen_permiso(settings) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True
    user_model = get_user_model()
    users = [
        user_model.objects.create_user("sin_grupo"),
        user_model.objects.create_user("staff", is_staff=True),
        user_model.objects.create_superuser("superusuario", password=CLAVE_SINTETICA),
    ]
    for user in users:
        asegurar_cuenta_local(user)
        actor = actor_para_usuario(user)
        assert actor is not None
        assert actor.capabilities == frozenset()
        assert not has_capability(actor, "gastos.decidir")


def test_ct03_altas_y_revocaciones_rigen_en_la_siguiente_peticion(solicitante, client) -> None:
    user = solicitante.user
    client.force_login(user)
    before = resolve_actor(_request_con_sesion(client))
    assert before.capabilities == CAPACIDADES_SOLICITANTE

    user.groups.add(Group.objects.get_or_create(name="gastos_operacion")[0])
    combinado = resolve_actor(_request_con_sesion(client))
    assert has_capability(combinado, "gastos.decidir")
    assert has_capability(combinado, "gastos.consultar_todas")

    user.groups.clear()
    after = resolve_actor(_request_con_sesion(client))
    assert after.capabilities == frozenset()
    assert before.capabilities == CAPACIDADES_SOLICITANTE
