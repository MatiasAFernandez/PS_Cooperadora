"""Interpretación estricta y uniforme del consentimiento explícito en Facturación."""

from django import forms

_VALORES_CONSENTIMIENTO_EXPLICITO = frozenset({"on", "true", "1"})


def consentimiento_explicito(valor) -> bool:
    """Acepta únicamente marcaciones explícitas válidas; cualquier otro valor es False."""
    if valor is True:
        return True
    if isinstance(valor, str):
        return valor.strip().lower() in _VALORES_CONSENTIMIENTO_EXPLICITO
    return False


class CheckboxConsentimientoExplicito(forms.CheckboxInput):
    """Checkbox cuya extracción desde QueryDict/dict aplica la misma regla que el campo."""

    def __init__(self, attrs=None):
        super().__init__(attrs=attrs, check_test=consentimiento_explicito)

    def value_from_datadict(self, data, files, name):
        if name not in data:
            return False
        return consentimiento_explicito(data.get(name))


class CampoConsentimientoExplicito(forms.BooleanField):
    """BooleanField desmarcado por defecto con interpretación unificada de consentimiento."""

    widget = CheckboxConsentimientoExplicito

    def __init__(self, **kwargs):
        kwargs.setdefault("required", False)
        kwargs.setdefault("initial", False)
        super().__init__(**kwargs)

    def to_python(self, value):
        return consentimiento_explicito(value)
