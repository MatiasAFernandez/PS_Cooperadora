"""Pruebas para catálogos dinámicos y parámetros operativos de gastos (Issue #89)."""

from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import Client
from django.urls import reverse

from gastos.forms import CentroCostoForm, ParametrosATPForm
from gastos.models import CentroCosto, ParametroOperativo
from gastos.services import (
    CLAVE_PARAMETRO_ATP_BASE,
    VALOR_DEFECTO_ATP_BASE,
    actualizar_parametro_decimal,
    obtener_base_imponible_atp,
    obtener_parametro_decimal,
)
from identidad.services import actor_para_usuario
from tests.gastos.conftest import issue_csrf_credentials
from tests.soporte_identidad import asegurar_cuenta_local

User = get_user_model()


# ---------------------------------------------------------------------------
# Pruebas de Modelos
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_creacion_centro_costo_valido() -> None:
    """Verifica que un CentroCosto se crea con código y nombre y está activo por defecto."""
    centro = CentroCosto.objects.create(
        codigo="lab-quimica",
        nombre="Laboratorio de Química",
    )
    assert centro.pk is not None
    assert centro.codigo == "lab-quimica"
    assert centro.nombre == "Laboratorio de Química"
    assert centro.activo is True
    assert str(centro) == "Laboratorio de Química"


@pytest.mark.django_db
def test_centro_costo_codigo_unico() -> None:
    """Verifica la unicidad del código de centro de costo."""
    CentroCosto.objects.create(codigo="cátedra-isi", nombre="Cátedra ISI")
    with pytest.raises(IntegrityError):
        CentroCosto.objects.create(codigo="cátedra-isi", nombre="Otra Cátedra")


@pytest.mark.django_db
def test_centro_costo_baja_logica() -> None:
    """Verifica la baja lógica de un centro de costo sin eliminarlo de la base."""
    centro = CentroCosto.objects.create(codigo="curso-2025", nombre="Curso 2025", activo=True)
    centro.activo = False
    centro.save(update_fields=["activo"])

    recuperado = CentroCosto.objects.get(pk=centro.pk)
    assert recuperado.activo is False


@pytest.mark.django_db
def test_creacion_parametro_operativo_valido() -> None:
    """Verifica la creación y representación de un ParametroOperativo."""
    param = ParametroOperativo.objects.create(
        clave="TEST_PARAM",
        valor_decimal=Decimal("12345.67"),
        descripcion="Parámetro de prueba",
    )
    assert param.pk is not None
    assert param.clave == "TEST_PARAM"
    assert param.valor_decimal == Decimal("12345.67")
    assert "TEST_PARAM: 12345.67" in str(param)


@pytest.mark.django_db
def test_parametro_operativo_clave_unica() -> None:
    """Verifica que no se admiten claves duplicadas en ParametroOperativo."""
    ParametroOperativo.objects.create(clave="CLAVE_DUPLICADA", valor_decimal=Decimal("10.00"))
    with pytest.raises(IntegrityError):
        ParametroOperativo.objects.create(clave="CLAVE_DUPLICADA", valor_decimal=Decimal("20.00"))


@pytest.mark.django_db
def test_parametro_operativo_modificado_por_opcional() -> None:
    """Garantiza que modificado_por puede ser nulo para no exigir usuarios obligatorios."""
    param = ParametroOperativo.objects.create(
        clave="SIN_USUARIO",
        valor_decimal=Decimal("50.00"),
        modificado_por=None,
    )
    assert param.modificado_por is None


# ---------------------------------------------------------------------------
# Pruebas de Servicios y Fallback Determinista
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_obtener_parametro_decimal_fallback() -> None:
    """Verifica que con la tabla vacía se retorna el valor por defecto sin excepciones."""
    assert ParametroOperativo.objects.count() == 0
    valor = obtener_parametro_decimal("PARAM_INEXISTENTE", Decimal("999.99"))
    assert valor == Decimal("999.99")


@pytest.mark.django_db
def test_obtener_parametro_decimal_existente() -> None:
    """Verifica que si existe el registro, retorna el valor persistido."""
    ParametroOperativo.objects.create(clave="PARAM_EXISTE", valor_decimal=Decimal("1500.50"))
    valor = obtener_parametro_decimal("PARAM_EXISTE", Decimal("999.99"))
    assert valor == Decimal("1500.50")


@pytest.mark.django_db
def test_obtener_base_imponible_atp_defaults() -> None:
    """Verifica el valor por defecto de base imponible ATP según SPEC-019."""
    assert obtener_base_imponible_atp() == VALOR_DEFECTO_ATP_BASE


@pytest.mark.django_db
def test_actualizar_parametro_decimal(demo_accounts: tuple[dict[str, Any], str]) -> None:
    """Verifica la creación y actualización atómica de parámetros con registro del actor."""
    accounts, _ = demo_accounts
    operador = accounts["demo_o"]
    actor_operador = actor_para_usuario(operador)
    assert actor_operador is not None

    # 1. Crear nuevo
    param = actualizar_parametro_decimal(
        clave=CLAVE_PARAMETRO_ATP_BASE,
        valor=Decimal("120000.00"),
        actor=actor_operador,
        descripcion="Nueva base ATP",
    )
    assert param.valor_decimal == Decimal("120000.00")
    assert param.modificado_por_id == operador.pk
    assert obtener_base_imponible_atp() == Decimal("120000.00")

    # 2. Actualizar existente
    param2 = actualizar_parametro_decimal(
        clave=CLAVE_PARAMETRO_ATP_BASE,
        valor=Decimal("150000.00"),
        actor=actor_operador,
        descripcion="Actualización base ATP",
    )
    assert param2.pk == param.pk
    assert param2.valor_decimal == Decimal("150000.00")
    assert obtener_base_imponible_atp() == Decimal("150000.00")


# ---------------------------------------------------------------------------
# Pruebas de Formularios
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_centro_costo_form_validacion() -> None:
    """Verifica validación, normalización y generación automática de código en CentroCostoForm."""
    form_valido = CentroCostoForm(
        data={"codigo": "LAB-QUIMICA", "nombre": "  Química  ", "activo": True}
    )
    assert form_valido.is_valid()
    assert form_valido.cleaned_data["codigo"] == "lab-quimica"
    assert form_valido.cleaned_data["nombre"] == "Química"

    # Sin informar código: se genera automáticamente en slug único a partir del nombre
    form_auto = CentroCostoForm(data={"nombre": "  Laboratorio de Electrónica  ", "activo": True})
    assert form_auto.is_valid()
    creado = form_auto.save()
    assert creado.codigo == "laboratorio-de-electronica"
    assert creado.nombre == "Laboratorio de Electrónica"

    # Un nombre duplicado case-insensitive es rechazado con error recuperable
    form_duplicado = CentroCostoForm(
        data={"nombre": "laboratorio de electrónica", "activo": True}
    )
    assert not form_duplicado.is_valid()
    assert "nombre" in form_duplicado.errors

    # Si otro nombre distinto normaliza al mismo slug, agrega sufijo incremental único
    form_colision = CentroCostoForm(data={"nombre": "Laboratorio de Electronica", "activo": True})
    assert form_colision.is_valid()
    creado_2 = form_colision.save()
    assert creado_2.codigo == "laboratorio-de-electronica-2"

    # Dos altas intercaladas cuyos nombres normalizan al mismo slug (validación previa al guardado)
    form_conc_1 = CentroCostoForm(data={"nombre": "Área Física", "activo": True})
    form_conc_2 = CentroCostoForm(data={"nombre": "Area Fisica", "activo": True})
    assert form_conc_1.is_valid()
    assert form_conc_2.is_valid()
    assert form_conc_1.cleaned_data["codigo"] == form_conc_2.cleaned_data["codigo"] == "area-fisica"
    c1 = form_conc_1.save()
    c2 = form_conc_2.save()
    assert c1.codigo == "area-fisica"
    assert c2.codigo == "area-fisica-2"

    # Código explícito duplicado entre validación y guardado devuelve ValidationError recuperable
    form_exp_1 = CentroCostoForm(
        data={"codigo": "cod-conc", "nombre": "Centro Uno", "activo": True}
    )
    form_exp_2 = CentroCostoForm(
        data={"codigo": "cod-conc", "nombre": "Centro Dos", "activo": True}
    )
    assert form_exp_1.is_valid()
    assert form_exp_2.is_valid()
    form_exp_1.save()
    with pytest.raises(ValidationError):
        form_exp_2.save()

    form_vacio = CentroCostoForm(data={"nombre": ""})
    assert not form_vacio.is_valid()
    assert "nombre" in form_vacio.errors


def test_parametros_atp_form_validacion() -> None:
    """Verifica validación de rangos y valores en ParametrosATPForm."""
    assert list(ParametrosATPForm.base_fields) == ["base_imponible_atp"]

    form_valido = ParametrosATPForm(data={"base_imponible_atp": "95000.00"})
    assert form_valido.is_valid()
    assert form_valido.cleaned_data["base_imponible_atp"] == Decimal("95000.00")

    form_negativo = ParametrosATPForm(data={"base_imponible_atp": "-100"})
    assert not form_negativo.is_valid()
    assert "base_imponible_atp" in form_negativo.errors
    assert "Ingresá un valor mayor o igual a 0." in form_negativo.errors["base_imponible_atp"]

    form_excedido = ParametrosATPForm(data={"base_imponible_atp": "10000000000.00"})
    assert not form_excedido.is_valid()
    assert "base_imponible_atp" in form_excedido.errors


# ---------------------------------------------------------------------------
# Pruebas de Vistas y Permisos
# ---------------------------------------------------------------------------


@pytest.fixture
def grupo_pago(db: Any) -> Group:
    """Grupo con capacidad gastos.registrar_pago."""
    grupo, _ = Group.objects.get_or_create(name="demo_gastos_pago")
    return grupo


@pytest.mark.django_db
def test_gestion_catalogos_permisos(
    client: Client,
    demo_accounts: tuple[dict[str, Any], str],
    grupo_pago: Group,
) -> None:
    """Verifica denegaciones y accesos a la vista de administración de catálogos."""
    accounts, password = demo_accounts
    url = reverse("gastos:gestion_catalogos")

    # 1. Anónimo -> redirige al acceso de demo
    resp_anon = client.get(url)
    assert resp_anon.status_code == 302

    # 2. Solicitante común (demo_a) -> 403 Forbidden
    client.login(username="demo_a", password=password)
    resp_solicitante = client.get(url)
    assert resp_solicitante.status_code == 403

    # 3. Lector global (demo_l) -> 403 Forbidden
    client.login(username="demo_l", password=password)
    resp_lector = client.get(url)
    assert resp_lector.status_code == 403

    # 4. Operadora (demo_o, gastos.decidir) -> 200 OK
    client.login(username="demo_o", password=password)
    resp_operadora = client.get(url)
    assert resp_operadora.status_code == 200
    assert resp_operadora.context["seccion"] == "centros"
    assert resp_operadora.context["atp_form"] is None
    assert client.get(url, {"seccion": "proveedores"}).status_code == 403

    resp_atp = client.get(url, {"seccion": "atp"})
    assert resp_atp.status_code == 200
    assert resp_atp.context["centro_form"] is None
    html_atp = resp_atp.content.decode("utf-8")
    assert "Parámetro de retención ATP" in html_atp
    assert 'id="catalog-action-dialog"' not in html_atp

    # 5. Usuario con gastos.registrar_pago -> 200 OK
    user_pago = User.objects.create_user(username="pagador", password=password)
    asegurar_cuenta_local(user_pago)
    user_pago.groups.add(grupo_pago)
    client.login(username="pagador", password=password)
    resp_pagador = client.get(url)
    assert resp_pagador.status_code == 200


@pytest.mark.django_db
def test_gestion_catalogos_crear_centro_post(
    client: Client,
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    """Verifica la creación exitosa de un CentroCosto mediante POST."""
    accounts, password = demo_accounts
    client.login(username="demo_o", password=password)
    url = reverse("gastos:gestion_catalogos")

    csrf_token = issue_csrf_credentials(client)
    post_data = {
        "csrfmiddlewaretoken": csrf_token,
        "action": "crear_centro",
        "codigo": "lab-sistemas",
        "nombre": "Laboratorio de Sistemas",
        "activo": "on",
    }
    resp = client.post(url, data=post_data)
    assert resp.status_code == 302
    assert resp.url == url

    centro = CentroCosto.objects.get(codigo="lab-sistemas")
    assert centro.nombre == "Laboratorio de Sistemas"
    assert centro.activo is True

    # Alta sin enviar código (flujo habitual desde el formulario simplificado)
    resp_auto = client.post(
        url,
        data={
            "csrfmiddlewaretoken": issue_csrf_credentials(client),
            "action": "crear_centro",
            "nombre": "Extensión Universitaria",
            "activo": "on",
            "next": f"{url}?seccion=centros",
        },
    )
    assert resp_auto.status_code == 302
    assert resp_auto.url == f"{url}?seccion=centros"
    centro_auto = CentroCosto.objects.get(codigo="extension-universitaria")
    assert centro_auto.nombre == "Extensión Universitaria"
    assert centro_auto.activo is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("nombre", "status_code"),
    [("Laboratorio de Sistemas", 302), ("x" * 151, 400)],
)
def test_gestion_catalogos_editar_solo_nombre(
    client: Client,
    demo_accounts: tuple[dict[str, Any], str],
    nombre: str,
    status_code: int,
) -> None:
    _, password = demo_accounts
    client.login(username="demo_o", password=password)
    centro = CentroCosto.objects.create(
        codigo="lab-sistemas", nombre="Sistemas", activo=True
    )
    url = reverse("gastos:gestion_catalogos")

    response = client.post(
        url,
        {
            "csrfmiddlewaretoken": issue_csrf_credentials(client),
            "action": "editar_centro",
            "centro_id": centro.pk,
            "nombre": nombre,
            "codigo": "otro-codigo",
            "activo": "",
        },
    )

    assert response.status_code == status_code
    centro.refresh_from_db()
    assert centro.codigo == "lab-sistemas"
    assert centro.activo is True
    if status_code == 302:
        assert response.url == url
        assert centro.nombre == nombre
    else:
        assert centro.nombre == "Sistemas"
        assert response.context["centro_editado_id"] == centro.pk
        formulario = response.context["centro_edicion_form"]
        assert formulario["nombre"].value() == nombre
        assert "nombre" in formulario.errors
        assert f'id="catalog-error-{centro.pk}"' in response.content.decode()


@pytest.mark.django_db
def test_gestion_catalogos_deniega_edicion_a_solicitante(
    client: Client,
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    _, password = demo_accounts
    client.login(username="demo_a", password=password)
    centro = CentroCosto.objects.create(codigo="lab-sistemas", nombre="Sistemas")

    response = client.post(
        reverse("gastos:gestion_catalogos"),
        {
            "csrfmiddlewaretoken": issue_csrf_credentials(client),
            "action": "editar_centro",
            "centro_id": centro.pk,
            "nombre": "Otro nombre",
        },
    )

    assert response.status_code == 403
    centro.refresh_from_db()
    assert centro.nombre == "Sistemas"


@pytest.mark.django_db
def test_gestion_catalogos_actualizar_atp_post(
    client: Client,
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    """Verifica la actualización de los parámetros de retención ATP mediante POST."""
    accounts, password = demo_accounts
    client.login(username="demo_o", password=password)
    url = reverse("gastos:gestion_catalogos")

    csrf_token = issue_csrf_credentials(client)
    post_data = {
        "csrfmiddlewaretoken": csrf_token,
        "action": "actualizar_atp",
        "base_imponible_atp": "110000.00",
    }
    resp = client.post(url, data=post_data)
    assert resp.status_code == 302
    assert resp.url == url

    assert obtener_base_imponible_atp() == Decimal("110000.00")

    resp_error = client.post(url, data={**post_data, "base_imponible_atp": "-50"})
    assert resp_error.status_code == 400
    assert resp_error.context["seccion"] == "atp"
    assert resp_error.context["catalogos_next_url"] == f"{url}?seccion=atp"
    assert resp_error.context["atp_form"].errors["base_imponible_atp"]
    assert resp_error.context["centro_form"] is None


@pytest.mark.django_db
def test_centro_costo_toggle_activo(
    client: Client,
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    """Verifica activar/desactivar un centro de costo mediante toggle."""
    accounts, password = demo_accounts
    centro = CentroCosto.objects.create(
        codigo="lab-redes", nombre="Laboratorio de Redes", activo=True
    )
    toggle_url = reverse("gastos:centro_costo_toggle", kwargs={"pk": centro.pk})
    catalogos_url = reverse("gastos:gestion_catalogos")

    # GET no permitido
    client.login(username="demo_o", password=password)
    resp_get = client.get(toggle_url)
    assert resp_get.status_code == 405

    # POST sin estado destino o con valor inválido → 400 sin mutar
    csrf_token = issue_csrf_credentials(client)
    resp_bad = client.post(toggle_url, data={"csrfmiddlewaretoken": csrf_token})
    assert resp_bad.status_code == 400
    resp_invalid = client.post(
        toggle_url, data={"csrfmiddlewaretoken": csrf_token, "activo": "talvez"}
    )
    assert resp_invalid.status_code == 400
    centro.refresh_from_db()
    assert centro.activo is True

    # POST desactiva y repetir el mismo POST es idempotente (no vuelve a activar)
    resp_post1 = client.post(toggle_url, data={"csrfmiddlewaretoken": csrf_token, "activo": "0"})
    assert resp_post1.status_code == 302
    assert resp_post1.url == catalogos_url
    centro.refresh_from_db()
    assert centro.activo is False

    resp_post1_rep = client.post(
        toggle_url,
        data={
            "csrfmiddlewaretoken": csrf_token,
            "activo": "0",
            "next": f"{catalogos_url}?seccion=proveedores",
        },
    )
    assert resp_post1_rep.status_code == 302
    assert resp_post1_rep.url == catalogos_url
    centro.refresh_from_db()
    assert centro.activo is False

    # POST reactiva y repetir el mismo POST conserva activo=True
    resp_post2 = client.post(toggle_url, data={"csrfmiddlewaretoken": csrf_token, "activo": "1"})
    assert resp_post2.status_code == 302
    centro.refresh_from_db()
    assert centro.activo is True

    resp_post2_rep = client.post(
        toggle_url,
        data={
            "csrfmiddlewaretoken": csrf_token,
            "activo": "1",
            "next": f"http://testserver{catalogos_url}?seccion=centros",
        },
    )
    assert resp_post2_rep.status_code == 302
    assert resp_post2_rep.url == catalogos_url
    centro.refresh_from_db()
    assert centro.activo is True


@pytest.mark.django_db
def test_gestion_catalogos_ui_sin_chevrons_con_dialog_y_degradacion_sin_js(
    client: Client,
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    """Verifica los modales de centros y su respaldo sin JavaScript."""
    _, password = demo_accounts
    client.login(username="demo_o", password=password)
    centro = CentroCosto.objects.create(
        codigo="lab-ux-162", nombre="Laboratorio UX 162", activo=True
    )
    url = reverse("gastos:gestion_catalogos")

    html = client.get(url).content.decode("utf-8")
    assert "ui-details--btn" not in html
    assert "ui-details" not in html
    assert 'id="catalog-action-dialog"' in html
    assert "data-catalog-dialog" in html
    assert 'data-catalog-modal-source="editar"' in html
    assert 'data-modal-title="Editar centro de costo"' in html
    assert 'role="switch"' in html
    assert 'aria-checked="true"' in html
    assert 'aria-label="Desactivar Laboratorio UX 162"' in html
    assert '<input type="hidden" name="activo" value="0">' in html
    assert 'aria-label="Editar Laboratorio UX 162"' in html
    assert "Guardar cambios" in html
    assert "data-catalog-cancel-create" in html
    assert "data-catalog-modal-cancel" in html
    # No exige ni muestra columna/input técnico de código al usuario
    assert '<th scope="col">Código</th>' not in html
    assert 'name="codigo"' not in html
    assert 'data-catalog-modal-source="crear"' in html

    # Error de edición reabre el modal automáticamente y mantiene respaldo open sin JS
    resp_err = client.post(
        url,
        {
            "csrfmiddlewaretoken": issue_csrf_credentials(client),
            "action": "editar_centro",
            "centro_id": centro.pk,
            "nombre": "",
        },
    )
    assert resp_err.status_code == 400
    html_err = resp_err.content.decode("utf-8")
    assert 'data-modal-auto-open="1"' in html_err
    assert f'id="catalog-error-{centro.pk}"' in html_err
    assert 'aria-invalid="true"' in html_err

    # Error de alta mantiene abierto el panel + Nuevo centro sin JS y marca auto-open para <dialog>
    resp_alta_err = client.post(
        url,
        {
            "csrfmiddlewaretoken": issue_csrf_credentials(client),
            "action": "crear_centro",
            "codigo": "",
            "nombre": "",
        },
    )
    assert resp_alta_err.status_code == 400
    html_alta_err = resp_alta_err.content.decode("utf-8")
    assert (
        '<details class="catalog-add" data-catalog-create '
        'data-catalog-modal-source="crear" data-modal-title="Nuevo centro de costo" '
        'open data-modal-auto-open="1">'
    ) in html_alta_err
    assert 'aria-invalid="true"' in html_alta_err
