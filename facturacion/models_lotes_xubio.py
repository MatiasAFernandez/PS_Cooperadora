"""Modelos persistentes del Centro de Lotes Xubio (exportación Excel y futura vía API, #255)."""

from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import IntegrityError, models

from .validation import validar_cuit


class ModoLoteXubio(models.TextChoices):
    EXCEL = "EXCEL", "Exportación Excel"
    API = "API", "Emisión por API"


class EstadoLoteXubio(models.TextChoices):
    PENDIENTE_CONCILIACION = "PENDIENTE_CONCILIACION", "Pendiente de conciliación"
    CONCILIADO_PARCIAL = "CONCILIADO_PARCIAL", "Conciliado parcial"
    CONCILIADO = "CONCILIADO", "Conciliado"
    CANCELADO = "CANCELADO", "Cancelado"


class EstadoItemLoteXubio(models.TextChoices):
    PENDIENTE = "PENDIENTE", "Pendiente"
    CONCILIADO = "CONCILIADO", "Conciliado"
    ERROR_EMISION = "ERROR_EMISION", "Error de emisión"
    CANCELADO = "CANCELADO", "Cancelado"


class LoteExportacionXubio(models.Model):
    """Lote trazable de solicitudes preparadas para importar o emitir en Xubio."""

    Modo = ModoLoteXubio
    Estado = EstadoLoteXubio

    modo = models.CharField(
        max_length=16,
        choices=ModoLoteXubio.choices,
        default=ModoLoteXubio.EXCEL,
    )
    estado = models.CharField(
        max_length=32,
        choices=EstadoLoteXubio.choices,
        default=EstadoLoteXubio.PENDIENTE_CONCILIACION,
    )
    etiqueta = models.CharField(max_length=120, blank=True, default="")
    parametros_json = models.JSONField(default=dict)
    motivo_cancelacion = models.TextField(max_length=2000, blank=True, default="")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="lotes_xubio_creados",
    )
    fecha_creacion = models.DateTimeField(auto_now_add=True)
    actor_cancelacion = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="lotes_xubio_cancelados",
    )
    fecha_cancelacion = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-fecha_creacion", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(modo__in=ModoLoteXubio.values),
                name="ck_xubio_lote_modo_valido",
            ),
            models.CheckConstraint(
                condition=models.Q(estado__in=EstadoLoteXubio.values),
                name="ck_xubio_lote_estado_valido",
            ),
        ]

    @property
    def codigo_visible(self) -> str:
        if self.pk is None:
            return "LOTE-XUB-0000"
        return f"LOTE-XUB-{self.pk:04d}"

    def delete(self, *args, **kwargs):
        raise IntegrityError("No se permite borrar un lote de exportación Xubio.")

    def __str__(self) -> str:
        return self.codigo_visible


class ItemLoteExportacionXubio(models.Model):
    """Ítem individual de una solicitud incluida en un lote de Xubio, con bloqueo anti-duplicado."""

    Estado = EstadoItemLoteXubio

    lote = models.ForeignKey(
        LoteExportacionXubio,
        on_delete=models.PROTECT,
        related_name="items",
    )
    solicitud = models.ForeignKey(
        "facturacion.SolicitudFacturacion",
        on_delete=models.PROTECT,
        related_name="items_lote_xubio",
    )
    numero_control = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    marca_conciliacion = models.CharField(max_length=40)
    nombre_cliente_canonico = models.CharField(max_length=255)
    cuit_receptor = models.CharField(max_length=11, validators=[validar_cuit])
    condicion_iva_xubio = models.CharField(max_length=60)
    email_cliente = models.EmailField()
    producto_xubio = models.CharField(max_length=120)
    centro_costo_xubio = models.CharField(max_length=120, blank=True, default="")
    importe_exportado = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    detalle_exportado = models.TextField()
    estado = models.CharField(
        max_length=24,
        choices=EstadoItemLoteXubio.choices,
        default=EstadoItemLoteXubio.PENDIENTE,
    )
    comprobante = models.ForeignKey(
        "facturacion.ComprobanteExterno",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="items_lote_xubio",
    )
    detalle_error = models.TextField(blank=True, default="")
    motivo_cancelacion = models.TextField(max_length=2000, blank=True, default="")

    class Meta:
        ordering = ["numero_control", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["solicitud"],
                condition=models.Q(estado="PENDIENTE"),
                name="uq_xubio_item_lote_solicitud_pendiente",
            ),
            models.UniqueConstraint(
                fields=["lote", "solicitud"],
                name="uq_xubio_item_lote_solicitud_unica",
            ),
            models.UniqueConstraint(
                fields=["lote", "numero_control"],
                name="uq_xubio_item_lote_control_unico",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    importe_exportado__gte=Decimal("0.01"),
                    importe_exportado__lte=Decimal("9999999999.99"),
                ),
                name="ck_xubio_item_lote_importe_positivo",
            ),
            models.CheckConstraint(
                condition=models.Q(numero_control__gte=1),
                name="ck_xubio_item_lote_control_positivo",
            ),
            models.CheckConstraint(
                condition=models.Q(estado__in=EstadoItemLoteXubio.values),
                name="ck_xubio_item_lote_estado_valido",
            ),
        ]

    def delete(self, *args, **kwargs):
        raise IntegrityError("No se permite borrar un ítem de lote de exportación Xubio.")

    def __str__(self) -> str:
        return f"{self.lote.codigo_visible} #{self.numero_control} ({self.marca_conciliacion})"
