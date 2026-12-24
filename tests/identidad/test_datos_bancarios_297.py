"""Pruebas integrales en PostgreSQL de DatosBancariosPersonales y Mi cuenta (Issue #297)."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from identidad.datos_bancarios import (
    eliminar_datos_bancarios_personales,
    guardar_datos_bancarios_personales,
    obtener_datos_bancarios_personales,
    validar_datos_bancarios_personales,
)
from identidad.models import CuentaLocal, DatosBancariosPersonales

MIGRACION_ANTERIOR = ("identidad", "0010_renombrar_grupos_operativos")
MIGRACION_NUEVA = ("identidad", "0011_datos_bancarios_personales")

DATOS_VALIDOS = {
    "titular_nombre": "Sofía Titular Sintética",
    "identificacion": "27-31444555-8",
    "cbu_alias": "sofia.titular.297",
    "correo_comprobante": "sofia.comprobantes@ejemplo.test",
}


@pytest.fixture(autouse=True)
def _activar_identidad_local(settings: Any) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.LOGIN_URL = "cuentas:login"
    settings.LOGIN_REDIRECT_URL = "cuentas:inicio"
    settings.LOCAL_PUBLIC_BASE_URL = "http://testserver"


def _crear_cuenta_local(
    username: str,
    *,
    email: str | None = None,
    estado: str = CuentaLocal.Estado.APROBADA,
    verificado: bool = True,
    activo: bool = True,
    grupos: tuple[str, ...] = ("local_solicitante",),
) -> tuple[Any, CuentaLocal]:
    user_model = get_user_model()
    correo = email or f"{username}@ejemplo.test"
    user = user_model.objects.create_user(
        username=username,
        email=correo,
        password="Clave-sintetica-segura-297!",
        is_active=activo,
    )
    for nombre in grupos:
        grupo, _ = Group.objects.get_or_create(name=nombre)
        user.groups.add(grupo)
    ahora = timezone.now()
    cuenta = CuentaLocal.objects.create(
        user=user,
        email=correo,
        nombre_completo=f"Persona {username}",
        estado=estado,
        email_verificado_en=ahora if verificado else None,
        decidida_en=ahora if estado != CuentaLocal.Estado.PENDIENTE else None,
    )
    return user, cuenta


def _cliente_logueado(user: Any, *, enforce_csrf_checks: bool = False) -> Client:
    cliente = Client(enforce_csrf_checks=enforce_csrf_checks)
    cliente.force_login(user)
    return cliente


# ---------------------------------------------------------------------------
# Arquitectura: 0 acoplamiento de identidad hacia gastos
# ---------------------------------------------------------------------------


def test_identidad_sin_acoplamiento_hacia_gastos() -> None:
    """Los módulos de identidad tocados por #297 no importan nada desde gastos."""
    raiz = Path(__file__).resolve().parents[2]
    archivos = (
        raiz / "identidad" / "models.py",
        raiz / "identidad" / "datos_bancarios.py",
        raiz / "identidad" / "forms_local.py",
        raiz / "identidad" / "views_local.py",
        raiz / "identidad" / "urls_local.py",
    )
    for archivo in archivos:
        arbol = ast.parse(archivo.read_text(encoding="utf-8"))
        for nodo in ast.walk(arbol):
            if isinstance(nodo, ast.Import):
                for alias in nodo.names:
                    assert not alias.name.startswith("gastos"), (
                        f"{archivo.name} importa {alias.name}"
                    )
            elif isinstance(nodo, ast.ImportFrom):
                modulo = nodo.module or ""
                assert not modulo.startswith("gastos"), f"{archivo.name} importa {modulo}"


# ---------------------------------------------------------------------------
# Servicio, validaciones y CheckConstraints SQL en PostgreSQL
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_validacion_datos_bancarios_personales_reglas_completas() -> None:
    """Valida strip, longitudes, obligatorios, frecuente, correo opcional y rechazo de \\x00."""
    # Normalización con strip y correo opcional vacío (nunca autocompletado)
    limpio = validar_datos_bancarios_personales(
        {
            "titular_nombre": "  Sofía Titular  ",
            "identificacion": "  27-31444555-8  ",
            "cbu_alias": "  sofia.alias.297  ",
            "correo_comprobante": "   ",
        }
    )
    assert limpio == {
        "titular_nombre": "Sofía Titular",
        "identificacion": "27-31444555-8",
        "cbu_alias": "sofia.alias.297",
        "correo_comprobante": "",
    }

    # Campos obligatorios vacíos o sólo espacios
    with pytest.raises(ValidationError) as exc_vacios:
        validar_datos_bancarios_personales(
            {
                "titular_nombre": "   ",
                "identificacion": "",
                "cbu_alias": "\t",
                "correo_comprobante": "",
            }
        )
    assert set(exc_vacios.value.message_dict.keys()) == {
        "titular_nombre",
        "identificacion",
        "cbu_alias",
    }

    # Rechazo de literal "frecuente" sin distinguir mayúsculas ni espacios
    for variante in ("frecuente", "FRECUENTE", "  FrEcUeNtE  "):
        with pytest.raises(ValidationError) as exc_frec:
            validar_datos_bancarios_personales({**DATOS_VALIDOS, "cbu_alias": variante})
        assert "cbu_alias" in exc_frec.value.message_dict

    # Correo inválido rechazado
    with pytest.raises(ValidationError) as exc_mail:
        validar_datos_bancarios_personales(
            {**DATOS_VALIDOS, "correo_comprobante": "correo-invalido"}
        )
    assert "correo_comprobante" in exc_mail.value.message_dict

    # Rechazo de byte nulo \x00
    with pytest.raises(ValidationError) as exc_nulo:
        validar_datos_bancarios_personales(
            {**DATOS_VALIDOS, "titular_nombre": "Sofía\x00Nula"}
        )
    assert "titular_nombre" in exc_nulo.value.message_dict

    # Longitudes máximas 200 / 100 / 128 / 254
    for campo, limite in (
        ("titular_nombre", 200),
        ("identificacion", 100),
        ("cbu_alias", 128),
        ("correo_comprobante", 254),
    ):
        with pytest.raises(ValidationError) as exc_len:
            validar_datos_bancarios_personales({**DATOS_VALIDOS, campo: "a" * (limite + 1)})
        assert campo in exc_len.value.message_dict


@pytest.mark.django_db
def test_check_constraints_sql_en_postgresql() -> None:
    """Los CheckConstraint de PostgreSQL bloquean vacíos, espacios y 'frecuente' directo en BD."""
    user, _ = _crear_cuenta_local("usr_297_sql_check")

    casos_invalidos = [
        {**DATOS_VALIDOS, "titular_nombre": ""},
        {**DATOS_VALIDOS, "titular_nombre": "   "},
        {**DATOS_VALIDOS, "identificacion": ""},
        {**DATOS_VALIDOS, "identificacion": "  \t "},
        {**DATOS_VALIDOS, "cbu_alias": ""},
        {**DATOS_VALIDOS, "cbu_alias": "   "},
        {**DATOS_VALIDOS, "cbu_alias": "frecuente"},
        {**DATOS_VALIDOS, "cbu_alias": "  FrEcUeNtE  "},
    ]
    for caso in casos_invalidos:
        with pytest.raises(IntegrityError), transaction.atomic():
            DatosBancariosPersonales.objects.create(user=user, **caso)

    # Registro válido con correo vacío persiste sin problema
    valido = DatosBancariosPersonales.objects.create(
        user=user,
        titular_nombre=DATOS_VALIDOS["titular_nombre"],
        identificacion=DATOS_VALIDOS["identificacion"],
        cbu_alias=DATOS_VALIDOS["cbu_alias"],
        correo_comprobante="",
    )
    assert valido.pk is not None


# ---------------------------------------------------------------------------
# Flujo HTTP en Mi cuenta (/cuentas/estado/, datos-bancarios/, eliminar/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_mi_cuenta_alta_edicion_correo_opcional_validacion_y_eliminacion_csrf() -> None:
    """Ciclo completo en Mi cuenta: vacío -> alta -> edición sin correo -> error 400 -> borrado."""
    user, _ = _crear_cuenta_local("usr_297_ciclo", email="sesion.297@ejemplo.test")
    cliente = _cliente_logueado(user, enforce_csrf_checks=True)

    url_estado = reverse("cuentas:estado")
    url_form = reverse("cuentas:datos_bancarios")
    url_eliminar = reverse("cuentas:datos_bancarios_eliminar")

    # 1. Estado inicial vacío + cabecera never_cache
    resp_estado_vacio = cliente.get(url_estado)
    assert resp_estado_vacio.status_code == 200
    assert "no-store" in resp_estado_vacio.headers.get("Cache-Control", "")
    html_vacio = resp_estado_vacio.content.decode("utf-8")
    assert "Datos bancarios personales" in html_vacio
    assert "(Opcional)" in html_vacio
    assert "Cargar datos bancarios" in html_vacio

    # 2. GET formulario alta + token CSRF
    resp_get_form = cliente.get(url_form)
    assert resp_get_form.status_code == 200
    assert "no-store" in resp_get_form.headers.get("Cache-Control", "")
    csrf_token = resp_get_form.cookies["csrftoken"].value

    # 3. POST inválido ('frecuente' + correo inválido) -> 400 conservando lo ingresado
    resp_err = cliente.post(
        url_form,
        {
            "csrfmiddlewaretoken": csrf_token,
            "titular_nombre": "Sofía Conservada",
            "identificacion": "27-31444555-8",
            "cbu_alias": "  FRECUENTE ",
            "correo_comprobante": "no-es-un-correo",
        },
    )
    assert resp_err.status_code == 400
    assert "cbu_alias" in resp_err.context["form"].errors
    assert "correo_comprobante" in resp_err.context["form"].errors
    assert "Sofía Conservada" in resp_err.content.decode("utf-8")
    assert obtener_datos_bancarios_personales(user.pk) is None

    # 4. POST válido con correo informado -> 302 a cuentas:estado
    resp_alta = cliente.post(
        url_form,
        {"csrfmiddlewaretoken": csrf_token, **DATOS_VALIDOS},
    )
    assert resp_alta.status_code == 302
    assert resp_alta.url == url_estado
    reg = obtener_datos_bancarios_personales(user.pk)
    assert reg is not None
    assert reg.titular_nombre == DATOS_VALIDOS["titular_nombre"]
    assert reg.correo_comprobante == DATOS_VALIDOS["correo_comprobante"]

    # 5. Estado muestra resumen, confirmación <details> y sin window.confirm
    resp_estado_lleno = cliente.get(url_estado)
    assert resp_estado_lleno.status_code == 200
    html_lleno = resp_estado_lleno.content.decode("utf-8")
    assert DATOS_VALIDOS["titular_nombre"] in html_lleno
    assert DATOS_VALIDOS["cbu_alias"] in html_lleno
    assert DATOS_VALIDOS["correo_comprobante"] in html_lleno
    assert 'id="eliminar-datos-bancarios"' in html_lleno
    assert "Confirmar eliminación" in html_lleno
    assert "window.confirm" not in html_lleno

    # 6. Edición dejando correo vacío -> se guarda "" y nunca copia el correo de sesión
    resp_ed = cliente.post(
        url_form,
        {
            "csrfmiddlewaretoken": csrf_token,
            "titular_nombre": "Sofía Editada",
            "identificacion": "27-31444555-8",
            "cbu_alias": "sofia.alias.editado.297",
            "correo_comprobante": "",
        },
    )
    assert resp_ed.status_code == 302
    reg.refresh_from_db()
    assert reg.titular_nombre == "Sofía Editada"
    assert reg.cbu_alias == "sofia.alias.editado.297"
    assert reg.correo_comprobante == ""
    assert reg.correo_comprobante != "sesion.297@ejemplo.test"

    # 7. GET en eliminar rechazado con 405 y conserva registro
    resp_del_get = cliente.get(url_eliminar)
    assert resp_del_get.status_code == 405
    assert DatosBancariosPersonales.objects.filter(user=user).exists()

    # 8. POST en eliminar sin CSRF rechazado con 403 y conserva registro
    resp_del_sin_csrf = cliente.post(url_eliminar, {})
    assert resp_del_sin_csrf.status_code == 403
    assert DatosBancariosPersonales.objects.filter(user=user).exists()

    # 9. POST en eliminar con CSRF válido borra el registro y redirige a estado
    resp_del_ok = cliente.post(url_eliminar, {"csrfmiddlewaretoken": csrf_token})
    assert resp_del_ok.status_code == 302
    assert resp_del_ok.url == url_estado
    assert not DatosBancariosPersonales.objects.filter(user=user).exists()


# ---------------------------------------------------------------------------
# Control de acceso, estados de cuenta y privacidad cruzada
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_control_acceso_anonimo_sin_cuenta_no_aprobada_inactiva_y_flag_desactivado(
    settings: Any,
) -> None:
    """Verifica redirecciones, 403 y 404 según estado de sesión y cuenta local."""
    url_form = reverse("cuentas:datos_bancarios")
    url_eliminar = reverse("cuentas:datos_bancarios_eliminar")
    url_estado = reverse("cuentas:estado")

    # 1. Anónimo: GET y POST redirigen a login; GET en eliminar -> 405
    anon = Client()
    resp_anon_get = anon.get(url_form)
    assert resp_anon_get.status_code == 302
    assert reverse("cuentas:login") in resp_anon_get.url
    resp_anon_post = anon.post(url_form, DATOS_VALIDOS)
    assert resp_anon_post.status_code == 302
    assert reverse("cuentas:login") in resp_anon_post.url
    assert anon.get(url_eliminar).status_code == 405
    resp_anon_del = anon.post(url_eliminar)
    assert resp_anon_del.status_code == 302
    assert reverse("cuentas:login") in resp_anon_del.url

    # 2. Usuario autenticado sin CuentaLocal -> 403 en GET y POST
    user_sin_cuenta = get_user_model().objects.create_user(
        username="usr_297_sin_cuenta",
        email="sincuenta@ejemplo.test",
        password="Clave-sintetica-segura-297!",
    )
    cli_sin = _cliente_logueado(user_sin_cuenta)
    assert cli_sin.get(url_form).status_code == 403
    assert cli_sin.post(url_form, DATOS_VALIDOS).status_code == 403
    assert cli_sin.post(url_eliminar).status_code == 403

    # 3. Cuenta local pendiente (sin aprobar): GET redirige a estado, POST -> 403
    user_pend, _ = _crear_cuenta_local(
        "usr_297_pendiente", estado=CuentaLocal.Estado.PENDIENTE
    )
    cli_pend = _cliente_logueado(user_pend)
    resp_pend_get = cli_pend.get(url_form)
    assert resp_pend_get.status_code == 302
    assert resp_pend_get.url == url_estado
    assert cli_pend.post(url_form, DATOS_VALIDOS).status_code == 403
    assert cli_pend.post(url_eliminar).status_code == 403
    resp_pend_estado = cli_pend.get(url_estado)
    assert resp_pend_estado.status_code == 200
    assert "Datos bancarios personales" not in resp_pend_estado.content.decode("utf-8")

    # 4. Cuenta rechazada: mismo bloqueo
    user_rech, _ = _crear_cuenta_local(
        "usr_297_rechazada", estado=CuentaLocal.Estado.RECHAZADA
    )
    cli_rech = _cliente_logueado(user_rech)
    assert cli_rech.get(url_form).status_code == 302
    assert cli_rech.post(url_form, DATOS_VALIDOS).status_code == 403

    # 4b. Cuenta sin correo verificado: GET -> estado, POST -> 403
    user_sin_verif, _ = _crear_cuenta_local(
        "usr_297_sin_verif", estado=CuentaLocal.Estado.APROBADA, verificado=False
    )
    cli_sin_verif = _cliente_logueado(user_sin_verif)
    resp_sv_get = cli_sin_verif.get(url_form)
    assert resp_sv_get.status_code == 302
    assert resp_sv_get.url == url_estado
    assert cli_sin_verif.post(url_form, DATOS_VALIDOS).status_code == 403
    assert cli_sin_verif.post(url_eliminar).status_code == 403
    resp_sv_estado = cli_sin_verif.get(url_estado)
    assert resp_sv_estado.status_code == 200
    assert "Datos bancarios personales" not in resp_sv_estado.content.decode("utf-8")

    # 4c. Cuenta desactivada (is_active=False): sesión rechazada -> redirige a login sin acceso
    user_inact, _ = _crear_cuenta_local("usr_297_inactiva", activo=False)
    cli_inact = _cliente_logueado(user_inact)
    resp_inact_get = cli_inact.get(url_form)
    assert resp_inact_get.status_code == 302
    assert reverse("cuentas:login") in resp_inact_get.url
    resp_inact_post = cli_inact.post(url_form, DATOS_VALIDOS)
    assert resp_inact_post.status_code == 302
    assert reverse("cuentas:login") in resp_inact_post.url
    assert obtener_datos_bancarios_personales(user_inact.pk) is None

    # 5. LOCAL_IDENTITY_ENABLED=False -> 404 (LocalOnlyMixin)
    settings.LOCAL_IDENTITY_ENABLED = False
    assert cli_pend.get(url_form).status_code == 404
    assert cli_pend.post(url_eliminar).status_code == 404


@pytest.mark.django_db
def test_privacidad_cruzada_otro_usuario_y_administracion_no_ven_datos_ajenos() -> None:
    """Ni otro usuario ni Administración en la ficha de usuario ven datos bancarios ajenos."""
    titular, cuenta_titular = _crear_cuenta_local("usr_297_titular_priv")
    otro, _ = _crear_cuenta_local("usr_297_otro_priv")
    admin, _ = _crear_cuenta_local(
        "usr_297_admin_priv", grupos=("local_administracion",)
    )

    guardar_datos_bancarios_personales(user=titular, datos=DATOS_VALIDOS)

    # Otro usuario en su propio Mi cuenta no ve los datos del titular
    cli_otro = _cliente_logueado(otro)
    html_otro_estado = cli_otro.get(reverse("cuentas:estado")).content.decode("utf-8")
    html_otro_form = cli_otro.get(reverse("cuentas:datos_bancarios")).content.decode("utf-8")
    for sensible in DATOS_VALIDOS.values():
        assert sensible not in html_otro_estado
        assert sensible not in html_otro_form

    # Si otro usuario elimina, no borra el registro del titular
    cli_otro.post(reverse("cuentas:datos_bancarios_eliminar"))
    assert DatosBancariosPersonales.objects.filter(user=titular).exists()

    # Administración en /cuentas/administracion/usuarios/<id>/ no ve ningún dato bancario ajeno
    cli_admin = _cliente_logueado(admin)
    resp_ficha = cli_admin.get(
        reverse("cuentas:usuario_detalle", kwargs={"pk": cuenta_titular.pk})
    )
    assert resp_ficha.status_code == 200
    html_ficha = resp_ficha.content.decode("utf-8")
    for sensible in DATOS_VALIDOS.values():
        assert sensible not in html_ficha
    assert "datos-bancarios" not in html_ficha.lower()

    # Eliminación propia sí funciona
    assert eliminar_datos_bancarios_personales(user=titular) is True
    assert not DatosBancariosPersonales.objects.filter(user=titular).exists()


# ---------------------------------------------------------------------------
# Migración 0011 ida y vuelta en PostgreSQL (0011 -> 0010 -> 0011)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_migracion_0011_ida_y_vuelta_en_postgresql() -> None:
    """Prueba migración identidad/0011 reversible 0011 -> 0010 -> 0011 en PostgreSQL."""
    executor = MigrationExecutor(connection)
    finales = executor.loader.graph.leaf_nodes()
    try:
        # Asegurar 0011 aplicada y verificar tabla + constraints
        MigrationExecutor(connection).migrate([MIGRACION_NUEVA])
        assert "identidad_datosbancariospersonales" in connection.introspection.table_names()

        # Retroceder a 0010 -> tabla eliminada limpiamente
        MigrationExecutor(connection).migrate([MIGRACION_ANTERIOR])
        assert (
            "identidad_datosbancariospersonales" not in connection.introspection.table_names()
        )

        # Volver a aplicar 0011 -> tabla recreada y operativa
        apps = MigrationExecutor(connection).migrate([MIGRACION_NUEVA]).apps
        assert "identidad_datosbancariospersonales" in connection.introspection.table_names()
        User = apps.get_model("auth", "User")
        DatosModel = apps.get_model("identidad", "DatosBancariosPersonales")
        u = User.objects.create(username="usr_297_migracion")
        reg = DatosModel.objects.create(
            user=u,
            titular_nombre="Migración Titular",
            identificacion="20-12345678-9",
            cbu_alias="migracion.297.ok",
            correo_comprobante="",
        )
        assert reg.pk is not None
    finally:
        MigrationExecutor(connection).migrate(finales)
