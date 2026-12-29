"""Envío, validación, exclusión y conciliación de correos para avisos."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from email.utils import parseaddr
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import URLValidator, validate_email
from django.db import OperationalError, connection
from django.db.models import F, Model
from django.template.loader import render_to_string
from django.utils import timezone

from avisos.configuracion import destinatarios_habilitados
from avisos.eventos_facturacion import FUENTES_FACTURACION, hecho_facturacion_autorizado
from avisos.eventos_gasto import hecho_gasto_autorizado, titulo_evento_gasto
from avisos.models import (
    TIPOS_FACTURACION,
    TIPOS_GASTO_CON_ORIGEN,
    Aviso,
    EstadoIntencionCorreo,
    IntencionCorreo,
    TipoAviso,
)
from avisos.permisos import (
    TIPOS_AVISO_ADMITIDOS,
    TIPOS_AVISO_POR_CIRCUITO,
    evaluar_autorizacion_aviso,
    fecha_observacion_factura_vigente,
    observacion_facturacion_vigente,
)
from comunes.models import Circuito
from facturacion.models import CobroExterno
from gastos.models import DecisionGasto, EventoPagoExterno, SolicitudGasto
from identidad.services import actor_para_usuario

logger = logging.getLogger(__name__)
User = get_user_model()

ADVISORY_LOCK_NAMESPACE = 127029
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class ConfiguracionCorreoInvalida(Exception):
    """Configuración inválida para construir o remitir avisos por correo."""

    def __init__(self, codigo: str) -> None:
        super().__init__(codigo)
        self.codigo = codigo


class ConciliacionError(Exception):
    """Error al intentar conciliar una intención de correo."""


@dataclass(frozen=True, slots=True)
class ResultadoEnvio:
    """Resumen acotado del intento de envío para una intención."""

    intencion_id: int
    estado: str
    ejecutado: bool
    codigo: str = ""


def _lock_key_intencion(intencion_id: int) -> int:
    return (ADVISORY_LOCK_NAMESPACE << 32) | int(intencion_id)


@contextmanager
def _advisory_lock_intencion(intencion_id: int) -> Iterator[bool]:
    """Exclusión no bloqueante por intención usando advisory lock de sesión en PostgreSQL."""
    if connection.vendor != "postgresql":
        yield True
        return

    key = _lock_key_intencion(intencion_id)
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
                    "No se pudo liberar advisory lock de sesion para intencion_id=%s",
                    intencion_id,
                )


def validar_url_base_avisos(raw_url: str | None = None) -> str:
    """Valida y normaliza AVISOS_PUBLIC_BASE_URL como raíz HTTPS o HTTP loopback."""
    valor = (
        getattr(settings, "AVISOS_PUBLIC_BASE_URL", "")
        if raw_url is None
        else raw_url
    )
    if valor is None or not isinstance(valor, str):
        raise ConfiguracionCorreoInvalida("config_url_invalida")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in valor):
        raise ConfiguracionCorreoInvalida("config_url_invalida")

    url = valor.strip()
    if not url or any(ch.isspace() for ch in url):
        raise ConfiguracionCorreoInvalida("config_url_invalida")

    try:
        URLValidator(schemes=["http", "https"])(url)
    except ValidationError as exc:
        raise ConfiguracionCorreoInvalida("config_url_invalida") from exc

    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ConfiguracionCorreoInvalida("config_url_invalida") from exc

    if parsed.username is not None or parsed.password is not None:
        raise ConfiguracionCorreoInvalida("config_url_invalida")
    if parsed.query or parsed.fragment:
        raise ConfiguracionCorreoInvalida("config_url_invalida")
    if parsed.path not in ("", "/"):
        raise ConfiguracionCorreoInvalida("config_url_invalida")
    if parsed.netloc.endswith(":"):
        raise ConfiguracionCorreoInvalida("config_url_invalida")
    if port is not None and not (1 <= port <= 65535):
        raise ConfiguracionCorreoInvalida("config_url_invalida")

    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ConfiguracionCorreoInvalida("config_url_invalida")

    if scheme == "https":
        pass
    elif scheme == "http":
        if hostname not in LOOPBACK_HOSTS:
            raise ConfiguracionCorreoInvalida("config_url_invalida")
    else:
        raise ConfiguracionCorreoInvalida("config_url_invalida")

    return f"{scheme}://{parsed.netloc}"


def validar_remitente_avisos(raw_from: str | None = None) -> str:
    """Valida DEFAULT_FROM_EMAIL y devuelve el remitente configurado."""
    valor = (
        getattr(settings, "DEFAULT_FROM_EMAIL", "")
        if raw_from is None
        else raw_from
    )
    if valor is None or not isinstance(valor, str) or "\r" in valor or "\n" in valor:
        raise ConfiguracionCorreoInvalida("config_from_invalido")
    remitente = valor.strip()
    if not remitente:
        raise ConfiguracionCorreoInvalida("config_from_invalido")

    _, direccion = parseaddr(remitente)
    if not direccion:
        raise ConfiguracionCorreoInvalida("config_from_invalido")

    try:
        validate_email(direccion)
    except ValidationError as exc:
        raise ConfiguracionCorreoInvalida("config_from_invalido") from exc

    return remitente


def _marcar_resultado_seguro(
    intencion_id: int,
    estado: str,
    codigo: str,
    *,
    aceptado_en=None,
) -> bool:
    """Actualiza el estado de la intención sin propagar errores de persistencia."""
    ahora = timezone.now()
    campos: dict = {
        "estado": estado,
        "codigo_resultado": codigo[:64],
        "actualizada_en": ahora,
    }
    if aceptado_en is not None:
        campos["aceptado_en"] = aceptado_en
    try:
        IntencionCorreo.objects.filter(pk=intencion_id).update(**campos)
        return True
    except Exception:
        logger.error(
            "Error al persistir resultado de correo intencion_id=%s estado_objetivo=%s",
            intencion_id,
            estado,
        )
        return False


def _vigencia_correo(aviso: Aviso) -> tuple[str, datetime | None]:
    """Devuelve el motivo de omisión y la fecha de revisión de Gastos, si aplica."""
    if aviso.tipo == TipoAviso.FACTURA_OBSERVADA_GASTO:
        fecha_revision = fecha_observacion_factura_vigente(aviso.revision_documento_id)
        return ("" if fecha_revision else "observacion_vencida"), fecha_revision
    if aviso.tipo == TipoAviso.SOLICITUD_FACTURACION_OBSERVADA:
        vigente = observacion_facturacion_vigente(aviso.evento_facturacion_id)
        return ("" if vigente else "observacion_vencida"), None
    if aviso.tipo == TipoAviso.COBRO_INFORMADO and CobroExterno.todos.filter(
        pk=aviso.origen_facturacion_id, sustituido=True,
    ).exists():
        return "cobro_reemplazado", None
    return "", None


def _terminar_antes_del_envio(intencion_id: int, estado: str, codigo: str) -> ResultadoEnvio:
    persistido = _marcar_resultado_seguro(intencion_id, estado, codigo)
    return ResultadoEnvio(
        intencion_id=intencion_id,
        estado=estado if persistido else EstadoIntencionCorreo.EN_PROCESO,
        ejecutado=True, codigo=codigo,
    )


def _validar_direccion_intento(intencion_id: int, direccion: str) -> None:
    IntencionCorreo.objects.filter(pk=intencion_id).update(
        direccion_ultimo_intento=direccion[:254],
        actualizada_en=timezone.now(),
    )
    validate_email(direccion)


def _construir_mensaje(
    *,
    solicitud: SolicitudGasto | None,
    enlace: str,
    remitente: str,
    destinatario_email: str,
    aviso: Aviso | None = None,
    decision: DecisionGasto | None = None,
    evento_pago: EventoPagoExterno | None = None,
    fecha_revision: datetime | None = None,
    evento_facturacion: Model | None = None,
    evento_gasto: Model | None = None,
) -> EmailMultiAlternatives:
    tipo = aviso.tipo if aviso is not None else TipoAviso.NUEVA_SOLICITUD_GASTO
    if tipo == TipoAviso.SOLICITUD_FACTURACION_OBSERVADA:
        if evento_facturacion is None or evento_facturacion.solicitud_id != aviso.solicitud_id:
            raise ValueError("Observación de Facturación inconsistente.")
        numero = evento_facturacion.numero_visible
        fecha_evento = timezone.localtime(evento_facturacion.fecha_hora)
        asunto = f"[SysCoop · Cooperadora UTN FRRe] Solicitud de facturación #{numero} observada"
        contexto = {
            "numero": numero,
            "fecha_evento": fecha_evento.strftime("%d/%m/%Y %H:%M"),
            "enlace": enlace,
        }
        plantilla = "solicitud_facturacion_observada"
    elif tipo in FUENTES_FACTURACION:
        if (
            evento_facturacion is None
            or evento_facturacion.solicitud_aviso_id != aviso.solicitud_id
        ):
            raise ValueError("Hecho de Facturación inconsistente.")
        titulo = FUENTES_FACTURACION[tipo].titulo
        numero = evento_facturacion.numero_visible
        asunto = f"[SysCoop · Cooperadora UTN FRRe] {titulo} · solicitud #{numero}"
        contexto = {
            "titulo": titulo,
            "numero": numero,
            "fecha_evento": timezone.localtime(evento_facturacion.fecha_evento).strftime(
                "%d/%m/%Y %H:%M",
            ),
            "enlace": enlace,
        }
        plantilla = "evento_facturacion"
    elif tipo in TIPOS_GASTO_CON_ORIGEN:
        if evento_gasto is None or evento_gasto.solicitud_aviso_id != aviso.solicitud_id:
            raise ValueError("Hecho de Gastos inconsistente.")
        titulo = titulo_evento_gasto(tipo, es_reemplazo=evento_gasto.es_reemplazo)
        asunto = f"[SysCoop · Cooperadora UTN FRRe] {titulo} · solicitud #{aviso.solicitud_id}"
        fecha_local = timezone.localtime(evento_gasto.fecha_evento)
        es_respaldo = tipo == TipoAviso.RESPALDO_GASTO_INCORPORADO
        contexto = {
            "titulo": titulo,
            "numero": aviso.solicitud_id,
            "fecha_evento": fecha_local.strftime("%d/%m/%Y %H:%M"),
            "enlace": enlace,
            "accion": "Ver documentos" if es_respaldo else "Ver solicitud",
        }
        plantilla = "evento_gasto"
    elif solicitud is None:
        raise ValueError("Falta la solicitud de gasto para construir el mensaje.")
    elif tipo == TipoAviso.DECISION_SOLICITUD_GASTO:
        if decision is None or decision.solicitud_id != solicitud.pk:
            raise ValueError("Decisión inconsistente para construir mensaje de aviso.")
        fecha_local = timezone.localtime(decision.fecha)
        fecha_texto = fecha_local.strftime("%d/%m/%Y %H:%M")
        estado_resultante = decision.get_estado_resultante_display()
        asunto = (
            f"[SysCoop · Cooperadora UTN FRRe] Decisión sobre solicitud de gasto #{solicitud.pk}"
        )
        contexto = {
            "numero": solicitud.pk,
            "resultado_evento": estado_resultante,
            "fecha_evento": fecha_texto,
            "enlace": enlace,
        }
        plantilla = "decision_solicitud"
    elif tipo == TipoAviso.PAGO_EXTERNO_REGISTRADO:
        if (
            evento_pago is None
            or evento_pago.pago_id is None
            or evento_pago.pago.solicitud_id != solicitud.pk
        ):
            raise ValueError(
                "Evento de pago inconsistente para construir mensaje de aviso."
            )
        fecha_local = timezone.localtime(evento_pago.fecha_hora)
        fecha_texto = fecha_local.strftime("%d/%m/%Y %H:%M")
        asunto = (
            "[SysCoop · Cooperadora UTN FRRe] "
            f"Registro de pago externo de solicitud de gasto #{solicitud.pk}"
        )
        contexto = {
            "numero": solicitud.pk,
            "fecha_registro": fecha_texto,
            "enlace": enlace,
        }
        plantilla = "pago_externo_registrado"
    elif tipo == TipoAviso.FACTURA_OBSERVADA_GASTO:
        if fecha_revision is None:
            raise ValueError("Falta la fecha de revisión de la factura observada.")
        asunto = (
            "[SysCoop · Cooperadora UTN FRRe] "
            f"Factura observada de solicitud de gasto #{solicitud.pk}"
        )
        contexto = {
            "numero": solicitud.pk,
            "fecha_revision": timezone.localtime(fecha_revision).strftime("%d/%m/%Y %H:%M"),
            "enlace": enlace,
        }
        plantilla = "factura_observada"
    else:
        fecha_local = timezone.localtime(solicitud.fecha_creacion)
        fecha_texto = fecha_local.strftime("%d/%m/%Y %H:%M")
        asunto = f"[SysCoop · Cooperadora UTN FRRe] Nueva solicitud de gasto #{solicitud.pk}"
        contexto = {
            "numero": solicitud.pk,
            "fecha_presentacion": fecha_texto,
            "enlace_servidor": enlace,
        }
        plantilla = "nueva_solicitud"

    cuerpo_texto = render_to_string(f"avisos/email/{plantilla}.txt", contexto)
    cuerpo_html = render_to_string(f"avisos/email/{plantilla}.html", contexto)
    mensaje = EmailMultiAlternatives(
        subject=asunto,
        body=cuerpo_texto,
        from_email=remitente,
        to=[destinatario_email],
    )
    mensaje.attach_alternative(cuerpo_html, "text/html")
    return mensaje


def procesar_intencion_correo(intencion_id: int) -> ResultadoEnvio:
    """Reclama atómicamente una intención elegible, revalida y ejecuta el envío SMTP."""
    if not getattr(settings, "AVISOS_EMAIL_ENABLED", False):
        return ResultadoEnvio(
            intencion_id=intencion_id,
            estado=EstadoIntencionCorreo.PENDIENTE,
            ejecutado=False,
            codigo="canal_deshabilitado",
        )

    with _advisory_lock_intencion(intencion_id) as adquirido:
        if not adquirido:
            return ResultadoEnvio(
                intencion_id=intencion_id,
                estado=EstadoIntencionCorreo.EN_PROCESO,
                ejecutado=False,
                codigo="emisor_activo",
            )

        ahora = timezone.now()
        actualizadas = IntencionCorreo.objects.filter(
            pk=intencion_id,
            estado__in=[
                EstadoIntencionCorreo.PENDIENTE,
                EstadoIntencionCorreo.FALLIDO,
            ],
        ).update(
            estado=EstadoIntencionCorreo.EN_PROCESO,
            intentos=F("intentos") + 1,
            ultimo_intento_en=ahora,
            actualizada_en=ahora,
            codigo_resultado="",
        )
        if actualizadas == 0:
            estado_actual = (
                IntencionCorreo.objects.filter(pk=intencion_id)
                .values_list("estado", flat=True)
                .first()
                or ""
            )
            return ResultadoEnvio(
                intencion_id=intencion_id,
                estado=estado_actual,
                ejecutado=False,
                codigo="no_reclamable",
            )

        intencion = IntencionCorreo.objects.select_related("aviso").get(pk=intencion_id)
        aviso = intencion.aviso
        if aviso.tipo not in TIPOS_AVISO_ADMITIDOS:
            _marcar_resultado_seguro(
                intencion_id,
                EstadoIntencionCorreo.OMITIDO,
                "tipo_desconocido",
            )
            return ResultadoEnvio(
                intencion_id=intencion_id,
                estado=EstadoIntencionCorreo.OMITIDO,
                ejecutado=True,
                codigo="tipo_desconocido",
            )

        destinatario = User.objects.filter(pk=aviso.destinatario_id)
        es_facturacion = aviso.tipo in TIPOS_FACTURACION
        es_evento_gasto = aviso.tipo in TIPOS_GASTO_CON_ORIGEN
        usa_hecho = es_facturacion or es_evento_gasto
        solicitud = (
            None if usa_hecho else SolicitudGasto.objects.filter(pk=aviso.solicitud_id).first()
        )
        if not usa_hecho and solicitud is None:
            _marcar_resultado_seguro(
                intencion_id,
                EstadoIntencionCorreo.OMITIDO,
                "solicitud_inexistente",
            )
            return ResultadoEnvio(
                intencion_id=intencion_id,
                estado=EstadoIntencionCorreo.OMITIDO,
                ejecutado=True,
                codigo="solicitud_inexistente",
            )

        decision: DecisionGasto | None = None
        evento_pago: EventoPagoExterno | None = None
        if aviso.tipo == TipoAviso.DECISION_SOLICITUD_GASTO:
            if aviso.evento_pago_id is not None:
                _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.OMITIDO,
                    "aviso_inconsistente",
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=EstadoIntencionCorreo.OMITIDO,
                    ejecutado=True,
                    codigo="aviso_inconsistente",
                )
            if aviso.decision_id is None:
                _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.OMITIDO,
                    "decision_inexistente",
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=EstadoIntencionCorreo.OMITIDO,
                    ejecutado=True,
                    codigo="decision_inexistente",
                )
            decision = DecisionGasto.objects.filter(pk=aviso.decision_id).first()
            if decision is None:
                _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.OMITIDO,
                    "decision_inexistente",
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=EstadoIntencionCorreo.OMITIDO,
                    ejecutado=True,
                    codigo="decision_inexistente",
                )
            if decision.solicitud_id != solicitud.pk:
                _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.OMITIDO,
                    "decision_inconsistente",
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=EstadoIntencionCorreo.OMITIDO,
                    ejecutado=True,
                    codigo="decision_inconsistente",
                )
        elif aviso.tipo == TipoAviso.PAGO_EXTERNO_REGISTRADO:
            if aviso.decision_id is not None:
                _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.OMITIDO,
                    "aviso_inconsistente",
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=EstadoIntencionCorreo.OMITIDO,
                    ejecutado=True,
                    codigo="aviso_inconsistente",
                )
            if aviso.evento_pago_id is None:
                _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.OMITIDO,
                    "evento_pago_inexistente",
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=EstadoIntencionCorreo.OMITIDO,
                    ejecutado=True,
                    codigo="evento_pago_inexistente",
                )
            evento_pago = (
                EventoPagoExterno.objects.select_related("pago")
                .filter(pk=aviso.evento_pago_id)
                .first()
            )
            if evento_pago is None:
                _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.OMITIDO,
                    "evento_pago_inexistente",
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=EstadoIntencionCorreo.OMITIDO,
                    ejecutado=True,
                    codigo="evento_pago_inexistente",
                )
            if evento_pago.pago_id is None or evento_pago.pago.solicitud_id != solicitud.pk:
                _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.OMITIDO,
                    "evento_pago_inconsistente",
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=EstadoIntencionCorreo.OMITIDO,
                    ejecutado=True,
                    codigo="evento_pago_inconsistente",
                )
        elif aviso.decision_id is not None or aviso.evento_pago_id is not None:
            _marcar_resultado_seguro(
                intencion_id,
                EstadoIntencionCorreo.OMITIDO,
                "aviso_inconsistente",
            )
            return ResultadoEnvio(
                intencion_id=intencion_id,
                estado=EstadoIntencionCorreo.OMITIDO,
                ejecutado=True,
                codigo="aviso_inconsistente",
            )

        def leer_destino_autorizado():
            user = destinatario.select_related("cuenta_local").first()
            if user is None:
                return None, None, "usuario_inexistente"
            actor = actor_para_usuario(user)
            if usa_hecho:
                autorizar_hecho = (
                    hecho_facturacion_autorizado if es_facturacion else hecho_gasto_autorizado
                )
                hecho = autorizar_hecho(aviso, actor)
                return actor, hecho, "" if hecho is not None else "sin_permisos"
            autorizado, codigo_auth = evaluar_autorizacion_aviso(
                tipo=aviso.tipo,
                actor=actor,
                destinatario_id=user.pk,
                solicitud=solicitud,
                decision=decision,
                evento_pago=evento_pago,
                revision_documento_id=aviso.revision_documento_id,
            )
            return actor, None, "" if autorizado else codigo_auth

        actor, hecho, motivo = leer_destino_autorizado()
        if motivo:
            return _terminar_antes_del_envio(intencion_id, EstadoIntencionCorreo.OMITIDO, motivo)

        motivo, fecha_revision = _vigencia_correo(aviso)
        if motivo:
            return _terminar_antes_del_envio(intencion_id, EstadoIntencionCorreo.OMITIDO, motivo)

        if hecho is not None:
            fecha_evento = hecho.fecha_evento
        elif decision is not None:
            fecha_evento = decision.fecha
        elif evento_pago is not None:
            fecha_evento = evento_pago.fecha_hora
        else:
            fecha_evento = fecha_revision or solicitud.fecha_creacion
        destinatario_habilitado = destinatarios_habilitados(destinatario, aviso.tipo, fecha_evento)
        if not destinatario_habilitado.exists():
            return _terminar_antes_del_envio(
                intencion_id, EstadoIntencionCorreo.OMITIDO, "evento_deshabilitado",
            )

        email_destinatario = (actor.email_registrado or "").strip()
        try:
            _validar_direccion_intento(intencion_id, email_destinatario)
        except ValidationError:
            return _terminar_antes_del_envio(
                intencion_id, EstadoIntencionCorreo.FALLIDO, "correo_destinatario_invalido",
            )

        try:
            base_url = validar_url_base_avisos()
            remitente = validar_remitente_avisos()
        except ConfiguracionCorreoInvalida as exc:
            _marcar_resultado_seguro(
                intencion_id,
                EstadoIntencionCorreo.FALLIDO,
                exc.codigo,
            )
            return ResultadoEnvio(
                intencion_id=intencion_id,
                estado=EstadoIntencionCorreo.FALLIDO,
                ejecutado=True,
                codigo=exc.codigo,
            )

        try:
            enlace = f"{base_url}{aviso.get_absolute_url()}"
            mensaje = _construir_mensaje(
                solicitud=solicitud,
                enlace=enlace,
                remitente=remitente,
                destinatario_email=email_destinatario,
                aviso=aviso,
                decision=decision,
                evento_pago=evento_pago,
                fecha_revision=fecha_revision,
                evento_facturacion=hecho if es_facturacion else None,
                evento_gasto=hecho if es_evento_gasto else None,
            )
            mail_conn = get_connection(fail_silently=False)
        except Exception:
            _marcar_resultado_seguro(
                intencion_id,
                EstadoIntencionCorreo.FALLIDO,
                "error_preparacion_correo",
            )
            logger.error(
                "Error al preparar envio de correo para intencion_id=%s "
                "codigo=error_preparacion_correo",
                intencion_id,
            )
            return ResultadoEnvio(
                intencion_id=intencion_id,
                estado=EstadoIntencionCorreo.FALLIDO,
                ejecutado=True,
                codigo="error_preparacion_correo",
            )

        abierta = False
        try:
            try:
                mail_conn.open()
                abierta = True
            except Exception:
                _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.FALLIDO,
                    "smtp_conexion_error",
                )
                logger.warning(
                    "No se pudo abrir conexion SMTP para intencion_id=%s "
                    "codigo=smtp_conexion_error",
                    intencion_id,
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=EstadoIntencionCorreo.FALLIDO,
                    ejecutado=True,
                    codigo="smtp_conexion_error",
                )

            codigo = "db_preferencia_aviso_error"
            try:
                if not destinatario_habilitado.exists():
                    return _terminar_antes_del_envio(
                        intencion_id, EstadoIntencionCorreo.OMITIDO, "evento_deshabilitado",
                    )
                codigo = (
                    "db_vigencia_cobro_error" if aviso.tipo == TipoAviso.COBRO_INFORMADO
                    else "db_vigencia_observacion_error"
                )
                motivo, _ = _vigencia_correo(aviso)
                if motivo:
                    return _terminar_antes_del_envio(
                        intencion_id, EstadoIntencionCorreo.OMITIDO, motivo,
                    )
                codigo = "db_autorizacion_aviso_error"
                actor, _, motivo = leer_destino_autorizado()
                if motivo:
                    return _terminar_antes_del_envio(
                        intencion_id, EstadoIntencionCorreo.OMITIDO, motivo,
                    )
                direccion_actual = (actor.email_registrado or "").strip()
                if direccion_actual != email_destinatario:
                    codigo = "db_direccion_aviso_error"
                    _validar_direccion_intento(intencion_id, direccion_actual)
                    mensaje.to = [direccion_actual]
            except ValidationError:
                return _terminar_antes_del_envio(
                    intencion_id, EstadoIntencionCorreo.FALLIDO, "correo_destinatario_invalido",
                )
            except OperationalError:
                persistido = _marcar_resultado_seguro(
                    intencion_id, EstadoIntencionCorreo.FALLIDO, codigo
                )
                logger.warning(
                    "No se pudo revalidar el aviso antes de enviar correo "
                    "intencion_id=%s codigo=%s persistido=%s",
                    intencion_id,
                    codigo,
                    persistido,
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=(
                        EstadoIntencionCorreo.FALLIDO
                        if persistido
                        else EstadoIntencionCorreo.EN_PROCESO
                    ),
                    ejecutado=True,
                    codigo=codigo,
                )
            try:
                enviados = mail_conn.send_messages([mensaje])
            except Exception:
                persistido = _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.INCIERTO,
                    "smtp_envio_incierto",
                )
                logger.warning(
                    "Resultado incierto al enviar correo intencion_id=%s "
                    "codigo=smtp_envio_incierto persistido=%s",
                    intencion_id,
                    persistido,
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=(
                        EstadoIntencionCorreo.INCIERTO
                        if persistido
                        else EstadoIntencionCorreo.EN_PROCESO
                    ),
                    ejecutado=True,
                    codigo="smtp_envio_incierto",
                )

            if enviados and enviados > 0:
                persistido = _marcar_resultado_seguro(
                    intencion_id,
                    EstadoIntencionCorreo.ACEPTADO,
                    "smtp_aceptado",
                    aceptado_en=timezone.now(),
                )
                logger.info(
                    "Correo aceptado por servidor intencion_id=%s persistido=%s",
                    intencion_id,
                    persistido,
                )
                return ResultadoEnvio(
                    intencion_id=intencion_id,
                    estado=(
                        EstadoIntencionCorreo.ACEPTADO
                        if persistido
                        else EstadoIntencionCorreo.EN_PROCESO
                    ),
                    ejecutado=True,
                    codigo="smtp_aceptado" if persistido else "db_persistencia_post_envio",
                )

            _marcar_resultado_seguro(
                intencion_id,
                EstadoIntencionCorreo.FALLIDO,
                "smtp_rechazado",
            )
            logger.warning(
                "Correo rechazado por servidor intencion_id=%s codigo=smtp_rechazado",
                intencion_id,
            )
            return ResultadoEnvio(
                intencion_id=intencion_id,
                estado=EstadoIntencionCorreo.FALLIDO,
                ejecutado=True,
                codigo="smtp_rechazado",
            )
        finally:
            if abierta:
                try:
                    mail_conn.close()
                except Exception:
                    logger.warning(
                        "Error al cerrar conexion SMTP para intencion_id=%s",
                        intencion_id,
                    )


def _enviar_intenciones_filtradas(
    filtros: dict,
    *,
    incluir_fallidos: bool = False,
) -> list[ResultadoEnvio]:
    """Envía de forma independiente las intenciones elegibles para un filtro dado."""
    if not getattr(settings, "AVISOS_EMAIL_ENABLED", False):
        return []

    estados = [EstadoIntencionCorreo.PENDIENTE]
    if incluir_fallidos:
        estados.append(EstadoIntencionCorreo.FALLIDO)

    intencion_ids = list(
        IntencionCorreo.objects.filter(
            estado__in=estados,
            **filtros,
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )

    resultados: list[ResultadoEnvio] = []
    for intencion_id in intencion_ids:
        try:
            resultados.append(procesar_intencion_correo(intencion_id))
        except Exception:
            logger.error(
                "Error inesperado procesando intencion_id=%s",
                intencion_id,
            )
    return resultados


def enviar_correos_nueva_solicitud(
    solicitud_id: int,
    *,
    incluir_fallidos: bool = False,
) -> list[ResultadoEnvio]:
    """Envía de forma independiente las intenciones de nueva solicitud."""
    return _enviar_intenciones_filtradas(
        {
            "aviso__solicitud_id": solicitud_id,
            "aviso__tipo": TipoAviso.NUEVA_SOLICITUD_GASTO,
        },
        incluir_fallidos=incluir_fallidos,
    )


def enviar_correos_decision_gasto(
    decision_id: int,
    *,
    incluir_fallidos: bool = False,
) -> list[ResultadoEnvio]:
    """Envía de forma independiente las intenciones de una decisión de gasto."""
    return _enviar_intenciones_filtradas(
        {
            "aviso__decision_id": decision_id,
            "aviso__tipo": TipoAviso.DECISION_SOLICITUD_GASTO,
        },
        incluir_fallidos=incluir_fallidos,
    )


def enviar_correos_pago_externo(
    evento_pago_id: int,
    *,
    incluir_fallidos: bool = False,
) -> list[ResultadoEnvio]:
    """Envía de forma independiente las intenciones de un evento de pago externo."""
    return _enviar_intenciones_filtradas(
        {
            "aviso__evento_pago_id": evento_pago_id,
            "aviso__tipo": TipoAviso.PAGO_EXTERNO_REGISTRADO,
        },
        incluir_fallidos=incluir_fallidos,
    )


def enviar_correos_factura_observada(revision_documento_id: int) -> list[ResultadoEnvio]:
    """Envía el correo pendiente de una observación de factura."""
    return _enviar_intenciones_filtradas(
        {
            "aviso__revision_documento_id": revision_documento_id,
            "aviso__tipo": TipoAviso.FACTURA_OBSERVADA_GASTO,
        }
    )


def enviar_correos_evento_facturacion(tipo: str, origen_id: int) -> list[ResultadoEnvio]:
    """Envía las intenciones pendientes del hecho de Facturación indicado."""
    campo = FUENTES_FACTURACION[tipo].campo_aviso
    return _enviar_intenciones_filtradas(
        {
            f"aviso__{campo}": origen_id,
            "aviso__tipo": tipo,
        }
    )


def enviar_correos_evento_gasto(tipo: str, origen_id: int) -> list[ResultadoEnvio]:
    """Envía las intenciones pendientes de la subsanación o versión indicada."""
    return _enviar_intenciones_filtradas(
        {"aviso__tipo": tipo, "aviso__origen_gasto_id": origen_id},
    )


def enviar_correos_solicitud(
    solicitud_id: int,
    *,
    incluir_fallidos: bool = False,
    circuito: Circuito = Circuito.GASTO,
) -> list[ResultadoEnvio]:
    """Envía las intenciones de una solicitud identificada por circuito y número."""
    return _enviar_intenciones_filtradas(
        {
            "aviso__solicitud_id": solicitud_id,
            "aviso__tipo__in": TIPOS_AVISO_POR_CIRCUITO[circuito],
        },
        incluir_fallidos=incluir_fallidos,
    )


def conciliar_intencion_correo(
    solicitud_id: int,
    intencion_id: int,
    *,
    resultado: str,
    confirmar_riesgo_duplicado: bool = False,
    circuito: Circuito = Circuito.GASTO,
) -> IntencionCorreo:
    """Concilia manualmente una intención en estado incierto o en proceso."""
    if resultado not in {"aceptado", "reintentar"}:
        raise ConciliacionError("Resultado de conciliación inválido.")
    if resultado == "reintentar" and not confirmar_riesgo_duplicado:
        raise ConciliacionError(
            "Reintentar una intención incierta o en proceso requiere confirmar riesgo de duplicado."
        )

    with _advisory_lock_intencion(intencion_id) as adquirido:
        if not adquirido:
            raise ConciliacionError(
                f"La intención #{intencion_id} tiene un emisor activo; no puede conciliarse ahora."
            )

        try:
            intencion = IntencionCorreo.objects.select_related("aviso").get(
                pk=intencion_id,
                aviso__solicitud_id=solicitud_id,
                aviso__tipo__in=TIPOS_AVISO_POR_CIRCUITO[circuito],
            )
        except IntencionCorreo.DoesNotExist as exc:
            raise ConciliacionError(
                f"No existe la intención #{intencion_id} para la solicitud #{solicitud_id}."
            ) from exc

        if intencion.estado not in {
            EstadoIntencionCorreo.INCIERTO,
            EstadoIntencionCorreo.EN_PROCESO,
        }:
            raise ConciliacionError(
                f"La intención #{intencion_id} está en estado '{intencion.estado}' "
                "y no requiere conciliación."
            )

        ahora = timezone.now()
        if resultado == "aceptado":
            intencion.estado = EstadoIntencionCorreo.ACEPTADO
            intencion.aceptado_en = intencion.aceptado_en or ahora
            intencion.codigo_resultado = "conciliado_aceptado"
            intencion.save(
                update_fields=["estado", "aceptado_en", "codigo_resultado", "actualizada_en"]
            )
        else:
            intencion.estado = EstadoIntencionCorreo.FALLIDO
            intencion.codigo_resultado = "conciliado_reintentar"
            intencion.save(
                update_fields=["estado", "codigo_resultado", "actualizada_en"]
            )
        return intencion
