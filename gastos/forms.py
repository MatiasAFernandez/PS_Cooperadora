"""Formularios para el módulo de gastos."""

import re
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q
from django.db.models.functions import Lower

from comunes.filtros import CLAVES_FILTRO_FECHA, FiltroFechaForm
from comunes.widgets import ComboboxSelect
from documentos.models import Documento
from gastos.catalogos_oficiales import palabras_clave_centro_costo
from gastos.datos_transferencia import (
    CAMPOS_BANCARIOS_TRANSFERENCIA,
    CAMPOS_DATOS_TRANSFERENCIA,
    ETIQUETAS_DATOS_TRANSFERENCIA,
    LONGITUDES_DATOS_TRANSFERENCIA,
    MENSAJE_CBU_ALIAS_FRECUENTE,
    MENSAJE_CORREO_COMPROBANTE_INVALIDO,
    MENSAJE_PROVEEDOR_FRECUENTE_SOLO_COMPRA_DIRECTA,
    DatosTransferenciaInvalidInputError,
    es_cbu_alias_frecuente,
    validar_datos_transferencia,
)
from gastos.forms_catalogos import (
    CentroCostoEdicionForm,
    CentroCostoForm,
    LimiteMoraGastosForm,
    ParametrosATPForm,
    PlazosRendicionGastosForm,
)
from gastos.forms_pagos import (
    ConstanciaATPForm,
    MontoMonetarioField,
    PagoExternoForm,
    RectificacionPagoForm,
    _parse_decimal_finito,
    normalizar_importe_monetario,
)
from gastos.models import (
    CentroCosto,
    EstadoSolicitud,
    ProveedorFrecuente,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.proveedores_frecuentes import datos_transferencia_desde_proveedor
from gestion.formularios import FormularioConfigurableMixin

__all__ = [
    "CentroCostoEdicionForm",
    "CentroCostoForm",
    "CerrarSolicitudGastoForm",
    "ConstanciaATPForm",
    "CorregirSolicitudGastoForm",
    "DatosTransferenciaForm",
    "DecisionGastoForm",
    "DocumentoGastoForm",
    "FiltroEstadoGastoForm",
    "LimiteMoraGastosForm",
    "MontoMonetarioField",
    "OptionalCentroCostoChoiceField",
    "OptionalProveedorFrecuenteChoiceField",
    "PagoExternoForm",
    "ParametrosATPForm",
    "PlazosRendicionGastosForm",
    "RectificacionPagoForm",
    "RespaldoSolicitudForm",
    "ReversionDecisionGastoForm",
    "SolicitudGastoForm",
    "TIPOS_RESPALDO_ALTA_COMPRA_DIRECTA",
    "TIPOS_RESPALDO_ALTA_VALIDOS",
    "_parse_decimal_finito",
    "normalizar_importe_monetario",
    "parse_pk_positivo_ascii",
]

TIPOS_RESPALDO_ALTA_COMPRA_DIRECTA: tuple[tuple[str, str], ...] = (
    (Documento.Tipo.PRESUPUESTO_PROFORMA, "Presupuesto o proforma"),
    (Documento.Tipo.FACTURA_PROVEEDOR, "Factura del proveedor"),
)
TIPOS_RESPALDO_ALTA_VALIDOS: frozenset[str] = frozenset(
    codigo for codigo, _ in TIPOS_RESPALDO_ALTA_COMPRA_DIRECTA
)


class FiltroEstadoGastoForm(FiltroFechaForm):
    """Filtros de sólo lectura sobre las solicitudes visibles de la demo."""

    estado = forms.ChoiceField(
        label="Estado",
        required=False,
        choices=[
            ("", "Todos los estados"),
            *EstadoSolicitud.choices,
            ("pagada", "Pagada"),
        ],
        widget=forms.Select(attrs={"class": "form-control"}),
        error_messages={"invalid_choice": "Seleccioná un estado válido."},
    )
    q = forms.CharField(
        label="Buscar por concepto, número de solicitud, nombre o correo del solicitante",
        required=False,
        max_length=255,
        widget=forms.TextInput(
            attrs={
                "type": "search",
                "class": "form-control",
                "placeholder": "Concepto, #, nombre o correo",
            }
        ),
    )
    pendiente = forms.ChoiceField(
        label="Tipo de pendiente",
        required=False,
        choices=(),
        widget=forms.Select(attrs={"class": "form-control"}),
        error_messages={"invalid_choice": "Seleccioná un pendiente válido."},
    )
    tipo_fecha = forms.ChoiceField(
        label="Filtrar fecha por",
        required=False,
        initial="presentacion",
        choices=[
            ("presentacion", "Fecha de presentación"),
            ("pago", "Fecha de pago"),
            ("cierre", "Fecha de cierre"),
        ],
        widget=forms.Select(attrs={"class": "form-control"}),
        error_messages={"invalid_choice": "Seleccioná un tipo de fecha válido."},
    )

    def __init__(
        self,
        *args: Any,
        pendientes: Iterable[tuple[str, str]] = (),
        incluir_proveedor: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        if incluir_proveedor:
            self.fields["q"].label = (
                "Buscar por concepto, número de solicitud, solicitante, proveedor o CUIT"
            )
            self.fields["q"].widget.attrs["placeholder"] = (
                "Concepto, #, solicitante, proveedor o CUIT"
            )
        opciones = list(pendientes)
        if opciones:
            self.fields["pendiente"].choices = [
                ("", "Todos los trámites"),
                ("cualquiera", "Cualquier pendiente"),
                *opciones,
            ]
        else:
            # Sin pendientes propios del actor no se ofrece un selector vacío;
            # el campo oculto sigue validando los valores recibidos por GET.
            self.fields["pendiente"].choices = [("", "")]
            self.fields["pendiente"].widget = forms.HiddenInput()
            self.fields["pendiente"].label = ""
        self.order_fields(["q", "estado", "pendiente", *CLAVES_FILTRO_FECHA, "tipo_fecha"])

    def clean_tipo_fecha(self) -> str:
        return self.cleaned_data.get("tipo_fecha") or "presentacion"


_MAX_BIGINT_PK = 9_223_372_036_854_775_807
_RE_DIGITOS_ASCII = re.compile(r"\d+", re.ASCII)


def parse_pk_positivo_ascii(valor: Any) -> int | None:
    """Devuelve un PK entero positivo en rango bigint si la entrada es dígitos ASCII puros.

    Evita invocar ``int()`` sobre cadenas largas (>19 dígitos significativos) que
    dispararían ``ValueError`` por el límite de 4300 dígitos en Python 3.11+, y
    rechaza signos (``+``/``-``), cero y dígitos Unicode no ASCII.
    """
    if isinstance(valor, bool):
        return None
    if isinstance(valor, int):
        return valor if 0 < valor <= _MAX_BIGINT_PK else None
    if not isinstance(valor, str):
        return None
    limpio = valor.strip()
    if not limpio or not _RE_DIGITOS_ASCII.fullmatch(limpio):
        return None
    significativos = limpio.lstrip("0")
    if not significativos or len(significativos) > 19:
        return None
    try:
        numero = int(significativos)
    except ValueError:
        return None
    return numero if 0 < numero <= _MAX_BIGINT_PK else None


def _keywords_centro_costo(centro: CentroCosto) -> str:
    return palabras_clave_centro_costo(centro.codigo)


def _keywords_proveedor_frecuente(proveedor: ProveedorFrecuente) -> str:
    """Expone únicamente nombre e identificación del proveedor (SPEC-013)."""
    identificacion = (proveedor.identificacion or "").strip()
    digitos = re.sub(r"\D+", "", identificacion)
    partes = (
        (proveedor.nombre or "").strip(),
        identificacion,
        digitos if digitos and digitos != identificacion else "",
    )
    return " ".join(parte for parte in partes if parte)


class OptionalCentroCostoChoiceField(forms.ModelChoiceField):
    """Campo de centro de costo activo que rechaza PKs inválidos o inactivos."""

    default_error_messages = {
        **forms.ModelChoiceField.default_error_messages,
        "required": "Seleccioná un centro de costo activo.",
        "invalid_choice": "Seleccioná un centro de costo activo válido.",
    }

    def to_python(self, value: Any) -> Any:
        if value in self.empty_values:
            return None
        if isinstance(value, self.queryset.model):
            return super().to_python(value)
        pk_valido = parse_pk_positivo_ascii(value)
        if pk_valido is None:
            raise ValidationError(
                self.error_messages["invalid_choice"], code="invalid_choice"
            )
        return super().to_python(pk_valido)


class OptionalProveedorFrecuenteChoiceField(forms.ModelChoiceField):
    """Campo de proveedor frecuente activo opcional que rechaza PKs inválidos o inactivos."""

    default_error_messages = {
        **forms.ModelChoiceField.default_error_messages,
        "invalid_choice": "Seleccioná un proveedor frecuente activo válido.",
    }

    def to_python(self, value: Any) -> Any:
        if value in self.empty_values:
            return None
        if isinstance(value, self.queryset.model):
            return super().to_python(value)
        pk_valido = parse_pk_positivo_ascii(value)
        if pk_valido is None:
            raise ValidationError(
                self.error_messages["invalid_choice"], code="invalid_choice"
            )
        return super().to_python(pk_valido)


class SolicitudGastoForm(FormularioConfigurableMixin, forms.ModelForm):
    """Formulario para la presentación de una necesidad de gasto."""

    tipo_flujo = forms.ChoiceField(
        label="Modalidad de gasto",
        choices=TipoFlujoGasto.choices,
        initial=TipoFlujoGasto.COMPRA_DIRECTA,
        required=False,
        widget=forms.Select(attrs={"class": "form-control"}),
    )
    centro_costo = OptionalCentroCostoChoiceField(
        label="Centro de costo",
        queryset=CentroCosto.objects.filter(activo=True).order_by(Lower("nombre"), "pk"),
        required=True,
        empty_label="Seleccioná un centro de costo…",
        widget=ComboboxSelect(
            placeholder="Buscar centro de costo…",
            keywords_resolver=_keywords_centro_costo,
        ),
    )
    proveedor_frecuente = OptionalProveedorFrecuenteChoiceField(
        label="Proveedor frecuente",
        queryset=ProveedorFrecuente.objects.filter(activo=True).order_by(Lower("nombre"), "pk"),
        required=False,
        empty_label="Cargar datos bancarios manualmente…",
        widget=ComboboxSelect(
            placeholder="Buscar por nombre o CUIT…",
            keywords_resolver=_keywords_proveedor_frecuente,
        ),
    )

    class Meta:
        model = SolicitudGasto
        fields = [
            "concepto",
            "monto_estimado",
            "tipo_flujo",
            "centro_costo",
        ]
        labels = {
            "concepto": "Concepto / observaciones",
            "monto_estimado": "Importe estimado · ARS",
        }
        help_texts = {
            "concepto": "",
            "monto_estimado": "",
        }
        field_classes = {"monto_estimado": MontoMonetarioField}
        widgets = {
            "concepto": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Ej: Insumos de laboratorio para cátedra",
                }
            ),
            "monto_estimado": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "inputmode": "decimal",
                    "autocomplete": "off",
                    "placeholder": "0,00",
                    "data-importe-monetario": "true",
                }
            ),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["centro_costo"].queryset = CentroCosto.objects.filter(activo=True).order_by(
            Lower("nombre"), "pk"
        )
        self.fields["proveedor_frecuente"].queryset = ProveedorFrecuente.objects.filter(
            activo=True
        ).order_by(Lower("nombre"), "pk")
        self.configurar("GASTO")

    def clean_tipo_flujo(self) -> str:
        flujo = self.cleaned_data.get("tipo_flujo")
        if not flujo:
            return TipoFlujoGasto.COMPRA_DIRECTA
        if flujo not in TipoFlujoGasto.values:
            raise ValidationError("Seleccioná una modalidad de gasto válida.")
        return flujo

    def clean_concepto(self) -> str:
        concepto = self.cleaned_data.get("concepto", "").strip()
        if not concepto:
            raise ValidationError("El concepto o justificación es obligatorio.")
        return concepto

    def clean_monto_estimado(self) -> Decimal:
        monto = self.cleaned_data.get("monto_estimado")
        if monto is None or monto <= Decimal("0"):
            raise ValidationError("El importe estimado debe ser un monto positivo en ARS.")
        return monto


class RespaldoSolicitudForm(FormularioConfigurableMixin, forms.Form):
    """Respaldo comercial del alta; obligatorio en reintegros y tipificado en compra directa."""

    tipo_respaldo = forms.ChoiceField(
        label="Tipo de documento",
        required=False,
        choices=(
            ("", "Seleccioná el tipo de documento"),
            *TIPOS_RESPALDO_ALTA_COMPRA_DIRECTA,
        ),
        widget=forms.Select(
            attrs={"class": "form-control", "aria-describedby": "id_tipo_respaldo_help"}
        ),
        error_messages={
            "invalid_choice": (
                "Seleccioná un tipo de documento válido "
                "(presupuesto/proforma o factura del proveedor)."
            ),
        },
    )
    respaldo_archivo = forms.FileField(
        label="Respaldo comercial",
        required=False,
        widget=forms.FileInput(
            attrs={"accept": ".pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png"}
        ),
    )

    def __init__(
        self,
        *args: Any,
        tipo_flujo: str | None = TipoFlujoGasto.COMPRA_DIRECTA,
        puede_adjuntar: bool = True,
        cargar_configuracion: bool = True,
        **kwargs: Any,
    ) -> None:
        self.tipo_flujo = (
            tipo_flujo
            if tipo_flujo in TipoFlujoGasto.values
            else TipoFlujoGasto.COMPRA_DIRECTA
        )
        self.puede_adjuntar = puede_adjuntar
        super().__init__(*args, **kwargs)
        if cargar_configuracion:
            self.configurar("GASTO", solo_base=True)
        else:
            self.config_solo_base = True

    def clean(self) -> dict[str, Any]:
        datos = super().clean()
        archivo = datos.get("respaldo_archivo")
        tipo_elegido = (datos.get("tipo_respaldo") or "").strip()

        if self.tipo_flujo == TipoFlujoGasto.REINTEGRO:
            if not self.puede_adjuntar:
                self.add_error(
                    None,
                    "Para presentar un reintegro necesitás permiso para incorporar documentos "
                    "y adjuntar la factura del proveedor. Podés cambiar a Compra directa o "
                    "solicitar el permiso a Administración.",
                )
                datos["tipo_respaldo_efectivo"] = None
                return datos
            if tipo_elegido and tipo_elegido != Documento.Tipo.FACTURA_PROVEEDOR:
                self.add_error(
                    "tipo_respaldo",
                    "En un reintegro sólo se admite una factura del proveedor como respaldo.",
                )
            if not archivo and "respaldo_archivo" not in self.errors:
                self.add_error(
                    "respaldo_archivo",
                    "En un reintegro debés adjuntar la factura del proveedor.",
                )
            datos["tipo_respaldo_efectivo"] = (
                Documento.Tipo.FACTURA_PROVEEDOR
                if archivo and not self.errors
                else None
            )
            return datos

        if archivo:
            if not self.puede_adjuntar:
                self.add_error(
                    None,
                    "No tenés permiso para adjuntar documentos en esta solicitud.",
                )
            elif not tipo_elegido and "tipo_respaldo" not in self.errors:
                self.add_error(
                    "tipo_respaldo",
                    "Indicá si el archivo adjunto es un presupuesto o proforma, "
                    "o una factura del proveedor.",
                )
            datos["tipo_respaldo_efectivo"] = tipo_elegido or None
        else:
            # Sin archivo no se crea documento ni se persiste clasificación documental.
            datos["tipo_respaldo_efectivo"] = None
        return datos


class DatosTransferenciaForm(FormularioConfigurableMixin, forms.Form):
    """Bloque opcional y completo de datos operativos para una transferencia.

    El formulario no crea filas por sí mismo: la vista entrega el resultado al
    servicio, que revalida y serializa la escritura. Valida la sintaxis del
    correo de destino y rechaza el literal «frecuente» como CBU/alias; tampoco
    copia el correo de la sesión ni relaciona estos datos con la unidad
    requirente.
    """

    titular_nombre = forms.CharField(
        label=ETIQUETAS_DATOS_TRANSFERENCIA["titular_nombre"],
        required=False,
        max_length=LONGITUDES_DATOS_TRANSFERENCIA["titular_nombre"],
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "placeholder": "Persona titular o beneficiaria de la cuenta",
            }
        ),
    )
    identificacion = forms.CharField(
        label=ETIQUETAS_DATOS_TRANSFERENCIA["identificacion"],
        required=False,
        max_length=LONGITUDES_DATOS_TRANSFERENCIA["identificacion"],
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "placeholder": "Ej: 30-70912345-6",
            }
        ),
    )
    cbu_alias = forms.CharField(
        label=ETIQUETAS_DATOS_TRANSFERENCIA["cbu_alias"],
        required=False,
        max_length=LONGITUDES_DATOS_TRANSFERENCIA["cbu_alias"],
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "placeholder": "CBU o alias real informado",
            }
        ),
    )
    correo_comprobante = forms.CharField(
        label=ETIQUETAS_DATOS_TRANSFERENCIA["correo_comprobante"],
        required=False,
        max_length=LONGITUDES_DATOS_TRANSFERENCIA["correo_comprobante"],
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "inputmode": "email",
                "placeholder": "Ej: pagos@proveedor.ejemplo",
            }
        ),
    )
    centro_costo = forms.CharField(
        label=ETIQUETAS_DATOS_TRANSFERENCIA["centro_costo"],
        required=False,
        max_length=LONGITUDES_DATOS_TRANSFERENCIA["centro_costo"],
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
    )

    def __init__(
        self,
        *args: Any,
        centro_costo_default: str = "",
        incluir_proveedor_frecuente: bool = False,
        obligatorio: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.centro_costo_default = centro_costo_default
        self.incluir_proveedor_frecuente = incluir_proveedor_frecuente
        self.obligatorio = obligatorio
        self.datos_transferencia: dict[str, str] | None = None
        self.origen_proveedor_frecuente: bool = False
        self.configurar("GASTO", solo_base=True, solo_textos=True)
        if incluir_proveedor_frecuente:
            self.fields["proveedor_frecuente"] = OptionalProveedorFrecuenteChoiceField(
                label="Proveedor frecuente",
                queryset=ProveedorFrecuente.objects.filter(activo=True).order_by(
                    Lower("nombre"), "pk"
                ),
                required=False,
                empty_label="Cargar datos bancarios manualmente…",
                widget=ComboboxSelect(
                    placeholder="Buscar por nombre o CUIT…",
                    keywords_resolver=_keywords_proveedor_frecuente,
                ),
            )
            self.order_fields(["proveedor_frecuente", *CAMPOS_DATOS_TRANSFERENCIA])

    def clean_cbu_alias(self) -> str:
        cbu_alias = self.cleaned_data.get("cbu_alias", "").strip()
        if cbu_alias and es_cbu_alias_frecuente(cbu_alias):
            raise ValidationError(MENSAJE_CBU_ALIAS_FRECUENTE, code="invalid")
        return cbu_alias

    def clean_correo_comprobante(self) -> str:
        correo = self.cleaned_data.get("correo_comprobante", "").strip()
        if not correo:
            return correo
        try:
            validate_email(correo)
        except ValidationError as exc:
            raise ValidationError(
                MENSAJE_CORREO_COMPROBANTE_INVALIDO, code="invalid"
            ) from exc
        return correo

    def clean(self) -> dict[str, Any]:
        datos = super().clean()
        self.origen_proveedor_frecuente = False
        tiene_datos_bancarios = any(
            (datos.get(campo) or "").strip() for campo in CAMPOS_BANCARIOS_TRANSFERENCIA
        )
        if self.incluir_proveedor_frecuente:
            proveedor_raw = (
                (self.data.get(self.add_prefix("proveedor_frecuente")) or "").strip()
                if self.is_bound
                else ""
            )
            tiene_datos_bancarios_raw = (
                any(
                    (self.data.get(self.add_prefix(campo)) or "").strip()
                    for campo in CAMPOS_BANCARIOS_TRANSFERENCIA
                )
                if self.is_bound
                else tiene_datos_bancarios
            )
            if proveedor_raw and tiene_datos_bancarios_raw:
                self.add_error(
                    "proveedor_frecuente",
                    "Elegí un proveedor frecuente o cargá los datos bancarios manualmente, "
                    "no ambas opciones a la vez.",
                )
                self.datos_transferencia = None
                return datos
            proveedor = datos.get("proveedor_frecuente")
            if proveedor is not None:
                centro_costo_valor = (
                    (datos.get("centro_costo") or "").strip()
                    or self.centro_costo_default
                )
                self.datos_transferencia = datos_transferencia_desde_proveedor(
                    proveedor, centro_costo_valor
                )
                self.origen_proveedor_frecuente = True
                return datos
            if "proveedor_frecuente" in self.errors:
                self.datos_transferencia = None
                return datos
        elif self.is_bound:
            proveedor_inyectado = (
                self.data.get(self.add_prefix("proveedor_frecuente")) or ""
            ).strip()
            if proveedor_inyectado:
                self.add_error(None, MENSAJE_PROVEEDOR_FRECUENTE_SOLO_COMPRA_DIRECTA)
                self.datos_transferencia = None
                return datos

        if (
            tiene_datos_bancarios
            and not (datos.get("centro_costo") or "").strip()
            and self.centro_costo_default
        ):
            datos["centro_costo"] = self.centro_costo_default
            self.cleaned_data["centro_costo"] = self.centro_costo_default

        if not any(datos.get(campo) for campo in CAMPOS_DATOS_TRANSFERENCIA):
            if self.obligatorio:
                for campo in CAMPOS_BANCARIOS_TRANSFERENCIA:
                    if campo not in self.errors:
                        self.add_error(
                            campo,
                            "Este dato es obligatorio en un reintegro.",
                        )
                self.add_error(
                    None,
                    "En un reintegro debés informar los datos completos de transferencia "
                    "bancaria.",
                )
            self.datos_transferencia = None
            return datos

        # Un error de campo (correo inválido, «frecuente» o longitud excedida)
        # ya explica el problema; en reintegro también marcamos los faltantes.
        if self.errors:
            if self.obligatorio:
                for campo in CAMPOS_BANCARIOS_TRANSFERENCIA:
                    if campo not in self.errors and not (datos.get(campo) or "").strip():
                        self.add_error(
                            campo,
                            "Este dato es obligatorio en un reintegro.",
                        )
            self.datos_transferencia = None
            return datos

        try:
            self.datos_transferencia = validar_datos_transferencia(datos)
        except DatosTransferenciaInvalidInputError as exc:
            mensaje_faltante = (
                "Este dato es obligatorio en un reintegro."
                if self.obligatorio
                else "Este dato es obligatorio si completás el bloque de transferencia."
            )
            for campo in exc.campos_faltantes:
                self.add_error(campo, mensaje_faltante)
            self.add_error(None, str(exc))
            self.datos_transferencia = None
        return datos


class DecisionGastoForm(forms.Form):
    """Formulario para la captura de una decisión humana sobre una solicitud de gasto."""

    action = forms.ChoiceField(
        choices=[
            ("aceptar", "Aceptar"),
            ("observar", "Observar"),
            ("postergar", "Postergar"),
            ("rechazar", "Rechazar"),
        ],
        widget=forms.HiddenInput(),
    )
    version = forms.CharField(widget=forms.HiddenInput())
    motivo = forms.CharField(
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": (
                    "Ingresá el motivo de la decisión "
                    "(obligatorio para observar, postergar o rechazar)..."
                ),
            }
        ),
    )
    confirmar_con_mora = forms.BooleanField(required=False)


class ReversionDecisionGastoForm(forms.Form):
    """Confirmación de reversión dentro del detalle del gasto."""

    version = forms.CharField(widget=forms.HiddenInput())
    motivo = forms.CharField(
        label="Motivo de la reversión",
        label_suffix="",
        error_messages={"required": "Ingresá el motivo de la reversión."},
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )


class CorregirSolicitudGastoForm(forms.Form):
    """Formulario de subsanación para el subconjunto mínimo permitido de SolicitudGasto."""

    version = forms.CharField(widget=forms.HiddenInput())
    concepto = forms.CharField(
        label="Concepto / observaciones",
        max_length=255,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Ej: Insumos de laboratorio para cátedra",
            }
        ),
    )
    monto_estimado = MontoMonetarioField(
        label="Importe estimado · ARS",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "inputmode": "decimal",
                "autocomplete": "off",
                "placeholder": "0,00",
                "data-importe-monetario": "true",
                "data-importe-inline-error": "monto-inline-error",
            }
        ),
    )
    centro_costo = OptionalCentroCostoChoiceField(
        label="Centro de costo",
        queryset=CentroCosto.objects.none(),
        required=False,
        empty_label="Seleccioná un centro de costo…",
        widget=ComboboxSelect(
            placeholder="Buscar centro de costo…",
            keywords_resolver=_keywords_centro_costo,
        ),
    )

    def __init__(self, *args: Any, solicitud: SolicitudGasto, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        hay_activos = CentroCosto.objects.filter(activo=True).exists()
        self.hay_centros_activos = hay_activos
        self.centro_costo_actual_inactivo = bool(
            solicitud.centro_costo_id
            and solicitud.centro_costo is not None
            and not solicitud.centro_costo.activo
        )
        campo_cc = self.fields["centro_costo"]
        if solicitud.centro_costo_id:
            qs = CentroCosto.objects.filter(
                Q(activo=True) | Q(pk=solicitud.centro_costo_id)
            )
            campo_cc.required = True
            campo_cc.empty_label = "Seleccioná un centro de costo…"
            campo_cc.error_messages["required"] = (
                "La solicitud ya tiene un centro de costo asignado y no puede quedar vacío."
            )
        else:
            qs = CentroCosto.objects.filter(activo=True)
            campo_cc.required = hay_activos
            campo_cc.empty_label = (
                "Seleccioná un centro de costo…" if hay_activos else "Sin centro de costo"
            )
            campo_cc.error_messages["required"] = (
                "Seleccioná un centro de costo activo para reenviar la solicitud."
            )
        campo_cc.queryset = qs.order_by(Lower("nombre"), "pk")

    def clean_concepto(self) -> str:
        concepto = (self.cleaned_data.get("concepto") or "").strip()
        if not concepto:
            raise ValidationError("El concepto o justificación es obligatorio.")
        return concepto

    def clean_monto_estimado(self) -> Decimal:
        monto = self.cleaned_data.get("monto_estimado")
        if monto is None or monto <= Decimal("0"):
            raise ValidationError("El importe estimado debe ser un monto positivo en ARS.")
        return monto


class CerrarSolicitudGastoForm(forms.Form):
    """Formulario de confirmación sensible para el cierre administrativo del gasto."""

    version = forms.IntegerField(widget=forms.HiddenInput())
    huella_cierre = forms.CharField(
        required=True,
        widget=forms.HiddenInput(),
        error_messages={
            "required": (
                "Falta la huella de verificación del cierre. "
                "Recargá la confirmación antes de enviar."
            ),
        },
    )
    observacion = forms.CharField(
        label="Observación de cierre",
        required=False,
        max_length=2000,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": (
                    "Aclaración administrativa sobre la documentación verificada."
                ),
            }
        ),
    )

    def clean_observacion(self) -> str:
        obs = (self.cleaned_data.get("observacion") or "").strip()
        if "\x00" in obs:
            raise ValidationError("La observación contiene caracteres inválidos.")
        return obs


class _SelectorReemplazoDocumento(forms.Select):
    def __init__(self, tipos_por_id: dict[str, str], attrs=None):
        super().__init__(attrs=attrs)
        self.tipos_por_id = tipos_por_id

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        opcion = super().create_option(name, value, label, selected, index, subindex, attrs)
        if tipo := self.tipos_por_id.get(value):
            opcion["attrs"]["data-tipo-documento"] = tipo
        return opcion


class DocumentoGastoForm(forms.Form):
    """Formulario de aporte o reemplazo; los servicios documentales revalidan."""

    archivo = forms.FileField(
        label="Documento de respaldo",
        error_messages={"required": "Seleccioná un documento de respaldo."},
        widget=forms.FileInput(
            attrs={"accept": ".pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png"}
        ),
    )
    tipo = forms.ChoiceField(
        label="Tipo de documento",
        choices=(),
        error_messages={
            "required": "Seleccioná un tipo de documento.",
            "invalid_choice": "Seleccioná un tipo de documento válido para gastos.",
        },
        widget=forms.Select(attrs={"class": "form-control"}),
    )
    procedencia = forms.ChoiceField(
        label="Procedencia",
        choices=(),
        error_messages={
            "required": "Seleccioná la procedencia del documento.",
            "invalid_choice": "Seleccioná una procedencia válida.",
        },
        widget=forms.Select(attrs={"class": "form-control"}),
    )
    reemplaza_id = forms.ChoiceField(
        label="Reemplazar documento",
        required=False,
        choices=(("", "Cargar como documento nuevo"),),
        error_messages={
            "invalid_choice": (
                "Seleccioná una versión vigente de este gasto o incorporá un documento nuevo."
            ),
        },
        widget=forms.Select(attrs={"class": "form-control"}),
    )

    def __init__(
        self,
        *args,
        combinaciones_documentales: dict[str, tuple[str, ...]],
        versiones_reemplazables=(),
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        etiquetas_tipo = dict(Documento.Tipo.choices)
        etiquetas_procedencia = dict(Documento.Procedencia.choices)
        tipos = tuple(combinaciones_documentales)
        procedencias = tuple(
            dict.fromkeys(
                procedencia
                for opciones in combinaciones_documentales.values()
                for procedencia in opciones
            )
        )
        self.combinaciones_documentales = {
            tipo: frozenset(opciones)
            for tipo, opciones in combinaciones_documentales.items()
        }
        self.versiones_reemplazables = {
            str(version.documento_id): version for version in versiones_reemplazables
        }
        self.fields["tipo"].choices = [
            ("", "Seleccioná un tipo"),
            *((tipo, etiquetas_tipo[tipo]) for tipo in tipos),
        ]
        if len(procedencias) == 1:
            self.procedencia_unica: str | None = procedencias[0]
            campo_procedencia = self.fields["procedencia"]
            campo_procedencia.widget = forms.HiddenInput()
            campo_procedencia.required = False
            campo_procedencia.initial = self.procedencia_unica
            campo_procedencia.choices = [
                (
                    self.procedencia_unica,
                    etiquetas_procedencia.get(self.procedencia_unica, self.procedencia_unica),
                ),
            ]
            campo_procedencia.bound_data = lambda data, initial: data or initial
        else:
            self.procedencia_unica = None
            self.fields["procedencia"].choices = [
                ("", "Seleccioná una procedencia"),
                *((codigo, etiquetas_procedencia[codigo]) for codigo in procedencias),
            ]
        campo_reemplazo = self.fields["reemplaza_id"]
        if self.versiones_reemplazables:
            campo_reemplazo.widget = _SelectorReemplazoDocumento(
                {
                    documento_id: version.tipo
                    for documento_id, version in self.versiones_reemplazables.items()
                },
                attrs=campo_reemplazo.widget.attrs,
            )
            campo_reemplazo.choices = [
                ("", "Cargar como documento nuevo"),
                *(
                    (
                        documento_id,
                        f"{version.nombre} · v{version.version} · {version.tipo_mostrado}",
                    )
                    for documento_id, version in self.versiones_reemplazables.items()
                ),
            ]
        else:
            # Sin versiones reemplazables el selector sólo tendría la opción
            # "documento nuevo": se conserva el campo como hidden para el POST.
            campo_reemplazo.widget = forms.HiddenInput()
            campo_reemplazo.choices = [("", "")]

    def clean_procedencia(self) -> str:
        procedencia = (self.cleaned_data.get("procedencia") or "").strip()
        if self.procedencia_unica:
            if not procedencia:
                return self.procedencia_unica
            if procedencia != self.procedencia_unica:
                raise ValidationError(
                    self.fields["procedencia"].error_messages["invalid_choice"],
                    code="invalid_choice",
                )
            return self.procedencia_unica
        return self.cleaned_data.get("procedencia", "")

    def clean(self):
        datos = super().clean()
        if self.procedencia_unica:
            if "procedencia" not in self.errors:
                if not datos.get("procedencia"):
                    datos["procedencia"] = self.procedencia_unica
                    self.cleaned_data["procedencia"] = self.procedencia_unica
                elif datos.get("procedencia") != self.procedencia_unica:
                    self.add_error(
                        "procedencia",
                        self.fields["procedencia"].error_messages["invalid_choice"],
                    )
        tipo = datos.get("tipo")
        procedencia = datos.get("procedencia")
        if tipo and procedencia and procedencia not in self.combinaciones_documentales.get(
            tipo, frozenset()
        ):
            self.add_error(
                "procedencia",
                "La combinación de tipo y procedencia no está disponible para este gasto.",
            )

        reemplaza_id = datos.get("reemplaza_id")
        version = self.versiones_reemplazables.get(reemplaza_id)
        if version is not None and tipo and version.tipo != tipo:
            self.add_error("tipo", "Al reemplazar, conservá el tipo de la versión seleccionada.")
        return datos
