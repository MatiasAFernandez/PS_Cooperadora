"""Bloqueos administrativos de nuevas solicitudes por cuenta y circuito."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from comunes.models import Circuito
from identidad.administracion_cuentas import (
    CAPACIDAD_ADMINISTRAR,
    bloquear_y_revalidar_administracion,
    validar_motivo_administrativo,
)
from identidad.models import AlcanceBloqueoPresentacion, CambioBloqueoPresentacion
from identidad.services import Actor, has_capability

MENSAJE_PRESENTACION_BLOQUEADA = (
    "La administración bloqueó las nuevas solicitudes de tu cuenta en este circuito."
)


class BloqueoPresentacionDesactualizado(ValidationError):
    pass


def presentacion_bloqueada(actor: Actor, circuito: Circuito) -> bool:
    if not settings.LOCAL_IDENTITY_ENABLED:
        return False
    alcance = (
        CambioBloqueoPresentacion.objects.filter(cuenta__user_id=actor.subject_id)
        .values_list("alcance", flat=True)
        .first()
    )
    return alcance in (circuito, AlcanceBloqueoPresentacion.AMBOS)


def exigir_presentacion_habilitada(actor: Actor, circuito: Circuito) -> None:
    """Serializa el alta con cambios administrativos dentro de la transacción del circuito."""
    if not settings.LOCAL_IDENTITY_ENABLED:
        return
    get_user_model().objects.select_for_update(no_key=True).get(pk=actor.subject_id)
    if presentacion_bloqueada(actor, circuito):
        raise ValidationError(MENSAJE_PRESENTACION_BLOQUEADA)


@transaction.atomic
def cambiar_bloqueo_presentacion(
    *, actor: Actor, cuenta_id: int, alcance: str, motivo: str, revision: int
) -> bool:
    if not settings.LOCAL_IDENTITY_ENABLED or not has_capability(actor, CAPACIDAD_ADMINISTRAR):
        raise PermissionDenied("No tenés permiso para gestionar bloqueos de presentación.")
    if alcance not in AlcanceBloqueoPresentacion.values:
        raise ValidationError("Seleccioná un alcance válido.")
    motivo = validar_motivo_administrativo(motivo)
    contexto = bloquear_y_revalidar_administracion(actor, cuenta_id)
    anterior = CambioBloqueoPresentacion.objects.filter(cuenta=contexto.target_cuenta).first()
    alcance_anterior = anterior.alcance if anterior else AlcanceBloqueoPresentacion.NINGUNO
    if alcance == alcance_anterior:
        return False
    if revision != (anterior.pk if anterior else 0):
        raise BloqueoPresentacionDesactualizado(
            "El bloqueo cambió mientras editabas. Recargá la pantalla antes de guardar."
        )
    CambioBloqueoPresentacion.objects.create(
        cuenta=contexto.target_cuenta, autor=contexto.actor_user, alcance=alcance, motivo=motivo
    )
    return True
