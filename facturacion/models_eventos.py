"""Modelos persistentes de Eventos / Congresos públicos de facturación (#289)."""

from decimal import Decimal

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models

from .choices import CentroCosto, ProductoServicio


class EstadoEventoPublico(models.TextChoices):
    BORRADOR = "BORRADOR", "Borrador"
    ACTIVO = "ACTIVO", "Activo"
    CERRADO = "CERRADO", "Cerrado"


class ModoImporteEvento(models.TextChoices):
    FIJO = "FIJO", "Importe fijo"
    CATEGORIAS = "CATEGORIAS", "Categorías predefinidas"
    LIBRE = "LIBRE", "Importe libre"


class EventoPublicoFacturacion(models.Model):
    """Evento o congreso configurado por Cooperadora para futuras solicitudes públicas."""

    Estado = EstadoEventoPublico
    ModoImporte = ModoImporteEvento

    nombre = models.CharField(max_length=160)
    slug = models.SlugField(max_length=120, unique=True)
    descripcion = models.TextField(blank=True, default="")
    estado = models.CharField(
        max_length=16,
        choices=EstadoEventoPublico.choices,
        default=EstadoEventoPublico.BORRADOR,
    )
    fecha_inicio = models.DateField(null=True, blank=True)
    fecha_fin = models.DateField(null=True, blank=True)
    codigo_acceso_hash = models.CharField(max_length=255, blank=True, default="")
    centro_costo_defecto = models.CharField(
        max_length=40,
        choices=CentroCosto.choices,
        blank=True,
        default="",
    )
    producto_servicio_defecto = models.CharField(
        max_length=60,
        choices=ProductoServicio.choices,
        blank=True,
        default="",
    )
    prefijo_detalle = models.CharField(max_length=120, blank=True, default="")
    modo_importe = models.CharField(
        max_length=16,
        choices=ModoImporteEvento.choices,
        default=ModoImporteEvento.LIBRE,
    )
    importe_fijo = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    comprobante_pago_obligatorio = models.BooleanField(default=False)
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="eventos_facturacion_creados",
    )
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-creado_en", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(nombre=""),
                name="ck_fac_evento_nombre_no_vacio",
            ),
            models.CheckConstraint(
                condition=~models.Q(slug=""),
                name="ck_fac_evento_slug_no_vacio",
            ),
            models.CheckConstraint(
                condition=models.Q(estado__in=EstadoEventoPublico.values),
                name="ck_fac_evento_estado_valido",
            ),
            models.CheckConstraint(
                condition=models.Q(modo_importe__in=ModoImporteEvento.values),
                name="ck_fac_evento_modo_importe_valido",
            ),
            models.CheckConstraint(
                condition=models.Q(importe_fijo__isnull=True)
                | models.Q(
                    importe_fijo__gte=Decimal("0.01"),
                    importe_fijo__lte=Decimal("9999999999.99"),
                ),
                name="ck_fac_evento_importe_fijo_positivo",
            ),
            models.CheckConstraint(
                condition=~models.Q(estado="ACTIVO", modo_importe="FIJO")
                | models.Q(importe_fijo__isnull=False, importe_fijo__gte=Decimal("0.01")),
                name="ck_fac_evento_activo_fijo_requiere_importe",
            ),
            models.CheckConstraint(
                condition=models.Q(fecha_inicio__isnull=True)
                | models.Q(fecha_fin__isnull=True)
                | models.Q(fecha_fin__gte=models.F("fecha_inicio")),
                name="ck_fac_evento_fechas_coherentes",
            ),
            models.CheckConstraint(
                condition=models.Q(centro_costo_defecto="")
                | models.Q(centro_costo_defecto__in=CentroCosto.values),
                name="ck_fac_evento_centro_costo_valido",
            ),
            models.CheckConstraint(
                condition=models.Q(producto_servicio_defecto="")
                | models.Q(producto_servicio_defecto__in=ProductoServicio.values),
                name="ck_fac_evento_producto_valido",
            ),
        ]

    @property
    def requiere_codigo_acceso(self) -> bool:
        return bool(self.codigo_acceso_hash)

    @property
    def url_publica_proyectada(self) -> str:
        return f"/facturacion/eventos/{self.slug}/"

    def establecer_codigo_acceso(self, codigo: str) -> None:
        limpio = str(codigo or "").strip()
        if not limpio:
            raise ValidationError({"codigo_acceso": "Ingresá un código de acceso válido."})
        self.codigo_acceso_hash = make_password(limpio)

    def quitar_codigo_acceso(self) -> None:
        self.codigo_acceso_hash = ""

    def verificar_codigo_acceso(self, codigo: str | None) -> bool:
        if not self.codigo_acceso_hash:
            return True
        limpio = str(codigo or "").strip()
        if not limpio:
            return False
        return check_password(limpio, self.codigo_acceso_hash)

    def clean(self) -> None:
        errores: dict[str, str] = {}
        if not (self.nombre or "").strip():
            errores["nombre"] = "Ingresá el nombre del evento."
        if not (self.slug or "").strip():
            errores["slug"] = "Ingresá un identificador URL (slug) válido."
        if self.fecha_inicio and self.fecha_fin and self.fecha_fin < self.fecha_inicio:
            errores["fecha_fin"] = "La fecha de fin no puede ser anterior a la fecha de inicio."
        if self.importe_fijo is not None and self.importe_fijo < Decimal("0.01"):
            errores["importe_fijo"] = "El importe fijo debe ser mayor o igual a $ 0,01."
        if (
            self.estado == EstadoEventoPublico.ACTIVO
            and self.modo_importe == ModoImporteEvento.FIJO
            and (self.importe_fijo is None or self.importe_fijo < Decimal("0.01"))
        ):
            errores["importe_fijo"] = (
                "Para activar un evento con importe fijo debés indicar un importe válido."
            )
        if errores:
            raise ValidationError(errores)

    def __str__(self) -> str:
        return self.nombre


class CategoriaImporteEvento(models.Model):
    """Categoría con importe predefinido para eventos en modo CATEGORIAS."""

    evento = models.ForeignKey(
        EventoPublicoFacturacion,
        on_delete=models.CASCADE,
        related_name="categorias_importe",
    )
    nombre = models.CharField(max_length=120)
    importe = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    orden = models.PositiveIntegerField(default=0)
    activa = models.BooleanField(default=True)

    class Meta:
        ordering = ["orden", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["evento", "nombre"],
                name="uq_fac_evento_categoria_nombre",
            ),
            models.CheckConstraint(
                condition=~models.Q(nombre=""),
                name="ck_fac_evento_categoria_nombre_no_vacio",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    importe__gte=Decimal("0.01"),
                    importe__lte=Decimal("9999999999.99"),
                ),
                name="ck_fac_evento_categoria_importe_positivo",
            ),
        ]

    def clean(self) -> None:
        errores: dict[str, str] = {}
        if not (self.nombre or "").strip():
            errores["nombre"] = "Ingresá el nombre de la categoría."
        if self.importe is None or self.importe < Decimal("0.01"):
            errores["importe"] = "El importe debe ser mayor o igual a $ 0,01."
        if errores:
            raise ValidationError(errores)

    def __str__(self) -> str:
        return f"{self.nombre} ({self.evento})"
