"""Formularios de reportes e importaciones históricas."""

from decimal import Decimal

from django import forms

from gastos.catalogos_oficiales import palabras_clave_centro_costo
from gastos.forms import ComboboxSelect
from gastos.models import CentroCosto
from gastos.models_historicos import IPC_MAXIMO

FUENTE_IPC = "INDEC Nivel General"


class ArchivoHistoricoForm(forms.Form):
    archivo = forms.FileField(
        label="Archivo de gastos",
        widget=forms.FileInput(attrs={"accept": ".csv,.xlsx"}),
    )


class ArchivoIPCForm(forms.Form):
    archivo = forms.FileField(
        label="Archivo de IPC", widget=forms.FileInput(attrs={"accept": ".csv"})
    )
    fuente = forms.CharField(label="Fuente", max_length=120, initial=FUENTE_IPC)


class MesIPCForm(forms.Form):
    anio = forms.IntegerField(label="Año", min_value=1, max_value=9999)
    mes = forms.TypedChoiceField(
        label="Mes", choices=[(n, str(n)) for n in range(1, 13)], coerce=int
    )
    indice_nivel = forms.DecimalField(
        label="Nivel del índice",
        max_digits=14,
        decimal_places=4,
        localize=True,
        min_value=Decimal("0.0001"),
        max_value=IPC_MAXIMO,
    )
    variacion_mensual_pct = forms.DecimalField(
        label="Variación mensual (%) (Opcional)",
        max_digits=8,
        decimal_places=4,
        localize=True,
        required=False,
    )
    fuente = forms.CharField(label="Fuente", max_length=120, initial=FUENTE_IPC)


def _palabras_clave(centro):
    return palabras_clave_centro_costo(centro.codigo)


class FiltrosHistoricosForm(forms.Form):
    fuente = forms.ChoiceField(
        label="Fuente de datos",
        initial="combinada",
        required=False,
        choices=[
            ("combinada", "Serie combinada"),
            ("historico", "Solo histórico"),
            ("sistema", "Solo sistema"),
        ],
    )
    moneda = forms.ChoiceField(
        label="Moneda",
        initial="nominal",
        required=False,
        choices=[("nominal", "Pesos nominales"), ("constante", "Pesos constantes (IPC)")],
    )
    centro = forms.ModelChoiceField(
        label="Centro de costo",
        empty_label="Todos (global)",
        required=False,
        queryset=CentroCosto.objects.order_by("nombre"),
        widget=ComboboxSelect(
            placeholder="Buscar centro de costo…",
            keywords_resolver=_palabras_clave,
        ),
    )
    anio_desde = forms.IntegerField(
        label="Desde (año)", min_value=1, max_value=9999, required=False
    )
    anio_hasta = forms.IntegerField(
        label="Hasta (año)", min_value=1, max_value=9999, required=False
    )
    excluir = forms.TypedMultipleChoiceField(
        label="Excluir años",
        required=False,
        coerce=int,
        widget=forms.CheckboxSelectMultiple,
    )

    def __init__(self, *args, anios, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["excluir"].choices = [(anio, str(anio)) for anio in anios]

    def clean(self):
        datos = super().clean()
        desde, hasta = datos.get("anio_desde"), datos.get("anio_hasta")
        if desde and hasta and desde > hasta:
            self.add_error("anio_hasta", "El año final tiene que ser igual o posterior al inicial.")
        return datos
