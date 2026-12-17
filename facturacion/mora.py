"""Bloqueo de nuevas solicitudes por facturas sin cobro registrado."""

from collections.abc import Mapping

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q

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


def configuracion_mora_facturacion() -> ConfiguracionMoraFacturacion:
    return (
        ConfiguracionMoraFacturacion.objects.filter(pk=1).first()
        or ConfiguracionMoraFacturacion(pk=1)
    )


def limite_mora_facturacion() -> int | None:
    return (
        ConfiguracionMoraFacturacion.objects.filter(pk=1, bloqueo_activo=True)
        .values_list("limite_solicitudes", flat=True)
        .first()
    )


@transaction.atomic
def cambiar_configuracion_mora_facturacion(actor, *, bloqueo_activo, limite_solicitudes):
    if not has_capability(actor, "gestion.configurar"):
        raise PermissionDenied
    configuracion, _ = ConfiguracionMoraFacturacion.objects.select_for_update().get_or_create(pk=1)
    anterior = configuracion.limite_solicitudes
    bloqueo_anterior = configuracion.bloqueo_activo
    if (bloqueo_anterior, anterior) != (bloqueo_activo, limite_solicitudes):
        configuracion.bloqueo_activo = bloqueo_activo
        configuracion.limite_solicitudes = limite_solicitudes
        configuracion.save(update_fields=["bloqueo_activo", "limite_solicitudes"])
        CambioLimiteMoraFacturacion.objects.create(
            autor_id=actor.subject_id,
            anterior=anterior,
            nuevo=limite_solicitudes,
            bloqueo_anterior=bloqueo_anterior,
            bloqueo_nuevo=bloqueo_activo,
        )


def _formatear_motivo_mora(limite: int, *, para_administracion: bool = False) -> str:
    if para_administracion:
        return (
            "La cuenta alcanzó el límite de solicitudes abiertas "
            f"con factura y sin cobros ({limite})."
        )
    return (
        f"Alcanzaste el límite de solicitudes abiertas con factura y sin cobros ({limite}). "
        "Registrá los cobros en tus trámites para volver a presentar."
    )


def motivo_bloqueo_por_mora(
    titular_id: int, permiso: PermisoPresentacion | None = None, *,
    para_administracion: bool = False,
) -> str | None:
    permiso = permiso or PermisoPresentacion()
    if permiso.cupo_restante:
        return None
    limite_vigente = limite_mora_facturacion()
    if limite_vigente is None:
        return None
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
    if pendientes[:limite_vigente].count() < limite_vigente:
        return None
    return _formatear_motivo_mora(limite_vigente, para_administracion=para_administracion)


def motivos_bloqueo_por_mora_en_lote(
    permisos_por_titular: Mapping[int, PermisoPresentacion],
    *,
    para_administracion: bool = False,
) -> dict[int, str | None]:
    """Evalúa mora de Facturación para múltiples titulares en O(1) consultas sin escrituras."""
    if not permisos_por_titular:
        return {}
    limite_vigente = limite_mora_facturacion()
    if limite_vigente is None:
        return dict.fromkeys(permisos_por_titular)
    sin_perdon: list[str] = []
    con_perdon: list[tuple[str, object]] = []
    for titular_id, permiso in permisos_por_titular.items():
        if permiso.cupo_restante:
            continue
        actor_id = str(titular_id)
        if permiso.perdon_desde is not None:
            con_perdon.append((actor_id, permiso.perdon_desde))
        else:
            sin_perdon.append(actor_id)

    conteos: dict[str, int] = {}
    if sin_perdon or con_perdon:
        filtro_titulares = Q()
        if sin_perdon:
            filtro_titulares |= Q(tramite_base__solicitante_actor_id__in=sin_perdon)
        for actor_id, desde in con_perdon:
            filtro_titulares |= Q(
                tramite_base__solicitante_actor_id=actor_id,
                fecha_presentacion__gt=desde,
            )
        facturas = ComprobanteExterno.objects.filter(
            solicitud_id=OuterRef("pk"), tipo=ComprobanteExterno.Tipo.FACTURA,
        )
        cobros = CobroExterno.objects.filter(solicitud_id=OuterRef("pk"))
        conteos = dict(
            SolicitudFacturacion.objects.filter(
                Exists(facturas),
                ~Exists(cobros),
                filtro_titulares,
                estado__in=(
                    EstadoSolicitudFacturacion.PRESENTADA,
                    EstadoSolicitudFacturacion.OBSERVADA,
                ),
            )
            .order_by()
            .values_list("tramite_base__solicitante_actor_id")
            .annotate(total=Count("pk"))
        )

    mensaje = _formatear_motivo_mora(limite_vigente, para_administracion=para_administracion)
    return {
        titular_id: (
            None
            if permiso.cupo_restante or conteos.get(str(titular_id), 0) < limite_vigente
            else mensaje
        )
        for titular_id, permiso in permisos_por_titular.items()
    }


def evaluar_mora_facturacion(actor, permiso):
    def evaluar(vigente):
        return motivo_bloqueo_por_mora(actor.subject_id, vigente)

    motivo = evaluar(permiso)
    observar_mora(actor, Circuito.FACTURACION, permiso, motivo, evaluar)
    return motivo


def observar_mora_facturacion(actor):
    return evaluar_mora_facturacion(actor, permiso_para_actor(actor, Circuito.FACTURACION))
