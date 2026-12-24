"""Solicitudes y eventos inmutables del recorrido de presentación y corrección."""

import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import IntegrityError, models
from django.utils.functional import cached_property

from comunes.contracts import EventoHistorialDTO
from comunes.templatetags.formato_ars import ars

from .choices import MEDIOS_PAGO_EFECTIVOS, CondicionIVA, ModalidadCobro, ProductoServicio
from .models_cierre import ActualizacionRespaldo  # noqa: F401
from .models_cobros import CobroExterno, RectificacionCobro, VerificacionCobro  # noqa: F401
from .models_eventos import (  # noqa: F401
    CategoriaImporteEvento,
    EnlaceSeguimientoEvento,
    EnvioCorreoSeguimientoEvento,
    EstadoEnvioCorreoSeguimiento,
    EstadoEventoPublico,
    EventoPublicoFacturacion,
    ModoImporteEvento,
    MotivoEmisionEnlaceEvento,
)
from .models_historicos import RegistroFacturacionHistorica as RegistroFacturacionHistorica
from .models_lotes_xubio import (  # noqa: F401
    EstadoItemLoteXubio,
    EstadoLoteXubio,
    ItemLoteExportacionXubio,
    LoteExportacionXubio,
    ModoLoteXubio,
)
from .models_xubio import VinculoComprobanteXubio  # noqa: F401
from .validation import validar_cuit


class EstadoSolicitudFacturacion(models.TextChoices):
    BORRADOR_TECNICO = "BORRADOR_TECNICO", "Borrador técnico"
    PRESENTADA = "PRESENTADA", "Presentada"
    OBSERVADA = "OBSERVADA", "Observada"
    CERRADA = "CERRADA", "Cerrada"
    ANULADA = "ANULADA", "Anulada"


class ConfiguracionMoraFacturacion(models.Model):
    LIMITE_PREDETERMINADO = 3

    bloqueo_activo = models.BooleanField(default=False)
    limite_solicitudes = models.PositiveIntegerField(
        default=LIMITE_PREDETERMINADO, validators=[MinValueValidator(1)],
    )

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name="facturacion_mora_config_unica"),
            models.CheckConstraint(
                condition=models.Q(limite_solicitudes__gte=1),
                name="facturacion_mora_limite_positivo",
            ),
        ]


class CambioLimiteMoraFacturacion(models.Model):
    autor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    anterior = models.PositiveIntegerField()
    nuevo = models.PositiveIntegerField()
    bloqueo_anterior = models.BooleanField(default=True)
    bloqueo_nuevo = models.BooleanField(default=True)
    fecha = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-pk"]


class SolicitudQuerySet(models.QuerySet):
    def operativas(self):
        return self.exclude(estado=EstadoSolicitudFacturacion.BORRADOR_TECNICO)

    def con_numero_solicitante(self):
        anteriores = self.model.objects.operativas().filter(
            tramite_base__solicitante_actor_id=models.OuterRef("tramite_base__solicitante_actor_id"),
            pk__lte=models.OuterRef("pk"),
        ).order_by().values("tramite_base__solicitante_actor_id").annotate(
            total=models.Count("pk")
        ).values("total")
        return self.annotate(_numero_solicitante=models.Subquery(anteriores))


class SolicitudFacturacion(models.Model):
    tramite_base = models.OneToOneField(
        "comunes.TramiteBase", on_delete=models.PROTECT, related_name="solicitud_facturacion"
    )
    estado = models.CharField(
        max_length=40, choices=EstadoSolicitudFacturacion.choices, default="BORRADOR_TECNICO"
    )
    version_concurrencia = models.PositiveIntegerField(default=1)
    clave_idempotencia = models.UUIDField(default=uuid.uuid4, editable=False)
    correo_solicitante = models.EmailField(blank=True, editable=False)
    fecha_presentacion = models.DateTimeField(null=True, blank=True, editable=False)
    presento_comprobante_pago = models.BooleanField(null=True, blank=True)
    nombre_solicitante = models.CharField(max_length=200, blank=True)
    cuit_receptor = models.CharField(max_length=11, blank=True, validators=[validar_cuit])
    nombre_receptor = models.CharField(max_length=255, blank=True)
    condicion_iva = models.CharField(max_length=30, choices=CondicionIVA.choices, blank=True)
    email_envio_factura = models.EmailField(blank=True)
    detalle_factura = models.TextField(blank=True)
    importe_factura = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    producto_servicio = models.CharField(
        max_length=60, choices=ProductoServicio.choices, blank=True
    )
    modalidad_cobro = models.CharField(max_length=30, choices=ModalidadCobro.choices, blank=True)
    observaciones = models.TextField(blank=True)
    fecha_operacion_declarada = models.DateField(null=True, blank=True)
    numero_operacion_declarado = models.CharField(max_length=100, blank=True)
    importe_operacion_declarado = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    documento_comprobante_inicial = models.ForeignKey(
        "documentos.Documento", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    evento_publico = models.ForeignKey(
        EventoPublicoFacturacion,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="solicitudes",
    )
    observacion_vigente = models.TextField(blank=True)

    objects = SolicitudQuerySet.as_manager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(estado="BORRADOR_TECNICO")
                | (
                    models.Q(fecha_presentacion__isnull=False)
                    & models.Q(presento_comprobante_pago__isnull=False)
                    & models.Q(importe_factura__isnull=False, importe_factura__gte=Decimal("0.01"))
                    & ~models.Q(correo_solicitante="")
                    & ~models.Q(nombre_solicitante="")
                    & ~models.Q(cuit_receptor="")
                    & ~models.Q(nombre_receptor="")
                    & ~models.Q(condicion_iva="")
                    & ~models.Q(email_envio_factura="")
                    & ~models.Q(detalle_factura="")
                    & ~models.Q(producto_servicio="")
                    & ~models.Q(modalidad_cobro="")
                ),
                name="ck_fac_datos_operativos",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(estado="BORRADOR_TECNICO")
                    | ~models.Q(
                        presento_comprobante_pago=True,
                        modalidad_cobro__in=(
                            "MERCADO_PAGO",
                            "BNA_COMUN",
                            "BNA_UVT",
                            "NBCH",
                        ),
                    )
                    | (
                        models.Q(fecha_operacion_declarada__isnull=False)
                        & ~models.Q(numero_operacion_declarado="")
                        & models.Q(documento_comprobante_inicial__isnull=False)
                    )
                ),
                name="ck_fac_respaldo_d01",
            ),
            models.CheckConstraint(
                condition=models.Q(importe_operacion_declarado__isnull=True)
                | models.Q(importe_operacion_declarado__gte=Decimal("0.01")),
                name="ck_fac_importe_operacion_declarado_positivo",
            ),
            models.UniqueConstraint(
                fields=["clave_idempotencia"], name="uq_facturacion_clave_idempotencia"
            ),
            models.CheckConstraint(
                condition=models.Q(version_concurrencia__gt=0), name="ck_fac_version_positiva"
            ),
            models.CheckConstraint(
                condition=models.Q(estado__in=EstadoSolicitudFacturacion.values),
                name="ck_fac_estado_conocido",
            ),
        ]

    @property
    def centro_costo(self):
        return self.tramite_base.centro_costo_codigo

    @cached_property
    def numero_solicitante(self):
        if "_numero_solicitante" in self.__dict__:
            return self._numero_solicitante
        return type(self).objects.operativas().filter(
            tramite_base__solicitante_actor_id=self.tramite_base.solicitante_actor_id,
            pk__lte=self.pk,
        ).count()

    @property
    def estado_seguimiento(self):
        from .seguimiento import estado_visible

        return estado_visible(self)

    def clean(self):
        if self.estado == EstadoSolicitudFacturacion.BORRADOR_TECNICO:
            return
        errors = {}
        for field in (
            "correo_solicitante",
            "fecha_presentacion",
            "nombre_solicitante",
            "cuit_receptor",
            "nombre_receptor",
            "condicion_iva",
            "email_envio_factura",
            "detalle_factura",
            "producto_servicio",
            "modalidad_cobro",
        ):
            value = getattr(self, field)
            if value is None or (isinstance(value, str) and not value.strip()):
                errors[field] = "Este campo es obligatorio."
        if type(self.presento_comprobante_pago) is not bool:
            errors["presento_comprobante_pago"] = "Seleccioná Sí o No."
        if self.presento_comprobante_pago:
            if self.modalidad_cobro not in MEDIOS_PAGO_EFECTIVOS:
                errors["modalidad_cobro"] = (
                    "Si ya realizaste el pago, elegí un medio de cobro efectivo "
                    "(no Cuenta corriente)."
                )
            for field in (
                "fecha_operacion_declarada",
                "numero_operacion_declarado",
                "importe_operacion_declarado",
                "documento_comprobante_inicial",
            ):
                value = getattr(self, field)
                if value is None or (isinstance(value, str) and not value.strip()):
                    errors[field] = "Este dato es obligatorio al declarar un pago."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            previo = type(self).objects.filter(pk=self.pk).values_list("tramite_base_id", flat=True)
            if previo.exists() and previo.get() != self.tramite_base_id:
                raise IntegrityError("La cabecera de la solicitud es inmutable.")
        super().save(*args, **kwargs)


class EventoFacturacion(models.Model):
    """Registro append-only; los servicios funcionales validan las transiciones."""

    solicitud = models.ForeignKey(
        SolicitudFacturacion, on_delete=models.PROTECT, related_name="eventos"
    )
    tipo_evento = models.CharField(max_length=40)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )
    fecha_hora = models.DateTimeField(auto_now_add=True)
    estado_resultante = models.CharField(max_length=40)
    motivo_o_detalle = models.TextField(blank=True)
    snapshot_datos = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["fecha_hora", "id"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise IntegrityError("No se permite modificar un evento de facturación.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise IntegrityError("No se permite borrar un evento de facturación.")

    def como_historial(self) -> EventoHistorialDTO:
        return EventoHistorialDTO(
            evento_id=self.pk,
            tramite_ref=str(self.solicitud.tramite_base.referencia),
            tipo_evento=self.tipo_evento,
            actor_id="" if self.actor_id is None else str(self.actor_id),
            fecha_hora=self.fecha_hora,
            estado_resultante=self.estado_resultante,
            motivo_o_detalle=self.motivo_o_detalle,
        )


class ComprobanteVigenteManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(sustituido=False)


class ComprobanteExterno(models.Model):
    """Registro inmutable de un comprobante ya emitido; es su propio hecho auditable."""

    class Tipo(models.TextChoices):
        FACTURA = "FACTURA", "Factura"
        CREDITO = "NOTA_CREDITO", "Nota de crédito"
        DEBITO = "NOTA_DEBITO", "Nota de débito"

    solicitud = models.ForeignKey(
        SolicitudFacturacion, on_delete=models.PROTECT, related_name="comprobantes"
    )
    tipo = models.CharField(max_length=16, choices=Tipo.choices)
    cuit_emisor = models.CharField(max_length=11, validators=[validar_cuit])
    letra = models.CharField(max_length=1)
    punto_venta = models.PositiveIntegerField()
    numero = models.PositiveIntegerField()
    fecha_emision = models.DateField()
    importe = models.DecimalField(max_digits=12, decimal_places=2)
    procedencia = models.CharField(
        max_length=30,
        default="EXTERNO_XUBIO",
        choices=[("EXTERNO_XUBIO", "Xubio"), ("EXTERNO_OTRO", "Otro")],
    )
    origen_aclaracion = models.CharField(max_length=200, blank=True, default="", db_default="")
    factura_origen = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="notas"
    )
    documento = models.OneToOneField(
        "documentos.Documento", on_delete=models.PROTECT, null=True, blank=True
    )
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    fecha_registro = models.DateTimeField(auto_now_add=True)
    sustituido = models.BooleanField(default=False, editable=False)
    reemplaza = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="correccion"
    )
    motivo_correccion = models.TextField(blank=True, max_length=2000)
    objects = ComprobanteVigenteManager()
    todos = models.Manager()

    class Meta:
        ordering = ["fecha_registro", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(procedencia="EXTERNO_XUBIO", origen_aclaracion="")
                | models.Q(procedencia="EXTERNO_OTRO", origen_aclaracion__regex=r"\S"),
                name="ck_comprobante_procedencia",
            ),
            models.UniqueConstraint(
                fields=["cuit_emisor", "tipo", "letra", "punto_venta", "numero"],
                condition=models.Q(sustituido=False),
                name="uq_comprobante_identidad_externa",
            ),
            models.UniqueConstraint(
                fields=["solicitud"],
                condition=models.Q(tipo="FACTURA", sustituido=False),
                name="uq_una_factura_por_solicitud",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    importe__gte=Decimal("0.01"), importe__lte=Decimal("9999999999.99")
                ),
                name="ck_comprobante_importe",
            ),
            models.CheckConstraint(
                condition=models.Q(punto_venta__gte=1, punto_venta__lte=99999),
                name="ck_comprobante_punto_venta",
            ),
            models.CheckConstraint(
                condition=models.Q(numero__gte=1, numero__lte=99999999),
                name="ck_comprobante_numero",
            ),
            models.CheckConstraint(
                condition=models.Q(tipo="FACTURA", factura_origen__isnull=True)
                | models.Q(tipo__in=["NOTA_CREDITO", "NOTA_DEBITO"], factura_origen__isnull=False),
                name="ck_comprobante_origen",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise IntegrityError("El comprobante registrado es inmutable.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise IntegrityError("El comprobante registrado es inmutable.")

    @property
    def identificacion(self):
        return f"{self.get_tipo_display()} {self.letra} {self.punto_venta:05d}-{self.numero:08d}"

    @property
    def origen_mostrado(self):
        return "Xubio" if self.procedencia == "EXTERNO_XUBIO" else f"Otro: {self.origen_aclaracion}"

    def como_historial(self):
        return EventoHistorialDTO(
            evento_id=self.pk,
            tramite_ref=f"facturacion:{self.solicitud_id}",
            tipo_evento=(
                "comprobante_externo_corregido" if self.reemplaza_id
                else "comprobante_externo_registrado"
            ),
            actor_id=str(self.actor_id),
            fecha_hora=self.fecha_registro,
            estado_resultante="REGISTRADO",
            motivo_o_detalle=(
                f"{self.identificacion}. Emisor: {self.cuit_emisor}. "
                f"Emisión: {self.fecha_emision:%d/%m/%Y}. Importe: {ars(self.importe)}. "
                f"Origen: {self.origen_mostrado}. {self.motivo_correccion}"
            ),
        )


class HechoCorreo(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    fecha_registro = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise IntegrityError("El hecho de correo es inmutable.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise IntegrityError("El hecho de correo es inmutable.")


class EnvioComprobante(HechoCorreo):
    class Canal(models.TextChoices):
        EXTERNO_DECLARADO = "EXTERNO_DECLARADO", "Envío externo informado"
        PLATAFORMA_EMAIL = "PLATAFORMA_EMAIL", "Enviado por correo desde la plataforma"

    class Estado(models.TextChoices):
        ENVIADO = "ENVIADO", "Enviado"
        FALLIDO = "FALLIDO", "Fallido"

    comprobante = models.ForeignKey(
        ComprobanteExterno, on_delete=models.PROTECT, related_name="envios"
    )
    destinatario = models.EmailField()
    fecha_envio = models.DateField()
    canal = models.CharField(
        max_length=20,
        choices=Canal.choices,
        default=Canal.EXTERNO_DECLARADO,
    )
    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.ENVIADO,
    )
    documento = models.ForeignKey(
        "documentos.Documento",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="envios_comprobante_facturacion",
    )
    nota_adicional = models.CharField(max_length=500, blank=True, default="")
    detalle_error = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        indexes = [
            models.Index(
                fields=["comprobante", "-fecha_registro"],
                name="fac_envio_comp_fecha_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(canal__in=("EXTERNO_DECLARADO", "PLATAFORMA_EMAIL")),
                name="ck_fac_envio_canal_conocido",
            ),
            models.CheckConstraint(
                condition=models.Q(estado__in=("ENVIADO", "FALLIDO")),
                name="ck_fac_envio_estado_conocido",
            ),
            models.CheckConstraint(
                condition=~models.Q(canal="EXTERNO_DECLARADO", estado="FALLIDO"),
                name="ck_fac_envio_externo_no_fallido",
            ),
        ]

    def como_historial(self):
        if self.canal == self.Canal.PLATAFORMA_EMAIL:
            if self.estado == self.Estado.FALLIDO:
                detalle = (
                    f"{self.comprobante.identificacion}. Intento fallido de envío por correo "
                    f"a {self.destinatario}."
                )
                if self.detalle_error:
                    detalle = f"{detalle} {self.detalle_error}"
                return EventoHistorialDTO(
                    evento_id=self.pk,
                    tramite_ref=f"facturacion:{self.comprobante.solicitud_id}",
                    tipo_evento="envio_correo_fallido",
                    actor_id=str(self.actor_id),
                    fecha_hora=self.fecha_registro,
                    estado_resultante="ENVIO_FALLIDO",
                    motivo_o_detalle=detalle,
                )
            return EventoHistorialDTO(
                evento_id=self.pk,
                tramite_ref=f"facturacion:{self.comprobante.solicitud_id}",
                tipo_evento="envio_correo_plataforma",
                actor_id=str(self.actor_id),
                fecha_hora=self.fecha_registro,
                estado_resultante="ENVIO_PLATAFORMA",
                motivo_o_detalle=(
                    f"{self.comprobante.identificacion}. Enviado por correo desde la plataforma "
                    f"con PDF adjunto el {self.fecha_envio:%d/%m/%Y} a {self.destinatario}."
                ),
            )
        return EventoHistorialDTO(
            evento_id=self.pk, tramite_ref=f"facturacion:{self.comprobante.solicitud_id}",
            tipo_evento="envio_informado", actor_id=str(self.actor_id),
            fecha_hora=self.fecha_registro, estado_resultante="ENVIO_INFORMADO",
            motivo_o_detalle=(f"{self.comprobante.identificacion}. Envío informado: "
                              f"{self.fecha_envio:%d/%m/%Y} a {self.destinatario}."),
        )


class ConfirmacionRecepcion(HechoCorreo):
    envio = models.OneToOneField(
        EnvioComprobante, on_delete=models.PROTECT, related_name="confirmacion"
    )

    def como_historial(self):
        return EventoHistorialDTO(
            evento_id=self.pk, tramite_ref=f"facturacion:{self.envio.comprobante.solicitud_id}",
            tipo_evento="recepcion_confirmada", actor_id=str(self.actor_id),
            fecha_hora=self.fecha_registro, estado_resultante="RECEPCION_CONFIRMADA",
            motivo_o_detalle=(
                f"El solicitante confirmó recibir {self.envio.comprobante.identificacion}."
            ),
        )
