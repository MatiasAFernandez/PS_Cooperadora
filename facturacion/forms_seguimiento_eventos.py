"""Formularios del seguimiento privado temporal para participantes de Eventos (#291)."""

from __future__ import annotations

from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError

from comunes.campos import MontoMonetarioField
from comunes.templatetags.formato_ars import ars

from .choices import (
    MEDIOS_PAGO_EFECTIVOS,
    CentroCosto,
    CondicionIVA,
    ModalidadCobro,
    ProductoServicio,
)
from .models import SolicitudFacturacion
from .models_eventos import EventoPublicoFacturacion, ModoImporteEvento
from .validation import validar_cuit

CONSERVAR_CATEGORIA_SENTINEL = "__CONSERVAR__"

_CENTROS_COSTO_PUBLICOS = [
    ("", "Seleccioná…"),
    *((valor, etiqueta) for valor, etiqueta in CentroCosto.choices if valor != "OPCION_35"),
]
_PRODUCTOS_PUBLICOS = [
    ("", "Seleccioná…"),
    *ProductoServicio.choices,
]
_MEDIOS_EFECTIVOS_OPCIONES = [
    ("", "Seleccioná…"),
    *(
        (valor, etiqueta)
        for valor, etiqueta in ModalidadCobro.choices
        if valor in MEDIOS_PAGO_EFECTIVOS
    ),
]


class CorregirSolicitudEventoPublicoForm(forms.Form):
    """Formulario de corrección de solicitud OBSERVADA por enlace privado (#291)."""

    mismo_correo_factura = forms.BooleanField(
        label="Usar el correo de contacto para recibir la factura",
        required=False,
    )
    email_envio_factura = forms.EmailField(
        label="Correo para enviar la factura",
        max_length=254,
        required=False,
        widget=forms.EmailInput(
            attrs={"autocomplete": "email", "placeholder": "facturacion@ejemplo.com"}
        ),
        help_text="Completá este campo sólo si querés recibir la factura en otra dirección.",
    )
    nombre_solicitante = forms.CharField(
        label="Nombre y apellido del solicitante",
        max_length=200,
        widget=forms.TextInput(attrs={"autocomplete": "name"}),
    )
    cuit_receptor = forms.CharField(
        label="CUIT o CUIL del receptor de la factura",
        max_length=13,
        widget=forms.TextInput(
            attrs={
                "inputmode": "numeric",
                "placeholder": "11 dígitos, sin guiones (ej.: 20123456789)",
            }
        ),
    )
    nombre_receptor = forms.CharField(
        label="Nombre o razón social del receptor",
        max_length=255,
    )
    condicion_iva = forms.ChoiceField(
        label="Condición ante el IVA",
        choices=[("", "Seleccioná…"), *CondicionIVA.choices],
    )
    detalle_factura = forms.CharField(
        label="Detalle o aclaraciones para la factura",
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    observaciones = forms.CharField(
        label="Observaciones adicionales",
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    modalidad_cobro = forms.ChoiceField(
        label="Medio de pago",
        choices=_MEDIOS_EFECTIVOS_OPCIONES,
        required=False,
    )
    fecha_operacion_declarada = forms.DateField(
        label="Fecha de operación",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    numero_operacion_declarado = forms.CharField(
        label="Número de operación o comprobante",
        max_length=100,
        required=False,
    )
    importe_operacion_declarado = MontoMonetarioField(
        label="Importe abonado (ARS)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
    )
    archivo_comprobante = forms.FileField(
        label="Comprobante de pago",
        required=False,
        widget=forms.FileInput(
            attrs={"accept": "application/pdf,.pdf,image/jpeg,.jpg,.jpeg,image/png,.png"}
        ),
    )
    retirar_comprobante = forms.BooleanField(
        label="Retirar el comprobante de pago inicial declarado",
        required=False,
    )
    nota_correccion = forms.CharField(
        label="Aclaración sobre los cambios realizados",
        required=False,
        max_length=2000,
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "placeholder": "Contale brevemente a Cooperadora qué corregiste (opcional).",
            }
        ),
    )

    def __init__(
        self,
        *args,
        solicitud: SolicitudFacturacion,
        evento: EventoPublicoFacturacion | None,
        documento_actual: bool = False,
        **kwargs,
    ):
        self.solicitud = solicitud
        self.evento = evento
        self.documento_actual = documento_actual
        super().__init__(*args, **kwargs)

        modo = evento.modo_importe if evento is not None else ModoImporteEvento.LIBRE
        pago_obligatorio = (
            bool(evento.comprobante_pago_obligatorio) if evento is not None else False
        )
        centro_fijado = bool(evento.centro_costo_defecto) if evento is not None else False
        producto_fijado = bool(evento.producto_servicio_defecto) if evento is not None else False

        if evento is not None and evento.prefijo_detalle.strip():
            self.fields["detalle_factura"].help_text = (
                f"Se conserva el prefijo «{evento.prefijo_detalle.strip()}»."
            )

        if modo == ModoImporteEvento.CATEGORIAS and evento is not None:
            categorias = list(
                evento.categorias_importe.filter(activa=True).order_by("orden", "pk")
            )
            opciones = [
                (
                    CONSERVAR_CATEGORIA_SENTINEL,
                    f"Conservar importe actual ({ars(solicitud.importe_factura)})",
                ),
                *((str(cat.pk), f"{cat.nombre} — {ars(cat.importe)}") for cat in categorias),
            ]
            self.fields["categoria_importe"] = forms.ChoiceField(
                label="Categoría de inscripción",
                choices=opciones,
                error_messages={
                    "required": "Seleccioná una categoría activa o conservá el importe actual.",
                    "invalid_choice": (
                        "La categoría seleccionada no está disponible para este evento."
                    ),
                },
            )
        elif modo == ModoImporteEvento.LIBRE:
            self.fields["importe_factura"] = MontoMonetarioField(
                label="Importe a facturar (ARS)",
                max_digits=12,
                decimal_places=2,
                min_value=Decimal("0.01"),
            )

        if not centro_fijado:
            self.fields["centro_costo"] = forms.ChoiceField(
                label="Centro de costo",
                choices=_CENTROS_COSTO_PUBLICOS,
            )
        if not producto_fijado:
            self.fields["producto_servicio"] = forms.ChoiceField(
                label="Producto o servicio",
                choices=_PRODUCTOS_PUBLICOS,
            )

        if pago_obligatorio:
            self.fields["modalidad_cobro"].required = True
            self.fields["modalidad_cobro"].label = "Medio de pago"
            self.fields["modalidad_cobro"].choices = _MEDIOS_EFECTIVOS_OPCIONES
            self.fields["fecha_operacion_declarada"].required = True
            self.fields["numero_operacion_declarado"].required = True
            self.fields["importe_operacion_declarado"].required = True
            self.fields["archivo_comprobante"].required = not documento_actual
            del self.fields["retirar_comprobante"]
        else:
            self.fields["presento_comprobante_pago"] = forms.TypedChoiceField(
                label="¿Ya realizaste el pago?",
                choices=[("", "Seleccioná…"), ("True", "Sí"), ("False", "No")],
                coerce=lambda val: val == "True",
                empty_value=None,
            )
            self.fields["modalidad_cobro"].required = False
            self.fields["modalidad_cobro"].label = "Medio de pago"
            self.fields["modalidad_cobro"].choices = _MEDIOS_EFECTIVOS_OPCIONES
            if not documento_actual:
                del self.fields["retirar_comprobante"]

    def clean_nombre_solicitante(self) -> str:
        valor = " ".join((self.cleaned_data.get("nombre_solicitante") or "").split())
        if not valor:
            raise ValidationError("Ingresá tu nombre y apellido.")
        return valor

    def clean_nombre_receptor(self) -> str:
        valor = " ".join((self.cleaned_data.get("nombre_receptor") or "").split())
        if not valor:
            raise ValidationError("Ingresá el nombre o razón social del receptor.")
        return valor

    def clean_cuit_receptor(self) -> str:
        raw = (self.cleaned_data.get("cuit_receptor") or "").strip()
        normalizado = raw.replace("-", "").replace(" ", "")
        validar_cuit(normalizado)
        return normalizado

    def clean_detalle_factura(self) -> str:
        valor = (self.cleaned_data.get("detalle_factura") or "").strip()
        if not valor:
            raise ValidationError("Ingresá el detalle o aclaraciones para la factura.")
        return valor

    def clean_numero_operacion_declarado(self) -> str:
        return (self.cleaned_data.get("numero_operacion_declarado") or "").strip()

    def clean(self):
        data = super().clean()

        mismo = bool(data.get("mismo_correo_factura"))
        correo_factura = (data.get("email_envio_factura") or "").strip()
        if mismo:
            data["email_envio_factura"] = self.solicitud.correo_solicitante
        elif not correo_factura and not self.has_error("email_envio_factura"):
            self.add_error(
                "email_envio_factura",
                "Indicá el correo donde querés recibir la factura o marcá usar "
                "el correo de contacto.",
            )

        pago_obligatorio = bool(
            self.evento is not None and self.evento.comprobante_pago_obligatorio
        )
        if pago_obligatorio:
            presento = True
            data["presento_comprobante_pago"] = True
            data["retirar_comprobante"] = False
        else:
            presento = bool(data.get("presento_comprobante_pago"))
            data["retirar_comprobante"] = bool(data.get("retirar_comprobante"))

        modalidad = (data.get("modalidad_cobro") or "").strip()
        if presento:
            if not modalidad and not self.has_error("modalidad_cobro"):
                self.add_error(
                    "modalidad_cobro",
                    "Seleccioná el medio de pago utilizado.",
                )
            elif (
                modalidad
                and modalidad not in MEDIOS_PAGO_EFECTIVOS
                and not self.has_error("modalidad_cobro")
            ):
                self.add_error(
                    "modalidad_cobro",
                    "Si ya realizaste el pago, elegí un medio de cobro efectivo "
                    "(no Cuenta corriente).",
                )
            for field in (
                "fecha_operacion_declarada",
                "numero_operacion_declarado",
                "importe_operacion_declarado",
            ):
                valor = data.get(field)
                vacio = valor is None or (isinstance(valor, str) and not valor.strip())
                if vacio and not self.has_error(field):
                    self.add_error(field, "Este dato es obligatorio al declarar un pago.")
            if (
                not self.documento_actual
                and not data.get("archivo_comprobante")
                and not self.has_error("archivo_comprobante")
            ):
                self.add_error(
                    "archivo_comprobante",
                    "Adjuntá el comprobante del pago declarado.",
                )
            if data.get("retirar_comprobante"):
                self.add_error(
                    "retirar_comprobante",
                    "No podés retirar el comprobante mientras declarás que ya pagaste.",
                )
        else:
            data["modalidad_cobro"] = ModalidadCobro.CUENTA_CORRIENTE
            data["fecha_operacion_declarada"] = None
            data["numero_operacion_declarado"] = ""
            data["importe_operacion_declarado"] = None
            data["archivo_comprobante"] = None

        return data


class CobroEventoExternoForm(forms.Form):
    """Formulario para informar un cobro posterior sin cuenta desde enlace privado."""

    medio = forms.ChoiceField(
        label="Medio / cuenta de pago",
        choices=_MEDIOS_EFECTIVOS_OPCIONES,
    )
    fecha_operacion = forms.DateField(
        label="Fecha de operación",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    numero_operacion = forms.CharField(
        label="Número de operación o comprobante",
        max_length=100,
    )
    importe = MontoMonetarioField(
        label="Importe abonado (ARS)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )
    archivo = forms.FileField(
        label="Comprobante de pago",
        widget=forms.FileInput(
            attrs={"accept": "application/pdf,.pdf,image/jpeg,.jpg,.jpeg,image/png,.png"}
        ),
    )

    def clean_numero_operacion(self) -> str:
        valor = (self.cleaned_data.get("numero_operacion") or "").strip()
        if not valor:
            raise ValidationError("Ingresá el número de operación o comprobante.")
        return valor


class CorregirCobroEventoExternoForm(forms.Form):
    """Formulario para reemplazar un cobro propio no confirmado desde enlace privado."""

    medio = forms.ChoiceField(
        label="Medio / cuenta de pago",
        choices=_MEDIOS_EFECTIVOS_OPCIONES,
    )
    fecha_operacion = forms.DateField(
        label="Fecha de operación",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    numero_operacion = forms.CharField(
        label="Número de operación o comprobante",
        max_length=100,
    )
    importe = MontoMonetarioField(
        label="Importe abonado (ARS)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )
    archivo = forms.FileField(
        label="Nuevo comprobante de pago",
        required=False,
        widget=forms.FileInput(
            attrs={"accept": "application/pdf,.pdf,image/jpeg,.jpg,.jpeg,image/png,.png"}
        ),
        help_text="Si lo omitís, se conserva una nueva versión del comprobante actual.",
    )
    motivo = forms.CharField(
        label="Motivo de la corrección",
        max_length=2000,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": "Explicá qué dato o comprobante corregiste.",
            }
        ),
    )

    def clean_numero_operacion(self) -> str:
        valor = (self.cleaned_data.get("numero_operacion") or "").strip()
        if not valor:
            raise ValidationError("Ingresá el número de operación o comprobante.")
        return valor

    def clean_motivo(self) -> str:
        valor = (self.cleaned_data.get("motivo") or "").strip()
        if not valor:
            raise ValidationError("Indicá el motivo de la corrección.")
        return valor
