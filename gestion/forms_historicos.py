"""Formularios de reportes e importaciones históricas."""

from datetime import date
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.utils.dates import MONTHS

from comunes.widgets import ComboboxSelect
from gastos.catalogos_oficiales import palabras_clave_centro_costo
from gastos.models import CentroCosto
from gastos.models_historicos import IPC_MAXIMO
from gastos.serie_ipc import (
    VARIACION_MAXIMA,
    VARIACION_MINIMA,
    buscar_nivel_anterior,
    calcular_variacion_mensual,
    encadenar_indice,
    periodo_anterior,
)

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
    fuente = forms.CharField(
        label="Fuente de un CSV propio (Opcional)", max_length=120, required=False
    )


class MesIPCForm(forms.Form):
    anio = forms.IntegerField(label="Año", min_value=1, max_value=9999)
    mes = forms.TypedChoiceField(
        label="Mes",
        choices=[("", "Elegí mes"), *((k, str(v).capitalize()) for k, v in MONTHS.items())],
        coerce=int,
    )
    variacion_mensual_pct = forms.DecimalField(
        label="Inflación mensual (%)",
        max_digits=8,
        decimal_places=4,
        localize=True,
        min_value=VARIACION_MINIMA,
        max_value=VARIACION_MAXIMA,
        required=False,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "placeholder": "Ej.: 2,2"}),
    )
    indice_nivel = forms.DecimalField(
        label="Nivel del índice (Opcional si cargás %)",
        max_digits=14,
        decimal_places=4,
        localize=True,
        min_value=Decimal("0.0001"),
        max_value=IPC_MAXIMO,
        required=False,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "placeholder": "Ej.: 12785,9321"}),
    )
    fuente = forms.CharField(
        label="Fuente (Opcional)",
        max_length=120,
        initial=FUENTE_IPC,
        required=False,
    )

    def __init__(self, *args, indice=None, periodo_inicial=None, **kwargs):
        self._editando = indice is not None
        if indice is not None:
            kwargs["initial"] = {clave: getattr(indice, clave) for clave in self.base_fields}
        elif periodo_inicial is not None:
            inicial = dict(kwargs.get("initial") or {})
            inicial.setdefault("anio", periodo_inicial[0])
            inicial.setdefault("mes", periodo_inicial[1])
            inicial.setdefault("fuente", FUENTE_IPC)
            kwargs["initial"] = inicial
        super().__init__(*args, **kwargs)
        if indice is not None:
            self.fields["anio"].disabled = True
            self.fields["mes"].disabled = True

    def clean(self):
        datos = super().clean()
        anio = datos.get("anio")
        mes = datos.get("mes")
        nivel = datos.get("indice_nivel")
        variacion = datos.get("variacion_mensual_pct")
        datos["fuente"] = (datos.get("fuente") or "").strip() or FUENTE_IPC
        if not anio or not mes:
            return datos
        if nivel is None and variacion is None:
            if not self.errors.get("indice_nivel") and not self.errors.get("variacion_mensual_pct"):
                self.add_error(
                    "variacion_mensual_pct",
                    "Ingresá la inflación mensual (%) o el nivel del índice.",
                )
            return datos
        cambio_var = "variacion_mensual_pct" in self.changed_data
        cambio_nivel = "indice_nivel" in self.changed_data
        reencadenar = (nivel is None and variacion is not None) or (
            self._editando and variacion is not None and cambio_var and not cambio_nivel
        )
        recalcular_var = (nivel is not None and variacion is None) or (
            self._editando and nivel is not None and cambio_nivel and not cambio_var
        )
        if reencadenar:
            anterior = buscar_nivel_anterior(anio, mes)
            if anterior is None:
                ant_anio, ant_mes = periodo_anterior(anio, mes)
                self.add_error(
                    "indice_nivel",
                    f"No existe el mes anterior ({ant_mes:02d}/{ant_anio}) para encadenar "
                    "el porcentaje. Ingresá el nivel del índice o cargá primero el mes anterior.",
                )
                return datos
            try:
                datos["indice_nivel"] = encadenar_indice(anterior.indice_nivel, variacion)
            except ValidationError as exc:
                self.add_error("variacion_mensual_pct", exc.messages[0])
        elif recalcular_var:
            anterior = buscar_nivel_anterior(anio, mes)
            if anterior is not None:
                datos["variacion_mensual_pct"] = calcular_variacion_mensual(
                    nivel, anterior.indice_nivel
                )
        return datos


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
        initial="constante",
        required=False,
        choices=[("constante", "Pesos constantes (IPC)"), ("nominal", "Pesos nominales")],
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
    fecha_desde = forms.DateField(
        label="Desde (fecha)",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    fecha_hasta = forms.DateField(
        label="Hasta (fecha)",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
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
        for campo_fecha in ("fecha_desde", "fecha_hasta"):
            if datos.get(campo_fecha) == date.max and campo_fecha not in self.errors:
                self.add_error(campo_fecha, "Seleccioná una fecha anterior al 31/12/9999.")
        f_desde, f_hasta = datos.get("fecha_desde"), datos.get("fecha_hasta")
        if (
            f_desde
            and f_hasta
            and "fecha_desde" not in self.errors
            and "fecha_hasta" not in self.errors
            and f_desde > f_hasta
        ):
            self.add_error(
                "fecha_hasta",
                "La fecha final tiene que ser igual o posterior a la fecha inicial.",
            )
        return datos
