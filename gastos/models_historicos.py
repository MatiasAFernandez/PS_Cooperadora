"""Datos analíticos de Gastos, independientes de los trámites operativos."""

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q

IMPORTE_MAXIMO = Decimal("9999999999.99")
IPC_MAXIMO = Decimal("9999999999.9999")


class LoteImportacionHistorica(models.Model):
    class Estado(models.TextChoices):
        ACTIVO = "activo", "Activo"
        ANULADO = "anulado", "Anulado"

    circuito = models.CharField(max_length=16, default="GASTO")
    nombre_archivo = models.CharField(max_length=255)
    sha256_archivo = models.CharField(max_length=64)
    estado = models.CharField(max_length=8, choices=Estado.choices, default=Estado.ACTIVO)
    fecha_minima = models.DateField()
    fecha_maxima = models.DateField()
    filas_leidas = models.PositiveIntegerField()
    filas_importadas = models.PositiveIntegerField()
    filas_duplicadas = models.PositiveIntegerField()
    filas_error = models.PositiveIntegerField()
    resumen_errores = models.JSONField(default=list, blank=True)
    importado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
    )
    importado_en = models.DateTimeField(auto_now_add=True)
    anulado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
    )
    anulado_en = models.DateTimeField(null=True, blank=True)
    reactivado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
    )
    reactivado_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["circuito", "sha256_archivo"],
                condition=Q(estado="activo"),
                name="gasto_historico_archivo_activo_unico",
            ),
            models.CheckConstraint(
                condition=Q(estado__in=["activo", "anulado"]),
                name="gasto_historico_estado_valido",
            ),
        ]


class RegistroGastoHistorico(models.Model):
    lote = models.ForeignKey(
        LoteImportacionHistorica, on_delete=models.CASCADE, related_name="registros"
    )
    huella_fila = models.CharField(max_length=64, db_index=True)
    fecha = models.DateField()
    anio = models.PositiveSmallIntegerField()
    mes = models.PositiveSmallIntegerField()
    importe_nominal = models.DecimalField(max_digits=14, decimal_places=2)
    centro_costo = models.ForeignKey(
        "gastos.CentroCosto",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    centro_costo_origen = models.CharField(max_length=200, blank=True)
    concepto_resumen = models.CharField(max_length=255, blank=True)
    estado_origen = models.CharField(max_length=64, blank=True)
    correo_solicitante = models.EmailField(blank=True, default="", db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["lote", "huella_fila"],
                name="gasto_historico_huella_lote_unica",
            ),
            models.CheckConstraint(
                condition=Q(mes__range=(1, 12), anio__range=(1, 9999)),
                name="gasto_historico_periodo_valido",
            ),
            models.CheckConstraint(
                condition=Q(importe_nominal__gt=0, importe_nominal__lte=IMPORTE_MAXIMO),
                name="gasto_historico_importe_valido",
            ),
        ]
        indexes = [
            models.Index(fields=["anio", "mes"], name="g_hist_periodo_idx"),
            models.Index(fields=["centro_costo", "anio", "mes"], name="g_hist_centro_periodo_idx"),
        ]


class IndiceIPCMensual(models.Model):
    anio = models.PositiveSmallIntegerField()
    mes = models.PositiveSmallIntegerField()
    indice_nivel = models.DecimalField(max_digits=14, decimal_places=4)
    variacion_mensual_pct = models.DecimalField(
        max_digits=8,
        decimal_places=4,
        null=True,
        blank=True,
    )
    fuente = models.CharField(max_length=120, default="INDEC Nivel General")
    actualizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
    )
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-anio", "-mes"]
        constraints = [
            models.UniqueConstraint(fields=["anio", "mes"], name="gasto_ipc_periodo_unico"),
            models.CheckConstraint(
                condition=Q(mes__range=(1, 12), anio__range=(1, 9999)),
                name="gasto_ipc_periodo_valido",
            ),
            models.CheckConstraint(
                condition=Q(indice_nivel__gt=0, indice_nivel__lte=IPC_MAXIMO),
                name="gasto_ipc_nivel_valido",
            ),
        ]
