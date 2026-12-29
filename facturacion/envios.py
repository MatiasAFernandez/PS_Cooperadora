"""Declaración externa de envío, envío real con PDF por correo y acuse voluntario."""

from __future__ import annotations

import logging
import smtplib
from datetime import timedelta
from typing import Any

from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.formats import date_format

from comunes.models import TramiteBase
from comunes.templatetags.formato_ars import ars, cuit
from documentos.services import DocumentoNoVisible, almacenamiento, obtener_archivo
from identidad.services import has_capability

from .models import ComprobanteExterno, ConfirmacionRecepcion, EnvioComprobante
from .permissions import ObjetoNoVisibleError, filtrar_solicitudes_visibles
from .workflow import ConflictoConcurrenciaError

logger = logging.getLogger(__name__)

COOLDOWN_ENVIO_FACTURA_SEGUNDOS = 60
MAX_NOTA_ADICIONAL = 500


class EnvioCorreoFacturaError(Exception):
    """Error controlado de validación, respaldo o cooldown al enviar comprobantes por correo."""


class EnvioCorreoDeshabilitadoError(EnvioCorreoFacturaError):
    """El envío de correos desde la plataforma está deshabilitado en el entorno (HTTP 503)."""


class EnvioForm(forms.Form):
    enviado = forms.BooleanField(label="Ya envié este comprobante por correo", required=False)
    destinatario = forms.EmailField(label="Destinatario del envío", required=False)
    fecha_envio = forms.DateField(
        label="Fecha de envío", required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean(self):
        datos = super().clean()
        if datos.get("enviado"):
            for campo in ("destinatario", "fecha_envio"):
                if not datos.get(campo):
                    self.add_error(campo, "Completá este dato para informar el envío.")
            if datos.get("fecha_envio") and datos["fecha_envio"] > timezone.localdate():
                self.add_error("fecha_envio", "El envío no puede tener una fecha futura.")
        return datos


class EnvioCorreoFacturaForm(forms.Form):
    """Formulario para el envío de comprobantes por correo desde la plataforma."""

    destinatario = forms.EmailField(
        label="Destinatario del correo",
        max_length=254,
        widget=forms.EmailInput(
            attrs={
                "autocomplete": "email",
                "placeholder": "facturacion@destinatario.ejemplo",
            }
        ),
    )
    nota_adicional = forms.CharField(
        label="Nota adicional",
        required=False,
        max_length=MAX_NOTA_ADICIONAL,
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "maxlength": str(MAX_NOTA_ADICIONAL),
                "placeholder": "Mensaje breve opcional para el destinatario.",
            }
        ),
    )


def envio_correo_plataforma_habilitado(config_source: object | None = None) -> bool:
    """Indica si el envío de correos desde la plataforma está habilitado en el entorno."""
    fuente = settings if config_source is None else config_source
    return bool(getattr(fuente, "AVISOS_EMAIL_ENABLED", False))


def validar_datos_envio_correo(
    destinatario: object,
    nota_adicional: object = "",
) -> tuple[str, str]:
    """Valida y normaliza destinatario y nota adicional sin modificar la solicitud."""
    if not isinstance(destinatario, str):
        raise EnvioCorreoFacturaError("Ingresá una dirección de correo electrónico válida.")
    if "\r" in destinatario or "\n" in destinatario or "\x00" in destinatario:
        raise EnvioCorreoFacturaError("El correo de destino tiene caracteres no permitidos.")
    destinatario_limpio = destinatario.strip()
    if not destinatario_limpio or len(destinatario_limpio) > 254:
        raise EnvioCorreoFacturaError("Ingresá una dirección de correo electrónico válida.")
    try:
        validate_email(destinatario_limpio)
    except ValidationError as exc:
        raise EnvioCorreoFacturaError(
            "Ingresá una dirección de correo electrónico válida."
        ) from exc

    if nota_adicional is None:
        nota_limpia = ""
    elif not isinstance(nota_adicional, str):
        raise EnvioCorreoFacturaError("La nota adicional tiene un formato inválido.")
    elif "\x00" in nota_adicional:
        raise EnvioCorreoFacturaError("La nota adicional tiene caracteres no permitidos.")
    else:
        nota_limpia = nota_adicional.strip()
        if len(nota_limpia) > MAX_NOTA_ADICIONAL:
            raise EnvioCorreoFacturaError(
                f"La nota adicional no puede superar los {MAX_NOTA_ADICIONAL} caracteres."
            )

    return destinatario_limpio, nota_limpia


def _registrar_envio_plataforma(
    *,
    actor: Any,
    comprobante: ComprobanteExterno,
    destinatario: str,
    fecha_envio: Any,
    estado: str,
    documento: Any,
    nota_adicional: str,
    detalle_error: str = "",
) -> EnvioComprobante:
    """Persiste el hecho auditable inmutable en una transacción SQL corta tras el intento SMTP."""
    with transaction.atomic():
        TramiteBase.objects.select_for_update().get(pk=comprobante.solicitud.tramite_base_id)
        return EnvioComprobante.objects.create(
            comprobante=comprobante,
            destinatario=destinatario,
            fecha_envio=fecha_envio,
            actor_id=actor.subject_id,
            canal=EnvioComprobante.Canal.PLATAFORMA_EMAIL,
            estado=estado,
            documento=documento,
            nota_adicional=nota_adicional,
            detalle_error=detalle_error[:255],
        )


def enviar_comprobante_por_correo(
    *,
    actor: Any,
    numero: int,
    comprobante_id: int,
    destinatario: str,
    nota_adicional: str = "",
) -> EnvioComprobante:
    """Envía un comprobante vigente con su PDF privado adjunto y registra un hecho auditable.

    Nunca invoca Xubio, nunca modifica `solicitud.email_envio_factura` y ejecuta el envío
    SMTP siempre fuera de transacciones SQL abiertas.
    """
    from .seguimiento import exigir_abierta, respaldo_actual

    # (a) Solicitud visible -> 404
    solicitud = (
        filtrar_solicitudes_visibles(actor)
        .select_related("tramite_base")
        .filter(pk=numero)
        .first()
    )
    if solicitud is None:
        raise ObjetoNoVisibleError

    # (b) Permisos de registro de comprobante externo y descarga documental -> 403
    if not (
        has_capability(actor, "facturacion.registrar_factura_externa")
        and has_capability(actor, "documentos.recuperar_contenido")
    ):
        raise PermissionDenied(
            "No tenés permiso para enviar comprobantes por correo desde la plataforma."
        )

    # (c) Solicitud abierta -> 409 si CERRADA o ANULADA
    try:
        exigir_abierta(solicitud)
    except PermissionDenied as exc:
        raise ConflictoConcurrenciaError(str(exc)) from exc

    # (d) Comprobante vigente de la solicitud -> 404
    comprobante = (
        ComprobanteExterno.objects.filter(pk=comprobante_id, solicitud=solicitud)
        .select_related("solicitud", "documento")
        .first()
    )
    if comprobante is None:
        raise ObjetoNoVisibleError

    # (e) Canal de correo de plataforma habilitado -> 503 sin tocar SMTP ni crear fila
    if not envio_correo_plataforma_habilitado():
        raise EnvioCorreoDeshabilitadoError(
            "El envío de correos desde la plataforma está deshabilitado en este entorno."
        )

    # (f) Respaldo PDF vigente vía respaldo_actual -> 400
    documento_respaldo = respaldo_actual(comprobante, refrescar=True)
    if documento_respaldo is None or documento_respaldo.formato != "application/pdf":
        raise EnvioCorreoFacturaError(
            "Este comprobante no tiene un archivo PDF vigente vinculado para adjuntar."
        )

    destinatario_limpio, nota_limpia = validar_datos_envio_correo(
        destinatario, nota_adicional
    )

    ventana_cooldown = timezone.now() - timedelta(seconds=COOLDOWN_ENVIO_FACTURA_SEGUNDOS)
    if EnvioComprobante.objects.filter(
        comprobante=comprobante,
        destinatario__iexact=destinatario_limpio,
        canal=EnvioComprobante.Canal.PLATAFORMA_EMAIL,
        estado=EnvioComprobante.Estado.ENVIADO,
        fecha_registro__gte=ventana_cooldown,
    ).exists():
        raise EnvioCorreoFacturaError(
            "Ya se envió este comprobante a ese correo hace menos de un minuto. "
            "Esperá unos segundos antes de volver a enviarlo."
        )

    try:
        doc = obtener_archivo(actor=actor, documento_id=documento_respaldo.pk)
    except DocumentoNoVisible as exc:
        raise EnvioCorreoFacturaError(
            "El archivo PDF vinculado no está visible para tu cuenta."
        ) from exc

    if doc.formato != "application/pdf":
        raise EnvioCorreoFacturaError(
            "El archivo vinculado al comprobante no tiene formato PDF."
        )

    try:
        with almacenamiento().open(doc.archivo, "rb") as stream:
            contenido_pdf = stream.read()
    except OSError as exc:
        raise EnvioCorreoFacturaError(
            "No se pudo leer el archivo PDF desde el almacenamiento documental."
        ) from exc

    if not contenido_pdf:
        raise EnvioCorreoFacturaError(
            "El archivo PDF vinculado está vacío y no puede adjuntarse."
        )

    nombre_adjunto = (doc.nombre_original or "").replace("\r", "").replace("\n", "").strip()
    if not nombre_adjunto:
        nombre_adjunto = (
            f"comprobante-{comprobante.letra}-{comprobante.punto_venta:05d}-"
            f"{comprobante.numero:08d}.pdf"
        )

    contexto = {
        "numero": solicitud.pk,
        "identificacion": comprobante.identificacion,
        "tipo_comprobante": comprobante.get_tipo_display(),
        "nombre_receptor": solicitud.nombre_receptor,
        "cuit_receptor": cuit(solicitud.cuit_receptor),
        "fecha_emision": date_format(comprobante.fecha_emision, "d/m/Y"),
        "importe": ars(comprobante.importe),
        "detalle_factura": solicitud.detalle_factura,
        "nombre_archivo": nombre_adjunto,
        "nota_adicional": nota_limpia,
    }
    asunto = (
        f"[SysCoop · Cooperadora UTN FRRe] {comprobante.identificacion} "
        f"— Solicitud #{solicitud.pk}"
    )
    cuerpo_txt = render_to_string("facturacion/email/factura_enviada.txt", contexto).strip()
    cuerpo_html = render_to_string("facturacion/email/factura_enviada.html", contexto)

    mensaje = EmailMultiAlternatives(
        subject=asunto,
        body=cuerpo_txt,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[destinatario_limpio],
    )
    mensaje.attach_alternative(cuerpo_html, "text/html")
    mensaje.attach(nombre_adjunto, contenido_pdf, "application/pdf")

    fecha_envio = timezone.localdate()
    try:
        enviados_ok = mensaje.send(fail_silently=False)
    except (smtplib.SMTPException, OSError):
        logger.warning(
            "Fallo SMTP al enviar comprobante_id=%s de solicitud_id=%s",
            comprobante.pk,
            solicitud.pk,
        )
        return _registrar_envio_plataforma(
            actor=actor,
            comprobante=comprobante,
            destinatario=destinatario_limpio,
            fecha_envio=fecha_envio,
            estado=EnvioComprobante.Estado.FALLIDO,
            documento=doc,
            nota_adicional=nota_limpia,
            detalle_error="No se pudo entregar el correo al servidor SMTP configurado.",
        )

    if not enviados_ok or enviados_ok < 1:
        logger.warning(
            "El backend de correo no aceptó el envío de comprobante_id=%s (solicitud_id=%s)",
            comprobante.pk,
            solicitud.pk,
        )
        return _registrar_envio_plataforma(
            actor=actor,
            comprobante=comprobante,
            destinatario=destinatario_limpio,
            fecha_envio=fecha_envio,
            estado=EnvioComprobante.Estado.FALLIDO,
            documento=doc,
            nota_adicional=nota_limpia,
            detalle_error="El servidor de correo no aceptó la entrega del mensaje.",
        )

    return _registrar_envio_plataforma(
        actor=actor,
        comprobante=comprobante,
        destinatario=destinatario_limpio,
        fecha_envio=fecha_envio,
        estado=EnvioComprobante.Estado.ENVIADO,
        documento=doc,
        nota_adicional=nota_limpia,
        detalle_error="",
    )


def declarar_envio(*, actor, comprobante, datos):
    from .comprobantes import autorizar_registro

    autorizar_registro(actor, comprobante.solicitud_id)
    form = EnvioForm(datos)
    if not form.is_valid():
        raise ValidationError(dict(form.errors))
    if not form.cleaned_data["enviado"]:
        return None
    with transaction.atomic():
        TramiteBase.objects.select_for_update().get(pk=comprobante.solicitud.tramite_base_id)
        autorizar_registro(actor, comprobante.solicitud_id)
        actual = ComprobanteExterno.objects.filter(pk=comprobante.pk).first()
        if actual is None:
            raise ValidationError("El comprobante cambió. Recargá la solicitud.")
        fecha = form.cleaned_data["fecha_envio"]
        if fecha < actual.fecha_emision:
            raise ValidationError({"fecha_envio": "El envío no puede preceder a la emisión."})
        ultimo = (
            actual.envios.filter(canal=EnvioComprobante.Canal.EXTERNO_DECLARADO)
            .order_by("-pk")
            .first()
        )
        destinatario = form.cleaned_data["destinatario"]
        if ultimo and (ultimo.fecha_envio, ultimo.destinatario) == (fecha, destinatario):
            return ultimo
        return EnvioComprobante.objects.create(
            comprobante=actual,
            destinatario=destinatario,
            fecha_envio=fecha,
            actor_id=actor.subject_id,
            canal=EnvioComprobante.Canal.EXTERNO_DECLARADO,
            estado=EnvioComprobante.Estado.ENVIADO,
        )


def confirmar_recepcion(*, actor, numero, envio_id):
    with transaction.atomic():
        solicitud = filtrar_solicitudes_visibles(actor).filter(pk=numero).first()
        if solicitud is None:
            raise ObjetoNoVisibleError
        if solicitud.tramite_base.solicitante_actor_id != str(actor.subject_id):
            raise PermissionDenied(
                "Sólo el solicitante puede confirmar que recibió el comprobante."
            )
        TramiteBase.objects.select_for_update().get(pk=solicitud.tramite_base_id)
        envio = EnvioComprobante.objects.filter(
            pk=envio_id,
            comprobante__solicitud=solicitud,
            estado=EnvioComprobante.Estado.ENVIADO,
        ).first()
        if envio is None:
            raise ObjetoNoVisibleError
        return ConfirmacionRecepcion.objects.get_or_create(
            envio=envio, defaults={"actor_id": actor.subject_id}
        )[0]
