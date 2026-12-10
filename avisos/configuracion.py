"""Preferencias de recepción por cuenta y tipo de aviso."""

from django import forms
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.db.models import F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from avisos.eventos_facturacion import FUENTES_FACTURACION, puede_recibir_aviso_operador
from avisos.eventos_gasto import puede_recibir_aviso_operativo_gasto
from avisos.models import TIPOS_GASTO_CON_ORIGEN, PreferenciaAviso, TipoAviso
from avisos.permisos import (
    CAPACIDAD_CONSULTAR_PROPIAS,
    CAPACIDAD_FACTURACION_PROPIAS,
    puede_acceder_avisos_gastos,
    puede_recibir_aviso_nuevo_gasto,
)
from facturacion.permissions import filtrar_solicitudes_visibles
from gastos.queries import visible_expenses
from identidad.services import Actor, has_capability

_FIRMA_PREFERENCIAS = "avisos.preferencias"


def destinatarios_habilitados(usuarios, tipo, fecha_evento):
    """Respeta la elección de cada cuenta y la fecha del hecho original."""
    preferencias = PreferenciaAviso.objects.filter(tipo=tipo)
    personal = preferencias.filter(destinatario_id=OuterRef("pk"))
    inicial = preferencias.filter(destinatario__isnull=True).values("habilitado")
    return usuarios.alias(
        recibir_desde=Subquery(personal.values("recibir_desde")),
    ).filter(
        Coalesce(Subquery(personal.values("habilitado")), Subquery(inicial), Value(True)),
        Q(recibir_desde__isnull=True) | Q(recibir_desde__lte=fecha_evento),
    )


def _grupos_disponibles(actor: Actor):
    if has_capability(actor, CAPACIDAD_CONSULTAR_PROPIAS) or visible_expenses(actor).filter(
        solicitante_id=actor.subject_id,
    ).exists():
        yield "Gastos · Solicitante", (
            TipoAviso.DECISION_SOLICITUD_GASTO,
            TipoAviso.PAGO_EXTERNO_REGISTRADO,
            TipoAviso.FACTURA_OBSERVADA_GASTO,
        )
    if puede_acceder_avisos_gastos(actor):
        tipos_operador_gasto = [
            tipo for tipo in TIPOS_GASTO_CON_ORIGEN
            if puede_recibir_aviso_operativo_gasto(tipo, actor)
        ]
        if puede_recibir_aviso_nuevo_gasto(actor):
            tipos_operador_gasto.insert(0, TipoAviso.NUEVA_SOLICITUD_GASTO)
        if tipos_operador_gasto:
            yield "Gastos · Cooperadora", tuple(tipos_operador_gasto)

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
        self.tipos_disponibles = tuple(tipo for _, tipos in self.grupos for tipo in tipos)
        for tipo in self.tipos_disponibles:
            self.fields[tipo] = forms.BooleanField(label=tipo.label, required=False, initial=True)
        if self.tipos_disponibles:
            self.fields["estado_preferencias"] = forms.CharField(
                required=False, widget=forms.HiddenInput,
            )
            if not self.is_bound:
                estado = self._preferencias_vigentes(self.tipos_disponibles)
                self.initial.update({tipo: habilitado for tipo, (habilitado, _) in estado.items()})
                self.initial["estado_preferencias"] = signing.dumps(
                    [self.destinatario_id, self._estado_formulario(estado)],
                    salt=_FIRMA_PREFERENCIAS,
                )

    def _preferencias_vigentes(self, tipos):
        estado = dict.fromkeys(tipos, (True, None))
        registros = PreferenciaAviso.objects.filter(
            Q(destinatario__isnull=True) | Q(destinatario_id=self.destinatario_id), tipo__in=tipos,
        ).order_by(F("destinatario_id").asc(nulls_first=True))
        for tipo, habilitado, desde in registros.values_list("tipo", "habilitado", "recibir_desde"):
            estado[tipo] = habilitado, desde
        return estado

    @staticmethod
    def _estado_formulario(estado):
        return {
            tipo: [habilitado, desde.isoformat() if desde else None]
            for tipo, (habilitado, desde) in estado.items()
        }

    def clean_estado_preferencias(self):
        firmado = self.cleaned_data["estado_preferencias"]
        if not firmado:
            return {}
        try:
            destinatario_id, estado = signing.loads(firmado, salt=_FIRMA_PREFERENCIAS)
        except signing.BadSignature as exc:
            raise forms.ValidationError("Estado de preferencias inválido.") from exc
        if destinatario_id != self.destinatario_id:
            raise forms.ValidationError("Estado de preferencias inválido.")
        return estado

    def campos_por_grupo(self):
        return [
            (grupo, [self[tipo] for tipo in tipos]) for grupo, tipos in self.grupos
        ]

    @transaction.atomic
    def guardar(self) -> bool:
        presentados = self.cleaned_data["estado_preferencias"]
        editables = sorted(presentados.keys() & set(self.tipos_disponibles))
        if not editables:
            return False
        # Serializar los guardados de una cuenta aunque todavía no tenga preferencias propias.
        get_user_model().objects.select_for_update().get(pk=self.destinatario_id)
        actuales = self._preferencias_vigentes(editables)
        if self._estado_formulario(actuales) != {tipo: presentados[tipo] for tipo in editables}:
            return False

        ahora = timezone.now()
        PreferenciaAviso.objects.bulk_create(
            [
                PreferenciaAviso(
                    destinatario_id=self.destinatario_id, tipo=tipo,
                    habilitado=self.cleaned_data[tipo],
                    recibir_desde=ahora if self.cleaned_data[tipo] and not habilitado else desde,
                )
                for tipo, (habilitado, desde) in actuales.items()
            ],
            update_conflicts=True, update_fields=["habilitado", "recibir_desde"],
            unique_fields=["destinatario", "tipo"],
        )
        return True
