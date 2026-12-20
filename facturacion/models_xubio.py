"""Vínculo técnico inmutable entre un comprobante local y su transacción de Xubio (#253)."""

from django.conf import settings
from django.db import IntegrityError, models

from comunes.contracts import EventoHistorialDTO

from .integraciones.xubio import RECURSO_COMPROBANTE_VENTA


class EstadoPdfXubio(models.TextChoices):
    DESCARGADO = "DESCARGADO", "PDF descargado"
    OMITIDO = "OMITIDO", "Sin PDF (omitido)"
    PENDIENTE_REINTENTO = "PENDIENTE_REINTENTO", "PDF pendiente de reintento"


class VinculoComprobanteXubio(models.Model):
    """Asociación técnica única por empresa + recurso + transacción en Xubio."""

    EstadoPdf = EstadoPdfXubio

    comprobante = models.OneToOneField(
        "facturacion.ComprobanteExterno",
        on_delete=models.PROTECT,
        related_name="vinculo_xubio",
    )
    empresa_xubio_id = models.CharField(max_length=100)
    recurso_xubio = models.CharField(max_length=60, default=RECURSO_COMPROBANTE_VENTA)
    transaccion_id = models.PositiveBigIntegerField()
    external_id = models.CharField(max_length=120, blank=True, default="")
    cae = models.CharField(max_length=64, blank=True, default="")
    cae_vencimiento = models.DateField(null=True, blank=True)
    estado_pdf = models.CharField(max_length=30, choices=EstadoPdfXubio.choices)
    motivo_diferencia = models.TextField(blank=True, default="", max_length=2000)
    vigente = models.BooleanField(default=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    fecha_registro = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["fecha_registro", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["empresa_xubio_id", "recurso_xubio", "transaccion_id"],
                condition=models.Q(vigente=True),
                name="uq_xubio_vinculo_tecnico_vigente",
            ),
            models.CheckConstraint(
                condition=models.Q(empresa_xubio_id__regex=r"\S"),
                name="ck_xubio_vinculo_empresa_no_vacia",
            ),
            models.CheckConstraint(
                condition=models.Q(recurso_xubio__regex=r"\S"),
                name="ck_xubio_vinculo_recurso_no_vacio",
            ),
            models.CheckConstraint(
                condition=models.Q(transaccion_id__gte=1),
                name="ck_xubio_vinculo_transaccion_positiva",
            ),
            models.CheckConstraint(
                condition=models.Q(estado_pdf__in=EstadoPdfXubio.values),
                name="ck_xubio_vinculo_estado_pdf",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise IntegrityError("El vínculo técnico con Xubio es inmutable.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise IntegrityError("No se permite borrar un vínculo técnico con Xubio.")

    def como_historial(self) -> EventoHistorialDTO:
        partes = [
            f"{self.comprobante.identificacion}.",
            f"Transacción Xubio #{self.transaccion_id} ({self.empresa_xubio_id}).",
            f"Estado PDF: {self.get_estado_pdf_display()}.",
        ]
        if self.cae:
            cae_texto = f"CAE {self.cae}"
            if self.cae_vencimiento:
                cae_texto += f" (vto. {self.cae_vencimiento:%d/%m/%Y})"
            partes.append(f"{cae_texto}.")
        else:
            partes.append("Sin CAE (entorno de ensayo).")
        if self.motivo_diferencia:
            partes.append(f"Diferencia de importe: {self.motivo_diferencia}")
        return EventoHistorialDTO(
            evento_id=self.pk,
            tramite_ref=f"facturacion:{self.comprobante.solicitud_id}",
            tipo_evento="vinculo_xubio_registrado",
            actor_id=str(self.actor_id),
            fecha_hora=self.fecha_registro,
            estado_resultante=self.get_estado_pdf_display(),
            motivo_o_detalle=" ".join(partes),
        )
