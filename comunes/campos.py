"""Campos y normalización compartidos de importes monetarios (ARS / es-AR)."""

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from django import forms
from django.core.exceptions import ValidationError

_RE_ASCII_SIN_SEPARADORES = re.compile(r"^[+-]?\d+(?:\.\d{1,2})?$")
_RE_ASCII_CON_MILES = re.compile(r"^[+-]?\d{1,3}(?:,\d{3})+\.\d{1,2}$")
_RE_ASCII_SOLO_MILES = re.compile(r"^[+-]?\d{1,3}(?:,\d{3}){2,}$")
_RE_ES_AR_SIN_MILES = re.compile(r"^[+-]?\d+,\d{1,2}$")
_RE_ES_AR_CON_MILES = re.compile(r"^[+-]?\d{1,3}(?:\.\d{3})+,\d{1,2}$")
_RE_ES_AR_SOLO_MILES = re.compile(r"^[+-]?\d{1,3}(?:\.\d{3}){2,}$")

_WIDGET_ATTRS_IMPORTE = {
    "inputmode": "decimal",
    "autocomplete": "off",
    "placeholder": "0,00",
    "data-importe-monetario": "true",
}


def normalizar_importe_monetario(valor: Any, nombre_campo: str = "importe") -> str:
    """Normaliza un importe escrito/pegado en es-AR o estándar a formato ASCII '0.00'.

    Acepta formato estándar ASCII (punto decimal, coma de miles opcional bien agrupada)
    o formato es-AR (coma decimal, punto de miles opcional bien agrupado).
    Los formatos ambiguos (como '1.234' o '1,234') o malformados (como '1.2.3')
    se preservan sin alterar para que la validación autoritativa del servicio
    los rechace conforme a su contrato riguroso.
    """
    if valor in (None, ""):
        return ""
    texto = str(valor).strip()
    if not texto:
        return ""
    sin_prefijo = texto
    if sin_prefijo.startswith("$"):
        sin_prefijo = sin_prefijo[1:].strip()

    if _RE_ASCII_SIN_SEPARADORES.fullmatch(sin_prefijo):
        return sin_prefijo
    if _RE_ASCII_CON_MILES.fullmatch(sin_prefijo) or _RE_ASCII_SOLO_MILES.fullmatch(sin_prefijo):
        return sin_prefijo.replace(",", "")
    if _RE_ES_AR_SIN_MILES.fullmatch(sin_prefijo):
        return sin_prefijo.replace(",", ".")
    if _RE_ES_AR_CON_MILES.fullmatch(sin_prefijo) or _RE_ES_AR_SOLO_MILES.fullmatch(sin_prefijo):
        return sin_prefijo.replace(".", "").replace(",", ".")

    return texto


def _parse_decimal_finito(valor: str | None) -> Decimal | None:
    """Convierte a Decimal únicamente valores finitos; devuelve None si no aplica."""
    if not valor:
        return None
    try:
        numero = Decimal(valor)
    except (ValueError, InvalidOperation):
        return None
    return numero if numero.is_finite() else None


class MontoMonetarioField(forms.DecimalField):
    """Campo decimal que normaliza importes ARS/estándar sin relajar reglas ambiguas."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if "widget" not in kwargs:
            kwargs["widget"] = forms.TextInput(attrs=dict(_WIDGET_ATTRS_IMPORTE))
        super().__init__(*args, **kwargs)

    def to_python(self, value: Any) -> Decimal | None:
        if isinstance(value, float | bool):
            raise ValidationError(self.error_messages["invalid"], code="invalid")
        if value in self.empty_values:
            return None
        if isinstance(value, str):
            value = normalizar_importe_monetario(value)
            if value == "":
                return None
            if not _RE_ASCII_SIN_SEPARADORES.fullmatch(value):
                raise ValidationError(
                    self.error_messages["invalid"], code="invalid"
                )
        return super().to_python(value)
