"""Vista pública temporal sin cuenta para Eventos / Congresos de facturación (#290)."""

from __future__ import annotations

import logging
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from documentos.policy import ArchivoInvalido

from .eventos_publicos import (
    EventoNoDisponibleError,
    autorizar_evento_en_sesion,
    consumir_rate_limit,
    emitir_token_publico,
    evento_autorizado_en_sesion,
    evento_disponible_por_slug,
    guardar_confirmacion_sesion,
    honeypot_activado,
    leer_confirmacion_sesion,
    obtener_ip_cliente,
    presentar_solicitud_evento_publico,
)
from .forms_eventos_publico import CodigoAccesoEventoForm, SolicitudEventoPublicoForm
from .models_eventos import EventoPublicoFacturacion, ModoImporteEvento
from .seguimiento_eventos import ruta_seguimiento
from .views import _errores, _marcar_campos_invalidos
from .workflow import PresentacionDuplicadaError

logger = logging.getLogger(__name__)


def _respuesta_publica(request, template: str, contexto: dict, *, status: int = 200):
    """Renderiza vista pública limpia sin `actor` en contexto ni caché compartida."""
    contexto_seguro = {k: v for k, v in contexto.items() if k != "actor"}
    respuesta = render(request, template, contexto_seguro, status=status)
    respuesta["Cache-Control"] = "private, no-store"
    respuesta["X-Robots-Tag"] = "noindex, nofollow"
    return respuesta


def _contexto_formulario_publico(
    evento: EventoPublicoFacturacion,
    form: SolicitudEventoPublicoForm,
    token: str,
    *,
    error_general: str = "",
) -> dict:
    _marcar_campos_invalidos(form)
    importe_fijo_centavos = ""
    if evento.modo_importe == ModoImporteEvento.FIJO and evento.importe_fijo is not None:
        importe_fijo_centavos = str(
            int((evento.importe_fijo * 100).quantize(Decimal("1")))
        )
    return {
        "evento": evento,
        "form": form,
        "token": token,
        "error_general": error_general,
        "fecha_hoy_local": timezone.localdate().isoformat(),
        "importe_fijo_centavos": importe_fijo_centavos,
        "modo_importe": evento.modo_importe,
        "es_modo_fijo": evento.modo_importe == ModoImporteEvento.FIJO,
        "es_modo_categorias": evento.modo_importe == ModoImporteEvento.CATEGORIAS,
        "es_modo_libre": evento.modo_importe == ModoImporteEvento.LIBRE,
        "centro_costo_fijado": (
            evento.get_centro_costo_defecto_display() if evento.centro_costo_defecto else ""
        ),
        "producto_fijado": (
            evento.get_producto_servicio_defecto_display()
            if evento.producto_servicio_defecto
            else ""
        ),
    }


class EventoPublicoView(View):
    """Enlace público `/facturacion/eventos/<slug>/` sin login y con aislamiento estricto."""

    def _no_disponible(self, request):
        return _respuesta_publica(
            request,
            "facturacion/evento_publico_no_disponible.html",
            {},
            status=404,
        )

    def _mostrar_codigo(
        self,
        request,
        evento: EventoPublicoFacturacion,
        form: CodigoAccesoEventoForm,
        *,
        status: int = 200,
        error_general: str = "",
    ):
        _marcar_campos_invalidos(form)
        return _respuesta_publica(
            request,
            "facturacion/evento_publico_codigo.html",
            {"evento": evento, "form": form, "error_general": error_general},
            status=status,
        )

    def get(self, request, slug: str):
        evento = evento_disponible_por_slug(slug)
        if evento is None:
            return self._no_disponible(request)

        if request.GET.get("confirmado") == "1":
            resumen = leer_confirmacion_sesion(request.session, evento.slug)
            if resumen is not None:
                return _respuesta_publica(
                    request,
                    "facturacion/evento_publico_confirmacion.html",
                    {"evento": evento, "resumen": resumen},
                    status=200,
                )

        if not evento_autorizado_en_sesion(request.session, evento):
            return self._mostrar_codigo(request, evento, CodigoAccesoEventoForm())

        form = SolicitudEventoPublicoForm(evento=evento)
        token = emitir_token_publico(evento.pk)
        return _respuesta_publica(
            request,
            "facturacion/evento_publico_formulario.html",
            _contexto_formulario_publico(evento, form, token),
            status=200,
        )

    def post(self, request, slug: str):
        evento = evento_disponible_por_slug(slug)
        if evento is None:
            return self._no_disponible(request)

        ip = obtener_ip_cliente(request)
        requiere_paso_codigo = not evento_autorizado_en_sesion(request.session, evento) or (
            request.POST.get("paso") == "codigo" and evento.requiere_codigo_acceso
        )

        # Anti-abuso: honeypot silencioso (nunca escribe en BD ni autoriza).
        if honeypot_activado(request.POST):
            if requiere_paso_codigo:
                return self._mostrar_codigo(
                    request,
                    evento,
                    CodigoAccesoEventoForm(),
                    status=400,
                    error_general=(
                        "No pudimos validar la solicitud. "
                        "Recargá la página e intentá nuevamente."
                    ),
                )
            return _respuesta_publica(
                request,
                "facturacion/evento_publico_formulario.html",
                _contexto_formulario_publico(
                    evento,
                    SolicitudEventoPublicoForm(evento=evento),
                    emitir_token_publico(evento.pk),
                    error_general=(
                        "No pudimos validar el envío del formulario. "
                        "Recargá la página e intentá nuevamente."
                    ),
                ),
                status=400,
            )

        if requiere_paso_codigo:
            if not consumir_rate_limit("codigo", evento.pk, ip):
                return self._mostrar_codigo(
                    request,
                    evento,
                    CodigoAccesoEventoForm(),
                    status=429,
                    error_general=(
                        "Alcanzaste el límite de intentos para ingresar el código de este evento. "
                        "Esperá unos minutos antes de volver a intentar."
                    ),
                )

            form_cod = CodigoAccesoEventoForm(request.POST)
            if not form_cod.is_valid():
                return self._mostrar_codigo(request, evento, form_cod, status=400)
            if not evento.verificar_codigo_acceso(form_cod.cleaned_data["codigo_acceso"]):
                form_cod.add_error(
                    "codigo_acceso",
                    "El código de acceso no es correcto. Verificalo e intentá nuevamente.",
                )
                return self._mostrar_codigo(request, evento, form_cod, status=400)
            autorizar_evento_en_sesion(request.session, evento)
            return redirect("facturacion:evento_publico", slug=evento.slug)

        # Paso de presentación pública.
        token = request.POST.get("token_presentacion", "")
        form = SolicitudEventoPublicoForm(request.POST, request.FILES, evento=evento)

        if not consumir_rate_limit("envio", evento.pk, ip):
            return _respuesta_publica(
                request,
                "facturacion/evento_publico_formulario.html",
                _contexto_formulario_publico(
                    evento,
                    form,
                    token,
                    error_general=(
                        "Alcanzaste el límite de envíos permitidos para este evento. "
                        "Esperá unos minutos antes de volver a intentar."
                    ),
                ),
                status=429,
            )

        try:
            solicitud, categoria_nombre = presentar_solicitud_evento_publico(
                evento=evento,
                datos=request.POST,
                token_presentacion=token,
                archivo_comprobante=request.FILES.get("archivo_comprobante"),
            )
        except EventoNoDisponibleError:
            return self._no_disponible(request)
        except PresentacionDuplicadaError as exc:
            return _respuesta_publica(
                request,
                "facturacion/evento_publico_formulario.html",
                _contexto_formulario_publico(
                    evento,
                    form,
                    emitir_token_publico(evento.pk),
                    error_general=str(exc),
                ),
                status=409,
            )
        except (ValidationError, ArchivoInvalido) as exc:
            form.is_valid()
            _errores(form, exc, campo_archivo="archivo_comprobante")
            return _respuesta_publica(
                request,
                "facturacion/evento_publico_formulario.html",
                _contexto_formulario_publico(evento, form, token),
                status=400,
            )
        except (DatabaseError, OSError):
            logger.exception(
                "Fallo de persistencia en formulario público de evento slug=%s.", evento.slug
            )
            return _respuesta_publica(
                request,
                "facturacion/evento_publico_formulario.html",
                _contexto_formulario_publico(
                    evento,
                    form,
                    token,
                    error_general=(
                        "No pudimos registrar tu solicitud en este momento. "
                        "Intentá nuevamente en unos minutos."
                    ),
                ),
                status=503,
            )

        token_seguimiento = getattr(solicitud, "_token_seguimiento_emitido", "")
        vence_dt = getattr(solicitud, "_enlace_seguimiento_vence_en", None)
        guardar_confirmacion_sesion(
            request.session,
            evento=evento,
            solicitud=solicitud,
            categoria_nombre=categoria_nombre,
            url_seguimiento=ruta_seguimiento(token_seguimiento) if token_seguimiento else "",
            vence_seguimiento=(
                timezone.localtime(vence_dt).strftime("%d/%m/%Y %H:%M") if vence_dt else ""
            ),
        )
        destino = f"{reverse('facturacion:evento_publico', args=[evento.slug])}?confirmado=1"
        return redirect(destino)
