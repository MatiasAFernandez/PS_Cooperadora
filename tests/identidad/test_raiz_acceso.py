"""Pruebas de redirección de la ruta raíz según el adaptador de identidad habilitado."""

import pytest
from django.test import Client
from django.urls import reverse


@pytest.mark.django_db
def test_raiz_redirige_a_cuentas_cuando_identidad_local_esta_activa(settings):
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False

    respuesta = Client().get("/")
    assert respuesta.status_code == 302
    assert respuesta["Location"] == reverse("cuentas:inicio")


@pytest.mark.django_db
def test_raiz_prioriza_cuentas_cuando_ambos_adaptadores_estan_activos(settings):
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = True

    respuesta = Client().get("/")
    assert respuesta.status_code == 302
    assert respuesta["Location"] == reverse("cuentas:inicio")


@pytest.mark.django_db
def test_raiz_redirige_a_demo_cuando_solo_demo_esta_activo(settings):
    settings.LOCAL_IDENTITY_ENABLED = False
    settings.DEMO_IDENTITY_ENABLED = True

    respuesta = Client().get("/")
    assert respuesta.status_code == 302
    assert respuesta["Location"] == reverse("identidad:inicio")


@pytest.mark.django_db
def test_raiz_devuelve_404_cuando_no_hay_adaptador_activo(settings):
    settings.LOCAL_IDENTITY_ENABLED = False
    settings.DEMO_IDENTITY_ENABLED = False

    respuesta = Client().get("/")
    assert respuesta.status_code == 404
