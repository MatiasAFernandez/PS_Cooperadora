"""Excepciones y validación de versiones compartidas por los servicios de gastos."""

from typing import Any


class ExpenseError(Exception):
    """Excepción base para errores de negocio del módulo de gastos."""


class ExpenseNotFoundError(ExpenseError):
    """Solicitud no encontrada o no visible para el actor (HTTP 404)."""


class ExpensePermissionDeniedError(ExpenseError):
    """Actor no autorizado para decidir sobre la solicitud (HTTP 403)."""


class InvalidDecisionInputError(ExpenseError):
    """Acción, versión o motivo inválidos validados dentro del servicio (HTTP 400)."""


class InvalidSubsanacionInputError(ExpenseError):
    """Datos o versión inválidos al subsanar una solicitud observada (HTTP 400)."""


class InvalidCierreInputError(ExpenseError):
    """Observación, huella o versión inválidos al cerrar una solicitud (HTTP 400)."""


class ConcurrencyConflictError(ExpenseError):
    """Versión desactualizada de la solicitud (HTTP 409)."""


class InvalidTransitionError(ExpenseError):
    """Transición no permitida desde el estado actual en base de datos (HTTP 409)."""


def _validar_version_entera(expected_version: Any, exc_cls: type[ExpenseError]) -> int:
    """Valida que expected_version sea un entero no negativo sin truncar ni aceptar bool."""
    if isinstance(expected_version, bool) or expected_version is None:
        raise exc_cls("La versión esperada debe ser un entero no negativo.")

    if isinstance(expected_version, str):
        val = expected_version.strip()
        if not (val.isascii() and val.isdigit()):
            raise exc_cls("La versión esperada debe ser un entero no negativo.")
        try:
            return int(val)
        except ValueError:
            raise exc_cls("La versión esperada debe ser un entero no negativo.") from None
    if isinstance(expected_version, int) and not isinstance(expected_version, bool):
        if expected_version < 0:
            raise exc_cls("La versión esperada debe ser un entero no negativo.")
        return expected_version
    raise exc_cls("La versión esperada debe ser un entero no negativo.")
