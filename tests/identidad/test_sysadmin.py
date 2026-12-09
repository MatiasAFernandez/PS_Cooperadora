"""Simulación de Sysadmin con respuestas y vínculos sintéticos, sin base de datos."""

import json
from unittest.mock import create_autospec

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from identidad.models import CuentaLocal
from identidad.services import Actor, actor_para_usuario
from identidad.sysadmin import (
    ProveedorSysadmin,
    ProveedorSysadminJSON,
    ResultadoSimulacionSysadmin,
    VinculoSysadmin,
    simular_ingreso_sysadmin,
)

ORIGEN = "sysadmin"
ID_EXTERNO = "persona-001"
CLAVE = (ORIGEN, ID_EXTERNO)
EMAIL = "persona.001@example.invalid"
CAPACIDADES_SOLICITANTE = frozenset({"gastos.presentar", "gastos.consultar_propias"})


@pytest.fixture(autouse=True)
def habilitar_simulacion(settings):
    settings.SYSADMIN_IDENTITY_ENABLED = True
    settings.LOCAL_IDENTITY_ENABLED = False


@pytest.fixture
def datos_sysadmin():
    return {
        "origen": ORIGEN,
        "id_externo": ID_EXTERNO,
        "nombre_visible": "Persona Sintética",
        "email": EMAIL,
        "pertenece": True,
        "vigente": True,
    }


@pytest.fixture
def vinculos_autorizados():
    return {CLAVE: VinculoSysadmin(42, autorizado=True, grupos=("gastos_solicitante",))}


def _simular(respuesta, vinculos, *, origen=ORIGEN):
    proveedor = ProveedorSysadminJSON({(origen, ID_EXTERNO): respuesta})
    return simular_ingreso_sysadmin(
        proveedor, origen=origen, id_externo=ID_EXTERNO, vinculos=vinculos
    )


def test_simulacion_deshabilitada_no_consulta_proveedor(settings, vinculos_autorizados):
    settings.SYSADMIN_IDENTITY_ENABLED = False
    proveedor = create_autospec(ProveedorSysadmin, instance=True)

    resultado = simular_ingreso_sysadmin(
        proveedor, origen=ORIGEN, id_externo=ID_EXTERNO, vinculos=vinculos_autorizados
    )

    assert resultado == ResultadoSimulacionSysadmin("deshabilitada")
    proveedor.consultar.assert_not_called()


def test_primer_ingreso_y_vinculo_no_autorizado_quedan_pendientes(datos_sysadmin):
    datos_sysadmin.update(autorizado=True, grupos=["local_administracion"], subject_id=99)
    respuesta = json.dumps(datos_sysadmin)

    assert _simular(respuesta, {}) == ResultadoSimulacionSysadmin("pendiente")
    vinculos = {CLAVE: VinculoSysadmin(42, grupos=("gastos_solicitante",))}
    assert _simular(respuesta, vinculos) == ResultadoSimulacionSysadmin("pendiente")


@pytest.mark.parametrize(
    ("grupo", "capacidades"),
    [
        ("gastos_solicitante", CAPACIDADES_SOLICITANTE),
        ("gastos_operacion", frozenset({"gastos.consultar_todas", "gastos.decidir"})),
    ],
)
def test_identidad_valida_recibe_solo_las_capacidades_locales(datos_sysadmin, grupo, capacidades):
    datos_sysadmin.update(grupos=["local_administracion"], subject_id=99)
    vinculos = {CLAVE: VinculoSysadmin(42, autorizado=True, grupos=(grupo, "desconocido"))}

    assert _simular(json.dumps(datos_sysadmin), vinculos) == ResultadoSimulacionSysadmin(
        "autorizada", Actor(42, capacidades, EMAIL)
    )


@pytest.mark.parametrize("campo", ["vigente", "pertenece"])
def test_baja_o_falta_de_pertenencia(datos_sysadmin, vinculos_autorizados, campo):
    datos_sysadmin[campo] = False

    resultado = _simular(json.dumps(datos_sysadmin), vinculos_autorizados)

    assert resultado == ResultadoSimulacionSysadmin("no_vigente")


@pytest.mark.parametrize(
    "campo", ["origen", "id_externo", "nombre_visible", "email", "pertenece", "vigente"]
)
def test_atributos_obligatorios(datos_sysadmin, vinculos_autorizados, campo):
    del datos_sysadmin[campo]

    resultado = _simular(json.dumps(datos_sysadmin), vinculos_autorizados)

    assert resultado == ResultadoSimulacionSysadmin("invalida")


@pytest.mark.parametrize(
    ("campo", "valor"),
    [
        ("origen", ""),
        ("id_externo", 42),
        ("nombre_visible", " "),
        ("email", "correo-invalido"),
        ("pertenece", "true"),
        ("vigente", 1),
    ],
)
def test_atributos_invalidos(datos_sysadmin, vinculos_autorizados, campo, valor):
    datos_sysadmin[campo] = valor

    resultado = _simular(json.dumps(datos_sysadmin), vinculos_autorizados)

    assert resultado == ResultadoSimulacionSysadmin("invalida")


@pytest.mark.parametrize("respuesta", ['{"origen":', "[]"])
def test_respuesta_json_invalida(respuesta, vinculos_autorizados):
    assert _simular(respuesta, vinculos_autorizados) == ResultadoSimulacionSysadmin("invalida")


def test_identidad_ausente(vinculos_autorizados):
    proveedor = ProveedorSysadminJSON({})
    resultado = simular_ingreso_sysadmin(
        proveedor, origen=ORIGEN, id_externo=ID_EXTERNO, vinculos=vinculos_autorizados
    )

    assert resultado == ResultadoSimulacionSysadmin("invalida")


@pytest.mark.parametrize("campo", ["origen", "id_externo"])
def test_respuesta_de_otro_sujeto_se_rechaza(datos_sysadmin, vinculos_autorizados, campo):
    datos_sysadmin[campo] = "otra-referencia"
    otra_clave = (datos_sysadmin["origen"], datos_sysadmin["id_externo"])
    vinculos_autorizados[otra_clave] = VinculoSysadmin(90, autorizado=True)

    resultado = _simular(json.dumps(datos_sysadmin), vinculos_autorizados)

    assert resultado == ResultadoSimulacionSysadmin("invalida")


def test_mismo_id_en_otro_origen_requiere_su_propio_vinculo(datos_sysadmin, vinculos_autorizados):
    otro_origen = "sysadmin-prueba"
    datos_sysadmin["origen"] = otro_origen

    assert _simular(
        json.dumps(datos_sysadmin), vinculos_autorizados, origen=otro_origen
    ) == ResultadoSimulacionSysadmin("pendiente")


def test_cambio_de_correo_conserva_sujeto_y_capacidades(datos_sysadmin, vinculos_autorizados):
    anterior = _simular(json.dumps(datos_sysadmin), vinculos_autorizados)
    nuevo_correo = "persona.actualizada@example.invalid"
    datos_sysadmin["email"] = nuevo_correo

    actual = _simular(json.dumps(datos_sysadmin), vinculos_autorizados)

    assert anterior == ResultadoSimulacionSysadmin(
        "autorizada", Actor(42, CAPACIDADES_SOLICITANTE, EMAIL)
    )
    assert actual == ResultadoSimulacionSysadmin(
        "autorizada", Actor(42, CAPACIDADES_SOLICITANTE, nuevo_correo)
    )


def test_colision_de_correo_con_cuenta_local_conserva_ambos_accesos(
    datos_sysadmin, vinculos_autorizados, settings
):
    settings.LOCAL_IDENTITY_ENABLED = True
    usuario = get_user_model()(pk=16, username="cuenta-sintetica-local")
    cuenta = CuentaLocal(
        user=usuario,
        nombre_completo="Cuenta Sintética",
        email=EMAIL,
        email_verificado_en=timezone.now(),
        estado=CuentaLocal.Estado.APROBADA,
    )
    respuesta = json.dumps(datos_sysadmin)
    grupos_locales = ("local_administracion",)
    actor_local = Actor(16, frozenset({"identidad.administrar_cuentas"}), EMAIL)

    assert actor_para_usuario(cuenta.user, group_names=grupos_locales) == actor_local
    assert _simular(respuesta, {}) == ResultadoSimulacionSysadmin("pendiente")
    assert _simular(respuesta, vinculos_autorizados) == ResultadoSimulacionSysadmin(
        "autorizada", Actor(42, CAPACIDADES_SOLICITANTE, EMAIL)
    )
    assert actor_para_usuario(cuenta.user, group_names=grupos_locales) == actor_local
