"""Recordatorios parametrizables e idempotentes de rendición documental (GAST-R07)."""

from __future__ import annotations

import logging
import smtplib
from dataclasses import dataclass
from datetime import date

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import IntegrityError
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.formats import date_format

from gastos.models import RecordatorioDeudaEnviado, SolicitudGasto
from gastos.queries import compras_directas_con_deuda_documental
from gastos.services import _vencimiento_factura_definitiva
from identidad.models import CuentaLocal

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ResumenRecordatoriosDTO:
    """Resumen cuantitativo de una corrida de recordatorios de deuda documental."""

    fecha_referencia: date
    dias_anticipacion: int
    dry_run: bool
    evaluados: int
    candidatos: int
    enviados: int
    omitidos_ya_enviados: int
    sin_correo: int
    fallidos: int


def _correo_titular(solicitud: SolicitudGasto) -> str:
    """Resuelve el correo utilizable del solicitante sin asumir datos inexistentes."""
    titular = solicitud.solicitante
    candidato = ""
    cuenta_local = getattr(titular, "cuenta_local", None)
    if (
        cuenta_local is not None
        and cuenta_local.estado == CuentaLocal.Estado.APROBADA
        and cuenta_local.email_verificado_en is not None
        and cuenta_local.email
    ):
        candidato = cuenta_local.email.strip()
    elif titular.email:
        candidato = titular.email.strip()
    if not candidato:
        return ""
    try:
        validate_email(candidato)
    except ValidationError:
        return ""
    return candidato


def _base_url_publica() -> str:
    url = (
        getattr(settings, "AVISOS_PUBLIC_BASE_URL", "")
        or getattr(settings, "LOCAL_PUBLIC_BASE_URL", "")
        or "http://127.0.0.1:8000"
    ).strip()
    return url.rstrip("/")


def ejecutar_recordatorios_deuda(
    *,
    dias_anticipacion: int | None = None,
    fecha_referencia: date | None = None,
    dry_run: bool = False,
) -> ResumenRecordatoriosDTO:
    """Evalúa compras directas pendientes de factura y remite recordatorios idempotentes.

    Hitos admitidos:
    - ``dias_antes = dias_anticipacion`` cuando faltan entre ``1`` y ``dias_anticipacion`` días.
    - ``dias_antes = 0`` cuando vence hoy o ya se encuentra en mora (``dias_restantes <= 0``).
    Cada combinación ``(solicitud, dias_antes)`` se envía como máximo una vez.
    """
    dias_ventana = (
        dias_anticipacion
        if dias_anticipacion is not None
        else int(getattr(settings, "GASTOS_RENDICION_RECORDATORIO_DIAS", 3))
    )
    if dias_ventana < 1:
        raise ValueError("dias_anticipacion debe ser un entero positivo.")

    fecha_actual = fecha_referencia if fecha_referencia is not None else timezone.localdate()
    solicitudes = list(
        compras_directas_con_deuda_documental()
        .select_related("solicitante", "pago_externo", "solicitante__cuenta_local")
        .order_by("pago_externo__fecha_pago", "pk")
    )

    evaluados = len(solicitudes)
    candidatos = 0
    enviados = 0
    omitidos_ya_enviados = 0
    sin_correo = 0
    fallidos = 0
    base_url = _base_url_publica()

    for solicitud in solicitudes:
        vencimiento = _vencimiento_factura_definitiva(solicitud.pago_externo.fecha_pago)
        dias_restantes = (vencimiento - fecha_actual).days

        if dias_restantes <= 0:
            hito_dias = 0
        elif dias_restantes <= dias_ventana:
            hito_dias = dias_ventana
        else:
            continue

        candidatos += 1
        if RecordatorioDeudaEnviado.objects.filter(
            solicitud=solicitud, dias_antes=hito_dias
        ).exists():
            omitidos_ya_enviados += 1
            continue

        correo = _correo_titular(solicitud)
        if not correo:
            sin_correo += 1
            continue

        if dry_run:
            enviados += 1
            continue

        en_mora = dias_restantes < 0
        vence_hoy = dias_restantes == 0
        enlace = f"{base_url}/gastos/{solicitud.pk}/"
        contexto = {
            "numero": solicitud.pk,
            "concepto": solicitud.concepto,
            "fecha_pago": date_format(solicitud.pago_externo.fecha_pago, "d/m/Y"),
            "fecha_vencimiento": date_format(vencimiento, "d/m/Y"),
            "dias_restantes": dias_restantes,
            "en_mora": en_mora,
            "vence_hoy": vence_hoy,
            "factura_para_corregir": bool(getattr(solicitud, "factura_para_corregir", False)),
            "enlace": enlace,
        }
        if en_mora:
            asunto = (
                f"[Cooperadora UTN FRRe] Factura definitiva vencida — Solicitud #{solicitud.pk}"
            )
        elif vence_hoy:
            asunto = (
                f"[Cooperadora UTN FRRe] Hoy vence la rendición de factura — "
                f"Solicitud #{solicitud.pk}"
            )
        else:
            asunto = (
                f"[Cooperadora UTN FRRe] Recordatorio: falta factura definitiva — "
                f"Solicitud #{solicitud.pk}"
            )

        cuerpo_txt = render_to_string("gastos/email/recordatorio_rendicion.txt", contexto).strip()
        cuerpo_html = render_to_string("gastos/email/recordatorio_rendicion.html", contexto)
        msg = EmailMultiAlternatives(
            subject=asunto,
            body=cuerpo_txt,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[correo],
        )
        msg.attach_alternative(cuerpo_html, "text/html")

        try:
            msg.send(fail_silently=False)
            RecordatorioDeudaEnviado.objects.create(
                solicitud=solicitud,
                dias_antes=hito_dias,
                correo_destino=correo,
            )
            enviados += 1
        except IntegrityError:
            omitidos_ya_enviados += 1
        except (smtplib.SMTPException, OSError):
            logger.warning(
                "Fallo SMTP al enviar recordatorio de deuda para solicitud_id=%s",
                solicitud.pk,
            )
            fallidos += 1

    return ResumenRecordatoriosDTO(
        fecha_referencia=fecha_actual,
        dias_anticipacion=dias_ventana,
        dry_run=dry_run,
        evaluados=evaluados,
        candidatos=candidatos,
        enviados=enviados,
        omitidos_ya_enviados=omitidos_ya_enviados,
        sin_correo=sin_correo,
        fallidos=fallidos,
    )
