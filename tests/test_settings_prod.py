"""Pruebas de endurecimiento condicional (DEBUG=False) y empaquetado de despliegue."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from dotenv import dotenv_values

from cooperadora.settings import _database_from_url

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_database_from_url_parsea_postgres_con_sslmode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POSTGRES_DISABLE_SERVER_SIDE_CURSORS", raising=False)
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
    assert cfg["CONN_HEALTH_CHECKS"] is True
    assert cfg["DISABLE_SERVER_SIDE_CURSORS"] is True

    monkeypatch.setenv("POSTGRES_DISABLE_SERVER_SIDE_CURSORS", "false")
    cfg_false = _database_from_url(
        "postgresql://user_sint:clave_sint@db.ejemplo.test:5433/coop_db?sslmode=require"
    )
    assert cfg_false["DISABLE_SERVER_SIDE_CURSORS"] is False


def test_database_from_url_rechaza_esquema_no_postgres() -> None:
    with pytest.raises(ImproperlyConfigured):
        _database_from_url("sqlite:///tmp/local.db")


def test_rutas_de_acceso_usan_cuentas_locales() -> None:
    assert not hasattr(settings, "DEMO_" + "IDENTITY_ENABLED")
    assert settings.LOGIN_URL == "cuentas:login"
    assert settings.LOGIN_REDIRECT_URL == "cuentas:inicio"


def test_manage_check_deploy_sin_advertencias_con_entorno_prod_sintetico() -> None:
    env = os.environ.copy()
    env.update(
        {
            "DJANGO_DEBUG": "0",
            "DJANGO_SECRET_KEY": "sintetica-clave-de-prueba-para-check-deploy-2026-!@#987654321",
            "DJANGO_ALLOWED_HOSTS": "cooperadora.ejemplo.test",
            "DJANGO_CSRF_TRUSTED_ORIGINS": "https://cooperadora.ejemplo.test",
            "LOCAL_IDENTITY_ENABLED": "1",
            "LOCAL_PUBLIC_BASE_URL": "https://cooperadora.ejemplo.test",
            "AVISOS_PUBLIC_BASE_URL": "https://cooperadora.ejemplo.test",
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PASSWORD": "ci_synthetic_password",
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


@pytest.mark.parametrize(
    "secret_key",
    [None, "", "   ", "insecure-development-key"],
)
def test_debug_false_falla_si_falta_secret_key_o_usa_valor_de_desarrollo(
    secret_key: str | None,
) -> None:
    """Con DJANGO_DEBUG=false el arranque debe fallar si falta DJANGO_SECRET_KEY."""
    env = os.environ.copy()
    env.pop("DJANGO_SECRET_KEY", None)
    env["DJANGO_DEBUG"] = "0"
    if secret_key is not None:
        env["DJANGO_SECRET_KEY"] = secret_key

    # Aísla el subproceso del .env local del desarrollador para probar la ausencia real.
    codigo = (
        "import dotenv, os, django; "
        "dotenv.load_dotenv = lambda *a, **k: False; "
        "os.environ['DJANGO_SETTINGS_MODULE'] = 'cooperadora.settings'; "
        "django.setup()"
    )
    resultado = subprocess.run(
        [sys.executable, "-c", codigo],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert resultado.returncode != 0
    assert "ImproperlyConfigured" in resultado.stderr
    assert "DJANGO_SECRET_KEY" in resultado.stderr


@pytest.mark.parametrize(
    ("behind_proxy", "expected_header"),
    [
        (None, None),
        ("false", None),
        ("true", ["HTTP_X_FORWARDED_PROTO", "https"]),
    ],
)
def test_secure_proxy_ssl_header_es_opt_in_en_produccion(
    behind_proxy: str | None,
    expected_header: list[str] | None,
) -> None:
    """Con DEBUG=False, confiar en X-Forwarded-Proto requiere DJANGO_BEHIND_PROXY=true."""
    env = os.environ.copy()
    env.pop("DJANGO_BEHIND_PROXY", None)
    env.update(
        {
            "DJANGO_DEBUG": "0",
            "DJANGO_SECRET_KEY": "sintetica-clave-de-prueba-proxy-2026-!@#987654321",
            "DJANGO_ALLOWED_HOSTS": "cooperadora.ejemplo.test",
            "POSTGRES_PASSWORD": "ci_synthetic_password",
        }
    )
    if behind_proxy is not None:
        env["DJANGO_BEHIND_PROXY"] = behind_proxy

    codigo = (
        "import dotenv, json, os, django; "
        "from django.conf import settings; "
        "dotenv.load_dotenv = lambda *a, **k: False; "
        "os.environ['DJANGO_SETTINGS_MODULE'] = 'cooperadora.settings'; "
        "django.setup(); "
        "val = getattr(settings, 'SECURE_PROXY_SSL_HEADER', None); "
        "print(json.dumps(list(val) if val is not None else None))"
    )
    resultado = subprocess.run(
        [sys.executable, "-c", codigo],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(resultado.stdout) == expected_header


def test_debug_false_falla_si_falta_postgres_password_sin_database_url() -> None:
    """Con DJANGO_DEBUG=false y sin DATABASE_URL debe exigirse POSTGRES_PASSWORD explícita."""
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    env.pop("POSTGRES_PASSWORD", None)
    env.update(
        {
            "DJANGO_DEBUG": "0",
            "DJANGO_SECRET_KEY": "sintetica-clave-de-prueba-pg-2026-!@#987654321098765",
            "DJANGO_ALLOWED_HOSTS": "cooperadora.ejemplo.test",
        }
    )
    codigo = (
        "import dotenv, os, django; "
        "dotenv.load_dotenv = lambda *a, **k: False; "
        "os.environ['DJANGO_SETTINGS_MODULE'] = 'cooperadora.settings'; "
        "django.setup()"
    )
    resultado = subprocess.run(
        [sys.executable, "-c", codigo],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert resultado.returncode != 0
    assert "ImproperlyConfigured" in resultado.stderr
    assert "POSTGRES_PASSWORD" in resultado.stderr


@pytest.mark.parametrize(
    ("valor_env", "esperado"),
    [
        (None, True),
        ("true", True),
        ("false", False),
        ("0", False),
    ],
)
def test_disable_server_side_cursors_sin_database_url(
    valor_env: str | None,
    esperado: bool,
) -> None:
    """DATABASES['default'] desactiva cursores de servidor por defecto en POSTGRES_*."""
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    env.pop("POSTGRES_DISABLE_SERVER_SIDE_CURSORS", None)
    env.update(
        {
            "DJANGO_DEBUG": "0",
            "DJANGO_SECRET_KEY": "sintetica-clave-de-prueba-cursors-2026-!@#987654321",
            "DJANGO_ALLOWED_HOSTS": "cooperadora.ejemplo.test",
            "POSTGRES_PASSWORD": "ci_synthetic_password",
        }
    )
    if valor_env is not None:
        env["POSTGRES_DISABLE_SERVER_SIDE_CURSORS"] = valor_env

    codigo = (
        "import dotenv, json, os, django; "
        "from django.conf import settings; "
        "dotenv.load_dotenv = lambda *a, **k: False; "
        "os.environ['DJANGO_SETTINGS_MODULE'] = 'cooperadora.settings'; "
        "django.setup(); "
        "print(json.dumps(settings.DATABASES['default']['DISABLE_SERVER_SIDE_CURSORS']))"
    )
    resultado = subprocess.run(
        [sys.executable, "-c", codigo],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(resultado.stdout) is esperado


def test_conn_health_checks_activo_sin_database_url() -> None:
    """DATABASES['default'] activa CONN_HEALTH_CHECKS también por variables POSTGRES_*."""
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    env.update(
        {
            "DJANGO_DEBUG": "0",
            "DJANGO_SECRET_KEY": "sintetica-clave-de-prueba-conn-2026-!@#98765432109876",
            "DJANGO_ALLOWED_HOSTS": "cooperadora.ejemplo.test",
            "POSTGRES_PASSWORD": "ci_synthetic_password",
        }
    )
    codigo = (
        "import dotenv, json, os, django; "
        "from django.conf import settings; "
        "dotenv.load_dotenv = lambda *a, **k: False; "
        "os.environ['DJANGO_SETTINGS_MODULE'] = 'cooperadora.settings'; "
        "django.setup(); "
        "print(json.dumps(settings.DATABASES['default']['CONN_HEALTH_CHECKS']))"
    )
    resultado = subprocess.run(
        [sys.executable, "-c", codigo],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(resultado.stdout) is True


@pytest.mark.parametrize(
    ("debug_flag", "espera_admin"),
    [
        ("0", False),
        ("1", True),
    ],
)
def test_admin_url_solo_montada_en_debug_true(debug_flag: str, espera_admin: bool) -> None:
    """/admin/ no debe quedar expuesto cuando DJANGO_DEBUG=false."""
    env = os.environ.copy()
    env.update(
        {
            "DJANGO_DEBUG": debug_flag,
            "DJANGO_SECRET_KEY": "sintetica-clave-de-prueba-admin-2026-!@#9876543210987",
            "DJANGO_ALLOWED_HOSTS": "cooperadora.ejemplo.test",
            "POSTGRES_PASSWORD": "ci_synthetic_password",
        }
    )
    codigo = (
        "import dotenv, json, os, django\n"
        "dotenv.load_dotenv = lambda *a, **k: False\n"
        "os.environ['DJANGO_SETTINGS_MODULE'] = 'cooperadora.settings'\n"
        "django.setup()\n"
        "from django.urls import Resolver404, resolve\n"
        "try:\n"
        "    resolve('/admin/')\n"
        "    mounted = True\n"
        "except Resolver404:\n"
        "    mounted = False\n"
        "print(json.dumps(mounted))\n"
    )
    resultado = subprocess.run(
        [sys.executable, "-c", codigo],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(resultado.stdout) is espera_admin


def test_dockerfile_copia_solo_rutas_de_aplicacion_y_dockerignore_excluye_locales() -> None:
    """El build de imagen no copia el contexto entero ni expone rutas locales del checkout."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY . ." not in dockerfile
    assert "COPY . /" not in dockerfile
    assert "DJANGO_DEBUG=false" in dockerfile
    assert "DJANGO_DEBUG=1" not in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "exec gunicorn cooperadora.wsgi:application" in dockerfile
    assert "--forwarded-allow-ips=" in dockerfile
    for ruta in ("manage.py", "cooperadora/", "gastos/", "static/", "templates/"):
        assert ruta in dockerfile

    dockerignore = {
        linea.strip()
        for linea in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if linea.strip() and not linea.strip().startswith("#")
    }
    for patron in (
        "docs/",
        "**/media",
        "**/.local",
        "**/private_documents",
        "**/temp",
        "**/.env",
        "**/.env.*",
        "!.env.example",
        "**/*.dump",
        "**/*.sql",
        "**/*.sqlite3",
        "**/*.log",
    ):
        assert patron in dockerignore


def test_entorno_de_ejemplo_produccion_conserva_valores_seguros() -> None:
    plantilla = REPO_ROOT / ".env.prod.example"
    configuracion = dotenv_values(plantilla, interpolate=False)

    esperados = {
        "DJANGO_DEBUG": "false",
        "DJANGO_BEHIND_PROXY": "true",
        "DJANGO_SECURE_SSL_REDIRECT": "true",
        "AVISOS_EMAIL_ENABLED": "false",
        "LOCAL_IDENTITY_ENABLED": "true",
        "SYSADMIN_IDENTITY_ENABLED": "false",
        "GASTOS_PAYMENT_DOCUMENT_PROVIDER": "documentos.c01.ProveedorDocumentalGastos",
    }
    assert esperados.items() <= configuracion.items()
    assert "example.invalid" not in plantilla.read_text(encoding="utf-8").lower()


def test_compose_produccion_publica_solo_web_en_loopback() -> None:
    compose = (REPO_ROOT / "compose.prod.yaml").read_text(encoding="utf-8")
    _, web = compose.split("\n  web:\n", 1)
    lineas_web = {linea.strip() for linea in web.splitlines()}
    assert "image: ghcr.io/matiasafernandez/ps_cooperadora:${APP_IMAGE_TAG:-latest}" in lineas_web
    assert 'volumes: ["private_documents:/app/private_documents"]' in lineas_web

    puertos_publicados = [
        linea.strip() for linea in compose.splitlines() if linea.lstrip().startswith("ports:")
    ]
    puerto_web = 'ports: ["127.0.0.1:${APP_BIND_PORT:-8000}:8000"]'
    assert puerto_web in lineas_web
    assert puertos_publicados == [puerto_web]
