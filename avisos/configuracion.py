"""Preferencias de recepción por cuenta y tipo de aviso."""

from django import forms
from django.db.models import F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce

from avisos.eventos_facturacion import FUENTES_FACTURACION, puede_recibir_aviso_operador
from avisos.models import PreferenciaAviso, TipoAviso
from avisos.permisos import (
    CAPACIDAD_CONSULTAR_PROPIAS,
    CAPACIDAD_FACTURACION_PROPIAS,
    puede_recibir_aviso_nuevo_gasto,
)
from facturacion.permissions import filtrar_solicitudes_visibles
from gastos.queries import visible_expenses
from identidad.services import Actor, has_capability


def destinatarios_habilitados(usuarios, tipo):
    """Filtra en una consulta con prioridad para la elección de cada cuenta."""
    preferencias = PreferenciaAviso.objects.filter(tipo=tipo)
    personal = preferencias.filter(destinatario_id=OuterRef("pk")).values("habilitado")
    inicial = preferencias.filter(destinatario__isnull=True).values("habilitado")
    return usuarios.filter(Coalesce(Subquery(personal), Subquery(inicial), Value(True)))


def _grupos_disponibles(actor: Actor):
    if has_capability(actor, CAPACIDAD_CONSULTAR_PROPIAS) or visible_expenses(actor).filter(
        solicitante_id=actor.subject_id,
    ).exists():
        yield "Gastos · Solicitante", (
            TipoAviso.DECISION_SOLICITUD_GASTO,
            TipoAviso.PAGO_EXTERNO_REGISTRADO,
            TipoAviso.FACTURA_OBSERVADA_GASTO,
        )
    if puede_recibir_aviso_nuevo_gasto(actor):
        yield "Gastos · Cooperadora", (TipoAviso.NUEVA_SOLICITUD_GASTO,)

    if has_capability(actor, CAPACIDAD_FACTURACION_PROPIAS) or filtrar_solicitudes_visibles(
        actor,
    ).filter(tramite_base__solicitante_actor_id=str(actor.subject_id)).exists():
        yield "Facturación · Solicitante", tuple(
            tipo for tipo, fuente in FUENTES_FACTURACION.items() if not fuente.capacidades_operador
        )
    tipos_operador = tuple(
        tipo for tipo in FUENTES_FACTURACION if puede_recibir_aviso_operador(tipo, actor)
    )
    if tipos_operador:
        yield "Facturación · Cooperadora", tipos_operador


class PreferenciasAvisosForm(forms.Form):
    def __init__(self, *args, actor: Actor, **kwargs):
        super().__init__(*args, **kwargs)
        self.destinatario_id = actor.subject_id
        self.grupos = tuple(_grupos_disponibles(actor))
        tipos_disponibles = [tipo for _, tipos in self.grupos for tipo in tipos]
        if self.grupos and not self.is_bound:
            self.initial.update(
                PreferenciaAviso.objects.filter(
                    Q(destinatario__isnull=True) | Q(destinatario_id=self.destinatario_id),
                ).order_by(F("destinatario_id").asc(nulls_first=True))
                .values_list("tipo", "habilitado")
            )
        for tipo in tipos_disponibles:
            self.fields[tipo] = forms.BooleanField(label=tipo.label, required=False, initial=True)
        if tipos_disponibles:
            self.fields["eventos_presentados"] = forms.MultipleChoiceField(
                choices=TipoAviso.choices, widget=forms.MultipleHiddenInput,
                initial=tipos_disponibles,
            )

    def campos_por_grupo(self):
        return [
            (grupo, [self[tipo] for tipo in tipos]) for grupo, tipos in self.grupos
        ]

    def guardar(self) -> None:
        presentados = set(self.cleaned_data["eventos_presentados"])
        editables = presentados.intersection(self.fields)
        PreferenciaAviso.objects.bulk_create(
            [
                PreferenciaAviso(
                    destinatario_id=self.destinatario_id, tipo=tipo,
                    habilitado=self.cleaned_data[tipo],
                )
                for tipo in sorted(editables)
            ],
            update_conflicts=True, update_fields=["habilitado"],
            unique_fields=["destinatario", "tipo"],
        )
