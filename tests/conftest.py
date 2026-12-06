"""Configuración global de la suite de pruebas."""

from typing import Any

import pytest


@pytest.fixture(autouse=True)
def _fast_password_hashers(settings: Any) -> None:
    """Configura MD5PasswordHasher para acelerar la suite de pruebas."""
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


@pytest.fixture(autouse=True)
def _http_test_client_defaults(settings: Any) -> None:
    """Permite usar el cliente HTTP de pruebas aun cuando CI corre con DJANGO_DEBUG=false."""
    settings.SECURE_SSL_REDIRECT = False
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
