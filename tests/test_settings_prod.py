"""Pruebas de endurecimiento condicional (DEBUG=False) y empaquetado de despliegue."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured

from cooperadora.settings import _database_from_url

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_database_from_url_parsea_postgres_con_sslmode() -> None:
    cfg = _database_from_url(
        "postgresql://user_sint:clave_sint@db.ejemplo.test:5433/coop_db?sslmode=require"
    )
    assert cfg["ENGINE"] == "django.db.backends.postgresql"
    assert cfg["NAME"] == "coop_db"
    assert cfg["USER"] == "user_sint"
    assert cfg["PASSWORD"] == "clave_sint"
    assert cfg["HOST"] == "db.ejemplo.test"
    assert cfg["PORT"] == "5433"
    assert cfg["OPTIONS"] == {"sslmode": "require"}


def test_database_from_url_rechaza_esquema_no_postgres() -> None:
    with pytest.raises(ImproperlyConfigured):
        _database_from_url("sqlite:///tmp/local.db")


def test_manage_check_deploy_sin_advertencias_con_entorno_prod_sintetico() -> None:
    env = os.environ.copy()
    env.update(
        {
            "DJANGO_DEBUG": "0",
            "DJANGO_SECRET_KEY": "sintetica-clave-de-prueba-para-check-deploy-2026-!@#987654321",
            "DJANGO_ALLOWED_HOSTS": "cooperadora.ejemplo.test",
            "DJANGO_CSRF_TRUSTED_ORIGINS": "https://cooperadora.ejemplo.test",
            "LOCAL_IDENTITY_ENABLED": "1",
            "DEMO_IDENTITY_ENABLED": "0",
            "LOCAL_PUBLIC_BASE_URL": "https://cooperadora.ejemplo.test",
            "AVISOS_PUBLIC_BASE_URL": "https://cooperadora.ejemplo.test",
            "POSTGRES_HOST": "127.0.0.1",
        }
    )
    resultado = subprocess.run(
        [sys.executable, "manage.py", "check", "--deploy", "--fail-level", "WARNING"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert resultado.returncode == 0, (
        f"check --deploy reportó advertencias o errores:\n"
        f"STDOUT: {resultado.stdout}\nSTDERR: {resultado.stderr}"
    )
