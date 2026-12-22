"""Servicio de emisión asistida de facturas por API desde el Centro de Lotes Xubio (#257).

Garantías arquitectónicas:
- Opt-in estricto: requiere `XUBIO_ENABLED=True` y `XUBIO_EMISION_ENABLED=True`.
- Tanda acotada: máximo 15 solicitudes por ejecución o reintento.
- Cero llamadas HTTP dentro de transacciones SQL (`transaction.atomic` / `operacion_documental`).
- Aislamiento de fallos por solicitud (`ERROR_EMISION` reintentable con mismo `externalId`).
- Si falla sólo la descarga del PDF tras emitir, vincula el comprobante con
  `estado_pdf=PENDIENTE_REINTENTO` y nunca vuelve a emitir.
- Nunca invoca `/solicitarCAE`, nunca acredita cobros, nunca cierra solicitudes y nunca
  envía correos automáticos.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.utils import timezone

from comunes.models import TramiteBase
from comunes.templatetags.formato_ars import ars
from documentos.models import Documento
from documentos.operaciones import operacion_documental
from documentos.policy import ArchivoInvalido
from documentos.services import incorporar
from identidad.services import has_capability

from .comprobantes import TIPOS_DOCUMENTALES, _avisar_factura, pdf_comprobante
from .integraciones.xubio import (
    XubioConfig,
    XubioConfiguracionError,
    XubioDeshabilitadoError,
    XubioError,
    cargar_config_xubio,
)
from .integraciones.xubio_emision import (
    MODO_EMISION_COMPROBANTE_VENTA,
    CatalogosXubioEmision,
    XubioClienteEmision,
    XubioEmisionConfig,
    _extraer_id_positivo,
    _normalizar_clave_catalogo,
    calcular_siguiente_numero_comprobante,
    cargar_config_emision_xubio,
    construir_payload_comprobante_xubio,
    emision_api_habilitada,
    punto_venta_requiere_numeracion_manual,
    resolver_catalogos_emision,
    sanitizar_detalle_error_emision,
)
from .integraciones.xubio_normalizacion import (
    NUMERO_COMPROBANTE_MAXIMO,
    CandidatoComprobanteXubio,
    ClienteXubio,
    XubioNormalizacionError,
    normalizar_cliente,
    normalizar_comprobante_venta,
)
from .lotes_xubio import (
    _CONSTRAINTS_CONFLICTO_LOTE,
    ParametrosLoteExcel,
    _evaluar_solicitudes_para_lote,
    _normalizar_solicitud_ids,
    exigir_permiso_lotes_xubio,
    recalcular_estado_lote,
    validar_parametros_lote_excel,
)
from .models import (
    CobroExterno,
    ComprobanteExterno,
    EstadoItemLoteXubio,
    EstadoLoteXubio,
    EstadoSolicitudFacturacion,
    ItemLoteExportacionXubio,
    LoteExportacionXubio,
    ModoLoteXubio,
    SolicitudFacturacion,
    VinculoComprobanteXubio,
)
from .permissions import ObjetoNoVisibleError, filtrar_solicitudes_visibles
from .validation import validar_cuit
from .vinculacion_xubio import (
    _CONSTRAINTS_CONFLICTO,
    _comprobante_anulado,
    _nombre_archivo_pdf_xubio,
    _validar_config_vinculacion,
)
from .workflow import ConflictoConcurrenciaError
from .xubio_mapeos import CATEGORIAS_IVA_XUBIO

MAX_TANDA_EMISION_API = 15

_CODIGO_API_POR_EXCEL: dict[str, str] = {
    nombre.casefold(): codigo for nombre, codigo in CATEGORIAS_IVA_XUBIO
}


@dataclass(frozen=True)
class ResultadoItemEmisionApi:
    """Resultado individual aislado por ítem de una tanda de emisión API."""

    item_id: int
    solicitud_id: int
    numero_control: int
    estado: str
    comprobante_id: int | None = None
    comprobante_identificacion: str = ""
    transaccion_id: int | None = None
    estado_pdf: str = ""
    documento_id: int | None = None
    detalle_error: str = ""
    aviso_pdf: str = ""


@dataclass(frozen=True)
class ResultadoEmisionLoteApi:
    """Resumen estructurado de una emisión o reintento de lote API."""

    lote: LoteExportacionXubio
    resultados: tuple[ResultadoItemEmisionApi, ...]
    total_procesados: int
    conciliados: int
    errores: int
    pdfs_descargados: int
    pdfs_pendientes_reintento: int
    pdfs_omitidos: int


@dataclass(frozen=True)
class _TrabajoEmisionItem:
    item_id: int
    solicitud_id: int
    clave_idempotencia: str
    numero_control: int
    marca_conciliacion: str
    nombre_cliente_canonico: str
    cuit_receptor: str
    condicion_iva_xubio: str
    codigo_iva_api: str
    email_cliente: str
    producto_xubio: str
    centro_costo_xubio: str
    importe_exportado: Decimal
    detalle_exportado: str


def exigir_emision_api_habilitada(config_source: object | None = None) -> None:
    if not emision_api_habilitada(config_source):
        raise XubioDeshabilitadoError(
            "La emisión asistida por API en Xubio está deshabilitada."
        )


def evaluar_requisitos_emision_api(
    cantidad_seleccionadas: int,
    config_source: object | None = None,
) -> list[str]:
    """Evalúa requisitos previos para ofrecer emisión API en Paso 2 (sin llamadas externas)."""
    fuente = settings if config_source is None else config_source
    bloqueos: list[str] = []

    if cantidad_seleccionadas > MAX_TANDA_EMISION_API:
        bloqueos.append(
            f"La emisión asistida por API admite hasta {MAX_TANDA_EMISION_API} solicitudes "
            f"por tanda (seleccionaste {cantidad_seleccionadas}). Reducí la selección o usá "
            "la exportación Excel."
        )

    pv_id = getattr(fuente, "XUBIO_PUNTO_VENTA_ID", None)
    if isinstance(pv_id, bool) or not isinstance(pv_id, int) or pv_id < 1:
        bloqueos.append(
            "Falta configurar XUBIO_PUNTO_VENTA_ID en el entorno para emitir facturas por API."
        )

    empresa_id = str(getattr(fuente, "XUBIO_EMPRESA_ID", "") or "").strip()
    if not empresa_id:
        bloqueos.append("Falta configurar XUBIO_EMPRESA_ID en el entorno.")
    elif len(empresa_id) > 100:
        bloqueos.append("XUBIO_EMPRESA_ID supera el máximo de 100 caracteres.")

    cuit_emisor = str(getattr(fuente, "XUBIO_CUIT_EMISOR", "") or "").strip()
    if not cuit_emisor:
        bloqueos.append("Falta configurar XUBIO_CUIT_EMISOR en el entorno.")
    else:
        try:
            validar_cuit(cuit_emisor)
        except ValidationError:
            bloqueos.append("XUBIO_CUIT_EMISOR debe tener 11 dígitos válidos sin separadores.")

    return bloqueos


def _validar_config_emision_completa(emision_config: XubioEmisionConfig) -> XubioEmisionConfig:
    if not emision_config.base.enabled or not emision_config.emision_enabled:
        raise XubioDeshabilitadoError(
            "La emisión asistida por API en Xubio está deshabilitada."
        )
    _validar_config_vinculacion(emision_config.base)
    if emision_config.punto_venta_id is None:
        raise XubioConfiguracionError(
            "Configurá XUBIO_PUNTO_VENTA_ID para emitir facturas por API en Xubio."
        )
    return emision_config


def _resolver_cliente_emision_y_config(
    cliente: Any | None,
) -> tuple[Any, XubioEmisionConfig]:
    exigir_emision_api_habilitada()
    if cliente is None:
        emision_config = cargar_config_emision_xubio()
        _validar_config_emision_completa(emision_config)
        return XubioClienteEmision(config=emision_config), emision_config

    emision_cfg = getattr(cliente, "emision_config", None)
    if not isinstance(emision_cfg, XubioEmisionConfig):
        base_cfg = getattr(cliente, "config", None)
        if not isinstance(base_cfg, XubioConfig):
            base_cfg = cargar_config_xubio()
        emision_cfg = XubioEmisionConfig(
            base=base_cfg,
            emision_enabled=emision_api_habilitada(),
            modo_emision=str(
                getattr(settings, "XUBIO_MODO_EMISION", MODO_EMISION_COMPROBANTE_VENTA)
            ).strip(),
            punto_venta_id=getattr(settings, "XUBIO_PUNTO_VENTA_ID", None),
            deposito_id=getattr(settings, "XUBIO_DEPOSITO_ID", None),
            circuito_contable_id=getattr(settings, "XUBIO_CIRCUITO_CONTABLE_ID", None),
        )
    _validar_config_emision_completa(emision_cfg)
    return cliente, emision_cfg


def _secretos_de_cliente(
    cliente: Any,
    emision_config: XubioEmisionConfig,
) -> tuple[str | None, ...]:
    obtener = getattr(cliente, "_secretos_activos", None)
    if callable(obtener):
        return tuple(obtener())
    return (emision_config.base.client_id, emision_config.base.client_secret)


def _resolver_categoria_fiscal_item(
    catalogos: CatalogosXubioEmision,
    *,
    codigo_iva_api: str,
    condicion_iva_xubio: str,
) -> dict[str, Any]:
    if codigo_iva_api:
        match = catalogos.categorias_fiscales_por_codigo.get(
            _normalizar_clave_catalogo(codigo_iva_api)
        )
        if match is not None:
            return match
    if condicion_iva_xubio:
        match = catalogos.categorias_fiscales_por_nombre.get(
            _normalizar_clave_catalogo(condicion_iva_xubio)
        )
        if match is not None:
            return match
    raise XubioConfiguracionError(
        f"La condición ante el IVA «{condicion_iva_xubio or codigo_iva_api}» "
        "no existe en el catálogo de categorías fiscales de Xubio."
    )


def _resolver_producto_item(
    catalogos: CatalogosXubioEmision,
    producto_xubio: str,
) -> dict[str, Any]:
    match = catalogos.productos_por_clave.get(_normalizar_clave_catalogo(producto_xubio))
    if match is None:
        raise XubioConfiguracionError(
            f"El producto o servicio «{producto_xubio}» no existe en el catálogo de Xubio."
        )
    return match


def _resolver_centro_costo_item(
    catalogos: CatalogosXubioEmision,
    centro_costo_xubio: str,
) -> dict[str, Any] | None:
    limpio = (centro_costo_xubio or "").strip()
    if not limpio:
        return None
    match = catalogos.centros_costo_por_clave.get(_normalizar_clave_catalogo(limpio))
    if match is None:
        raise XubioConfiguracionError(
            f"El centro de costo «{limpio}» no existe en el catálogo de Xubio."
        )
    return match


def _persistir_error_items(
    lote_id: int,
    errores_por_item: Mapping[int, str],
) -> LoteExportacionXubio:
    """Transacción SQL corta: registra `ERROR_EMISION` y recalcula el estado del lote."""
    with transaction.atomic():
        lote = LoteExportacionXubio.objects.select_for_update().get(pk=lote_id)
        todos = list(lote.items.select_for_update().order_by("numero_control", "id"))
        for it in todos:
            if it.pk in errores_por_item:
                it.estado = EstadoItemLoteXubio.ERROR_EMISION
                it.detalle_error = errores_por_item[it.pk]
                it.save(update_fields=["estado", "detalle_error"])
        nuevo_estado = recalcular_estado_lote(todos)
        if lote.estado != nuevo_estado:
            lote.estado = nuevo_estado
            lote.save(update_fields=["estado"])
        return lote


def _persistir_comprobante_emitido(
    *,
    actor: Any,
    lote_id: int,
    trabajo: _TrabajoEmisionItem,
    candidato: CandidatoComprobanteXubio,
    emision_config: XubioEmisionConfig,
    archivo_validado: Any | None,
    estado_pdf: str,
) -> tuple[ComprobanteExterno, VinculoComprobanteXubio, Documento | None]:
    """Transacción SQL corta y atómica: vincula factura emitida, PDF opcional y actualiza lote."""
    try:
        with operacion_documental() as escrituras:
            base = TramiteBase.objects.select_for_update().get(
                circuito="FACTURACION",
                numero_publico=trabajo.solicitud_id,
            )
            solicitud = SolicitudFacturacion.objects.select_for_update().get(tramite_base=base)
            lote = LoteExportacionXubio.objects.select_for_update().get(pk=lote_id)
            todos = list(lote.items.select_for_update().order_by("numero_control", "id"))
            item = next((it for it in todos if it.pk == trabajo.item_id), None)
            if item is None:
                raise ConflictoConcurrenciaError("El ítem del lote no existe.")

            if solicitud.estado not in {
                EstadoSolicitudFacturacion.PRESENTADA,
                EstadoSolicitudFacturacion.OBSERVADA,
            }:
                raise ConflictoConcurrenciaError(
                    f"La solicitud #{solicitud.pk} cambió a estado "
                    f"«{solicitud.get_estado_display()}» y no admite vinculación."
                )

            if solicitud.comprobantes.filter(tipo=ComprobanteExterno.Tipo.FACTURA).exists():
                raise ConflictoConcurrenciaError(
                    f"La solicitud #{solicitud.pk} ya tiene una factura vigente registrada."
                )

            motivo_diferencia = ""
            if (
                solicitud.importe_factura is not None
                and candidato.importe != solicitud.importe_factura
            ):
                motivo_diferencia = (
                    f"Emisión asistida por API ({lote.codigo_visible}): importe emitido "
                    f"{ars(candidato.importe)} frente a importe solicitado "
                    f"{ars(solicitud.importe_factura)}."
                )

            documento = (
                incorporar(
                    actor=actor,
                    referencia=str(base.referencia),
                    archivo=archivo_validado,
                    tipo=TIPOS_DOCUMENTALES["FACTURA"],
                    procedencia="EXTERNO_XUBIO",
                    _escrituras=escrituras,
                )
                if archivo_validado is not None
                else None
            )

            comprobante = ComprobanteExterno.objects.create(
                solicitud=solicitud,
                tipo=ComprobanteExterno.Tipo.FACTURA,
                cuit_emisor=candidato.cuit_emisor,
                letra=candidato.letra,
                punto_venta=candidato.punto_venta,
                numero=candidato.numero,
                fecha_emision=candidato.fecha_emision,
                importe=candidato.importe,
                procedencia="EXTERNO_XUBIO",
                origen_aclaracion="",
                factura_origen=None,
                documento=documento,
                actor_id=actor.subject_id,
                motivo_correccion=motivo_diferencia,
            )
            vinculo = VinculoComprobanteXubio.objects.create(
                comprobante=comprobante,
                empresa_xubio_id=emision_config.base.empresa_id,
                recurso_xubio=candidato.recurso_xubio,
                transaccion_id=candidato.transaccion_id,
                external_id=candidato.external_id or trabajo.clave_idempotencia,
                cae=candidato.cae or "",
                cae_vencimiento=candidato.cae_vencimiento,
                estado_pdf=estado_pdf,
                motivo_diferencia=motivo_diferencia,
                vigente=True,
                actor_id=actor.subject_id,
            )

            item.estado = EstadoItemLoteXubio.CONCILIADO
            item.comprobante = comprobante
            item.detalle_error = ""
            item.save(update_fields=["estado", "comprobante", "detalle_error"])

            nuevo_estado = recalcular_estado_lote(todos)
            if lote.estado != nuevo_estado:
                lote.estado = nuevo_estado
                lote.save(update_fields=["estado"])

            _avisar_factura(comprobante)
            return comprobante, vinculo, documento
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
        if constraint in _CONSTRAINTS_CONFLICTO:
            raise ConflictoConcurrenciaError(
                "El comprobante ya estaba registrado o vinculado concurrentemente."
            ) from exc
        raise


def _normalizar_y_validar_comprobante_emitido(
    *,
    comprobante_raw: Mapping[str, Any],
    trabajo: _TrabajoEmisionItem,
    cliente_norm: ClienteXubio | None,
    catalogos: CatalogosXubioEmision,
    emision_config: XubioEmisionConfig,
    cliente_activo: Any,
) -> CandidatoComprobanteXubio:
    if _comprobante_anulado(comprobante_raw):
        raise XubioError("El comprobante devuelto por Xubio figura anulado.")

    cliente_para_norm: ClienteXubio | Mapping[str, Any] | None = cliente_norm
    raw_cli = comprobante_raw.get("cliente")
    if isinstance(raw_cli, Mapping):
        cli_id_payload = _extraer_id_positivo(raw_cli, ("cliente_id", "clienteId", "ID", "id"))
        if (
            cliente_norm is not None
            and cli_id_payload is not None
            and cli_id_payload != cliente_norm.cliente_id
        ):
            cliente_para_norm = normalizar_cliente(cliente_activo.obtener_cliente(cli_id_payload))
        elif cliente_norm is not None and cliente_norm.cuit is None:
            cliente_para_norm = normalizar_cliente(
                cliente_activo.obtener_cliente(cliente_norm.cliente_id)
            )

    candidato = normalizar_comprobante_venta(
        comprobante_raw,
        cliente=cliente_para_norm,
        punto_venta=catalogos.punto_venta_norm,
        empresa_xubio_id=emision_config.base.empresa_id,
        cuit_emisor=emision_config.base.cuit_emisor,
    )
    if candidato.tipo != ComprobanteExterno.Tipo.FACTURA:
        raise XubioError(
            "La emisión por lotes sólo admite comprobantes de tipo Factura (tipo=1)."
        )
    if candidato.cuit_receptor_xubio != trabajo.cuit_receptor:
        raise XubioError(
            "El CUIT receptor devuelto por Xubio no coincide con la solicitud."
        )
    return candidato


def _ejecutar_fase_http_emision(
    *,
    actor: Any,
    lote_id: int,
    trabajos: list[_TrabajoEmisionItem],
    params: ParametrosLoteExcel,
    cliente_activo: Any,
    emision_config: XubioEmisionConfig,
    puede_incorporar_pdf: bool,
) -> ResultadoEmisionLoteApi:
    """Fase 2: catálogos, alta/reutilización de cliente, emisión, GET y PDF fuera de SQL."""
    secretos = _secretos_de_cliente(cliente_activo, emision_config)
    necesita_cc = any(bool(t.centro_costo_xubio) for t in trabajos)

    try:
        catalogos = resolver_catalogos_emision(
            cliente_activo,
            emision_config,
            incluir_centros_costo=necesita_cc,
        )
        pv_numero = catalogos.punto_venta_norm.numero_punto_venta or params.punto_venta
        numero_base_asistido: int | None = None
        if (
            emision_config.modo_emision == MODO_EMISION_COMPROBANTE_VENTA
            and params.numero_inicial is None
            and punto_venta_requiere_numeracion_manual(
                catalogos.punto_venta_norm.modo_numeracion
            )
        ):
            comprobantes_recientes = cliente_activo.listar_comprobantes_venta()
            numero_base_asistido = calcular_siguiente_numero_comprobante(
                comprobantes_recientes,
                punto_venta=pv_numero,
                letra=params.letra,
            )
            if numero_base_asistido + len(trabajos) - 1 > NUMERO_COMPROBANTE_MAXIMO:
                raise XubioConfiguracionError(
                    "La numeración correlativa asistida supera el máximo permitido (99999999)."
                )
    except (XubioError, ValueError) as exc:
        detalle = sanitizar_detalle_error_emision(exc, secretos=secretos)
        lote_act = _persistir_error_items(
            lote_id, {t.item_id: detalle for t in trabajos}
        )
        resultados_fallo = tuple(
            ResultadoItemEmisionApi(
                item_id=t.item_id,
                solicitud_id=t.solicitud_id,
                numero_control=t.numero_control,
                estado=EstadoItemLoteXubio.ERROR_EMISION,
                detalle_error=detalle,
            )
            for t in trabajos
        )
        return ResultadoEmisionLoteApi(
            lote=lote_act,
            resultados=resultados_fallo,
            total_procesados=len(resultados_fallo),
            conciliados=0,
            errores=len(resultados_fallo),
            pdfs_descargados=0,
            pdfs_pendientes_reintento=0,
            pdfs_omitidos=0,
        )

    clientes_por_cuit: dict[str, tuple[int, ClienteXubio]] = {}
    resultados: list[ResultadoItemEmisionApi] = []
    conciliados = 0
    errores = 0
    pdfs_descargados = 0
    pdfs_pendientes = 0
    pdfs_omitidos = 0

    for indice, trabajo in enumerate(trabajos):
        try:
            cat_fiscal = _resolver_categoria_fiscal_item(
                catalogos,
                codigo_iva_api=trabajo.codigo_iva_api,
                condicion_iva_xubio=trabajo.condicion_iva_xubio,
            )
            producto_ref = _resolver_producto_item(catalogos, trabajo.producto_xubio)
            cc_ref = _resolver_centro_costo_item(catalogos, trabajo.centro_costo_xubio)

            if trabajo.cuit_receptor in clientes_por_cuit:
                cliente_id, cliente_norm = clientes_por_cuit[trabajo.cuit_receptor]
            else:
                cliente_raw = cliente_activo.asegurar_cliente_por_cuit(
                    nombre=trabajo.nombre_cliente_canonico,
                    cuit=trabajo.cuit_receptor,
                    categoria_fiscal=cat_fiscal,
                    email=trabajo.email_cliente,
                )
                cliente_norm = normalizar_cliente(cliente_raw)
                cliente_id = cliente_norm.cliente_id
                if cliente_norm.cuit is None:
                    # Normalizar manteniendo el CUIT verificado de alta para lectura posterior.
                    cliente_norm = ClienteXubio(
                        cliente_id=cliente_norm.cliente_id,
                        nombre=cliente_norm.nombre,
                        razon_social=cliente_norm.razon_social,
                        cuit=trabajo.cuit_receptor,
                        identificacion_tributaria=cliente_norm.identificacion_tributaria,
                        categoria_fiscal=cliente_norm.categoria_fiscal,
                        email=cliente_norm.email,
                        activo=cliente_norm.activo,
                    )
                clientes_por_cuit[trabajo.cuit_receptor] = (cliente_id, cliente_norm)

            numero_doc_opt: str | None = None
            if emision_config.modo_emision == MODO_EMISION_COMPROBANTE_VENTA:
                if params.numero_inicial is not None:
                    sec = params.numero_inicial + trabajo.numero_control - 1
                    numero_doc_opt = f"{params.letra}-{pv_numero:05d}-{sec:08d}"
                elif numero_base_asistido is not None:
                    sec = numero_base_asistido + indice
                    numero_doc_opt = f"{params.letra}-{pv_numero:05d}-{sec:08d}"

            payload_comp = construir_payload_comprobante_xubio(
                cliente_id=cliente_id,
                punto_venta_ref=catalogos.punto_venta_ref,
                moneda_ars=catalogos.moneda_ars,
                producto_ref=producto_ref,
                fecha_comprobante=params.fecha_comprobante,
                fecha_vencimiento=params.fecha_vencimiento,
                letra=params.letra,
                modo_iva=params.modo_iva,
                alicuota_iva=params.alicuota_iva,
                importe_exportado=trabajo.importe_exportado,
                detalle_exportado=trabajo.detalle_exportado,
                external_id=trabajo.clave_idempotencia,
                marca_conciliacion=trabajo.marca_conciliacion,
                etiqueta=params.etiqueta,
                centro_costo_ref=cc_ref,
                deposito_ref=catalogos.deposito_ref,
                circuito_contable_ref=catalogos.circuito_contable_ref,
                modo_emision=emision_config.modo_emision,
                numero_documento=numero_doc_opt,
            )

            comprobante_raw = cliente_activo.emitir_comprobante(
                payload_comp,
                modo=emision_config.modo_emision,
            )
            candidato = _normalizar_y_validar_comprobante_emitido(
                comprobante_raw=comprobante_raw,
                trabajo=trabajo,
                cliente_norm=cliente_norm,
                catalogos=catalogos,
                emision_config=emision_config,
                cliente_activo=cliente_activo,
            )
        except (XubioError, XubioNormalizacionError, ValidationError, ValueError) as exc:
            detalle = sanitizar_detalle_error_emision(exc, secretos=secretos)
            _persistir_error_items(lote_id, {trabajo.item_id: detalle})
            errores += 1
            resultados.append(
                ResultadoItemEmisionApi(
                    item_id=trabajo.item_id,
                    solicitud_id=trabajo.solicitud_id,
                    numero_control=trabajo.numero_control,
                    estado=EstadoItemLoteXubio.ERROR_EMISION,
                    detalle_error=detalle,
                )
            )
            continue

        # Emisión exitosa en Xubio: intentar descarga de PDF privado fuera de SQL.
        # Si falla sólo el PDF, se persiste igualmente con PENDIENTE_REINTENTO sin reemitir.
        archivo_validado = None
        aviso_pdf = ""
        if puede_incorporar_pdf:
            try:
                pdf_desc = cliente_activo.descargar_pdf_comprobante(candidato.transaccion_id)
                archivo_subido = SimpleUploadedFile(
                    _nombre_archivo_pdf_xubio(
                        candidato.letra, candidato.punto_venta, candidato.numero
                    ),
                    pdf_desc.contenido,
                    content_type="application/pdf",
                )
                archivo_validado = pdf_comprobante(archivo_subido)
                estado_pdf = VinculoComprobanteXubio.EstadoPdf.DESCARGADO
            except (XubioError, ArchivoInvalido):
                archivo_validado = None
                estado_pdf = VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO
                aviso_pdf = (
                    "La factura se emitió y vinculó sin PDF porque falló la descarga desde "
                    "Xubio. Podés reintentar el PDF sin volver a emitir."
                )
        else:
            estado_pdf = VinculoComprobanteXubio.EstadoPdf.OMITIDO

        try:
            comprobante, _vinculo, documento = _persistir_comprobante_emitido(
                actor=actor,
                lote_id=lote_id,
                trabajo=trabajo,
                candidato=candidato,
                emision_config=emision_config,
                archivo_validado=archivo_validado,
                estado_pdf=estado_pdf,
            )
        except (ConflictoConcurrenciaError, ValidationError, ArchivoInvalido) as exc:
            detalle_local = sanitizar_detalle_error_emision(
                ValueError(
                    f"Comprobante emitido en Xubio (ID {candidato.transaccion_id}), "
                    f"pero no se pudo vincular localmente: {exc}"
                ),
                secretos=secretos,
            )
            _persistir_error_items(lote_id, {trabajo.item_id: detalle_local})
            errores += 1
            resultados.append(
                ResultadoItemEmisionApi(
                    item_id=trabajo.item_id,
                    solicitud_id=trabajo.solicitud_id,
                    numero_control=trabajo.numero_control,
                    estado=EstadoItemLoteXubio.ERROR_EMISION,
                    transaccion_id=candidato.transaccion_id,
                    detalle_error=detalle_local,
                )
            )
            continue

        conciliados += 1
        if estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO:
            pdfs_descargados += 1
        elif estado_pdf == VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO:
            pdfs_pendientes += 1
        else:
            pdfs_omitidos += 1

        resultados.append(
            ResultadoItemEmisionApi(
                item_id=trabajo.item_id,
                solicitud_id=trabajo.solicitud_id,
                numero_control=trabajo.numero_control,
                estado=EstadoItemLoteXubio.CONCILIADO,
                comprobante_id=comprobante.pk,
                comprobante_identificacion=comprobante.identificacion,
                transaccion_id=candidato.transaccion_id,
                estado_pdf=estado_pdf,
                documento_id=documento.pk if documento is not None else None,
                aviso_pdf=aviso_pdf,
            )
        )

    lote_final = LoteExportacionXubio.objects.get(pk=lote_id)
    return ResultadoEmisionLoteApi(
        lote=lote_final,
        resultados=tuple(resultados),
        total_procesados=len(resultados),
        conciliados=conciliados,
        errores=errores,
        pdfs_descargados=pdfs_descargados,
        pdfs_pendientes_reintento=pdfs_pendientes,
        pdfs_omitidos=pdfs_omitidos,
    )


def emitir_lote_api(
    actor: Any,
    solicitud_ids: Iterable[object],
    parametros: Mapping[str, Any] | ParametrosLoteExcel | None = None,
    *,
    cliente: Any | None = None,
) -> ResultadoEmisionLoteApi:
    """Crea un lote API (<=15 solicitudes) en Fase 1 y emite/vincula por ítem en Fase 2."""
    exigir_permiso_lotes_xubio(actor)
    exigir_emision_api_habilitada()

    ids = _normalizar_solicitud_ids(solicitud_ids)
    if len(ids) > MAX_TANDA_EMISION_API:
        raise ValidationError(
            f"Podés emitir hasta {MAX_TANDA_EMISION_API} solicitudes por tanda vía API "
            f"(seleccionaste {len(ids)}). Reducí la selección o usá la exportación Excel."
        )

    params = validar_parametros_lote_excel(parametros)
    cliente_activo, emision_config = _resolver_cliente_emision_y_config(cliente)
    puede_incorporar_pdf = has_capability(actor, "documentos.incorporar")

    # Fase 1 (BD corta): locks determinísticos, elegibilidad y reserva del lote API.
    try:
        with transaction.atomic():
            visibles_ids = set(
                filtrar_solicitudes_visibles(actor)
                .filter(pk__in=ids)
                .values_list("pk", flat=True)
            )
            if len(visibles_ids) != len(ids):
                raise ValidationError(
                    "Una o más solicitudes seleccionadas no existen o no están visibles."
                )

            tramite_ids = list(
                SolicitudFacturacion.objects.filter(pk__in=ids)
                .order_by("tramite_base_id")
                .values_list("tramite_base_id", flat=True)
            )
            list(
                TramiteBase.objects.select_for_update()
                .filter(pk__in=tramite_ids)
                .order_by("pk")
            )
            solicitudes_bloqueadas = list(
                SolicitudFacturacion.objects.select_for_update()
                .select_related("tramite_base")
                .filter(pk__in=ids)
                .order_by("pk")
            )

            facturas_ids = set(
                ComprobanteExterno.objects.filter(
                    solicitud_id__in=ids,
                    tipo=ComprobanteExterno.Tipo.FACTURA,
                ).values_list("solicitud_id", flat=True)
            )
            pendientes_ids = set(
                ItemLoteExportacionXubio.objects.filter(
                    solicitud_id__in=ids,
                    estado__in=(
                        EstadoItemLoteXubio.PENDIENTE,
                        EstadoItemLoteXubio.ERROR_EMISION,
                    ),
                ).values_list("solicitud_id", flat=True)
            )
            cobros_ids = set(
                CobroExterno.objects.filter(
                    solicitud_id__in=ids,
                    verificacion__resultado="CONFIRMADO",
                    verificacion__rectificacion__isnull=True,
                ).values_list("solicitud_id", flat=True)
            )
            sol_por_pk: dict[int, SolicitudFacturacion] = {}
            for sol in solicitudes_bloqueadas:
                sol.tiene_factura_vigente = sol.pk in facturas_ids
                sol.en_lote_pendiente = sol.pk in pendientes_ids
                sol.tiene_cobro_confirmado = sol.pk in cobros_ids
                sol.pago_inicial_sin_confirmar = bool(
                    sol.presento_comprobante_pago and not sol.tiene_cobro_confirmado
                )
                sol.numero_visible = sol.pk
                sol_por_pk[sol.pk] = sol

            evaluacion = _evaluar_solicitudes_para_lote(
                solicitudes_bloqueadas,
                params,
                mapeo_productos=getattr(settings, "XUBIO_MAPEO_PRODUCTOS_JSON", {}),
                mapeo_centros_costo=getattr(settings, "XUBIO_MAPEO_CENTROS_COSTO_JSON", {}),
                mapeo_condicion_iva=getattr(settings, "XUBIO_MAPEO_CONDICION_IVA_JSON", {}),
            )

            if evaluacion.bloqueadas:
                if any(it.conflicto_elegibilidad for it in evaluacion.bloqueadas):
                    raise ConflictoConcurrenciaError(
                        "Una o más solicitudes ya fueron facturadas, cambiaron de estado o "
                        "ingresaron en otro lote pendiente. Recargá la cola antes de reintentar."
                    )
                motivos = [
                    f"Solicitud #{it.numero_visible}: {' '.join(it.bloqueos)}"
                    for it in evaluacion.bloqueadas
                ]
                raise ValidationError(motivos)

            snapshot = {
                **params.como_snapshot_json(),
                "modo_emision_api": emision_config.modo_emision,
                "punto_venta_id_api": emision_config.punto_venta_id,
                "deposito_id_api": emision_config.deposito_id,
                "circuito_contable_id_api": emision_config.circuito_contable_id,
            }
            lote = LoteExportacionXubio.objects.create(
                modo=ModoLoteXubio.API,
                estado=EstadoLoteXubio.PENDIENTE_CONCILIACION,
                etiqueta=params.etiqueta,
                parametros_json=snapshot,
                actor_id=actor.subject_id,
            )

            trabajos: list[_TrabajoEmisionItem] = []
            for item_prev in evaluacion.items:
                if (
                    item_prev.numero_control is None
                    or item_prev.condicion_iva_xubio is None
                    or item_prev.producto_xubio is None
                ):
                    raise ValidationError("Faltan datos requeridos para crear el ítem del lote.")
                item_bd = ItemLoteExportacionXubio.objects.create(
                    lote=lote,
                    solicitud_id=item_prev.solicitud_id,
                    numero_control=item_prev.numero_control,
                    marca_conciliacion=item_prev.marca_conciliacion,
                    nombre_cliente_canonico=item_prev.nombre_cliente_canonico,
                    cuit_receptor=item_prev.cuit_receptor,
                    condicion_iva_xubio=item_prev.condicion_iva_xubio,
                    email_cliente=item_prev.email_cliente,
                    producto_xubio=item_prev.producto_xubio,
                    centro_costo_xubio=item_prev.centro_costo_xubio,
                    importe_exportado=item_prev.importe_exportado,
                    detalle_exportado=item_prev.detalle_exportado,
                    estado=EstadoItemLoteXubio.PENDIENTE,
                )
                sol_obj = sol_por_pk[item_prev.solicitud_id]
                trabajos.append(
                    _TrabajoEmisionItem(
                        item_id=item_bd.pk,
                        solicitud_id=item_bd.solicitud_id,
                        clave_idempotencia=str(sol_obj.clave_idempotencia),
                        numero_control=item_bd.numero_control,
                        marca_conciliacion=item_bd.marca_conciliacion,
                        nombre_cliente_canonico=item_bd.nombre_cliente_canonico,
                        cuit_receptor=item_bd.cuit_receptor,
                        condicion_iva_xubio=item_bd.condicion_iva_xubio,
                        codigo_iva_api=item_prev.codigo_iva_api
                        or _CODIGO_API_POR_EXCEL.get(item_bd.condicion_iva_xubio.casefold(), ""),
                        email_cliente=item_bd.email_cliente,
                        producto_xubio=item_bd.producto_xubio,
                        centro_costo_xubio=item_bd.centro_costo_xubio,
                        importe_exportado=item_bd.importe_exportado,
                        detalle_exportado=item_bd.detalle_exportado,
                    )
                )
            lote_id = lote.pk
    except IntegrityError as exc:
        causa = exc.__cause__
        constraint = getattr(getattr(causa, "diag", None), "constraint_name", None)
        sqlstate = getattr(causa, "sqlstate", None)
        if constraint in _CONSTRAINTS_CONFLICTO_LOTE or (
            sqlstate == "23505"
            and any(nombre in str(exc) for nombre in _CONSTRAINTS_CONFLICTO_LOTE)
        ):
            raise ConflictoConcurrenciaError(
                "Una o más solicitudes ya fueron incluidas en otro lote pendiente. "
                "Recargá la cola antes de reintentar."
            ) from exc
        raise

    # Fase 2 (HTTP fuera de toda transacción SQL).
    return _ejecutar_fase_http_emision(
        actor=actor,
        lote_id=lote_id,
        trabajos=trabajos,
        params=params,
        cliente_activo=cliente_activo,
        emision_config=emision_config,
        puede_incorporar_pdf=puede_incorporar_pdf,
    )


def _parametros_desde_snapshot(lote: LoteExportacionXubio) -> ParametrosLoteExcel:
    snap = dict(lote.parametros_json or {})
    if "etiqueta" not in snap:
        snap["etiqueta"] = lote.etiqueta or ""
    if "fecha_comprobante" not in snap:
        snap["fecha_comprobante"] = timezone.localdate().isoformat()
    return validar_parametros_lote_excel(snap)


def reintentar_emision_lote_api(
    actor: Any,
    lote_id: int,
    *,
    item_id: int | None = None,
    cliente: Any | None = None,
) -> ResultadoEmisionLoteApi:
    """Reintenta ítems `ERROR_EMISION` de un lote API (<=15) con el mismo `externalId`."""
    exigir_permiso_lotes_xubio(actor)
    exigir_emision_api_habilitada()
    cliente_activo, emision_config = _resolver_cliente_emision_y_config(cliente)
    puede_incorporar_pdf = has_capability(actor, "documentos.incorporar")

    lote_previo = LoteExportacionXubio.objects.filter(pk=lote_id).first()
    if lote_previo is None:
        raise ObjetoNoVisibleError("El lote de Xubio no existe.")
    if lote_previo.modo != ModoLoteXubio.API:
        raise ConflictoConcurrenciaError(
            "Sólo se puede reintentar la emisión por API en lotes creados en modo API."
        )

    # Identificación preliminar de solicitudes para tomar locks en orden determinístico global.
    qs_prelim = lote_previo.items.all()
    if item_id is not None:
        qs_prelim = qs_prelim.filter(pk=item_id)
    else:
        qs_prelim = qs_prelim.filter(estado=EstadoItemLoteXubio.ERROR_EMISION)
    sol_ids_prelim = sorted(set(qs_prelim.values_list("solicitud_id", flat=True)))

    if item_id is not None and not sol_ids_prelim:
        raise ObjetoNoVisibleError("El ítem indicado no pertenece a este lote.")
    if item_id is None and not sol_ids_prelim:
        raise ConflictoConcurrenciaError(
            "Este lote no tiene ítems en estado «Error de emisión» para reintentar."
        )
    if len(sol_ids_prelim) > MAX_TANDA_EMISION_API:
        raise ValidationError(
            f"Sólo se pueden reintentar hasta {MAX_TANDA_EMISION_API} ítems por ejecución."
        )

    # Fase 1 (BD corta): locks TramiteBase -> SolicitudFacturacion -> Lote -> Items,
    # validación de elegibilidad y transición atómica ERROR_EMISION -> PENDIENTE.
    try:
        with transaction.atomic():
            tramite_ids = list(
                SolicitudFacturacion.objects.filter(pk__in=sol_ids_prelim)
                .order_by("tramite_base_id")
                .values_list("tramite_base_id", flat=True)
            )
            list(
                TramiteBase.objects.select_for_update()
                .filter(pk__in=tramite_ids)
                .order_by("pk")
            )
            solicitudes_lock = {
                s.pk: s
                for s in SolicitudFacturacion.objects.select_for_update()
                .select_related("tramite_base")
                .filter(pk__in=sol_ids_prelim)
                .order_by("pk")
            }
            lote = LoteExportacionXubio.objects.select_for_update().get(pk=lote_id)
            todos_items = list(lote.items.select_for_update().order_by("numero_control", "id"))

            if item_id is not None:
                objetivo = next((it for it in todos_items if it.pk == item_id), None)
                if objetivo is None:
                    raise ObjetoNoVisibleError("El ítem indicado no pertenece a este lote.")
                if objetivo.estado != EstadoItemLoteXubio.ERROR_EMISION:
                    raise ConflictoConcurrenciaError(
                        "Sólo se pueden reintentar ítems que continúen con error de emisión."
                    )
                objetivos = [objetivo]
            else:
                objetivos = [
                    it
                    for it in todos_items
                    if it.estado == EstadoItemLoteXubio.ERROR_EMISION
                    and it.solicitud_id in solicitudes_lock
                ]
                if not objetivos:
                    raise ConflictoConcurrenciaError(
                        "Este lote ya no tiene ítems con error de emisión para reintentar."
                    )

            if len(objetivos) > MAX_TANDA_EMISION_API:
                raise ValidationError(
                    f"Sólo se pueden reintentar hasta {MAX_TANDA_EMISION_API} ítems por ejecución."
                )

            objetivo_sol_ids = [it.solicitud_id for it in objetivos]
            visibles_ids = set(
                filtrar_solicitudes_visibles(actor)
                .filter(pk__in=objetivo_sol_ids)
                .values_list("pk", flat=True)
            )
            if len(visibles_ids) != len(set(objetivo_sol_ids)):
                raise ValidationError(
                    "Una o más solicitudes del lote ya no están visibles para tu cuenta."
                )

            facturas_vigentes = set(
                ComprobanteExterno.objects.filter(
                    solicitud_id__in=objetivo_sol_ids,
                    tipo=ComprobanteExterno.Tipo.FACTURA,
                ).values_list("solicitud_id", flat=True)
            )
            otros_pendientes = set(
                ItemLoteExportacionXubio.objects.filter(
                    solicitud_id__in=objetivo_sol_ids,
                    estado=EstadoItemLoteXubio.PENDIENTE,
                )
                .exclude(pk__in=[it.pk for it in objetivos])
                .values_list("solicitud_id", flat=True)
            )

            trabajos: list[_TrabajoEmisionItem] = []
            for it in objetivos:
                sol = solicitudes_lock[it.solicitud_id]
                if sol.estado != EstadoSolicitudFacturacion.PRESENTADA:
                    raise ConflictoConcurrenciaError(
                        f"La solicitud #{sol.pk} está en estado «{sol.get_estado_display()}» "
                        "y no puede reemitirse. Cancelá el ítem fallido si corresponde."
                    )
                if sol.pk in facturas_vigentes:
                    raise ConflictoConcurrenciaError(
                        f"La solicitud #{sol.pk} ya tiene una factura vigente registrada. "
                        "Cancelá el ítem fallido en lugar de reintentar."
                    )
                if sol.pk in otros_pendientes:
                    raise ConflictoConcurrenciaError(
                        f"La solicitud #{sol.pk} ya tiene otro ítem pendiente en curso."
                    )

            for it in objetivos:
                it.estado = EstadoItemLoteXubio.PENDIENTE
                it.detalle_error = ""
                it.save(update_fields=["estado", "detalle_error"])
                sol = solicitudes_lock[it.solicitud_id]
                trabajos.append(
                    _TrabajoEmisionItem(
                        item_id=it.pk,
                        solicitud_id=it.solicitud_id,
                        clave_idempotencia=str(sol.clave_idempotencia),
                        numero_control=it.numero_control,
                        marca_conciliacion=it.marca_conciliacion,
                        nombre_cliente_canonico=it.nombre_cliente_canonico,
                        cuit_receptor=it.cuit_receptor,
                        condicion_iva_xubio=it.condicion_iva_xubio,
                        codigo_iva_api=_CODIGO_API_POR_EXCEL.get(
                            it.condicion_iva_xubio.casefold(), ""
                        ),
                        email_cliente=it.email_cliente,
                        producto_xubio=it.producto_xubio,
                        centro_costo_xubio=it.centro_costo_xubio,
                        importe_exportado=it.importe_exportado,
                        detalle_exportado=it.detalle_exportado,
                    )
                )

            nuevo_estado = recalcular_estado_lote(todos_items)
            if lote.estado != nuevo_estado:
                lote.estado = nuevo_estado
                lote.save(update_fields=["estado"])
            params = _parametros_desde_snapshot(lote)
    except IntegrityError as exc:
        causa = exc.__cause__
        constraint = getattr(getattr(causa, "diag", None), "constraint_name", None)
        sqlstate = getattr(causa, "sqlstate", None)
        if constraint in _CONSTRAINTS_CONFLICTO_LOTE or (
            sqlstate == "23505"
            and any(nombre in str(exc) for nombre in _CONSTRAINTS_CONFLICTO_LOTE)
        ):
            raise ConflictoConcurrenciaError(
                "El ítem ya está siendo reintentado o pertenece a otro lote pendiente."
            ) from exc
        raise

    # Fase 2 (HTTP fuera de toda transacción SQL).
    return _ejecutar_fase_http_emision(
        actor=actor,
        lote_id=lote_id,
        trabajos=trabajos,
        params=params,
        cliente_activo=cliente_activo,
        emision_config=emision_config,
        puede_incorporar_pdf=puede_incorporar_pdf,
    )
