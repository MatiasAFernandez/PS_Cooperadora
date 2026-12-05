"""Consulta y edición de permisos por solicitante para Gestión."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, Value
from django.db.models.functions import Coalesce, Concat, NullIf, Trim

from comunes.models import Circuito
from facturacion.mora import motivo_bloqueo_por_mora
from gastos.services import verificar_deuda_documental_solicitante
from identidad.administracion_cuentas import CAPACIDAD_ADMINISTRAR, validar_motivo_administrativo
from identidad.bloqueos_presentacion import (
    GRUPOS_POR_CIRCUITO,
    BloqueoPresentacionDesactualizado,
    PermisoPresentacion,
    calcular_permiso,
    circuitos_solicitante,
    guardar_observacion_mora,
    observar_mora,
    revision_administrativa,
    ultimos_cambios,
)
from identidad.models import CambioBloqueoPresentacion
from identidad.models import TipoCambioPermiso as Tipo
from identidad.services import (
    CAPACIDAD_PERMISOS_SOLICITANTES,
    Actor,
    actor_para_usuario,
    has_capability,
)


def puede_gestionar_permisos(actor):
    return _gestiona_locales(actor) or _gestiona_demo(actor)


def _gestiona_locales(actor):
    return settings.LOCAL_IDENTITY_ENABLED and has_capability(actor, CAPACIDAD_ADMINISTRAR)


def _gestiona_demo(actor):
    return settings.DEMO_IDENTITY_ENABLED and has_capability(actor, CAPACIDAD_PERMISOS_SOLICITANTES)


def _filtro_solicitantes(actor, circuito=None):
    grupos = (
        GRUPOS_POR_CIRCUITO[Circuito(circuito)] if circuito
        else set().union(*GRUPOS_POR_CIRCUITO.values())
    )
    filtro = Q(pk__in=[])
    if _gestiona_locales(actor):
        filtro |= Q(cuenta_local__isnull=False, groups__name__in=grupos)
    if _gestiona_demo(actor):
        grupos_demo = [nombre for nombre in grupos if not nombre.startswith("local_")]
        filtro |= Q(cuenta_local__isnull=True, groups__name__in=grupos_demo)
    return filtro


def cuentas_solicitantes(actor, circuito=None):
    return (
        get_user_model().objects.filter(_filtro_solicitantes(actor, circuito))
        .select_related("cuenta_local").prefetch_related("groups")
        .annotate(
            nombre_visible=Coalesce(
                NullIf("cuenta_local__nombre_completo", Value("")),
                NullIf(Trim(Concat("first_name", Value(" "), "last_name")), Value("")),
                "username",
            ),
            correo_visible=Coalesce("cuenta_local__email", "email"),
        )
        .order_by("nombre_visible", "correo_visible", "pk").distinct()
    )


def circuitos_de_cuenta(cuenta):
    es_local = getattr(cuenta, "cuenta_local", None) is not None
    return circuitos_solicitante(
        grupo.name for grupo in cuenta.groups.all()
        if es_local or not grupo.name.startswith("local_")
    )


@dataclass(frozen=True)
class EstadoCircuito:
    circuito: Circuito
    permiso: PermisoPresentacion
    mora: str | None
    excepcion_urgencia_hasta: datetime | None = None

    @property
    def bloqueado(self):
        return self.permiso.manual_impide_presentar or bool(self.mora)


class AccionPermiso(StrEnum):
    BLOQUEAR = "bloquear"
    HABILITAR = "habilitar"


@dataclass(frozen=True)
class CambioPermiso:
    accion: AccionPermiso
    motivo: str = ""
    cupo: int | None = None


def _evaluar_circuito(titular_id, circuito, permiso):
    if circuito == Circuito.GASTO:
        resumen = verificar_deuda_documental_solicitante(
            Actor(titular_id, frozenset()), permiso=permiso,
        )
        return EstadoCircuito(
            circuito, permiso, resumen.motivo_bloqueo, resumen.excepcion_urgencia_hasta,
        )
    return EstadoCircuito(
        circuito, permiso, motivo_bloqueo_por_mora(titular_id, permiso, para_administracion=True),
    )


def estado_circuito(titular_id, circuito, cambios):
    permiso = calcular_permiso(titular_id, circuito, cambios)
    return _evaluar_circuito(titular_id, circuito, permiso)


def estados_cuenta(cuenta, cambios, *, registrar=False):
    estados = [
        estado_circuito(cuenta.pk, circuito, cambios)
        for circuito in circuitos_de_cuenta(cuenta)
    ]
    if registrar:
        titular = Actor(cuenta.pk, frozenset())
        for estado in estados:
            observar_mora(
                titular, estado.circuito, estado.permiso, estado.mora,
                lambda permiso, circuito=estado.circuito: _evaluar_circuito(
                    titular.subject_id, circuito, permiso,
                ).mora,
            )
    return estados


@transaction.atomic
def cambiar_permiso(*, actor, titular_id, revision, cambios_por_circuito):
    if not puede_gestionar_permisos(actor):
        raise PermissionDenied
    usuarios = get_user_model().objects
    # La presentación y los cambios de perfil usan este mismo bloqueo de User.
    bloqueados = {
        usuario.pk: usuario for usuario in usuarios.select_for_update(no_key=True)
        .filter(pk__in=(actor.subject_id, titular_id)).order_by("pk")
    }
    autor = bloqueados.get(actor.subject_id)
    titular = bloqueados.get(titular_id)
    actor_actual = actor_para_usuario(autor)
    if titular is None or not usuarios.filter(
        _filtro_solicitantes(actor_actual), pk=titular_id,
    ).exists():
        raise PermissionDenied
    if set(cambios_por_circuito) - set(circuitos_de_cuenta(titular)):
        raise ValidationError("Seleccioná un circuito del perfil solicitante de esta cuenta.")

    cambios = ultimos_cambios([titular_id])[titular_id]
    if revision != revision_administrativa(cambios):
        raise BloqueoPresentacionDesactualizado(
            "Los permisos cambiaron mientras editabas. Recargá la pantalla antes de guardar."
        )
    for circuito, edicion in cambios_por_circuito.items():
        circuito = Circuito(circuito)
        if edicion.accion not in (AccionPermiso.BLOQUEAR, AccionPermiso.HABILITAR):
            raise ValidationError("Seleccioná una acción válida.")
        motivo = edicion.motivo.strip()
        if motivo:
            motivo = validar_motivo_administrativo(motivo)
        estado = estado_circuito(titular_id, circuito, cambios)
        vigente = estado.permiso
        habilitar = edicion.accion == AccionPermiso.HABILITAR
        if habilitar != estado.bloqueado:
            raise BloqueoPresentacionDesactualizado(
                f"El permiso de {circuito.label} cambió. Recargá la pantalla antes de guardar."
            )
        eventos = []
        if not habilitar:
            eventos.append((Tipo.BLOQUEO, None))
        else:
            if vigente.bloqueo_manual:
                eventos.append((Tipo.RETIRO, None))
            if estado.mora:
                cupo = 1 if edicion.cupo is None else edicion.cupo
                if type(cupo) is not int or not 1 <= cupo <= 2_147_483_647:
                    raise ValidationError("Ingresá un número válido de solicitudes para el cupo.")
                eventos.append((Tipo.CUPO, cupo))
        guardar_observacion_mora(titular_id, circuito, vigente, estado.mora)
        for tipo, cupo in eventos:
            CambioBloqueoPresentacion.objects.create(
                titular_id=titular_id, autor=autor, alcance=circuito,
                tipo=tipo, motivo=motivo, cupo=cupo,
            )
    if cambios_por_circuito:
        cambios = ultimos_cambios([titular_id])[titular_id]
        for circuito in cambios_por_circuito:
            estado = estado_circuito(titular_id, Circuito(circuito), cambios)
            guardar_observacion_mora(titular_id, circuito, estado.permiso, estado.mora)
    return bool(cambios_por_circuito)
