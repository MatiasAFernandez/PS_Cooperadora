"""Formularios y utilidades del catálogo de proveedores frecuentes (SPEC-013 safe)."""

from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models.functions import Lower

from gastos.datos_transferencia import (
    CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR,
    LONGITUDES_DATOS_TRANSFERENCIA,
    MENSAJE_CBU_ALIAS_FRECUENTE,
    MENSAJE_CORREO_COMPROBANTE_INVALIDO,
    es_cbu_alias_frecuente,
)
from gastos.models import ProveedorFrecuente


class _BaseProveedorFrecuenteForm(forms.ModelForm):
    """Validación compartida para alta y edición de proveedores frecuentes."""

    nombre = forms.CharField(
        label="Nombre o razón social",
        max_length=LONGITUDES_DATOS_TRANSFERENCIA["titular_nombre"],
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Ej: Ferretería Norte S.R.L."}
        ),
    )
    identificacion = forms.CharField(
        label="CUIT / CUIL",
        max_length=LONGITUDES_DATOS_TRANSFERENCIA["identificacion"],
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Ej: 30-70965354-3"}
        ),
    )
    cbu_alias = forms.CharField(
        label="CBU o alias",
        max_length=LONGITUDES_DATOS_TRANSFERENCIA["cbu_alias"],
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Ej: ferreteria.norte.coop"}
        ),
    )
    correo_comprobante = forms.CharField(
        label="Correo para el comprobante",
        max_length=LONGITUDES_DATOS_TRANSFERENCIA["correo_comprobante"],
        widget=forms.EmailInput(
            attrs={"class": "form-control", "placeholder": "cobros@proveedor.ejemplo"}
        ),
    )

    def clean_nombre(self) -> str:
        valor = (self.cleaned_data.get("nombre") or "").strip()
        if not valor:
            raise ValidationError("Ingresá el nombre o razón social del proveedor.")
        qs = ProveedorFrecuente.objects.filter(nombre__iexact=valor)
        if self.instance.pk is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError("Ya existe un proveedor frecuente con ese nombre.")
        return valor

    def clean_identificacion(self) -> str:
        valor = (self.cleaned_data.get("identificacion") or "").strip()
        if not valor:
            raise ValidationError("Ingresá el CUIT o CUIL del proveedor.")
        return valor

    def clean_cbu_alias(self) -> str:
        valor = (self.cleaned_data.get("cbu_alias") or "").strip()
        if not valor:
            raise ValidationError("Ingresá el CBU o alias real del proveedor.")
        if es_cbu_alias_frecuente(valor):
            raise ValidationError(MENSAJE_CBU_ALIAS_FRECUENTE)
        return valor

    def clean_correo_comprobante(self) -> str:
        valor = (self.cleaned_data.get("correo_comprobante") or "").strip()
        if not valor:
            raise ValidationError("Ingresá el correo para enviar el comprobante.")
        try:
            validate_email(valor)
        except ValidationError as exc:
            raise ValidationError(MENSAJE_CORREO_COMPROBANTE_INVALIDO) from exc
        return valor

    def save(self, commit: bool = True) -> ProveedorFrecuente:
        instance = super().save(commit=False)
        if not commit:
            return instance
        try:
            with transaction.atomic():
                instance.save()
        except IntegrityError as exc:
            raise ValidationError(
                {"nombre": "Ya existe un proveedor frecuente con ese nombre."}
            ) from exc
        return instance


class ProveedorFrecuenteForm(_BaseProveedorFrecuenteForm):
    """Alta de un proveedor frecuente en el catálogo de Cooperadora."""

    class Meta:
        model = ProveedorFrecuente
        fields = ["nombre", "identificacion", "cbu_alias", "correo_comprobante", "activo"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("auto_id", "id_proveedor_%s")
        super().__init__(*args, **kwargs)


class ProveedorFrecuenteEdicionForm(_BaseProveedorFrecuenteForm):
    """Edición de un proveedor frecuente existente."""

    class Meta:
        model = ProveedorFrecuente
        fields = ["nombre", "identificacion", "cbu_alias", "correo_comprobante"]


def catalogo_proveedores_verificacion() -> dict[str, dict[str, str]]:
    """Devuelve datos de verificación de proveedores activos para compras directas (G04)."""
    return {
        str(proveedor.pk): {
            "nombre": proveedor.nombre,
            "identificacion": proveedor.identificacion,
            "cbu_alias": proveedor.cbu_alias,
            "correo_comprobante": proveedor.correo_comprobante,
        }
        for proveedor in ProveedorFrecuente.objects.filter(activo=True).order_by(
            Lower("nombre"), "pk"
        )
    }


def datos_transferencia_desde_proveedor(
    proveedor: ProveedorFrecuente,
    centro_costo_nombre: str = "",
) -> dict[str, Any]:
    """Construye la instantánea inmutable de datos de transferencia desde un proveedor frecuente."""
    return {
        "titular_nombre": proveedor.nombre,
        "identificacion": proveedor.identificacion,
        "cbu_alias": proveedor.cbu_alias,
        "correo_comprobante": proveedor.correo_comprobante,
        "centro_costo": (
            (centro_costo_nombre or "").strip() or CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR
        ),
    }
