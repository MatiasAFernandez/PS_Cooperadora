"""Servicios de seguimiento privado temporal, correos y acciones sin cuenta (#291)."""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import smtplib
from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from avisos.correo import (
    ConfiguracionCorreoInvalida,
    validar_remitente_avisos,
    validar_url_base_avisos,
)
from comunes.models import Circuito, TramiteBase
from comunes.templatetags.formato_ars import ars, cuit
from documentos import services as documentos
from documentos.models import Documento
from documentos.operaciones import operacion_documental
from documentos.policy import validar_archivo
from identidad.services import has_capability

from .choices import MEDIOS_PAGO_EFECTIVOS, ModalidadCobro
from .comprobantes import puede_registrar_comprobante
from .forms_seguimiento_eventos import (
    CONSERVAR_CATEGORIA_SENTINEL,
    CobroEventoExternoForm,
    CorregirCobroEventoExternoForm,
    CorregirSolicitudEventoPublicoForm,
)
from .models import (
    CobroExterno,
    ComprobanteExterno,
    EnlaceSeguimientoEvento,
    EnvioCorreoSeguimientoEvento,
    EstadoEnvioCorreoSeguimiento,
    EstadoSolicitudFacturacion,
    EventoFacturacion,
    EventoPublicoFacturacion,
    ModoImporteEvento,
    MotivoEmisionEnlaceEvento,
    SolicitudFacturacion,
)
from .permissions import ObjetoNoVisibleError, filtrar_solicitudes_visibles
from .seguimiento import (
    documento_retirado_sin_uso,
    exigir_no_anulada,
    respaldo_actual,
)
from .workflow import (
    ConflictoConcurrenciaError,
    _cobro_declaracion_inicial,
    _exigir_operacion_cobro_disponible,
    _serializar,
    _traducir_colision_cobro,
    _validar_modelo,
    _version,
)

logger = logging.getLogger(__name__)

COOLDOWN_REENVIO_SEGUIMIENTO_SEGUNDOS = 60
RL_SEGUIMIENTO_INVALIDO_MAX_DEFECTO = 20
RL_SEGUIMIENTO_INVALIDO_VENTANA_DEFECTO = 600
RL_SEGUIMIENTO_ESCRITURA_MAX_DEFECTO = 20
RL_SEGUIMIENTO_ESCRITURA_VENTANA_DEFECTO = 600

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
_SUFIJO_CATEGORIA_RE = re.compile(r"\s*\(Categoría:[^)]+\)\s*$")


class EnlaceNoDisponibleError(Exception):
    """Token inexistente, alterado, revocado o vencido."""


class RateLimitSeguimientoError(Exception):
    """Demasiados intentos fallidos o escrituras desde la misma IP."""


class CooldownReenvioEnlaceError(Exception):
    """Reenvío manual bloqueado por ventana anti-spam de 60 segundos."""


def es_solicitud_evento_externa(solicitud: SolicitudFacturacion | None) -> bool:
    """Devuelve True sólo si la solicitud pertenece a un participante sin cuenta (`evento:`)."""
    if solicitud is None:
        return False
    base = solicitud.tramite_base
    return (
        base.circuito == Circuito.FACTURACION
        and base.solicitante_actor_id.startswith("evento:")
        and len(base.solicitante_actor_id) > 7
    )


def hashear_token_seguimiento(token_plano: str) -> str:
    """Calcula el SHA-256 hex (64 caracteres) del token; nunca se guarda el token en claro."""
    return hashlib.sha256(token_plano.encode("utf-8")).hexdigest()


def ttl_dias_seguimiento() -> int:
    return max(1, int(getattr(settings, "EVENTO_SEGUIMIENTO_TTL_DIAS", 30)))


def ruta_seguimiento(token_plano: str) -> str:
    return reverse("facturacion:evento_seguimiento", kwargs={"token": token_plano})


def puede_reenviar_enlace_seguimiento(actor) -> bool:
    """Permiso operativo de Cooperadora para reenviar enlace de seguimiento."""
    return has_capability(actor, "facturacion.consultar_todas") and (
        has_capability(actor, "facturacion.observar") or puede_registrar_comprobante(actor)
    )


def emitir_enlace_seguimiento(
    *,
    solicitud: SolicitudFacturacion,
    motivo: str,
    emitido_por_id: int | None = None,
    revocar_anteriores: bool = False,
) -> tuple[EnlaceSeguimientoEvento, str]:
    """Emite un token de alta entropía hasheado; revoca previos sólo si se solicita."""
    if not es_solicitud_evento_externa(solicitud):
        raise PermissionDenied("Sólo las solicitudes externas de eventos admiten enlace privado.")
    if motivo not in MotivoEmisionEnlaceEvento.values:
        raise ValidationError("Motivo de emisión inválido.")

    with transaction.atomic():
        TramiteBase.objects.select_for_update().get(pk=solicitud.tramite_base_id)
        ahora = timezone.now()
        if revocar_anteriores:
            EnlaceSeguimientoEvento.objects.filter(
                solicitud=solicitud,
                revocado_en__isnull=True,
            ).update(revocado_en=ahora)
        token_plano = secrets.token_urlsafe(32)
        token_hash = hashear_token_seguimiento(token_plano)
        vence_en = ahora + timedelta(days=ttl_dias_seguimiento())
        enlace = EnlaceSeguimientoEvento.objects.create(
            solicitud=solicitud,
            token_hash=token_hash,
            creado_en=ahora,
            vence_en=vence_en,
            motivo_emision=motivo,
            emitido_por_id=emitido_por_id,
        )
    return enlace, token_plano


def _asunto_y_titulo_correo(
    *,
    tipo: str,
    solicitud: SolicitudFacturacion,
    origen_rechazo: str = "",
) -> tuple[str, str, str]:
    numero = solicitud.pk
    if tipo == MotivoEmisionEnlaceEvento.PRESENTACION:
        return (
            f"[SysCoop · Cooperadora UTN FRRe] Confirmación de solicitud #{numero}",
            f"Recibimos tu solicitud de facturación #{numero}",
            "Tu solicitud fue registrada correctamente. Guardá este correo para seguir su avance "
            "desde el enlace privado temporal.",
        )
    if tipo == MotivoEmisionEnlaceEvento.OBSERVACION:
        return (
            f"[SysCoop · Cooperadora UTN FRRe] Solicitud #{numero} observada — requiere corrección",
            f"Tu solicitud #{numero} fue observada",
            "Cooperadora revisó tu solicitud y necesita que corrijas los datos indicados "
            "para poder continuar con la facturación.",
        )
    if tipo == MotivoEmisionEnlaceEvento.RECHAZO_COBRO:
        if origen_rechazo == "respaldo_observado":
            titulo = f"Comprobante de cobro observado en solicitud #{numero}"
            intro = (
                "Cooperadora observó el comprobante de pago adjuntado. "
                "Ingresá al enlace privado para corregirlo o cargar un respaldo válido."
            )
        elif origen_rechazo == "respaldo_rechazado":
            titulo = f"Comprobante de cobro rechazado en solicitud #{numero}"
            intro = (
                "Cooperadora rechazó el comprobante de pago adjuntado. "
                "Ingresá al enlace privado para corregirlo o informar un nuevo cobro."
            )
        else:
            titulo = f"Cobro rechazado en solicitud #{numero}"
            intro = (
                "Cooperadora rechazó un cobro informado en tu solicitud. "
                "Ingresá al enlace privado para revisar el motivo y corregir o informar el pago."
            )
        return (
            f"[SysCoop · Cooperadora UTN FRRe] Revisión de pago en solicitud #{numero}",
            titulo,
            intro,
        )
    return (
        f"[SysCoop · Cooperadora UTN FRRe] Nuevo enlace privado de seguimiento "
        f"— Solicitud #{numero}",
        f"Enlace de seguimiento de tu solicitud #{numero}",
        "Cooperadora te reenvió un nuevo enlace privado temporal para consultar tu solicitud, "
        "informar pagos o descargar tu factura emitida. Los enlaces anteriores quedaron "
        "sin efecto.",
    )


def _despachar_correo_seguimiento(
    *,
    enlace_id: int,
    solicitud_id: int,
    destinatario: str,
    tipo: str,
    token_plano: str,
    motivo_texto: str = "",
    actor_id: int | None = None,
    contexto_extra: dict[str, Any] | None = None,
) -> EnvioCorreoSeguimientoEvento:
    """Envía el correo de seguimiento fuera de la transacción con degradación controlada."""
    destinatario_limpio = (destinatario or "").strip()

    def _registrar(estado: str, detalle_error: str = "") -> EnvioCorreoSeguimientoEvento:
        return EnvioCorreoSeguimientoEvento.objects.create(
            enlace_id=enlace_id,
            solicitud_id=solicitud_id,
            destinatario=destinatario_limpio[:254] or "invalido@example.invalid",
            tipo=tipo,
            estado=estado,
            detalle_error=(detalle_error or "")[:255],
            actor_id=actor_id,
        )

    if not getattr(settings, "AVISOS_EMAIL_ENABLED", False):
        return _registrar(
            EstadoEnvioCorreoSeguimiento.OMITIDO_DESHABILITADO,
            "Envío de correos deshabilitado en este entorno (AVISOS_EMAIL_ENABLED=False).",
        )

    try:
        validate_email(destinatario_limpio)
        base_url = validar_url_base_avisos()
        remitente = validar_remitente_avisos()
    except (ValidationError, ConfiguracionCorreoInvalida) as exc:
        codigo = getattr(exc, "codigo", "correo_config_invalida")
        logger.warning(
            "No se pudo preparar correo de seguimiento solicitud_id=%s tipo=%s codigo=%s",
            solicitud_id,
            tipo,
            codigo,
        )
        return _registrar(
            EstadoEnvioCorreoSeguimiento.FALLIDO,
            f"Configuración o destinatario de correo inválido ({codigo}).",
        )

    solicitud = (
        SolicitudFacturacion.objects.select_related("evento_publico", "tramite_base")
        .filter(pk=solicitud_id)
        .first()
    )
    enlace = EnlaceSeguimientoEvento.objects.filter(pk=enlace_id).first()
    if solicitud is None or enlace is None:
        return _registrar(
            EstadoEnvioCorreoSeguimiento.FALLIDO,
            "No se encontró la solicitud o el enlace asociado.",
        )

    extra = dict(contexto_extra or {})
    origen_rechazo = str(extra.get("origen_rechazo") or "")
    asunto, titulo, intro = _asunto_y_titulo_correo(
        tipo=tipo,
        solicitud=solicitud,
        origen_rechazo=origen_rechazo,
    )
    url_seguimiento = f"{base_url}{ruta_seguimiento(token_plano)}"
    vence_local = timezone.localtime(enlace.vence_en).strftime("%d/%m/%Y %H:%M")

    contexto = {
        "numero": solicitud.pk,
        "titulo": titulo,
        "intro": intro,
        "tipo": tipo,
        "evento_nombre": (
            solicitud.evento_publico.nombre if solicitud.evento_publico_id else "Evento"
        ),
        "nombre_solicitante": solicitud.nombre_solicitante,
        "nombre_receptor": solicitud.nombre_receptor,
        "cuit_receptor": cuit(solicitud.cuit_receptor),
        "importe_factura": ars(solicitud.importe_factura),
        "detalle_factura": solicitud.detalle_factura,
        "email_envio_factura": solicitud.email_envio_factura,
        "correo_solicitante": solicitud.correo_solicitante,
        "correos_distintos": (
            solicitud.email_envio_factura.strip().lower()
            != solicitud.correo_solicitante.strip().lower()
        ),
        "motivo_texto": (motivo_texto or "").strip(),
        "url_seguimiento": url_seguimiento,
        "vence_en": vence_local,
        "categoria_nombre": str(extra.get("categoria_nombre") or ""),
        "numero_operacion": str(extra.get("numero_operacion") or ""),
        "importe_cobro": str(extra.get("importe_cobro") or ""),
        "nombre_documento": str(extra.get("nombre_documento") or ""),
    }

    try:
        cuerpo_txt = render_to_string("facturacion/email/seguimiento_evento.txt", contexto).strip()
        cuerpo_html = render_to_string("facturacion/email/seguimiento_evento.html", contexto)
        conexion = get_connection(
            fail_silently=False,
            timeout=getattr(settings, "EMAIL_TIMEOUT", 10),
        )
        mensaje = EmailMultiAlternatives(
            subject=asunto,
            body=cuerpo_txt,
            from_email=remitente,
            to=[destinatario_limpio],
            connection=conexion,
        )
        mensaje.attach_alternative(cuerpo_html, "text/html")
        enviados_ok = mensaje.send(fail_silently=False)
    except (smtplib.SMTPException, OSError, Exception):
        logger.warning(
            "Fallo SMTP al enviar correo de seguimiento solicitud_id=%s enlace_id=%s tipo=%s",
            solicitud_id,
            enlace_id,
            tipo,
        )
        return _registrar(
            EstadoEnvioCorreoSeguimiento.FALLIDO,
            "No se pudo entregar el correo al servidor SMTP configurado.",
        )

    if not enviados_ok or enviados_ok < 1:
        logger.warning(
            "El backend de correo no aceptó el envío solicitud_id=%s enlace_id=%s tipo=%s",
            solicitud_id,
            enlace_id,
            tipo,
        )
        return _registrar(
            EstadoEnvioCorreoSeguimiento.FALLIDO,
            "El servidor de correo no aceptó la entrega del mensaje.",
        )

    return _registrar(EstadoEnvioCorreoSeguimiento.ENVIADO, "")


def programar_correo_seguimiento(
    *,
    enlace_id: int,
    solicitud_id: int,
    destinatario: str,
    tipo: str,
    token_plano: str,
    motivo_texto: str = "",
    actor_id: int | None = None,
    contexto_extra: dict[str, Any] | None = None,
) -> None:
    """Programa el despacho fuera de la transacción SQL activa sin propagar fallos SMTP."""

    def _ejecutar() -> None:
        try:
            _despachar_correo_seguimiento(
                enlace_id=enlace_id,
                solicitud_id=solicitud_id,
                destinatario=destinatario,
                tipo=tipo,
                token_plano=token_plano,
                motivo_texto=motivo_texto,
                actor_id=actor_id,
                contexto_extra=contexto_extra,
            )
        except Exception:
            logger.error(
                "Error inesperado en callback de correo de seguimiento solicitud_id=%s tipo=%s",
                solicitud_id,
                tipo,
            )

    transaction.on_commit(_ejecutar)


def notificar_observacion_evento_externo(
    *,
    solicitud: SolicitudFacturacion,
    motivo: str,
    actor_id: int | None,
) -> EnlaceSeguimientoEvento | None:
    """Emite enlace y programa correo de observación sin revocar enlaces vigentes."""
    if not es_solicitud_evento_externa(solicitud):
        return None
    enlace, token_plano = emitir_enlace_seguimiento(
        solicitud=solicitud,
        motivo=MotivoEmisionEnlaceEvento.OBSERVACION,
        emitido_por_id=actor_id,
        revocar_anteriores=False,
    )
    programar_correo_seguimiento(
        enlace_id=enlace.pk,
        solicitud_id=solicitud.pk,
        destinatario=solicitud.correo_solicitante,
        tipo=MotivoEmisionEnlaceEvento.OBSERVACION,
        token_plano=token_plano,
        motivo_texto=motivo,
        actor_id=actor_id,
    )
    return enlace


def notificar_rechazo_cobro_evento_externo(
    *,
    solicitud: SolicitudFacturacion,
    motivo: str,
    actor_id: int | None,
    origen_rechazo: str,
    contexto_extra: dict[str, Any] | None = None,
) -> EnlaceSeguimientoEvento | None:
    """Emite enlace y programa correo ante rechazo/observación de cobro sin revocar previos."""
    if not es_solicitud_evento_externa(solicitud):
        return None
    if solicitud.estado == EstadoSolicitudFacturacion.ANULADA:
        return None
    enlace, token_plano = emitir_enlace_seguimiento(
        solicitud=solicitud,
        motivo=MotivoEmisionEnlaceEvento.RECHAZO_COBRO,
        emitido_por_id=actor_id,
        revocar_anteriores=False,
    )
    extra = dict(contexto_extra or {})
    extra["origen_rechazo"] = origen_rechazo
    programar_correo_seguimiento(
        enlace_id=enlace.pk,
        solicitud_id=solicitud.pk,
        destinatario=solicitud.correo_solicitante,
        tipo=MotivoEmisionEnlaceEvento.RECHAZO_COBRO,
        token_plano=token_plano,
        motivo_texto=motivo,
        actor_id=actor_id,
        contexto_extra=extra,
    )
    return enlace


def reenviar_enlace_seguimiento(*, actor, numero: int) -> EnvioCorreoSeguimientoEvento:
    """Rota el enlace y lo envía al correo de contacto con cooldown de 60 s y permisos."""
    solicitud = (
        filtrar_solicitudes_visibles(actor)
        .select_related("tramite_base", "evento_publico")
        .filter(pk=numero)
        .first()
    )
    if solicitud is None:
        raise ObjetoNoVisibleError
    if not puede_reenviar_enlace_seguimiento(actor):
        raise PermissionDenied(
            "No tenés permiso para reenviar enlaces privados de seguimiento."
        )
    if not es_solicitud_evento_externa(solicitud):
        raise ValidationError(
            "Esta solicitud pertenece a una cuenta interna y no utiliza enlace de seguimiento."
        )

    with transaction.atomic():
        TramiteBase.objects.select_for_update().get(pk=solicitud.tramite_base_id)
        solicitud = (
            SolicitudFacturacion.objects.select_related("tramite_base", "evento_publico")
            .get(pk=solicitud.pk)
        )
        ventana = timezone.now() - timedelta(seconds=COOLDOWN_REENVIO_SEGUIMIENTO_SEGUNDOS)
        if EnvioCorreoSeguimientoEvento.objects.filter(
            solicitud=solicitud,
            tipo=MotivoEmisionEnlaceEvento.REENVIO_MANUAL,
            estado=EstadoEnvioCorreoSeguimiento.ENVIADO,
            creado_en__gte=ventana,
        ).exists():
            raise CooldownReenvioEnlaceError(
                "Ya se reenvió el enlace de seguimiento hace menos de un minuto. "
                "Esperá unos segundos antes de volver a intentarlo."
            )
        enlace, token_plano = emitir_enlace_seguimiento(
            solicitud=solicitud,
            motivo=MotivoEmisionEnlaceEvento.REENVIO_MANUAL,
            emitido_por_id=actor.subject_id,
            revocar_anteriores=True,
        )

    return _despachar_correo_seguimiento(
        enlace_id=enlace.pk,
        solicitud_id=solicitud.pk,
        destinatario=solicitud.correo_solicitante,
        tipo=MotivoEmisionEnlaceEvento.REENVIO_MANUAL,
        token_plano=token_plano,
        actor_id=actor.subject_id,
    )


def _clave_rl_seguimiento(accion: str, ip: str) -> str:
    ip_hash = hashlib.sha256((ip or "desconocida").encode("utf-8")).hexdigest()[:24]
    return f"fac:evseg:rl:{accion}:{ip_hash}"


def _limites_rl_seguimiento(accion: str) -> tuple[int, int]:
    if accion == "invalido":
        limite = int(
            getattr(
                settings,
                "EVENTO_SEGUIMIENTO_RL_INVALIDO_MAX",
                RL_SEGUIMIENTO_INVALIDO_MAX_DEFECTO,
            )
        )
        ventana = int(
            getattr(
                settings,
                "EVENTO_SEGUIMIENTO_RL_INVALIDO_VENTANA",
                RL_SEGUIMIENTO_INVALIDO_VENTANA_DEFECTO,
            )
        )
        return max(1, limite), max(1, ventana)
    limite = int(
        getattr(
            settings,
            "EVENTO_SEGUIMIENTO_RL_ESCRITURA_MAX",
            RL_SEGUIMIENTO_ESCRITURA_MAX_DEFECTO,
        )
    )
    ventana = int(
        getattr(
            settings,
            "EVENTO_SEGUIMIENTO_RL_ESCRITURA_VENTANA",
            RL_SEGUIMIENTO_ESCRITURA_VENTANA_DEFECTO,
        )
    )
    return max(1, limite), max(1, ventana)


def _consumir_rl_seguimiento(accion: str, ip: str) -> bool:
    limite, ventana = _limites_rl_seguimiento(accion)
    clave = _clave_rl_seguimiento(accion, ip)
    if cache.add(clave, 1, timeout=ventana):
        return True
    try:
        actual = cache.incr(clave)
    except ValueError:
        cache.set(clave, 1, timeout=ventana)
        return True
    return actual <= limite


def ip_excedio_fallos_seguimiento(ip: str) -> bool:
    limite, _ = _limites_rl_seguimiento("invalido")
    actual = cache.get(_clave_rl_seguimiento("invalido", ip)) or 0
    return int(actual) >= limite


def consumir_rate_limit_escritura_seguimiento(ip: str) -> bool:
    return _consumir_rl_seguimiento("escritura", ip)


def resolver_enlace_seguimiento(
    token_plano: str,
    *,
    ip: str,
    registrar_acceso: bool = True,
) -> tuple[EnlaceSeguimientoEvento, SolicitudFacturacion]:
    """Resuelve y valida un token privado aplicando rate-limit por IP ante fallos."""
    if ip_excedio_fallos_seguimiento(ip):
        raise RateLimitSeguimientoError(
            "Se detectaron demasiados intentos inválidos. Esperá unos minutos antes de reintentar."
        )

    limpio = (token_plano or "").strip()
    if not _TOKEN_RE.fullmatch(limpio):
        if not _consumir_rl_seguimiento("invalido", ip):
            raise RateLimitSeguimientoError(
                "Se detectaron demasiados intentos inválidos. "
                "Esperá unos minutos antes de reintentar."
            )
        raise EnlaceNoDisponibleError("Enlace de seguimiento no disponible o vencido.")

    token_hash = hashear_token_seguimiento(limpio)
    ahora = timezone.now()
    enlace = (
        EnlaceSeguimientoEvento.objects.select_related(
            "solicitud__tramite_base",
            "solicitud__evento_publico",
            "solicitud__documento_comprobante_inicial",
        )
        .filter(token_hash=token_hash)
        .first()
    )
    if (
        enlace is None
        or enlace.revocado_en is not None
        or enlace.vence_en <= ahora
        or not es_solicitud_evento_externa(enlace.solicitud)
        or enlace.solicitud.estado == EstadoSolicitudFacturacion.BORRADOR_TECNICO
    ):
        if not _consumir_rl_seguimiento("invalido", ip):
            raise RateLimitSeguimientoError(
                "Se detectaron demasiados intentos inválidos. "
                "Esperá unos minutos antes de reintentar."
            )
        raise EnlaceNoDisponibleError("Enlace de seguimiento no disponible o vencido.")

    if registrar_acceso:
        EnlaceSeguimientoEvento.objects.filter(pk=enlace.pk).update(ultimo_acceso_en=ahora)
        enlace.ultimo_acceso_en = ahora

    return enlace, enlace.solicitud


def _bloquear_por_token(token_plano: str) -> tuple[EnlaceSeguimientoEvento, SolicitudFacturacion]:
    """Bloquea cabecera, solicitud y verifica vigencia del token dentro de una transacción."""
    limpio = (token_plano or "").strip()
    if not _TOKEN_RE.fullmatch(limpio):
        raise EnlaceNoDisponibleError("Enlace de seguimiento no disponible o vencido.")
    token_hash = hashear_token_seguimiento(limpio)
    enlace = (
        EnlaceSeguimientoEvento.objects.select_related("solicitud__tramite_base")
        .filter(token_hash=token_hash)
        .first()
    )
    if enlace is None:
        raise EnlaceNoDisponibleError("Enlace de seguimiento no disponible o vencido.")

    base = TramiteBase.objects.select_for_update().get(pk=enlace.solicitud.tramite_base_id)
    solicitud = (
        SolicitudFacturacion.objects.operativas()
        .select_for_update()
        .filter(tramite_base=base)
        .first()
    )
    enlace = EnlaceSeguimientoEvento.objects.select_for_update().get(pk=enlace.pk)
    ahora = timezone.now()
    if (
        solicitud is None
        or enlace.revocado_en is not None
        or enlace.vence_en <= ahora
        or not es_solicitud_evento_externa(solicitud)
    ):
        raise EnlaceNoDisponibleError("Enlace de seguimiento no disponible o vencido.")
    solicitud.tramite_base = base
    return enlace, solicitud


def documento_descargable_por_enlace(
    solicitud: SolicitudFacturacion,
    documento_id: int,
) -> Documento | None:
    """Permite sólo PDF vigente de comprobantes fiscales o respaldos COMPROBANTE_COBRO propios."""
    # 1) PDF vigente de comprobantes fiscales activos de esta solicitud
    for comprobante in (
        ComprobanteExterno.objects.filter(solicitud=solicitud)
        .select_related("documento")
        .prefetch_related("actualizaciones_respaldo__nuevo")
    ):
        respaldo = respaldo_actual(comprobante)
        if (
            respaldo is not None
            and respaldo.pk == documento_id
            and respaldo.tramite_base_id == solicitud.tramite_base_id
            and respaldo.formato == "application/pdf"
        ):
            return respaldo

    # 2) Respaldos COMPROBANTE_COBRO de esta solicitud
    return Documento.objects.filter(
        pk=documento_id,
        tramite_base_id=solicitud.tramite_base_id,
        tipo=Documento.Tipo.COMPROBANTE_COBRO,
    ).first()


def _detalle_con_reglas_evento(
    evento: EventoPublicoFacturacion | None,
    detalle_usuario: str,
    categoria_nombre: str = "",
) -> str:
    texto = detalle_usuario.strip()
    if evento is not None:
        prefijo = evento.prefijo_detalle.strip()
        if prefijo and not texto.startswith(prefijo):
            texto = f"{prefijo} {texto}" if texto else prefijo
    if categoria_nombre:
        texto_sin_cat = _SUFIJO_CATEGORIA_RE.sub("", texto).strip()
        return f"{texto_sin_cat} (Categoría: {categoria_nombre})"
    return texto


def _copiar_respaldo_cobro_externo(
    solicitud: SolicitudFacturacion,
    cobro_inicial: CobroExterno,
    escrituras,
) -> Documento:
    fuente = respaldo_actual(cobro_inicial, refrescar=True)
    documentos.bloquear_serie(fuente)
    ultima_version = Documento.objects.filter(serie=fuente.serie).latest("version")
    with documentos.almacenamiento().open(fuente.archivo, "rb") as origen:
        copia = SimpleUploadedFile(fuente.nombre_original, origen.read(), fuente.formato)
    reemplaza_id = (
        ultima_version.pk
        if ultima_version.autor_id is None
        and ultima_version.procedencia == Documento.Procedencia.SOLICITANTE
        else None
    )
    return documentos.incorporar_externo_evento(
        tramite_base=solicitud.tramite_base,
        archivo=copia,
        tipo=Documento.Tipo.COMPROBANTE_COBRO,
        reemplaza_id=reemplaza_id,
        _escrituras=escrituras,
    )


def _adjuntar_externo(
    solicitud: SolicitudFacturacion,
    limpio: dict[str, Any],
    validado,
    escrituras,
) -> None:
    actual = solicitud.documento_comprobante_inicial
    if validado is not None:
        reemplaza_id = None
        if actual is not None:
            documentos.bloquear_serie(actual)
            ultima = Documento.objects.get(serie=actual.serie, sucesor__isnull=True)
            if (
                ultima.autor_id is None
                and ultima.procedencia == Documento.Procedencia.SOLICITANTE
            ):
                reemplaza_id = ultima.pk
        solicitud.documento_comprobante_inicial = documentos.incorporar_externo_evento(
            tramite_base=solicitud.tramite_base,
            archivo=validado,
            tipo=Documento.Tipo.COMPROBANTE_COBRO,
            reemplaza_id=reemplaza_id,
            _escrituras=escrituras,
        )
    elif limpio.get("retirar_comprobante"):
        solicitud.documento_comprobante_inicial = None
    elif actual is not None:
        documentos.bloquear_serie(actual)
        if actual.tramite_base_id != solicitud.tramite_base_id:
            raise ValidationError("El documento de respaldo no pertenece a la solicitud.")
        if (
            actual.tipo != Documento.Tipo.COMPROBANTE_COBRO
            or Documento.objects.filter(reemplaza=actual).exists()
        ):
            raise ValidationError(
                "El documento de respaldo fue reemplazado. Recargá el enlace de seguimiento."
            )


def corregir_solicitud_evento_por_token(
    *,
    token_plano: str,
    datos,
    version_esperada: int,
    nota_correccion: str = "",
    archivo_comprobante=None,
) -> SolicitudFacturacion:
    """Corrige una solicitud externa OBSERVADA respetando reglas del evento y cobro inicial."""
    _version(version_esperada)
    if not isinstance(nota_correccion, str):
        raise ValidationError("La aclaración de corrección debe ser texto.")
    if isinstance(datos.get("importe_factura"), float | bool):
        raise ValidationError({"importe_factura": ["Usá un importe decimal exacto."]})
    if isinstance(datos.get("importe_operacion_declarado"), float | bool):
        raise ValidationError(
            {"importe_operacion_declarado": ["Usá un importe decimal exacto."]}
        )

    validado = validar_archivo(archivo_comprobante) if archivo_comprobante is not None else None

    try:
        with operacion_documental() as escrituras:
            _, solicitud = _bloquear_por_token(token_plano)
            exigir_no_anulada(solicitud)
            if (
                solicitud.estado != EstadoSolicitudFacturacion.OBSERVADA
                or solicitud.version_concurrencia != version_esperada
            ):
                raise ConflictoConcurrenciaError(
                    "La solicitud cambió de estado. Recargá la pantalla de seguimiento."
                )

            evento = None
            if solicitud.evento_publico_id is not None:
                evento = EventoPublicoFacturacion.objects.select_for_update().get(
                    pk=solicitud.evento_publico_id
                )

            archivos = (
                {"archivo_comprobante": archivo_comprobante}
                if archivo_comprobante is not None
                else {}
            )
            form = CorregirSolicitudEventoPublicoForm(
                datos,
                archivos,
                solicitud=solicitud,
                evento=evento,
                documento_actual=bool(solicitud.documento_comprobante_inicial_id),
            )
            if not form.is_valid():
                raise ValidationError({k: list(v) for k, v in form.errors.items()})
            limpio = form.cleaned_data

            # Resolución en servidor de importe, categoría y defaults del evento.
            categoria_nombre = ""
            if evento is not None and evento.modo_importe == ModoImporteEvento.FIJO:
                importe_final = (
                    evento.importe_fijo
                    if evento.importe_fijo is not None
                    else solicitud.importe_factura
                )
            elif evento is not None and evento.modo_importe == ModoImporteEvento.CATEGORIAS:
                eleccion = limpio.get("categoria_importe")
                if eleccion == CONSERVAR_CATEGORIA_SENTINEL:
                    importe_final = solicitud.importe_factura
                else:
                    cat = (
                        evento.categorias_importe.filter(pk=eleccion, activa=True).first()
                        if str(eleccion or "").isdigit()
                        else None
                    )
                    if cat is None:
                        raise ValidationError(
                            {
                                "categoria_importe": [
                                    "La categoría elegida ya no está disponible para este evento."
                                ]
                            }
                        )
                    importe_final = cat.importe
                    categoria_nombre = cat.nombre
            else:
                importe_final = limpio.get("importe_factura")
                if not isinstance(importe_final, Decimal) or importe_final < Decimal("0.01"):
                    raise ValidationError(
                        {"importe_factura": ["Ingresá un importe válido mayor o igual a $ 0,01."]}
                    )

            centro_costo_final = (
                evento.centro_costo_defecto
                if (evento is not None and evento.centro_costo_defecto)
                else limpio["centro_costo"]
            )
            producto_final = (
                evento.producto_servicio_defecto
                if (evento is not None and evento.producto_servicio_defecto)
                else limpio["producto_servicio"]
            )
            detalle_final = _detalle_con_reglas_evento(
                evento,
                limpio["detalle_factura"],
                categoria_nombre=categoria_nombre,
            )
            presento = (
                True
                if (evento is not None and evento.comprobante_pago_obligatorio)
                else bool(limpio.get("presento_comprobante_pago"))
            )
            modalidad_cobro = limpio.get("modalidad_cobro") or (
                "" if presento else ModalidadCobro.CUENTA_CORRIENTE
            )
            if presento and modalidad_cobro not in MEDIOS_PAGO_EFECTIVOS:
                raise ValidationError(
                    {
                        "modalidad_cobro": [
                            "Si ya realizaste el pago, elegí un medio de cobro efectivo "
                            "(no Cuenta corriente)."
                        ]
                    }
                )
            limpio["modalidad_cobro"] = modalidad_cobro

            antes = _serializar(solicitud)
            observacion = solicitud.observacion_vigente
            prev_doc = solicitud.documento_comprobante_inicial
            cobro_inicial = (
                _cobro_declaracion_inicial(solicitud, prev_doc)
                if solicitud.presento_comprobante_pago
                else None
            )
            accion_cobro = None

            def _aplicar_campos() -> None:
                solicitud.email_envio_factura = limpio["email_envio_factura"].strip()
                solicitud.nombre_solicitante = limpio["nombre_solicitante"]
                solicitud.cuit_receptor = limpio["cuit_receptor"]
                solicitud.nombre_receptor = limpio["nombre_receptor"]
                solicitud.condicion_iva = limpio["condicion_iva"]
                solicitud.detalle_factura = detalle_final
                solicitud.importe_factura = importe_final
                solicitud.producto_servicio = producto_final
                solicitud.modalidad_cobro = limpio["modalidad_cobro"]
                solicitud.observaciones = (limpio.get("observaciones") or "").strip()
                solicitud.presento_comprobante_pago = presento
                solicitud.fecha_operacion_declarada = (
                    limpio["fecha_operacion_declarada"] if presento else None
                )
                solicitud.numero_operacion_declarado = (
                    limpio["numero_operacion_declarado"].strip() if presento else ""
                )
                solicitud.importe_operacion_declarado = (
                    limpio["importe_operacion_declarado"] if presento else None
                )
                solicitud.tramite_base.centro_costo_codigo = centro_costo_final

            if cobro_inicial is None:
                if presento:
                    _exigir_operacion_cobro_disponible(
                        limpio["modalidad_cobro"],
                        limpio["numero_operacion_declarado"].strip(),
                    )
                    accion_cobro = "crear"
                _aplicar_campos()
                _adjuntar_externo(solicitud, limpio, validado, escrituras)
            elif presento:
                numero_op = limpio["numero_operacion_declarado"].strip()
                cambio_datos = (
                    cobro_inicial.medio != limpio["modalidad_cobro"]
                    or cobro_inicial.numero_operacion != numero_op
                    or cobro_inicial.fecha_operacion != limpio["fecha_operacion_declarada"]
                    or cobro_inicial.importe != limpio["importe_operacion_declarado"]
                )
                cambio_archivo = validado is not None
                if cambio_datos or cambio_archivo:
                    if cobro_inicial.resultado == "CONFIRMADO":
                        raise ValidationError(
                            "No podés modificar los datos ni el comprobante de un pago ya "
                            "confirmado por Cooperadora."
                        )
                    if (
                        cobro_inicial.cobro_original.actor_id is not None
                        or cobro_inicial.cobro_original.procedencia != "SOLICITANTE"
                    ):
                        raise ValidationError(
                            "Este cobro fue registrado por Cooperadora y no puede modificarse "
                            "desde la corrección de la solicitud."
                        )
                    _exigir_operacion_cobro_disponible(
                        limpio["modalidad_cobro"], numero_op, excluir_pk=cobro_inicial.pk
                    )
                    _aplicar_campos()
                    if cambio_archivo:
                        _adjuntar_externo(solicitud, limpio, validado, escrituras)
                    else:
                        solicitud.documento_comprobante_inicial = _copiar_respaldo_cobro_externo(
                            solicitud, cobro_inicial, escrituras
                        )
                    accion_cobro = "sustituir"
                else:
                    _aplicar_campos()
                    _adjuntar_externo(solicitud, limpio, validado, escrituras)
            else:
                if not limpio.get("retirar_comprobante"):
                    raise ValidationError(
                        {
                            "retirar_comprobante": [
                                "Si ya no declarás un pago inicial, marcá retirar el comprobante "
                                "de respaldo vigente."
                            ]
                        }
                    )
                if cobro_inicial.resultado != "PENDIENTE":
                    raise ValidationError(
                        "No podés retirar el pago inicial porque ya fue verificado por Cooperadora."
                    )
                if prev_doc is None or cobro_inicial.documento_id != prev_doc.pk:
                    raise ValidationError(
                        "El cobro asociado fue corregido en forma independiente y no puede "
                        "retirarse desde la solicitud."
                    )
                _aplicar_campos()
                solicitud.documento_comprobante_inicial = None
                solicitud.fecha_operacion_declarada = None
                solicitud.numero_operacion_declarado = ""
                solicitud.importe_operacion_declarado = None
                accion_cobro = "retirar"

            solicitud.tramite_base.save(update_fields=["centro_costo_codigo"])
            solicitud.estado = EstadoSolicitudFacturacion.PRESENTADA
            solicitud.observacion_vigente = ""
            solicitud.version_concurrencia += 1
            _validar_modelo(solicitud)
            solicitud.save()

            nota_limpia = nota_correccion.strip()
            evento_fact = EventoFacturacion.objects.create(
                solicitud=solicitud,
                actor=None,
                tipo_evento="CORRECCION",
                estado_resultante=solicitud.estado,
                motivo_o_detalle=nota_limpia,
                snapshot_datos={
                    "esquema_version": 1,
                    "tipo_evento": "CORRECCION",
                    "version_anterior": antes["version_concurrencia"],
                    "version_resultante": solicitud.version_concurrencia,
                    "antes": antes,
                    "despues": _serializar(solicitud),
                    "observacion_atendida": observacion,
                    "nota_correccion": nota_limpia,
                },
            )

            if accion_cobro == "crear":
                CobroExterno.objects.create(
                    solicitud=solicitud,
                    medio=solicitud.modalidad_cobro,
                    numero_operacion=solicitud.numero_operacion_declarado.strip(),
                    fecha_operacion=solicitud.fecha_operacion_declarada,
                    importe=solicitud.importe_operacion_declarado,
                    documento=solicitud.documento_comprobante_inicial,
                    actor=None,
                    procedencia="SOLICITANTE",
                )
            elif accion_cobro == "sustituir":
                CobroExterno.objects.filter(pk=cobro_inicial.pk).update(sustituido=True)
                motivo_cobro = (
                    nota_limpia
                    or "Actualización de pago declarado al corregir la solicitud observada."
                )[:2000]
                CobroExterno.objects.create(
                    solicitud=solicitud,
                    medio=solicitud.modalidad_cobro,
                    numero_operacion=solicitud.numero_operacion_declarado.strip(),
                    fecha_operacion=solicitud.fecha_operacion_declarada,
                    importe=solicitud.importe_operacion_declarado,
                    documento=solicitud.documento_comprobante_inicial,
                    actor=None,
                    procedencia="SOLICITANTE",
                    reemplaza=cobro_inicial,
                    motivo_correccion=motivo_cobro,
                )
            elif accion_cobro == "retirar":
                CobroExterno.objects.filter(pk=cobro_inicial.pk).update(
                    sustituido=True, retirado=True
                )

            from avisos.models import TipoAviso
            from avisos.services import programar_aviso_facturacion

            programar_aviso_facturacion(
                TipoAviso.SOLICITUD_FACTURACION_CORREGIDA, evento_fact.pk
            )
    except IntegrityError as exc:
        _traducir_colision_cobro(exc)
        raise
    return solicitud


def puede_corregir_cobro_evento_externo(cobro: CobroExterno) -> bool:
    """Sólo permite corregir cobros propios del participante que no estén confirmados."""
    if cobro.sustituido:
        return False
    if cobro.solicitud.estado == EstadoSolicitudFacturacion.ANULADA:
        return False
    if cobro.resultado == "CONFIRMADO":
        return False
    original = cobro.cobro_original
    return original.actor_id is None and original.procedencia == "SOLICITANTE"


def informar_cobro_evento_por_token(
    *,
    token_plano: str,
    datos,
    archivo,
) -> CobroExterno:
    """Registra cobro posterior sin cuenta (PRESENTADA, OBSERVADA o CERRADA; nunca ANULADA)."""
    if isinstance(datos.get("importe"), float | bool):
        raise ValidationError({"importe": ["Usá un importe decimal exacto."]})
    archivos = {"archivo": archivo} if archivo is not None else {}
    form = CobroEventoExternoForm(datos, archivos)
    if not form.is_valid():
        raise ValidationError({k: list(v) for k, v in form.errors.items()})
    d = form.cleaned_data
    validado = validar_archivo(d["archivo"])

    try:
        with operacion_documental() as escrituras:
            _, solicitud = _bloquear_por_token(token_plano)
            exigir_no_anulada(solicitud)
            if CobroExterno.objects.filter(
                medio=d["medio"], numero_operacion=d["numero_operacion"]
            ).exists():
                raise ValidationError(
                    {"numero_operacion": ["Esa operación de cobro ya está registrada."]}
                )
            documento = documentos.incorporar_externo_evento(
                tramite_base=solicitud.tramite_base,
                archivo=validado,
                tipo=Documento.Tipo.COMPROBANTE_COBRO,
                _escrituras=escrituras,
            )
            cobro = CobroExterno.objects.create(
                solicitud=solicitud,
                medio=d["medio"],
                numero_operacion=d["numero_operacion"],
                fecha_operacion=d["fecha_operacion"],
                importe=d["importe"],
                documento=documento,
                actor=None,
                procedencia="SOLICITANTE",
            )
            from avisos.models import TipoAviso
            from avisos.services import programar_aviso_facturacion

            programar_aviso_facturacion(TipoAviso.COBRO_INFORMADO, cobro.pk)
            return cobro
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
        if constraint in {
            "uq_cobro_operacion_global",
            "facturacion_cobroexterno_documento_id_key",
        }:
            raise ConflictoConcurrenciaError(
                "Esa operación o documento de respaldo ya está registrado."
            ) from exc
        raise


def corregir_cobro_evento_por_token(
    *,
    token_plano: str,
    cobro_id: int,
    datos,
    archivo=None,
) -> CobroExterno:
    """Reemplaza un cobro propio no confirmado creando sucesor PENDIENTE y aviso a Cooperadora."""
    if isinstance(datos.get("importe"), float | bool):
        raise ValidationError({"importe": ["Usá un importe decimal exacto."]})
    archivos = {"archivo": archivo} if archivo is not None else {}
    form = CorregirCobroEventoExternoForm(datos, archivos)
    if not form.is_valid():
        raise ValidationError({k: list(v) for k, v in form.errors.items()})
    d = form.cleaned_data
    validado = validar_archivo(d["archivo"]) if d.get("archivo") is not None else None

    try:
        with operacion_documental() as escrituras:
            _, solicitud = _bloquear_por_token(token_plano)
            exigir_no_anulada(solicitud)
            previo = (
                CobroExterno.objects.select_for_update()
                .filter(pk=cobro_id, solicitud=solicitud)
                .first()
            )
            if previo is None:
                raise ObjetoNoVisibleError
            if not puede_corregir_cobro_evento_externo(previo):
                raise PermissionDenied("No podés modificar este cobro.")
            if (
                CobroExterno.objects.exclude(pk=previo.pk)
                .filter(medio=d["medio"], numero_operacion=d["numero_operacion"])
                .exists()
            ):
                raise ValidationError(
                    {"numero_operacion": ["Esa operación ya está registrada en otro cobro."]}
                )

            anterior = respaldo_actual(previo, refrescar=True)
            documentos.bloquear_serie(anterior)
            ultima_version = Documento.objects.filter(serie=anterior.serie).latest("version")
            if validado is None:
                if documento_retirado_sin_uso(solicitud, anterior, refrescar=True):
                    raise ValidationError(
                        {
                            "archivo": [
                                "El respaldo anterior fue retirado. Adjuntá un comprobante nuevo."
                            ]
                        }
                    )
                with documentos.almacenamiento().open(anterior.archivo, "rb") as origen:
                    archivo_para_incorporar = SimpleUploadedFile(
                        anterior.nombre_original, origen.read(), anterior.formato
                    )
            else:
                archivo_para_incorporar = validado

            reemplaza_id = (
                ultima_version.pk
                if ultima_version.autor_id is None
                and ultima_version.procedencia == Documento.Procedencia.SOLICITANTE
                else None
            )

            CobroExterno.objects.filter(pk=previo.pk).update(sustituido=True)
            documento = documentos.incorporar_externo_evento(
                tramite_base=solicitud.tramite_base,
                archivo=archivo_para_incorporar,
                tipo=Documento.Tipo.COMPROBANTE_COBRO,
                reemplaza_id=reemplaza_id,
                _escrituras=escrituras,
            )
            cobro = CobroExterno.objects.create(
                solicitud=solicitud,
                medio=d["medio"],
                numero_operacion=d["numero_operacion"],
                fecha_operacion=d["fecha_operacion"],
                importe=d["importe"],
                documento=documento,
                actor=None,
                procedencia="SOLICITANTE",
                reemplaza=previo,
                motivo_correccion=d["motivo"],
            )
            from avisos.models import TipoAviso
            from avisos.services import programar_aviso_facturacion

            programar_aviso_facturacion(TipoAviso.COBRO_INFORMADO, cobro.pk)
            return cobro
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
        if constraint in {
            "uq_cobro_operacion_global",
            "facturacion_cobroexterno_reemplaza_id_key",
        }:
            raise ConflictoConcurrenciaError(
                "El cobro o la operación cambió. Recargá el enlace."
            ) from exc
        raise
