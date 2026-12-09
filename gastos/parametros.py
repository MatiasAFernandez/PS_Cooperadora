"""Lectura y configuración de parámetros operativos de gastos."""

from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, transaction

from gastos.auth import has_capability
from gastos.models import CambioLimiteMoraGastos, ConfiguracionMoraGastos, ParametroOperativo

MAX_TRAMITES_MORA_PERMITIDOS = ConfiguracionMoraGastos.LIMITE_PREDETERMINADO


def limite_mora_gastos() -> int:
    """Devuelve el máximo vigente de trámites vencidos permitidos en Gastos."""
    valor = (
        ConfiguracionMoraGastos.objects.filter(pk=1)
        .values_list("max_tramites_vencidos", flat=True)
        .first()
    )
    return MAX_TRAMITES_MORA_PERMITIDOS if valor is None else valor


@transaction.atomic
def cambiar_limite_mora_gastos(actor: Any, limite: int) -> None:
    """Actualiza el límite de trámites vencidos de Gastos y registra auditoría si cambia."""
    if not has_capability(actor, "gestion.configurar"):
        raise PermissionDenied("No posee permisos para configurar bloqueos.")
    if type(limite) is not int or not 0 <= limite <= 2_147_483_647:
        raise ValidationError("Ingresá un número entero mayor o igual a 0.")
    configuracion, _ = ConfiguracionMoraGastos.objects.select_for_update().get_or_create(pk=1)
    anterior = configuracion.max_tramites_vencidos
    if anterior != limite:
        configuracion.max_tramites_vencidos = limite
        configuracion.save(update_fields=["max_tramites_vencidos"])
        CambioLimiteMoraGastos.objects.create(
            autor_id=actor.subject_id,
            anterior=anterior,
            nuevo=limite,
        )


CLAVE_PARAMETRO_ATP_BASE = "ATP_BASE_IMPONIBLE"
VALOR_DEFECTO_ATP_BASE = Decimal("90000.00")
MIN_PARAMETRO_DECIMAL = Decimal("0.00")
MAX_PARAMETRO_DECIMAL = Decimal("9999999999.99")


def obtener_parametro_decimal(clave: str, default: Decimal) -> Decimal:
    """Recupera un parámetro decimal de base de datos con fallback determinista en código.

    Devuelve el valor predeterminado si no hay una fila para la clave en ParametroOperativo.
    """
    try:
        valor = (
            ParametroOperativo.objects.filter(clave=clave)
            .values_list("valor_decimal", flat=True)
            .first()
        )
        if valor is not None:
            return Decimal(str(valor))
    except (DatabaseError, InvalidOperation, TypeError, ValueError):
        pass
    return default


def obtener_base_imponible_atp() -> Decimal:
    """Devuelve la base imponible vigente para retenciones de ATP provincial."""
    return obtener_parametro_decimal(CLAVE_PARAMETRO_ATP_BASE, VALOR_DEFECTO_ATP_BASE)


def _validar_actor_parametros(actor: Any) -> Any:
    """Exige un actor autorizado para modificar parámetros operativos de Gastos."""
    if actor is None or not (
        has_capability(actor, "gastos.decidir")
        or has_capability(actor, "gastos.registrar_pago")
        or has_capability(actor, "gestion.configurar")
    ):
        raise PermissionDenied(
            "El actor no posee permisos para modificar parámetros operativos de gastos."
        )
    return actor


def _validar_valor_parametro_decimal(valor: Any) -> Decimal:
    """Valida que el parámetro decimal sea finito y esté en [0.00, 9999999999.99]."""
    if not isinstance(valor, Decimal) or not valor.is_finite():
        raise ValidationError("El valor del parámetro debe ser un número decimal finito.")
    if valor < MIN_PARAMETRO_DECIMAL or valor > MAX_PARAMETRO_DECIMAL:
        raise ValidationError(
            "El valor del parámetro debe estar entre 0,00 y 9.999.999.999,99."
        )
    return valor


@transaction.atomic
def actualizar_parametro_decimal(
    *,
    clave: str,
    valor: Decimal,
    actor: Any = None,
    descripcion: str = "",
) -> ParametroOperativo:
    """Crea o actualiza un parámetro decimal operativo validando permiso y rango."""
    _validar_actor_parametros(actor)
    valor_validado = _validar_valor_parametro_decimal(valor)
    user_id = getattr(actor, "subject_id", None) or getattr(actor, "pk", None)
    param, _ = ParametroOperativo.objects.update_or_create(
        clave=clave,
        defaults={
            "valor_decimal": valor_validado,
            "descripcion": descripcion,
            "modificado_por_id": user_id,
        },
    )
    return param


@transaction.atomic
def actualizar_base_imponible_atp(
    *,
    base_imponible: Decimal,
    actor: Any,
) -> ParametroOperativo:
    """Actualiza de forma atómica la base imponible vigente de retención ATP."""
    return actualizar_parametro_decimal(
        clave=CLAVE_PARAMETRO_ATP_BASE,
        valor=base_imponible,
        actor=actor,
        descripcion="Base imponible mínima sujeta a retención ATP",
    )
