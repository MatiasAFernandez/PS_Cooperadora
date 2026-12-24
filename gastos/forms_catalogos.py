"""Formularios de centros de costo y parámetros operativos."""

from decimal import Decimal
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from gastos.forms_pagos import MontoMonetarioField
from gastos.models import (
    CentroCosto,
    ConfiguracionMoraGastos,
    ConfiguracionPlazosRendicionGastos,
    generar_codigo_centro_costo,
)


class CentroCostoForm(forms.ModelForm):
    """Formulario para la administración de centros de costo.

    El código identificador interno se genera automáticamente a partir del
    nombre cuando no se envía explícitamente.
    """

    codigo = forms.SlugField(
        max_length=50,
        required=False,
        strip=True,
        widget=forms.HiddenInput(),
    )

    class Meta:
        model = CentroCosto
        fields = ["codigo", "nombre", "activo"]
        widgets = {
            "nombre": forms.TextInput(
                attrs={"class": "form-control", "placeholder": "Ej. Laboratorio de Química"}
            ),
            "activo": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }
        error_messages = {
            "nombre": {
                "required": "Ingresá el nombre del centro de costo.",
            }
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("auto_id", "id_centro_%s")
        super().__init__(*args, **kwargs)

    def clean_codigo(self) -> str:
        return (self.cleaned_data.get("codigo") or "").strip().lower()

    def clean_nombre(self) -> str:
        nombre = (self.cleaned_data.get("nombre") or "").strip()
        if not nombre:
            raise ValidationError("Ingresá el nombre del centro de costo.")
        qs = CentroCosto.objects.filter(nombre__iexact=nombre)
        if self.instance.pk is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError("Ya existe un centro de costo con ese nombre.")
        return nombre

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        nombre = cleaned_data.get("nombre")
        codigo = cleaned_data.get("codigo")
        self._codigo_autogenerado = False
        if nombre and not codigo:
            cleaned_data["codigo"] = generar_codigo_centro_costo(nombre)
            self._codigo_autogenerado = True
        return cleaned_data

    def save(self, commit: bool = True) -> CentroCosto:
        instance = super().save(commit=False)
        if not commit:
            return instance
        if not getattr(self, "_codigo_autogenerado", False):
            try:
                with transaction.atomic():
                    instance.save()
            except IntegrityError as exc:
                qs_dup = CentroCosto.objects.filter(nombre__iexact=instance.nombre)
                if instance.pk is not None:
                    qs_dup = qs_dup.exclude(pk=instance.pk)
                if qs_dup.exists():
                    raise ValidationError(
                        {"nombre": "Ya existe un centro de costo con ese nombre."}
                    ) from exc
                raise ValidationError(
                    {"codigo": "Ya existe un centro de costo con ese código."}
                ) from exc
            return instance

        for _ in range(10):
            try:
                with transaction.atomic():
                    instance.save()
                return instance
            except IntegrityError as exc:
                if CentroCosto.objects.filter(nombre__iexact=instance.nombre).exists():
                    raise ValidationError(
                        {"nombre": "Ya existe un centro de costo con ese nombre."}
                    ) from exc
                instance.pk = None
                instance._state.adding = True
                instance.codigo = generar_codigo_centro_costo(instance.nombre)
        raise ValidationError(
            {
                "nombre": (
                    "No se pudo asignar un código disponible para este centro de costo. "
                    "Intentá nuevamente."
                )
            }
        )


class CentroCostoEdicionForm(forms.ModelForm):
    """Edición del nombre de un centro de costo con unicidad case-insensitive."""

    class Meta:
        model = CentroCosto
        fields = ["nombre"]
        error_messages = {
            "nombre": {
                "required": "Ingresá el nombre del centro de costo.",
            }
        }

    def clean_nombre(self) -> str:
        nombre = (self.cleaned_data.get("nombre") or "").strip()
        if not nombre:
            raise ValidationError("Ingresá el nombre del centro de costo.")
        qs = CentroCosto.objects.filter(nombre__iexact=nombre)
        if self.instance.pk is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError("Ya existe un centro de costo con ese nombre.")
        return nombre

    def save(self, commit: bool = True) -> CentroCosto:
        instance = super().save(commit=False)
        if not commit:
            return instance
        try:
            with transaction.atomic():
                instance.save(update_fields=["nombre"])
        except IntegrityError as exc:
            raise ValidationError(
                {"nombre": "Ya existe un centro de costo con ese nombre."}
            ) from exc
        return instance


class ParametrosATPForm(forms.Form):
    """Formulario para la configuración de la base imponible de retención ATP."""

    base_imponible_atp = MontoMonetarioField(
        label="Base imponible de retención ATP (ARS)",
        min_value=Decimal("0.00"),
        max_value=Decimal("9999999999.99"),
        max_digits=12,
        decimal_places=2,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "inputmode": "decimal",
                "autocomplete": "off",
                "placeholder": "90.000,00",
                "data-importe-monetario": "true",
                "data-importe-permitir-cero": "true",
            }
        ),
        help_text=(
            "Monto bruto a partir del cual se muestra el recordatorio preventivo de "
            "retención ATP al registrar un pago."
        ),
        error_messages={
            "required": "Ingresá la base imponible de retención ATP.",
            "invalid": "Ingresá un monto numérico válido.",
            "min_value": "Ingresá un valor mayor o igual a 0.",
            "max_value": "Ingresá un valor menor o igual a 9.999.999.999,99.",
        },
    )


class LimiteMoraGastosForm(forms.ModelForm):
    """Configuración del límite de trámites vencidos permitidos en Gastos."""

    class Meta:
        model = ConfiguracionMoraGastos
        fields = ("max_tramites_vencidos",)
        labels = {
            "max_tramites_vencidos": "Trámites vencidos permitidos antes del bloqueo",
        }
        help_texts = {
            "max_tramites_vencidos": (
                "Al superar esta cantidad de compras directas con rendición vencida, "
                "la cuenta queda bloqueada para presentar nuevos gastos. "
                "Con 0 se bloquea desde el primer vencimiento."
            ),
        }
        error_messages = {
            "max_tramites_vencidos": {
                "required": "Ingresá un número entero mayor o igual a 0.",
                "invalid": "Ingresá un número entero válido.",
                "min_value": "Ingresá un valor mayor o igual a 0.",
                "max_value": "Ingresá un valor menor o igual a 2.147.483.647.",
            },
        }


class PlazosRendicionGastosForm(forms.ModelForm):
    """Configuración de plazos de rendición documental y recordatorio de Gastos."""

    class Meta:
        model = ConfiguracionPlazosRendicionGastos
        fields = (
            "dias_gracia",
            "ultimos_dias_mes",
            "dia_mes_siguiente",
            "dias_recordatorio",
        )
        labels = {
            "dias_gracia": "Plazo general de rendición (días)",
            "ultimos_dias_mes": "Ventana de fin de mes (últimos días)",
            "dia_mes_siguiente": "Día límite del mes siguiente",
            "dias_recordatorio": "Anticipación del recordatorio (días)",
        }
        help_texts = {
            "dias_gracia": "Días corridos desde la fecha de pago (entre 1 y 365).",
            "ultimos_dias_mes": (
                "Últimos días del mes que habilitan el plazo ampliado (entre 1 y 28)."
            ),
            "dia_mes_siguiente": (
                "Día del mes siguiente para pagos en fin de mes (entre 1 y 28)."
            ),
            "dias_recordatorio": (
                "Días previos al vencimiento para el aviso por correo (entre 1 y 30)."
            ),
        }
        widgets = {
            "dias_gracia": forms.NumberInput(
                attrs={"min": 1, "max": 365, "step": 1, "inputmode": "numeric"}
            ),
            "ultimos_dias_mes": forms.NumberInput(
                attrs={"min": 1, "max": 28, "step": 1, "inputmode": "numeric"}
            ),
            "dia_mes_siguiente": forms.NumberInput(
                attrs={"min": 1, "max": 28, "step": 1, "inputmode": "numeric"}
            ),
            "dias_recordatorio": forms.NumberInput(
                attrs={"min": 1, "max": 30, "step": 1, "inputmode": "numeric"}
            ),
        }
        error_messages = {
            "dias_gracia": {
                "required": "Ingresá un número entero entre 1 y 365.",
                "invalid": "Ingresá un número entero válido.",
                "min_value": "Ingresá un valor mayor o igual a 1.",
                "max_value": "Ingresá un valor menor o igual a 365.",
            },
            "ultimos_dias_mes": {
                "required": "Ingresá un número entero entre 1 y 28.",
                "invalid": "Ingresá un número entero válido.",
                "min_value": "Ingresá un valor mayor o igual a 1.",
                "max_value": "Ingresá un valor menor o igual a 28.",
            },
            "dia_mes_siguiente": {
                "required": "Ingresá un número entero entre 1 y 28.",
                "invalid": "Ingresá un número entero válido.",
                "min_value": "Ingresá un valor mayor o igual a 1.",
                "max_value": "Ingresá un valor menor o igual a 28.",
            },
            "dias_recordatorio": {
                "required": "Ingresá un número entero entre 1 y 30.",
                "invalid": "Ingresá un número entero válido.",
                "min_value": "Ingresá un valor mayor o igual a 1.",
                "max_value": "Ingresá un valor menor o igual a 30.",
            },
        }
