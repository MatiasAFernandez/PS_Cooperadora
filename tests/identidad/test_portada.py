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
    ("local", "demo"), [(True, False), (False, True), (True, True), (False, False)]
)
def test_portada_ofrece_solo_los_accesos_habilitados(
    client: Client, settings: Any, local: bool, demo: bool
) -> None:
    settings.LOCAL_IDENTITY_ENABLED = local
    settings.DEMO_IDENTITY_ENABLED = demo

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
    assert ("portada-pie-nav" in html) == (local or demo)
    assert ("Cómo empezar" in html) == (local or demo)
    assert ("Solicitá tu cuenta" in html) == local
    assert ("Ingresá al portal" in html) == (demo and not local)
    demo_login = reverse("identidad:login")
    demo_inicio = reverse("identidad:inicio")
    assert (f'href="{demo_login}?next={demo_inicio}"' in html) == demo
    assert ("El acceso al sistema todavía no está habilitado." in html) == (not local and not demo)


@pytest.mark.django_db
@pytest.mark.parametrize("es_local", [True, False])
def test_portada_con_sesion_respeta_el_origen_y_sus_controles(
    client: Client, settings: Any, es_local: bool
) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = True
    user = get_user_model().objects.create_user(username="usuario_portada")
    if es_local:
        CuentaLocal.objects.create(
            user=user,
            nombre_completo="Cuenta sintética",
            email="portada@example.invalid",
            estado=CuentaLocal.Estado.PENDIENTE,
        )
    client.force_login(user)

    response = client.get(reverse("portada"))

    assert response.status_code == 302
    esperado = "cuentas:inicio" if es_local else "identidad:inicio"
    assert response.url == reverse(esperado)
    if es_local:
        assert client.get(response.url).url == reverse("cuentas:estado")
