"""Formularios para el módulo de gastos."""

import re
from collections.abc import Callable, Iterable
from decimal import Decimal, InvalidOperation
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.db.models.functions import Lower

from comunes.filtros import FiltroFechaForm
from documentos.models import Documento
from gastos.catalogos_oficiales import palabras_clave_centro_costo
from gastos.contracts import OpcionDocumental
from gastos.datos_transferencia import (
    CAMPOS_BANCARIOS_TRANSFERENCIA,
    CAMPOS_DATOS_TRANSFERENCIA,
    ETIQUETAS_DATOS_TRANSFERENCIA,
    LONGITUDES_DATOS_TRANSFERENCIA,
    MENSAJE_CBU_ALIAS_FRECUENTE,
    MENSAJE_CORREO_COMPROBANTE_INVALIDO,
    DatosTransferenciaInvalidInputError,
    es_cbu_alias_frecuente,
    validar_datos_transferencia,
)
from gastos.models import (
    CentroCosto,
    ConfiguracionMoraGastos,
    EstadoSolicitud,
    ProveedorFrecuente,
    SolicitudGasto,
    TipoFlujoGasto,
    generar_codigo_centro_costo,
)
from gastos.proveedores_frecuentes import datos_transferencia_desde_proveedor
from gestion.formularios import FormularioConfigurableMixin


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
        self.order_fields(["q", "estado", "pendiente", "periodo", "dia", "mes", "anio"])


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


class ComboboxSelect(forms.Select):
    """Selector <select> progresivo con metadatos data-* para búsqueda cliente (UX-06)."""

    def __init__(
        self,
        attrs: dict[str, Any] | None = None,
        *,
        placeholder: str = "Buscar…",
        keywords_resolver: Callable[[Any], str] | None = None,
    ) -> None:
        merged = {
            "class": "form-control",
            "data-combobox": "true",
            "data-combobox-placeholder": placeholder,
            **(attrs or {}),
        }
        super().__init__(attrs=merged)
        self.keywords_resolver = keywords_resolver

    def create_option(
        self,
        name: str,
        value: Any,
        label: Any,
        selected: bool,
        index: int,
        subindex: int | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        opcion = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs
        )
        instancia = getattr(value, "instance", None)
        if instancia is not None and self.keywords_resolver is not None:
            keywords = self.keywords_resolver(instancia).strip()
            if keywords:
                opcion["attrs"]["data-keywords"] = keywords
        return opcion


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
    """Campo de centro de costo activo opcional que rechaza PKs inválidos o inactivos."""

    default_error_messages = {
        **forms.ModelChoiceField.default_error_messages,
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


class MontoMonetarioField(forms.DecimalField):
    def to_python(self, value: Any) -> Decimal | None:
        if value in self.empty_values:
            return None
        if isinstance(value, str):
            value = normalizar_importe_monetario(value)
            if value == "":
                return None
            if not _RE_ASCII_SIN_SEPARADORES.fullmatch(value):
                raise ValidationError(
                    self.error_messages["invalid"], code="invalid"
                )
        return super().to_python(value)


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
        required=False,
        empty_label="Sin centro de costo",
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
                    "placeholder": "0,00",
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
    """Adjunto opcional del alta; la vista aplica la política del archivo."""

    respaldo_archivo = forms.FileField(
        label="Respaldo comercial",
        required=False,
        widget=forms.FileInput(
            attrs={"accept": ".pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png"}
        ),
    )


    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.configurar("GASTO", solo_base=True)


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
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.centro_costo_default = centro_costo_default
        self.incluir_proveedor_frecuente = incluir_proveedor_frecuente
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

        if (
            tiene_datos_bancarios
            and not (datos.get("centro_costo") or "").strip()
            and self.centro_costo_default
        ):
            datos["centro_costo"] = self.centro_costo_default
            self.cleaned_data["centro_costo"] = self.centro_costo_default

        if not any(datos.get(campo) for campo in CAMPOS_DATOS_TRANSFERENCIA):
            self.datos_transferencia = None
            return datos

        # Un error de campo (correo inválido, «frecuente» o longitud excedida)
        # ya explica el problema; no se duplica como dato faltante del bloque.
        if self.errors:
            self.datos_transferencia = None
            return datos

        try:
            self.datos_transferencia = validar_datos_transferencia(datos)
        except DatosTransferenciaInvalidInputError as exc:
            for campo in exc.campos_faltantes:
                self.add_error(
                    campo,
                    "Este dato es obligatorio si completás el bloque de transferencia.",
                )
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
                "placeholder": "0,00",
            }
        ),
    )
    centro_costo = forms.ModelChoiceField(
        label="Centro de costo",
        queryset=CentroCosto.objects.none(),
        required=False,
        empty_label="Sin centro de costo",
        widget=ComboboxSelect(
            placeholder="Buscar centro de costo…",
            keywords_resolver=_keywords_centro_costo,
        ),
    )

    def __init__(self, *args: Any, solicitud: SolicitudGasto, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if solicitud.centro_costo_id:
            qs = CentroCosto.objects.filter(
                Q(activo=True) | Q(pk=solicitud.centro_costo_id)
            )
        else:
            qs = CentroCosto.objects.filter(activo=True)
        self.fields["centro_costo"].queryset = qs.order_by(Lower("nombre"), "pk")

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


_RE_ASCII_SIN_SEPARADORES = re.compile(r"^[+-]?\d+(?:\.\d{1,2})?$")
_RE_ASCII_CON_MILES = re.compile(r"^[+-]?\d{1,3}(?:,\d{3})+\.\d{1,2}$")
_RE_ASCII_SOLO_MILES = re.compile(r"^[+-]?\d{1,3}(?:,\d{3}){2,}$")
_RE_ES_AR_SIN_MILES = re.compile(r"^[+-]?\d+,\d{1,2}$")
_RE_ES_AR_CON_MILES = re.compile(r"^[+-]?\d{1,3}(?:\.\d{3})+,\d{1,2}$")
_RE_ES_AR_SOLO_MILES = re.compile(r"^[+-]?\d{1,3}(?:\.\d{3}){2,}$")


def normalizar_importe_monetario(valor: Any, nombre_campo: str = "importe") -> str:
    """Normaliza un importe escrito/pegado en es-AR o estándar a formato ASCII '0.00'.

    Acepta formato estándar ASCII (punto decimal, coma de miles opcional bien agrupada)
    o formato es-AR (coma decimal, punto de miles opcional bien agrupado).
    Los formatos ambiguos (como '1.234' o '1,234') o malformados (como '1.2.3')
    se preservan sin alterar para que la validación autoritativa del servicio C03
    los rechace conforme a su contrato riguroso.
    """
    if valor in (None, ""):
        return ""
    texto = str(valor).strip()
    if not texto:
        return ""
    sin_prefijo = texto
    if sin_prefijo.startswith("$"):
        sin_prefijo = sin_prefijo[1:].strip()

    if _RE_ASCII_SIN_SEPARADORES.fullmatch(sin_prefijo):
        return sin_prefijo
    if _RE_ASCII_CON_MILES.fullmatch(sin_prefijo) or _RE_ASCII_SOLO_MILES.fullmatch(sin_prefijo):
        return sin_prefijo.replace(",", "")
    if _RE_ES_AR_SIN_MILES.fullmatch(sin_prefijo):
        return sin_prefijo.replace(",", ".")
    if _RE_ES_AR_CON_MILES.fullmatch(sin_prefijo) or _RE_ES_AR_SOLO_MILES.fullmatch(sin_prefijo):
        return sin_prefijo.replace(".", "").replace(",", ".")

    return texto


def _parse_decimal_finito(valor: str | None) -> Decimal | None:
    """Convierte a Decimal únicamente valores finitos; devuelve None si no aplica."""
    if not valor:
        return None
    try:
        numero = Decimal(valor)
    except (ValueError, InvalidOperation):
        return None
    return numero if numero.is_finite() else None


class PagoExternoForm(forms.Form):
    """Captura del pago externo documentado.

    El formulario sólo comprueba presencia y pertenencia de la opción documental
    al listado vigente. La normalización autoritativa de importes, fecha,
    referencias, neto derivado y archivos PDF corresponde al servicio C03
    ``gastos.payments.registrar_pago_externo``. El neto no se envía como
    autoridad: se muestra calculado y el servidor lo deriva.
    """

    monto_bruto = forms.CharField(
        label="Monto bruto · ARS",
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "inputmode": "decimal",
                "autocomplete": "off",
                "placeholder": "0,00",
                "data-campo": "bruto",
            }
        ),
    )
    monto_retencion_atp = forms.CharField(
        label="Retención registrada · ARS",
        initial="0,00",
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "inputmode": "decimal",
                "autocomplete": "off",
                "placeholder": "0,00",
                "data-campo": "retencion",
            }
        ),
        help_text="Importe informado por ATP. No se aplica una alícuota automáticamente.",
    )
    fecha_pago = forms.CharField(
        label="Fecha del pago",
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "type": "date",
                "autocomplete": "off",
            }
        ),
        error_messages={"required": "La fecha de pago es obligatoria."},
    )
    referencia_externa = forms.CharField(
        label="Número de operación / referencia bancaria",
        required=False,
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "placeholder": "Si figura en el comprobante",
            }
        ),
        help_text="Opcional. Si figura en el comprobante.",
    )
    referencia_atp = forms.CharField(
        label="Referencia de la constancia ATP",
        required=False,
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "placeholder": "Si figura en la constancia",
            }
        ),
    )
    referencia_documental = forms.ChoiceField(
        label="Comprobante comercial (factura o proforma)",
        choices=(),
        widget=forms.Select(attrs={"class": "form-control", "data-campo": "respaldo"}),
        help_text=(
            "Factura, presupuesto o proforma vigente del gasto. "
            "No es el comprobante bancario."
        ),
        error_messages={
            "required": "Seleccioná un documento de respaldo.",
            "invalid_choice": (
                "La opción documental seleccionada no está disponible para este gasto."
            ),
        },
    )
    comprobante_bancario = forms.FileField(
        label="Comprobante bancario",
        required=True,
        widget=forms.FileInput(
            attrs={
                "accept": "application/pdf,.pdf,image/jpeg,.jpg,.jpeg,image/png,.png",
                "class": "rp-file-input",
                "data-doc": "banco",
            }
        ),
        help_text=(
            "Comprobante de la transferencia ya realizada (PDF o imagen). "
            "Es obligatorio para registrar el pago."
        ),
        error_messages={"required": "Seleccioná el comprobante bancario (PDF o imagen)."},
    )
    constancia_atp = forms.FileField(
        label="Constancia de retención ATP",
        required=False,
        widget=forms.FileInput(
            attrs={
                "accept": "application/pdf,.pdf",
                "class": "rp-file-input",
                "data-doc": "atp",
            }
        ),
    )
    atp_decision = forms.ChoiceField(
        label="Constancia ATP",
        required=False,
        initial="ahora",
        choices=(
            ("ahora", "Adjuntarla ahora"),
            ("despues", "La incorporaré después"),
        ),
        widget=forms.RadioSelect(attrs={"class": "rp-radio"}),
    )

    def __init__(
        self,
        *args: Any,
        opciones_documentales: Iterable[OpcionDocumental] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.fields["referencia_documental"].choices = [
            (opcion.referencia_documental, self._etiqueta_opcion(opcion))
            for opcion in (opciones_documentales or ())
        ]

    @staticmethod
    def _etiqueta_opcion(opcion: OpcionDocumental) -> str:
        """Etiqueta legible sin exponer más datos que los del DTO seguro."""
        etiqueta = (opcion.etiqueta or "").strip()
        if etiqueta:
            return etiqueta
        if opcion.tipo_documento == "factura":
            return "Factura o Ticket-Factura de proveedor"
        return f"Documento de respaldo ({opcion.tipo_documento})"

    def clean_monto_bruto(self) -> str:
        bruto_raw = self.cleaned_data.get("monto_bruto", "")
        return normalizar_importe_monetario(bruto_raw, "monto_bruto")

    def clean_monto_retencion_atp(self) -> str:
        retencion_raw = self.cleaned_data.get("monto_retencion_atp", "")
        if retencion_raw in (None, ""):
            return "0.00"
        return normalizar_importe_monetario(retencion_raw, "monto_retencion_atp")

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        bruto_str = cleaned_data.get("monto_bruto")
        retencion_str = cleaned_data.get("monto_retencion_atp")
        if bruto_str and retencion_str:
            bruto = _parse_decimal_finito(bruto_str)
            retencion = _parse_decimal_finito(retencion_str)
            if bruto is not None and retencion is not None and retencion >= bruto:
                self.add_error(
                    "monto_retencion_atp",
                    "La retención debe ser menor que el monto bruto.",
                )

        atp_decision = cleaned_data.get("atp_decision")
        constancia_atp = cleaned_data.get("constancia_atp")
        referencia_atp = (cleaned_data.get("referencia_atp") or "").strip()

        if atp_decision == "despues":
            if constancia_atp:
                self.add_error(
                    "constancia_atp",
                    "Al diferir la constancia ATP no se debe adjuntar un archivo.",
                )
            if referencia_atp:
                self.add_error(
                    "referencia_atp",
                    "Al diferir la constancia ATP no se debe informar una referencia.",
                )
        elif retencion_str:
            retencion = _parse_decimal_finito(retencion_str)
            if retencion == Decimal("0.00") and constancia_atp:
                self.add_error(
                    "constancia_atp",
                    "Con retención cero no corresponde incorporar una constancia ATP.",
                )
        return cleaned_data


class RectificacionPagoForm(forms.Form):
    """Rectificación de datos efectivos y del comprobante bancario."""

    version_esperada = forms.IntegerField(widget=forms.HiddenInput)
    motivo = forms.CharField(
        label="Motivo de la rectificación",
        max_length=500,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Explicá qué corregís y por qué.",
            }
        ),
        error_messages={"required": "El motivo de la rectificación es obligatorio."},
    )
    fecha_pago = forms.CharField(
        label="Fecha del pago",
        strip=False,
        widget=forms.TextInput(attrs={"class": "form-control", "type": "date"}),
    )
    monto_bruto = forms.CharField(
        label="Monto bruto · ARS",
        strip=False,
        widget=forms.TextInput(
            attrs={"class": "form-control", "inputmode": "decimal", "data-campo": "bruto"}
        ),
    )
    monto_retencion_atp = forms.CharField(
        label="Retención registrada · ARS",
        strip=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "inputmode": "decimal",
                "data-campo": "retencion",
            }
        ),
    )
    referencia_externa = forms.CharField(
        label="Número de operación / referencia bancaria",
        required=False,
        strip=False,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    referencia_atp = forms.CharField(
        label="Referencia de la constancia ATP",
        required=False,
        strip=False,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    comprobante_bancario = forms.FileField(
        label="Reemplazar comprobante bancario",
        required=False,
        widget=forms.FileInput(
            attrs={
                "accept": "application/pdf,.pdf,image/jpeg,.jpg,.jpeg,image/png,.png",
                "class": "rp-file-input",
                "data-doc": "banco",
            }
        ),
        help_text="Opcional. Si lo reemplazás, la versión anterior se conserva.",
    )

    def clean_monto_bruto(self) -> str:
        bruto_raw = self.cleaned_data.get("monto_bruto", "")
        return normalizar_importe_monetario(bruto_raw, "monto_bruto")

    def clean_monto_retencion_atp(self) -> str:
        retencion_raw = self.cleaned_data.get("monto_retencion_atp", "")
        if retencion_raw in (None, ""):
            return "0.00"
        return normalizar_importe_monetario(retencion_raw, "monto_retencion_atp")

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        bruto_str = cleaned_data.get("monto_bruto")
        retencion_str = cleaned_data.get("monto_retencion_atp")
        if bruto_str and retencion_str:
            bruto = _parse_decimal_finito(bruto_str)
            retencion = _parse_decimal_finito(retencion_str)
            if bruto is not None and retencion is not None and retencion >= bruto:
                self.add_error(
                    "monto_retencion_atp",
                    "La retención debe ser menor que el monto bruto.",
                )
        return cleaned_data


class ConstanciaATPForm(forms.Form):
    """Aporte posterior de la constancia ATP con motivo y versión esperada."""

    version_esperada = forms.IntegerField(widget=forms.HiddenInput)
    motivo = forms.CharField(
        label="Motivo del aporte",
        max_length=500,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Explicá por qué incorporás la constancia ahora.",
            }
        ),
        error_messages={"required": "El motivo del aporte es obligatorio."},
    )
    constancia_atp = forms.FileField(
        label="Constancia de retención ATP",
        required=True,
        widget=forms.FileInput(
            attrs={
                "accept": "application/pdf,.pdf",
                "class": "rp-file-input",
                "data-doc": "atp",
            }
        ),
        error_messages={"required": "Seleccioná el PDF de la constancia ATP."},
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

    base_imponible_atp = forms.DecimalField(
        label="Base imponible de retención ATP (ARS)",
        min_value=Decimal("0.00"),
        max_value=Decimal("9999999999.99"),
        max_digits=12,
        decimal_places=2,
        widget=forms.NumberInput(
            attrs={"class": "form-control", "step": "0.01", "placeholder": "90000.00"}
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


