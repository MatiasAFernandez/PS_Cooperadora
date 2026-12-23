"""Vistas Django del Centro de Lotes Xubio: exportación Excel (#255) y emisión API (#257)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, DecimalField, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from comunes.actores import resolver_actores_visibles
from identidad.services import has_capability

from .choices import CentroCosto, CondicionIVA, ModalidadCobro, ProductoServicio
from .consentimiento import consentimiento_explicito
from .emision_xubio import (
    MAX_TANDA_EMISION_API,
    ResultadoEmisionLoteApi,
    emitir_lote_api,
    evaluar_requisitos_emision_api,
    reintentar_emision_lote_api,
)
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
from .integraciones.xubio_emision import emision_api_habilitada
from .lotes_xubio import (
    CAMPOS_FISCALES_LOTE,
    cancelar_lote_xubio,
    crear_lote_excel,
    exigir_permiso_lotes_xubio,
    parametros_default_lote_excel,
    previsualizar_lote_excel,
    resumen_configuracion_xubio,
    solicitudes_aptas_exportacion,
)
from .models import (
    ComprobanteExterno,
    EstadoItemLoteXubio,
    EstadoLoteXubio,
    EstadoSolicitudFacturacion,
    EventoPublicoFacturacion,
    ItemLoteExportacionXubio,
    LoteExportacionXubio,
    ModoLoteXubio,
    VinculoComprobanteXubio,
)
from .permissions import ObjetoNoVisibleError
from .seguimiento import diagnostico
from .views import FacturacionView
from .workflow import ConflictoConcurrenciaError
from .xubio_excel import generar_zip_lote_excel
from .xubio_mapeos import (
    MODOS_IVA_CHOICES,
    MODOS_IVA_ETIQUETAS,
    resumen_parametros_fiscales_linea,
)

_CERO = Decimal("0.00")
_DECIMAL_TOTAL = DecimalField(max_digits=14, decimal_places=2)

_MODO_EMISION_API_ETIQUETAS: dict[str, str] = {
    "comprobante_venta": "Comprobante de venta",
    "facturar": "Facturar (numeración automática)",
}


def _formatear_fecha_snapshot(valor: object) -> str:
    texto = str(valor or "").strip()
    if len(texto) == 10:
        try:
            return date.fromisoformat(texto).strftime("%d/%m/%Y")
        except ValueError:
            return texto
    return texto or "—"


_CENTROS_COSTO_OPCIONES = tuple(
    (valor, etiqueta) for valor, etiqueta in CentroCosto.choices if valor != "OPCION_35"
)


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


def _leer_filtros_cola(data) -> dict[str, Any]:
    return {
        "q": (data.get("q") or "").strip(),
        "fecha_desde": (data.get("fecha_desde") or "").strip(),
        "fecha_hasta": (data.get("fecha_hasta") or "").strip(),
        "centro_costo": (data.get("centro_costo") or "").strip(),
        "producto_servicio": (data.get("producto_servicio") or "").strip(),
        "modalidad_cobro": (data.get("modalidad_cobro") or "").strip(),
        "condicion_iva": (data.get("condicion_iva") or "").strip(),
        "origen": (data.get("origen") or "").strip(),
        "evento": (data.get("evento") or "").strip(),
        "solo_cobro_confirmado": consentimiento_explicito(data.get("solo_cobro_confirmado")),
    }


def _leer_parametros_post(data) -> dict[str, Any]:
    defaults = parametros_default_lote_excel()
    return {
        "etiqueta": data.get("etiqueta", defaults["etiqueta"]),
        "fecha_comprobante": data.get("fecha_comprobante", defaults["fecha_comprobante"]),
        "fecha_vencimiento": data.get("fecha_vencimiento", defaults["fecha_vencimiento"]),
        "letra": data.get("letra", defaults["letra"]),
        "punto_venta": data.get("punto_venta", defaults["punto_venta"]),
        "numero_inicial": data.get("numero_inicial", ""),
        "producto_default": data.get("producto_default", defaults["producto_default"]),
        "modo_iva": data.get("modo_iva", defaults["modo_iva"]),
        "alicuota_iva": data.get("alicuota_iva", defaults["alicuota_iva"]),
        "cuenta_contable_clientes": data.get(
            "cuenta_contable_clientes", defaults["cuenta_contable_clientes"]
        ),
        "incluir_centro_costo": consentimiento_explicito(data.get("incluir_centro_costo")),
    }


def _parsear_ids_seleccionados(raw_list: list[str]) -> set[int]:
    ids: set[int] = set()
    for val in raw_list:
        limpio = (val or "").strip()
        if limpio.isascii() and limpio.isdigit():
            ids.add(int(limpio))
    return ids


def _resolver_comprobante_vigente(item: ItemLoteExportacionXubio) -> ComprobanteExterno | None:
    comp = item.comprobante
    if comp is None:
        return None
    if not comp.sustituido:
        return comp
    return (
        ComprobanteExterno.objects.filter(
            solicitud_id=item.solicitud_id,
            tipo=ComprobanteExterno.Tipo.FACTURA,
        )
        .select_related("vinculo_xubio", "documento")
        .first()
        or comp
    )


def _vinculo_vigente_de_comprobante(
    comprobante: ComprobanteExterno | None,
) -> VinculoComprobanteXubio | None:
    if comprobante is None:
        return None
    try:
        vinc = comprobante.vinculo_xubio
    except VinculoComprobanteXubio.DoesNotExist:
        return None
    return vinc if vinc.vigente else None


def _mensaje_resultado_emision(
    request,
    resultado: ResultadoEmisionLoteApi,
    *,
    es_reintento: bool = False,
) -> None:
    prefijo = (
        f"Reintento completado en {resultado.lote.codigo_visible}"
        if es_reintento
        else f"Lote {resultado.lote.codigo_visible} emitido por API"
    )
    if resultado.errores == 0 and resultado.pdfs_pendientes_reintento == 0:
        messages.success(
            request,
            f"{prefijo}: {resultado.conciliados} factura"
            f"{'' if resultado.conciliados == 1 else 's'} emitida"
            f"{'' if resultado.conciliados == 1 else 's'} y vinculada"
            f"{'' if resultado.conciliados == 1 else 's'} (sin CAE).",
        )
        return

    partes: list[str] = []
    if resultado.conciliados:
        partes.append(
            f"{resultado.conciliados} conciliada{'' if resultado.conciliados == 1 else 's'}"
        )
    if resultado.pdfs_pendientes_reintento:
        partes.append(
            f"{resultado.pdfs_pendientes_reintento} con PDF pendiente de reintento"
        )
    if resultado.errores:
        partes.append(
            f"{resultado.errores} con error de emisión (reintentable sin duplicar)"
        )
    messages.warning(request, f"{prefijo}: {', '.join(partes)}.")


def _contexto_detalle_lote(
    actor,
    lote: LoteExportacionXubio,
    *,
    errores_generales: list[str] | None = None,
    error_motivo_lote: str = "",
    motivo_lote_valor: str = "",
    item_error_id: int | None = None,
    error_motivo_item: str = "",
    motivo_item_valor: str = "",
) -> dict[str, Any]:
    items = list(
        lote.items.select_related(
            "solicitud",
            "comprobante",
            "comprobante__vinculo_xubio",
            "comprobante__documento",
        ).order_by("numero_control", "id")
    )
    xubio_enabled = bool(getattr(settings, "XUBIO_ENABLED", False))
    emision_habilitada = emision_api_habilitada()
    puede_incorporar = has_capability(actor, "documentos.incorporar")
    es_lote_api = lote.modo == ModoLoteXubio.API

    for it in items:
        comp_vig = _resolver_comprobante_vigente(it)
        vinc_vig = _vinculo_vigente_de_comprobante(comp_vig)
        estado_pdf = vinc_vig.estado_pdf if vinc_vig is not None else ""
        puede_reintentar_pdf = bool(
            xubio_enabled
            and puede_incorporar
            and comp_vig is not None
            and not comp_vig.sustituido
            and vinc_vig is not None
            and estado_pdf == VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO
            and it.solicitud.estado
            in {
                EstadoSolicitudFacturacion.PRESENTADA,
                EstadoSolicitudFacturacion.OBSERVADA,
            }
        )
        it.comprobante_vigente = comp_vig
        it.comprobante_vigente_id = comp_vig.pk if comp_vig is not None else None
        it.estado_pdf_actual = estado_pdf
        it.transaccion_xubio_id = vinc_vig.transaccion_id if vinc_vig is not None else None
        it.puede_reintentar_pdf = puede_reintentar_pdf
        it.revision_solicitud = (
            diagnostico(it.solicitud)["revision"] if puede_reintentar_pdf else ""
        )

    items_activos = [it for it in items if it.estado != EstadoItemLoteXubio.CANCELADO]
    pendientes = [it for it in items if it.estado == EstadoItemLoteXubio.PENDIENTE]
    conciliados = [it for it in items if it.estado == EstadoItemLoteXubio.CONCILIADO]
    cancelados = [it for it in items if it.estado == EstadoItemLoteXubio.CANCELADO]
    errores_emision = [it for it in items if it.estado == EstadoItemLoteXubio.ERROR_EMISION]

    params = dict(lote.parametros_json or {})
    modo_iva = str(params.get("modo_iva") or "EXENTO_SIN_IVA")
    pv_str = str(params.get("punto_venta_str") or f"{int(params.get('punto_venta') or 1):05d}")
    num_inicial = params.get("numero_inicial")
    numeracion_texto = (
        f"Correlativa desde {int(num_inicial):08d}"
        if num_inicial not in (None, "")
        else "Automática en Xubio (00000000)"
    )

    ids_actores = {str(lote.actor_id)}
    if lote.actor_cancelacion_id is not None:
        ids_actores.add(str(lote.actor_cancelacion_id))
    actores_visibles = resolver_actores_visibles(ids_actores, puede_ver_internos=True)

    modo_emision_api_raw = str(params.get("modo_emision_api") or "")
    modo_emision_api_texto = _MODO_EMISION_API_ETIQUETAS.get(
        modo_emision_api_raw,
        "Comprobante de venta" if es_lote_api else "",
    )
    fecha_comp_raw = params.get("fecha_comprobante", "—")
    fecha_vto_raw = params.get("fecha_vencimiento", "—")

    return {
        "actor": actor,
        "lote": lote,
        "es_lote_api": es_lote_api,
        "xubio_enabled": xubio_enabled,
        "emision_api_habilitada": emision_habilitada,
        "puede_incorporar_documentos": puede_incorporar,
        "items": items,
        "actores_visibles": actores_visibles,
        "total_items": len(items),
        "cantidad_activos": len(items_activos),
        "cantidad_pendientes": len(pendientes),
        "cantidad_conciliados": len(conciliados),
        "cantidad_cancelados": len(cancelados),
        "cantidad_errores": len(errores_emision),
        "clientes_unicos_activos": len({it.cuit_receptor for it in items_activos}),
        "total_activos_ars": sum((it.importe_exportado for it in items_activos), _CERO),
        "total_general_ars": sum((it.importe_exportado for it in items), _CERO),
        "tiene_pendientes": bool(pendientes),
        "tiene_cancelables": bool(pendientes or errores_emision),
        "puede_reintentar_emision": bool(es_lote_api and emision_habilitada and errores_emision),
        "puede_descargar": (
            not es_lote_api
            and lote.estado != EstadoLoteXubio.CANCELADO
            and bool(items_activos)
        ),
        "parametros_vista": {
            "fecha_comprobante": fecha_comp_raw,
            "fecha_comprobante_texto": _formatear_fecha_snapshot(fecha_comp_raw),
            "fecha_vencimiento": fecha_vto_raw,
            "fecha_vencimiento_texto": _formatear_fecha_snapshot(fecha_vto_raw),
            "letra": params.get("letra", "C"),
            "punto_venta_str": pv_str,
            "numeracion_texto": numeracion_texto,
            "modo_iva_texto": MODOS_IVA_ETIQUETAS.get(modo_iva, modo_iva),
            "alicuota_iva": params.get("alicuota_iva", "21"),
            "cuenta_contable_clientes": params.get(
                "cuenta_contable_clientes", "Deudores por Venta"
            ),
            "producto_default": params.get("producto_default", ""),
            "incluir_centro_costo": bool(params.get("incluir_centro_costo", True)),
            "modo_emision_api": modo_emision_api_raw,
            "modo_emision_api_texto": modo_emision_api_texto,
            "punto_venta_id_api": params.get("punto_venta_id_api"),
            "deposito_id_api": params.get("deposito_id_api"),
            "circuito_contable_id_api": params.get("circuito_contable_id_api"),
        },
        "errores_generales": list(errores_generales or []),
        "error_motivo_lote": error_motivo_lote,
        "motivo_lote_valor": motivo_lote_valor,
        "item_error_id": item_error_id,
        "error_motivo_item": error_motivo_item,
        "motivo_item_valor": motivo_item_valor,
    }


def _contexto_preparar_lotes(
    actor,
    request,
    *,
    filtros: dict[str, Any] | None = None,
    parametros: dict[str, Any] | None = None,
    seleccionadas_ids: set[int] | None = None,
    previsualizacion=None,
    errores_generales: list[str] | None = None,
    errores_campos: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    filtros_activos = filtros if filtros is not None else _leer_filtros_cola(request.GET)
    errores_gen = list(errores_generales or [])
    errores_cmp = dict(errores_campos or {})

    try:
        cola = list(solicitudes_aptas_exportacion(actor, filtros_activos))
    except ValidationError as exc:
        gen, cmp = _extraer_errores(exc)
        errores_gen.extend(gen)
        errores_cmp.update(cmp)
        cola = []

    total_lotes = LoteExportacionXubio.objects.count()
    total_pendientes_conciliacion = ItemLoteExportacionXubio.objects.filter(
        estado=EstadoItemLoteXubio.PENDIENTE
    ).count()
    tiene_filtros_activos = any(
        bool(filtros_activos[k])
        for k in (
            "q",
            "fecha_desde",
            "fecha_hasta",
            "centro_costo",
            "producto_servicio",
            "modalidad_cobro",
            "condicion_iva",
            "origen",
            "evento",
            "solo_cobro_confirmado",
        )
    )
    params_activos = parametros if parametros is not None else parametros_default_lote_excel()
    resumen_xubio = resumen_configuracion_xubio()
    sin_producto_configurado = (
        not str(params_activos.get("producto_default") or "").strip()
        and resumen_xubio["cantidad_mapeo_productos"] == 0
    )
    abrir_ajustes_fiscales = sin_producto_configurado or any(
        campo in errores_cmp for campo in CAMPOS_FISCALES_LOTE
    )

    emision_habilitada = emision_api_habilitada()
    emision_api_bloqueos: list[str] = []
    if emision_habilitada and previsualizacion is not None:
        emision_api_bloqueos = evaluar_requisitos_emision_api(previsualizacion.total_seleccionadas)
    puede_emitir_api = bool(
        emision_habilitada
        and previsualizacion is not None
        and previsualizacion.puede_confirmar
        and not emision_api_bloqueos
    )

    base_url = reverse("facturacion:xubio_lotes")
    return {
        "actor": actor,
        "tab_activa": "preparar",
        "url_tab_preparar": base_url,
        "url_tab_lotes": f"{base_url}?tab=lotes",
        "url_tab_conciliar": reverse("facturacion:xubio_conciliar"),
        "total_cola": len(cola),
        "total_lotes": total_lotes,
        "total_pendientes_conciliacion": total_pendientes_conciliacion,
        "solicitudes_cola": cola,
        "filtros": filtros_activos,
        "tiene_filtros_activos": tiene_filtros_activos,
        "limpiar_filtros_url": base_url,
        "opciones_centro_costo": _CENTROS_COSTO_OPCIONES,
        "opciones_producto": ProductoServicio.choices,
        "opciones_modalidad": ModalidadCobro.choices,
        "opciones_condicion_iva": CondicionIVA.choices,
        "opciones_origen": (("habitual", "Habituales"), ("evento", "De evento")),
        "opciones_eventos": list(EventoPublicoFacturacion.objects.order_by("nombre", "pk")),
        "opciones_modo_iva": MODOS_IVA_CHOICES,
        "parametros": params_activos,
        "resumen_parametros_lote": resumen_parametros_fiscales_linea(params_activos),
        "sin_producto_configurado": sin_producto_configurado,
        "abrir_ajustes_fiscales": abrir_ajustes_fiscales,
        "seleccionadas_ids": seleccionadas_ids or set(),
        "previsualizacion": previsualizacion,
        "emision_api_habilitada": emision_habilitada,
        "emision_api_bloqueos": emision_api_bloqueos,
        "puede_emitir_api": puede_emitir_api,
        "max_tanda_emision_api": MAX_TANDA_EMISION_API,
        "resumen_emision_api": resumen_xubio["emision_api"],
        "errores_generales": errores_gen,
        "errores_campos": errores_cmp,
    }


class CentroLotesXubioView(FacturacionView):
    """Centro de lotes Xubio: pestañas Preparar lote (pasos 1 y 2) e Historial de lotes."""

    def _contexto_preparar(self, request, **kwargs) -> dict[str, Any]:
        return _contexto_preparar_lotes(self.actor, request, **kwargs)

    def _contexto_lotes(self, request) -> dict[str, Any]:
        lotes_qs = LoteExportacionXubio.objects.annotate(
            total_items=Count("items"),
            items_pendientes=Count("items", filter=Q(items__estado=EstadoItemLoteXubio.PENDIENTE)),
            items_conciliados=Count(
                "items", filter=Q(items__estado=EstadoItemLoteXubio.CONCILIADO)
            ),
            items_errores=Count(
                "items", filter=Q(items__estado=EstadoItemLoteXubio.ERROR_EMISION)
            ),
            items_cancelados=Count("items", filter=Q(items__estado=EstadoItemLoteXubio.CANCELADO)),
            importe_activo=Coalesce(
                Sum(
                    "items__importe_exportado",
                    filter=~Q(items__estado=EstadoItemLoteXubio.CANCELADO),
                ),
                Value(_CERO),
                output_field=_DECIMAL_TOTAL,
            ),
            importe_total=Coalesce(
                Sum("items__importe_exportado"),
                Value(_CERO),
                output_field=_DECIMAL_TOTAL,
            ),
        ).order_by("-fecha_creacion", "-pk")

        pagina = Paginator(lotes_qs, 25).get_page(request.GET.get("page"))
        ids_actores = {str(lote.actor_id) for lote in pagina}
        actores_visibles = resolver_actores_visibles(ids_actores, puede_ver_internos=True)
        total_cola = solicitudes_aptas_exportacion(self.actor).count()
        total_pendientes_conciliacion = ItemLoteExportacionXubio.objects.filter(
            estado=EstadoItemLoteXubio.PENDIENTE
        ).count()
        base_url = reverse("facturacion:xubio_lotes")

        return {
            "actor": self.actor,
            "tab_activa": "lotes",
            "url_tab_preparar": base_url,
            "url_tab_lotes": f"{base_url}?tab=lotes",
            "url_tab_conciliar": reverse("facturacion:xubio_conciliar"),
            "total_cola": total_cola,
            "total_lotes": pagina.paginator.count,
            "total_pendientes_conciliacion": total_pendientes_conciliacion,
            "pagina_lotes": pagina,
            "is_paginated": pagina.has_other_pages(),
            "actores_visibles": actores_visibles,
            "emision_api_habilitada": emision_api_habilitada(),
            "errores_generales": [],
            "errores_campos": {},
        }

    def get(self, request):
        exigir_permiso_lotes_xubio(self.actor)
        tab = (request.GET.get("tab") or "preparar").strip().lower()
        if tab == "lotes":
            contexto = self._contexto_lotes(request)
            return render(request, "facturacion/xubio_lotes.html", contexto)

        contexto = self._contexto_preparar(request)
        status = 400 if contexto["errores_generales"] or contexto["errores_campos"] else 200
        return render(request, "facturacion/xubio_lotes.html", contexto, status=status)

    def post(self, request):
        exigir_permiso_lotes_xubio(self.actor)
        accion = (request.POST.get("accion") or "previsualizar").strip().lower()
        raw_ids = request.POST.getlist("solicitud_ids")
        seleccionadas_ids = _parsear_ids_seleccionados(raw_ids)
        parametros_post = _leer_parametros_post(request.POST)
        filtros_actuales = _leer_filtros_cola(request.GET)

        if accion == "editar":
            contexto = self._contexto_preparar(
                request,
                filtros=filtros_actuales,
                parametros=parametros_post,
                seleccionadas_ids=seleccionadas_ids,
                previsualizacion=None,
            )
            return render(request, "facturacion/xubio_lotes.html", contexto)

        if accion == "emitir_api":
            if not emision_api_habilitada():
                raise Http404
            vista_emitir = EmitirLoteXubioView()
            vista_emitir.actor = self.actor
            return vista_emitir.post(request)

        if accion == "confirmar":
            try:
                lote = crear_lote_excel(self.actor, raw_ids, parametros_post)
            except ConflictoConcurrenciaError as exc:
                contexto = self._contexto_preparar(
                    request,
                    filtros=filtros_actuales,
                    parametros=parametros_post,
                    seleccionadas_ids=seleccionadas_ids,
                    errores_generales=[str(exc)],
                )
                return render(request, "facturacion/xubio_lotes.html", contexto, status=409)
            except ValidationError as exc:
                gen, cmp = _extraer_errores(exc)
                contexto = self._contexto_preparar(
                    request,
                    filtros=filtros_actuales,
                    parametros=parametros_post,
                    seleccionadas_ids=seleccionadas_ids,
                    errores_generales=gen,
                    errores_campos=cmp,
                )
                return render(request, "facturacion/xubio_lotes.html", contexto, status=400)

            cantidad = lote.items.count()
            messages.success(
                request,
                f"Lote {lote.codigo_visible} creado con {cantidad} solicitud"
                f"{'' if cantidad == 1 else 'es'}. Descargá el paquete ZIP para importarlo "
                "en Xubio.",
            )
            return redirect("facturacion:xubio_lote_detalle", lote_id=lote.pk)

        # Paso 2: vista previa verde / amarillo / rojo
        try:
            previsualizacion = previsualizar_lote_excel(self.actor, raw_ids, parametros_post)
        except ValidationError as exc:
            gen, cmp = _extraer_errores(exc)
            contexto = self._contexto_preparar(
                request,
                filtros=filtros_actuales,
                parametros=parametros_post,
                seleccionadas_ids=seleccionadas_ids,
                errores_generales=gen,
                errores_campos=cmp,
            )
            return render(request, "facturacion/xubio_lotes.html", contexto, status=400)

        contexto = self._contexto_preparar(
            request,
            filtros=filtros_actuales,
            parametros=parametros_post,
            seleccionadas_ids=seleccionadas_ids,
            previsualizacion=previsualizacion,
        )
        return render(request, "facturacion/xubio_lotes.html", contexto)


class EmitirLoteXubioView(FacturacionView):
    """Emisión asistida de facturas por API desde Paso 2 (opt-in; 404 si apagada)."""

    def obtener_cliente(self):
        return None

    def get(self, request):
        if not emision_api_habilitada():
            raise Http404
        exigir_permiso_lotes_xubio(self.actor)
        return redirect("facturacion:xubio_lotes")

    def post(self, request):
        if not emision_api_habilitada():
            raise Http404
        exigir_permiso_lotes_xubio(self.actor)

        raw_ids = request.POST.getlist("solicitud_ids")
        seleccionadas_ids = _parsear_ids_seleccionados(raw_ids)
        parametros_post = _leer_parametros_post(request.POST)
        filtros_actuales = _leer_filtros_cola(request.GET)

        try:
            resultado = emitir_lote_api(
                self.actor,
                raw_ids,
                parametros_post,
                cliente=self.obtener_cliente(),
            )
        except XubioDeshabilitadoError as exc:
            raise Http404 from exc
        except ConflictoConcurrenciaError as exc:
            contexto = _contexto_preparar_lotes(
                self.actor,
                request,
                filtros=filtros_actuales,
                parametros=parametros_post,
                seleccionadas_ids=seleccionadas_ids,
                errores_generales=[str(exc)],
            )
            return render(request, "facturacion/xubio_lotes.html", contexto, status=409)
        except ValidationError as exc:
            gen, cmp = _extraer_errores(exc)
            contexto = _contexto_preparar_lotes(
                self.actor,
                request,
                filtros=filtros_actuales,
                parametros=parametros_post,
                seleccionadas_ids=seleccionadas_ids,
                errores_generales=gen,
                errores_campos=cmp,
            )
            return render(request, "facturacion/xubio_lotes.html", contexto, status=400)
        except XubioError as exc:
            contexto = _contexto_preparar_lotes(
                self.actor,
                request,
                filtros=filtros_actuales,
                parametros=parametros_post,
                seleccionadas_ids=seleccionadas_ids,
                errores_generales=[exc.mensaje],
            )
            return render(
                request,
                "facturacion/xubio_lotes.html",
                contexto,
                status=_status_para_error_xubio(exc),
            )

        _mensaje_resultado_emision(request, resultado, es_reintento=False)
        return redirect("facturacion:xubio_lote_detalle", lote_id=resultado.lote.pk)


class ReintentarEmisionLoteXubioView(FacturacionView):
    """Reintento seguro de ítems `ERROR_EMISION` en un lote API (opt-in; 404 si apagada)."""

    def obtener_cliente(self):
        return None

    def get(self, request, lote_id):
        if not emision_api_habilitada():
            raise Http404
        exigir_permiso_lotes_xubio(self.actor)
        return redirect("facturacion:xubio_lote_detalle", lote_id=lote_id)

    def post(self, request, lote_id):
        if not emision_api_habilitada():
            raise Http404
        exigir_permiso_lotes_xubio(self.actor)

        lote = LoteExportacionXubio.objects.filter(pk=lote_id).first()
        if lote is None:
            raise Http404

        raw_item_id = (request.POST.get("item_id") or "").strip()
        item_id: int | None = None
        if raw_item_id:
            if not raw_item_id.isascii() or not raw_item_id.isdigit() or int(raw_item_id) < 1:
                contexto = _contexto_detalle_lote(
                    self.actor,
                    lote,
                    errores_generales=["El identificador del ítem a reintentar no es válido."],
                )
                return render(request, "facturacion/xubio_lote_detalle.html", contexto, status=400)
            item_id = int(raw_item_id)

        try:
            resultado = reintentar_emision_lote_api(
                self.actor,
                lote_id,
                item_id=item_id,
                cliente=self.obtener_cliente(),
            )
        except XubioDeshabilitadoError as exc:
            raise Http404 from exc
        except ObjetoNoVisibleError as exc:
            raise Http404 from exc
        except ConflictoConcurrenciaError as exc:
            lote_refrescado = LoteExportacionXubio.objects.filter(pk=lote_id).first() or lote
            contexto = _contexto_detalle_lote(
                self.actor,
                lote_refrescado,
                errores_generales=[str(exc)],
            )
            return render(request, "facturacion/xubio_lote_detalle.html", contexto, status=409)
        except ValidationError as exc:
            gen, _ = _extraer_errores(exc)
            lote_refrescado = LoteExportacionXubio.objects.filter(pk=lote_id).first() or lote
            contexto = _contexto_detalle_lote(
                self.actor,
                lote_refrescado,
                errores_generales=gen,
            )
            return render(request, "facturacion/xubio_lote_detalle.html", contexto, status=400)
        except XubioError as exc:
            lote_refrescado = LoteExportacionXubio.objects.filter(pk=lote_id).first() or lote
            contexto = _contexto_detalle_lote(
                self.actor,
                lote_refrescado,
                errores_generales=[exc.mensaje],
            )
            return render(
                request,
                "facturacion/xubio_lote_detalle.html",
                contexto,
                status=_status_para_error_xubio(exc),
            )

        _mensaje_resultado_emision(request, resultado, es_reintento=True)
        return redirect("facturacion:xubio_lote_detalle", lote_id=lote_id)


class DetalleLoteXubioView(FacturacionView):
    """Detalle de un lote: ítems, descarga ZIP (Excel), reintento API/PDF y cancelación."""

    def get(self, request, lote_id):
        exigir_permiso_lotes_xubio(self.actor)
        lote = LoteExportacionXubio.objects.filter(pk=lote_id).first()
        if lote is None:
            raise Http404
        contexto = _contexto_detalle_lote(self.actor, lote)
        return render(request, "facturacion/xubio_lote_detalle.html", contexto)


class DescargarLoteXubioView(FacturacionView):
    """Descarga idempotente del paquete ZIP (Clientes .xlsx, Ventas .xls e instructivo)."""

    def get(self, request, lote_id):
        exigir_permiso_lotes_xubio(self.actor)
        lote = LoteExportacionXubio.objects.filter(pk=lote_id).first()
        if lote is None:
            raise Http404
        if lote.modo == ModoLoteXubio.API:
            raise ConflictoConcurrenciaError(
                "Los lotes emitidos por API no generan paquete ZIP de exportación Excel."
            )
        items_activos = list(
            lote.items.exclude(estado=EstadoItemLoteXubio.CANCELADO).order_by(
                "numero_control", "id"
            )
        )
        if lote.estado == EstadoLoteXubio.CANCELADO or not items_activos:
            raise ConflictoConcurrenciaError(
                "Este lote fue cancelado y no tiene ítems activos para descargar."
            )
        contenido = generar_zip_lote_excel(lote, items=items_activos)
        respuesta = HttpResponse(contenido, content_type="application/zip")
        nombre_archivo = f"{lote.codigo_visible.lower()}.zip"
        respuesta["Content-Disposition"] = f'attachment; filename="{nombre_archivo}"'
        respuesta["X-Content-Type-Options"] = "nosniff"
        respuesta["Cache-Control"] = "no-store"
        return respuesta


class CancelarLoteXubioView(FacturacionView):
    """Cancelación total o parcial (por ítem) con motivo obligatorio vía POST CSRF."""

    def post(self, request, lote_id):
        exigir_permiso_lotes_xubio(self.actor)
        lote = LoteExportacionXubio.objects.filter(pk=lote_id).first()
        if lote is None:
            raise Http404

        motivo = request.POST.get("motivo", "")
        raw_item_id = (request.POST.get("item_id") or "").strip()
        item_id: int | None = None
        if raw_item_id:
            if not raw_item_id.isascii() or not raw_item_id.isdigit():
                contexto = _contexto_detalle_lote(
                    self.actor,
                    lote,
                    errores_generales=["El identificador del ítem a cancelar no es válido."],
                )
                return render(request, "facturacion/xubio_lote_detalle.html", contexto, status=400)
            item_id = int(raw_item_id)

        try:
            lote_actualizado = cancelar_lote_xubio(
                self.actor,
                lote_id,
                item_id=item_id,
                motivo=motivo,
            )
        except ValidationError as exc:
            mensaje = " ".join(exc.messages)
            if item_id is not None:
                contexto = _contexto_detalle_lote(
                    self.actor,
                    lote,
                    errores_generales=[mensaje],
                    item_error_id=item_id,
                    error_motivo_item=mensaje,
                    motivo_item_valor=motivo,
                )
            else:
                contexto = _contexto_detalle_lote(
                    self.actor,
                    lote,
                    errores_generales=[mensaje],
                    error_motivo_lote=mensaje,
                    motivo_lote_valor=motivo,
                )
            return render(request, "facturacion/xubio_lote_detalle.html", contexto, status=400)
        except ConflictoConcurrenciaError as exc:
            lote_refrescado = LoteExportacionXubio.objects.filter(pk=lote_id).first() or lote
            contexto = _contexto_detalle_lote(
                self.actor,
                lote_refrescado,
                errores_generales=[str(exc)],
            )
            return render(request, "facturacion/xubio_lote_detalle.html", contexto, status=409)

        if item_id is not None:
            messages.success(
                request,
                "Ítem cancelado. La solicitud volvió a quedar disponible en la cola de lotes.",
            )
        else:
            messages.success(
                request,
                f"Se cancelaron los ítems abiertos de {lote_actualizado.codigo_visible} y "
                "sus solicitudes volvieron a la cola de lotes.",
            )
        return redirect("facturacion:xubio_lote_detalle", lote_id=lote_id)
