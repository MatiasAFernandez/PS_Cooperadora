"""Modelos para la gestión de cuentas e identidades locales."""

import uuid

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower

from comunes.models import Circuito


class CuentaLocal(models.Model):
    """Cuenta de usuario local para acceso sin proveedor externo."""

    class Estado(models.TextChoices):
        PENDIENTE = "PENDIENTE", "Pendiente"
        APROBADA = "APROBADA", "Aprobada"
        RECHAZADA = "RECHAZADA", "Rechazada"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="cuenta_local",
    )
    email = models.EmailField(max_length=254)
    nombre_completo = models.CharField(max_length=150)
    area_habitual = models.CharField(max_length=150, blank=True)
    cuit_cuil = models.CharField(max_length=20, blank=True)
    legajo = models.CharField(max_length=50, blank=True)
    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.PENDIENTE,
    )
    email_verificado_en = models.DateTimeField(null=True, blank=True)
    nonce_verificacion = models.UUIDField(default=uuid.uuid4)
    ultimo_envio = models.DateTimeField(null=True, blank=True)
    creada_en = models.DateTimeField(auto_now_add=True)
    decidida_en = models.DateTimeField(null=True, blank=True)
    decidida_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="altas_decididas",
    )
    motivo = models.TextField(max_length=2000, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("email"),
                name="unique_cuenta_local_lower_email",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.email} ({self.get_estado_display()})"


class AlcanceBloqueoPresentacion(models.TextChoices):
    NINGUNO = "NINGUNO", "Ningún circuito"
    GASTOS = Circuito.GASTO.value, "Solo Gastos"
    FACTURACION = Circuito.FACTURACION.value, "Solo Facturación"
    AMBOS = "AMBOS", "Gastos y Facturación"


class TipoCambioPermiso(models.TextChoices):
    ALCANCE = "ALCANCE", "Cambio de bloqueo manual"
    BLOQUEO = "BLOQUEO", "Bloqueo manual aplicado"
    RETIRO = "RETIRO", "Bloqueo manual retirado"
    CUPO = "CUPO", "Cupo concedido"
    FIN_CUPO = "FIN_CUPO", "Cupo agotado"
    PERDON = "PERDON", "Permiso indefinido concedido"
    MORA = "MORA", "Bloqueo automático aplicado"
    FIN_MORA = "FIN_MORA", "Bloqueo automático levantado"


class CambioBloqueoPresentacion(models.Model):
    """Historial de permisos de presentación de una cuenta local."""

    titular = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="cambios_de_presentacion",
    )
    autor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    alcance = models.CharField(max_length=20, choices=AlcanceBloqueoPresentacion.choices)
    tipo = models.CharField(
        max_length=12, choices=TipoCambioPermiso.choices, default=TipoCambioPermiso.ALCANCE,
    )
    cupo = models.PositiveIntegerField(null=True)
    motivo = models.TextField(max_length=2000)
    fecha = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-pk"]
        indexes = [
            models.Index(
                fields=["titular", "alcance", "tipo", "-id"],
                name="ident_bloq_tit_alc_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(alcance__in=AlcanceBloqueoPresentacion.values),
                name="identidad_alcance_bloqueo_valido",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(tipo="ALCANCE")
                    | models.Q(alcance__in=Circuito.values, tipo__in=TipoCambioPermiso.values)
                ),
                name="identidad_permiso_circuito_valido",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(tipo="CUPO", cupo__isnull=False, cupo__gt=0)
                    | (~models.Q(tipo="CUPO") & models.Q(cupo__isnull=True))
                ),
                name="identidad_permiso_cupo_valido",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(tipo__in=["MORA", "FIN_MORA", "FIN_CUPO"], autor__isnull=True)
                    | (
                        ~models.Q(tipo__in=["MORA", "FIN_MORA", "FIN_CUPO"])
                        & models.Q(autor__isnull=False)
                    )
                ),
                name="identidad_permiso_autor_valido",
            ),
        ]


class LimiteAcceso(models.Model):
    """Registro para limitación de tasa de operaciones sin infraestructura externa."""

    clave = models.CharField(max_length=64, unique=True)
    inicio = models.DateTimeField()
    intentos = models.PositiveIntegerField(default=1)

    def __str__(self) -> str:
        return f"LimiteAcceso({self.clave[:8]}...: {self.intentos})"


class CambioDatosCuentaLocal(models.Model):
    """Registro de cambios administrativos sobre datos básicos de una cuenta local."""

    cuenta = models.ForeignKey(
        CuentaLocal,
        on_delete=models.PROTECT,
        related_name="cambios_datos",
    )
    autor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="cambios_datos_realizados",
    )
    fecha = models.DateTimeField(auto_now_add=True)
    cambios = models.JSONField()

    class Meta:
        ordering = ["-fecha", "-pk"]

    def __str__(self) -> str:
        return f"CambioDatosCuentaLocal(cuenta={self.cuenta_id}, fecha={self.fecha})"


class CambioActividadCuentaLocal(models.Model):
    """Registro de desactivaciones y reactivaciones administrativas de una cuenta local."""

    cuenta = models.ForeignKey(
        CuentaLocal,
        on_delete=models.PROTECT,
        related_name="cambios_actividad",
    )
    autor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="cambios_actividad_realizados",
    )
    fecha = models.DateTimeField(auto_now_add=True)
    motivo = models.TextField(max_length=2000)
    actividad_anterior = models.BooleanField()
    actividad_nueva = models.BooleanField()

    class Meta:
        ordering = ["-fecha", "-pk"]

    def __str__(self) -> str:
        return (
            f"CambioActividadCuentaLocal(cuenta={self.cuenta_id}, "
            f"{self.actividad_anterior}->{self.actividad_nueva}, fecha={self.fecha})"
        )


class CambioPerfilesCuentaLocal(models.Model):
    """Registro de cambios administrativos sobre perfiles gestionados de una cuenta local."""

    cuenta = models.ForeignKey(
        CuentaLocal,
        on_delete=models.PROTECT,
        related_name="cambios_perfiles",
    )
    autor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="cambios_perfiles_realizados",
    )
    fecha = models.DateTimeField(auto_now_add=True)
    motivo = models.TextField(max_length=2000)
    perfiles_anteriores = models.JSONField()
    perfiles_nuevos = models.JSONField()

    class Meta:
        ordering = ["-fecha", "-pk"]

    def __str__(self) -> str:
        return f"CambioPerfilesCuentaLocal(cuenta={self.cuenta_id}, fecha={self.fecha})"


class InvitacionCuentaLocal(models.Model):
    """Metadatos y estado de envío de invitación administrativa para una cuenta local."""

    class EstadoEnvio(models.TextChoices):
        PENDIENTE = "PENDIENTE", "Pendiente"
        ENVIADA = "ENVIADA", "Enviada"
        ERROR = "ERROR", "Error"

    cuenta = models.OneToOneField(
        CuentaLocal,
        on_delete=models.PROTECT,
        related_name="invitacion_administrativa",
    )
    creada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="invitaciones_cuentas_creadas",
    )
    creada_en = models.DateTimeField(auto_now_add=True)
    aceptada_en = models.DateTimeField(null=True, blank=True)
    ultimo_intento_en = models.DateTimeField(null=True, blank=True)
    estado_envio = models.CharField(
        max_length=20,
        choices=EstadoEnvio.choices,
        default=EstadoEnvio.PENDIENTE,
    )

    def __str__(self) -> str:
        return f"InvitacionCuentaLocal(cuenta={self.cuenta_id}, estado={self.estado_envio})"


class DatosBancariosPersonales(models.Model):
    """Datos bancarios personales guardados voluntariamente por el usuario en Mi cuenta.

    Se utilizan únicamente como precarga editable en reintegros de gastos. No
    tienen clave foránea desde revisiones ni pagos: editarlos o eliminarlos
    nunca altera trámites históricos ya registrados.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="datos_bancarios_personales",
    )
    titular_nombre = models.CharField(max_length=200)
    identificacion = models.CharField(max_length=100)
    cbu_alias = models.CharField(max_length=128)
    correo_comprobante = models.CharField(max_length=254, blank=True, default="")
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Datos bancarios personales"
        verbose_name_plural = "Datos bancarios personales"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(titular_nombre="")
                & ~models.Q(titular_nombre__regex=r"^\s*$"),
                name="identidad_dbp_titular_no_vacio",
            ),
            models.CheckConstraint(
                condition=~models.Q(identificacion="")
                & ~models.Q(identificacion__regex=r"^\s*$"),
                name="identidad_dbp_identificacion_no_vacia",
            ),
            models.CheckConstraint(
                condition=~models.Q(cbu_alias="")
                & ~models.Q(cbu_alias__regex=r"^\s*$"),
                name="identidad_dbp_cbu_alias_no_vacio",
            ),
            models.CheckConstraint(
                condition=~models.Q(cbu_alias__iregex=r"^\s*frecuente\s*$"),
                name="identidad_dbp_cbu_alias_no_frecuente",
            ),
        ]

    def __str__(self) -> str:
        return f"DatosBancariosPersonales(user={self.user_id})"
