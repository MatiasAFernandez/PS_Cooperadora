"""Servicio de dominio del Centro de Lotes Xubio y exportación Excel anti-duplicado (#255)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import BooleanField, Case, Exists, OuterRef, Q, Value, When
from django.utils import timezone

from comunes.models import TramiteBase
from identidad.services import Actor

from .choices import CondicionIVA
from .comprobantes import puede_registrar_comprobante
from .consentimiento import consentimiento_explicito
from .models import (
    CobroExterno,
    ComprobanteExterno,
    EstadoItemLoteXubio,
    EstadoLoteXubio,
    EstadoSolicitudFacturacion,
    EventoPublicoFacturacion,
    ItemLoteExportacionXubio,
    LoteExportacionXubio,
    ModoLoteXubio,
    SolicitudFacturacion,
)
from .permissions import ObjetoNoVisibleError, filtrar_solicitudes_visibles
from .seguimiento import motivo_valido
from .validation import validar_cuit
from .workflow import ConflictoConcurrenciaError
from .xubio_mapeos import (
    MODO_IVA_EXENTO_SIN_IVA,
    MODOS_IVA_VALIDOS,
    calcular_importes_excel_xubio,
    calcular_importes_iva,
    desambiguar_nombre_homonimo,
    formatear_cuit_sufijo,
    mapear_condicion_iva,
    resolver_centro_costo_xubio,
    resolver_producto_xubio,
    resumen_configuracion_xubio,
)

CLASIFICACION_LISTA = "LISTA"
CLASIFICACION_ADVERTENCIA = "ADVERTENCIA"
CLASIFICACION_BLOQUEADA = "BLOQUEADA"

CAMPOS_FISCALES_LOTE: frozenset[str] = frozenset(
    {
        "letra",
        "punto_venta",
        "numero_inicial",
        "producto_default",
        "modo_iva",
        "alicuota_iva",
        "cuenta_contable_clientes",
        "incluir_centro_costo",
    }
)

_CONDICIONES_SOLO_FACTURA_A_RI = frozenset(
    {
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        CondicionIVA.IVA_RI_AGENTE_PERCEPCION,
        CondicionIVA.RESPONSABLE_MONOTRIBUTO,
        CondicionIVA.MONOTRIBUTO_SOCIAL,
    }
)
_CONDICIONES_SOLO_FACTURA_B_RI = frozenset(
    {
        CondicionIVA.CONSUMIDOR_FINAL,
        CondicionIVA.IVA_SUJETO_EXENTO,
        CondicionIVA.IVA_LIBERADO_19640,
        CondicionIVA.IVA_NO_ALCANZADO,
    }
)

__all__ = [
    "CAMPOS_FISCALES_LOTE",
    "CLASIFICACION_ADVERTENCIA",
    "CLASIFICACION_BLOQUEADA",
    "CLASIFICACION_LISTA",
    "ItemPrevisualizacionLote",
    "ParametrosLoteExcel",
    "ResultadoPrevisualizacionLote",
    "cancelar_lote_xubio",
    "crear_lote_excel",
    "exigir_permiso_lotes_xubio",
    "parametros_default_lote_excel",
    "previsualizar_lote_excel",
    "recalcular_estado_lote",
    "resumen_configuracion_xubio",
    "solicitudes_aptas_exportacion",
    "validar_parametros_lote_excel",
]

_CONSTRAINTS_CONFLICTO_LOTE = frozenset(
    {
        "uq_xubio_item_lote_solicitud_pendiente",
        "uq_xubio_item_lote_solicitud_unica",
        "uq_xubio_item_lote_control_unico",
    }
)
_CONDICION_IVA_ETIQUETAS: dict[str, str] = dict(CondicionIVA.choices)
_CERO = Decimal("0.00")


@dataclass(frozen=True)
class ParametrosLoteExcel:
    etiqueta: str
    fecha_comprobante: date
    fecha_vencimiento: date
    letra: str
    punto_venta: int
    numero_inicial: int | None
    producto_default: str
    modo_iva: str
    alicuota_iva: Decimal
    cuenta_contable_clientes: str
    incluir_centro_costo: bool = True

    @property
    def punto_venta_str(self) -> str:
        return f"{self.punto_venta:05d}"

    def como_snapshot_json(self) -> dict[str, Any]:
        return {
            "etiqueta": self.etiqueta,
            "fecha_comprobante": self.fecha_comprobante.isoformat(),
            "fecha_vencimiento": self.fecha_vencimiento.isoformat(),
            "letra": self.letra,
            "punto_venta": self.punto_venta,
            "punto_venta_str": self.punto_venta_str,
            "numero_inicial": self.numero_inicial,
            "producto_default": self.producto_default,
            "modo_iva": self.modo_iva,
            "alicuota_iva": format(self.alicuota_iva, "f"),
            "cuenta_contable_clientes": self.cuenta_contable_clientes,
            "incluir_centro_costo": self.incluir_centro_costo,
        }


@dataclass(frozen=True)
class ItemPrevisualizacionLote:
    solicitud_id: int
    numero_visible: int
    numero_control: int | None
    marca_conciliacion: str
    nombre_receptor_original: str
    nombre_cliente_canonico: str
    cuit_receptor: str
    condicion_iva_local: str
    condicion_iva_local_texto: str
    condicion_iva_xubio: str | None
    codigo_iva_api: str | None
    email_cliente: str
    producto_local: str
    producto_xubio: str | None
    centro_costo_local: str
    centro_costo_xubio: str
    detalle_exportado: str
    importe_exportado: Decimal
    precio: Decimal | None
    importe_neto: Decimal | None
    iva: Decimal | None
    total_comprobante: Decimal | None
    pago_inicial_sin_confirmar: bool
    tiene_cobro_confirmado: bool
    clasificacion: str
    advertencias: tuple[str, ...]
    bloqueos: tuple[str, ...]
    conflicto_elegibilidad: bool = False
    neto_estimado: Decimal | None = None
    iva_estimado: Decimal | None = None


@dataclass(frozen=True)
class ResultadoPrevisualizacionLote:
    parametros: ParametrosLoteExcel
    items: tuple[ItemPrevisualizacionLote, ...]
    listas: tuple[ItemPrevisualizacionLote, ...]
    con_advertencias: tuple[ItemPrevisualizacionLote, ...]
    bloqueadas: tuple[ItemPrevisualizacionLote, ...]
    total_seleccionadas: int
    cantidad_exportables: int
    clientes_unicos: int
    total_ars: Decimal
    total_neto_ars: Decimal
    total_iva_ars: Decimal
    total_comprobantes_ars: Decimal
    advertencias_globales: tuple[str, ...]
    puede_confirmar: bool
    iva_discriminado_xls: bool = False
    iva_incluido_xls: bool = False
    resumen_iva_xls: str = ""


def exigir_permiso_lotes_xubio(actor: object) -> None:
    if not isinstance(actor, Actor) or not puede_registrar_comprobante(actor):
        raise PermissionDenied("No tenés permiso para gestionar lotes de Xubio.")


def parametros_default_lote_excel() -> dict[str, Any]:
    hoy = timezone.localdate()
    return {
        "etiqueta": "",
        "fecha_comprobante": hoy.isoformat(),
        "fecha_vencimiento": hoy.isoformat(),
        "letra": getattr(settings, "XUBIO_EXPORT_LETRA_DEFAULT", "C"),
        "punto_venta": getattr(settings, "XUBIO_EXPORT_PUNTO_VENTA_DEFAULT", "00001"),
        "numero_inicial": "",
        "producto_default": getattr(settings, "XUBIO_EXPORT_PRODUCTO_DEFAULT", ""),
        "modo_iva": getattr(settings, "XUBIO_EXPORT_MODO_IVA_DEFAULT", MODO_IVA_EXENTO_SIN_IVA),
        "alicuota_iva": getattr(settings, "XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT", "21"),
        "cuenta_contable_clientes": getattr(
            settings, "XUBIO_EXPORT_CUENTA_CONTABLE_CLIENTES", "Deudores por Venta"
        ),
        "incluir_centro_costo": True,
    }


def _parsear_fecha_opcional(valor: object, *, campo: str) -> date | None:
    if valor is None:
        return None
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    if isinstance(valor, str):
        texto = valor.strip()
        if not texto:
            return None
        try:
            return date.fromisoformat(texto)
        except ValueError as exc:
            raise ValidationError({campo: "Ingresá una fecha válida (AAAA-MM-DD)."}) from exc
    raise ValidationError({campo: "Ingresá una fecha válida (AAAA-MM-DD)."})


def validar_parametros_lote_excel(
    raw: Mapping[str, Any] | ParametrosLoteExcel | None,
) -> ParametrosLoteExcel:
    if isinstance(raw, ParametrosLoteExcel):
        return raw

    datos = dict(raw or {})
    defaults = parametros_default_lote_excel()
    errores: dict[str, list[str]] = {}

    def _agregar_error(campo: str, mensaje: str) -> None:
        errores.setdefault(campo, []).append(mensaje)

    etiqueta_raw = datos.get("etiqueta", defaults["etiqueta"])
    if etiqueta_raw is None:
        etiqueta = ""
    elif not isinstance(etiqueta_raw, str):
        etiqueta = ""
        _agregar_error("etiqueta", "La etiqueta del lote debe ser texto.")
    else:
        etiqueta = " ".join(etiqueta_raw.split())
        if "\x00" in etiqueta_raw or len(etiqueta) > 120:
            _agregar_error("etiqueta", "La etiqueta puede tener hasta 120 caracteres.")

    hoy = timezone.localdate()
    fecha_comp: date | None = None
    if "fecha_comprobante" not in datos:
        fecha_comp = hoy
    else:
        try:
            fecha_comp = _parsear_fecha_opcional(
                datos.get("fecha_comprobante"), campo="fecha_comprobante"
            )
            if fecha_comp is None:
                _agregar_error("fecha_comprobante", "Indicá la fecha de comprobante.")
        except ValidationError as exc:
            _agregar_error("fecha_comprobante", " ".join(exc.messages))

    fecha_vto: date | None = None
    if "fecha_vencimiento" not in datos or str(datos.get("fecha_vencimiento") or "").strip() == "":
        fecha_vto = fecha_comp or hoy
    else:
        try:
            fecha_vto = _parsear_fecha_opcional(
                datos.get("fecha_vencimiento"), campo="fecha_vencimiento"
            )
        except ValidationError as exc:
            _agregar_error("fecha_vencimiento", " ".join(exc.messages))

    if fecha_comp is not None and fecha_vto is not None and fecha_vto < fecha_comp:
        _agregar_error(
            "fecha_vencimiento",
            "La fecha de vencimiento no puede ser anterior a la fecha del comprobante.",
        )

    letra_raw = datos.get("letra", defaults["letra"])
    letra = str(letra_raw or "").strip().upper()
    if len(letra) != 1 or not ("A" <= letra <= "Z"):
        _agregar_error("letra", "Indicá una única letra válida (A–Z).")

    pv_raw = datos.get("punto_venta", defaults["punto_venta"])
    pv_texto = str(pv_raw if pv_raw is not None else "").strip()
    punto_venta = 1
    if not pv_texto.isascii() or not pv_texto.isdigit() or not (1 <= int(pv_texto) <= 99999):
        _agregar_error("punto_venta", "El punto de venta debe ser un número entre 1 y 99999.")
    else:
        punto_venta = int(pv_texto)

    num_inicial_raw = datos.get("numero_inicial", "")
    numero_inicial: int | None = None
    if num_inicial_raw is not None and str(num_inicial_raw).strip() != "":
        num_texto = str(num_inicial_raw).strip()
        if (
            not num_texto.isascii()
            or not num_texto.isdigit()
            or not (1 <= int(num_texto) <= 99999999)
        ):
            _agregar_error(
                "numero_inicial",
                "El número inicial debe ser un entero entre 1 y 99999999 (o quedar vacío).",
            )
        else:
            numero_inicial = int(num_texto)

    if "producto_default" in datos:
        prod_raw = datos.get("producto_default")
    else:
        prod_raw = defaults["producto_default"]
    producto_default = ""
    if prod_raw is not None:
        if not isinstance(prod_raw, str):
            _agregar_error("producto_default", "El producto por defecto debe ser texto.")
        else:
            producto_default = prod_raw.strip()
            if "\x00" in prod_raw or len(producto_default) > 120:
                _agregar_error(
                    "producto_default",
                    "El producto por defecto puede tener hasta 120 caracteres.",
                )

    modo_iva = str(datos.get("modo_iva", defaults["modo_iva"]) or "").strip()
    if modo_iva not in MODOS_IVA_VALIDOS:
        _agregar_error("modo_iva", "Seleccioná un modo de cálculo de IVA válido.")

    alicuota_raw = datos.get("alicuota_iva", defaults["alicuota_iva"])
    alicuota_iva = Decimal("21")
    if isinstance(alicuota_raw, bool | float):
        _agregar_error("alicuota_iva", "Usá una alícuota decimal exacta, sin flotantes.")
    else:
        alicuota_texto = str(alicuota_raw if alicuota_raw is not None else "").strip()
        if not alicuota_texto:
            alicuota_texto = str(defaults["alicuota_iva"])
        try:
            alicuota_iva = Decimal(alicuota_texto.replace(",", "."))
            if (
                not alicuota_iva.is_finite()
                or alicuota_iva < Decimal("0")
                or alicuota_iva > Decimal("100")
            ):
                _agregar_error("alicuota_iva", "La alícuota de IVA debe estar entre 0 y 100.")
        except InvalidOperation:
            _agregar_error("alicuota_iva", "Ingresá una alícuota de IVA numérica válida.")

    cuenta_raw = datos.get("cuenta_contable_clientes", defaults["cuenta_contable_clientes"])
    cuenta_contable = ""
    if not isinstance(cuenta_raw, str) or not cuenta_raw.strip():
        _agregar_error("cuenta_contable_clientes", "Indicá la cuenta contable de clientes.")
    else:
        cuenta_contable = cuenta_raw.strip()
        if "\x00" in cuenta_raw or len(cuenta_contable) > 120:
            _agregar_error(
                "cuenta_contable_clientes",
                "La cuenta contable puede tener hasta 120 caracteres.",
            )

    if "incluir_centro_costo" in datos:
        incluir_cc = consentimiento_explicito(datos.get("incluir_centro_costo"))
    else:
        incluir_cc = True

    if errores or fecha_comp is None or fecha_vto is None:
        raise ValidationError(errores or "Revisá las fechas del lote.")

    return ParametrosLoteExcel(
        etiqueta=etiqueta,
        fecha_comprobante=fecha_comp,
        fecha_vencimiento=fecha_vto,
        letra=letra,
        punto_venta=punto_venta,
        numero_inicial=numero_inicial,
        producto_default=producto_default,
        modo_iva=modo_iva,
        alicuota_iva=alicuota_iva,
        cuenta_contable_clientes=cuenta_contable,
        incluir_centro_costo=incluir_cc,
    )


def _normalizar_solicitud_ids(solicitud_ids: Iterable[object]) -> list[int]:
    if isinstance(solicitud_ids, str | bytes):
        solicitud_ids = [solicitud_ids]
    ids_limpios: list[int] = []
    vistos: set[int] = set()
    for valor in solicitud_ids or ():
        if isinstance(valor, bool):
            raise ValidationError("Identificador de solicitud inválido.")
        if isinstance(valor, int):
            entero = valor
        elif isinstance(valor, str) and valor.strip().isascii() and valor.strip().isdigit():
            entero = int(valor.strip())
        else:
            raise ValidationError("Identificador de solicitud inválido.")
        if entero < 1:
            raise ValidationError("Identificador de solicitud inválido.")
        if entero not in vistos:
            vistos.add(entero)
            ids_limpios.append(entero)
    if not ids_limpios:
        raise ValidationError("Seleccioná al menos una solicitud para preparar el lote.")
    return sorted(ids_limpios)


def _anotar_estado_cola(qs):
    facturas_vigentes = ComprobanteExterno.objects.filter(
        solicitud_id=OuterRef("pk"),
        tipo=ComprobanteExterno.Tipo.FACTURA,
    )
    items_pendientes = ItemLoteExportacionXubio.objects.filter(
        solicitud_id=OuterRef("pk"),
        estado__in=(EstadoItemLoteXubio.PENDIENTE, EstadoItemLoteXubio.ERROR_EMISION),
    )
    cobros_confirmados = CobroExterno.objects.filter(
        solicitud_id=OuterRef("pk"),
        verificacion__resultado="CONFIRMADO",
        verificacion__rectificacion__isnull=True,
    )
    return qs.annotate(
        tiene_factura_vigente=Exists(facturas_vigentes),
        en_lote_pendiente=Exists(items_pendientes),
        tiene_cobro_confirmado=Exists(cobros_confirmados),
    ).annotate(
        pago_inicial_sin_confirmar=Case(
            When(
                presento_comprobante_pago=True,
                tiene_cobro_confirmado=False,
                then=Value(True),
            ),
            default=Value(False),
            output_field=BooleanField(),
        )
    )


def solicitudes_aptas_exportacion(
    actor: Actor,
    filtros: Mapping[str, Any] | None = None,
):
    """Devuelve solicitudes `PRESENTADA` sin factura vigente ni ítem `PENDIENTE` en lotes."""
    exigir_permiso_lotes_xubio(actor)
    consulta = _anotar_estado_cola(filtrar_solicitudes_visibles(actor)).filter(
        estado=EstadoSolicitudFacturacion.PRESENTADA,
        tiene_factura_vigente=False,
        en_lote_pendiente=False,
    )
    if not filtros:
        return consulta.order_by("-fecha_presentacion", "-pk")

    fecha_desde = _parsear_fecha_opcional(filtros.get("fecha_desde"), campo="fecha_desde")
    fecha_hasta = _parsear_fecha_opcional(filtros.get("fecha_hasta"), campo="fecha_hasta")
    if fecha_desde and fecha_hasta and fecha_desde > fecha_hasta:
        raise ValidationError(
            {"fecha_hasta": "La fecha hasta no puede ser anterior a la fecha desde."}
        )
    if fecha_desde:
        consulta = consulta.filter(fecha_presentacion__date__gte=fecha_desde)
    if fecha_hasta:
        consulta = consulta.filter(fecha_presentacion__date__lte=fecha_hasta)

    centro_costo = str(filtros.get("centro_costo") or "").strip()
    if centro_costo:
        consulta = consulta.filter(tramite_base__centro_costo_codigo=centro_costo)

    producto = str(filtros.get("producto_servicio") or "").strip()
    if producto:
        consulta = consulta.filter(producto_servicio=producto)

    modalidad = str(filtros.get("modalidad_cobro") or "").strip()
    if modalidad:
        consulta = consulta.filter(modalidad_cobro=modalidad)

    condicion_iva = str(filtros.get("condicion_iva") or "").strip()
    if condicion_iva:
        consulta = consulta.filter(condicion_iva=condicion_iva)

    origen = str(filtros.get("origen") or "").strip().lower()
    if origen == "habitual":
        consulta = consulta.filter(evento_publico__isnull=True)
    elif origen == "evento":
        consulta = consulta.filter(evento_publico__isnull=False)
    elif origen:
        raise ValidationError({"origen": "Seleccioná un origen válido."})

    evento_raw = filtros.get("evento")
    if isinstance(evento_raw, EventoPublicoFacturacion):
        consulta = consulta.filter(evento_publico=evento_raw)
    elif evento_raw not in (None, ""):
        if isinstance(evento_raw, bool):
            raise ValidationError({"evento": "Seleccioná un evento válido."})
        if isinstance(evento_raw, int):
            evento_id = evento_raw
        else:
            texto_ev = str(evento_raw).strip()
            if not texto_ev.isascii() or not texto_ev.isdigit():
                raise ValidationError({"evento": "Seleccioná un evento válido."})
            evento_id = int(texto_ev)
        if evento_id < 1:
            raise ValidationError({"evento": "Seleccioná un evento válido."})
        consulta = consulta.filter(evento_publico_id=evento_id)

    if consentimiento_explicito(filtros.get("solo_cobro_confirmado")):
        consulta = consulta.filter(tiene_cobro_confirmado=True)

    texto = str(filtros.get("q") or "").strip()
    if texto:
        criterio = (
            Q(nombre_solicitante__icontains=texto)
            | Q(nombre_receptor__icontains=texto)
            | Q(cuit_receptor__icontains=texto)
            | Q(detalle_factura__icontains=texto)
        )
        digitos = texto[1:] if texto.startswith("#") else texto
        if digitos and digitos.isascii() and digitos.isdigit() and len(digitos) <= 18:
            numero = Q(pk=int(digitos))
            criterio = numero if texto.startswith("#") else (numero | Q(cuit_receptor=digitos))
        consulta = consulta.filter(criterio)

    return consulta.order_by("-fecha_presentacion", "-pk")


def _limpiar_nombre_cliente(nombre: str) -> str:
    return " ".join((nombre or "").split())


_formatear_cuit_sufijo = formatear_cuit_sufijo
_desambiguar_nombre_homonimo = desambiguar_nombre_homonimo


def _evaluar_solicitudes_para_lote(
    solicitudes: list[SolicitudFacturacion],
    parametros: ParametrosLoteExcel,
    *,
    mapeo_productos: object,
    mapeo_centros_costo: object,
    mapeo_condicion_iva: object,
) -> ResultadoPrevisualizacionLote:
    # Canonización determinística por cuit_receptor (orden ascendente por pk)
    nombres_por_cuit: dict[str, list[str]] = {}
    nombre_canonico_por_cuit: dict[str, str] = {}
    iva_xubio_por_cuit: dict[str, set[str]] = {}
    emails_por_cuit: dict[str, set[str]] = {}

    solicitudes_ordenadas = sorted(solicitudes, key=lambda s: s.pk)
    for sol in solicitudes_ordenadas:
        cuit = (sol.cuit_receptor or "").strip()
        nombre_limpio = _limpiar_nombre_cliente(sol.nombre_receptor)
        if cuit and nombre_limpio:
            lista = nombres_por_cuit.setdefault(cuit, [])
            if nombre_limpio not in lista:
                lista.append(nombre_limpio)
            nombre_canonico_por_cuit.setdefault(cuit, nombre_limpio)
        res_iva = mapear_condicion_iva(sol.condicion_iva, overrides=mapeo_condicion_iva)
        if cuit and res_iva.excel:
            iva_xubio_por_cuit.setdefault(cuit, set()).add(res_iva.excel)
        if cuit and (sol.email_envio_factura or "").strip():
            emails_por_cuit.setdefault(cuit, set()).add(sol.email_envio_factura.strip().lower())

    cuits_con_nombres_distintos = {
        cuit: nombres for cuit, nombres in nombres_por_cuit.items() if len(nombres) > 1
    }
    cuits_con_iva_distinto = {
        cuit: conds for cuit, conds in iva_xubio_por_cuit.items() if len(conds) > 1
    }
    cuits_con_email_distinto = {
        cuit: emails for cuit, emails in emails_por_cuit.items() if len(emails) > 1
    }

    # Resolución determinística de homónimos entre CUITs distintos (Nombre* es único en Xubio)
    cuits_por_nombre_norm: dict[str, list[str]] = {}
    for cuit, nombre in nombre_canonico_por_cuit.items():
        cuits_por_nombre_norm.setdefault(nombre.casefold(), []).append(cuit)

    cuits_homonimos: dict[str, str] = {}
    grupos_homonimos: list[tuple[str, list[str]]] = []
    for _, cuits_colision in sorted(cuits_por_nombre_norm.items()):
        if len(cuits_colision) < 2:
            continue
        cuits_ordenados = sorted(cuits_colision)
        nombre_ref = nombre_canonico_por_cuit[cuits_ordenados[0]]
        grupos_homonimos.append((nombre_ref, cuits_ordenados))
        for cuit in cuits_ordenados:
            cuits_homonimos[cuit] = nombre_canonico_por_cuit[cuit]
            nombre_canonico_por_cuit[cuit] = _desambiguar_nombre_homonimo(
                nombre_canonico_por_cuit[cuit], cuit
            )

    advertencias_globales: list[str] = []
    if parametros.letra == "C" and parametros.modo_iva != MODO_IVA_EXENTO_SIN_IVA:
        advertencias_globales.append(
            "Factura C no discrimina IVA; aunque seleccionaste un modo gravado, "
            "facturas_xubio.xls se exportará con el importe total y columna IVA $ 0,00."
        )
    for cuit, nombres in sorted(cuits_con_nombres_distintos.items()):
        canonico = nombre_canonico_por_cuit[cuit]
        advertencias_globales.append(
            f"El CUIT {_formatear_cuit_sufijo(cuit)} aparece con distintos nombres "
            f"({', '.join(nombres)}); se unificará como «{canonico}» en Clientes y Ventas."
        )
    for nombre_ref, cuits_ordenados in grupos_homonimos:
        cuits_fmt = ", ".join(_formatear_cuit_sufijo(c) for c in cuits_ordenados)
        advertencias_globales.append(
            f"Homónimos detectados entre CUITs distintos ({cuits_fmt}) con el nombre "
            f"«{nombre_ref}». Como Xubio exige un Nombre* único globalmente, se desambiguarán "
            "con su CUIT en clientes_xubio.xlsx y facturas_xubio.xls."
        )

    iva_discriminado_xls = (
        parametros.letra == "A" and parametros.modo_iva != MODO_IVA_EXENTO_SIN_IVA
    )
    iva_incluido_xls = (
        parametros.letra == "B" and parametros.modo_iva != MODO_IVA_EXENTO_SIN_IVA
    )
    if iva_discriminado_xls:
        resumen_iva_xls = (
            f"Factura A: IVA discriminado ({parametros.alicuota_iva} %) en la columna IVA de "
            "facturas_xubio.xls (IMPORTE neto + IVA = Total)."
        )
    elif iva_incluido_xls:
        resumen_iva_xls = (
            "Factura B: PRECIO e IMPORTE se exportan como precio final con IVA incluido "
            "(columna IVA = $ 0,00). Xubio desglosa el IVA internamente según la alícuota "
            "configurada en el producto."
        )
    elif parametros.letra == "B":
        resumen_iva_xls = (
            "Factura B (Exento / Sin IVA): se exporta el importe total en PRECIO/IMPORTE "
            "con columna IVA = $ 0,00."
        )
    else:
        resumen_iva_xls = (
            f"Factura {parametros.letra}: no discrimina IVA en facturas_xubio.xls "
            "(PRECIO = IMPORTE = total, columna IVA = $ 0,00)."
        )

    items_evaluados: list[ItemPrevisualizacionLote] = []
    listas: list[ItemPrevisualizacionLote] = []
    con_advertencias: list[ItemPrevisualizacionLote] = []
    bloqueadas: list[ItemPrevisualizacionLote] = []

    control_actual = 0
    for sol in solicitudes_ordenadas:
        bloqueos: list[str] = []
        advertencias: list[str] = []
        conflicto_elegibilidad = False

        if sol.estado != EstadoSolicitudFacturacion.PRESENTADA:
            bloqueos.append(
                f"La solicitud está en estado «{sol.get_estado_display()}» y no puede exportarse."
            )
            conflicto_elegibilidad = True
        if getattr(sol, "tiene_factura_vigente", False):
            bloqueos.append("La solicitud ya tiene una factura vigente registrada.")
            conflicto_elegibilidad = True
        if getattr(sol, "en_lote_pendiente", False):
            bloqueos.append("La solicitud ya forma parte de un lote pendiente de conciliación.")
            conflicto_elegibilidad = True

        cuit = (sol.cuit_receptor or "").strip()
        try:
            validar_cuit(cuit)
        except ValidationError:
            bloqueos.append("El CUIT del receptor no es válido (debe tener 11 dígitos válidos).")

        nombre_original = _limpiar_nombre_cliente(sol.nombre_receptor)
        nombre_canonico = nombre_canonico_por_cuit.get(cuit, nombre_original)
        if not nombre_canonico:
            bloqueos.append("Falta el nombre o razón social del receptor.")

        email = (sol.email_envio_factura or "").strip()
        if not email:
            bloqueos.append("Falta el correo electrónico de envío de la factura.")

        detalle = (sol.detalle_factura or "").strip()
        if not detalle:
            bloqueos.append("Falta el detalle de la factura.")

        importe = sol.importe_factura
        if importe is None or importe < Decimal("0.01"):
            bloqueos.append("El importe solicitado debe ser mayor o igual a $ 0,01.")
            importe_seguro = _CERO
        else:
            importe_seguro = importe.quantize(Decimal("0.01"))

        res_iva = mapear_condicion_iva(sol.condicion_iva, overrides=mapeo_condicion_iva)
        if res_iva.bloqueado and res_iva.motivo_bloqueo:
            bloqueos.append(res_iva.motivo_bloqueo)
        elif res_iva.advertencia:
            advertencias.append(res_iva.advertencia)

        # Guardrails fiscales por combinación letra + condición IVA del receptor
        if sol.condicion_iva == CondicionIVA.CLIENTE_EXTERIOR and parametros.letra in {
            "A",
            "B",
            "C",
        }:
            advertencias.append(
                "Cliente del Exterior suele requerir Factura E y punto de venta de exportación."
            )
        elif parametros.letra == "B" and sol.condicion_iva in _CONDICIONES_SOLO_FACTURA_A_RI:
            advertencias.append(
                "Para emisores Responsables Inscriptos este receptor suele corresponder a "
                "Factura A; verificá si conviene separar el lote por letra."
            )
        elif parametros.letra == "A" and sol.condicion_iva in _CONDICIONES_SOLO_FACTURA_B_RI:
            advertencias.append(
                "Para emisores Responsables Inscriptos este receptor suele corresponder a "
                "Factura B; verificá si conviene separar el lote por letra."
            )

        res_prod = resolver_producto_xubio(
            sol.producto_servicio,
            mapeo_productos=mapeo_productos,
            producto_formulario=parametros.producto_default,
        )
        if res_prod.bloqueado and res_prod.motivo_bloqueo:
            bloqueos.append(res_prod.motivo_bloqueo)

        centro_costo_local = sol.centro_costo or ""
        centro_costo_xubio = resolver_centro_costo_xubio(
            centro_costo_local,
            mapeo_centros_costo=mapeo_centros_costo,
            incluir=parametros.incluir_centro_costo,
        )

        if cuit in cuits_con_nombres_distintos:
            advertencias.append(
                "Mismo CUIT con nombres distintos en este lote; "
                f"se unifica como «{nombre_canonico}»."
            )
        if cuit in cuits_homonimos:
            advertencias.append(
                "Homónimo con otro CUIT en este lote; se desambigua como "
                f"«{nombre_canonico}» en Clientes y Ventas."
            )
        if cuit in cuits_con_iva_distinto:
            advertencias.append(
                "Hay más de una condición IVA para este CUIT en el lote; clientes_xubio.xlsx "
                "tomará la primera condición al deduplicar por CUIT."
            )
        if cuit in cuits_con_email_distinto:
            advertencias.append(
                "Hay más de un correo para este CUIT en el lote; clientes_xubio.xlsx tomará "
                "el primero al deduplicar por CUIT."
            )

        precio = importe_neto = iva_monto = total_comprobante = None
        neto_estimado = iva_estimado = None
        if not bloqueos:
            control_actual += 1
            numero_control: int | None = control_actual
            precio, importe_neto, iva_monto = calcular_importes_excel_xubio(
                importe_seguro,
                parametros.modo_iva,
                parametros.alicuota_iva,
                letra=parametros.letra,
            )
            total_comprobante = importe_neto + iva_monto
            if iva_incluido_xls:
                _, neto_estimado, iva_estimado = calcular_importes_iva(
                    importe_seguro,
                    parametros.modo_iva,
                    parametros.alicuota_iva,
                    letra="A",
                )
        else:
            numero_control = None

        if bloqueos:
            clasificacion = CLASIFICACION_BLOQUEADA
        elif advertencias:
            clasificacion = CLASIFICACION_ADVERTENCIA
        else:
            clasificacion = CLASIFICACION_LISTA

        numero_visible = getattr(sol, "numero_visible", sol.pk)
        item = ItemPrevisualizacionLote(
            solicitud_id=sol.pk,
            numero_visible=int(numero_visible),
            numero_control=numero_control,
            marca_conciliacion=f"COOP-SOL-{sol.pk}",
            nombre_receptor_original=nombre_original,
            nombre_cliente_canonico=nombre_canonico,
            cuit_receptor=cuit,
            condicion_iva_local=sol.condicion_iva,
            condicion_iva_local_texto=_CONDICION_IVA_ETIQUETAS.get(
                sol.condicion_iva, sol.condicion_iva
            ),
            condicion_iva_xubio=res_iva.excel,
            codigo_iva_api=res_iva.codigo_api,
            email_cliente=email,
            producto_local=sol.producto_servicio,
            producto_xubio=res_prod.producto_xubio,
            centro_costo_local=centro_costo_local,
            centro_costo_xubio=centro_costo_xubio,
            detalle_exportado=detalle,
            importe_exportado=importe_seguro,
            precio=precio,
            importe_neto=importe_neto,
            iva=iva_monto,
            total_comprobante=total_comprobante,
            pago_inicial_sin_confirmar=bool(getattr(sol, "pago_inicial_sin_confirmar", False)),
            tiene_cobro_confirmado=bool(getattr(sol, "tiene_cobro_confirmado", False)),
            clasificacion=clasificacion,
            advertencias=tuple(advertencias),
            bloqueos=tuple(bloqueos),
            conflicto_elegibilidad=conflicto_elegibilidad,
            neto_estimado=neto_estimado,
            iva_estimado=iva_estimado,
        )
        items_evaluados.append(item)
        if clasificacion == CLASIFICACION_BLOQUEADA:
            bloqueadas.append(item)
        elif clasificacion == CLASIFICACION_ADVERTENCIA:
            con_advertencias.append(item)
        else:
            listas.append(item)

    exportables = [*listas, *con_advertencias]
    if (
        parametros.numero_inicial is not None
        and exportables
        and parametros.numero_inicial + len(exportables) - 1 > 99999999
    ):
        raise ValidationError(
            {
                "numero_inicial": (
                    "La numeración correlativa para la cantidad de solicitudes supera 99999999."
                )
            }
        )

    clientes_unicos = len({it.cuit_receptor for it in exportables if it.cuit_receptor})
    total_ars = sum((it.importe_exportado for it in exportables), _CERO)
    total_neto_ars = sum((it.importe_neto or _CERO for it in exportables), _CERO)
    total_iva_ars = sum((it.iva or _CERO for it in exportables), _CERO)
    total_comprobantes_ars = sum((it.total_comprobante or _CERO for it in exportables), _CERO)

    return ResultadoPrevisualizacionLote(
        parametros=parametros,
        items=tuple(items_evaluados),
        listas=tuple(listas),
        con_advertencias=tuple(con_advertencias),
        bloqueadas=tuple(bloqueadas),
        total_seleccionadas=len(items_evaluados),
        cantidad_exportables=len(exportables),
        clientes_unicos=clientes_unicos,
        total_ars=total_ars,
        total_neto_ars=total_neto_ars,
        total_iva_ars=total_iva_ars,
        total_comprobantes_ars=total_comprobantes_ars,
        advertencias_globales=tuple(advertencias_globales),
        puede_confirmar=len(bloqueadas) == 0 and len(exportables) > 0,
        iva_discriminado_xls=iva_discriminado_xls,
        iva_incluido_xls=iva_incluido_xls,
        resumen_iva_xls=resumen_iva_xls,
    )


def previsualizar_lote_excel(
    actor: Actor,
    solicitud_ids: Iterable[object],
    parametros: Mapping[str, Any] | ParametrosLoteExcel | None = None,
) -> ResultadoPrevisualizacionLote:
    """Evalúa las solicitudes seleccionadas y devuelve la vista previa verde/amarillo/rojo."""
    exigir_permiso_lotes_xubio(actor)
    ids = _normalizar_solicitud_ids(solicitud_ids)
    params = validar_parametros_lote_excel(parametros)

    solicitudes = list(
        _anotar_estado_cola(filtrar_solicitudes_visibles(actor))
        .filter(pk__in=ids)
        .order_by("pk")
    )
    if len(solicitudes) != len(ids):
        raise ValidationError(
            "Una o más solicitudes seleccionadas no existen o no están visibles para tu cuenta."
        )

    return _evaluar_solicitudes_para_lote(
        solicitudes,
        params,
        mapeo_productos=getattr(settings, "XUBIO_MAPEO_PRODUCTOS_JSON", {}),
        mapeo_centros_costo=getattr(settings, "XUBIO_MAPEO_CENTROS_COSTO_JSON", {}),
        mapeo_condicion_iva=getattr(settings, "XUBIO_MAPEO_CONDICION_IVA_JSON", {}),
    )


def crear_lote_excel(
    actor: Actor,
    solicitud_ids: Iterable[object],
    parametros: Mapping[str, Any] | ParametrosLoteExcel | None = None,
) -> LoteExportacionXubio:
    """Crea atómicamente un lote Excel y sus ítems con locks determinísticos y garantía SQL."""
    exigir_permiso_lotes_xubio(actor)
    ids = _normalizar_solicitud_ids(solicitud_ids)
    params = validar_parametros_lote_excel(parametros)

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
            # Orden determinístico de locks: TramiteBase por pk -> SolicitudFacturacion por pk
            list(TramiteBase.objects.select_for_update().filter(pk__in=tramite_ids).order_by("pk"))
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
                    estado__in=(EstadoItemLoteXubio.PENDIENTE, EstadoItemLoteXubio.ERROR_EMISION),
                ).values_list("solicitud_id", flat=True)
            )
            cobros_ids = set(
                CobroExterno.objects.filter(
                    solicitud_id__in=ids,
                    verificacion__resultado="CONFIRMADO",
                    verificacion__rectificacion__isnull=True,
                ).values_list("solicitud_id", flat=True)
            )
            for sol in solicitudes_bloqueadas:
                sol.tiene_factura_vigente = sol.pk in facturas_ids
                sol.en_lote_pendiente = sol.pk in pendientes_ids
                sol.tiene_cobro_confirmado = sol.pk in cobros_ids
                sol.pago_inicial_sin_confirmar = bool(
                    sol.presento_comprobante_pago and not sol.tiene_cobro_confirmado
                )
                sol.numero_visible = sol.pk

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

            lote = LoteExportacionXubio.objects.create(
                modo=ModoLoteXubio.EXCEL,
                estado=EstadoLoteXubio.PENDIENTE_CONCILIACION,
                etiqueta=params.etiqueta,
                parametros_json=params.como_snapshot_json(),
                actor_id=actor.subject_id,
            )

            for item in evaluacion.items:
                if (
                    item.numero_control is None
                    or item.condicion_iva_xubio is None
                    or item.producto_xubio is None
                ):
                    raise ValidationError("Faltan datos requeridos para crear el ítem del lote.")
                ItemLoteExportacionXubio.objects.create(
                    lote=lote,
                    solicitud_id=item.solicitud_id,
                    numero_control=item.numero_control,
                    marca_conciliacion=item.marca_conciliacion,
                    nombre_cliente_canonico=item.nombre_cliente_canonico,
                    cuit_receptor=item.cuit_receptor,
                    condicion_iva_xubio=item.condicion_iva_xubio,
                    email_cliente=item.email_cliente,
                    producto_xubio=item.producto_xubio,
                    centro_costo_xubio=item.centro_costo_xubio,
                    importe_exportado=item.importe_exportado,
                    detalle_exportado=item.detalle_exportado,
                    estado=EstadoItemLoteXubio.PENDIENTE,
                )
            return lote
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


def recalcular_estado_lote(items: Iterable[ItemLoteExportacionXubio]) -> str:
    estados = [it.estado for it in items]
    if not estados:
        return EstadoLoteXubio.CANCELADO
    pendientes = sum(1 for e in estados if e == EstadoItemLoteXubio.PENDIENTE)
    conciliados = sum(1 for e in estados if e == EstadoItemLoteXubio.CONCILIADO)
    errores = sum(1 for e in estados if e == EstadoItemLoteXubio.ERROR_EMISION)
    cancelados = sum(1 for e in estados if e == EstadoItemLoteXubio.CANCELADO)

    if pendientes == 0 and conciliados == 0 and errores == 0:
        return EstadoLoteXubio.CANCELADO
    if pendientes == 0 and errores == 0 and cancelados == 0 and conciliados == len(estados):
        return EstadoLoteXubio.CONCILIADO
    if conciliados > 0:
        return EstadoLoteXubio.CONCILIADO_PARCIAL
    return EstadoLoteXubio.PENDIENTE_CONCILIACION


def cancelar_lote_xubio(
    actor: Actor,
    lote_id: int,
    *,
    item_id: int | None = None,
    motivo: str,
) -> LoteExportacionXubio:
    """Cancela ítems `PENDIENTE` (total o parcial) con motivo y libera solicitudes a la cola."""
    exigir_permiso_lotes_xubio(actor)
    motivo_limpio = motivo_valido(motivo, obligatorio=True)

    with transaction.atomic():
        lote = LoteExportacionXubio.objects.select_for_update().filter(pk=lote_id).first()
        if lote is None:
            raise ObjetoNoVisibleError("El lote de exportación no existe.")

        items = list(lote.items.select_for_update().order_by("pk"))

        estados_cancelables = (
            EstadoItemLoteXubio.PENDIENTE,
            EstadoItemLoteXubio.ERROR_EMISION,
        )
        if item_id is not None:
            objetivo = next((it for it in items if it.pk == item_id), None)
            if objetivo is None:
                raise ObjetoNoVisibleError("El ítem indicado no pertenece a este lote.")
            if objetivo.estado not in estados_cancelables:
                raise ConflictoConcurrenciaError(
                    "Sólo se pueden cancelar ítems en estado pendiente o con error de emisión."
                )
            objetivo.estado = EstadoItemLoteXubio.CANCELADO
            objetivo.motivo_cancelacion = motivo_limpio
            objetivo.save(update_fields=["estado", "motivo_cancelacion"])
        else:
            cancelables = [it for it in items if it.estado in estados_cancelables]
            if not cancelables:
                raise ConflictoConcurrenciaError(
                    "Este lote no tiene ítems pendientes ni con error de emisión para cancelar."
                )
            for it in cancelables:
                it.estado = EstadoItemLoteXubio.CANCELADO
                it.motivo_cancelacion = motivo_limpio
                it.save(update_fields=["estado", "motivo_cancelacion"])

        nuevo_estado = recalcular_estado_lote(items)
        campos_actualizar = ["estado"]
        lote.estado = nuevo_estado
        if nuevo_estado == EstadoLoteXubio.CANCELADO or item_id is None:
            lote.motivo_cancelacion = motivo_limpio
            lote.actor_cancelacion_id = actor.subject_id
            lote.fecha_cancelacion = timezone.now()
            campos_actualizar.extend(
                ["motivo_cancelacion", "actor_cancelacion", "fecha_cancelacion"]
            )
        lote.save(update_fields=campos_actualizar)
        return lote
