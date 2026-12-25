"""Base settings for the Cooperadora project."""

import importlib.util
import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Read only this project's optional file; process variables retain precedence.
load_dotenv(BASE_DIR / ".env", override=False)


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


def env_optional_str(name: str) -> str | None:
    """Texto de entorno sin espacios laterales; `None` si falta o queda vacío."""
    value = os.getenv(name)
    if value is None:
        return None
    return value.strip() or None


def env_positive_int(name: str, default: int, *, max_value: int | None = None) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ImproperlyConfigured(f"{name} debe ser un entero.") from exc
    if value < 1 or (max_value is not None and value > max_value):
        rango = f"entre 1 y {max_value}" if max_value is not None else "positivo"
        raise ImproperlyConfigured(f"{name} debe ser un entero {rango}.")
    return value


def env_optional_positive_int(name: str) -> int | None:
    """Entero positivo opcional desde entorno; `None` si falta o queda vacío."""
    raw = env_optional_str(name)
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise ImproperlyConfigured(f"{name} debe ser un entero positivo.") from exc
    if value < 1:
        raise ImproperlyConfigured(f"{name} debe ser un entero positivo.")
    return value


def env_json_dict(name: str) -> dict[str, str]:
    """Parsea un objeto JSON opcional de entorno como diccionario clave -> texto."""
    raw = env_optional_str(name)
    if raw is None:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ImproperlyConfigured(f"{name} debe contener un objeto JSON válido.") from exc
    if not isinstance(parsed, dict):
        raise ImproperlyConfigured(f"{name} debe ser un objeto JSON (clave -> valor).")
    resultado: dict[str, str] = {}
    for clave, valor in parsed.items():
        if not isinstance(clave, str) or not isinstance(valor, str):
            raise ImproperlyConfigured(
                f"{name} debe contener únicamente claves y valores de texto."
            )
        clave_limpia = clave.strip()
        if clave_limpia:
            resultado[clave_limpia] = valor.strip()
    return resultado


_DEV_SECRET_KEY = "insecure-development-key"  # noqa: S105
DEBUG = env_bool("DJANGO_DEBUG", default=True)
_secret_key = env_optional_str("DJANGO_SECRET_KEY")
if not DEBUG and (_secret_key is None or _secret_key == _DEV_SECRET_KEY):
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY es obligatoria cuando DJANGO_DEBUG está desactivado "
        "y no puede usar la clave de desarrollo."
    )
SECRET_KEY = _secret_key or _DEV_SECRET_KEY
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")
LOCAL_IDENTITY_ENABLED = env_bool("LOCAL_IDENTITY_ENABLED", default=False)
SYSADMIN_IDENTITY_ENABLED = env_bool("SYSADMIN_IDENTITY_ENABLED", default=False)
LOCAL_PUBLIC_BASE_URL = os.getenv("LOCAL_PUBLIC_BASE_URL", "http://127.0.0.1:8000" if DEBUG else "")
LOCAL_VERIFICATION_TIMEOUT = int(os.getenv("LOCAL_VERIFICATION_TIMEOUT", "86400"))

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "identidad",
    "gestion",
    "gastos",
    "comunes",
    "facturacion",
    "documentos",
    "avisos",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
_WHITENOISE_AVAILABLE = importlib.util.find_spec("whitenoise") is not None
if _WHITENOISE_AVAILABLE:
    MIDDLEWARE.insert(1, "whitenoise.middleware.WhiteNoiseMiddleware")

ROOT_URLCONF = "cooperadora.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "cooperadora.wsgi.application"
ASGI_APPLICATION = "cooperadora.asgi.application"

def _database_from_url(raw_url: str) -> dict:
    """Convierte DATABASE_URL (postgres:// o postgresql://) a configuración Django."""
    parsed = urlsplit(raw_url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ImproperlyConfigured("DATABASE_URL debe usar esquema postgres:// o postgresql://.")
    options = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
    config: dict = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": unquote(parsed.path.lstrip("/")),
        "USER": unquote(parsed.username or ""),
        "PASSWORD": unquote(parsed.password or ""),
        "HOST": parsed.hostname or "localhost",
        "PORT": str(parsed.port or 5432),
        "CONN_MAX_AGE": int(os.getenv("POSTGRES_CONN_MAX_AGE", "0" if DEBUG else "60")),
        "CONN_HEALTH_CHECKS": True,
        "DISABLE_SERVER_SIDE_CURSORS": env_bool(
            "POSTGRES_DISABLE_SERVER_SIDE_CURSORS", True
        ),
    }
    if options:
        config["OPTIONS"] = options
    return config


_DATABASE_URL = env_optional_str("DATABASE_URL")
if _DATABASE_URL:
    DATABASES = {"default": _database_from_url(_DATABASE_URL)}
else:
    _postgres_password = env_optional_str("POSTGRES_PASSWORD")
    if not DEBUG and _postgres_password is None:
        raise ImproperlyConfigured(
            "POSTGRES_PASSWORD es obligatoria cuando DJANGO_DEBUG está desactivado "
            "y no se define DATABASE_URL."
        )
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("POSTGRES_DB", "cooperadora"),
            "USER": os.getenv("POSTGRES_USER", "cooperadora"),
            "PASSWORD": _postgres_password or "cooperadora_local",
            "HOST": os.getenv("POSTGRES_HOST", "localhost"),
            "PORT": os.getenv("POSTGRES_PORT", "5432"),
            "CONN_MAX_AGE": int(os.getenv("POSTGRES_CONN_MAX_AGE", "0" if DEBUG else "60")),
            "CONN_HEALTH_CHECKS": True,
            "DISABLE_SERVER_SIDE_CURSORS": env_bool(
                "POSTGRES_DISABLE_SERVER_SIDE_CURSORS", True
            ),
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "es-ar"
TIME_ZONE = "America/Argentina/Buenos_Aires"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Archivos de #19: directorio privado, sin URL estática.
DOCUMENT_STORAGE_ROOT = Path(os.getenv("DOCUMENT_STORAGE_ROOT", BASE_DIR / "private_documents"))
DOCUMENT_STORAGE_BACKEND = os.getenv("DOCUMENT_STORAGE_BACKEND", "filesystem").strip().lower()
DOCUMENT_STORAGE_S3_BUCKET = env_optional_str("DOCUMENT_STORAGE_S3_BUCKET")
DOCUMENT_STORAGE_S3_ENDPOINT_URL = env_optional_str("DOCUMENT_STORAGE_S3_ENDPOINT_URL")
DOCUMENT_STORAGE_S3_REGION = os.getenv("DOCUMENT_STORAGE_S3_REGION", "auto").strip() or "auto"
DOCUMENT_STORAGE_S3_ACCESS_KEY_ID = env_optional_str("DOCUMENT_STORAGE_S3_ACCESS_KEY_ID")
DOCUMENT_STORAGE_S3_SECRET_ACCESS_KEY = env_optional_str("DOCUMENT_STORAGE_S3_SECRET_ACCESS_KEY")
DOCUMENT_STORAGE_S3_PREFIX = (os.getenv("DOCUMENT_STORAGE_S3_PREFIX") or "").strip().strip("/")
DOCUMENTOS_TOPE_UPLOAD_SIZE_BYTES = 5_000_000
DOCUMENTOS_MAX_UPLOAD_SIZE_BYTES = min(
    env_positive_int("DOCUMENTOS_MAX_UPLOAD_SIZE_BYTES", DOCUMENTOS_TOPE_UPLOAD_SIZE_BYTES),
    DOCUMENTOS_TOPE_UPLOAD_SIZE_BYTES,
)

# Integración gastos/documentos: ruta punteada opcional al proveedor real de
# `gastos.contracts.DocumentVerificationPort`. No se importa ni se instancia
# aquí; gastos la resuelve en tiempo de uso y falla cerrado (503) cuando falta.
GASTOS_PAYMENT_DOCUMENT_PROVIDER = env_optional_str("GASTOS_PAYMENT_DOCUMENT_PROVIDER")
GASTOS_RENDICION_DIAS_GRACIA = env_positive_int("GASTOS_RENDICION_DIAS_GRACIA", 15)
GASTOS_RENDICION_ULTIMOS_DIAS_MES = env_positive_int(
    "GASTOS_RENDICION_ULTIMOS_DIAS_MES", 7, max_value=28
)
GASTOS_RENDICION_DIA_MES_SIGUIENTE = env_positive_int(
    "GASTOS_RENDICION_DIA_MES_SIGUIENTE", 15, max_value=28
)
GASTOS_RENDICION_RECORDATORIO_DIAS = env_positive_int(
    "GASTOS_RENDICION_RECORDATORIO_DIAS", 3, max_value=30
)
GASTOS_RECORDATORIO_MANUAL_COOLDOWN_HORAS = env_positive_int(
    "GASTOS_RECORDATORIO_MANUAL_COOLDOWN_HORAS", 24, max_value=168
)
GASTOS_EXCEPCIONES_DEUDA_ENABLED = env_bool("GASTOS_EXCEPCIONES_DEUDA_ENABLED", default=False)

# Integración de sólo lectura con Xubio API 1.1 (#251); opt-in y deshabilitada por defecto.
XUBIO_ENABLED = env_bool("XUBIO_ENABLED", default=False)
XUBIO_API_BASE_URL = env_optional_str("XUBIO_API_BASE_URL") or "https://xubio.com/API/1.1"
XUBIO_ALLOWED_HOSTS = env_list("XUBIO_ALLOWED_HOSTS", "xubio.com,main.xubio.com")
XUBIO_CLIENT_ID = env_optional_str("XUBIO_CLIENT_ID")
XUBIO_CLIENT_SECRET = env_optional_str("XUBIO_CLIENT_SECRET")
XUBIO_EMPRESA_ID = env_optional_str("XUBIO_EMPRESA_ID")
XUBIO_CUIT_EMISOR = env_optional_str("XUBIO_CUIT_EMISOR")
XUBIO_TIMEOUT_SECONDS = env_positive_int("XUBIO_TIMEOUT_SECONDS", 20, max_value=60)
XUBIO_PERMITIR_SIN_CAE = env_bool("XUBIO_PERMITIR_SIN_CAE", default=False)

# Centro de lotes Xubio y exportación Excel (#255); opt-in sin variables obligatorias.
XUBIO_EXPORT_CUENTA_CONTABLE_CLIENTES = (
    env_optional_str("XUBIO_EXPORT_CUENTA_CONTABLE_CLIENTES") or "Deudores por Venta"
)
XUBIO_EXPORT_PRODUCTO_DEFAULT = env_optional_str("XUBIO_EXPORT_PRODUCTO_DEFAULT") or ""
XUBIO_EXPORT_LETRA_DEFAULT = (env_optional_str("XUBIO_EXPORT_LETRA_DEFAULT") or "C").upper()
if len(XUBIO_EXPORT_LETRA_DEFAULT) != 1 or not ("A" <= XUBIO_EXPORT_LETRA_DEFAULT <= "Z"):
    raise ImproperlyConfigured("XUBIO_EXPORT_LETRA_DEFAULT debe ser una letra A–Z.")
_xubio_pv_raw = env_optional_str("XUBIO_EXPORT_PUNTO_VENTA_DEFAULT") or "00001"
if (
    not _xubio_pv_raw.isascii()
    or not _xubio_pv_raw.isdigit()
    or not (1 <= int(_xubio_pv_raw) <= 99999)
):
    raise ImproperlyConfigured(
        "XUBIO_EXPORT_PUNTO_VENTA_DEFAULT debe ser un número entre 1 y 99999."
    )
XUBIO_EXPORT_PUNTO_VENTA_DEFAULT = f"{int(_xubio_pv_raw):05d}"
_XUBIO_EXPORT_MODOS_IVA = frozenset(
    {"EXENTO_SIN_IVA", "GRAVADO_PRECIO_FINAL", "GRAVADO_NETO_MAS_IVA"}
)
XUBIO_EXPORT_MODO_IVA_DEFAULT = (
    env_optional_str("XUBIO_EXPORT_MODO_IVA_DEFAULT") or "EXENTO_SIN_IVA"
)
if XUBIO_EXPORT_MODO_IVA_DEFAULT not in _XUBIO_EXPORT_MODOS_IVA:
    raise ImproperlyConfigured(
        "XUBIO_EXPORT_MODO_IVA_DEFAULT debe ser EXENTO_SIN_IVA, "
        "GRAVADO_PRECIO_FINAL o GRAVADO_NETO_MAS_IVA."
    )
XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT = (
    env_optional_str("XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT") or "21"
)
try:
    _xubio_alicuota = Decimal(XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT.replace(",", "."))
except InvalidOperation as exc:
    raise ImproperlyConfigured(
        "XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT debe ser un número decimal válido."
    ) from exc
if (
    not _xubio_alicuota.is_finite()
    or _xubio_alicuota < Decimal("0")
    or _xubio_alicuota > Decimal("100")
):
    raise ImproperlyConfigured("XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT debe estar entre 0 y 100.")
XUBIO_MAPEO_PRODUCTOS_JSON = env_json_dict("XUBIO_MAPEO_PRODUCTOS_JSON")
XUBIO_MAPEO_CENTROS_COSTO_JSON = env_json_dict("XUBIO_MAPEO_CENTROS_COSTO_JSON")
XUBIO_MAPEO_CONDICION_IVA_JSON = env_json_dict("XUBIO_MAPEO_CONDICION_IVA_JSON")

# Emisión asistida de facturas por API 1.1 de Xubio (#257); opt-in y apagada por defecto.
# Sólo tiene efecto efectivo si XUBIO_ENABLED=True y XUBIO_EMISION_ENABLED=True.
XUBIO_EMISION_ENABLED = env_bool("XUBIO_EMISION_ENABLED", default=False)
_XUBIO_MODOS_EMISION = frozenset({"comprobante_venta", "facturar"})
XUBIO_MODO_EMISION = env_optional_str("XUBIO_MODO_EMISION") or "comprobante_venta"
if XUBIO_MODO_EMISION not in _XUBIO_MODOS_EMISION:
    raise ImproperlyConfigured(
        "XUBIO_MODO_EMISION debe ser 'comprobante_venta' o 'facturar'."
    )
XUBIO_PUNTO_VENTA_ID = env_optional_positive_int("XUBIO_PUNTO_VENTA_ID")
XUBIO_DEPOSITO_ID = env_optional_positive_int("XUBIO_DEPOSITO_ID")
XUBIO_CIRCUITO_CONTABLE_ID = env_optional_positive_int("XUBIO_CIRCUITO_CONTABLE_ID")

LOGIN_URL = "cuentas:login"
LOGIN_REDIRECT_URL = "cuentas:inicio"

EMAIL_BACKEND = os.getenv("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "cooperadora@example.invalid")
EMAIL_HOST = os.getenv("EMAIL_HOST", "localhost")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", default=True)
EMAIL_TIMEOUT = 10

AVISOS_EMAIL_ENABLED = env_bool("AVISOS_EMAIL_ENABLED", default=False)
AVISOS_PUBLIC_BASE_URL = os.getenv(
    "AVISOS_PUBLIC_BASE_URL",
    "http://127.0.0.1:8000" if DEBUG else "",
)
EVENTO_SEGUIMIENTO_TTL_DIAS = env_positive_int(
    "EVENTO_SEGUIMIENTO_TTL_DIAS", 30, max_value=365
)

CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS", "")

if not DEBUG:
    SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", default=True)
    SESSION_COOKIE_SECURE = env_bool("DJANGO_SESSION_COOKIE_SECURE", default=True)
    CSRF_COOKIE_SECURE = env_bool("DJANGO_CSRF_COOKIE_SECURE", default=True)
    SECURE_HSTS_SECONDS = int(os.getenv("DJANGO_SECURE_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool(
        "DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS", default=True
    )
    SECURE_HSTS_PRELOAD = env_bool("DJANGO_SECURE_HSTS_PRELOAD", default=True)
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    X_FRAME_OPTIONS = "DENY"
    if env_bool("DJANGO_BEHIND_PROXY", default=False):
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    if _WHITENOISE_AVAILABLE:
        STORAGES = {
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {
                "BACKEND": "whitenoise.storage.CompressedStaticFilesStorage",
            },
        }
