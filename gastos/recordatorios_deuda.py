"""Recordatorios parametrizables e idempotentes de rendición documental (GAST-R07)."""

from __future__ import annotations

import hashlib
import logging
import smtplib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import IntegrityError, connection
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.formats import date_format

from gastos.deuda_documental import vencimiento_para_pago
from gastos.models import RecordatorioDeudaEnviado
from gastos.parametros import plazos_rendicion_gastos
from gastos.queries import compras_directas_con_deuda_documental
from identidad.services import actor_para_usuario

logger = logging.getLogger(__name__)
RECORDATORIO_LOCK_NAMESPACE = 127031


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


def _lock_key_recordatorio(solicitud_id: int, hito_dias: int) -> int:
    """Clave firmada de 64 bits (PostgreSQL bigint) sin colisiones por truncamiento."""
    payload = f"{RECORDATORIO_LOCK_NAMESPACE}:{int(solicitud_id)}:{int(hito_dias)}".encode()
    digest = hashlib.blake2b(payload, digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


@contextmanager
def _advisory_lock_recordatorio(solicitud_id: int, hito_dias: int) -> Iterator[bool]:
    """Serializa el envío por (solicitud, hito) en PostgreSQL sin bloquear filas del gasto."""
    if connection.vendor != "postgresql":
        yield True
        return
    key = _lock_key_recordatorio(solicitud_id, hito_dias)
    adquirido = False
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
        row = cursor.fetchone()
        adquirido = bool(row and row[0])
    try:
        yield adquirido
    finally:
        if adquirido:
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(%s)", [key])
            except Exception:
                logger.warning(
                    "No se pudo liberar advisory lock de recordatorio solicitud_id=%s hito=%s",
                    solicitud_id,
                    hito_dias,
                )


def _correo_titular_actual(user_id: int) -> str:
    """Re-lee la cuenta vigente en BD y resuelve el correo elegible según identidad."""
    titular = (
        get_user_model()
        .objects.select_related("cuenta_local")
        .prefetch_related("groups")
        .filter(pk=user_id)
        .first()
    )
    if titular is None:
        return ""
    group_names = [group.name for group in titular.groups.all()]
    actor = actor_para_usuario(titular, group_names=group_names)
    if actor is None or not actor.email_registrado:
        return ""
    candidato = actor.email_registrado.strip()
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
    if dias_anticipacion is not None and dias_anticipacion < 1:
        raise ValueError("dias_anticipacion debe ser un entero positivo.")

    plazos_vigentes = plazos_rendicion_gastos()
    dias_ventana = (
        dias_anticipacion
        if dias_anticipacion is not None
        else plazos_vigentes.dias_recordatorio
    )
    if dias_ventana < 1:
        raise ValueError("dias_anticipacion debe ser un entero positivo.")

    fecha_actual = fecha_referencia if fecha_referencia is not None else timezone.localdate()
    solicitudes = list(
        compras_directas_con_deuda_documental()
        .select_related("solicitante", "pago_externo", "solicitante__cuenta_local")
        .prefetch_related("solicitante__groups")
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
        pago = solicitud.pago_externo
        vencimiento = vencimiento_para_pago(pago, plazos_fallback=plazos_vigentes)
        dias_restantes = (vencimiento - fecha_actual).days
        ventana_pago = (
            dias_anticipacion
            if dias_anticipacion is not None
            else (
                pago.rendicion_dias_recordatorio
                if pago.rendicion_dias_recordatorio is not None
                else plazos_vigentes.dias_recordatorio
            )
        )

        if dias_restantes <= 0:
            hito_dias = 0
        elif dias_restantes <= ventana_pago:
            hito_dias = ventana_pago
        else:
            continue

        candidatos += 1
        if RecordatorioDeudaEnviado.objects.filter(
            solicitud=solicitud, dias_antes=hito_dias
        ).exists():
            omitidos_ya_enviados += 1
            continue

        if dry_run:
            correo = _correo_titular_actual(solicitud.solicitante_id)
            if not correo:
                sin_correo += 1
            else:
                enviados += 1
            continue

        with _advisory_lock_recordatorio(solicitud.pk, hito_dias) as adquirido:
            if not adquirido:
                omitidos_ya_enviados += 1
                continue
            if RecordatorioDeudaEnviado.objects.filter(
                solicitud=solicitud, dias_antes=hito_dias
            ).exists():
                omitidos_ya_enviados += 1
                continue

            correo = _correo_titular_actual(solicitud.solicitante_id)
            if not correo:
                sin_correo += 1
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
                    "[SysCoop · Cooperadora UTN FRRe] Factura definitiva vencida "
                    f"— Solicitud #{solicitud.pk}"
                )
            elif vence_hoy:
                asunto = (
                    "[SysCoop · Cooperadora UTN FRRe] Hoy vence la rendición de factura — "
                    f"Solicitud #{solicitud.pk}"
                )
            else:
                asunto = (
                    "[SysCoop · Cooperadora UTN FRRe] Recordatorio: falta factura definitiva — "
                    f"Solicitud #{solicitud.pk}"
                )

            cuerpo_txt = render_to_string(
                "gastos/email/recordatorio_rendicion.txt", contexto
            ).strip()
            cuerpo_html = render_to_string("gastos/email/recordatorio_rendicion.html", contexto)
            msg = EmailMultiAlternatives(
                subject=asunto,
                body=cuerpo_txt,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[correo],
            )
            msg.attach_alternative(cuerpo_html, "text/html")

            try:
                enviados_ok = msg.send(fail_silently=False)
            except (smtplib.SMTPException, OSError):
                logger.warning(
                    "Fallo SMTP al enviar recordatorio de deuda para solicitud_id=%s",
                    solicitud.pk,
                )
                fallidos += 1
                continue
            if not enviados_ok or enviados_ok < 1:
                logger.warning(
                    "El backend de correo no aceptó el recordatorio para solicitud_id=%s",
                    solicitud.pk,
                )
                fallidos += 1
                continue
            try:
                RecordatorioDeudaEnviado.objects.create(
                    solicitud=solicitud,
                    dias_antes=hito_dias,
                    correo_destino=correo,
                )
                enviados += 1
            except IntegrityError:
                omitidos_ya_enviados += 1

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
