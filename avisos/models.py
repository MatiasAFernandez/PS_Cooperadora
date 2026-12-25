"""Modelos persistentes para avisos web internos."""

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.urls import reverse


class TipoAviso(models.TextChoices):
    """Tipos de aviso web soportados."""

    NUEVA_SOLICITUD_GASTO = "nueva_solicitud_gasto", "Nueva solicitud de gasto"
    DECISION_SOLICITUD_GASTO = "decision_solicitud_gasto", "Decisión sobre solicitud de gasto"
    PAGO_EXTERNO_REGISTRADO = "pago_externo_registrado", "Pago externo registrado"
    FACTURA_OBSERVADA_GASTO = "factura_observada_gasto", "Factura observada"
    SOLICITUD_GASTO_CORREGIDA = "solicitud_gasto_corregida", "Solicitud reenviada a revisión"
    RESPALDO_GASTO_INCORPORADO = "respaldo_gasto_incorporado", "Aportes de respaldo comercial"
    RECORDATORIO_MANUAL_GASTO = (
        "recordatorio_manual_gasto",
        "Recordatorio manual de acción pendiente",
    )
    SOLICITUD_FACTURACION_OBSERVADA = (
        "solicitud_facturacion_observada",
        "Solicitud de facturación observada",
    )
    FACTURA_REGISTRADA = "factura_registrada_facturacion", "Registro o modificación de factura"
    RESPALDO_FACTURA_ACTUALIZADO = (
        "respaldo_factura_actualizado", "Actualización del respaldo de una factura",
    )
    NUEVA_SOLICITUD_FACTURACION = "nueva_solicitud_facturacion", "Nueva solicitud de facturación"
    COBRO_INFORMADO = "cobro_informado_facturacion", "Cobro registrado por el solicitante"
    SOLICITUD_FACTURACION_CORREGIDA = (
        "solicitud_facturacion_corregida", "Solicitud corregida por el solicitante",
    )


TIPOS_GASTO_CON_ORIGEN = (
    TipoAviso.SOLICITUD_GASTO_CORREGIDA, TipoAviso.RESPALDO_GASTO_INCORPORADO,
)
TIPOS_ORIGEN_GASTO_TODOS = (
    *TIPOS_GASTO_CON_ORIGEN,
    TipoAviso.RECORDATORIO_MANUAL_GASTO,
)
TIPOS_FACTURACION_NUEVOS = (
    TipoAviso.FACTURA_REGISTRADA, TipoAviso.RESPALDO_FACTURA_ACTUALIZADO,
    TipoAviso.NUEVA_SOLICITUD_FACTURACION, TipoAviso.COBRO_INFORMADO,
    TipoAviso.SOLICITUD_FACTURACION_CORREGIDA,
)
TIPOS_FACTURACION = (TipoAviso.SOLICITUD_FACTURACION_OBSERVADA, *TIPOS_FACTURACION_NUEVOS)


class PreferenciaAviso(models.Model):
    """Preferencia por cuenta y evento. Sin destinatario conserva el valor inicial previo."""

    destinatario = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, db_index=False,
    )
    tipo = models.CharField(max_length=50, choices=TipoAviso.choices)
    habilitado = models.BooleanField(default=True)
    recibir_desde = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["destinatario", "tipo"],
                nulls_distinct=False,
                name="unique_preferencia_aviso_destinatario_tipo",
            ),
        ]


class Aviso(models.Model):
    """Aviso web persistente por destinatario para un evento de negocio."""

    destinatario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="avisos",
    )
    tipo = models.CharField(
        max_length=50,
        choices=TipoAviso.choices,
        default=TipoAviso.NUEVA_SOLICITUD_GASTO,
    )
    solicitud_id = models.PositiveBigIntegerField()
    decision_id = models.PositiveBigIntegerField(null=True, blank=True)
    evento_pago_id = models.PositiveBigIntegerField(null=True, blank=True)
    revision_documento_id = models.PositiveBigIntegerField(null=True, blank=True)
    evento_facturacion_id = models.PositiveBigIntegerField(null=True, blank=True)
    # El tipo determina la fuente de este identificador (evento, comprobante, cobro o respaldo).
    origen_facturacion_id = models.PositiveBigIntegerField(null=True, blank=True)
    # Identifica la subsanación o la versión documental según el tipo de aviso.
    origen_gasto_id = models.PositiveBigIntegerField(null=True, blank=True)
    creada_en = models.DateTimeField(auto_now_add=True)
    leida_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-creada_en", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["destinatario", "tipo", "solicitud_id"],
                condition=Q(
                    decision_id__isnull=True,
                    evento_pago_id__isnull=True,
                    revision_documento_id__isnull=True,
                    evento_facturacion_id__isnull=True,
                    origen_facturacion_id__isnull=True,
                    origen_gasto_id__isnull=True,
                ),
                name="unique_aviso_destinatario_tipo_solicitud",
            ),
            models.UniqueConstraint(
                fields=["destinatario", "tipo", "decision_id"],
                condition=Q(decision_id__isnull=False),
                name="unique_aviso_destinatario_tipo_decision",
            ),
            models.UniqueConstraint(
                fields=["destinatario", "tipo", "evento_pago_id"],
                condition=Q(evento_pago_id__isnull=False),
                name="unique_aviso_destinatario_tipo_evento_pago",
            ),
            models.UniqueConstraint(
                fields=["destinatario", "tipo", "revision_documento_id"],
                condition=Q(revision_documento_id__isnull=False),
                name="unique_aviso_destinatario_tipo_revision",
            ),
            models.UniqueConstraint(
                fields=["destinatario", "tipo", "evento_facturacion_id"],
                condition=Q(evento_facturacion_id__isnull=False),
                name="unique_aviso_destinatario_tipo_evento_fac",
            ),
            models.UniqueConstraint(
                fields=["destinatario", "tipo", "origen_facturacion_id"],
                condition=Q(origen_facturacion_id__isnull=False),
                name="unique_aviso_dest_tipo_origen_fac",
            ),
            models.UniqueConstraint(
                fields=["destinatario", "tipo", "origen_gasto_id"],
                condition=Q(origen_gasto_id__isnull=False),
                name="unique_aviso_dest_tipo_origen_gasto",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        tipo__in=TIPOS_ORIGEN_GASTO_TODOS,
                        origen_gasto_id__isnull=False,
                        decision_id__isnull=True,
                        evento_pago_id__isnull=True,
                        revision_documento_id__isnull=True,
                        evento_facturacion_id__isnull=True,
                    )
                    | (~Q(tipo__in=TIPOS_ORIGEN_GASTO_TODOS) & Q(origen_gasto_id__isnull=True))
                ),
                name="check_aviso_origen_gasto",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        tipo__in=TIPOS_FACTURACION_NUEVOS,
                        origen_facturacion_id__isnull=False,
                        decision_id__isnull=True,
                        evento_pago_id__isnull=True,
                        revision_documento_id__isnull=True,
                        evento_facturacion_id__isnull=True,
                    )
                    | (
                        ~Q(tipo__in=TIPOS_FACTURACION_NUEVOS)
                        & Q(origen_facturacion_id__isnull=True)
                    )
                ),
                name="check_aviso_origen_facturacion",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
                        decision_id__isnull=True,
                        evento_pago_id__isnull=True,
                        revision_documento_id__isnull=True,
                        evento_facturacion_id__isnull=True,
                    )
                    | Q(
                        tipo=TipoAviso.DECISION_SOLICITUD_GASTO,
                        decision_id__isnull=False,
                        evento_pago_id__isnull=True,
                        revision_documento_id__isnull=True,
                        evento_facturacion_id__isnull=True,
                    )
                    | Q(
                        tipo=TipoAviso.PAGO_EXTERNO_REGISTRADO,
                        decision_id__isnull=True,
                        evento_pago_id__isnull=False,
                        revision_documento_id__isnull=True,
                        evento_facturacion_id__isnull=True,
                    )
                    | Q(
                        tipo=TipoAviso.FACTURA_OBSERVADA_GASTO,
                        decision_id__isnull=True,
                        evento_pago_id__isnull=True,
                        revision_documento_id__isnull=False,
                        evento_facturacion_id__isnull=True,
                    )
                    | Q(
                        tipo=TipoAviso.SOLICITUD_FACTURACION_OBSERVADA,
                        decision_id__isnull=True,
                        evento_pago_id__isnull=True,
                        revision_documento_id__isnull=True,
                        evento_facturacion_id__isnull=False,
                    )
                    | Q(tipo__in=TIPOS_FACTURACION_NUEVOS)
                    | Q(tipo__in=TIPOS_ORIGEN_GASTO_TODOS)
                    | (
                        Q(revision_documento_id__isnull=True, evento_facturacion_id__isnull=True)
                        & ~Q(tipo__in=TipoAviso.values)
                    )
                ),
                name="check_aviso_tipo_fuente_coherente",
            ),
        ]
        indexes = [
            models.Index(
                fields=["destinatario", "leida_en", "creada_en"],
                name="idx_aviso_dest_leida_creada",
            ),
        ]

    def get_absolute_url(self) -> str:
        """Devuelve la ruta de servidor protegida para la solicitud asociada."""
        if self.tipo in TIPOS_FACTURACION:
            url = reverse("facturacion:detalle", kwargs={"numero": self.solicitud_id})
            if self.tipo == TipoAviso.SOLICITUD_FACTURACION_OBSERVADA:
                return f"{url}?observacion={self.evento_facturacion_id}#observacion-pendiente"
            return url
        url = reverse("gastos:detalle", kwargs={"pk": self.solicitud_id})
        if self.tipo in (TipoAviso.FACTURA_OBSERVADA_GASTO, TipoAviso.RESPALDO_GASTO_INCORPORADO):
            return f"{url}#respaldo-documental"
        if self.tipo == TipoAviso.RECORDATORIO_MANUAL_GASTO:
            ancla = getattr(self, "_ancla_recordatorio_manual", None)
            if ancla is None and self.origen_gasto_id is not None:
                from gastos.models import RecordatorioManualGasto
                from gastos.recordatorio_manual import ancla_para_motivo_recordatorio

                motivo = (
                    RecordatorioManualGasto.objects.filter(pk=self.origen_gasto_id)
                    .values_list("motivo_pendiente", flat=True)
                    .first()
                )
                ancla = ancla_para_motivo_recordatorio(motivo)
                self._ancla_recordatorio_manual = ancla
            return f"{url}{ancla or ''}"
        return url

    def __str__(self) -> str:
        if self.decision_id is not None:
            return (
                f"Aviso #{self.pk} ({self.tipo}) -> "
                f"solicitud #{self.solicitud_id} decisión #{self.decision_id}"
            )
        if self.evento_pago_id is not None:
            return (
                f"Aviso #{self.pk} ({self.tipo}) -> "
                f"solicitud #{self.solicitud_id} evento_pago #{self.evento_pago_id}"
            )
        if self.revision_documento_id is not None:
            return (
                f"Aviso #{self.pk} ({self.tipo}) -> "
                f"solicitud #{self.solicitud_id} revision_documento #{self.revision_documento_id}"
            )
        if self.evento_facturacion_id is not None:
            return (
                f"Aviso #{self.pk} ({self.tipo}) -> "
                f"solicitud #{self.solicitud_id} evento_facturacion #{self.evento_facturacion_id}"
            )
        return f"Aviso #{self.pk} ({self.tipo}) -> solicitud #{self.solicitud_id}"


class EstadoIntencionCorreo(models.TextChoices):
    """Estados operativos de una intención de envío de correo."""

    PENDIENTE = "pendiente", "Pendiente"
    EN_PROCESO = "en_proceso", "En proceso"
    ACEPTADO = "aceptado", "Aceptado por el servidor"
    FALLIDO = "fallido", "Fallido"
    OMITIDO = "omitido", "Omitido"
    INCIERTO = "incierto", "Incierto"


class IntencionCorreo(models.Model):
    """Intención de envío de correo electrónico vinculada uno a uno a un aviso web."""

    aviso = models.OneToOneField(
        Aviso,
        on_delete=models.CASCADE,
        related_name="intencion_correo",
    )
    estado = models.CharField(
        max_length=20,
        choices=EstadoIntencionCorreo.choices,
        default=EstadoIntencionCorreo.PENDIENTE,
    )
    intentos = models.PositiveIntegerField(default=0)
    creada_en = models.DateTimeField(auto_now_add=True)
    actualizada_en = models.DateTimeField(auto_now=True)
    ultimo_intento_en = models.DateTimeField(null=True, blank=True)
    aceptado_en = models.DateTimeField(null=True, blank=True)
    direccion_ultimo_intento = models.EmailField(max_length=254, blank=True, default="")
    codigo_resultado = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering = ["pk"]
        indexes = [
            models.Index(
                fields=["estado"],
                name="idx_intencion_correo_estado",
            ),
        ]

    def __str__(self) -> str:
        return f"IntencionCorreo #{self.pk} (aviso #{self.aviso_id}, {self.estado})"
