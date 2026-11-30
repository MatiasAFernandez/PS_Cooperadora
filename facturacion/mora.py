"""Bloqueo de nuevas solicitudes por facturas sin cobro registrado."""

from django.db.models import Exists, OuterRef

from .models import (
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


def motivo_bloqueo_por_mora(titular_id: int) -> str | None:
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
    if pendientes[:limite].count() < limite:
        return None
    return (
        f"Alcanzaste el límite de solicitudes abiertas con factura y sin cobros ({limite}). "
        "Registrá los cobros en tus trámites para volver a presentar."
    )
