"""Formularios del enlace público temporal para Eventos / Congresos (#290)."""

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
from .models_eventos import EventoPublicoFacturacion, ModoImporteEvento
from .validation import validar_cuit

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


class _CategoriaEventoSelect(forms.Select):
    """Select que expone los centavos de cada categoría para precarga progresiva con JS."""

    def __init__(self, *args, **kwargs):
        self.importes_por_valor: dict[str, Decimal] = {}
        super().__init__(*args, **kwargs)

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs
        )
        importe = self.importes_por_valor.get(str(value))
        if importe is not None:
            centavos = int((importe * 100).quantize(Decimal("1")))
            option["attrs"]["data-importe-centavos"] = str(centavos)
        return option


class CategoriaEventoChoiceField(forms.ModelChoiceField):
    """Selector de categorías activas con importe visible en formato ARS."""

    def label_from_instance(self, obj) -> str:
        return f"{obj.nombre} — {ars(obj.importe)}"


class CodigoAccesoEventoForm(forms.Form):
    """Paso previo cuando el evento exige código de acceso."""

    codigo_acceso = forms.CharField(
        label="Código de acceso del evento",
        max_length=120,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={
                "autocomplete": "off",
                "placeholder": "Ingresá el código recibido de la organización",
            },
        ),
    )
    sitio_web = forms.CharField(
        label="Sitio web",
        required=False,
        widget=forms.TextInput(attrs={"tabindex": "-1", "autocomplete": "off"}),
    )

    def clean_codigo_acceso(self) -> str:
        valor = (self.cleaned_data.get("codigo_acceso") or "").strip()
        if not valor:
            raise ValidationError("Ingresá el código de acceso para continuar.")
        return valor


class SolicitudEventoPublicoForm(forms.Form):
    """Formulario público sin cuenta, parametrizado por EventoPublicoFacturacion."""

    correo_solicitante = forms.EmailField(
        label="Correo de contacto",
        max_length=254,
        widget=forms.EmailInput(
            attrs={"autocomplete": "email", "placeholder": "nombre@ejemplo.edu.ar"}
        ),
        help_text="Lo usará Cooperadora si necesita contactarte por esta solicitud.",
    )
    mismo_correo_factura = forms.BooleanField(
        label="Usar el mismo correo para recibir la factura",
        required=False,
        initial=True,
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
        help_text="Ingresá los 11 dígitos del CUIT o CUIL a facturar.",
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
    sitio_web = forms.CharField(
        label="Sitio web",
        required=False,
        widget=forms.TextInput(attrs={"tabindex": "-1", "autocomplete": "off"}),
    )

    def __init__(self, *args, evento: EventoPublicoFacturacion, **kwargs):
        self.evento = evento
        super().__init__(*args, **kwargs)

        if evento.prefijo_detalle.strip():
            self.fields["detalle_factura"].help_text = (
                f"Se agregará automáticamente el prefijo «{evento.prefijo_detalle.strip()}»."
            )

        # Modo de importe: sólo en LIBRE o CATEGORIAS se admite campo en POST.
        if evento.modo_importe == ModoImporteEvento.CATEGORIAS:
            categorias = list(evento.categorias_importe.filter(activa=True).order_by("orden", "pk"))
            widget_cat = _CategoriaEventoSelect()
            widget_cat.importes_por_valor = {str(cat.pk): cat.importe for cat in categorias}
            self.fields["categoria_importe"] = CategoriaEventoChoiceField(
                label="Categoría de inscripción",
                queryset=evento.categorias_importe.filter(activa=True).order_by("orden", "pk"),
                empty_label="Seleccioná una categoría…",
                widget=widget_cat,
                error_messages={
                    "required": "Seleccioná una categoría activa del evento.",
                    "invalid_choice": (
                        "La categoría seleccionada no está disponible para este evento."
                    ),
                },
            )
        elif evento.modo_importe == ModoImporteEvento.LIBRE:
            self.fields["importe_factura"] = MontoMonetarioField(
                label="Importe a facturar (ARS)",
                max_digits=12,
                decimal_places=2,
                min_value=Decimal("0.01"),
                help_text="Ingresá el importe en pesos argentinos (ej.: 25.000,00).",
            )

        # Centro de costo y producto/servicio: sólo editables si el evento no los fijó.
        if not evento.centro_costo_defecto:
            self.fields["centro_costo"] = forms.ChoiceField(
                label="Centro de costo",
                choices=_CENTROS_COSTO_PUBLICOS,
                initial=CentroCosto.EVENTO,
            )
        if not evento.producto_servicio_defecto:
            self.fields["producto_servicio"] = forms.ChoiceField(
                label="Producto o servicio",
                choices=_PRODUCTOS_PUBLICOS,
                initial=ProductoServicio.EVENTOS,
            )

        # Comprobante de pago: obligatorio vs opcional (#284).
        if evento.comprobante_pago_obligatorio:
            self.fields["modalidad_cobro"].required = True
            self.fields["modalidad_cobro"].label = "Medio de pago"
            self.fields["modalidad_cobro"].choices = _MEDIOS_EFECTIVOS_OPCIONES
            self.fields["fecha_operacion_declarada"].required = True
            self.fields["numero_operacion_declarado"].required = True
            self.fields["importe_operacion_declarado"].required = True
            self.fields["archivo_comprobante"].required = True
            if (
                not self.is_bound
                and evento.modo_importe == ModoImporteEvento.FIJO
                and evento.importe_fijo is not None
                and "importe_operacion_declarado" not in self.initial
            ):
                self.initial["importe_operacion_declarado"] = evento.importe_fijo
        else:
            self.fields["presento_comprobante_pago"] = forms.TypedChoiceField(
                label="¿Ya realizaste el pago?",
                choices=[("", "Seleccioná…"), ("True", "Sí"), ("False", "No")],
                coerce=lambda val: val == "True",
                empty_value=None,
                help_text=(
                    "Si elegís Sí, indicá un medio de pago efectivo, completá fecha, "
                    "número de operación e importe abonado y adjuntá el comprobante. "
                    "Cooperadora verificará el pago declarado."
                ),
            )
            self.fields["modalidad_cobro"].required = False
            self.fields["modalidad_cobro"].label = "Medio de pago"
            self.fields["modalidad_cobro"].choices = _MEDIOS_EFECTIVOS_OPCIONES

        orden = [
            "correo_solicitante",
            "mismo_correo_factura",
            "email_envio_factura",
            "nombre_solicitante",
            "cuit_receptor",
            "nombre_receptor",
            "condicion_iva",
        ]
        if "categoria_importe" in self.fields:
            orden.append("categoria_importe")
        if "importe_factura" in self.fields:
            orden.append("importe_factura")
        orden.append("detalle_factura")
        if "producto_servicio" in self.fields:
            orden.append("producto_servicio")
        if "centro_costo" in self.fields:
            orden.append("centro_costo")
        orden.append("observaciones")
        if "presento_comprobante_pago" in self.fields:
            orden.append("presento_comprobante_pago")
        orden.extend(
            [
                "modalidad_cobro",
                "fecha_operacion_declarada",
                "numero_operacion_declarado",
                "importe_operacion_declarado",
                "archivo_comprobante",
                "sitio_web",
            ]
        )
        self.order_fields(orden)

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

        # Correo de envío de factura: mismo que contacto o uno diferente.
        mismo = bool(data.get("mismo_correo_factura"))
        correo_contacto = (data.get("correo_solicitante") or "").strip()
        correo_factura = (data.get("email_envio_factura") or "").strip()
        if mismo:
            if correo_contacto:
                data["email_envio_factura"] = correo_contacto
        elif not correo_factura and not self.has_error("email_envio_factura"):
            self.add_error(
                "email_envio_factura",
                "Indicá el correo donde querés recibir la factura o marcá usar el mismo correo.",
            )

        # Reglas de comprobante de pago.
        if self.evento.comprobante_pago_obligatorio:
            presento = True
            data["presento_comprobante_pago"] = True
        else:
            presento = bool(data.get("presento_comprobante_pago"))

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
            if not data.get("archivo_comprobante") and not self.has_error("archivo_comprobante"):
                self.add_error(
                    "archivo_comprobante",
                    "Adjuntá el comprobante del pago declarado.",
                )
        else:
            data["modalidad_cobro"] = ModalidadCobro.CUENTA_CORRIENTE
            data["fecha_operacion_declarada"] = None
            data["numero_operacion_declarado"] = ""
            data["importe_operacion_declarado"] = None
            data["archivo_comprobante"] = None

        return data
