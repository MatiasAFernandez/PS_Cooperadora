"""Formularios de gestión ABM de Eventos / Congresos de facturación (#289)."""

from __future__ import annotations

from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_slug
from django.forms import BaseInlineFormSet, inlineformset_factory
from django.utils.text import slugify

from comunes.campos import MontoMonetarioField

from .choices import CentroCosto, ProductoServicio
from .models_eventos import (
    CategoriaImporteEvento,
    EstadoEventoPublico,
    EventoPublicoFacturacion,
    ModoImporteEvento,
)

_CENTROS_COSTO_OPCIONES = [
    ("", "Sin centro de costo por defecto"),
    *((valor, etiqueta) for valor, etiqueta in CentroCosto.choices if valor != "OPCION_35"),
]
_PRODUCTOS_OPCIONES = [
    ("", "Sin producto o servicio por defecto"),
    *ProductoServicio.choices,
]


class EventoPublicoForm(forms.ModelForm):
    """Formulario de alta y edición de EventoPublicoFacturacion sin exponer código de acceso."""

    slug = forms.SlugField(
        label="Identificador de URL (slug)",
        max_length=120,
        required=False,
        help_text=(
            "Define la URL pública futura (/facturacion/eventos/<slug>/). "
            "Si lo dejás vacío al crear, se genera automáticamente desde el nombre."
        ),
    )
    fecha_inicio = forms.DateField(
        label="Fecha de inicio",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    fecha_fin = forms.DateField(
        label="Fecha de fin",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    centro_costo_defecto = forms.ChoiceField(
        label="Centro de costo por defecto",
        required=False,
        choices=_CENTROS_COSTO_OPCIONES,
    )
    producto_servicio_defecto = forms.ChoiceField(
        label="Producto o servicio por defecto",
        required=False,
        choices=_PRODUCTOS_OPCIONES,
    )
    importe_fijo = MontoMonetarioField(
        label="Importe fijo (ARS)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
    )
    accion_codigo = forms.ChoiceField(
        label="Código de acceso",
        required=False,
        choices=(
            ("mantener", "Mantener configuración actual"),
            ("establecer", "Establecer nuevo código"),
            ("quitar", "Quitar código de acceso"),
        ),
        initial="mantener",
        widget=forms.RadioSelect,
    )
    codigo_acceso = forms.CharField(
        label="Código de acceso",
        max_length=120,
        required=False,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={"autocomplete": "new-password", "placeholder": "Ingresá un código secreto"},
        ),
        help_text=(
            "Se guarda encriptado (hash). Nunca se almacena ni se vuelve a mostrar en texto plano."
        ),
    )

    class Meta:
        model = EventoPublicoFacturacion
        fields = (
            "nombre",
            "slug",
            "descripcion",
            "estado",
            "fecha_inicio",
            "fecha_fin",
            "centro_costo_defecto",
            "producto_servicio_defecto",
            "prefijo_detalle",
            "modo_importe",
            "importe_fijo",
            "comprobante_pago_obligatorio",
        )
        labels = {
            "nombre": "Nombre del evento",
            "descripcion": "Descripción",
            "estado": "Estado",
            "prefijo_detalle": "Prefijo de detalle de factura",
            "modo_importe": "Modo de importe",
            "comprobante_pago_obligatorio": "Exigir comprobante de pago al solicitar",
        }
        widgets = {
            "nombre": forms.TextInput(attrs={"placeholder": "Ej.: Congreso de Ingeniería 2026"}),
            "descripcion": forms.Textarea(
                attrs={"rows": 3, "placeholder": "Información breve del congreso o jornada."}
            ),
            "prefijo_detalle": forms.TextInput(
                attrs={"placeholder": "Ej.: Inscripción Congreso 2026 -"}
            ),
        }
        help_texts = {
            "prefijo_detalle": (
                "Texto opcional que precederá el detalle de las facturas generadas desde el evento."
            ),
            "comprobante_pago_obligatorio": (
                "Si está activo, quienes soliciten factura por este evento deberán adjuntar "
                "comprobante de pago."
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        es_edicion = bool(self.instance and self.instance.pk)
        if es_edicion:
            self.fields["slug"].required = True
            self.fields["slug"].help_text = (
                "Define la URL pública proyectada (/facturacion/eventos/<slug>/)."
            )
            if self.instance.requiere_codigo_acceso:
                self.fields["accion_codigo"].choices = [
                    ("mantener", "Mantener el código actual"),
                    ("establecer", "Reemplazar por un nuevo código"),
                    ("quitar", "Quitar código de acceso"),
                ]
            else:
                self.fields["accion_codigo"].choices = [
                    ("mantener", "Dejar sin código de acceso"),
                    ("establecer", "Establecer código de acceso"),
                ]
            self.fields["codigo_acceso"].label = "Nuevo código de acceso"
            if not self.is_bound:
                self.initial["accion_codigo"] = "mantener"
        else:
            self.fields["accion_codigo"].widget = forms.HiddenInput()
            self.fields["accion_codigo"].initial = "mantener"
            self.fields["codigo_acceso"].label = "Código de acceso"

    def clean_nombre(self):
        valor = " ".join((self.cleaned_data.get("nombre") or "").split())
        if not valor:
            raise ValidationError("Ingresá el nombre del evento.")
        return valor

    def clean_slug(self):
        raw = (self.cleaned_data.get("slug") or "").strip().lower()
        if not raw:
            if self.instance and self.instance.pk:
                raise ValidationError("Ingresá un identificador de URL (slug).")
            nombre = self.data.get(self.add_prefix("nombre"), "") if self.is_bound else ""
            raw = slugify(nombre)[:120]
            if not raw:
                raise ValidationError(
                    "No pudimos generar el slug desde el nombre; ingresalo manualmente."
                )
        validate_slug(raw)
        qs = EventoPublicoFacturacion.objects.filter(slug=raw)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError(
                "Ya existe otro evento con este identificador de URL (slug). Elegí uno distinto."
            )
        return raw

    def clean(self):
        data = super().clean()
        fecha_inicio = data.get("fecha_inicio")
        fecha_fin = data.get("fecha_fin")
        if fecha_inicio and fecha_fin and fecha_fin < fecha_inicio:
            self.add_error(
                "fecha_fin",
                "La fecha de fin no puede ser anterior a la fecha de inicio.",
            )

        es_edicion = bool(self.instance and self.instance.pk)
        accion_codigo = data.get("accion_codigo") or "mantener"
        codigo = (data.get("codigo_acceso") or "").strip()
        if es_edicion and accion_codigo == "establecer" and not codigo:
            self.add_error(
                "codigo_acceso",
                "Ingresá el nuevo código de acceso o elegí otra opción.",
            )
        if es_edicion and accion_codigo == "quitar":
            data["codigo_acceso"] = ""

        estado = data.get("estado")
        modo = data.get("modo_importe")
        importe_fijo = data.get("importe_fijo")
        if (
            estado == EstadoEventoPublico.ACTIVO
            and modo == ModoImporteEvento.FIJO
            and (importe_fijo is None or importe_fijo < Decimal("0.01"))
            and not self.has_error("importe_fijo")
        ):
            self.add_error(
                "importe_fijo",
                "Para activar un evento con importe fijo debés indicar un importe mayor o igual "
                "a $ 0,01.",
            )
        return data


class CategoriaImporteEventoForm(forms.ModelForm):
    """Fila de categoría de importe para eventos en modo CATEGORIAS."""

    nombre = forms.CharField(
        label="Categoría",
        max_length=120,
        widget=forms.TextInput(attrs={"placeholder": "Ej.: Estudiante UTN"}),
    )
    importe = MontoMonetarioField(
        label="Importe (ARS)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )
    orden = forms.IntegerField(
        label="Orden",
        min_value=0,
        initial=0,
        required=False,
        widget=forms.NumberInput(attrs={"min": "0", "step": "1"}),
    )
    activa = forms.BooleanField(label="Activa", required=False, initial=True)

    class Meta:
        model = CategoriaImporteEvento
        fields = ("nombre", "importe", "orden", "activa")

    def clean_nombre(self):
        valor = " ".join((self.cleaned_data.get("nombre") or "").split())
        if not valor:
            raise ValidationError("Ingresá el nombre de la categoría.")
        return valor

    def clean_orden(self):
        valor = self.cleaned_data.get("orden")
        return 0 if valor is None else valor


class BaseCategoriaImporteFormSet(BaseInlineFormSet):
    """Valida unicidad de nombres por evento y presencia de categorías activas."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        vistos: set[str] = set()
        for form in self.forms:
            if not getattr(form, "cleaned_data", None):
                continue
            if form.cleaned_data.get("DELETE"):
                continue
            nombre = form.cleaned_data.get("nombre")
            if not nombre:
                continue
            clave = nombre.casefold()
            if clave in vistos:
                form.add_error(
                    "nombre",
                    "Ya existe otra categoría con este nombre en el mismo evento.",
                )
            else:
                vistos.add(clave)

    def cantidad_activas_resultantes(self) -> int:
        total = 0
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            if not data or data.get("DELETE"):
                continue
            if data.get("nombre") and data.get("activa", False):
                total += 1
        return total


CategoriaImporteFormSet = inlineformset_factory(
    EventoPublicoFacturacion,
    CategoriaImporteEvento,
    form=CategoriaImporteEventoForm,
    formset=BaseCategoriaImporteFormSet,
    extra=3,
    can_delete=True,
)
