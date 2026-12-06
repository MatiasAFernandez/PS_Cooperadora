"""Preferencias institucionales por tipo de aviso."""

from django import forms

from avisos.eventos_facturacion import FUENTES_FACTURACION
from avisos.models import PreferenciaAviso, TipoAviso
from comunes.models import Circuito

_GASTOS = (
    ("Cooperadora", (TipoAviso.NUEVA_SOLICITUD_GASTO,)),
    ("Solicitante", (
        TipoAviso.DECISION_SOLICITUD_GASTO, TipoAviso.PAGO_EXTERNO_REGISTRADO,
        TipoAviso.FACTURA_OBSERVADA_GASTO,
    )),
)
_FACTURACION = (
    ("Cooperadora", tuple(
        tipo for tipo, fuente in FUENTES_FACTURACION.items() if fuente.capacidades_operador
    )),
    ("Solicitante", tuple(
        tipo for tipo, fuente in FUENTES_FACTURACION.items() if not fuente.capacidades_operador
    )),
)
GRUPOS_AVISOS = {Circuito.GASTO: _GASTOS, Circuito.FACTURACION: _FACTURACION}


def aviso_habilitado(tipo: str) -> bool:
    return not PreferenciaAviso.objects.filter(tipo=tipo, habilitado=False).exists()


class ConfiguracionAvisosForm(forms.Form):
    def __init__(self, *args, circuito: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.grupos = GRUPOS_AVISOS[circuito]
        if not self.is_bound:
            opciones = dict(PreferenciaAviso.objects.values_list("tipo", "habilitado"))
        for _, tipos in self.grupos:
            for tipo in tipos:
                self.fields[tipo] = forms.BooleanField(label=tipo.label, required=False)
                if not self.is_bound:
                    self.initial[tipo] = opciones.get(tipo, True)

    def campos_por_destinatario(self):
        return [
            (destinatario, [self[tipo] for tipo in tipos]) for destinatario, tipos in self.grupos
        ]

    def guardar(self) -> None:
        PreferenciaAviso.objects.bulk_create(
            [
                PreferenciaAviso(tipo=tipo, habilitado=habilitado)
                for tipo, habilitado in sorted(self.cleaned_data.items())
            ],
            update_conflicts=True, update_fields=["habilitado"], unique_fields=["tipo"],
        )
