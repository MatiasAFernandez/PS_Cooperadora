"""Vista Django de emisión individual asistida de facturas en Xubio desde el detalle (#277).

Reutiliza el motor del Centro de Lotes Xubio (`previsualizar_lote_excel`, `emitir_lote_api`,
`reintentar_emision_lote_api`, `evaluar_requisitos_emision_api`, `parametros_default_lote_excel`,
`resumen_configuracion_xubio`) sobre una única solicitud (`[solicitud.pk]`), sin duplicar
reglas de payload, clientes, numeración, PDF ni vínculos.
"""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import render

from identidad.services import has_capability

from .comprobantes import puede_registrar_comprobante
from .consentimiento import consentimiento_explicito
from .emision_xubio import (
    ResultadoEmisionLoteApi,
    emitir_lote_api,
    evaluar_requisitos_emision_api,
    reintentar_emision_lote_api,
)
from .envios import (
    EnvioCorreoFacturaError,
    enviar_comprobante_por_correo,
    envio_correo_plataforma_habilitado,
    validar_datos_envio_correo,
)
from .integraciones.xubio import XubioDeshabilitadoError, XubioError
from .integraciones.xubio_emision import emision_api_habilitada
from .lotes_xubio import (
    CAMPOS_FISCALES_LOTE,
    parametros_default_lote_excel,
    previsualizar_lote_excel,
    resumen_configuracion_xubio,
    validar_parametros_lote_excel,
)
from .models import (
    ComprobanteExterno,
    EnvioComprobante,
    EstadoItemLoteXubio,
    EstadoSolicitudFacturacion,
    ItemLoteExportacionXubio,
    ModoLoteXubio,
)
from .permissions import ObjetoNoVisibleError
from .views import FacturacionView, _bandeja_param, _query_bandeja, _redirigir_detalle
from .views_lotes_xubio import (
    _MODO_EMISION_API_ETIQUETAS,
    _extraer_errores,
    _formatear_fecha_snapshot,
    _status_para_error_xubio,
)
from .workflow import ConflictoConcurrenciaError
from .xubio_mapeos import (
    MODOS_IVA_CHOICES,
    MODOS_IVA_ETIQUETAS,
    resumen_parametros_fiscales_linea,
)


def _parametros_default_individual(solicitud) -> dict[str, Any]:
    defaults = parametros_default_lote_excel()
    numero = getattr(solicitud, "numero_visible", solicitud.pk)
    defaults["etiqueta"] = f"Emisión individual #{numero}"
    return defaults


def _leer_parametros_post_individual(data, solicitud) -> dict[str, Any]:
    defaults = _parametros_default_individual(solicitud)
    if "incluir_centro_costo" in data:
        incluir_cc = consentimiento_explicito(data.get("incluir_centro_costo"))
    elif (
        "incluir_centro_costo_presente" in data
        or "letra" in data
        or "modo_iva" in data
    ):
        incluir_cc = False
    else:
        incluir_cc = defaults["incluir_centro_costo"]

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
        "incluir_centro_costo": incluir_cc,
    }


def _parametros_vista_desde_item(item: ItemLoteExportacionXubio) -> dict[str, Any]:
    params = dict(item.lote.parametros_json or {})
    modo_iva = str(params.get("modo_iva") or "EXENTO_SIN_IVA")
    pv_str = str(params.get("punto_venta_str") or f"{int(params.get('punto_venta') or 1):05d}")
    fecha_comp_raw = params.get("fecha_comprobante", "—")
    fecha_vto_raw = params.get("fecha_vencimiento", "—")
    modo_api_raw = str(params.get("modo_emision_api") or "")
    return {
        "fecha_comprobante_texto": _formatear_fecha_snapshot(fecha_comp_raw),
        "fecha_vencimiento_texto": _formatear_fecha_snapshot(fecha_vto_raw),
        "letra": params.get("letra", "C"),
        "punto_venta_str": pv_str,
        "modo_iva_texto": MODOS_IVA_ETIQUETAS.get(modo_iva, modo_iva),
        "alicuota_iva": params.get("alicuota_iva", "21"),
        "modo_emision_api_texto": _MODO_EMISION_API_ETIQUETAS.get(
            modo_api_raw, "Comprobante de venta"
        ),
        "punto_venta_id_api": params.get("punto_venta_id_api"),
    }


class EmitirFacturaXubioView(FacturacionView):
    """Emisión individual de factura en Xubio (opt-in) desde el detalle de la solicitud (#277)."""

    template_name = "facturacion/emitir_xubio_individual.html"

    def obtener_cliente(self):
        return None

    def _cargar_solicitud_autorizada(self, numero: int):
        """Aplica el orden estricto de seguridad (a->b->c) sin llamadas salientes a Xubio."""
        if not emision_api_habilitada():
            raise Http404
        solicitud = self.objeto(numero)
        if not puede_registrar_comprobante(self.actor):
            raise PermissionDenied("No tenés permiso para emitir facturas en Xubio.")
        return solicitud

    def _evaluar_estado_solicitud(
        self, solicitud
    ) -> tuple[str | None, Any | None, Any | None, ItemLoteExportacionXubio | None]:
        """Devuelve `(conflicto_msg, lote_bloqueante, factura_vigente, item_error_api)`."""
        numero = getattr(solicitud, "numero_visible", solicitud.pk)
        if solicitud.estado == EstadoSolicitudFacturacion.OBSERVADA:
            return (
                f"La solicitud #{numero} está en estado «Observada» y debe ser corregida "
                "antes de emitir la factura en Xubio.",
                None,
                None,
                None,
            )
        if solicitud.estado != EstadoSolicitudFacturacion.PRESENTADA:
            return (
                f"La solicitud #{numero} está en estado «{solicitud.get_estado_display()}» "
                "y no admite emisión de facturas en Xubio.",
                None,
                None,
                None,
            )

        factura_vigente = solicitud.comprobantes.filter(
            tipo=ComprobanteExterno.Tipo.FACTURA
        ).first()
        if factura_vigente is not None:
            return (
                f"La solicitud #{numero} ya tiene una factura vigente registrada "
                f"({factura_vigente.identificacion}).",
                None,
                factura_vigente,
                None,
            )

        items_abiertos = list(
            ItemLoteExportacionXubio.objects.filter(
                solicitud=solicitud,
                estado__in=(
                    EstadoItemLoteXubio.PENDIENTE,
                    EstadoItemLoteXubio.ERROR_EMISION,
                ),
            )
            .select_related("lote")
            .order_by("-pk")
        )
        item_pendiente = next(
            (it for it in items_abiertos if it.estado == EstadoItemLoteXubio.PENDIENTE),
            None,
        )
        if item_pendiente is not None:
            return (
                f"La solicitud #{numero} ya tiene un ítem pendiente en el lote "
                f"{item_pendiente.lote.codigo_visible}. Revisalo o cancelalo desde el detalle "
                "del lote antes de emitir otra factura.",
                item_pendiente.lote,
                None,
                None,
            )

        item_error_no_api = next(
            (
                it
                for it in items_abiertos
                if it.estado == EstadoItemLoteXubio.ERROR_EMISION
                and it.lote.modo != ModoLoteXubio.API
            ),
            None,
        )
        if item_error_no_api is not None:
            return (
                f"La solicitud #{numero} tiene un ítem abierto con error en el lote "
                f"{item_error_no_api.lote.codigo_visible}. Cancelalo desde el detalle del lote "
                "antes de emitir una nueva factura.",
                item_error_no_api.lote,
                None,
                None,
            )

        item_error_api = next(
            (
                it
                for it in items_abiertos
                if it.estado == EstadoItemLoteXubio.ERROR_EMISION
                and it.lote.modo == ModoLoteXubio.API
            ),
            None,
        )
        return None, None, None, item_error_api

    def _puede_enviar_al_emitir(self) -> bool:
        return (
            envio_correo_plataforma_habilitado()
            and has_capability(self.actor, "documentos.incorporar")
            and has_capability(self.actor, "documentos.recuperar_contenido")
        )

    def _leer_opciones_correo(self, data, solicitud) -> tuple[bool, str, str]:
        enviar = consentimiento_explicito(data.get("enviar_correo_al_emitir"))
        destinatario = data.get("correo_envio_destinatario")
        if destinatario is None:
            destinatario = solicitud.email_envio_factura
        nota = data.get("correo_envio_nota")
        if nota is None:
            nota = ""
        return enviar, str(destinatario), str(nota)

    def _contexto_base(
        self,
        solicitud,
        *,
        bandeja: str = "",
        parametros: dict[str, Any] | None = None,
        previsualizacion=None,
        item_error_api: ItemLoteExportacionXubio | None = None,
        conflicto_bloqueante: str = "",
        lote_bloqueante=None,
        factura_vigente=None,
        errores_generales: list[str] | None = None,
        errores_campos: dict[str, list[str]] | None = None,
        enviar_correo_al_emitir: bool = False,
        correo_envio_destinatario: str | None = None,
        correo_envio_nota: str = "",
    ) -> dict[str, Any]:
        params_activos = (
            parametros if parametros is not None else _parametros_default_individual(solicitud)
        )
        errores_gen = list(errores_generales or [])
        errores_cmp = dict(errores_campos or {})

        resumen_xubio = resumen_configuracion_xubio()
        emision_api_cfg = resumen_xubio["emision_api"]
        emision_api_bloqueos = evaluar_requisitos_emision_api(1)

        item_preview = (
            previsualizacion.items[0]
            if (previsualizacion is not None and previsualizacion.items)
            else None
        )
        sin_producto_configurado = (
            not str(params_activos.get("producto_default") or "").strip()
            and resumen_xubio["cantidad_mapeo_productos"] == 0
        )
        falta_producto_item = bool(item_preview is not None and not item_preview.producto_xubio)
        abrir_ajustes_fiscales = (
            sin_producto_configurado
            or falta_producto_item
            or any(campo in errores_cmp for campo in CAMPOS_FISCALES_LOTE)
        )
        puede_emitir_api = bool(
            not conflicto_bloqueante
            and item_error_api is None
            and previsualizacion is not None
            and previsualizacion.puede_confirmar
            and not emision_api_bloqueos
        )

        modo_api_raw = str(emision_api_cfg.get("modo_emision") or "comprobante_venta")
        modo_emision_api_texto = _MODO_EMISION_API_ETIQUETAS.get(
            modo_api_raw, "Comprobante de venta"
        )

        puede_enviar_al_emitir = self._puede_enviar_al_emitir()
        dest_correo = (
            solicitud.email_envio_factura
            if correo_envio_destinatario is None
            else correo_envio_destinatario
        )

        return {
            "actor": self.actor,
            "solicitud": solicitud,
            "bandeja_actual": bandeja,
            "bandeja_query": _query_bandeja(bandeja),
            "puede_incorporar_documentos": has_capability(self.actor, "documentos.incorporar"),
            "envio_correo_habilitado": envio_correo_plataforma_habilitado(),
            "puede_enviar_al_emitir": puede_enviar_al_emitir,
            "enviar_correo_al_emitir": bool(enviar_correo_al_emitir and puede_enviar_al_emitir),
            "correo_envio_destinatario": dest_correo,
            "correo_envio_nota": correo_envio_nota,
            "parametros": params_activos,
            "opciones_modo_iva": MODOS_IVA_CHOICES,
            "resumen_parametros_lote": resumen_parametros_fiscales_linea(params_activos),
            "sin_producto_configurado": sin_producto_configurado or falta_producto_item,
            "abrir_ajustes_fiscales": abrir_ajustes_fiscales,
            "previsualizacion": previsualizacion,
            "item_preview": item_preview,
            "resumen_emision_api": emision_api_cfg,
            "modo_emision_api_texto": modo_emision_api_texto,
            "emision_api_bloqueos": emision_api_bloqueos,
            "puede_emitir_api": puede_emitir_api,
            "item_error_api": item_error_api,
            "parametros_reintento": (
                _parametros_vista_desde_item(item_error_api)
                if item_error_api is not None
                else None
            ),
            "conflicto_bloqueante": conflicto_bloqueante,
            "lote_bloqueante": lote_bloqueante,
            "factura_vigente": factura_vigente,
            "errores_generales": errores_gen,
            "errores_campos": errores_cmp,
        }

    def _responder_resultado_emision(
        self,
        request,
        solicitud,
        resultado: ResultadoEmisionLoteApi,
        *,
        bandeja: str = "",
        parametros: dict[str, Any] | None = None,
        enviar_correo_al_emitir: bool = False,
        correo_envio_destinatario: str = "",
        correo_envio_nota: str = "",
    ):
        item_res = resultado.resultados[0] if resultado.resultados else None
        ident = item_res.comprobante_identificacion if item_res is not None else "Factura"
        quiere_enviar = bool(enviar_correo_al_emitir and self._puede_enviar_al_emitir())

        if resultado.conciliados == 1 and resultado.pdfs_pendientes_reintento == 0:
            if (
                resultado.pdfs_descargados == 1
                and quiere_enviar
                and item_res is not None
                and item_res.comprobante_id is not None
            ):
                try:
                    registro = enviar_comprobante_por_correo(
                        actor=self.actor,
                        numero=solicitud.pk,
                        comprobante_id=item_res.comprobante_id,
                        destinatario=correo_envio_destinatario,
                        nota_adicional=correo_envio_nota,
                    )
                except EnvioCorreoFacturaError as exc:
                    messages.warning(
                        request,
                        f"{ident} emitida en Xubio (sin CAE) y vinculada con su PDF privado, "
                        f"pero no se pudo enviar por correo ({exc}). La factura y el PDF "
                        "quedaron guardados; podés reintentar sólo el envío desde el detalle "
                        "sin volver a emitir.",
                    )
                else:
                    if registro.estado == EnvioComprobante.Estado.ENVIADO:
                        messages.success(
                            request,
                            f"{ident} emitida en Xubio (sin CAE), vinculada con su PDF privado "
                            f"y enviada por correo a {registro.destinatario}.",
                        )
                    else:
                        messages.warning(
                            request,
                            f"{ident} emitida en Xubio (sin CAE) y vinculada con su PDF privado, "
                            f"pero falló el envío por correo a {registro.destinatario} "
                            f"({registro.detalle_error}). La factura y el PDF quedaron guardados; "
                            "podés reintentar sólo el envío desde el detalle sin volver a emitir.",
                        )
                return _redirigir_detalle(solicitud.pk, bandeja)

            if resultado.pdfs_descargados == 1:
                messages.success(
                    request,
                    f"{ident} emitida en Xubio (sin CAE) y vinculada con su PDF privado.",
                )
            else:
                messages.success(
                    request,
                    f"{ident} emitida en Xubio (sin CAE) y vinculada a la solicitud.",
                )
            return _redirigir_detalle(solicitud.pk, bandeja)

        if resultado.conciliados == 1 and resultado.pdfs_pendientes_reintento == 1:
            if quiere_enviar:
                messages.warning(
                    request,
                    f"{ident} emitida en Xubio (sin CAE) y vinculada sin PDF porque falló la "
                    "descarga, por lo que no se envió el correo. Reintentá la descarga del PDF "
                    "y luego enviá el correo desde el detalle sin volver a emitir.",
                )
            else:
                messages.warning(
                    request,
                    f"{ident} emitida en Xubio (sin CAE) y vinculada sin PDF porque falló la "
                    "descarga. Podés reintentar la descarga del PDF desde el detalle sin volver "
                    "a emitir.",
                )
            return _redirigir_detalle(solicitud.pk, bandeja)

        item_fallido = (
            ItemLoteExportacionXubio.objects.select_related("lote")
            .filter(
                lote=resultado.lote,
                solicitud=solicitud,
                estado=EstadoItemLoteXubio.ERROR_EMISION,
            )
            .order_by("-pk")
            .first()
        )
        contexto = self._contexto_base(
            solicitud,
            bandeja=bandeja,
            parametros=parametros,
            item_error_api=item_fallido,
            enviar_correo_al_emitir=enviar_correo_al_emitir,
            correo_envio_destinatario=correo_envio_destinatario,
            correo_envio_nota=correo_envio_nota,
        )
        return render(request, self.template_name, contexto)

    def get(self, request, numero: int):
        solicitud = self._cargar_solicitud_autorizada(numero)
        bandeja = _bandeja_param(request)
        conflicto, lote_bloq, factura_vig, item_error_api = self._evaluar_estado_solicitud(
            solicitud
        )
        if conflicto:
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                conflicto_bloqueante=conflicto,
                lote_bloqueante=lote_bloq,
                factura_vigente=factura_vig,
            )
            return render(request, self.template_name, contexto, status=409)

        if item_error_api is not None:
            contexto = self._contexto_base(
                solicitud, bandeja=bandeja, item_error_api=item_error_api
            )
            return render(request, self.template_name, contexto)

        parametros = _parametros_default_individual(solicitud)
        try:
            previsualizacion = previsualizar_lote_excel(
                self.actor, [solicitud.pk], parametros
            )
        except ValidationError as exc:
            gen, cmp = _extraer_errores(exc)
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                parametros=parametros,
                errores_generales=gen,
                errores_campos=cmp,
            )
            return render(request, self.template_name, contexto, status=400)

        contexto = self._contexto_base(
            solicitud,
            bandeja=bandeja,
            parametros=parametros,
            previsualizacion=previsualizacion,
        )
        return render(request, self.template_name, contexto)

    def post(self, request, numero: int):
        solicitud = self._cargar_solicitud_autorizada(numero)
        bandeja = _bandeja_param(request)
        conflicto, lote_bloq, factura_vig, item_error_api = self._evaluar_estado_solicitud(
            solicitud
        )
        if conflicto:
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                conflicto_bloqueante=conflicto,
                lote_bloqueante=lote_bloq,
                factura_vigente=factura_vig,
            )
            return render(request, self.template_name, contexto, status=409)

        accion = (request.POST.get("accion") or "previsualizar").strip().lower()
        if accion not in {"previsualizar", "emitir", "reintentar"}:
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                item_error_api=item_error_api,
                errores_generales=["La acción solicitada no es válida."],
            )
            return render(request, self.template_name, contexto, status=400)

        enviar_correo_al_emitir, correo_dest, correo_nota = self._leer_opciones_correo(
            request.POST, solicitud
        )

        if accion == "reintentar":
            if item_error_api is None:
                parametros_def = _parametros_default_individual(solicitud)
                try:
                    prev_def = previsualizar_lote_excel(
                        self.actor, [solicitud.pk], parametros_def
                    )
                except ValidationError:
                    prev_def = None
                contexto = self._contexto_base(
                    solicitud,
                    bandeja=bandeja,
                    parametros=parametros_def,
                    previsualizacion=prev_def,
                    errores_generales=[
                        "Esta solicitud no tiene un intento fallido de emisión por API para "
                        "reintentar."
                    ],
                )
                return render(request, self.template_name, contexto, status=409)

            bloqueos_env = evaluar_requisitos_emision_api(1)
            if bloqueos_env:
                contexto = self._contexto_base(
                    solicitud,
                    bandeja=bandeja,
                    item_error_api=item_error_api,
                    errores_generales=bloqueos_env,
                )
                return render(request, self.template_name, contexto, status=503)

            if enviar_correo_al_emitir and self._puede_enviar_al_emitir():
                try:
                    validar_datos_envio_correo(correo_dest, correo_nota)
                except EnvioCorreoFacturaError as exc:
                    campo_err = (
                        "correo_envio_nota"
                        if "nota" in str(exc).lower()
                        else "correo_envio_destinatario"
                    )
                    contexto = self._contexto_base(
                        solicitud,
                        bandeja=bandeja,
                        item_error_api=item_error_api,
                        errores_campos={campo_err: [str(exc)]},
                        enviar_correo_al_emitir=enviar_correo_al_emitir,
                        correo_envio_destinatario=correo_dest,
                        correo_envio_nota=correo_nota,
                    )
                    return render(request, self.template_name, contexto, status=400)

            try:
                resultado = reintentar_emision_lote_api(
                    self.actor,
                    item_error_api.lote_id,
                    item_id=item_error_api.pk,
                    cliente=self.obtener_cliente(),
                )
            except (XubioDeshabilitadoError, ObjetoNoVisibleError) as exc:
                raise Http404 from exc
            except ConflictoConcurrenciaError as exc:
                solicitud.refresh_from_db()
                conf2, lote2, fact2, item_err2 = self._evaluar_estado_solicitud(solicitud)
                contexto = self._contexto_base(
                    solicitud,
                    bandeja=bandeja,
                    item_error_api=item_err2,
                    conflicto_bloqueante=conf2 or ("" if item_err2 is not None else str(exc)),
                    lote_bloqueante=lote2,
                    factura_vigente=fact2,
                    errores_generales=[str(exc)] if item_err2 is not None else [],
                    enviar_correo_al_emitir=enviar_correo_al_emitir,
                    correo_envio_destinatario=correo_dest,
                    correo_envio_nota=correo_nota,
                )
                return render(request, self.template_name, contexto, status=409)
            except ValidationError as exc:
                gen, cmp = _extraer_errores(exc)
                contexto = self._contexto_base(
                    solicitud,
                    bandeja=bandeja,
                    item_error_api=item_error_api,
                    errores_generales=gen,
                    errores_campos=cmp,
                    enviar_correo_al_emitir=enviar_correo_al_emitir,
                    correo_envio_destinatario=correo_dest,
                    correo_envio_nota=correo_nota,
                )
                return render(request, self.template_name, contexto, status=400)
            except XubioError as exc:
                contexto = self._contexto_base(
                    solicitud,
                    bandeja=bandeja,
                    item_error_api=item_error_api,
                    errores_generales=[exc.mensaje],
                    enviar_correo_al_emitir=enviar_correo_al_emitir,
                    correo_envio_destinatario=correo_dest,
                    correo_envio_nota=correo_nota,
                )
                return render(
                    request,
                    self.template_name,
                    contexto,
                    status=_status_para_error_xubio(exc),
                )

            return self._responder_resultado_emision(
                request,
                solicitud,
                resultado,
                bandeja=bandeja,
                enviar_correo_al_emitir=enviar_correo_al_emitir,
                correo_envio_destinatario=correo_dest,
                correo_envio_nota=correo_nota,
            )

        if item_error_api is not None:
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                item_error_api=item_error_api,
                errores_generales=[
                    f"Esta solicitud ya tiene un intento fallido en el lote "
                    f"{item_error_api.lote.codigo_visible}. Reintentá la emisión o cancelá el "
                    "ítem desde el detalle del lote para cambiar los parámetros."
                ],
            )
            return render(request, self.template_name, contexto, status=409)

        parametros_post = _leer_parametros_post_individual(request.POST, solicitud)

        if accion == "previsualizar":
            try:
                previsualizacion = previsualizar_lote_excel(
                    self.actor, [solicitud.pk], parametros_post
                )
            except ValidationError as exc:
                gen, cmp = _extraer_errores(exc)
                contexto = self._contexto_base(
                    solicitud,
                    bandeja=bandeja,
                    parametros=parametros_post,
                    errores_generales=gen,
                    errores_campos=cmp,
                    enviar_correo_al_emitir=enviar_correo_al_emitir,
                    correo_envio_destinatario=correo_dest,
                    correo_envio_nota=correo_nota,
                )
                return render(request, self.template_name, contexto, status=400)

            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                parametros=parametros_post,
                previsualizacion=previsualizacion,
                enviar_correo_al_emitir=enviar_correo_al_emitir,
                correo_envio_destinatario=correo_dest,
                correo_envio_nota=correo_nota,
            )
            return render(request, self.template_name, contexto)

        # accion == "emitir"
        try:
            validar_parametros_lote_excel(parametros_post)
            previsualizacion_previa = previsualizar_lote_excel(
                self.actor, [solicitud.pk], parametros_post
            )
        except ValidationError as exc:
            gen, cmp = _extraer_errores(exc)
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                parametros=parametros_post,
                errores_generales=gen,
                errores_campos=cmp,
                enviar_correo_al_emitir=enviar_correo_al_emitir,
                correo_envio_destinatario=correo_dest,
                correo_envio_nota=correo_nota,
            )
            return render(request, self.template_name, contexto, status=400)

        if enviar_correo_al_emitir and self._puede_enviar_al_emitir():
            try:
                validar_datos_envio_correo(correo_dest, correo_nota)
            except EnvioCorreoFacturaError as exc:
                campo_err = (
                    "correo_envio_nota"
                    if "nota" in str(exc).lower()
                    else "correo_envio_destinatario"
                )
                contexto = self._contexto_base(
                    solicitud,
                    bandeja=bandeja,
                    parametros=parametros_post,
                    previsualizacion=previsualizacion_previa,
                    errores_campos={campo_err: [str(exc)]},
                    enviar_correo_al_emitir=enviar_correo_al_emitir,
                    correo_envio_destinatario=correo_dest,
                    correo_envio_nota=correo_nota,
                )
                return render(request, self.template_name, contexto, status=400)

        bloqueos_env = evaluar_requisitos_emision_api(1)
        if bloqueos_env:
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                parametros=parametros_post,
                previsualizacion=previsualizacion_previa,
                errores_generales=bloqueos_env,
                enviar_correo_al_emitir=enviar_correo_al_emitir,
                correo_envio_destinatario=correo_dest,
                correo_envio_nota=correo_nota,
            )
            return render(request, self.template_name, contexto, status=503)

        if not previsualizacion_previa.puede_confirmar:
            motivos = [
                msg
                for item in previsualizacion_previa.bloqueadas
                for msg in item.bloqueos
            ]
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                parametros=parametros_post,
                previsualizacion=previsualizacion_previa,
                errores_generales=motivos
                or ["La solicitud tiene bloqueos pendientes antes de emitir."],
                enviar_correo_al_emitir=enviar_correo_al_emitir,
                correo_envio_destinatario=correo_dest,
                correo_envio_nota=correo_nota,
            )
            return render(request, self.template_name, contexto, status=400)

        try:
            resultado = emitir_lote_api(
                self.actor,
                [solicitud.pk],
                parametros_post,
                cliente=self.obtener_cliente(),
            )
        except XubioDeshabilitadoError as exc:
            raise Http404 from exc
        except ConflictoConcurrenciaError as exc:
            solicitud.refresh_from_db()
            conf2, lote2, fact2, item_err2 = self._evaluar_estado_solicitud(solicitud)
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                parametros=parametros_post,
                item_error_api=item_err2,
                conflicto_bloqueante=conf2 or ("" if item_err2 is not None else str(exc)),
                lote_bloqueante=lote2,
                factura_vigente=fact2,
                errores_generales=[str(exc)] if item_err2 is not None else [],
                enviar_correo_al_emitir=enviar_correo_al_emitir,
                correo_envio_destinatario=correo_dest,
                correo_envio_nota=correo_nota,
            )
            return render(request, self.template_name, contexto, status=409)
        except ValidationError as exc:
            gen, cmp = _extraer_errores(exc)
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                parametros=parametros_post,
                previsualizacion=previsualizacion_previa,
                errores_generales=gen,
                errores_campos=cmp,
                enviar_correo_al_emitir=enviar_correo_al_emitir,
                correo_envio_destinatario=correo_dest,
                correo_envio_nota=correo_nota,
            )
            return render(request, self.template_name, contexto, status=400)
        except XubioError as exc:
            contexto = self._contexto_base(
                solicitud,
                bandeja=bandeja,
                parametros=parametros_post,
                previsualizacion=previsualizacion_previa,
                errores_generales=[exc.mensaje],
                enviar_correo_al_emitir=enviar_correo_al_emitir,
                correo_envio_destinatario=correo_dest,
                correo_envio_nota=correo_nota,
            )
            return render(
                request,
                self.template_name,
                contexto,
                status=_status_para_error_xubio(exc),
            )

        return self._responder_resultado_emision(
            request,
            solicitud,
            resultado,
            bandeja=bandeja,
            parametros=parametros_post,
            enviar_correo_al_emitir=enviar_correo_al_emitir,
            correo_envio_destinatario=correo_dest,
            correo_envio_nota=correo_nota,
        )
