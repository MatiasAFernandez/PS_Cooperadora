"""Vistas Django opt-in para vincular comprobantes existentes de Xubio y recuperar PDF (#253)."""

from __future__ import annotations

from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse

from documentos.policy import ArchivoInvalido
from identidad.services import has_capability

from .comprobantes import autorizar_registro, puede_aceptar_al_registrar
from .consentimiento import consentimiento_explicito
from .integraciones.xubio import (
    XubioAutenticacionError,
    XubioConfiguracionError,
    XubioDeshabilitadoError,
    XubioError,
    XubioNoDisponibleError,
    XubioNoEncontradoError,
    XubioPdfError,
    XubioRespuestaInvalidaError,
)
from .models import LoteExportacionXubio
from .seguimiento import diagnostico
from .views import (
    FacturacionView,
    _bandeja_param,
    _query_bandeja,
    _redirigir_detalle,
    _url_con_bandeja,
)
from .vinculacion_xubio import (
    COINCIDENCIA_EXACTA,
    COINCIDENCIA_MARCA_SOLICITUD,
    COINCIDENCIA_PROBABLE,
    ValidacionVinculacionXubioError,
    confirmar_vinculacion_xubio,
    consultar_candidato_xubio,
    listar_comprobantes_xubio,
    reintentar_pdf_xubio,
    ventana_prebusqueda_xubio,
)
from .workflow import ConflictoConcurrenciaError


def _extraer_errores_validacion(exc: Exception) -> tuple[list[str], dict[str, list[str]]]:
    generales: list[str] = []
    por_campo: dict[str, list[str]] = {}
    if isinstance(exc, ValidationError) and hasattr(exc, "message_dict"):
        for campo, lista in exc.message_dict.items():
            if campo == NON_FIELD_ERRORS:
                generales.extend(str(m) for m in lista)
            else:
                por_campo[campo] = [str(m) for m in lista]
    elif isinstance(exc, ValidationError):
        generales.extend(str(m) for m in exc.messages)
    else:
        generales.append(str(exc))
    return generales, por_campo


def _status_para_error_xubio(exc: XubioError) -> int:
    if isinstance(exc, XubioDeshabilitadoError):
        return 404
    if isinstance(exc, XubioNoEncontradoError):
        return 404
    if isinstance(
        exc, (XubioNoDisponibleError, XubioConfiguracionError, XubioAutenticacionError)
    ):
        return 503
    if isinstance(exc, (XubioPdfError, XubioRespuestaInvalidaError)):
        return 502
    return 400


class VincularXubioView(FacturacionView):
    """Paso 1 (consulta / listado GET) y Paso 2 (vista previa + confirmación POST)."""

    def obtener_cliente(self):
        return None

    def _contexto_base(self, solicitud, *, bandeja: str = "", **extra):
        puede_incorporar = has_capability(self.actor, "documentos.incorporar")
        valores_default = {
            "confirmar_diferencia_importe": False,
            "motivo_diferencia": "",
            "confirmar_enlace_manual": False,
            "recuperar_pdf": puede_incorporar,
            "guardar_sin_pdf_si_falla": False,
            "aceptar_respaldo": False,
        }
        valores = {**valores_default, **extra.pop("valores_confirmacion", {})}
        url_base = _url_con_bandeja(
            reverse("facturacion:vincular_xubio", args=[solicitud.pk]), bandeja
        )
        contexto = {
            "actor": self.actor,
            "solicitud": solicitud,
            "bandeja_actual": bandeja,
            "bandeja_query": _query_bandeja(bandeja),
            "factura_vigente": solicitud.comprobantes.filter(tipo="FACTURA").first(),
            "puede_incorporar_documentos": puede_incorporar,
            "puede_aceptar": puede_aceptar_al_registrar(self.actor),
            "revision_solicitud": diagnostico(solicitud)["revision"],
            "transaccion_id_valor": "",
            "q": "",
            "fecha_desde": "",
            "fecha_hasta": "",
            "listado_xubio": None,
            "busqueda_ejecutada": False,
            "prebusqueda_automatica": False,
            "error_prebusqueda_xubio": "",
            "tiene_coincidencias_solicitud": False,
            "url_volver_listado": url_base,
            "url_reintentar_busqueda": url_base,
            "abrir_busqueda_tecnica": False,
            "diagnostico_candidato": None,
            "errores_generales": [],
            "errores_campos": {},
            "error_pdf_reintentable": False,
            "valores_confirmacion": valores,
        }
        contexto.update(extra)
        listado = contexto.get("listado_xubio")
        if "tiene_coincidencias_solicitud" not in extra and listado is not None:
            contexto["tiene_coincidencias_solicitud"] = any(
                it.coincidencia
                in {
                    COINCIDENCIA_MARCA_SOLICITUD,
                    COINCIDENCIA_EXACTA,
                    COINCIDENCIA_PROBABLE,
                }
                for it in listado
            )
        if "abrir_busqueda_tecnica" not in extra:
            contexto["abrir_busqueda_tecnica"] = bool(
                contexto["transaccion_id_valor"]
                and (
                    contexto["errores_campos"].get("transaccion_id")
                    or (
                        contexto["errores_generales"]
                        and contexto["diagnostico_candidato"] is None
                        and not contexto["error_pdf_reintentable"]
                    )
                )
            )
        return contexto

    def get(self, request, numero):
        if not settings.XUBIO_ENABLED:
            raise Http404
        solicitud = autorizar_registro(self.actor, numero)
        bandeja = _bandeja_param(request)
        transaccion_id = (request.GET.get("transaccion_id") or "").strip()
        q = (request.GET.get("q") or "").strip()
        fecha_desde = (request.GET.get("fecha_desde") or "").strip()
        fecha_hasta = (request.GET.get("fecha_hasta") or "").strip()
        buscar_raw = (request.GET.get("buscar") or "").strip()
        buscar = buscar_raw == "1"
        omitir_prebusqueda = buscar_raw == "0"

        url_base = _url_con_bandeja(
            reverse("facturacion:vincular_xubio", args=[solicitud.pk]), bandeja
        )
        filtros_retorno = {
            k: v
            for k, v in (
                ("q", q),
                ("fecha_desde", fecha_desde),
                ("fecha_hasta", fecha_hasta),
            )
            if v
        }
        if filtros_retorno:
            url_volver_listado = _url_con_bandeja(
                f"{reverse('facturacion:vincular_xubio', args=[solicitud.pk])}"
                f"?{urlencode({**filtros_retorno, 'buscar': '1'})}",
                bandeja,
            )
        else:
            url_volver_listado = url_base

        contexto = self._contexto_base(
            solicitud,
            bandeja=bandeja,
            transaccion_id_valor=transaccion_id,
            q=q,
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
            url_volver_listado=url_volver_listado,
            url_reintentar_busqueda=url_volver_listado,
        )
        status = 200

        if transaccion_id:
            try:
                contexto["diagnostico_candidato"] = consultar_candidato_xubio(
                    actor=self.actor,
                    numero_publico=numero,
                    transaccion_id=transaccion_id,
                    cliente=self.obtener_cliente(),
                )
            except ValidacionVinculacionXubioError as exc:
                generales, por_campo = _extraer_errores_validacion(exc)
                contexto["errores_generales"] = generales
                contexto["errores_campos"] = por_campo
                contexto["abrir_busqueda_tecnica"] = True
                status = 400
            except XubioError as exc:
                contexto["errores_generales"] = [exc.mensaje]
                contexto["abrir_busqueda_tecnica"] = True
                status = _status_para_error_xubio(exc)
        elif omitir_prebusqueda:
            pass
        elif q or fecha_desde or fecha_hasta or buscar:
            contexto["busqueda_ejecutada"] = True
            try:
                listado = listar_comprobantes_xubio(
                    actor=self.actor,
                    numero_publico=numero,
                    q=q or None,
                    fecha_desde=fecha_desde or None,
                    fecha_hasta=fecha_hasta or None,
                    cliente=self.obtener_cliente(),
                )
                contexto["listado_xubio"] = listado
                contexto["tiene_coincidencias_solicitud"] = any(
                    it.coincidencia
                    in {
                        COINCIDENCIA_MARCA_SOLICITUD,
                        COINCIDENCIA_EXACTA,
                        COINCIDENCIA_PROBABLE,
                    }
                    for it in listado
                )
            except ValidacionVinculacionXubioError as exc:
                generales, por_campo = _extraer_errores_validacion(exc)
                contexto["errores_generales"] = generales
                contexto["errores_campos"] = por_campo
                status = 400
            except XubioError as exc:
                contexto["error_prebusqueda_xubio"] = exc.mensaje
                contexto["errores_generales"] = [exc.mensaje]
                status = _status_para_error_xubio(exc)
        else:
            # Pre-búsqueda automática inicial con ventana acotada (nunca rompe la vista).
            desde_def, hasta_def = ventana_prebusqueda_xubio(solicitud)
            contexto["fecha_desde"] = desde_def.isoformat()
            contexto["fecha_hasta"] = hasta_def.isoformat()
            contexto["prebusqueda_automatica"] = True
            contexto["busqueda_ejecutada"] = True
            contexto["url_reintentar_busqueda"] = url_base
            try:
                listado = listar_comprobantes_xubio(
                    actor=self.actor,
                    numero_publico=numero,
                    fecha_desde=desde_def,
                    fecha_hasta=hasta_def,
                    cliente=self.obtener_cliente(),
                )
                contexto["listado_xubio"] = listado
                contexto["tiene_coincidencias_solicitud"] = any(
                    it.coincidencia
                    in {
                        COINCIDENCIA_MARCA_SOLICITUD,
                        COINCIDENCIA_EXACTA,
                        COINCIDENCIA_PROBABLE,
                    }
                    for it in listado
                )
            except ValidacionVinculacionXubioError as exc:
                generales, _ = _extraer_errores_validacion(exc)
                contexto["error_prebusqueda_xubio"] = " ".join(generales) or str(exc)
            except XubioError as exc:
                contexto["error_prebusqueda_xubio"] = exc.mensaje

        return render(request, "facturacion/vincular_xubio.html", contexto, status=status)

    def post(self, request, numero):
        if not settings.XUBIO_ENABLED:
            raise Http404
        solicitud = autorizar_registro(self.actor, numero)
        bandeja = _bandeja_param(request)
        transaccion_id = (request.POST.get("transaccion_id") or "").strip()
        revision_esperada = (request.POST.get("revision") or "").strip()
        valores = {
            "confirmar_diferencia_importe": consentimiento_explicito(
                request.POST.get("confirmar_diferencia_importe")
            ),
            "motivo_diferencia": request.POST.get("motivo_diferencia", ""),
            "confirmar_enlace_manual": consentimiento_explicito(
                request.POST.get("confirmar_enlace_manual")
            ),
            "recuperar_pdf": consentimiento_explicito(request.POST.get("recuperar_pdf")),
            "guardar_sin_pdf_si_falla": consentimiento_explicito(
                request.POST.get("guardar_sin_pdf_si_falla")
            ),
            "aceptar_respaldo": consentimiento_explicito(request.POST.get("aceptar_respaldo")),
        }

        try:
            resultado = confirmar_vinculacion_xubio(
                actor=self.actor,
                numero_publico=numero,
                transaccion_id=transaccion_id,
                revision_esperada=revision_esperada,
                confirmar_diferencia_importe=valores["confirmar_diferencia_importe"],
                motivo_diferencia=valores["motivo_diferencia"],
                confirmar_enlace_manual=valores["confirmar_enlace_manual"],
                recuperar_pdf=valores["recuperar_pdf"],
                guardar_sin_pdf_si_falla=valores["guardar_sin_pdf_si_falla"],
                aceptar_respaldo=valores["aceptar_respaldo"],
                cliente=self.obtener_cliente(),
            )
        except ConflictoConcurrenciaError as exc:
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                transaccion_id_valor=transaccion_id,
                errores_generales=[str(exc)],
                valores_confirmacion=valores,
            )
            return render(request, "facturacion/vincular_xubio.html", contexto, status=409)
        except (ValidacionVinculacionXubioError, ValidationError, ArchivoInvalido) as exc:
            generales, por_campo = _extraer_errores_validacion(exc)
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                transaccion_id_valor=transaccion_id,
                diagnostico_candidato=getattr(exc, "diagnostico", None),
                errores_generales=generales,
                errores_campos=por_campo,
                valores_confirmacion=valores,
            )
            return render(request, "facturacion/vincular_xubio.html", contexto, status=400)
        except (XubioPdfError, XubioNoDisponibleError) as exc:
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                transaccion_id_valor=transaccion_id,
                errores_generales=[exc.mensaje],
                error_pdf_reintentable=bool(transaccion_id and valores["recuperar_pdf"]),
                valores_confirmacion=valores,
            )
            return render(
                request,
                "facturacion/vincular_xubio.html",
                contexto,
                status=_status_para_error_xubio(exc),
            )
        except XubioError as exc:
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                transaccion_id_valor=transaccion_id,
                errores_generales=[exc.mensaje],
                valores_confirmacion=valores,
            )
            return render(
                request,
                "facturacion/vincular_xubio.html",
                contexto,
                status=_status_para_error_xubio(exc),
            )

        if resultado.aviso_pdf:
            messages.warning(request, resultado.aviso_pdf)
        elif resultado.enlazado_a_manual:
            messages.success(request, "Comprobante manual enlazado con Xubio.")
        else:
            messages.success(request, "Comprobante vinculado desde Xubio.")
        return _redirigir_detalle(numero, bandeja)


class ReintentarPdfXubioView(FacturacionView):
    """Operación C: reintento idempotente de descarga de PDF desde Xubio vía POST."""

    def obtener_cliente(self):
        return None

    def post(self, request, numero, comprobante_id):
        if not settings.XUBIO_ENABLED:
            raise Http404
        solicitud = autorizar_registro(self.actor, numero)
        try:
            resultado = reintentar_pdf_xubio(
                actor=self.actor,
                numero_publico=numero,
                comprobante_id=comprobante_id,
                revision_esperada=request.POST.get("revision", ""),
                aceptar_respaldo=request.POST.get("aceptar_respaldo"),
                cliente=self.obtener_cliente(),
            )
        except ConflictoConcurrenciaError as exc:
            return render(
                request,
                "facturacion/error.html",
                {"actor": self.actor, "solicitud": solicitud, "error": str(exc)},
                status=409,
            )
        except (ValidationError, ArchivoInvalido) as exc:
            generales, por_campo = _extraer_errores_validacion(exc)
            mensajes = generales + [m for lista in por_campo.values() for m in lista]
            return render(
                request,
                "facturacion/error.html",
                {
                    "actor": self.actor,
                    "solicitud": solicitud,
                    "error": " ".join(mensajes) or str(exc),
                },
                status=400,
            )
        except XubioError as exc:
            return render(
                request,
                "facturacion/error.html",
                {"actor": self.actor, "solicitud": solicitud, "error": exc.mensaje},
                status=_status_para_error_xubio(exc),
            )

        if resultado.ya_vinculado:
            messages.info(request, "El PDF del comprobante ya estaba descargado y vinculado.")
        else:
            messages.success(request, "PDF recuperado desde Xubio y vinculado al comprobante.")
        lote_id_raw = (request.POST.get("lote_id") or "").strip()
        if (
            lote_id_raw.isascii()
            and lote_id_raw.isdigit()
            and LoteExportacionXubio.objects.filter(pk=int(lote_id_raw)).exists()
        ):
            return redirect("facturacion:xubio_lote_detalle", lote_id=int(lote_id_raw))
        return _redirigir_detalle(numero, _bandeja_param(request))
