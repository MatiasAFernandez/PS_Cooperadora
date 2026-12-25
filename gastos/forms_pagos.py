"""Formularios de pago externo y normalización de importes."""

from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from django import forms

from comunes.campos import (
    _RE_ASCII_CON_MILES,
    _RE_ASCII_SIN_SEPARADORES,
    _RE_ASCII_SOLO_MILES,
    _RE_ES_AR_CON_MILES,
    _RE_ES_AR_SIN_MILES,
    _RE_ES_AR_SOLO_MILES,
    MontoMonetarioField,
    _parse_decimal_finito,
    normalizar_importe_monetario,
)
from gastos.contracts import OpcionDocumental

__all__ = [
    "ConstanciaATPForm",
    "MontoMonetarioField",
    "PagoExternoForm",
    "RectificacionPagoForm",
    "_RE_ASCII_CON_MILES",
    "_RE_ASCII_SIN_SEPARADORES",
    "_RE_ASCII_SOLO_MILES",
    "_RE_ES_AR_CON_MILES",
    "_RE_ES_AR_SIN_MILES",
    "_RE_ES_AR_SOLO_MILES",
    "_parse_decimal_finito",
    "normalizar_importe_monetario",
]


class PagoExternoForm(forms.Form):
    """Captura del pago externo documentado.

    El formulario sólo comprueba presencia y pertenencia de la opción documental
    al listado vigente. La normalización autoritativa de importes, fecha,
    referencias, neto derivado y archivos PDF corresponde al servicio C03
    ``gastos.payments.registrar_pago_externo``. El neto no se envía como
    autoridad: se muestra calculado y el servidor lo deriva.
    """

    monto_bruto = forms.CharField(
        label="Monto bruto · ARS",
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "inputmode": "decimal",
                "autocomplete": "off",
                "placeholder": "0,00",
                "data-campo": "bruto",
                "data-importe-monetario": "true",
            }
        ),
    )
    monto_retencion_atp = forms.CharField(
        label="Retención registrada · ARS",
        initial="0,00",
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "inputmode": "decimal",
                "autocomplete": "off",
                "placeholder": "0,00",
                "data-campo": "retencion",
                "data-importe-monetario": "true",
                "data-importe-permitir-cero": "true",
            }
        ),
        help_text="Importe informado por ATP. No se aplica una alícuota automáticamente.",
    )
    fecha_pago = forms.CharField(
        label="Fecha del pago",
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "type": "date",
                "autocomplete": "off",
            }
        ),
        error_messages={"required": "La fecha de pago es obligatoria."},
    )
    referencia_externa = forms.CharField(
        label="Número de operación / referencia bancaria",
        required=False,
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "placeholder": "Si figura en el comprobante",
            }
        ),
        help_text="Opcional. Si figura en el comprobante.",
    )
    referencia_atp = forms.CharField(
        label="Referencia de la constancia ATP",
        required=False,
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "placeholder": "Si figura en la constancia",
            }
        ),
    )
    referencia_documental = forms.ChoiceField(
        label="Comprobante comercial (factura o proforma)",
        choices=(),
        widget=forms.Select(attrs={"class": "form-control", "data-campo": "respaldo"}),
        help_text=(
            "Factura, presupuesto o proforma vigente del gasto. "
            "No es el comprobante bancario."
        ),
        error_messages={
            "required": "Seleccioná un documento de respaldo.",
            "invalid_choice": (
                "La opción documental seleccionada no está disponible para este gasto."
            ),
        },
    )
    comprobante_bancario = forms.FileField(
        label="Comprobante bancario",
        required=True,
        widget=forms.FileInput(
            attrs={
                "accept": "application/pdf,.pdf,image/jpeg,.jpg,.jpeg,image/png,.png",
                "class": "rp-file-input",
                "data-doc": "banco",
            }
        ),
        help_text=(
            "Comprobante de la transferencia ya realizada (PDF o imagen). "
            "Es obligatorio para registrar el pago."
        ),
        error_messages={"required": "Seleccioná el comprobante bancario (PDF o imagen)."},
    )
    constancia_atp = forms.FileField(
        label="Constancia de retención ATP",
        required=False,
        widget=forms.FileInput(
            attrs={
                "accept": "application/pdf,.pdf",
                "class": "rp-file-input",
                "data-doc": "atp",
            }
        ),
        error_messages={"empty": "El archivo de la constancia ATP está vacío."},
    )
    confirmar_con_mora = forms.BooleanField(
        label="Confirmar registro de pago con mora documental del solicitante",
        required=False,
    )

    def __init__(
        self,
        *args: Any,
        opciones_documentales: Iterable[OpcionDocumental] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.fields["referencia_documental"].choices = [
            (opcion.referencia_documental, self._etiqueta_opcion(opcion))
            for opcion in (opciones_documentales or ())
        ]

    @staticmethod
    def _etiqueta_opcion(opcion: OpcionDocumental) -> str:
        """Etiqueta legible sin exponer más datos que los del DTO seguro."""
        etiqueta = (opcion.etiqueta or "").strip()
        if etiqueta:
            return etiqueta
        if opcion.tipo_documento == "factura":
            return "Factura o Ticket-Factura de proveedor"
        return f"Documento de respaldo ({opcion.tipo_documento})"

    def clean_monto_bruto(self) -> str:
        bruto_raw = self.cleaned_data.get("monto_bruto", "")
        return normalizar_importe_monetario(bruto_raw, "monto_bruto")

    def clean_monto_retencion_atp(self) -> str:
        retencion_raw = self.cleaned_data.get("monto_retencion_atp", "")
        if retencion_raw in (None, ""):
            return "0.00"
        return normalizar_importe_monetario(retencion_raw, "monto_retencion_atp")

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        bruto_str = cleaned_data.get("monto_bruto")
        retencion_str = cleaned_data.get("monto_retencion_atp")
        retencion = _parse_decimal_finito(retencion_str)
        if bruto_str and retencion_str:
            bruto = _parse_decimal_finito(bruto_str)
            if bruto is not None and retencion is not None and retencion >= bruto:
                self.add_error(
                    "monto_retencion_atp",
                    "La retención debe ser menor que el monto bruto.",
                )

        constancia_atp = cleaned_data.get("constancia_atp")
        referencia_atp = (cleaned_data.get("referencia_atp") or "").strip()

        if retencion == Decimal("0.00"):
            if constancia_atp:
                self.add_error(
                    "constancia_atp",
                    "Con retención cero no corresponde incorporar una constancia ATP.",
                )
            if referencia_atp:
                self.add_error(
                    "referencia_atp",
                    "Con retención cero no corresponde informar una referencia ATP.",
                )
        elif constancia_atp is not None:
            from gastos.payments import PaymentInvalidInputError, _validar_pdf

            try:
                _validar_pdf(constancia_atp, etiqueta="La constancia ATP")
            except PaymentInvalidInputError as exc:
                self.add_error("constancia_atp", str(exc))
            finally:
                if hasattr(constancia_atp, "seek"):
                    constancia_atp.seek(0)
        return cleaned_data


class RectificacionPagoForm(forms.Form):
    """Rectificación de datos efectivos y del comprobante bancario."""

    version_esperada = forms.IntegerField(widget=forms.HiddenInput)
    motivo = forms.CharField(
        label="Motivo de la rectificación",
        max_length=500,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Explicá qué corregís y por qué.",
            }
        ),
        error_messages={"required": "El motivo de la rectificación es obligatorio."},
    )
    fecha_pago = forms.CharField(
        label="Fecha del pago",
        strip=False,
        widget=forms.TextInput(attrs={"class": "form-control", "type": "date"}),
    )
    monto_bruto = forms.CharField(
        label="Monto bruto · ARS",
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "inputmode": "decimal",
                "autocomplete": "off",
                "placeholder": "0,00",
                "data-campo": "bruto",
                "data-importe-monetario": "true",
            }
        ),
    )
    monto_retencion_atp = forms.CharField(
        label="Retención registrada · ARS",
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "inputmode": "decimal",
                "autocomplete": "off",
                "placeholder": "0,00",
                "data-campo": "retencion",
                "data-importe-monetario": "true",
                "data-importe-permitir-cero": "true",
            }
        ),
    )
    referencia_externa = forms.CharField(
        label="Número de operación / referencia bancaria",
        required=False,
        strip=False,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    referencia_atp = forms.CharField(
        label="Referencia de la constancia ATP",
        required=False,
        strip=False,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    comprobante_bancario = forms.FileField(
        label="Reemplazar comprobante bancario",
        required=False,
        widget=forms.FileInput(
            attrs={
                "accept": "application/pdf,.pdf,image/jpeg,.jpg,.jpeg,image/png,.png",
                "class": "rp-file-input",
                "data-doc": "banco",
            }
        ),
        help_text="Opcional. Si lo reemplazás, la versión anterior se conserva.",
    )

    def clean_monto_bruto(self) -> str:
        bruto_raw = self.cleaned_data.get("monto_bruto", "")
        return normalizar_importe_monetario(bruto_raw, "monto_bruto")

    def clean_monto_retencion_atp(self) -> str:
        retencion_raw = self.cleaned_data.get("monto_retencion_atp", "")
        if retencion_raw in (None, ""):
            return "0.00"
        return normalizar_importe_monetario(retencion_raw, "monto_retencion_atp")

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        bruto_str = cleaned_data.get("monto_bruto")
        retencion_str = cleaned_data.get("monto_retencion_atp")
        retencion = _parse_decimal_finito(retencion_str)
        if bruto_str and retencion_str:
            bruto = _parse_decimal_finito(bruto_str)
            if bruto is not None and retencion is not None and retencion >= bruto:
                self.add_error(
                    "monto_retencion_atp",
                    "La retención debe ser menor que el monto bruto.",
                )
        referencia_atp = (cleaned_data.get("referencia_atp") or "").strip()
        if retencion == Decimal("0.00") and referencia_atp:
            self.add_error(
                "referencia_atp",
                "Con retención cero no corresponde informar una referencia ATP.",
            )
        return cleaned_data


class ConstanciaATPForm(forms.Form):
    """Aporte posterior de la constancia ATP con motivo y versión esperada."""

    version_esperada = forms.IntegerField(widget=forms.HiddenInput)
    motivo = forms.CharField(
        label="Motivo del aporte",
        max_length=500,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Explicá por qué incorporás la constancia ahora.",
            }
        ),
        error_messages={"required": "El motivo del aporte es obligatorio."},
    )
    constancia_atp = forms.FileField(
        label="Constancia de retención ATP",
        required=True,
        widget=forms.FileInput(
            attrs={
                "accept": "application/pdf,.pdf",
                "class": "rp-file-input",
                "data-doc": "atp",
            }
        ),
        error_messages={"required": "Seleccioná el PDF de la constancia ATP."},
    )
