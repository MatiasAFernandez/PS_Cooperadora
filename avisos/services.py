"""Servicios de generación de avisos web internos para Gastos y Facturación."""

import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction

from avisos.configuracion import destinatarios_habilitados
from avisos.eventos_facturacion import (
    FUENTES_FACTURACION,
    hechos_facturacion,
    hechos_facturacion_visibles,
)
from avisos.eventos_gasto import hechos_gasto, hechos_gasto_visibles
from avisos.models import Aviso, EstadoIntencionCorreo, IntencionCorreo, TipoAviso
from avisos.permisos import evaluar_autorizacion_aviso, revisiones_factura_observada
from gastos.models import DecisionGasto, EventoPagoExterno, SolicitudGasto
from identidad.services import actor_para_usuario, usuarios_con_capacidad

logger = logging.getLogger(__name__)
User = get_user_model()


def _destinatarios_nueva_solicitud(solicitud: SolicitudGasto) -> list:
    """Devuelve usuarios activos autorizados a recibir el aviso de nueva solicitud."""
    candidatos = User.objects.filter(is_active=True).exclude(pk=solicitud.solicitante_id)
    usuarios = (
        destinatarios_habilitados(
            candidatos, TipoAviso.NUEVA_SOLICITUD_GASTO, solicitud.fecha_creacion,
        )
        .select_related("cuenta_local")
        .prefetch_related("groups")
        .order_by("pk")
    )
    destinatarios = []
    for user in usuarios:
        group_names = [group.name for group in user.groups.all()]
        actor = actor_para_usuario(user, group_names=group_names)
        autorizado, _ = evaluar_autorizacion_aviso(
            tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
            actor=actor,
            destinatario_id=user.pk,
            solicitud=solicitud,
        )
        if autorizado:
            destinatarios.append(user)
    return destinatarios


def generar_aviso_nueva_solicitud(
    solicitud_id: int,
    *,
    preparar_correo: bool = False,
) -> int:
    """Genera avisos persistentes e idempotentes para una solicitud de gasto existente."""
    try:
        solicitud = SolicitudGasto.objects.get(pk=solicitud_id)
    except SolicitudGasto.DoesNotExist as exc:
        raise SolicitudGasto.DoesNotExist(
            f"No existe la solicitud de gasto #{solicitud_id}."
        ) from exc

    destinatarios = _destinatarios_nueva_solicitud(solicitud)
    if not destinatarios:
        return 0

    habilitar_correo = preparar_correo and bool(
        getattr(settings, "AVISOS_EMAIL_ENABLED", False)
    )
    with transaction.atomic():
        creados = 0
        for user in destinatarios:
            aviso, creado = Aviso.objects.get_or_create(
                destinatario=user,
                tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
                solicitud_id=solicitud.pk,
            )
            if creado and habilitar_correo:
                IntencionCorreo.objects.create(
                    aviso=aviso,
                    estado=EstadoIntencionCorreo.PENDIENTE,
                )
            creados += int(creado)
        return creados


def programar_aviso_nueva_solicitud(solicitud_id: int) -> None:
    """Programa la generación de avisos para ejecutarse tras confirmar la transacción."""

    def _ejecutar() -> None:
        try:
            with transaction.atomic():
                generar_aviso_nueva_solicitud(solicitud_id, preparar_correo=True)
        except Exception:
            logger.error(
                "No se pudo generar el aviso de nueva solicitud para solicitud_id=%s",
                solicitud_id,
            )
            return

        if not getattr(settings, "AVISOS_EMAIL_ENABLED", False):
            return

        try:
            from avisos.correo import enviar_correos_nueva_solicitud

            enviar_correos_nueva_solicitud(solicitud_id)
        except Exception:
            logger.error(
                "No se pudo ejecutar el envío de correo para solicitud_id=%s",
                solicitud_id,
            )

    transaction.on_commit(_ejecutar)


def generar_aviso_decision_gasto(
    decision_id: int,
    *,
    preparar_correo: bool = False,
) -> int:
    """Genera un aviso persistente e idempotente para una decisión de gasto existente.

    Las decisiones de reversión no generan aviso y devuelven 0.
    """
    try:
        decision = DecisionGasto.objects.select_related("solicitud").get(pk=decision_id)
    except DecisionGasto.DoesNotExist as exc:
        raise DecisionGasto.DoesNotExist(
            f"No existe la decisión de gasto #{decision_id}."
        ) from exc

    if decision.es_reversion:
        return 0

    solicitud = decision.solicitud
    titular = (
        destinatarios_habilitados(
            User.objects.filter(pk=solicitud.solicitante_id), TipoAviso.DECISION_SOLICITUD_GASTO,
            decision.fecha,
        )
        .select_related("cuenta_local")
        .prefetch_related("groups")
        .first()
    )
    if titular is None:
        return 0

    group_names = [group.name for group in titular.groups.all()]
    actor = actor_para_usuario(titular, group_names=group_names)
    autorizado, _ = evaluar_autorizacion_aviso(
        tipo=TipoAviso.DECISION_SOLICITUD_GASTO,
        actor=actor,
        destinatario_id=titular.pk,
        solicitud=solicitud,
        decision=decision,
    )
    if not autorizado:
        return 0

    habilitar_correo = preparar_correo and bool(
        getattr(settings, "AVISOS_EMAIL_ENABLED", False)
    )
    with transaction.atomic():
        aviso, creado = Aviso.objects.get_or_create(
            destinatario=titular,
            tipo=TipoAviso.DECISION_SOLICITUD_GASTO,
            decision_id=decision.pk,
            defaults={"solicitud_id": solicitud.pk},
        )
        if creado and habilitar_correo:
            IntencionCorreo.objects.create(
                aviso=aviso,
                estado=EstadoIntencionCorreo.PENDIENTE,
            )
        return int(creado)


def programar_aviso_decision_gasto(decision_id: int) -> None:
    """Programa la generación del aviso de decisión para tras confirmar la transacción."""

    def _ejecutar() -> None:
        try:
            with transaction.atomic():
                generar_aviso_decision_gasto(decision_id, preparar_correo=True)
        except Exception:
            logger.error(
                "No se pudo generar el aviso de decisión para decision_id=%s",
                decision_id,
            )
            return

        if not getattr(settings, "AVISOS_EMAIL_ENABLED", False):
            return

        try:
            from avisos.correo import enviar_correos_decision_gasto

            enviar_correos_decision_gasto(decision_id)
        except Exception:
            logger.error(
                "No se pudo ejecutar el envío de correo para decision_id=%s",
                decision_id,
            )

    transaction.on_commit(_ejecutar)


def generar_aviso_pago_externo(
    evento_pago_id: int,
    *,
    preparar_correo: bool = False,
) -> int:
    """Genera un aviso persistente e idempotente para un evento de pago externo."""
    try:
        evento = EventoPagoExterno.objects.select_related("pago__solicitud").get(
            pk=evento_pago_id
        )
    except EventoPagoExterno.DoesNotExist as exc:
        raise EventoPagoExterno.DoesNotExist(
            f"No existe el evento de pago externo #{evento_pago_id}."
        ) from exc

    solicitud = evento.pago.solicitud
    titular = (
        destinatarios_habilitados(
            User.objects.filter(pk=solicitud.solicitante_id), TipoAviso.PAGO_EXTERNO_REGISTRADO,
            evento.fecha_hora,
        )
        .select_related("cuenta_local")
        .prefetch_related("groups")
        .first()
    )
    if titular is None:
        return 0

    group_names = [group.name for group in titular.groups.all()]
    actor = actor_para_usuario(titular, group_names=group_names)
    autorizado, _ = evaluar_autorizacion_aviso(
        tipo=TipoAviso.PAGO_EXTERNO_REGISTRADO,
        actor=actor,
        destinatario_id=titular.pk,
        solicitud=solicitud,
        evento_pago=evento,
    )
    if not autorizado:
        return 0

    habilitar_correo = preparar_correo and bool(
        getattr(settings, "AVISOS_EMAIL_ENABLED", False)
    )
    with transaction.atomic():
        aviso, creado = Aviso.objects.get_or_create(
            destinatario=titular,
            tipo=TipoAviso.PAGO_EXTERNO_REGISTRADO,
            evento_pago_id=evento.pk,
            defaults={"solicitud_id": solicitud.pk},
        )
        if creado and habilitar_correo:
            IntencionCorreo.objects.create(
                aviso=aviso,
                estado=EstadoIntencionCorreo.PENDIENTE,
            )
        return int(creado)


def programar_aviso_pago_externo(evento_pago_id: int) -> None:
    """Programa la generación del aviso de pago externo tras confirmar la transacción."""

    def _ejecutar() -> None:
        try:
            with transaction.atomic():
                generar_aviso_pago_externo(evento_pago_id, preparar_correo=True)
        except Exception:
            logger.error(
                "No se pudo generar el aviso de pago externo para evento_pago_id=%s",
                evento_pago_id,
            )
            return

        if not getattr(settings, "AVISOS_EMAIL_ENABLED", False):
            return

        try:
            from avisos.correo import enviar_correos_pago_externo

            enviar_correos_pago_externo(evento_pago_id)
        except Exception:
            logger.error(
                "No se pudo ejecutar el envío de correo para evento_pago_id=%s",
                evento_pago_id,
            )

    transaction.on_commit(_ejecutar)


def generar_aviso_factura_observada(
    revision_documento_id: int,
    *,
    preparar_correo: bool = False,
) -> int:
    """Genera un aviso idempotente para una observación histórica de factura.

    La fuente se recupera del historial de revisiones: una observación válida sigue
    siendo notificable aunque después se reemplace la factura o se cierre el gasto.
    """
    revision = (
        revisiones_factura_observada()
        .select_related("documento__solicitud_gasto")
        .filter(pk=revision_documento_id)
        .first()
    )
    if revision is None:
        return 0

    solicitud = revision.documento.solicitud_gasto
    if solicitud is None:
        return 0

    titular = (
        destinatarios_habilitados(
            User.objects.filter(pk=solicitud.solicitante_id), TipoAviso.FACTURA_OBSERVADA_GASTO,
            revision.fecha,
        )
        .select_related("cuenta_local")
        .prefetch_related("groups")
        .first()
    )
    if titular is None:
        return 0

    group_names = [group.name for group in titular.groups.all()]
    actor = actor_para_usuario(titular, group_names=group_names)
    autorizado, _ = evaluar_autorizacion_aviso(
        tipo=TipoAviso.FACTURA_OBSERVADA_GASTO,
        actor=actor,
        destinatario_id=titular.pk,
        solicitud=solicitud,
        revision_documento_id=revision.pk,
    )
    if not autorizado:
        return 0

    habilitar_correo = preparar_correo and bool(
        getattr(settings, "AVISOS_EMAIL_ENABLED", False)
    )
    with transaction.atomic():
        aviso, creado = Aviso.objects.get_or_create(
            destinatario=titular,
            tipo=TipoAviso.FACTURA_OBSERVADA_GASTO,
            revision_documento_id=revision.pk,
            defaults={"solicitud_id": solicitud.pk},
        )
        if creado and habilitar_correo:
            IntencionCorreo.objects.create(
                aviso=aviso,
                estado=EstadoIntencionCorreo.PENDIENTE,
            )
        return int(creado)


def programar_aviso_factura_observada(revision_documento_id: int) -> None:
    """Programa el aviso de una factura observada tras confirmar la revisión."""
    if not revisiones_factura_observada().filter(pk=revision_documento_id).exists():
        return

    def _ejecutar() -> None:
        try:
            with transaction.atomic():
                generar_aviso_factura_observada(
                    revision_documento_id,
                    preparar_correo=True,
                )
        except Exception:
            logger.error(
                "No se pudo generar el aviso de factura observada para "
                "revision_documento_id=%s",
                revision_documento_id,
            )
            return

        if not getattr(settings, "AVISOS_EMAIL_ENABLED", False):
            return

        try:
            from avisos.correo import enviar_correos_factura_observada

            enviar_correos_factura_observada(revision_documento_id)
        except Exception:
            logger.error(
                "No se pudo ejecutar el envío de correo para "
                "revision_documento_id=%s",
                revision_documento_id,
            )

    transaction.on_commit(_ejecutar)


def generar_aviso_evento_gasto(tipo: str, origen_id: int, *, preparar_correo: bool = False) -> int:
    """Genera un aviso por hecho confirmado y destinatario elegible."""
    hecho = hechos_gasto(tipo).only("id", "autor_id").filter(pk=origen_id).first()
    if hecho is None:
        return 0

    usuarios = usuarios_con_capacidad("gastos.decidir")
    if tipo == TipoAviso.RESPALDO_GASTO_INCORPORADO:
        usuarios |= usuarios_con_capacidad("documentos.revisar")
    destinatarios = (
        destinatarios_habilitados(usuarios.exclude(pk=hecho.autor_id), tipo, hecho.fecha_evento)
        .select_related("cuenta_local").prefetch_related("groups").order_by("pk")
    )
    habilitar_correo = preparar_correo and settings.AVISOS_EMAIL_ENABLED

    creados = 0
    with transaction.atomic():
        for usuario in destinatarios:
            actor = actor_para_usuario(
                usuario, group_names=[grupo.name for grupo in usuario.groups.all()],
            )
            if not hechos_gasto_visibles(tipo, actor).filter(pk=origen_id).exists():
                continue
            aviso, creado = Aviso.objects.get_or_create(
                destinatario=usuario,
                tipo=tipo,
                origen_gasto_id=origen_id,
                defaults={"solicitud_id": hecho.solicitud_aviso_id},
            )
            if creado and habilitar_correo:
                IntencionCorreo.objects.create(aviso=aviso)
            creados += int(creado)
    return creados


def programar_aviso_evento_gasto(tipo: str, origen_id: int) -> None:
    """Aísla la generación y el envío de la transacción que confirma el hecho."""

    def ejecutar() -> None:
        try:
            generar_aviso_evento_gasto(tipo, origen_id, preparar_correo=True)
        except Exception:
            logger.error("Error al generar aviso %s de Gastos para %s", tipo, origen_id)
            return

        if settings.AVISOS_EMAIL_ENABLED:
            try:
                from avisos.correo import enviar_correos_evento_gasto

                enviar_correos_evento_gasto(tipo, origen_id)
            except Exception:
                logger.error("Error al enviar aviso %s de Gastos para %s", tipo, origen_id)

    transaction.on_commit(ejecutar, robust=True)


def generar_aviso_facturacion(
    tipo: str, origen_id: int, *, preparar_correo: bool = False,
) -> int:
    """Emite una vez por hecho confirmado y destinatario actualmente habilitado."""
    fuente = FUENTES_FACTURACION[tipo]
    hecho = hechos_facturacion(tipo).filter(pk=origen_id).first()
    if hecho is None:
        return 0

    if fuente.capacidades_operador:
        usuarios = usuarios_con_capacidad("facturacion.consultar_todas")
        if hecho.actor_id is not None:
            usuarios = usuarios.exclude(pk=hecho.actor_id)
    else:
        try:
            titular_id = int(hecho.titular_aviso_id)
        except (TypeError, ValueError):
            return 0
        if not 1 <= titular_id <= 2 ** 63 - 1:
            return 0
        usuarios = User.objects.filter(pk=titular_id, is_active=True)

    habilitar_correo = preparar_correo and settings.AVISOS_EMAIL_ENABLED
    destinatarios = (
        destinatarios_habilitados(usuarios, tipo, hecho.fecha_evento)
        .select_related("cuenta_local").prefetch_related("groups").order_by("pk")
    )
    creados = 0
    with transaction.atomic():
        for usuario in destinatarios:
            actor = actor_para_usuario(
                usuario, group_names=[grupo.name for grupo in usuario.groups.all()],
            )
            if actor is None or not hechos_facturacion_visibles(tipo, actor).filter(
                pk=origen_id
            ).exists():
                continue
            aviso, creado = Aviso.objects.get_or_create(
                destinatario=usuario,
                tipo=tipo,
                **{fuente.campo_aviso: origen_id},
                defaults={"solicitud_id": hecho.solicitud_aviso_id},
            )
            if creado and habilitar_correo:
                IntencionCorreo.objects.create(aviso=aviso)
            creados += int(creado)
    return creados


def programar_aviso_facturacion(tipo: str, origen_id: int) -> None:
    """Programa la generación y el envío después de confirmar el hecho de negocio."""

    def ejecutar() -> None:
        try:
            generar_aviso_facturacion(tipo, origen_id, preparar_correo=True)
        except Exception:
            logger.error("Error al generar aviso %s de Facturación para %s", tipo, origen_id)
            return

        if settings.AVISOS_EMAIL_ENABLED:
            try:
                from avisos.correo import enviar_correos_evento_facturacion

                enviar_correos_evento_facturacion(tipo, origen_id)
            except Exception:
                logger.error("Error al enviar aviso %s de Facturación para %s", tipo, origen_id)

    transaction.on_commit(ejecutar)


def generar_aviso_observacion_facturacion(evento_id: int, *, preparar_correo: bool = False) -> int:
    return generar_aviso_facturacion(
        TipoAviso.SOLICITUD_FACTURACION_OBSERVADA, evento_id, preparar_correo=preparar_correo,
    )


def programar_aviso_observacion_facturacion(evento_id: int) -> None:
    programar_aviso_facturacion(TipoAviso.SOLICITUD_FACTURACION_OBSERVADA, evento_id)
