"""Solicitudes históricas para el reporte de Facturación."""

from decimal import Decimal

from django.db import models
from django.db.models import Q

IMPORTE_MAXIMO = Decimal("9999999999.99")


class RegistroFacturacionHistorica(models.Model):
    lote = models.ForeignKey(
        "gastos.LoteImportacionHistorica", on_delete=models.CASCADE,
        related_name="registros_facturacion",
    )
    huella_fila = models.CharField(max_length=64, db_index=True)
    fecha_presentacion = models.DateField(db_index=True)
    importe_solicitado = models.DecimalField(max_digits=12, decimal_places=2)
    centro_costo = models.CharField(max_length=200, blank=True)
    correo_solicitante = models.EmailField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["lote", "huella_fila"], name="fact_historica_huella_lote_unica"
            ),
            models.CheckConstraint(
                condition=Q(importe_solicitado__gt=0),
                name="fact_historica_importe_positivo",
            ),
        ]
