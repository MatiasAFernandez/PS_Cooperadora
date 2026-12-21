"""Vistas Django de conciliación masiva de facturas Xubio (API con PDF y CSV sin PDF, #256)."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import NON_FIELD_ERRORS, PermissionDenied, ValidationError
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse

from identidad.services import has_capability

from .comprobantes import puede_aceptar_al_registrar
from .conciliacion_xubio import (
    MAX_TANDA_CONCILIACION_API,
    SeleccionConciliacionApi,
    SeleccionConciliacionCsv,
    ejecutar_conciliacion_api,
    ejecutar_conciliacion_csv,
    parsear_fecha_csv_xubio,
    parsear_importe_csv_xubio,
    previsualizar_conciliacion_api,
    previsualizar_conciliacion_csv,
)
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
from .lotes_xubio import exigir_permiso_lotes_xubio, solicitudes_aptas_exportacion
from .models import (
    EstadoItemLoteXubio,
    EstadoLoteXubio,
    ItemLoteExportacionXubio,
    LoteExportacionXubio,
)
from .views import FacturacionView


def _extraer_errores(exc: Exception) -> tuple[list[str], dict[str, list[str]]]:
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
    if isinstance(exc, (XubioDeshabilitadoError, XubioNoEncontradoError)):
        return 404
    if isinstance(
        exc, (XubioNoDisponibleError, XubioConfiguracionError, XubioAutenticacionError)
    ):
        return 503
    if isinstance(exc, (XubioPdfError, XubioRespuestaInvalidaError)):
        return 502
    return 400


def _parsear_lote_id_param(valor: object) -> int | None:
    texto = str(valor or "").strip()
    if not texto:
        return None
    if texto.isascii() and texto.isdigit() and int(texto) >= 1:
        return int(texto)
    return None


def _parsear_selecciones_api_post(post_data) -> list[SeleccionConciliacionApi]:
    valores = post_data.getlist("seleccion_api")
    if not valores:
        raise ValidationError("Seleccioná al menos un comprobante para conciliar.")

    selecciones: list[SeleccionConciliacionApi] = []
    for bruto in valores:
        try:
            datos = json.loads(bruto)
        except (TypeError, ValueError) as exc:
            raise ValidationError("La selección enviada contiene un formato inválido.") from exc
        if not isinstance(datos, dict):
            raise ValidationError("La selección enviada contiene un formato inválido.")

        clave = str(datos.get("k") or "").strip()
        try:
            solicitud_id = int(datos["s"])
            transaccion_id = int(datos["t"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError("Faltan identificadores en la selección API.") from exc

        revision = str(datos.get("r") or "").strip()
        selecciones.append(
            SeleccionConciliacionApi(
                solicitud_id=solicitud_id,
                transaccion_id=transaccion_id,
                revision=revision,
                confirmar_diferencia_importe=consentimiento_explicito(
                    post_data.get(f"confirmar_diferencia_{clave}")
                ),
                motivo_diferencia=str(post_data.get(f"motivo_diferencia_{clave}") or ""),
                confirmar_enlace_manual=consentimiento_explicito(
                    post_data.get(f"confirmar_enlace_manual_{clave}")
                ),
            )
        )
    return selecciones


def _parsear_selecciones_csv_post(post_data) -> list[SeleccionConciliacionCsv]:
    valores = post_data.getlist("seleccion_csv")
    if not valores:
        raise ValidationError("Seleccioná al menos una fila del CSV para conciliar.")

    selecciones: list[SeleccionConciliacionCsv] = []
    for bruto in valores:
        try:
            datos = json.loads(bruto)
        except (TypeError, ValueError) as exc:
            raise ValidationError("La selección CSV enviada contiene un formato inválido.") from exc
        if not isinstance(datos, dict):
            raise ValidationError("La selección CSV enviada contiene un formato inválido.")

        clave = str(datos.get("k") or "").strip()
        try:
            solicitud_id = int(datos["s"])
            tipo = str(datos["tp"]).strip().upper()
            letra = str(datos["l"]).strip().upper()
            punto_venta = int(datos["pv"])
            numero = int(datos["n"])
            fecha_emision = parsear_fecha_csv_xubio(datos["fe"])
            importe = parsear_importe_csv_xubio(datos["im"])
            numero_fila = int(datos["f"]) if datos.get("f") is not None else None
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError("Los datos de la fila CSV seleccionada son inválidos.") from exc

        selecciones.append(
            SeleccionConciliacionCsv(
                solicitud_id=solicitud_id,
                tipo=tipo,
                letra=letra,
                punto_venta=punto_venta,
                numero=numero,
                fecha_emision=fecha_emision,
                importe=importe,
                revision=str(datos.get("r") or "").strip(),
                confirmar_diferencia_importe=consentimiento_explicito(
                    post_data.get(f"confirmar_diferencia_{clave}")
                ),
                motivo_diferencia=str(post_data.get(f"motivo_diferencia_{clave}") or ""),
                numero_fila=numero_fila,
            )
        )
    return selecciones


class ConciliarXubioView(FacturacionView):
    """Pestaña «Conciliar facturas» del Centro de Lotes Xubio (API con PDF y CSV sin PDF)."""

    def obtener_cliente(self):
        return None

    def _contexto_base(
        self,
        request,
        *,
        lote_id_valor: str = "",
        fecha_desde: str = "",
        fecha_hasta: str = "",
        cuit_emisor: str | None = None,
        opciones_api: dict[str, bool] | None = None,
        previsualizacion=None,
        resultado_ejecucion=None,
        abrir_conciliacion_csv: bool = False,
        errores_generales: list[str] | None = None,
        errores_campos: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        xubio_enabled = bool(getattr(settings, "XUBIO_ENABLED", False))
        puede_incorporar = has_capability(self.actor, "documentos.incorporar")
        puede_aceptar = puede_aceptar_al_registrar(self.actor)

        lotes_disponibles = list(
            LoteExportacionXubio.objects.exclude(estado=EstadoLoteXubio.CANCELADO)
            .annotate(
                items_pendientes=Count(
                    "items", filter=Q(items__estado=EstadoItemLoteXubio.PENDIENTE)
                ),
                total_items=Count("items"),
            )
            .order_by("-fecha_creacion", "-pk")[:50]
        )

        lote_seleccionado = None
        lote_pk = _parsear_lote_id_param(lote_id_valor)
        if lote_pk is not None:
            lote_seleccionado = next(
                (lt for lt in lotes_disponibles if lt.pk == lote_pk),
                None,
            )
            if lote_seleccionado is None:
                lote_seleccionado = (
                    LoteExportacionXubio.objects.annotate(
                        items_pendientes=Count(
                            "items", filter=Q(items__estado=EstadoItemLoteXubio.PENDIENTE)
                        ),
                        total_items=Count("items"),
                    )
                    .filter(pk=lote_pk)
                    .first()
                )

        cuit_default = getattr(settings, "XUBIO_CUIT_EMISOR", "") or ""
        cuit_valor = cuit_default if cuit_emisor is None else cuit_emisor

        opciones_default = {
            "recuperar_pdf": puede_incorporar,
            "guardar_sin_pdf_si_falla": True,
            "aceptar_respaldo": False,
        }
        if opciones_api:
            opciones_default.update(opciones_api)

        base_lotes = reverse("facturacion:xubio_lotes")
        url_conciliar = reverse("facturacion:xubio_conciliar")
        url_cancelar = (
            reverse("facturacion:xubio_lote_detalle", kwargs={"lote_id": lote_seleccionado.pk})
            if lote_seleccionado is not None
            else f"{base_lotes}?tab=lotes"
        )
        criterios_qs = {
            k: v
            for k, v in (
                ("lote_id", str(lote_seleccionado.pk) if lote_seleccionado else lote_id_valor),
                ("fecha_desde", fecha_desde),
                ("fecha_hasta", fecha_hasta),
            )
            if v
        }
        url_cambiar_criterios = (
            f"{url_conciliar}?{urlencode(criterios_qs)}" if criterios_qs else url_conciliar
        )
        errores_cmp = dict(errores_campos or {})
        abrir_csv_final = bool(
            abrir_conciliacion_csv
            or "archivo_csv" in errores_cmp
            or "cuit_emisor" in errores_cmp
        )

        return {
            "actor": self.actor,
            "tab_activa": "conciliar",
            "url_tab_preparar": base_lotes,
            "url_tab_lotes": f"{base_lotes}?tab=lotes",
            "url_tab_conciliar": url_conciliar,
            "url_cancelar": url_cancelar,
            "url_cambiar_criterios": url_cambiar_criterios,
            "total_cola": solicitudes_aptas_exportacion(self.actor).count(),
            "total_lotes": LoteExportacionXubio.objects.count(),
            "total_pendientes_conciliacion": ItemLoteExportacionXubio.objects.filter(
                estado=EstadoItemLoteXubio.PENDIENTE
            ).count(),
            "xubio_enabled": xubio_enabled,
            "puede_incorporar_documentos": puede_incorporar,
            "puede_aceptar": puede_aceptar,
            "max_tanda_api": MAX_TANDA_CONCILIACION_API,
            "lotes_disponibles": lotes_disponibles,
            "lote_seleccionado": lote_seleccionado,
            "lote_id_valor": str(lote_seleccionado.pk) if lote_seleccionado else lote_id_valor,
            "fecha_desde": fecha_desde,
            "fecha_hasta": fecha_hasta,
            "cuit_emisor": cuit_valor,
            "opciones_api": opciones_default,
            "previsualizacion": previsualizacion,
            "resultado_ejecucion": resultado_ejecucion,
            "abrir_conciliacion_csv": abrir_csv_final,
            "errores_generales": list(errores_generales or []),
            "errores_campos": errores_cmp,
        }

    def get(self, request):
        exigir_permiso_lotes_xubio(self.actor)
        lote_id_raw = (request.GET.get("lote_id") or "").strip()
        fecha_desde = (request.GET.get("fecha_desde") or "").strip()
        fecha_hasta = (request.GET.get("fecha_hasta") or "").strip()

        errores_gen: list[str] = []
        errores_cmp: dict[str, list[str]] = {}
        status = 200

        lote_pk = _parsear_lote_id_param(lote_id_raw)
        if lote_id_raw and lote_pk is None:
            errores_cmp["lote_id"] = ["El identificador de lote no es válido."]
            status = 400
        elif lote_pk is not None:
            lote_obj = LoteExportacionXubio.objects.filter(pk=lote_pk).first()
            if lote_obj is None:
                errores_cmp["lote_id"] = ["El lote seleccionado no existe."]
                status = 400
            elif not fecha_desde:
                fecha_lote = str((lote_obj.parametros_json or {}).get("fecha_comprobante") or "")
                if fecha_lote:
                    fecha_desde = fecha_lote

        contexto = self._contexto_base(
            request,
            lote_id_valor=lote_id_raw if status == 200 else "",
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
            errores_generales=errores_gen,
            errores_campos=errores_cmp,
        )
        return render(request, "facturacion/xubio_conciliar.html", contexto, status=status)

    def post(self, request):
        exigir_permiso_lotes_xubio(self.actor)
        accion = (request.POST.get("accion") or "").strip().lower()
        lote_id_raw = (request.POST.get("lote_id") or "").strip()
        fecha_desde = (request.POST.get("fecha_desde") or "").strip()
        fecha_hasta = (request.POST.get("fecha_hasta") or "").strip()
        cuit_emisor = request.POST.get("cuit_emisor")
        if cuit_emisor is not None:
            cuit_emisor = cuit_emisor.strip()

        opciones_api = {
            "recuperar_pdf": consentimiento_explicito(request.POST.get("recuperar_pdf")),
            "guardar_sin_pdf_si_falla": consentimiento_explicito(
                request.POST.get("guardar_sin_pdf_si_falla")
            ),
            "aceptar_respaldo": consentimiento_explicito(request.POST.get("aceptar_respaldo")),
        }

        if accion in {"previsualizar_api", "confirmar_api"}:
            if not getattr(settings, "XUBIO_ENABLED", False):
                raise Http404

        if accion == "previsualizar_api":
            try:
                prev = previsualizar_conciliacion_api(
                    self.actor,
                    fecha_desde=fecha_desde or None,
                    fecha_hasta=fecha_hasta or None,
                    lote_id=lote_id_raw or None,
                    cliente=self.obtener_cliente(),
                )
            except ValidationError as exc:
                gen, cmp = _extraer_errores(exc)
                contexto = self._contexto_base(
                    request,
                    lote_id_valor=lote_id_raw,
                    fecha_desde=fecha_desde,
                    fecha_hasta=fecha_hasta,
                    cuit_emisor=cuit_emisor,
                    errores_generales=gen,
                    errores_campos=cmp,
                )
                return render(request, "facturacion/xubio_conciliar.html", contexto, status=400)
            except XubioError as exc:
                contexto = self._contexto_base(
                    request,
                    lote_id_valor=lote_id_raw,
                    fecha_desde=fecha_desde,
                    fecha_hasta=fecha_hasta,
                    cuit_emisor=cuit_emisor,
                    errores_generales=[exc.mensaje],
                )
                return render(
                    request,
                    "facturacion/xubio_conciliar.html",
                    contexto,
                    status=_status_para_error_xubio(exc),
                )

            contexto = self._contexto_base(
                request,
                lote_id_valor=lote_id_raw,
                fecha_desde=fecha_desde,
                fecha_hasta=fecha_hasta,
                cuit_emisor=cuit_emisor,
                previsualizacion=prev,
            )
            return render(request, "facturacion/xubio_conciliar.html", contexto)

        if accion == "confirmar_api":
            try:
                selecciones = _parsear_selecciones_api_post(request.POST)
                res_ejec = ejecutar_conciliacion_api(
                    self.actor,
                    selecciones=selecciones,
                    recuperar_pdf=opciones_api["recuperar_pdf"],
                    guardar_sin_pdf_si_falla=opciones_api["guardar_sin_pdf_si_falla"],
                    aceptar_respaldo=opciones_api["aceptar_respaldo"],
                    lote_id=lote_id_raw or None,
                    cliente=self.obtener_cliente(),
                )
            except PermissionDenied:
                raise
            except ValidationError as exc:
                gen, cmp = _extraer_errores(exc)
                contexto = self._contexto_base(
                    request,
                    lote_id_valor=lote_id_raw,
                    fecha_desde=fecha_desde,
                    fecha_hasta=fecha_hasta,
                    cuit_emisor=cuit_emisor,
                    opciones_api=opciones_api,
                    errores_generales=gen,
                    errores_campos=cmp,
                )
                return render(request, "facturacion/xubio_conciliar.html", contexto, status=400)
            except XubioError as exc:
                contexto = self._contexto_base(
                    request,
                    lote_id_valor=lote_id_raw,
                    fecha_desde=fecha_desde,
                    fecha_hasta=fecha_hasta,
                    cuit_emisor=cuit_emisor,
                    opciones_api=opciones_api,
                    errores_generales=[exc.mensaje],
                )
                return render(
                    request,
                    "facturacion/xubio_conciliar.html",
                    contexto,
                    status=_status_para_error_xubio(exc),
                )

            contexto = self._contexto_base(
                request,
                lote_id_valor=lote_id_raw,
                fecha_desde=fecha_desde,
                fecha_hasta=fecha_hasta,
                cuit_emisor=cuit_emisor,
                opciones_api=opciones_api,
                resultado_ejecucion=res_ejec,
            )
            return render(request, "facturacion/xubio_conciliar.html", contexto)

        if accion == "previsualizar_csv":
            archivo_csv = request.FILES.get("archivo_csv")
            if archivo_csv is None:
                contexto = self._contexto_base(
                    request,
                    lote_id_valor=lote_id_raw,
                    fecha_desde=fecha_desde,
                    fecha_hasta=fecha_hasta,
                    cuit_emisor=cuit_emisor,
                    abrir_conciliacion_csv=True,
                    errores_campos={
                        "archivo_csv": ["Seleccioná el archivo Factura.csv exportado desde Xubio."]
                    },
                )
                return render(request, "facturacion/xubio_conciliar.html", contexto, status=400)

            try:
                prev = previsualizar_conciliacion_csv(
                    self.actor,
                    archivo_csv=archivo_csv,
                    cuit_emisor=cuit_emisor or "",
                    lote_id=lote_id_raw or None,
                )
            except ValidationError as exc:
                gen, cmp = _extraer_errores(exc)
                contexto = self._contexto_base(
                    request,
                    lote_id_valor=lote_id_raw,
                    fecha_desde=fecha_desde,
                    fecha_hasta=fecha_hasta,
                    cuit_emisor=cuit_emisor,
                    abrir_conciliacion_csv=True,
                    errores_generales=gen,
                    errores_campos=cmp,
                )
                return render(request, "facturacion/xubio_conciliar.html", contexto, status=400)

            contexto = self._contexto_base(
                request,
                lote_id_valor=lote_id_raw,
                fecha_desde=fecha_desde,
                fecha_hasta=fecha_hasta,
                cuit_emisor=prev.cuit_emisor,
                previsualizacion=prev,
            )
            return render(request, "facturacion/xubio_conciliar.html", contexto)

        if accion == "confirmar_csv":
            try:
                filas_sel = _parsear_selecciones_csv_post(request.POST)
                res_ejec = ejecutar_conciliacion_csv(
                    self.actor,
                    filas_seleccionadas=filas_sel,
                    cuit_emisor=cuit_emisor or "",
                    lote_id=lote_id_raw or None,
                )
            except ValidationError as exc:
                gen, cmp = _extraer_errores(exc)
                contexto = self._contexto_base(
                    request,
                    lote_id_valor=lote_id_raw,
                    fecha_desde=fecha_desde,
                    fecha_hasta=fecha_hasta,
                    cuit_emisor=cuit_emisor,
                    abrir_conciliacion_csv=True,
                    errores_generales=gen,
                    errores_campos=cmp,
                )
                return render(request, "facturacion/xubio_conciliar.html", contexto, status=400)

            contexto = self._contexto_base(
                request,
                lote_id_valor=lote_id_raw,
                fecha_desde=fecha_desde,
                fecha_hasta=fecha_hasta,
                cuit_emisor=cuit_emisor,
                resultado_ejecucion=res_ejec,
            )
            return render(request, "facturacion/xubio_conciliar.html", contexto)

        contexto = self._contexto_base(
            request,
            lote_id_valor=lote_id_raw,
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
            cuit_emisor=cuit_emisor,
            errores_generales=["La acción solicitada no es válida."],
        )
        return render(request, "facturacion/xubio_conciliar.html", contexto, status=400)
