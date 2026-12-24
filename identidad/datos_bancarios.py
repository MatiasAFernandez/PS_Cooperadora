"""Validación y gestión de datos bancarios personales en Mi cuenta (Issue #297).

Este módulo pertenece exclusivamente a ``identidad`` y mantiene cero acoplamiento
hacia ``gastos``. Sus reglas de longitud, recorte y saneamiento son coherentes
con los datos operativos de transferencia, permitiendo dejar vacío el correo de
comprobante en el perfil personal (sin autocompletar nunca el correo de sesión).
"""

from collections.abc import Mapping
from typing import Any

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction

from identidad.models import DatosBancariosPersonales

CAMPOS_DATOS_BANCARIOS_PERSONALES: tuple[str, ...] = (
    "titular_nombre",
    "identificacion",
    "cbu_alias",
    "correo_comprobante",
)

CAMPOS_OBLIGATORIOS_DATOS_BANCARIOS_PERSONALES: tuple[str, ...] = (
    "titular_nombre",
    "identificacion",
    "cbu_alias",
)

ETIQUETAS_DATOS_BANCARIOS_PERSONALES: dict[str, str] = {
    "titular_nombre": "Titular de la cuenta",
    "identificacion": "CUIT / CUIL",
    "cbu_alias": "CBU o alias de la cuenta",
    "correo_comprobante": "Correo para el comprobante",
}

LONGITUDES_DATOS_BANCARIOS_PERSONALES: dict[str, int] = {
    "titular_nombre": 200,
    "identificacion": 100,
    "cbu_alias": 128,
    "correo_comprobante": 254,
}

MENSAJE_CBU_ALIAS_FRECUENTE = (
    "«frecuente» no es un CBU ni un alias válido: ingresá el CBU o alias real de tu cuenta."
)
MENSAJE_CORREO_COMPROBANTE_INVALIDO = (
    "Ingresá un correo de destino válido, por ejemplo nombre@dominio.test."
)


def es_cbu_alias_frecuente(valor: str) -> bool:
    """Detecta el literal «frecuente» sin distinguir mayúsculas ni espacios exteriores."""
    return valor.strip().casefold() == "frecuente"


def validar_datos_bancarios_personales(datos: Mapping[str, Any]) -> dict[str, str]:
    """Valida y normaliza los datos bancarios personales del usuario.

    - ``titular_nombre``, ``identificacion`` y ``cbu_alias`` son obligatorios.
    - ``correo_comprobante`` es opcional: si viene vacío se guarda ``""`` sin
      autocompletarlo desde el correo de la cuenta.
    - Rechaza caracteres nulos (``\\x00``), longitudes excedidas, el literal
      ``frecuente`` en ``cbu_alias`` y correos con sintaxis inválida.
    """
    if not isinstance(datos, Mapping):
        raise ValidationError(
            "Los datos bancarios personales deben informarse como un conjunto de campos."
        )

    valores: dict[str, str] = {}
    errores: dict[str, list[str]] = {}

    for campo in CAMPOS_DATOS_BANCARIOS_PERSONALES:
        etiqueta = ETIQUETAS_DATOS_BANCARIOS_PERSONALES[campo]
        valor = datos.get(campo, "")
        if valor is None:
            valor = ""
        if not isinstance(valor, str):
            errores.setdefault(campo, []).append(
                f"El campo «{etiqueta}» debe ser texto."
            )
            valores[campo] = ""
            continue
        if "\x00" in valor:
            errores.setdefault(campo, []).append(
                "Los datos bancarios no pueden contener caracteres nulos."
            )
            valores[campo] = ""
            continue
        valor = valor.strip()
        limite = LONGITUDES_DATOS_BANCARIOS_PERSONALES[campo]
        if len(valor) > limite:
            errores.setdefault(campo, []).append(
                f"El campo «{etiqueta}» supera el máximo de {limite} caracteres."
            )
        if campo in CAMPOS_OBLIGATORIOS_DATOS_BANCARIOS_PERSONALES and not valor:
            errores.setdefault(campo, []).append(
                f"El campo «{etiqueta}» es obligatorio."
            )
        valores[campo] = valor

    if "cbu_alias" not in errores and es_cbu_alias_frecuente(valores["cbu_alias"]):
        errores.setdefault("cbu_alias", []).append(MENSAJE_CBU_ALIAS_FRECUENTE)

    if "correo_comprobante" not in errores and valores["correo_comprobante"]:
        try:
            validate_email(valores["correo_comprobante"])
        except ValidationError:
            errores.setdefault("correo_comprobante", []).append(
                MENSAJE_CORREO_COMPROBANTE_INVALIDO
            )

    if errores:
        raise ValidationError(errores)

    return valores


def obtener_datos_bancarios_personales(
    user_id: int | None,
) -> DatosBancariosPersonales | None:
    """Obtiene los datos bancarios personales propios de un usuario o ``None``."""
    if user_id is None:
        return None
    return DatosBancariosPersonales.objects.filter(user_id=user_id).first()


def datos_bancarios_para_precarga(actor: Any) -> dict[str, str] | None:
    """Devuelve el diccionario editable para precargar reintegros del actor actual.

    Retorna ``None`` si el actor es inválido o no guardó datos bancarios en Mi
    cuenta. Nunca copia el correo de sesión cuando ``correo_comprobante`` quedó
    vacío.
    """
    subject_id = getattr(actor, "subject_id", None)
    if subject_id is None:
        return None
    registro = obtener_datos_bancarios_personales(subject_id)
    if registro is None:
        return None
    return {
        "titular_nombre": registro.titular_nombre,
        "identificacion": registro.identificacion,
        "cbu_alias": registro.cbu_alias,
        "correo_comprobante": registro.correo_comprobante,
    }


@transaction.atomic
def guardar_datos_bancarios_personales(
    *,
    user: Any,
    datos: Mapping[str, Any],
) -> DatosBancariosPersonales:
    """Crea o actualiza los datos bancarios personales del usuario autenticado."""
    valores = validar_datos_bancarios_personales(datos)
    registro, _ = DatosBancariosPersonales.objects.update_or_create(
        user=user,
        defaults=valores,
    )
    return registro


@transaction.atomic
def eliminar_datos_bancarios_personales(*, user: Any) -> bool:
    """Elimina los datos bancarios personales del usuario autenticado si existen."""
    eliminados, _ = DatosBancariosPersonales.objects.filter(user_id=user.pk).delete()
    return eliminados > 0
