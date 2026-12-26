"""Períodos unificados y helpers de fechas compartidos por listados y reportes."""

from datetime import date, datetime, time, timedelta

from django import forms
from django.utils import timezone

PERIODO_CHOICES: tuple[tuple[str, str], ...] = (
    ("", "Todas las fechas"),
    ("dia", "Día exacto"),
    ("mes", "Mes"),
    ("trimestre", "Trimestre"),
    ("cuatrimestre", "Cuatrimestre"),
    ("semestre", "Semestre"),
    ("anio", "Año"),
    ("rango", "Rango de fechas"),
)

TRIMESTRE_CHOICES: tuple[tuple[str, str], ...] = (
    ("", "Trimestre…"),
    ("1", "1° Trimestre (Ene–Mar)"),
    ("2", "2° Trimestre (Abr–Jun)"),
    ("3", "3° Trimestre (Jul–Sep)"),
    ("4", "4° Trimestre (Oct–Dic)"),
)

CUATRIMESTRE_CHOICES: tuple[tuple[str, str], ...] = (
    ("", "Cuatrimestre…"),
    ("1", "1° Cuatrimestre (Ene–Abr)"),
    ("2", "2° Cuatrimestre (May–Ago)"),
    ("3", "3° Cuatrimestre (Sep–Dic)"),
)

SEMESTRE_CHOICES: tuple[tuple[str, str], ...] = (
    ("", "Semestre…"),
    ("1", "1° Semestre (Ene–Jun)"),
    ("2", "2° Semestre (Jul–Dic)"),
)

CAMPOS_PERIODO: dict[str, tuple[str, ...]] = {
    "dia": ("dia",),
    "mes": ("mes", "anio"),
    "trimestre": ("trimestre", "anio"),
    "cuatrimestre": ("cuatrimestre", "anio"),
    "semestre": ("semestre", "anio"),
    "anio": ("anio",),
    "rango": ("fecha_desde", "fecha_hasta"),
}

SUBCAMPOS_PERIODO: tuple[str, ...] = (
    "dia",
    "mes",
    "trimestre",
    "cuatrimestre",
    "semestre",
    "anio",
    "fecha_desde",
    "fecha_hasta",
)

CLAVES_FILTRO_FECHA: tuple[str, ...] = ("periodo", *SUBCAMPOS_PERIODO)


def rango_datetime_aware(inicio: date, fin: date) -> tuple[datetime, datetime]:
    """Convierte [inicio, fin) de fechas locales en datetimes aware sargables."""
    zona = timezone.get_current_timezone()
    return (
        timezone.make_aware(datetime.combine(inicio, time.min), zona),
        timezone.make_aware(datetime.combine(fin, time.min), zona),
    )


def limpiar_subcampos_periodo(parametros) -> None:
    """Quita in-place los subcampos de fecha que no corresponden al `periodo` activo."""
    periodo = parametros.get("periodo", "")
    activos = set(CAMPOS_PERIODO.get(periodo, ()))
    for campo in SUBCAMPOS_PERIODO:
        if campo not in activos:
            parametros.pop(campo, None)


def rango_fechas_periodo(
    periodo: str | None,
    *,
    dia: date | None = None,
    mes: int | None = None,
    trimestre: int | None = None,
    cuatrimestre: int | None = None,
    semestre: int | None = None,
    anio: int | None = None,
    fecha_desde: date | None = None,
    fecha_hasta: date | None = None,
) -> tuple[date, date] | None:
    """Calcula el rango [inicio, fin) (inicio inclusivo, fin exclusivo) para un período."""
    if not periodo:
        return None
    if periodo == "dia":
        if dia is None or dia >= date.max:
            return None
        return dia, dia + timedelta(days=1)
    if periodo == "mes":
        if anio is None or mes is None or not (1 <= mes <= 12):
            return None
        inicio = date(anio, mes, 1)
        fin = date(anio + (mes == 12), 1 if mes == 12 else mes + 1, 1)
        return inicio, fin
    if periodo == "trimestre":
        if anio is None or trimestre is None or not (1 <= trimestre <= 4):
            return None
        mes_ini = (trimestre - 1) * 3 + 1
        mes_fin = mes_ini + 3
        inicio = date(anio, mes_ini, 1)
        fin = date(anio + 1, 1, 1) if mes_fin == 13 else date(anio, mes_fin, 1)
        return inicio, fin
    if periodo == "cuatrimestre":
        if anio is None or cuatrimestre is None or not (1 <= cuatrimestre <= 3):
            return None
        mes_ini = (cuatrimestre - 1) * 4 + 1
        mes_fin = mes_ini + 4
        inicio = date(anio, mes_ini, 1)
        fin = date(anio + 1, 1, 1) if mes_fin == 13 else date(anio, mes_fin, 1)
        return inicio, fin
    if periodo == "semestre":
        if anio is None or semestre is None or not (1 <= semestre <= 2):
            return None
        mes_ini = (semestre - 1) * 6 + 1
        mes_fin = mes_ini + 6
        inicio = date(anio, mes_ini, 1)
        fin = date(anio + 1, 1, 1) if mes_fin == 13 else date(anio, mes_fin, 1)
        return inicio, fin
    if periodo == "anio":
        if anio is None:
            return None
        return date(anio, 1, 1), date(anio + 1, 1, 1)
    if periodo == "rango":
        if (
            fecha_desde is None
            or fecha_hasta is None
            or fecha_desde >= date.max
            or fecha_hasta >= date.max
            or fecha_desde > fecha_hasta
        ):
            return None
        return fecha_desde, fecha_hasta + timedelta(days=1)
    return None


class FiltroFechaForm(forms.Form):
    claves_filtro_fecha = CLAVES_FILTRO_FECHA

    periodo = forms.ChoiceField(
        label="Período",
        required=False,
        choices=PERIODO_CHOICES,
    )
    dia = forms.DateField(
        label="Día",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    mes = forms.IntegerField(label="Mes (1–12)", min_value=1, max_value=12, required=False)
    trimestre = forms.TypedChoiceField(
        label="Trimestre",
        required=False,
        coerce=int,
        empty_value=None,
        choices=TRIMESTRE_CHOICES,
    )
    cuatrimestre = forms.TypedChoiceField(
        label="Cuatrimestre",
        required=False,
        coerce=int,
        empty_value=None,
        choices=CUATRIMESTRE_CHOICES,
    )
    semestre = forms.TypedChoiceField(
        label="Semestre",
        required=False,
        coerce=int,
        empty_value=None,
        choices=SEMESTRE_CHOICES,
    )
    anio = forms.IntegerField(label="Año", min_value=1900, max_value=9998, required=False)
    fecha_desde = forms.DateField(
        label="Desde",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    fecha_hasta = forms.DateField(
        label="Hasta",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.order_fields(["estado", "q", *CLAVES_FILTRO_FECHA])
        if self.is_bound:
            self.data = self.data.copy()
            activos = set(CAMPOS_PERIODO.get(self.data.get("periodo"), ()))
            for campo in set(SUBCAMPOS_PERIODO) - activos:
                self.data.pop(campo, None)

    @property
    def tipo_fecha_activo(self) -> bool:
        if "tipo_fecha" not in self.fields:
            return False
        valor = (
            self.cleaned_data.get("tipo_fecha")
            if getattr(self, "cleaned_data", None) is not None
            else (self.data.get("tipo_fecha") if self.is_bound else "")
        )
        return bool(valor and valor != "presentacion")

    def clean(self):
        datos = super().clean()
        periodo = datos.get("periodo")
        for campo in CAMPOS_PERIODO.get(periodo, ()):
            if not datos.get(campo) and campo not in self.errors:
                self.add_error(campo, "Completá este dato para el período seleccionado.")
        for campo_fecha in ("dia", "fecha_desde", "fecha_hasta"):
            if datos.get(campo_fecha) == date.max and campo_fecha not in self.errors:
                self.add_error(campo_fecha, "Seleccioná una fecha anterior al 31/12/9999.")
        if (
            periodo == "rango"
            and datos.get("fecha_desde")
            and datos.get("fecha_hasta")
            and "fecha_desde" not in self.errors
            and "fecha_hasta" not in self.errors
            and datos["fecha_desde"] > datos["fecha_hasta"]
        ):
            self.add_error(
                "fecha_hasta",
                "La fecha final tiene que ser igual o posterior a la fecha inicial.",
            )
        return datos

    def rango_fechas(self) -> tuple[date, date] | None:
        """Devuelve (inicio_inclusivo, fin_exclusivo) o None si no hay filtro válido activo."""
        datos = getattr(self, "cleaned_data", None)
        if not datos or self.errors:
            return None
        return rango_fechas_periodo(
            datos.get("periodo"),
            dia=datos.get("dia"),
            mes=datos.get("mes"),
            trimestre=datos.get("trimestre"),
            cuatrimestre=datos.get("cuatrimestre"),
            semestre=datos.get("semestre"),
            anio=datos.get("anio"),
            fecha_desde=datos.get("fecha_desde"),
            fecha_hasta=datos.get("fecha_hasta"),
        )

    def filtrar_fecha(self, consulta, campo, *, es_date=False):
        rango = self.rango_fechas()
        if rango is None:
            return consulta
        inicio, fin = rango
        if es_date:
            return consulta.filter(**{f"{campo}__gte": inicio, f"{campo}__lt": fin})
        inicio_dt, fin_dt = rango_datetime_aware(inicio, fin)
        return consulta.filter(
            **{
                f"{campo}__gte": inicio_dt,
                f"{campo}__lt": fin_dt,
            }
        )
