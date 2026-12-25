"""Reglas de dominio, sesión, anti-abuso y presentación pública de Eventos (#290)."""

from __future__ import annotations

import hashlib
import uuid
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection
from django.utils import timezone

from comunes.models import Circuito, TramiteBase
from comunes.templatetags.formato_ars import ars
from documentos import services as documentos
from documentos.models import Documento
from documentos.operaciones import operacion_documental
from documentos.policy import validar_archivo

from .choices import MEDIOS_PAGO_EFECTIVOS, CentroCosto, ModalidadCobro, ProductoServicio
from .forms_eventos_publico import SolicitudEventoPublicoForm
from .models import (
    CobroExterno,
    EstadoSolicitudFacturacion,
    EventoFacturacion,
    SolicitudFacturacion,
)
from .models_eventos import (
    EstadoEventoPublico,
    EventoPublicoFacturacion,
    ModoImporteEvento,
)
from .workflow import (
    PresentacionDuplicadaError,
    _exigir_operacion_cobro_disponible,
    _serializar,
    _traducir_colision_cobro,
    _validar_modelo,
)

SALT_EVENTO_PUBLICO = "facturacion.evento_publico.presentar.v1"
SESION_CLAVE_AUTORIZADOS = "facturacion_eventos_publicos_autorizados"
SESION_CLAVE_CONFIRMACION = "facturacion_evento_publico_confirmacion"

RL_CODIGO_MAX_DEFECTO = 10
RL_CODIGO_VENTANA_DEFECTO = 600
RL_ENVIO_MAX_DEFECTO = 10
RL_ENVIO_VENTANA_DEFECTO = 600


class EventoNoDisponibleError(Exception):
    """El evento no existe, no está activo o se encuentra fuera de vigencia."""


def _digest_codigo_hash(codigo_hash: str) -> str:
    return hashlib.sha256((codigo_hash or "").encode("utf-8")).hexdigest()


def evento_esta_vigente(
    evento: EventoPublicoFacturacion | None,
    *,
    hoy: date | None = None,
) -> bool:
    """Evalúa si un evento está ACTIVO, dentro de su ventana local y utilizable."""
    if evento is None or evento.estado != EstadoEventoPublico.ACTIVO:
        return False
    fecha_actual = hoy or timezone.localdate()
    if evento.fecha_inicio and fecha_actual < evento.fecha_inicio:
        return False
    if evento.fecha_fin and fecha_actual > evento.fecha_fin:
        return False
    if evento.modo_importe == ModoImporteEvento.FIJO and (
        evento.importe_fijo is None or evento.importe_fijo < Decimal("0.01")
    ):
        return False
    if evento.modo_importe == ModoImporteEvento.CATEGORIAS and not (
        evento.categorias_importe.filter(activa=True).exists()
    ):
        return False
    return True


def evento_disponible_por_slug(
    slug: str,
    *,
    hoy: date | None = None,
) -> EventoPublicoFacturacion | None:
    """Busca un evento público por slug y lo devuelve sólo si está Activo y vigente."""
    limpio = (slug or "").strip().lower()
    if not limpio:
        return None
    evento = EventoPublicoFacturacion.objects.filter(slug=limpio).first()
    if not evento_esta_vigente(evento, hoy=hoy):
        return None
    return evento


def evento_autorizado_en_sesion(session, evento: EventoPublicoFacturacion) -> bool:
    """Comprueba si la sesión actual está autorizada para el hash vigente del código."""
    if not evento.requiere_codigo_acceso:
        return True
    autorizados = session.get(SESION_CLAVE_AUTORIZADOS)
    if not isinstance(autorizados, dict):
        return False
    marca = autorizados.get(str(evento.pk))
    if not isinstance(marca, str):
        return False
    return marca == _digest_codigo_hash(evento.codigo_acceso_hash)


def autorizar_evento_en_sesion(session, evento: EventoPublicoFacturacion) -> None:
    """Guarda autorización acotada a este evento; cambia si rota el hash del código."""
    autorizados = dict(session.get(SESION_CLAVE_AUTORIZADOS) or {})
    autorizados[str(evento.pk)] = _digest_codigo_hash(evento.codigo_acceso_hash)
    session[SESION_CLAVE_AUTORIZADOS] = autorizados
    session.modified = True


def revocar_autorizacion_evento(session, evento: EventoPublicoFacturacion) -> None:
    autorizados = session.get(SESION_CLAVE_AUTORIZADOS)
    if isinstance(autorizados, dict) and str(evento.pk) in autorizados:
        copia = dict(autorizados)
        copia.pop(str(evento.pk), None)
        session[SESION_CLAVE_AUTORIZADOS] = copia
        session.modified = True


def guardar_confirmacion_sesion(
    session,
    *,
    evento: EventoPublicoFacturacion,
    solicitud: SolicitudFacturacion,
    categoria_nombre: str = "",
    url_seguimiento: str = "",
    vence_seguimiento: str = "",
) -> None:
    """Guarda un resumen acotado de la solicitud recién enviada en la sesión del participante."""
    confirmaciones = dict(session.get(SESION_CLAVE_CONFIRMACION) or {})
    confirmaciones[evento.slug] = {
        "numero_publico": solicitud.pk,
        "evento_nombre": evento.nombre,
        "fecha_presentacion": timezone.localtime(solicitud.fecha_presentacion).strftime(
            "%d/%m/%Y %H:%M"
        ),
        "nombre_solicitante": solicitud.nombre_solicitante,
        "correo_solicitante": solicitud.correo_solicitante,
        "email_envio_factura": solicitud.email_envio_factura,
        "cuit_receptor": solicitud.cuit_receptor,
        "nombre_receptor": solicitud.nombre_receptor,
        "condicion_iva": solicitud.get_condicion_iva_display(),
        "categoria_nombre": categoria_nombre,
        "detalle_factura": solicitud.detalle_factura,
        "importe_factura": ars(solicitud.importe_factura),
        "modalidad_cobro": solicitud.get_modalidad_cobro_display(),
        "presento_comprobante_pago": bool(solicitud.presento_comprobante_pago),
        "fecha_operacion_declarada": (
            solicitud.fecha_operacion_declarada.strftime("%d/%m/%Y")
            if solicitud.fecha_operacion_declarada
            else ""
        ),
        "numero_operacion_declarado": solicitud.numero_operacion_declarado,
        "importe_operacion_declarado": (
            ars(solicitud.importe_operacion_declarado)
            if solicitud.importe_operacion_declarado is not None
            else ""
        ),
        "observaciones": solicitud.observaciones,
        "url_seguimiento": url_seguimiento,
        "vence_seguimiento": vence_seguimiento,
    }
    session[SESION_CLAVE_CONFIRMACION] = confirmaciones
    session.modified = True


def leer_confirmacion_sesion(session, slug: str) -> dict[str, Any] | None:
    confirmaciones = session.get(SESION_CLAVE_CONFIRMACION)
    if not isinstance(confirmaciones, dict):
        return None
    resumen = confirmaciones.get(slug)
    return resumen if isinstance(resumen, dict) else None


def obtener_ip_cliente(request) -> str:
    """Obtiene la IP del cliente respetando X-Forwarded-For sólo detrás de proxy confiable."""
    if getattr(settings, "SECURE_PROXY_SSL_HEADER", None):
        xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if xff:
            primera = xff.split(",")[0].strip()
            if primera:
                return primera
    return (request.META.get("REMOTE_ADDR") or "desconocida").strip() or "desconocida"


def _limites_rate_limit(accion: str) -> tuple[int, int]:
    if accion == "codigo":
        limite = int(
            getattr(settings, "EVENTO_PUBLICO_RL_CODIGO_MAX", RL_CODIGO_MAX_DEFECTO)
        )
        ventana = int(
            getattr(settings, "EVENTO_PUBLICO_RL_CODIGO_VENTANA", RL_CODIGO_VENTANA_DEFECTO)
        )
        return max(1, limite), max(1, ventana)
    limite = int(getattr(settings, "EVENTO_PUBLICO_RL_ENVIO_MAX", RL_ENVIO_MAX_DEFECTO))
    ventana = int(getattr(settings, "EVENTO_PUBLICO_RL_ENVIO_VENTANA", RL_ENVIO_VENTANA_DEFECTO))
    return max(1, limite), max(1, ventana)


def consumir_rate_limit(accion: str, clave_evento: object, ip: str) -> bool:
    """Aplica rate-limit por IP+evento usando `django.core.cache`. Devuelve True si permite."""
    limite, ventana = _limites_rate_limit(accion)
    ip_hash = hashlib.sha256(ip.encode("utf-8")).hexdigest()[:24]
    cache_key = f"fac:evpub:rl:{accion}:{clave_evento}:{ip_hash}"
    if cache.add(cache_key, 1, timeout=ventana):
        return True
    try:
        actual = cache.incr(cache_key)
    except ValueError:
        cache.set(cache_key, 1, timeout=ventana)
        return True
    return actual <= limite


def emitir_token_publico(evento_id: int) -> str:
    return signing.Signer(salt=SALT_EVENTO_PUBLICO).sign(f"{evento_id}:{uuid.uuid4()}")


def verificar_token_publico(evento_id: int, token: str) -> UUID:
    try:
        ev_str, clave = signing.Signer(salt=SALT_EVENTO_PUBLICO).unsign(token).split(":")
        if ev_str != str(evento_id):
            raise ValueError
        return UUID(clave)
    except (signing.BadSignature, ValueError, TypeError, AttributeError) as exc:
        raise ValidationError(
            "El formulario venció o no es válido. Recargá la página e intentá nuevamente."
        ) from exc


def honeypot_activado(datos) -> bool:
    return bool(str(datos.get("sitio_web") or "").strip())


def _construir_detalle_con_prefijo(
    evento: EventoPublicoFacturacion,
    detalle_usuario: str,
    categoria_nombre: str = "",
) -> str:
    prefijo = evento.prefijo_detalle.strip()
    detalle = detalle_usuario.strip()
    if prefijo:
        base = f"{prefijo} {detalle}" if detalle else prefijo
    else:
        base = detalle
    if categoria_nombre:
        return f"{base} (Categoría: {categoria_nombre})"
    return base


def _resolver_valores_servidor(
    evento: EventoPublicoFacturacion,
    limpio: dict[str, Any],
) -> tuple[Decimal, str, str, str]:
    """Deriva importe, centro de costo, producto/servicio y categoría en servidor."""
    categoria_nombre = ""
    if evento.modo_importe == ModoImporteEvento.FIJO:
        if evento.importe_fijo is None or evento.importe_fijo < Decimal("0.01"):
            raise EventoNoDisponibleError("El evento no tiene un importe fijo válido.")
        importe = evento.importe_fijo
    elif evento.modo_importe == ModoImporteEvento.CATEGORIAS:
        categoria = limpio.get("categoria_importe")
        if categoria is None or categoria.evento_id != evento.pk or not categoria.activa:
            raise ValidationError(
                {"categoria_importe": ["Seleccioná una categoría activa válida del evento."]}
            )
        importe = categoria.importe
        categoria_nombre = categoria.nombre
    else:
        importe = limpio.get("importe_factura")
        if not isinstance(importe, Decimal) or importe < Decimal("0.01"):
            raise ValidationError(
                {"importe_factura": ["Ingresá un importe válido mayor o igual a $ 0,01."]}
            )

    centro_costo = (
        evento.centro_costo_defecto
        if evento.centro_costo_defecto
        else (limpio.get("centro_costo") or CentroCosto.EVENTO)
    )
    producto_servicio = (
        evento.producto_servicio_defecto
        if evento.producto_servicio_defecto
        else (limpio.get("producto_servicio") or ProductoServicio.EVENTOS)
    )
    return importe, centro_costo, producto_servicio, categoria_nombre


def presentar_solicitud_evento_publico(
    *,
    evento: EventoPublicoFacturacion,
    datos,
    token_presentacion: str,
    archivo_comprobante=None,
) -> tuple[SolicitudFacturacion, str]:
    """Crea una solicitud pública de evento sin cuenta de forma atómica y trazable.

    Emite un enlace privado temporal de seguimiento (#291), programa el correo de
    confirmación al participante (fuera de la transacción, con degradación controlada)
    y programa el aviso interno a Cooperadora (`NUEVA_SOLICITUD_FACTURACION`).
    """
    if not evento_esta_vigente(evento):
        raise EventoNoDisponibleError("El evento no está disponible.")

    clave = verificar_token_publico(evento.pk, token_presentacion)
    if SolicitudFacturacion.objects.filter(clave_idempotencia=clave).exists():
        raise PresentacionDuplicadaError("Esta presentación ya fue registrada.")

    if isinstance(datos.get("importe_factura"), float | bool):
        raise ValidationError({"importe_factura": ["Usá un importe decimal exacto."]})
    if isinstance(datos.get("importe_operacion_declarado"), float | bool):
        raise ValidationError(
            {"importe_operacion_declarado": ["Usá un importe decimal exacto."]}
        )

    archivos = (
        {"archivo_comprobante": archivo_comprobante}
        if archivo_comprobante is not None
        else {}
    )
    form = SolicitudEventoPublicoForm(datos, archivos, evento=evento)
    if not form.is_valid():
        raise ValidationError({k: list(v) for k, v in form.errors.items()})

    limpio = form.cleaned_data
    presento_comprobante = (
        True
        if evento.comprobante_pago_obligatorio
        else bool(limpio.get("presento_comprobante_pago"))
    )
    modalidad_cobro = limpio.get("modalidad_cobro") or (
        "" if presento_comprobante else ModalidadCobro.CUENTA_CORRIENTE
    )
    if presento_comprobante and modalidad_cobro not in MEDIOS_PAGO_EFECTIVOS:
        raise ValidationError(
            {
                "modalidad_cobro": [
                    "Si ya realizaste el pago, elegí un medio de cobro efectivo "
                    "(no Cuenta corriente)."
                ]
            }
        )
    limpio["modalidad_cobro"] = modalidad_cobro
    validado = (
        validar_archivo(archivo_comprobante)
        if presento_comprobante and archivo_comprobante is not None
        else None
    )
    if presento_comprobante and validado is None:
        raise ValidationError(
            {"archivo_comprobante": ["Adjuntá el comprobante del pago declarado."]}
        )

    try:
        with operacion_documental() as escrituras:
            evento_bloqueado = (
                EventoPublicoFacturacion.objects.select_for_update()
                .filter(pk=evento.pk)
                .first()
            )
            if not evento_esta_vigente(evento_bloqueado):
                raise EventoNoDisponibleError("El evento dejó de estar disponible.")

            # Revalidamos categoría activa bajo bloqueo del evento.
            if evento_bloqueado.modo_importe == ModoImporteEvento.CATEGORIAS:
                cat_form = limpio.get("categoria_importe")
                cat_vigente = (
                    evento_bloqueado.categorias_importe.filter(
                        pk=getattr(cat_form, "pk", None), activa=True
                    ).first()
                    if cat_form is not None
                    else None
                )
                if cat_vigente is None:
                    raise ValidationError(
                        {
                            "categoria_importe": [
                                "La categoría elegida ya no está disponible para este evento."
                            ]
                        }
                    )
                limpio["categoria_importe"] = cat_vigente

            importe, centro_costo, producto_servicio, categoria_nombre = (
                _resolver_valores_servidor(evento_bloqueado, limpio)
            )
            detalle_final = _construir_detalle_con_prefijo(
                evento_bloqueado,
                limpio["detalle_factura"],
                categoria_nombre=categoria_nombre,
            )

            if presento_comprobante:
                _exigir_operacion_cobro_disponible(
                    limpio["modalidad_cobro"],
                    limpio["numero_operacion_declarado"].strip(),
                )

            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT nextval("
                    "pg_get_serial_sequence('facturacion_solicitudfacturacion', 'id'))"
                )
                numero = cursor.fetchone()[0]

            solicitante_externo_id = f"evento:{uuid.uuid4().hex}"
            base = TramiteBase.objects.create(
                circuito=Circuito.FACTURACION,
                numero_publico=numero,
                solicitante_actor_id=solicitante_externo_id,
                centro_costo_codigo=centro_costo,
            )
            solicitud = SolicitudFacturacion.objects.create(
                pk=numero,
                tramite_base=base,
                clave_idempotencia=clave,
                evento_publico=evento_bloqueado,
            )

            doc_comprobante = None
            if presento_comprobante:
                doc_comprobante = documentos.incorporar_externo_evento(
                    tramite_base=base,
                    archivo=validado,
                    tipo=Documento.Tipo.COMPROBANTE_COBRO,
                    _escrituras=escrituras,
                )

            solicitud.correo_solicitante = limpio["correo_solicitante"].strip()
            solicitud.email_envio_factura = limpio["email_envio_factura"].strip()
            solicitud.nombre_solicitante = limpio["nombre_solicitante"]
            solicitud.cuit_receptor = limpio["cuit_receptor"]
            solicitud.nombre_receptor = limpio["nombre_receptor"]
            solicitud.condicion_iva = limpio["condicion_iva"]
            solicitud.detalle_factura = detalle_final
            solicitud.importe_factura = importe
            solicitud.producto_servicio = producto_servicio
            solicitud.modalidad_cobro = limpio["modalidad_cobro"]
            solicitud.observaciones = (limpio.get("observaciones") or "").strip()
            solicitud.presento_comprobante_pago = presento_comprobante
            solicitud.fecha_operacion_declarada = (
                limpio["fecha_operacion_declarada"] if presento_comprobante else None
            )
            solicitud.numero_operacion_declarado = (
                limpio["numero_operacion_declarado"].strip() if presento_comprobante else ""
            )
            solicitud.importe_operacion_declarado = (
                limpio["importe_operacion_declarado"] if presento_comprobante else None
            )
            solicitud.documento_comprobante_inicial = doc_comprobante
            solicitud.fecha_presentacion = timezone.now()
            solicitud.estado = EstadoSolicitudFacturacion.PRESENTADA
            _validar_modelo(solicitud)
            solicitud.save()

            snapshot = {
                "esquema_version": 1,
                "tipo_evento": "PRESENTACION",
                "version_anterior": None,
                "version_resultante": solicitud.version_concurrencia,
                "antes": None,
                "despues": _serializar(solicitud),
                "observacion_atendida": None,
                "nota_correccion": None,
                "evento_publico": {
                    "id": evento_bloqueado.pk,
                    "slug": evento_bloqueado.slug,
                    "nombre": evento_bloqueado.nombre,
                    "categoria": categoria_nombre,
                },
            }
            evento_fact = EventoFacturacion.objects.create(
                solicitud=solicitud,
                actor=None,
                tipo_evento="PRESENTACION",
                estado_resultante=solicitud.estado,
                motivo_o_detalle="",
                snapshot_datos=snapshot,
            )

            if presento_comprobante:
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

            from avisos.models import TipoAviso
            from avisos.services import programar_aviso_facturacion

            from .models_eventos import MotivoEmisionEnlaceEvento
            from .seguimiento_eventos import (
                emitir_enlace_seguimiento,
                programar_correo_seguimiento,
            )

            enlace, token_seguimiento = emitir_enlace_seguimiento(
                solicitud=solicitud,
                motivo=MotivoEmisionEnlaceEvento.PRESENTACION,
                emitido_por_id=None,
            )
            programar_correo_seguimiento(
                enlace_id=enlace.pk,
                solicitud_id=solicitud.pk,
                destinatario=solicitud.correo_solicitante,
                tipo=MotivoEmisionEnlaceEvento.PRESENTACION,
                token_plano=token_seguimiento,
                contexto_extra={"categoria_nombre": categoria_nombre},
            )
            solicitud._token_seguimiento_emitido = token_seguimiento
            solicitud._enlace_seguimiento_vence_en = enlace.vence_en

            programar_aviso_facturacion(
                TipoAviso.NUEVA_SOLICITUD_FACTURACION, evento_fact.pk
            )
    except IntegrityError as exc:
        causa = exc.__cause__
        if (
            getattr(causa, "sqlstate", None) == "23505"
            and getattr(getattr(causa, "diag", None), "constraint_name", None)
            == "uq_facturacion_clave_idempotencia"
        ):
            raise PresentacionDuplicadaError("Esta presentación ya fue registrada.") from exc
        _traducir_colision_cobro(exc)
        raise

    return solicitud, categoria_nombre
