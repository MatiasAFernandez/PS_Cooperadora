"""Lectura y configuración de parámetros operativos de gastos."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, transaction

from gastos.auth import has_capability
from gastos.models import (
    CambioLimiteMoraGastos,
    CambioPlazosRendicionGastos,
    ConfiguracionMoraGastos,
    ConfiguracionPlazosRendicionGastos,
    ParametroOperativo,
)

MAX_TRAMITES_MORA_PERMITIDOS = ConfiguracionMoraGastos.LIMITE_PREDETERMINADO


@dataclass(frozen=True, slots=True)
class PlazosRendicionGastos:
    """Parámetros vigentes o congelados para rendición documental y recordatorio."""

    dias_gracia: int
    ultimos_dias_mes: int
    dia_mes_siguiente: int
    dias_recordatorio: int


def plazos_rendicion_desde_settings() -> PlazosRendicionGastos:
    """Devuelve los plazos configurados en settings con respaldo en los defaults canónicos."""
    return PlazosRendicionGastos(
        dias_gracia=int(
            getattr(
                settings,
                "GASTOS_RENDICION_DIAS_GRACIA",
                ConfiguracionPlazosRendicionGastos.DIAS_GRACIA_PREDETERMINADO,
            )
        ),
        ultimos_dias_mes=int(
            getattr(
                settings,
                "GASTOS_RENDICION_ULTIMOS_DIAS_MES",
                ConfiguracionPlazosRendicionGastos.ULTIMOS_DIAS_MES_PREDETERMINADO,
            )
        ),
        dia_mes_siguiente=int(
            getattr(
                settings,
                "GASTOS_RENDICION_DIA_MES_SIGUIENTE",
                ConfiguracionPlazosRendicionGastos.DIA_MES_SIGUIENTE_PREDETERMINADO,
            )
        ),
        dias_recordatorio=int(
            getattr(
                settings,
                "GASTOS_RENDICION_RECORDATORIO_DIAS",
                ConfiguracionPlazosRendicionGastos.DIAS_RECORDATORIO_PREDETERMINADO,
            )
        ),
    )


def plazos_rendicion_gastos() -> PlazosRendicionGastos:
    """Devuelve los plazos vigentes en BD o el fallback a settings si no hay fila."""
    fila = (
        ConfiguracionPlazosRendicionGastos.objects.filter(pk=1)
        .values_list(
            "dias_gracia",
            "ultimos_dias_mes",
            "dia_mes_siguiente",
            "dias_recordatorio",
        )
        .first()
    )
    if fila is not None:
        return PlazosRendicionGastos(*fila)
    return plazos_rendicion_desde_settings()


def calcular_vencimiento_rendicion(
    fecha_pago: date,
    plazos: PlazosRendicionGastos,
) -> date:
    """Calcula la fecha límite de rendición conservando siempre la fecha más favorable."""
    vencimiento = fecha_pago + timedelta(days=plazos.dias_gracia)
    ultimo_dia = monthrange(fecha_pago.year, fecha_pago.month)[1]
    if fecha_pago.day > ultimo_dia - plazos.ultimos_dias_mes:
        inicio_mes_siguiente = fecha_pago.replace(day=ultimo_dia) + timedelta(days=1)
        vencimiento_fin_de_mes = inicio_mes_siguiente.replace(day=plazos.dia_mes_siguiente)
        vencimiento = max(vencimiento, vencimiento_fin_de_mes)
    return vencimiento


@transaction.atomic
def cambiar_plazos_rendicion_gastos(
    actor: Any,
    *,
    dias_gracia: int,
    ultimos_dias_mes: int,
    dia_mes_siguiente: int,
    dias_recordatorio: int,
) -> bool:
    """Actualiza los plazos de rendición para nuevos pagos y audita sólo si cambia algo."""
    if not has_capability(actor, "gestion.configurar"):
        raise PermissionDenied("No posee permisos para configurar plazos de rendición.")

    errores: dict[str, str] = {}
    if type(dias_gracia) is not int or not (
        ConfiguracionPlazosRendicionGastos.DIAS_GRACIA_MIN
        <= dias_gracia
        <= ConfiguracionPlazosRendicionGastos.DIAS_GRACIA_MAX
    ):
        errores["dias_gracia"] = "Ingresá un número entero entre 1 y 365."
    if type(ultimos_dias_mes) is not int or not (
        ConfiguracionPlazosRendicionGastos.ULTIMOS_DIAS_MES_MIN
        <= ultimos_dias_mes
        <= ConfiguracionPlazosRendicionGastos.ULTIMOS_DIAS_MES_MAX
    ):
        errores["ultimos_dias_mes"] = "Ingresá un número entero entre 1 y 28."
    if type(dia_mes_siguiente) is not int or not (
        ConfiguracionPlazosRendicionGastos.DIA_MES_SIGUIENTE_MIN
        <= dia_mes_siguiente
        <= ConfiguracionPlazosRendicionGastos.DIA_MES_SIGUIENTE_MAX
    ):
        errores["dia_mes_siguiente"] = "Ingresá un número entero entre 1 y 28."
    if type(dias_recordatorio) is not int or not (
        ConfiguracionPlazosRendicionGastos.DIAS_RECORDATORIO_MIN
        <= dias_recordatorio
        <= ConfiguracionPlazosRendicionGastos.DIAS_RECORDATORIO_MAX
    ):
        errores["dias_recordatorio"] = "Ingresá un número entero entre 1 y 30."
    if errores:
        raise ValidationError(errores)

    vigentes = plazos_rendicion_desde_settings()
    configuracion, _ = ConfiguracionPlazosRendicionGastos.objects.select_for_update().get_or_create(
        pk=1,
        defaults={
            "dias_gracia": vigentes.dias_gracia,
            "ultimos_dias_mes": vigentes.ultimos_dias_mes,
            "dia_mes_siguiente": vigentes.dia_mes_siguiente,
            "dias_recordatorio": vigentes.dias_recordatorio,
        },
    )
    anterior = (
        configuracion.dias_gracia,
        configuracion.ultimos_dias_mes,
        configuracion.dia_mes_siguiente,
        configuracion.dias_recordatorio,
    )
    nuevo = (dias_gracia, ultimos_dias_mes, dia_mes_siguiente, dias_recordatorio)
    if anterior == nuevo:
        return False

    configuracion.dias_gracia = dias_gracia
    configuracion.ultimos_dias_mes = ultimos_dias_mes
    configuracion.dia_mes_siguiente = dia_mes_siguiente
    configuracion.dias_recordatorio = dias_recordatorio
    configuracion.save(
        update_fields=[
            "dias_gracia",
            "ultimos_dias_mes",
            "dia_mes_siguiente",
            "dias_recordatorio",
        ]
    )
    CambioPlazosRendicionGastos.objects.create(
        autor_id=actor.subject_id,
        dias_gracia_anterior=anterior[0],
        dias_gracia_nuevo=nuevo[0],
        ultimos_dias_mes_anterior=anterior[1],
        ultimos_dias_mes_nuevo=nuevo[1],
        dia_mes_siguiente_anterior=anterior[2],
        dia_mes_siguiente_nuevo=nuevo[2],
        dias_recordatorio_anterior=anterior[3],
        dias_recordatorio_nuevo=nuevo[3],
    )
    return True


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
