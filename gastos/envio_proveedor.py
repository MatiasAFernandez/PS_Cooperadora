"""Envío manual 1 clic de comprobantes de pago al proveedor (optativo, no bloquea cierre)."""

from __future__ import annotations

import logging
import smtplib
from datetime import timedelta
from decimal import Decimal
from typing import Any

from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.formats import date_format

from documentos.services import DocumentoNoVisible, almacenamiento, obtener_archivo
from gastos.auth import has_capability
from gastos.models import (
    EnvioComprobanteProveedor,
    PagoExterno,
    SolicitudGasto,
    formatear_importe_es_ar,
)
from gastos.queries import visible_expenses

logger = logging.getLogger(__name__)

COOLDOWN_ENVIO_SEGUNDOS = 60


class EnvioProveedorError(Exception):
    """Error de entrada o disponibilidad al enviar comprobantes al proveedor."""


class EnvioProveedorNotFoundError(EnvioProveedorError):
    """La solicitud o el pago no existen o no son visibles."""


class EnvioComprobanteProveedorForm(forms.Form):
    """Formulario del panel de envío de comprobantes al proveedor."""

    correo_destino = forms.EmailField(
        label="Correo electrónico del proveedor",
        max_length=254,
        widget=forms.EmailInput(
            attrs={
                "class": "form-control",
                "placeholder": "comprobantes@proveedor.ejemplo",
                "autocomplete": "email",
            }
        ),
    )
    incluir_comprobante_bancario = forms.BooleanField(
        label="Adjuntar comprobante bancario",
        required=False,
        initial=True,
    )
    incluir_constancia_atp = forms.BooleanField(
        label="Adjuntar constancia de retención ATP",
        required=False,
        initial=False,
    )

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        if not cleaned.get("incluir_comprobante_bancario") and not cleaned.get(
            "incluir_constancia_atp"
        ):
            raise ValidationError(
                "Seleccioná al menos un comprobante para enviar al proveedor."
            )
        return cleaned


def _cargar_adjunto(actor: Any, documento_id: int) -> tuple[str, bytes, str]:
    """Lee un adjunto mediante el contrato documental vigente."""
    try:
        doc = obtener_archivo(actor=actor, documento_id=documento_id)
    except DocumentoNoVisible as exc:
        raise EnvioProveedorError(
            "El documento seleccionado no está visible para tu cuenta."
        ) from exc
    try:
        with almacenamiento().open(doc.archivo, "rb") as stream:
            contenido = stream.read()
    except OSError as exc:
        raise EnvioProveedorError(
            "No se pudo leer el archivo desde el almacenamiento documental."
        ) from exc
    return doc.nombre_original, contenido, doc.formato


def enviar_comprobantes_al_proveedor(
    *,
    actor: Any,
    solicitud_id: int,
    correo_destino: str,
    incluir_comprobante_bancario: bool = True,
    incluir_constancia_atp: bool = False,
) -> EnvioComprobanteProveedor:
    """Envía por correo los comprobantes seleccionados y registra el resultado auditable.

    No modifica el estado del pago ni condiciona el cierre administrativo (SPEC-033).
    """
    if actor is None or not has_capability(actor, "gastos.registrar_pago"):
        raise PermissionDenied("No tenés permiso para enviar comprobantes de pago al proveedor.")

    solicitud = (
        visible_expenses(actor)
        .select_related("centro_costo")
        .filter(pk=solicitud_id)
        .first()
    )
    if solicitud is None:
        raise EnvioProveedorNotFoundError(
            f"Solicitud #{solicitud_id} inexistente o no visible."
        )

    pago = (
        PagoExterno.objects.select_related("comprobante_bancario", "constancia_atp")
        .filter(solicitud_id=solicitud.pk)
        .first()
    )
    if pago is None:
        raise EnvioProveedorError(
            "La solicitud no registra un pago externo todavía."
        )

    correo_limpio = (correo_destino or "").strip()
    if "\r" in correo_limpio or "\n" in correo_limpio or "\x00" in correo_limpio:
        raise EnvioProveedorError("El correo de destino tiene caracteres no permitidos.")
    try:
        validate_email(correo_limpio)
    except ValidationError as exc:
        raise EnvioProveedorError("Ingresá una dirección de correo electrónico válida.") from exc

    ventana_cooldown = timezone.now() - timedelta(seconds=COOLDOWN_ENVIO_SEGUNDOS)
    if EnvioComprobanteProveedor.objects.filter(
        pago=pago,
        correo_destino__iexact=correo_limpio,
        estado=EnvioComprobanteProveedor.Estado.ENVIADO,
        enviado_en__gte=ventana_cooldown,
    ).exists():
        raise EnvioProveedorError(
            "Ya se envió un comprobante a ese correo hace menos de un minuto. "
            "Esperá unos segundos antes de volver a enviarlo."
        )

    adjuntos: list[tuple[str, bytes, str]] = []
    incluyo_banco = False
    incluyo_atp = False
    nombres_adjuntos: list[str] = []

    if incluir_comprobante_bancario:
        if not pago.comprobante_bancario_id:
            raise EnvioProveedorError(
                "Este pago no tiene comprobante bancario disponible para adjuntar."
            )
        adj = _cargar_adjunto(actor, pago.comprobante_bancario_id)
        adjuntos.append(adj)
        nombres_adjuntos.append(f"Comprobante bancario ({adj[0]})")
        incluyo_banco = True

    if incluir_constancia_atp:
        if not pago.constancia_atp_id:
            raise EnvioProveedorError(
                "Este pago no tiene constancia de retención ATP disponible para adjuntar."
            )
        adj = _cargar_adjunto(actor, pago.constancia_atp_id)
        adjuntos.append(adj)
        nombres_adjuntos.append(f"Constancia de retención ATP ({adj[0]})")
        incluyo_atp = True

    if not adjuntos:
        raise EnvioProveedorError(
            "Seleccioná al menos un comprobante disponible para enviar al proveedor."
        )

    contexto = {
        "numero": solicitud.pk,
        "concepto": solicitud.concepto,
        "fecha_pago": date_format(pago.fecha_pago, "d/m/Y"),
        "referencia_externa": pago.referencia_externa or "No informada",
        "monto_neto": formatear_importe_es_ar(pago.importe),
        "monto_bruto": formatear_importe_es_ar(pago.monto_bruto),
        "tiene_retencion_atp": pago.monto_retencion_atp > Decimal("0.00"),
        "monto_retencion_atp": formatear_importe_es_ar(pago.monto_retencion_atp),
        "referencia_atp": pago.referencia_atp,
        "nombres_adjuntos": nombres_adjuntos,
    }
    asunto = (
        f"[SysCoop · Cooperadora UTN FRRe] Comprobante de transferencia "
        f"— Solicitud #{solicitud.pk}"
    )
    cuerpo_txt = render_to_string("gastos/email/comprobante_proveedor.txt", contexto).strip()
    cuerpo_html = render_to_string("gastos/email/comprobante_proveedor.html", contexto)

    mensaje = EmailMultiAlternatives(
        subject=asunto,
        body=cuerpo_txt,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[correo_limpio],
    )
    mensaje.attach_alternative(cuerpo_html, "text/html")
    for nombre, contenido, mime in adjuntos:
        mensaje.attach(nombre, contenido, mime)

    try:
        enviados_ok = mensaje.send(fail_silently=False)
    except (smtplib.SMTPException, OSError):
        logger.warning(
            "Fallo SMTP al enviar comprobantes al proveedor para solicitud_id=%s",
            solicitud.pk,
        )
        return EnvioComprobanteProveedor.objects.create(
            pago=pago,
            correo_destino=correo_limpio,
            estado=EnvioComprobanteProveedor.Estado.FALLIDO,
            enviado_por_id=actor.subject_id,
            incluyo_comprobante_bancario=incluyo_banco,
            incluyo_constancia_atp=incluyo_atp,
            detalle_error="No se pudo entregar el correo al servidor SMTP configurado.",
        )

    if not enviados_ok or enviados_ok < 1:
        logger.warning(
            "El backend de correo no aceptó el envío al proveedor para solicitud_id=%s",
            solicitud.pk,
        )
        return EnvioComprobanteProveedor.objects.create(
            pago=pago,
            correo_destino=correo_limpio,
            estado=EnvioComprobanteProveedor.Estado.FALLIDO,
            enviado_por_id=actor.subject_id,
            incluyo_comprobante_bancario=incluyo_banco,
            incluyo_constancia_atp=incluyo_atp,
            detalle_error="El servidor de correo no aceptó la entrega del mensaje.",
        )

    return EnvioComprobanteProveedor.objects.create(
        pago=pago,
        correo_destino=correo_limpio,
        estado=EnvioComprobanteProveedor.Estado.ENVIADO,
        enviado_por_id=actor.subject_id,
        incluyo_comprobante_bancario=incluyo_banco,
        incluyo_constancia_atp=incluyo_atp,
    )


def correo_proveedor_sugerido(solicitud: SolicitudGasto) -> str:
    """Devuelve el correo de comprobante de la última revisión de transferencia, si existe."""
    ultima_rev = (
        solicitud.revisiones_datos_transferencia.order_by("-numero_revision")
        .values_list("correo_comprobante", flat=True)
        .first()
    )
    return (ultima_rev or "").strip()
