"""Vistas de seguimiento privado temporal y reenvío de enlace para Eventos (#291)."""

from __future__ import annotations

import logging
from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError
from django.http import FileResponse, Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views import View

from comunes.actores import resolver_actores_visibles
from documentos.policy import ArchivoInvalido
from documentos.revision import estado_revision_vigente, ultima_revision
from documentos.services import almacenamiento

from .choices import MEDIOS_PAGO_EFECTIVOS, ModalidadCobro
from .cobros import resumen_cobros
from .comprobantes import resumen_comprobantes
from .eventos_publicos import obtener_ip_cliente
from .forms_seguimiento_eventos import (
    CONSERVAR_CATEGORIA_SENTINEL,
    CobroEventoExternoForm,
    CorregirCobroEventoExternoForm,
    CorregirSolicitudEventoPublicoForm,
)
from .models import (
    ComprobanteExterno,
    EnvioComprobante,
    EnvioCorreoSeguimientoEvento,
    EstadoEnvioCorreoSeguimiento,
    EstadoSolicitudFacturacion,
    ModoImporteEvento,
)
from .permissions import ObjetoNoVisibleError
from .seguimiento import importes_cobro, respaldo_actual
from .seguimiento_eventos import (
    CooldownReenvioEnlaceError,
    EnlaceNoDisponibleError,
    RateLimitSeguimientoError,
    consumir_rate_limit_escritura_seguimiento,
    corregir_cobro_evento_por_token,
    corregir_solicitud_evento_por_token,
    documento_descargable_por_enlace,
    informar_cobro_evento_por_token,
    puede_corregir_cobro_evento_externo,
    reenviar_enlace_seguimiento,
    resolver_enlace_seguimiento,
)
from .views import (
    FacturacionView,
    _bandeja_param,
    _errores,
    _marcar_campos_invalidos,
    _redirigir_detalle,
    _version_post,
)
from .views_eventos_publico import _respuesta_publica
from .workflow import ConflictoConcurrenciaError

logger = logging.getLogger(__name__)


class _SeguimientoEventoBaseView(View):
    """Base aislada sin sesión ni actor para vistas privadas por token."""

    def _no_disponible(self, request, *, status: int = 404, mensaje: str = ""):
        return _respuesta_publica(
            request,
            "facturacion/evento_seguimiento_no_disponible.html",
            {
                "es_rate_limit": status == 429,
                "mensaje_estado": mensaje,
            },
            status=status,
        )

    def _bloqueado(self, request, token: str, mensaje: str, *, status: int = 403):
        return _respuesta_publica(
            request,
            "facturacion/evento_seguimiento_bloqueado.html",
            {
                "token": token,
                "url_volver": reverse("facturacion:evento_seguimiento", args=[token]),
                "mensaje_bloqueo": mensaje,
            },
            status=status,
        )

    def _resolver(self, request, token: str, *, registrar_acceso: bool = True):
        ip = obtener_ip_cliente(request)
        try:
            enlace, solicitud = resolver_enlace_seguimiento(
                token,
                ip=ip,
                registrar_acceso=registrar_acceso,
            )
            return enlace, solicitud, None
        except RateLimitSeguimientoError as exc:
            return None, None, self._no_disponible(request, status=429, mensaje=str(exc))
        except EnlaceNoDisponibleError:
            return None, None, self._no_disponible(request, status=404)


def _categoria_inicial_correccion(solicitud, evento) -> str:
    if evento is None or evento.modo_importe != ModoImporteEvento.CATEGORIAS:
        return CONSERVAR_CATEGORIA_SENTINEL
    evento_pres = solicitud.eventos.filter(tipo_evento="PRESENTACION").order_by("pk").first()
    cat_nombre = ""
    if evento_pres is not None and isinstance(evento_pres.snapshot_datos, dict):
        ev_info = evento_pres.snapshot_datos.get("evento_publico")
        if isinstance(ev_info, dict):
            cat_nombre = str(ev_info.get("categoria") or "").strip()
    activas = list(evento.categorias_importe.filter(activa=True).order_by("orden", "pk"))
    if cat_nombre:
        for cat in activas:
            if cat.nombre == cat_nombre and cat.importe == solicitud.importe_factura:
                return str(cat.pk)
    return CONSERVAR_CATEGORIA_SENTINEL


def _initial_correccion(solicitud, evento) -> dict:
    mismo_correo = (
        solicitud.email_envio_factura.strip().lower()
        == solicitud.correo_solicitante.strip().lower()
    )
    initial = {
        "mismo_correo_factura": mismo_correo,
        "email_envio_factura": solicitud.email_envio_factura,
        "nombre_solicitante": solicitud.nombre_solicitante,
        "cuit_receptor": solicitud.cuit_receptor,
        "nombre_receptor": solicitud.nombre_receptor,
        "condicion_iva": solicitud.condicion_iva,
        "detalle_factura": solicitud.detalle_factura,
        "observaciones": solicitud.observaciones,
        "modalidad_cobro": (
            solicitud.modalidad_cobro
            if solicitud.presento_comprobante_pago
            and solicitud.modalidad_cobro in MEDIOS_PAGO_EFECTIVOS
            else ""
        ),
        "fecha_operacion_declarada": solicitud.fecha_operacion_declarada,
        "numero_operacion_declarado": solicitud.numero_operacion_declarado,
        "importe_operacion_declarado": solicitud.importe_operacion_declarado,
    }
    if evento is None or evento.modo_importe == ModoImporteEvento.LIBRE:
        initial["importe_factura"] = solicitud.importe_factura
    elif evento.modo_importe == ModoImporteEvento.CATEGORIAS:
        initial["categoria_importe"] = _categoria_inicial_correccion(solicitud, evento)
    if evento is None or not evento.centro_costo_defecto:
        initial["centro_costo"] = solicitud.centro_costo
    if evento is None or not evento.producto_servicio_defecto:
        initial["producto_servicio"] = solicitud.producto_servicio
    if evento is None or not evento.comprobante_pago_obligatorio:
        initial["presento_comprobante_pago"] = (
            "True" if solicitud.presento_comprobante_pago else "False"
        )
    return initial


class SeguimientoEventoDetalleView(_SeguimientoEventoBaseView):
    """Consulta privada temporal de una única solicitud de evento sin cuenta."""

    def get(self, request, token: str):
        enlace, solicitud, error_resp = self._resolver(request, token, registrar_acceso=True)
        if error_resp is not None:
            return error_resp

        comprobantes, _ = resumen_comprobantes(solicitud)
        for comp in comprobantes:
            respaldo = respaldo_actual(comp)
            comp.respaldo_pdf = (
                respaldo
                if respaldo is not None and respaldo.formato == "application/pdf"
                else None
            )

        cobros, totales_cobros, eventos_cobros = resumen_cobros(solicitud)
        medios = dict(ModalidadCobro.choices)
        for cobro in cobros:
            cobro.medio_mostrado = medios.get(cobro.medio, cobro.medio)
            cobro.respaldo_vinculado = respaldo_actual(cobro)
            cobro.estado_revision = (
                estado_revision_vigente(cobro.respaldo_vinculado)
                if cobro.respaldo_vinculado
                else None
            )
            rev = ultima_revision(cobro.respaldo_vinculado) if cobro.respaldo_vinculado else None
            cobro.motivo_revision = (
                rev.motivo
                if rev is not None and rev.resultado in {"OBSERVADO", "RECHAZADO"}
                else ""
            )
            cobro.motivo_verificacion = (
                cobro.verificacion.motivo if cobro.resultado == "RECHAZADO" else ""
            )
            cobro.puede_corregir = puede_corregir_cobro_evento_externo(cobro)

        importes = importes_cobro(comprobantes, cobros)
        eventos = list(solicitud.eventos.all())
        motivo_anulacion = ""
        if solicitud.estado == EstadoSolicitudFacturacion.ANULADA:
            motivo_anulacion = next(
                (e.motivo_o_detalle for e in eventos if e.tipo_evento == "ANULACION"),
                "",
            )

        envios = list(
            EnvioComprobante.objects.filter(
                comprobante__solicitud=solicitud,
                estado=EnvioComprobante.Estado.ENVIADO,
            )
            .select_related("comprobante")
            .order_by("pk")
        )
        historial = [e.como_historial() for e in eventos]
        historial.extend(
            c.como_historial() for c in ComprobanteExterno.todos.filter(solicitud=solicitud)
        )
        historial.extend(e.como_historial() for e in envios)
        historial.extend(eventos_cobros)
        historial.sort(key=lambda e: (e.fecha_hora, e.evento_id, e.tipo_evento))

        ids_actores = {str(e.actor_id) for e in historial if e.actor_id}
        actores_visibles = resolver_actores_visibles(
            ids_actores,
            puede_ver_internos=False,
            titular_actor_id=solicitud.tramite_base.solicitante_actor_id,
        )

        return _respuesta_publica(
            request,
            "facturacion/evento_seguimiento_detalle.html",
            {
                "token": token,
                "enlace": enlace,
                "solicitud": solicitud,
                "evento": solicitud.evento_publico,
                "comprobantes": comprobantes,
                "cobros": cobros,
                "totales_cobros": totales_cobros,
                "importes": importes,
                "historial": historial,
                "actores_visibles": actores_visibles,
                "motivo_anulacion": motivo_anulacion,
                "puede_corregir_solicitud": (
                    solicitud.estado == EstadoSolicitudFacturacion.OBSERVADA
                ),
                "puede_informar_cobro": (
                    solicitud.estado != EstadoSolicitudFacturacion.ANULADA
                ),
                "es_anulada": solicitud.estado == EstadoSolicitudFacturacion.ANULADA,
            },
            status=200,
        )


class SeguimientoEventoDocumentoView(_SeguimientoEventoBaseView):
    """Descarga segura por token de PDF fiscal vigente o respaldo COMPROBANTE_COBRO propio."""

    def get(self, request, token: str, documento_id: int):
        _, solicitud, error_resp = self._resolver(request, token, registrar_acceso=True)
        if error_resp is not None:
            return error_resp

        documento = documento_descargable_por_enlace(solicitud, documento_id)
        if documento is None:
            raise Http404("Documento no disponible.")

        try:
            archivo = almacenamiento().open(documento.archivo, "rb")
        except OSError:
            return self._no_disponible(
                request,
                status=503,
                mensaje="El archivo no está disponible en este momento. Intentá más tarde.",
            )

        respuesta = FileResponse(
            archivo,
            as_attachment=True,
            filename=documento.nombre_original,
            content_type=documento.formato,
        )
        respuesta["Cache-Control"] = "private, no-store"
        respuesta["X-Content-Type-Options"] = "nosniff"
        respuesta["X-Robots-Tag"] = "noindex, nofollow"
        return respuesta


class SeguimientoEventoCorregirView(_SeguimientoEventoBaseView):
    """Corrección de solicitud OBSERVADA desde el enlace privado temporal."""

    def _contexto(self, token, solicitud, form, *, error_general: str = "") -> dict:
        _marcar_campos_invalidos(form)
        evento = solicitud.evento_publico
        modo = evento.modo_importe if evento is not None else ModoImporteEvento.LIBRE
        importe_fijo_centavos = ""
        if evento is not None and modo == ModoImporteEvento.FIJO and evento.importe_fijo:
            importe_fijo_centavos = str(
                int((evento.importe_fijo * 100).quantize(Decimal("1")))
            )
        return {
            "token": token,
            "solicitud": solicitud,
            "evento": evento,
            "form": form,
            "error_general": error_general,
            "url_volver": reverse("facturacion:evento_seguimiento", args=[token]),
            "fecha_hoy_local": timezone.localdate().isoformat(),
            "modo_importe": modo,
            "es_modo_fijo": modo == ModoImporteEvento.FIJO,
            "es_modo_categorias": modo == ModoImporteEvento.CATEGORIAS,
            "es_modo_libre": modo == ModoImporteEvento.LIBRE,
            "importe_fijo_centavos": importe_fijo_centavos,
            "pago_obligatorio": bool(evento and evento.comprobante_pago_obligatorio),
            "centro_costo_fijado": (
                evento.get_centro_costo_defecto_display()
                if (evento and evento.centro_costo_defecto)
                else ""
            ),
            "producto_fijado": (
                evento.get_producto_servicio_defecto_display()
                if (evento and evento.producto_servicio_defecto)
                else ""
            ),
            "documento_actual": solicitud.documento_comprobante_inicial,
        }

    def get(self, request, token: str):
        _, solicitud, error_resp = self._resolver(request, token, registrar_acceso=True)
        if error_resp is not None:
            return error_resp
        if solicitud.estado == EstadoSolicitudFacturacion.ANULADA:
            return self._bloqueado(
                request,
                token,
                "Esta solicitud fue anulada y sólo admite consulta.",
                status=403,
            )
        if solicitud.estado != EstadoSolicitudFacturacion.OBSERVADA:
            return self._bloqueado(
                request,
                token,
                "La solicitud no está observada en este momento y no admite correcciones.",
                status=409,
            )
        evento = solicitud.evento_publico
        form = CorregirSolicitudEventoPublicoForm(
            initial=_initial_correccion(solicitud, evento),
            solicitud=solicitud,
            evento=evento,
            documento_actual=bool(solicitud.documento_comprobante_inicial_id),
        )
        return _respuesta_publica(
            request,
            "facturacion/evento_seguimiento_corregir.html",
            self._contexto(token, solicitud, form),
            status=200,
        )

    def post(self, request, token: str):
        _, solicitud, error_resp = self._resolver(request, token, registrar_acceso=True)
        if error_resp is not None:
            return error_resp
        if solicitud.estado == EstadoSolicitudFacturacion.ANULADA:
            return self._bloqueado(
                request,
                token,
                "Esta solicitud fue anulada y no admite modificaciones.",
                status=403,
            )

        evento = solicitud.evento_publico
        form = CorregirSolicitudEventoPublicoForm(
            request.POST,
            request.FILES,
            solicitud=solicitud,
            evento=evento,
            documento_actual=bool(solicitud.documento_comprobante_inicial_id),
        )
        ip = obtener_ip_cliente(request)
        if not consumir_rate_limit_escritura_seguimiento(ip):
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_corregir.html",
                self._contexto(
                    token,
                    solicitud,
                    form,
                    error_general=(
                        "Alcanzaste el límite temporal de envíos. "
                        "Esperá unos minutos antes de volver a intentar."
                    ),
                ),
                status=429,
            )

        try:
            corregir_solicitud_evento_por_token(
                token_plano=token,
                datos=request.POST,
                version_esperada=_version_post(request),
                nota_correccion=request.POST.get("nota_correccion", ""),
                archivo_comprobante=request.FILES.get("archivo_comprobante"),
            )
        except EnlaceNoDisponibleError:
            return self._no_disponible(request, status=404)
        except PermissionDenied as exc:
            return self._bloqueado(request, token, str(exc), status=403)
        except ConflictoConcurrenciaError as exc:
            return self._bloqueado(request, token, str(exc), status=409)
        except (ValidationError, ArchivoInvalido) as exc:
            form.is_valid()
            _errores(form, exc, campo_archivo="archivo_comprobante")
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_corregir.html",
                self._contexto(token, solicitud, form),
                status=400,
            )
        except (DatabaseError, OSError):
            logger.exception("Error de persistencia al corregir solicitud externa por token.")
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_corregir.html",
                self._contexto(
                    token,
                    solicitud,
                    form,
                    error_general=(
                        "No pudimos guardar tu corrección en este momento. "
                        "Intentá nuevamente en unos minutos."
                    ),
                ),
                status=503,
            )

        messages.success(
            request,
            "Corrección enviada. Cooperadora revisará nuevamente tu solicitud.",
        )
        return redirect("facturacion:evento_seguimiento", token=token)


class SeguimientoEventoInformarCobroView(_SeguimientoEventoBaseView):
    """Alta de cobro posterior sin cuenta (PRESENTADA, OBSERVADA o CERRADA; nunca ANULADA)."""

    def _contexto(self, token, solicitud, form, *, error_general: str = "") -> dict:
        _marcar_campos_invalidos(form)
        return {
            "token": token,
            "solicitud": solicitud,
            "evento": solicitud.evento_publico,
            "form": form,
            "error_general": error_general,
            "url_volver": reverse("facturacion:evento_seguimiento", args=[token]),
            "es_correccion": False,
            "cobro": None,
            "titulo_pagina": "Informar cobro",
            "texto_boton": "Informar cobro",
        }

    def get(self, request, token: str):
        _, solicitud, error_resp = self._resolver(request, token, registrar_acceso=True)
        if error_resp is not None:
            return error_resp
        if solicitud.estado == EstadoSolicitudFacturacion.ANULADA:
            return self._bloqueado(
                request,
                token,
                "Esta solicitud fue anulada y no admite nuevos cobros.",
                status=403,
            )
        form = CobroEventoExternoForm(initial={"fecha_operacion": timezone.localdate()})
        return _respuesta_publica(
            request,
            "facturacion/evento_seguimiento_cobro_form.html",
            self._contexto(token, solicitud, form),
            status=200,
        )

    def post(self, request, token: str):
        _, solicitud, error_resp = self._resolver(request, token, registrar_acceso=True)
        if error_resp is not None:
            return error_resp
        if solicitud.estado == EstadoSolicitudFacturacion.ANULADA:
            return self._bloqueado(
                request,
                token,
                "Esta solicitud fue anulada y no admite nuevos cobros.",
                status=403,
            )

        form = CobroEventoExternoForm(request.POST, request.FILES)
        ip = obtener_ip_cliente(request)
        if not consumir_rate_limit_escritura_seguimiento(ip):
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_cobro_form.html",
                self._contexto(
                    token,
                    solicitud,
                    form,
                    error_general=(
                        "Alcanzaste el límite temporal de envíos. "
                        "Esperá unos minutos antes de volver a intentar."
                    ),
                ),
                status=429,
            )

        try:
            informar_cobro_evento_por_token(
                token_plano=token,
                datos=request.POST,
                archivo=request.FILES.get("archivo"),
            )
        except EnlaceNoDisponibleError:
            return self._no_disponible(request, status=404)
        except PermissionDenied as exc:
            return self._bloqueado(request, token, str(exc), status=403)
        except ConflictoConcurrenciaError as exc:
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_cobro_form.html",
                self._contexto(token, solicitud, form, error_general=str(exc)),
                status=409,
            )
        except (ValidationError, ArchivoInvalido) as exc:
            form.is_valid()
            _errores(form, exc, campo_archivo="archivo")
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_cobro_form.html",
                self._contexto(token, solicitud, form),
                status=400,
            )
        except (DatabaseError, OSError):
            logger.exception("Error de persistencia al informar cobro externo por token.")
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_cobro_form.html",
                self._contexto(
                    token,
                    solicitud,
                    form,
                    error_general=(
                        "No pudimos registrar tu cobro en este momento. "
                        "Intentá nuevamente en unos minutos."
                    ),
                ),
                status=503,
            )

        messages.success(
            request,
            "Cobro informado correctamente. Quedó pendiente de verificación por Cooperadora.",
        )
        return redirect("facturacion:evento_seguimiento", token=token)


class SeguimientoEventoCorregirCobroView(_SeguimientoEventoBaseView):
    """Reemplazo de un cobro propio no confirmado desde el enlace privado."""

    def _contexto(self, token, solicitud, cobro, form, *, error_general: str = "") -> dict:
        _marcar_campos_invalidos(form)
        return {
            "token": token,
            "solicitud": solicitud,
            "evento": solicitud.evento_publico,
            "form": form,
            "error_general": error_general,
            "url_volver": reverse("facturacion:evento_seguimiento", args=[token]),
            "es_correccion": True,
            "cobro": cobro,
            "respaldo_actual": respaldo_actual(cobro),
            "titulo_pagina": f"Corregir cobro #{cobro.numero_en_solicitud}",
            "texto_boton": "Guardar corrección del cobro",
        }

    def _cobro_objetivo(self, solicitud, cobro_id: int):
        return (
            solicitud.cobros.select_related("verificacion__rectificacion", "documento")
            .filter(pk=cobro_id)
            .first()
        )

    def get(self, request, token: str, cobro_id: int):
        _, solicitud, error_resp = self._resolver(request, token, registrar_acceso=True)
        if error_resp is not None:
            return error_resp
        if solicitud.estado == EstadoSolicitudFacturacion.ANULADA:
            return self._bloqueado(
                request,
                token,
                "Esta solicitud fue anulada y no admite modificaciones.",
                status=403,
            )
        cobro = self._cobro_objetivo(solicitud, cobro_id)
        if cobro is None:
            raise Http404
        if not puede_corregir_cobro_evento_externo(cobro):
            return self._bloqueado(
                request,
                token,
                "Este cobro no admite correcciones desde el enlace de seguimiento.",
                status=403,
            )
        form = CorregirCobroEventoExternoForm(
            initial={
                "medio": cobro.medio,
                "fecha_operacion": cobro.fecha_operacion,
                "numero_operacion": cobro.numero_operacion,
                "importe": cobro.importe,
            }
        )
        return _respuesta_publica(
            request,
            "facturacion/evento_seguimiento_cobro_form.html",
            self._contexto(token, solicitud, cobro, form),
            status=200,
        )

    def post(self, request, token: str, cobro_id: int):
        _, solicitud, error_resp = self._resolver(request, token, registrar_acceso=True)
        if error_resp is not None:
            return error_resp
        if solicitud.estado == EstadoSolicitudFacturacion.ANULADA:
            return self._bloqueado(
                request,
                token,
                "Esta solicitud fue anulada y no admite modificaciones.",
                status=403,
            )
        cobro = self._cobro_objetivo(solicitud, cobro_id)
        if cobro is None:
            raise Http404
        if not puede_corregir_cobro_evento_externo(cobro):
            return self._bloqueado(
                request,
                token,
                "Este cobro no admite correcciones desde el enlace de seguimiento.",
                status=403,
            )

        form = CorregirCobroEventoExternoForm(request.POST, request.FILES)
        ip = obtener_ip_cliente(request)
        if not consumir_rate_limit_escritura_seguimiento(ip):
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_cobro_form.html",
                self._contexto(
                    token,
                    solicitud,
                    cobro,
                    form,
                    error_general=(
                        "Alcanzaste el límite temporal de envíos. "
                        "Esperá unos minutos antes de volver a intentar."
                    ),
                ),
                status=429,
            )

        try:
            corregir_cobro_evento_por_token(
                token_plano=token,
                cobro_id=cobro_id,
                datos=request.POST,
                archivo=request.FILES.get("archivo"),
            )
        except EnlaceNoDisponibleError:
            return self._no_disponible(request, status=404)
        except ObjetoNoVisibleError as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            return self._bloqueado(request, token, str(exc), status=403)
        except ConflictoConcurrenciaError as exc:
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_cobro_form.html",
                self._contexto(token, solicitud, cobro, form, error_general=str(exc)),
                status=409,
            )
        except (ValidationError, ArchivoInvalido) as exc:
            form.is_valid()
            _errores(form, exc, campo_archivo="archivo")
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_cobro_form.html",
                self._contexto(token, solicitud, cobro, form),
                status=400,
            )
        except (DatabaseError, OSError):
            logger.exception("Error de persistencia al corregir cobro externo por token.")
            return _respuesta_publica(
                request,
                "facturacion/evento_seguimiento_cobro_form.html",
                self._contexto(
                    token,
                    solicitud,
                    cobro,
                    form,
                    error_general=(
                        "No pudimos guardar la corrección del cobro en este momento. "
                        "Intentá nuevamente en unos minutos."
                    ),
                ),
                status=503,
            )

        messages.success(
            request,
            "Cobro corregido. Quedó pendiente de verificación por Cooperadora.",
        )
        return redirect("facturacion:evento_seguimiento", token=token)


class ReenviarEnlaceSeguimientoView(FacturacionView):
    """Acción interna de Cooperadora para rotar y reenviar el enlace de seguimiento (POST)."""

    http_method_names = ["post"]

    def post(self, request, numero: int):
        bandeja = _bandeja_param(request)
        try:
            envio: EnvioCorreoSeguimientoEvento = reenviar_enlace_seguimiento(
                actor=self.actor,
                numero=numero,
            )
        except CooldownReenvioEnlaceError as exc:
            messages.warning(request, str(exc))
            return _redirigir_detalle(numero, bandeja, fragment="seguimiento-evento")
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return _redirigir_detalle(numero, bandeja, fragment="seguimiento-evento")

        if envio.estado == EstadoEnvioCorreoSeguimiento.ENVIADO:
            messages.success(
                request,
                f"Enlace privado de seguimiento renovado y enviado a {envio.destinatario}.",
            )
        elif envio.estado == EstadoEnvioCorreoSeguimiento.OMITIDO_DESHABILITADO:
            messages.warning(
                request,
                "Se generó un nuevo enlace de seguimiento, pero el envío de correos está "
                "deshabilitado en este entorno (AVISOS_EMAIL_ENABLED=False).",
            )
        else:
            messages.error(
                request,
                f"Se renovó el enlace de seguimiento, pero no se pudo enviar el correo a "
                f"{envio.destinatario}: {envio.detalle_error}",
            )
        return _redirigir_detalle(numero, bandeja, fragment="seguimiento-evento")
