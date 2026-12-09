"""Cobertura del punto de entrada público y su convivencia con las sesiones vigentes."""

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from identidad.models import CuentaLocal


@pytest.mark.parametrize(
    ("vista", "destino"),
    [
        ("cuentas:login", "portada"),
        ("cuentas:registro", "portada"),
        ("cuentas:recuperar", "cuentas:inicio"),
    ],
)
def test_destino_del_logo_en_los_formularios_publicos(
    client: Client, settings: Any, vista: str, destino: str
) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True

    response = client.get(reverse(vista))

    assert response.status_code == 200
    assert f'href="{reverse(destino)}" class="app-brand"' in response.content.decode()


@pytest.mark.parametrize("vista", ["portada", "cuentas:login", "cuentas:registro"])
def test_portada_y_formularios_comparten_el_selector_de_tema(
    client: Client, settings: Any, vista: str
) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True

    response = client.get(reverse(vista))

    assert response.status_code == 200
    html = response.content.decode()
    assert html.count("data-theme-panel hidden") == 1
    for opcion in ("light", "dark", "system"):
        assert f'data-theme-choice="{opcion}"' in html
    assert '/static/js/tema.js' in html


@pytest.mark.parametrize(
    ("vista", "campos"),
    [
        ("cuentas:login", ("id_password",)),
        ("cuentas:registro", ("id_password1", "id_password2")),
        ("cuentas:recuperar", ()),
    ],
)
def test_visibilidad_solo_en_los_campos_de_contrasena(
    client: Client, settings: Any, vista: str, campos: tuple[str, ...]
) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True

    response = client.get(reverse(vista))

    assert response.status_code == 200
    html = response.content.decode()
    assert html.count('class="btn-icon cuentas-clave-toggle"') == len(campos)
    assert html.count('aria-pressed="false" hidden') == len(campos)
    for campo in campos:
        assert f'aria-controls="{campo}"' in html


def test_enlace_de_recuperacion_invalido_ofrece_solicitar_otro(
    client: Client, settings: Any
) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True
    url = reverse("cuentas:reset_confirm", kwargs={"uidb64": "YQ", "token": "invalido"})

    response = client.get(url)

    assert response.status_code == 400
    html = response.content.decode()
    assert f'href="{reverse("cuentas:recuperar")}"' in html
    assert "Solicitar nuevo enlace" in html
    assert "cuentas-clave-toggle" not in html


@pytest.mark.parametrize("local", [True, False])
def test_portada_ofrece_ingreso_y_registro_solo_con_acceso_local(
    client: Client, settings: Any, local: bool
) -> None:
    settings.LOCAL_IDENTITY_ENABLED = local

    response = client.get(reverse("portada"))

    assert response.status_code == 200
    html = response.content.decode()
    assert "Asociación Cooperadora" in html
    assert "Gastos y reintegros" in html
    assert "Facturación y cobros" in html
    assert "/static/identidad/portada.css?v=2" in html
    assert (f'href="{reverse("cuentas:login")}"' in html) == local
    assert (f'href="{reverse("cuentas:registro")}"' in html) == local
    assert ("portada-cabecera-ingreso" in html) == local
    assert ("portada-pie-nav" in html) == local
    assert ("Cómo empezar" in html) == local
    assert ("Solicitá tu cuenta" in html) == local
    assert "Acceso de demostración" not in html
    assert 'href="/demo/' not in html
    assert ("El acceso al sistema todavía no está habilitado." in html) == (not local)


@pytest.mark.django_db
@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("tiene_cuenta", [True, False])
def test_portada_redirige_solo_a_la_cuenta_local_con_el_acceso_habilitado(
    client: Client, settings: Any, local: bool, tiene_cuenta: bool
) -> None:
    settings.LOCAL_IDENTITY_ENABLED = local
    user = get_user_model().objects.create_user(username="usuario_portada")
    if tiene_cuenta:
        CuentaLocal.objects.create(
            user=user,
            nombre_completo="Cuenta sintética",
            email="portada@example.invalid",
            estado=CuentaLocal.Estado.PENDIENTE,
        )
    client.force_login(user)

    response = client.get(reverse("portada"))

    if local and tiene_cuenta:
        assert response.status_code == 302
        assert response.url == reverse("cuentas:inicio")
        assert client.get(response.url).url == reverse("cuentas:estado")
    else:
        assert response.status_code == 200
        if local:
            assert client.get(reverse("cuentas:inicio")).status_code == 403
