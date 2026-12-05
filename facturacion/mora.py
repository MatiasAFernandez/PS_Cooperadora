"""Bloqueo de nuevas solicitudes por facturas sin cobro registrado."""

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Exists, OuterRef

from comunes.models import Circuito
from identidad.bloqueos_presentacion import (
    PermisoPresentacion,
    observar_mora,
    permiso_para_actor,
)
from identidad.services import has_capability

from .models import (
    CambioLimiteMoraFacturacion,
    CobroExterno,
    ComprobanteExterno,
    ConfiguracionMoraFacturacion,
    EstadoSolicitudFacturacion,
    SolicitudFacturacion,
)


def limite_mora_facturacion() -> int:
    return (
        ConfiguracionMoraFacturacion.objects.filter(pk=1)
        .values_list("limite_solicitudes", flat=True)
        .first()
        or ConfiguracionMoraFacturacion.LIMITE_PREDETERMINADO
    )


@transaction.atomic
def cambiar_limite_mora_facturacion(actor, limite):
    if not has_capability(actor, "gestion.configurar"):
        raise PermissionDenied
    configuracion, _ = ConfiguracionMoraFacturacion.objects.select_for_update().get_or_create(pk=1)
    anterior = configuracion.limite_solicitudes
    if anterior != limite:
        configuracion.limite_solicitudes = limite
        configuracion.save(update_fields=["limite_solicitudes"])
        CambioLimiteMoraFacturacion.objects.create(
            autor_id=actor.subject_id, anterior=anterior, nuevo=limite,
        )


def motivo_bloqueo_por_mora(
    titular_id: int, permiso: PermisoPresentacion | None = None, *,
    para_administracion: bool = False,
) -> str | None:
    permiso = permiso or PermisoPresentacion()
    if permiso.cupo_restante:
        return None
    limite = limite_mora_facturacion()
    facturas = ComprobanteExterno.objects.filter(
        solicitud_id=OuterRef("pk"), tipo=ComprobanteExterno.Tipo.FACTURA,
    )
    cobros = CobroExterno.objects.filter(solicitud_id=OuterRef("pk"))
    pendientes = SolicitudFacturacion.objects.filter(
        Exists(facturas),
        ~Exists(cobros),
        tramite_base__solicitante_actor_id=str(titular_id),
        estado__in=(EstadoSolicitudFacturacion.PRESENTADA, EstadoSolicitudFacturacion.OBSERVADA),
    ).order_by()
    if permiso.perdon_desde:
        pendientes = pendientes.filter(fecha_presentacion__gt=permiso.perdon_desde)
    if pendientes[:limite].count() < limite:
        return None
    if para_administracion:
        return (
            "La cuenta alcanzó el límite de solicitudes abiertas "
            f"con factura y sin cobros ({limite})."
        )
    return (
        f"Alcanzaste el límite de solicitudes abiertas con factura y sin cobros ({limite}). "
        "Registrá los cobros en tus trámites para volver a presentar."
    )


def evaluar_mora_facturacion(actor, permiso):
    def evaluar(vigente):
        return motivo_bloqueo_por_mora(actor.subject_id, vigente)

    motivo = evaluar(permiso)
    observar_mora(actor, Circuito.FACTURACION, permiso, motivo, evaluar)
    return motivo


def observar_mora_facturacion(actor):
    return evaluar_mora_facturacion(actor, permiso_para_actor(actor, Circuito.FACTURACION))
