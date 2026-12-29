"""Recordatorio manual desde Cooperadora para pendientes reales del solicitante en Gastos."""

from __future__ import annotations

import logging
import smtplib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.template.loader import render_to_string
from django.utils import timezone

from documentos.models import Documento, RevisionDocumento
from gastos._servicios_comunes import (
    ExpenseError,
    ExpenseNotFoundError,
    ExpensePermissionDeniedError,
)
from gastos.auth import has_capability
from gastos.models import (
    CierreGasto,
    EstadoCorreoRecordatorioManual,
    EstadoSolicitud,
    MotivoRecordatorioManualGasto,
    PagoExterno,
    RecordatorioManualGasto,
    RevisionDatosTransferencia,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.proyeccion_documental import TIPOS_RESPALDO_COMERCIAL
from gastos.queries import compras_directas_con_deuda_documental, visible_expenses
from gastos.recordatorios_deuda import _base_url_publica, _correo_titular_actual

logger = logging.getLogger(__name__)

MAX_LONGITUD_NOTA_RECORDATORIO = 300
CAPACIDADES_OPERATIVAS_RECORDATORIO = (
    "gastos.decidir",
    "gastos.registrar_pago",
    "documentos.revisar",
)

ANCLA_POR_MOTIVO_RECORDATORIO: dict[str, str] = {
    MotivoRecordatorioManualGasto.SOLICITUD_OBSERVADA: "#observacion-solicitud",
    MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA: "#datos-transferencia",
    MotivoRecordatorioManualGasto.FACTURA_DEFINITIVA: "#respaldo-documental",
    MotivoRecordatorioManualGasto.DOCUMENTACION_RECHAZADA: "#respaldo-documental",
}

DESCRIPCION_MOTIVO_RECORDATORIO: dict[str, str] = {
    MotivoRecordatorioManualGasto.SOLICITUD_OBSERVADA: (
        "Revisá la observación registrada y reenviá la solicitud corregida."
    ),
    MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA: (
        "Completá los datos bancarios o de transferencia para avanzar con el trámite."
    ),
    MotivoRecordatorioManualGasto.FACTURA_DEFINITIVA: (
        "Adjuntá la factura definitiva del proveedor para completar la rendición."
    ),
    MotivoRecordatorioManualGasto.DOCUMENTACION_RECHAZADA: (
        "Reemplazá el respaldo comercial observado o rechazado para continuar la revisión."
    ),
}

TITULO_AVISO_POR_MOTIVO: dict[str, str] = {
    MotivoRecordatorioManualGasto.SOLICITUD_OBSERVADA: (
        "Recordatorio: solicitud observada pendiente de corrección"
    ),
    MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA: (
        "Recordatorio: datos de transferencia pendientes"
    ),
    MotivoRecordatorioManualGasto.FACTURA_DEFINITIVA: (
        "Recordatorio: factura definitiva pendiente de rendición"
    ),
    MotivoRecordatorioManualGasto.DOCUMENTACION_RECHAZADA: (
        "Recordatorio: documentación observada o rechazada pendiente de reenvío"
    ),
}


class RecordatorioManualError(ExpenseError):
    """Error de negocio al evaluar o enviar un recordatorio manual de gastos."""


class RecordatorioManualInputError(RecordatorioManualError):
    """Entrada inválida al preparar el recordatorio manual (HTTP 400)."""


class RecordatorioManualNoElegibleError(RecordatorioManualError):
    """La solicitud o el motivo indicado no son elegibles para recordatorio (HTTP 409)."""


class RecordatorioManualCooldownError(RecordatorioManualError):
    """Ya se envió un recordatorio reciente dentro del período de espera (HTTP 409)."""

    def __init__(
        self,
        mensaje: str,
        *,
        ultimo_envio: datetime,
        disponible_desde: datetime,
        horas_cooldown: int,
    ) -> None:
        super().__init__(mensaje)
        self.ultimo_envio = ultimo_envio
        self.disponible_desde = disponible_desde
        self.horas_cooldown = horas_cooldown


@dataclass(frozen=True, slots=True)
class PendienteRecordatorioDTO:
    """Pendiente real vigente del solicitante sobre una solicitud de gasto."""

    motivo: str
    etiqueta: str
    descripcion: str
    ancla: str


@dataclass(frozen=True, slots=True)
class ContextoRecordatorioManualDTO:
    """Resumen para presentar el bloque plegable de recordatorio manual en el detalle."""

    mostrar: bool = False
    pendientes: tuple[PendienteRecordatorioDTO, ...] = ()
    en_cooldown: bool = False
    ultimo_envio: datetime | None = None
    disponible_desde: datetime | None = None
    horas_cooldown: int = 24


def cooldown_horas_recordatorio_manual() -> int:
    """Devuelve el período de cooldown configurado en horas."""
    return int(getattr(settings, "GASTOS_RECORDATORIO_MANUAL_COOLDOWN_HORAS", 24))


def ancla_para_motivo_recordatorio(motivo: str | None) -> str:
    """Devuelve el ancla del detalle asociada al motivo de recordatorio."""
    if not motivo:
        return ""
    return ANCLA_POR_MOTIVO_RECORDATORIO.get(motivo, "")


def titulo_aviso_recordatorio_manual(motivo: str | None) -> str:
    """Devuelve el título descriptivo para el aviso web del recordatorio manual."""
    if motivo in TITULO_AVISO_POR_MOTIVO:
        return TITULO_AVISO_POR_MOTIVO[motivo]
    return "Recordatorio manual de acción pendiente"


def actor_tiene_permiso_recordatorio_manual(actor: Any) -> bool:
    """Exige consulta global de gastos y al menos una capacidad operativa."""
    if actor is None:
        return False
    if not has_capability(actor, "gastos.consultar_todas"):
        return False
    return any(has_capability(actor, cap) for cap in CAPACIDADES_OPERATIVAS_RECORDATORIO)


def puede_enviar_recordatorio_manual_actor(
    actor: Any,
    solicitud: SolicitudGasto,
    *,
    ya_visible: bool = False,
    tiene_cierre: bool | None = None,
) -> bool:
    """Verifica si el actor puede enviar un recordatorio manual sobre la solicitud."""
    if not actor_tiene_permiso_recordatorio_manual(actor):
        return False
    if actor.subject_id == solicitud.solicitante_id:
        return False
    if solicitud.estado == EstadoSolicitud.RECHAZADA:
        return False
    cerrada = (
        tiene_cierre
        if tiene_cierre is not None
        else CierreGasto.objects.filter(solicitud_id=solicitud.pk).exists()
    )
    if cerrada:
        return False
    if not ya_visible and not visible_expenses(actor).filter(pk=solicitud.pk).exists():
        return False
    return True


def _tiene_documentacion_rechazada_u_observada(solicitud: SolicitudGasto) -> bool:
    """Comprueba en BD si algún respaldo comercial vigente fue observado o rechazado."""
    ultima_revision = RevisionDocumento.objects.filter(
        documento_id=OuterRef("pk")
    ).order_by("-fecha", "-id")
    return (
        Documento.objects.filter(
            tipo__in=TIPOS_RESPALDO_COMERCIAL,
            sucesor__isnull=True,
        )
        .filter(
            Q(solicitud_gasto_id=solicitud.pk)
            | Q(
                solicitud_gasto_id__isnull=True,
                tramite_base_id=solicitud.tramite_base_id,
            )
        )
        .alias(ultimo_resultado=Subquery(ultima_revision.values("resultado")[:1]))
        .filter(
            ultimo_resultado__in=(
                RevisionDocumento.Resultado.OBSERVADO,
                RevisionDocumento.Resultado.RECHAZADO,
            )
        )
        .exists()
    )


def _pendiente_dto(motivo: MotivoRecordatorioManualGasto) -> PendienteRecordatorioDTO:
    return PendienteRecordatorioDTO(
        motivo=motivo.value,
        etiqueta=motivo.label,
        descripcion=DESCRIPCION_MOTIVO_RECORDATORIO[motivo.value],
        ancla=ANCLA_POR_MOTIVO_RECORDATORIO[motivo.value],
    )


def detectar_pendientes_recordatorio_manual(
    solicitud: SolicitudGasto,
    *,
    tiene_pago: bool | None = None,
    tiene_cierre: bool | None = None,
    tiene_datos_transferencia: bool | None = None,
    versiones_documentales_con_revision: Sequence[Any] | None = None,
) -> tuple[PendienteRecordatorioDTO, ...]:
    """Evalúa los 4 pendientes reales vigentes a cargo del solicitante."""
    if solicitud.estado == EstadoSolicitud.RECHAZADA:
        return ()
    cerrada = (
        tiene_cierre
        if tiene_cierre is not None
        else CierreGasto.objects.filter(solicitud_id=solicitud.pk).exists()
    )
    if cerrada:
        return ()

    pago_presente = (
        tiene_pago
        if tiene_pago is not None
        else PagoExterno.objects.filter(solicitud_id=solicitud.pk).exists()
    )
    pendientes: list[PendienteRecordatorioDTO] = []

    # 1. Solicitud observada pendiente de corrección
    if solicitud.estado == EstadoSolicitud.OBSERVADA:
        pendientes.append(_pendiente_dto(MotivoRecordatorioManualGasto.SOLICITUD_OBSERVADA))

    # 2. Datos de transferencia pendientes (solicitud activa sin pago ni revisión)
    if not pago_presente:
        tiene_transf = (
            tiene_datos_transferencia
            if tiene_datos_transferencia is not None
            else RevisionDatosTransferencia.objects.filter(solicitud_id=solicitud.pk).exists()
        )
        if not tiene_transf:
            pendientes.append(_pendiente_dto(MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA))

    # 3. Factura definitiva pendiente de rendición en compra directa pagada
    if solicitud.tipo_flujo == TipoFlujoGasto.COMPRA_DIRECTA and pago_presente:
        if versiones_documentales_con_revision is not None:
            tiene_factura_valida = any(
                v.vigente
                and v.tipo == Documento.Tipo.FACTURA_PROVEEDOR
                and (
                    v.revision_actual is None
                    or v.revision_actual.resultado == RevisionDocumento.Resultado.ACEPTADO
                )
                for v in versiones_documentales_con_revision
            )
            falta_factura = not tiene_factura_valida
        else:
            falta_factura = (
                compras_directas_con_deuda_documental().filter(pk=solicitud.pk).exists()
            )
        if falta_factura:
            pendientes.append(_pendiente_dto(MotivoRecordatorioManualGasto.FACTURA_DEFINITIVA))

    # 4. Documentación comercial vigente observada o rechazada
    if versiones_documentales_con_revision is not None:
        tiene_doc_rechazada = any(
            v.vigente
            and v.tipo in TIPOS_RESPALDO_COMERCIAL
            and v.revision_actual is not None
            and v.revision_actual.resultado
            in (
                RevisionDocumento.Resultado.OBSERVADO,
                RevisionDocumento.Resultado.RECHAZADO,
            )
            for v in versiones_documentales_con_revision
        )
    else:
        tiene_doc_rechazada = _tiene_documentacion_rechazada_u_observada(solicitud)
    if tiene_doc_rechazada:
        pendientes.append(_pendiente_dto(MotivoRecordatorioManualGasto.DOCUMENTACION_RECHAZADA))

    return tuple(pendientes)


def evaluar_contexto_recordatorio_manual(
    actor: Any,
    solicitud: SolicitudGasto,
    *,
    recordatorios_manuales: Sequence[RecordatorioManualGasto] | None = None,
    ya_visible: bool = False,
    tiene_pago: bool | None = None,
    tiene_cierre: bool | None = None,
    tiene_datos_transferencia: bool | None = None,
    versiones_documentales_con_revision: Sequence[Any] | None = None,
) -> ContextoRecordatorioManualDTO:
    """Construye el contexto UI para el bloque de recordatorio manual sin queries redundantes."""
    horas = cooldown_horas_recordatorio_manual()
    if not puede_enviar_recordatorio_manual_actor(
        actor, solicitud, ya_visible=ya_visible, tiene_cierre=tiene_cierre
    ):
        return ContextoRecordatorioManualDTO(mostrar=False, horas_cooldown=horas)

    pendientes = detectar_pendientes_recordatorio_manual(
        solicitud,
        tiene_pago=tiene_pago,
        tiene_cierre=tiene_cierre,
        tiene_datos_transferencia=tiene_datos_transferencia,
        versiones_documentales_con_revision=versiones_documentales_con_revision,
    )
    if not pendientes:
        return ContextoRecordatorioManualDTO(mostrar=False, horas_cooldown=horas)

    if recordatorios_manuales is not None:
        ultimo = max(
            recordatorios_manuales,
            key=lambda r: (r.creado_en, r.pk),
            default=None,
        )
    else:
        ultimo = (
            RecordatorioManualGasto.objects.filter(solicitud_id=solicitud.pk)
            .order_by("-creado_en", "-pk")
            .first()
        )

    ahora = timezone.now()
    if ultimo is not None:
        disponible_desde = ultimo.creado_en + timedelta(hours=horas)
        en_cooldown = disponible_desde > ahora
    else:
        disponible_desde = None
        en_cooldown = False

    return ContextoRecordatorioManualDTO(
        mostrar=True,
        pendientes=pendientes,
        en_cooldown=en_cooldown,
        ultimo_envio=ultimo.creado_en if ultimo is not None else None,
        disponible_desde=disponible_desde,
        horas_cooldown=horas,
    )


def _normalizar_nota(nota_opcional: Any) -> str:
    if nota_opcional is None:
        return ""
    if not isinstance(nota_opcional, str):
        raise RecordatorioManualInputError("La nota opcional debe ser texto.")
    if "\x00" in nota_opcional:
        raise RecordatorioManualInputError(
            "La nota opcional no puede contener caracteres nulos."
        )
    nota = nota_opcional.strip()
    if len(nota) > MAX_LONGITUD_NOTA_RECORDATORIO:
        raise RecordatorioManualInputError(
            f"La nota opcional no puede superar los {MAX_LONGITUD_NOTA_RECORDATORIO} caracteres."
        )
    return nota


def _enviar_correo_recordatorio_manual(
    *,
    solicitud: SolicitudGasto,
    recordatorio: RecordatorioManualGasto,
    correo_destino: str,
    url_relativa: str,
) -> str:
    """Envía el correo complementario y devuelve el estado final sin propagar errores."""
    motivo_etiqueta = recordatorio.get_motivo_pendiente_display()
    motivo_descripcion = DESCRIPCION_MOTIVO_RECORDATORIO.get(
        recordatorio.motivo_pendiente, ""
    )
    enlace = f"{_base_url_publica()}{url_relativa}"
    contexto = {
        "numero": solicitud.pk,
        "concepto": solicitud.concepto,
        "motivo_etiqueta": motivo_etiqueta,
        "motivo_descripcion": motivo_descripcion,
        "nota_opcional": recordatorio.nota_opcional,
        "enlace": enlace,
    }
    asunto = (
        f"[SysCoop · Cooperadora UTN FRRe] Recordatorio: {motivo_etiqueta} "
        f"— Solicitud #{solicitud.pk}"
    )
    try:
        cuerpo_txt = render_to_string(
            "gastos/email/recordatorio_manual.txt", contexto
        ).strip()
        cuerpo_html = render_to_string("gastos/email/recordatorio_manual.html", contexto)
        remitente = (
            getattr(settings, "DEFAULT_FROM_EMAIL", "") or "no-reply@cooperadora.local"
        ).strip()
        mensaje = EmailMultiAlternatives(
            subject=asunto,
            body=cuerpo_txt,
            from_email=remitente,
            to=[correo_destino],
        )
        mensaje.attach_alternative(cuerpo_html, "text/html")
        enviados = mensaje.send(fail_silently=False)
        if enviados and enviados >= 1:
            return EstadoCorreoRecordatorioManual.ENVIADO
        logger.warning(
            "El backend de correo no aceptó el recordatorio manual recordatorio_id=%s",
            recordatorio.pk,
        )
        return EstadoCorreoRecordatorioManual.FALLIDO
    except (smtplib.SMTPException, OSError, Exception):
        logger.warning(
            "Fallo al enviar correo de recordatorio manual recordatorio_id=%s solicitud_id=%s",
            recordatorio.pk,
            solicitud.pk,
        )
        return EstadoCorreoRecordatorioManual.FALLIDO


def enviar_recordatorio_manual_gasto(
    actor: Any,
    solicitud_id: int,
    *,
    motivo_pendiente: str | None = None,
    nota_opcional: str = "",
) -> RecordatorioManualGasto:
    """Valida reglas en servidor, persiste recordatorio + aviso interno y envía correo opcional."""
    if actor is None:
        raise ExpensePermissionDeniedError("Se requiere un actor autenticado.")

    from avisos.models import Aviso, TipoAviso

    email_habilitado = bool(getattr(settings, "AVISOS_EMAIL_ENABLED", False))
    cooldown_horas = cooldown_horas_recordatorio_manual()
    correo_destino = ""
    url_relativa = ""

    with transaction.atomic():
        solicitud = (
            visible_expenses(actor)
            .select_for_update()
            .select_related("solicitante")
            .filter(pk=solicitud_id)
            .first()
        )
        if solicitud is None:
            raise ExpenseNotFoundError(
                f"Solicitud #{solicitud_id} no visible o inexistente."
            )

        if actor.subject_id == solicitud.solicitante_id:
            raise ExpensePermissionDeniedError(
                "No podés enviarte un recordatorio manual sobre una solicitud propia."
            )
        if not actor_tiene_permiso_recordatorio_manual(actor):
            raise ExpensePermissionDeniedError(
                "No tenés permiso para enviar recordatorios manuales en Gastos."
            )

        nota_limpia = _normalizar_nota(nota_opcional)
        motivo_raw = (motivo_pendiente or "").strip() if motivo_pendiente is not None else ""
        if motivo_raw and motivo_raw not in MotivoRecordatorioManualGasto.values:
            raise RecordatorioManualNoElegibleError(
                "El motivo de recordatorio seleccionado no es válido."
            )

        pendientes = detectar_pendientes_recordatorio_manual(solicitud)
        if not pendientes:
            raise RecordatorioManualNoElegibleError(
                "La solicitud no tiene pendientes vigentes a cargo del solicitante."
            )

        motivos_vigentes = {p.motivo for p in pendientes}
        if motivo_raw:
            if motivo_raw not in motivos_vigentes:
                raise RecordatorioManualNoElegibleError(
                    "El pendiente seleccionado ya no se encuentra vigente en esta solicitud."
                )
            motivo_elegido = motivo_raw
        else:
            motivo_elegido = pendientes[0].motivo

        ahora = timezone.now()
        limite_cooldown = ahora - timedelta(hours=cooldown_horas)
        ultimo = (
            RecordatorioManualGasto.objects.filter(
                solicitud_id=solicitud.pk,
                creado_en__gt=limite_cooldown,
            )
            .order_by("-creado_en", "-pk")
            .first()
        )
        if ultimo is not None:
            disponible_desde = ultimo.creado_en + timedelta(hours=cooldown_horas)
            fecha_habilitada = timezone.localtime(disponible_desde).strftime("%d/%m/%Y %H:%M")
            raise RecordatorioManualCooldownError(
                f"Ya se envió un recordatorio reciente para esta solicitud. "
                f"Podrás enviar otro a partir del {fecha_habilitada}.",
                ultimo_envio=ultimo.creado_en,
                disponible_desde=disponible_desde,
                horas_cooldown=cooldown_horas,
            )

        if email_habilitado:
            correo_destino = _correo_titular_actual(solicitud.solicitante_id)
            estado_inicial = (
                EstadoCorreoRecordatorioManual.DESHABILITADO
                if correo_destino
                else EstadoCorreoRecordatorioManual.SIN_CORREO
            )
        else:
            estado_inicial = EstadoCorreoRecordatorioManual.DESHABILITADO

        recordatorio = RecordatorioManualGasto.objects.create(
            solicitud=solicitud,
            autor_id=actor.subject_id,
            destinatario_id=solicitud.solicitante_id,
            motivo_pendiente=motivo_elegido,
            nota_opcional=nota_limpia,
            estado_correo=estado_inicial,
        )
        aviso = Aviso.objects.create(
            destinatario_id=solicitud.solicitante_id,
            tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO,
            solicitud_id=solicitud.pk,
            origen_gasto_id=recordatorio.pk,
        )
        aviso._ancla_recordatorio_manual = ancla_para_motivo_recordatorio(motivo_elegido)
        url_relativa = aviso.get_absolute_url()

    # Envío de correo fuera del lock transaccional para no bloquear filas ni revertir el aviso.
    if email_habilitado and correo_destino:
        estado_final = _enviar_correo_recordatorio_manual(
            solicitud=solicitud,
            recordatorio=recordatorio,
            correo_destino=correo_destino,
            url_relativa=url_relativa,
        )
        RecordatorioManualGasto.objects.filter(pk=recordatorio.pk).update(
            estado_correo=estado_final
        )
        recordatorio.estado_correo = estado_final

    return recordatorio


__all__ = [
    "ANCLA_POR_MOTIVO_RECORDATORIO",
    "CAPACIDADES_OPERATIVAS_RECORDATORIO",
    "ContextoRecordatorioManualDTO",
    "DESCRIPCION_MOTIVO_RECORDATORIO",
    "EstadoCorreoRecordatorioManual",
    "MAX_LONGITUD_NOTA_RECORDATORIO",
    "MotivoRecordatorioManualGasto",
    "PendienteRecordatorioDTO",
    "RecordatorioManualCooldownError",
    "RecordatorioManualError",
    "RecordatorioManualGasto",
    "RecordatorioManualInputError",
    "RecordatorioManualNoElegibleError",
    "TITULO_AVISO_POR_MOTIVO",
    "actor_tiene_permiso_recordatorio_manual",
    "ancla_para_motivo_recordatorio",
    "cooldown_horas_recordatorio_manual",
    "detectar_pendientes_recordatorio_manual",
    "enviar_recordatorio_manual_gasto",
    "evaluar_contexto_recordatorio_manual",
    "puede_enviar_recordatorio_manual_actor",
    "titulo_aviso_recordatorio_manual",
]
