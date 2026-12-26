"""Datos de entrada compartidos por HTTP y servicios; no confían en ModelForm.save."""

from decimal import Decimal

from django import forms

from comunes.campos import MontoMonetarioField
from comunes.filtros import CLAVES_FILTRO_FECHA, FiltroFechaForm
from comunes.widgets import ComboboxSelect
from gestion.formularios import FormularioConfigurableMixin

from .choices import (
    MEDIOS_PAGO_EFECTIVOS,
    CentroCosto,
    CondicionIVA,
    ModalidadCobro,
    ProductoServicio,
)
from .models import ConfiguracionMoraFacturacion, EventoPublicoFacturacion
from .validation import validar_cuit


class ConfiguracionMoraFacturacionForm(forms.ModelForm):
    class Meta:
        model = ConfiguracionMoraFacturacion
        fields = ("bloqueo_activo", "limite_solicitudes")
        labels = {
            "bloqueo_activo": "Bloqueo automático",
            "limite_solicitudes": "Límite de solicitudes con factura y sin cobro",
        }
        widgets = {"bloqueo_activo": forms.CheckboxInput(attrs={"role": "switch"})}


class SolicitudFacturacionForm(FormularioConfigurableMixin, forms.Form):
    presento_comprobante_pago = forms.TypedChoiceField(
        label="¿Presentaste comprobante de pago?",
        choices=[("", "Seleccioná…"), ("True", "Sí"), ("False", "No")],
        coerce=lambda val: val == "True",
        empty_value=None,
        help_text=(
            "Si elegís Sí, completá la fecha, el número de operación y el importe abonado "
            "y adjuntá el comprobante."
        ),
    )
    nombre_solicitante = forms.CharField(label="Nombre del solicitante", max_length=200)
    cuit_receptor = forms.CharField(
        label="CUIT del receptor", validators=[validar_cuit], max_length=11
    )
    nombre_receptor = forms.CharField(label="Nombre o razón social del receptor", max_length=255)
    condicion_iva = forms.ChoiceField(
        label="Condición ante el IVA",
        choices=[("", "Seleccioná…"), *CondicionIVA.choices],
        widget=ComboboxSelect(placeholder="Buscar condición ante el IVA…"),
    )
    email_envio_factura = forms.EmailField(
        label="Correo para enviar la factura",
        max_length=254,
    )
    detalle_factura = forms.CharField(label="Detalle de la factura", widget=forms.Textarea)
    importe_factura = MontoMonetarioField(
        label="Importe solicitado",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )
    producto_servicio = forms.ChoiceField(
        label="Producto o servicio",
        choices=[("", "Seleccioná…"), *ProductoServicio.choices],
        widget=ComboboxSelect(placeholder="Buscar producto o servicio…"),
    )
    centro_costo = forms.ChoiceField(
        label="Centro de costo",
        choices=[("", "Seleccioná…"), *CentroCosto.choices],
        widget=ComboboxSelect(placeholder="Buscar centro de costo…"),
    )
    modalidad_cobro = forms.ChoiceField(
        label="Medio o cuenta",
        choices=[("", "Seleccioná…"), *ModalidadCobro.choices],
        widget=ComboboxSelect(placeholder="Buscar medio o cuenta…"),
    )
    observaciones = forms.CharField(
        label="Observaciones", widget=forms.Textarea, required=False
    )
    fecha_operacion_declarada = forms.DateField(
        label="Fecha de operación declarada",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    numero_operacion_declarado = forms.CharField(
        label="Número de operación declarada",
        max_length=100,
        required=False,
    )
    importe_operacion_declarado = MontoMonetarioField(
        label="Importe abonado",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
    )
    archivo_comprobante = forms.FileField(
        label="Comprobante de pago declarado",
        required=False,
        widget=forms.FileInput(
            attrs={"accept": "application/pdf,.pdf,image/jpeg,.jpg,.jpeg,image/png,.png"}
        ),
    )
    retirar_comprobante = forms.BooleanField(
        label="Retirar el documento de respaldo vigente",
        required=False,
    )

    def __init__(self, *args, documento_actual=False, tramite_config=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.documento_actual = documento_actual
        self.fields["centro_costo"].choices = [
            ("", "Seleccioná…"),
            *(
                (valor, etiqueta)
                for valor, etiqueta in CentroCosto.choices
                if valor != "OPCION_35"
            ),
        ]
        orden = list(self.fields)
        orden.remove("presento_comprobante_pago")
        orden.insert(orden.index("fecha_operacion_declarada"), "presento_comprobante_pago")
        self.order_fields(orden)
        self.configurar("FACTURACION", tramite=tramite_config)
        # Una configuración guardada puede haber copiado las ayudas por defecto anteriores.
        for nombre, texto_anterior in (
            ("email_envio_factura", "Cooperadora enviará la factura a esta dirección."),
            ("archivo_comprobante", "El archivo anterior queda en el historial."),
        ):
            if self.fields[nombre].help_text == texto_anterior:
                self.fields[nombre].help_text = ""
        pago = self.fields["presento_comprobante_pago"]
        pago.help_text = f"{pago.help_text} Cooperadora verificará el pago declarado.".strip()

    def clean(self):
        data = super().clean()
        if data.get("retirar_comprobante") and data.get("archivo_comprobante"):
            self.add_error("retirar_comprobante", "Elegí retirar o reemplazar, no ambas acciones.")
        if data.get("presento_comprobante_pago"):
            modalidad = data.get("modalidad_cobro")
            if (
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
            conserva = self.documento_actual and not data.get("retirar_comprobante")
            if not data.get("archivo_comprobante") and not conserva and not self.has_error(
                "archivo_comprobante"
            ):
                self.add_error("archivo_comprobante", "Adjuntá el comprobante del pago declarado.")
        return data


class FiltroFacturacionForm(FiltroFechaForm):
    estado = forms.ChoiceField(
        label="Estado",
        required=False,
        choices=[
            ("", "Todos los estados"),
            ("PRESENTADA", "Presentada"),
            ("OBSERVADA", "Observada"),
            ("FACTURADA_PENDIENTE_COBRO", "Facturada pendiente de cobro"),
            ("COBRADA_EN_REVISION", "Cobrada en revisión"),
            ("CERRADA", "Cerrada"),
            ("ANULADA", "Anulada"),
        ],
    )
    q = forms.CharField(
        label="Buscar por #, solicitante, receptor o CUIT",
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={
                "type": "search",
                "placeholder": "Buscar por #, solicitante, receptor o CUIT",
            }
        ),
    )
    tipo_fecha = forms.ChoiceField(
        label="Filtrar fecha por",
        required=False,
        initial="presentacion",
        choices=[
            ("presentacion", "Fecha de presentación"),
            ("emision", "Fecha de emisión"),
            ("cobro", "Fecha de cobro"),
            ("cierre", "Fecha de cierre"),
        ],
        error_messages={"invalid_choice": "Seleccioná un tipo de fecha válido."},
    )

    def __init__(self, *args, incluir_eventos=False, **kwargs):
        super().__init__(*args, **kwargs)
        if incluir_eventos:
            self.fields["origen"] = forms.ChoiceField(
                label="Origen",
                required=False,
                choices=[
                    ("", "Todos los orígenes"),
                    ("habitual", "Habituales"),
                    ("evento", "De evento"),
                ],
            )
            self.fields["evento"] = forms.ModelChoiceField(
                label="Evento",
                required=False,
                queryset=EventoPublicoFacturacion.objects.order_by("nombre", "pk"),
                empty_label="Todos los eventos",
            )
            self.order_fields(
                ["q", "estado", "origen", "evento", *CLAVES_FILTRO_FECHA, "tipo_fecha"]
            )
        else:
            self.order_fields(["q", "estado", *CLAVES_FILTRO_FECHA, "tipo_fecha"])

    def clean_tipo_fecha(self):
        return self.cleaned_data.get("tipo_fecha") or "presentacion"
