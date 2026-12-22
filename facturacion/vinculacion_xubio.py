"""Servicio de negocio para vincular comprobantes existentes de Xubio y recuperar PDF (#253).

Regla arquitectónica: consulta/descarga externa fuera de transacciones SQL abiertas;
confirmación humana explícita; persistencia local atómica bajo locks de Facturación.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.utils import timezone

from comunes.models import TramiteBase
from comunes.templatetags.formato_ars import ars, cuit
from documentos.models import Documento
from documentos.operaciones import operacion_documental
from documentos.policy import ArchivoInvalido
from documentos.revision import ConflictoRevision, revisar
from documentos.services import incorporar
from identidad.services import has_capability

from .comprobantes import (
    TIPOS_DOCUMENTALES,
    _avisar_factura,
    autorizar_registro,
    pdf_comprobante,
    puede_aceptar_al_registrar,
)
from .consentimiento import consentimiento_explicito
from .integraciones.xubio import (
    XubioClienteLectura,
    XubioConfig,
    XubioConfiguracionError,
    XubioDeshabilitadoError,
    XubioNoDisponibleError,
    XubioPdfError,
    cargar_config_xubio,
)
from .integraciones.xubio_normalizacion import (
    TIPOS_COMPROBANTE_XUBIO,
    CandidatoComprobanteXubio,
    PuntoVentaXubio,
    XubioNormalizacionError,
    extraer_cuit_raw,
    normalizar_cliente,
    normalizar_comprobante_venta,
    normalizar_cuit_xubio,
    normalizar_importe_decimal,
    normalizar_punto_venta,
)
from .models import (
    ComprobanteExterno,
    ItemLoteExportacionXubio,
    SolicitudFacturacion,
    VinculoComprobanteXubio,
)
from .permissions import ObjetoNoVisibleError
from .seguimiento import (
    diagnostico,
    motivo_valido,
    prefetch_actualizaciones_respaldo,
    respaldo_actual,
)
from .validation import validar_cuit
from .workflow import ConflictoConcurrenciaError

ESTADO_LOCAL_NUEVO = "NUEVO"
ESTADO_LOCAL_COINCIDE_MANUAL = "COINCIDE_MANUAL_MISMA_SOLICITUD"
ESTADO_LOCAL_YA_VINCULADO = "YA_VINCULADO_MISMA_SOLICITUD"
ESTADO_LOCAL_COLISION_OTRA = "COLISION_OTRA_SOLICITUD"

_TIPOS_ADMITIDOS = frozenset({"FACTURA", "NOTA_CREDITO", "NOTA_DEBITO"})
_ETIQUETAS_TIPO = {
    "FACTURA": "Factura",
    "NOTA_CREDITO": "Nota de crédito",
    "NOTA_DEBITO": "Nota de débito",
}
_ETIQUETAS_ESTADO_LOCAL = {
    ESTADO_LOCAL_NUEVO: "Nuevo comprobante",
    ESTADO_LOCAL_COINCIDE_MANUAL: "Coincide con registro manual en esta solicitud",
    ESTADO_LOCAL_YA_VINCULADO: "Ya vinculado a esta solicitud",
    ESTADO_LOCAL_COLISION_OTRA: "Colisión con otra solicitud",
}
_CONSTRAINTS_CONFLICTO = frozenset(
    {
        "uq_comprobante_identidad_externa",
        "uq_una_factura_por_solicitud",
        "uq_xubio_vinculo_tecnico_vigente",
        "facturacion_comprobanteexterno_reemplaza_id_key",
    }
)
LIMITE_LISTADO_XUBIO = 50
DIAS_PREBUSQUEDA_ANTERIORES_PRESENTACION = 7
DIAS_MAX_VENTANA_PREBUSQUEDA = 30

COINCIDENCIA_MARCA_SOLICITUD = "MARCA_SOLICITUD"
COINCIDENCIA_EXACTA = "EXACTA"
COINCIDENCIA_PROBABLE = "PROBABLE"
COINCIDENCIA_OTRA = "OTRA"

_PRIORIDAD_COINCIDENCIA: dict[str, int] = {
    COINCIDENCIA_MARCA_SOLICITUD: 0,
    COINCIDENCIA_EXACTA: 1,
    COINCIDENCIA_PROBABLE: 2,
    COINCIDENCIA_OTRA: 3,
}


def ventana_prebusqueda_xubio(
    solicitud: Any,
    *,
    hoy: date | None = None,
) -> tuple[date, date]:
    """Ventana acotada por defecto para pre-búsqueda inicial en «Vincular desde Xubio».

    Usa desde 7 días antes de `fecha_presentacion` hasta hoy, acotando a un máximo de 30 días.
    """
    fecha_hoy = hoy or timezone.localdate()
    limite_desde = fecha_hoy - timedelta(days=DIAS_MAX_VENTANA_PREBUSQUEDA)
    fecha_pres_raw = getattr(solicitud, "fecha_presentacion", None)
    fecha_pres: date | None = None
    if isinstance(fecha_pres_raw, datetime):
        fecha_pres = (
            timezone.localdate(fecha_pres_raw)
            if timezone.is_aware(fecha_pres_raw)
            else fecha_pres_raw.date()
        )
    elif isinstance(fecha_pres_raw, date):
        fecha_pres = fecha_pres_raw

    if fecha_pres is not None:
        desde_candidato = fecha_pres - timedelta(days=DIAS_PREBUSQUEDA_ANTERIORES_PRESENTACION)
        desde = limite_desde if desde_candidato > fecha_hoy else max(desde_candidato, limite_desde)
    else:
        desde = limite_desde
    return desde, fecha_hoy


class ConflictoVinculacionXubioError(ConflictoConcurrenciaError):
    """Conflicto 409 de concurrencia, huella obsoleta o colisión fiscal/técnica."""

    def __init__(self, mensaje: str, *, codigo: str = "COMPROBANTE_YA_VINCULADO") -> None:
        super().__init__(mensaje)
        self.codigo = codigo


class ValidacionVinculacionXubioError(ValidationError):
    """Error de validación de negocio con código contractual y diagnóstico opcional."""

    def __init__(
        self,
        message: Any,
        *,
        codigo: str = "VALIDACION_XUBIO",
        diagnostico_candidato: DiagnosticoCandidatoXubio | None = None,
    ) -> None:
        super().__init__(message)
        self.codigo = codigo
        self.diagnostico = diagnostico_candidato


@dataclass(frozen=True)
class HallazgoVinculacionXubio:
    """Bloqueo duro o advertencia confirmable producida al diagnosticar un candidato."""

    codigo: str
    mensaje: str


@dataclass(frozen=True)
class ReferenciaComprobanteLocal:
    """Vista mínima inmutable de un comprobante local para diagnóstico puro sin BD."""

    pk: int
    solicitud_id: int
    tipo: str
    cuit_emisor: str
    letra: str
    punto_venta: int
    numero: int
    fecha_emision: date
    importe: Decimal
    procedencia: str
    tiene_pdf: bool
    vinculo_tecnico: tuple[str, str, int] | None = None


@dataclass(frozen=True)
class ReferenciaVinculoLocal:
    """Vista mínima inmutable de un vínculo Xubio local para diagnóstico puro sin BD."""

    pk: int
    comprobante_id: int
    solicitud_id: int
    empresa_xubio_id: str
    recurso_xubio: str
    transaccion_id: int
    identidad_fiscal: tuple[str, str, str, int, int]
    estado_pdf: str


@dataclass(frozen=True)
class EstadoLocalVinculacion:
    """Hechos locales consultados para diagnosticar unicidad y compatibilidad."""

    factura_vigente_solicitud: ReferenciaComprobanteLocal | None = None
    comprobante_misma_identidad: ReferenciaComprobanteLocal | None = None
    vinculo_misma_clave: ReferenciaVinculoLocal | None = None


@dataclass(frozen=True)
class DiagnosticoCandidatoXubio:
    """Resultado de sólo lectura de la Operación A (nunca persiste en BD)."""

    solicitud_id: int
    revision_solicitud: str
    candidato: CandidatoComprobanteXubio
    estado_local: str
    bloqueos: tuple[HallazgoVinculacionXubio, ...]
    advertencias: tuple[HallazgoVinculacionXubio, ...]
    diferencia_importe: Decimal
    requiere_confirmacion_diferencia: bool
    requiere_confirmacion_enlace_manual: bool
    sin_cae_permitido: bool = False
    comprobante_local_id: int | None = None
    comprobante_local_tiene_pdf: bool = False

    @property
    def puede_confirmar(self) -> bool:
        return not self.bloqueos and self.estado_local in {
            ESTADO_LOCAL_NUEVO,
            ESTADO_LOCAL_COINCIDE_MANUAL,
        }

    @property
    def ya_vinculado(self) -> bool:
        return self.estado_local == ESTADO_LOCAL_YA_VINCULADO

    @property
    def tiene_diferencia_importe(self) -> bool:
        return self.diferencia_importe != Decimal("0.00")

    @property
    def codigos_bloqueo(self) -> frozenset[str]:
        return frozenset(b.codigo for b in self.bloqueos)

    @property
    def codigos_advertencia(self) -> frozenset[str]:
        return frozenset(a.codigo for a in self.advertencias)

    @property
    def tipo_mostrado(self) -> str:
        return _ETIQUETAS_TIPO.get(self.candidato.tipo, self.candidato.tipo)

    @property
    def estado_local_mostrado(self) -> str:
        return _ETIQUETAS_ESTADO_LOCAL.get(self.estado_local, self.estado_local)


@dataclass(frozen=True)
class ResultadoVinculacionXubio:
    """Salida estructurada de la Operación B."""

    comprobante: ComprobanteExterno
    vinculo: VinculoComprobanteXubio
    estado_pdf: str
    documento: Documento | None
    enlazado_a_manual: bool = False
    aviso_pdf: str = ""


@dataclass(frozen=True)
class ResultadoReintentoPdfXubio:
    """Salida estructurada de la Operación C (incluyendo idempotencia)."""

    comprobante: ComprobanteExterno
    vinculo: VinculoComprobanteXubio
    documento: Documento
    ya_vinculado: bool
    codigo: str


@dataclass(frozen=True)
class ItemListadoXubio:
    """Resumen acotado de un elemento del listado para elegir un `transaccion_id` en 1 clic."""

    transaccion_id: int
    tipo_texto: str
    numero_documento: str
    fecha: str
    nombre_cliente: str
    importe: Decimal | None
    moneda: str
    admitido: bool
    cuit_cliente: str | None = None
    descripcion: str = ""
    coincidencia: str = COINCIDENCIA_OTRA
    motivo_coincidencia: str = ""


def _exigir_xubio_habilitado() -> None:
    if not getattr(settings, "XUBIO_ENABLED", False):
        raise XubioDeshabilitadoError("La integración con Xubio está deshabilitada.")


def _validar_config_vinculacion(config: XubioConfig) -> XubioConfig:
    if not config.enabled:
        raise XubioDeshabilitadoError("La integración con Xubio está deshabilitada.")
    if not config.empresa_id or not config.empresa_id.strip():
        raise XubioConfiguracionError(
            "Configurá XUBIO_EMPRESA_ID para consultar o vincular comprobantes de Xubio."
        )
    if len(config.empresa_id.strip()) > 100:
        raise XubioConfiguracionError("XUBIO_EMPRESA_ID supera el máximo de 100 caracteres.")
    if not config.cuit_emisor or not config.cuit_emisor.strip():
        raise XubioConfiguracionError(
            "Configurá XUBIO_CUIT_EMISOR para consultar o vincular comprobantes de Xubio."
        )
    try:
        validar_cuit(config.cuit_emisor.strip())
    except ValidationError as exc:
        raise XubioConfiguracionError(
            "XUBIO_CUIT_EMISOR debe tener 11 dígitos válidos sin separadores."
        ) from exc
    return config


def _resolver_cliente_y_config(
    cliente: Any | None,
    *,
    exigir_emisor: bool = True,
) -> tuple[Any, XubioConfig]:
    _exigir_xubio_habilitado()
    if cliente is None:
        config = cargar_config_xubio()
        if exigir_emisor:
            _validar_config_vinculacion(config)
        return XubioClienteLectura(config=config), config

    config = getattr(cliente, "config", None)
    if not isinstance(config, XubioConfig):
        config = cargar_config_xubio()
    if exigir_emisor:
        _validar_config_vinculacion(config)
    elif not config.enabled:
        raise XubioDeshabilitadoError("La integración con Xubio está deshabilitada.")
    return cliente, config


def _validar_transaccion_id(transaccion_id: object) -> int:
    if isinstance(transaccion_id, bool):
        raise ValidacionVinculacionXubioError(
            {"transaccion_id": "Indicá un ID de transacción entero positivo."},
            codigo="TRANSACCION_INVALIDA",
        )
    if isinstance(transaccion_id, int) and transaccion_id >= 1:
        return transaccion_id
    if isinstance(transaccion_id, str) and transaccion_id.strip().isdigit():
        entero = int(transaccion_id.strip())
        if entero >= 1:
            return entero
    raise ValidacionVinculacionXubioError(
        {"transaccion_id": "Indicá un ID de transacción entero positivo."},
        codigo="TRANSACCION_INVALIDA",
    )


def _extraer_id_entero_positivo(datos: Mapping[str, Any], claves: tuple[str, ...]) -> int | None:
    for clave in claves:
        valor = datos.get(clave)
        if isinstance(valor, bool) or valor is None:
            continue
        if isinstance(valor, int) and valor >= 1:
            return valor
        if isinstance(valor, str) and valor.strip().isdigit():
            entero = int(valor.strip())
            if entero >= 1:
                return entero
    return None


def _comprobante_anulado(payload: Mapping[str, Any]) -> bool:
    for clave in ("anulado", "anulada", "estaAnulado", "estaAnulada"):
        valor = payload.get(clave)
        if valor is True or valor == 1:
            return True
        if isinstance(valor, str) and valor.strip().lower() in {"1", "true", "si", "sí"}:
            return True
    estado = payload.get("estado")
    if isinstance(estado, Mapping):
        estado = estado.get("codigo") or estado.get("nombre")
    if isinstance(estado, str) and estado.strip().upper() in {
        "ANULADO",
        "ANULADA",
        "CANCELADO",
        "CANCELADA",
    }:
        return True
    return False


def _etiqueta_moneda_cruda(valor: object) -> str:
    if isinstance(valor, Mapping):
        for clave in ("codigo", "nombre"):
            texto = valor.get(clave)
            if isinstance(texto, str) and texto.strip():
                return texto.strip()
        if valor.get("ID") is not None:
            return f"ID {valor['ID']}"
        return "No informada"
    if isinstance(valor, str) and valor.strip():
        return valor.strip()
    if isinstance(valor, int) and not isinstance(valor, bool):
        return f"ID {valor}"
    return "No informada"


def _etiqueta_tipo_crudo(valor: object) -> str:
    if isinstance(valor, bool) or valor is None:
        return "No admitido"
    codigo: int | None = None
    if isinstance(valor, int):
        codigo = valor
    elif isinstance(valor, str) and valor.strip().isdigit():
        codigo = int(valor.strip())
    if codigo == 4:
        return "Recibo (no admitido)"
    if codigo == 5:
        return "Informe diario (no admitido)"
    return f"No admitido ({valor})"


def _obtener_candidato_desde_xubio(
    *,
    transaccion_id: int,
    cliente: Any,
    config: XubioConfig,
) -> tuple[CandidatoComprobanteXubio, bool]:
    """Consulta Xubio fuera de transacciones SQL y normaliza el candidato para diagnóstico."""
    comprobante_raw = cliente.obtener_comprobante_venta(transaccion_id)
    anulado = _comprobante_anulado(comprobante_raw)

    cliente_norm = None
    raw_cliente = comprobante_raw.get("cliente")
    if isinstance(raw_cliente, Mapping):
        cuit_actual = extraer_cuit_raw(raw_cliente)
        tiene_cuit = isinstance(cuit_actual, str) and bool(cuit_actual.strip())
        if not tiene_cuit:
            cli_id = _extraer_id_entero_positivo(
                raw_cliente, ("cliente_id", "clienteId", "ID", "id")
            )
            if cli_id is not None:
                cliente_norm = normalizar_cliente(cliente.obtener_cliente(cli_id))

    pv_match: PuntoVentaXubio | None = None
    raw_pv = comprobante_raw.get("puntoVenta")
    tiene_flag_pv = isinstance(raw_pv, Mapping) and "factElectronicaConXB" in raw_pv
    if not tiene_flag_pv:
        puntos_venta_raw = cliente.listar_puntos_venta()
        puntos_venta = [normalizar_punto_venta(item) for item in puntos_venta_raw]
        if isinstance(raw_pv, Mapping):
            pv_id = _extraer_id_entero_positivo(raw_pv, ("puntoVentaId", "ID", "id"))
            if pv_id is not None:
                pv_match = next(
                    (pv for pv in puntos_venta if pv.punto_venta_id == pv_id),
                    None,
                )
        if pv_match is None and isinstance(comprobante_raw.get("numeroDocumento"), str):
            partes = comprobante_raw["numeroDocumento"].strip().split("-")
            if len(partes) == 3 and partes[1].isdigit():
                num_pv = int(partes[1])
                pv_match = next(
                    (pv for pv in puntos_venta if pv.numero_punto_venta == num_pv),
                    None,
                )

    try:
        candidato = normalizar_comprobante_venta(
            comprobante_raw,
            cliente=cliente_norm,
            punto_venta=pv_match,
            empresa_xubio_id=config.empresa_id,
            cuit_emisor=config.cuit_emisor,
        )
        return candidato, anulado
    except XubioNormalizacionError as exc:
        if exc.codigo not in {"TIPO_NO_ADMITIDO", "MONEDA_NO_ADMITIDA"}:
            raise
        # Permite construir vista previa de diagnóstico con bloqueos duros para tipo/moneda.
        payload_preview = dict(comprobante_raw)
        tipo_override: str | None = None
        moneda_override: str | None = None

        raw_tipo = comprobante_raw.get("tipo")
        tipo_entero: int | None = None
        if not isinstance(raw_tipo, bool):
            if isinstance(raw_tipo, int):
                tipo_entero = raw_tipo
            elif isinstance(raw_tipo, str) and raw_tipo.strip().isdigit():
                tipo_entero = int(raw_tipo.strip())
        if tipo_entero not in TIPOS_COMPROBANTE_XUBIO:
            tipo_override = _etiqueta_tipo_crudo(raw_tipo)
            payload_preview["tipo"] = 1

        moneda_valida = True
        try:
            normalizar_comprobante_venta(
                {**payload_preview, "tipo": 1},
                cliente=cliente_norm,
                punto_venta=pv_match,
                empresa_xubio_id=config.empresa_id,
                cuit_emisor=config.cuit_emisor,
            )
        except XubioNormalizacionError as exc_moneda:
            if exc_moneda.codigo == "MONEDA_NO_ADMITIDA":
                moneda_valida = False
                moneda_override = _etiqueta_moneda_cruda(comprobante_raw.get("moneda"))
                payload_preview["moneda"] = -2
            else:
                raise exc from exc_moneda

        try:
            base_preview = normalizar_comprobante_venta(
                payload_preview,
                cliente=cliente_norm,
                punto_venta=pv_match,
                empresa_xubio_id=config.empresa_id,
                cuit_emisor=config.cuit_emisor,
            )
        except XubioNormalizacionError as exc_preview:
            raise exc from exc_preview

        cambios: dict[str, Any] = {}
        if tipo_override is not None:
            cambios["tipo"] = tipo_override
        if not moneda_valida and moneda_override is not None:
            cambios["moneda_codigo"] = moneda_override
        return replace(base_preview, **cambios), anulado


def _vinculo_de_comprobante(comprobante: ComprobanteExterno) -> VinculoComprobanteXubio | None:
    try:
        vinculo = comprobante.vinculo_xubio
    except VinculoComprobanteXubio.DoesNotExist:
        return None
    return vinculo if vinculo.vigente else None


def _a_ref_comprobante(comprobante: ComprobanteExterno | None) -> ReferenciaComprobanteLocal | None:
    if comprobante is None:
        return None
    vinculo = _vinculo_de_comprobante(comprobante)
    clave_tecnica = (
        (vinculo.empresa_xubio_id, vinculo.recurso_xubio, vinculo.transaccion_id)
        if vinculo is not None
        else None
    )
    return ReferenciaComprobanteLocal(
        pk=comprobante.pk,
        solicitud_id=comprobante.solicitud_id,
        tipo=comprobante.tipo,
        cuit_emisor=comprobante.cuit_emisor,
        letra=comprobante.letra,
        punto_venta=comprobante.punto_venta,
        numero=comprobante.numero,
        fecha_emision=comprobante.fecha_emision,
        importe=comprobante.importe,
        procedencia=comprobante.procedencia,
        tiene_pdf=respaldo_actual(comprobante) is not None,
        vinculo_tecnico=clave_tecnica,
    )


def _cargar_estado_local(
    *,
    solicitud: SolicitudFacturacion,
    candidato: CandidatoComprobanteXubio,
    empresa_xubio_id: str,
) -> EstadoLocalVinculacion:
    factura = (
        ComprobanteExterno.objects.filter(solicitud_id=solicitud.pk, tipo="FACTURA")
        .select_related("documento", "vinculo_xubio")
        .prefetch_related(prefetch_actualizaciones_respaldo())
        .first()
    )
    misma_identidad = None
    if candidato.cuit_emisor and candidato.tipo in _TIPOS_ADMITIDOS:
        misma_identidad = (
            ComprobanteExterno.objects.filter(
                cuit_emisor=candidato.cuit_emisor,
                tipo=candidato.tipo,
                letra=candidato.letra,
                punto_venta=candidato.punto_venta,
                numero=candidato.numero,
            )
            .select_related("documento", "vinculo_xubio")
            .prefetch_related(prefetch_actualizaciones_respaldo())
            .first()
        )

    vinculo = (
        VinculoComprobanteXubio.objects.filter(
            empresa_xubio_id=empresa_xubio_id,
            recurso_xubio=candidato.recurso_xubio,
            transaccion_id=candidato.transaccion_id,
            vigente=True,
        )
        .select_related("comprobante")
        .first()
    )
    ref_vinculo = (
        ReferenciaVinculoLocal(
            pk=vinculo.pk,
            comprobante_id=vinculo.comprobante_id,
            solicitud_id=vinculo.comprobante.solicitud_id,
            empresa_xubio_id=vinculo.empresa_xubio_id,
            recurso_xubio=vinculo.recurso_xubio,
            transaccion_id=vinculo.transaccion_id,
            identidad_fiscal=(
                vinculo.comprobante.cuit_emisor,
                vinculo.comprobante.tipo,
                vinculo.comprobante.letra,
                vinculo.comprobante.punto_venta,
                vinculo.comprobante.numero,
            ),
            estado_pdf=vinculo.estado_pdf,
        )
        if vinculo is not None
        else None
    )
    return EstadoLocalVinculacion(
        factura_vigente_solicitud=_a_ref_comprobante(factura),
        comprobante_misma_identidad=_a_ref_comprobante(misma_identidad),
        vinculo_misma_clave=ref_vinculo,
    )


def evaluar_candidato_xubio(
    *,
    solicitud: Any,
    candidato: CandidatoComprobanteXubio,
    revision_solicitud: str,
    cuit_emisor_esperado: str,
    empresa_xubio_id: str,
    permitir_sin_cae: bool = False,
    estado_local: EstadoLocalVinculacion | None = None,
    anulado: bool = False,
) -> DiagnosticoCandidatoXubio:
    """Evalúa de forma pura todas las reglas contractuales del candidato frente a la solicitud."""
    local = estado_local or EstadoLocalVinculacion()
    bloqueos: list[HallazgoVinculacionXubio] = []
    advertencias: list[HallazgoVinculacionXubio] = []

    if solicitud.estado not in {"PRESENTADA", "OBSERVADA"}:
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="SOLICITUD_NO_ABIERTA",
                mensaje=(
                    "La solicitud debe estar abierta (Presentada u Observada) "
                    "para vincular comprobantes."
                ),
            )
        )

    if candidato.tipo not in _TIPOS_ADMITIDOS:
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="TIPO_NO_ADMITIDO",
                mensaje=(
                    "El tipo de comprobante de Xubio no es admitido; sólo se aceptan "
                    "facturas, notas de débito y notas de crédito."
                ),
            )
        )

    if candidato.moneda_codigo != "ARS":
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="MONEDA_NO_ADMITIDA",
                mensaje=(
                    f"Sólo se admiten comprobantes en ARS (Pesos Argentinos); "
                    f"el comprobante informado tiene moneda {candidato.moneda_codigo}."
                ),
            )
        )

    if not cuit_emisor_esperado or candidato.cuit_emisor != cuit_emisor_esperado:
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="EMISOR_INCOMPATIBLE",
                mensaje="El CUIT / CUIL del emisor configurado no coincide con el del comprobante.",
            )
        )

    if candidato.cuit_receptor_xubio is None:
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="DISCREPANCIA_RECEPTOR",
                mensaje=(
                    "El comprobante de Xubio no informa un CUIT / CUIL válido del receptor "
                    "(por ejemplo, Consumidor Final) y la solicitud requiere "
                    f"{cuit(solicitud.cuit_receptor)}."
                ),
            )
        )
    elif candidato.cuit_receptor_xubio != solicitud.cuit_receptor:
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="DISCREPANCIA_RECEPTOR",
                mensaje=(
                    f"El CUIT / CUIL del receptor en Xubio ({cuit(candidato.cuit_receptor_xubio)}) "
                    f"no coincide con el de la solicitud ({cuit(solicitud.cuit_receptor)})."
                ),
            )
        )

    if anulado:
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="COMPROBANTE_ANULADO",
                mensaje="El comprobante figura anulado o inválido en Xubio y no puede vincularse.",
            )
        )

    sin_cae_permitido = False
    if not candidato.tiene_cae:
        if not permitir_sin_cae:
            bloqueos.append(
                HallazgoVinculacionXubio(
                    codigo="CAE_OBLIGATORIO",
                    mensaje=(
                        "El comprobante en Xubio no tiene CAE informado y la configuración "
                        "actual exige autorización fiscal electrónica."
                    ),
                )
            )
        else:
            sin_cae_permitido = True
            advertencias.append(
                HallazgoVinculacionXubio(
                    codigo="SIN_CAE_ENSAYO",
                    mensaje=(
                        "Este comprobante no tiene CAE informado. Sólo se admite porque el "
                        "entorno tiene habilitada la vinculación sin CAE para ensayos."
                    ),
                )
            )

    estado_codigo = ESTADO_LOCAL_NUEVO
    requiere_enlace_manual = False
    comprobante_local_id: int | None = None
    comprobante_local_tiene_pdf = False
    identidad_cand = (
        candidato.cuit_emisor,
        candidato.tipo,
        candidato.letra,
        candidato.punto_venta,
        candidato.numero,
    )

    if local.vinculo_misma_clave is not None:
        vinc = local.vinculo_misma_clave
        if vinc.solicitud_id != solicitud.pk:
            estado_codigo = ESTADO_LOCAL_COLISION_OTRA
            bloqueos.append(
                HallazgoVinculacionXubio(
                    codigo="COMPROBANTE_YA_VINCULADO",
                    mensaje="Este comprobante de Xubio ya está vinculado a otra solicitud.",
                )
            )
        else:
            comprobante_local_id = vinc.comprobante_id
            if vinc.identidad_fiscal == identidad_cand:
                estado_codigo = ESTADO_LOCAL_YA_VINCULADO
            else:
                bloqueos.append(
                    HallazgoVinculacionXubio(
                        codigo="COLISION_IDENTIDAD_LOCAL",
                        mensaje=(
                            "Esta transacción de Xubio ya está vinculada en esta solicitud "
                            "a un comprobante con distinta identidad fiscal."
                        ),
                    )
                )
    elif local.comprobante_misma_identidad is not None:
        comp = local.comprobante_misma_identidad
        if comp.solicitud_id != solicitud.pk:
            estado_codigo = ESTADO_LOCAL_COLISION_OTRA
            bloqueos.append(
                HallazgoVinculacionXubio(
                    codigo="COMPROBANTE_YA_VINCULADO",
                    mensaje="Ya existe un comprobante con esa identidad fiscal en otra solicitud.",
                )
            )
        else:
            comprobante_local_id = comp.pk
            comprobante_local_tiene_pdf = comp.tiene_pdf
            if comp.procedencia != "EXTERNO_XUBIO":
                bloqueos.append(
                    HallazgoVinculacionXubio(
                        codigo="COMPROBANTE_MANUAL_OTRO_ORIGEN",
                        mensaje=(
                            "Ya existe un comprobante con esa identidad fiscal en esta solicitud "
                            "registrado con otro origen distinto de Xubio."
                        ),
                    )
                )
            elif comp.vinculo_tecnico is not None:
                bloqueos.append(
                    HallazgoVinculacionXubio(
                        codigo="COLISION_VINCULO_TECNICO",
                        mensaje=(
                            "Ese comprobante ya tiene otro vínculo técnico con Xubio en esta "
                            "solicitud."
                        ),
                    )
                )
            elif comp.importe != candidato.importe or comp.fecha_emision != candidato.fecha_emision:
                bloqueos.append(
                    HallazgoVinculacionXubio(
                        codigo="DISCREPANCIA_CON_MANUAL",
                        mensaje=(
                            "Ya existe un registro manual con la misma numeración en esta "
                            "solicitud, pero difiere en fecha de emisión o importe. Corregilo "
                            "antes de enlazarlo."
                        ),
                    )
                )
            else:
                estado_codigo = ESTADO_LOCAL_COINCIDE_MANUAL
                requiere_enlace_manual = True
                advertencias.append(
                    HallazgoVinculacionXubio(
                        codigo="COINCIDE_MANUAL_MISMA_SOLICITUD",
                        mensaje=(
                            "Ya existe un comprobante manual equivalente en esta solicitud. "
                            "Confirmá el enlace para asociar la referencia técnica de Xubio sin "
                            "crear una segunda factura."
                        ),
                    )
                )
    elif candidato.tipo == "FACTURA" and local.factura_vigente_solicitud is not None:
        bloqueos.append(
            HallazgoVinculacionXubio(
                codigo="YA_TIENE_FACTURA",
                mensaje=(
                    "Esta solicitud ya tiene otra factura vigente registrada. "
                    "No se puede vincular una segunda factura."
                ),
            )
        )

    if candidato.tipo in {"NOTA_CREDITO", "NOTA_DEBITO"}:
        if local.factura_vigente_solicitud is None:
            bloqueos.append(
                HallazgoVinculacionXubio(
                    codigo="FALTA_FACTURA_ORIGEN",
                    mensaje=(
                        "Registrá o vinculá primero la factura de esta solicitud antes de "
                        "vincular una nota."
                    ),
                )
            )
        elif (candidato.cuit_emisor, candidato.letra) != (
            local.factura_vigente_solicitud.cuit_emisor,
            local.factura_vigente_solicitud.letra,
        ):
            bloqueos.append(
                HallazgoVinculacionXubio(
                    codigo="NOTA_INCOMPATIBLE_CON_FACTURA",
                    mensaje="La nota debe conservar el emisor y la letra de la factura vigente.",
                )
            )

    diferencia_importe = Decimal("0.00")
    requiere_diferencia = False
    if candidato.tipo == "FACTURA" and solicitud.importe_factura is not None:
        diferencia_importe = candidato.importe - solicitud.importe_factura
        if diferencia_importe != Decimal("0.00"):
            requiere_diferencia = True
            advertencias.append(
                HallazgoVinculacionXubio(
                    codigo="DIFERENCIA_IMPORTE",
                    mensaje=(
                        f"El importe en Xubio ({ars(candidato.importe)}) difiere del importe "
                        f"solicitado ({ars(solicitud.importe_factura)}) en "
                        f"{ars(diferencia_importe)}."
                    ),
                )
            )

    return DiagnosticoCandidatoXubio(
        solicitud_id=solicitud.pk,
        revision_solicitud=revision_solicitud,
        candidato=candidato,
        estado_local=estado_codigo,
        bloqueos=tuple(bloqueos),
        advertencias=tuple(advertencias),
        diferencia_importe=diferencia_importe,
        requiere_confirmacion_diferencia=requiere_diferencia,
        requiere_confirmacion_enlace_manual=requiere_enlace_manual,
        sin_cae_permitido=sin_cae_permitido,
        comprobante_local_id=comprobante_local_id,
        comprobante_local_tiene_pdf=comprobante_local_tiene_pdf,
    )


def _normalizar_texto_busqueda(texto: str) -> str:
    descompuesto = unicodedata.normalize("NFKD", texto or "")
    sin_tildes = "".join(ch for ch in descompuesto if not unicodedata.combining(ch))
    return " ".join(sin_tildes.casefold().split())


def _extraer_descripcion_listado(crudo: Mapping[str, Any]) -> str:
    partes: list[str] = []
    vistas: set[str] = set()
    for clave in ("descripcion", "observaciones", "observacion"):
        valor = crudo.get(clave)
        if isinstance(valor, str):
            limpio = " ".join(valor.split())
            if limpio and limpio.casefold() not in vistas:
                vistas.add(limpio.casefold())
                partes.append(limpio)
    return " · ".join(partes)


def _orden_fecha_listado(fecha_texto: str) -> int:
    texto = (fecha_texto or "").strip()[:10]
    if len(texto) == 10:
        try:
            return date.fromisoformat(texto).toordinal()
        except ValueError:
            return 0
    return 0


def clasificar_y_filtrar_listado_xubio(
    crudos: Iterable[Mapping[str, Any]],
    *,
    solicitud: Any,
    q: str | None = None,
    limite: int = LIMITE_LISTADO_XUBIO,
) -> list[ItemListadoXubio]:
    """Filtra por texto `q` y ordena (`MARCA_SOLICITUD` -> `EXACTA` -> `PROBABLE` -> recientes)."""
    if limite < 1:
        raise ValidacionVinculacionXubioError("El límite de listado debe ser positivo.")

    q_norm = _normalizar_texto_busqueda(q or "")
    sol_pk = getattr(solicitud, "pk", None)
    marca_objetivo = f"[COOP-SOL-{sol_pk}]" if sol_pk is not None else ""
    clave_idem = getattr(solicitud, "clave_idempotencia", None)
    clave_idem_norm = str(clave_idem).strip().casefold() if clave_idem else ""
    cuit_sol = "".join(
        ch for ch in str(getattr(solicitud, "cuit_receptor", "") or "") if ch.isdigit()
    )
    nombre_sol_norm = _normalizar_texto_busqueda(
        str(getattr(solicitud, "nombre_receptor", "") or "")
    )
    importe_sol_raw = getattr(solicitud, "importe_factura", None)
    importe_sol: Decimal | None = None
    if isinstance(importe_sol_raw, Decimal):
        importe_sol = importe_sol_raw.quantize(Decimal("0.01"))

    items_con_clave: list[tuple[tuple[int, int, int, int], ItemListadoXubio]] = []
    for crudo in crudos:
        tx_id = _extraer_id_entero_positivo(
            crudo, ("transaccionid", "transaccionId", "transaccion_id")
        )
        if tx_id is None:
            continue
        raw_tipo = crudo.get("tipo")
        tipo_codigo: int | None = None
        if not isinstance(raw_tipo, bool):
            if isinstance(raw_tipo, int):
                tipo_codigo = raw_tipo
            elif isinstance(raw_tipo, str) and raw_tipo.strip().isdigit():
                tipo_codigo = int(raw_tipo.strip())
        tipo_norm = TIPOS_COMPROBANTE_XUBIO.get(tipo_codigo) if tipo_codigo is not None else None
        admitido = tipo_norm is not None
        tipo_texto = (
            _ETIQUETAS_TIPO[tipo_norm] if tipo_norm is not None else _etiqueta_tipo_crudo(raw_tipo)
        )
        numero_doc = str(crudo.get("numeroDocumento") or "").strip() or "—"
        fecha_texto = str(crudo.get("fecha") or "").strip() or "—"
        raw_cliente = crudo.get("cliente")
        nombre_cliente = ""
        cuit_cliente: str | None = None
        if isinstance(raw_cliente, Mapping):
            nombre_cliente = str(
                raw_cliente.get("nombre") or raw_cliente.get("razonSocial") or ""
            ).strip()
            cuit_raw = extraer_cuit_raw(raw_cliente)
            if isinstance(cuit_raw, str) and cuit_raw.strip():
                try:
                    cuit_cliente = normalizar_cuit_xubio(cuit_raw, permitir_vacio=True)
                except XubioNormalizacionError:
                    digitos_raw = "".join(ch for ch in cuit_raw if ch.isdigit())
                    cuit_cliente = digitos_raw if len(digitos_raw) == 11 else None

        descripcion = _extraer_descripcion_listado(crudo)
        external_id = str(crudo.get("externalId") or crudo.get("external_id") or "").strip()

        importe_raw = (
            crudo["importetotal"] if "importetotal" in crudo else crudo.get("importeTotal")
        )
        importe: Decimal | None = None
        if importe_raw is not None:
            try:
                importe = normalizar_importe_decimal(importe_raw)
            except XubioNormalizacionError:
                importe = None
        moneda = _etiqueta_moneda_cruda(crudo.get("moneda"))

        if q_norm:
            partes_busqueda = [numero_doc, nombre_cliente, descripcion, external_id, str(tx_id)]
            if cuit_cliente:
                partes_busqueda.append(cuit_cliente)
                partes_busqueda.append(cuit(cuit_cliente))
            pajar = _normalizar_texto_busqueda(" ".join(partes_busqueda))
            if q_norm not in pajar:
                continue

        coincidencia = COINCIDENCIA_OTRA
        motivo_coincidencia = ""
        mismo_cuit = False
        if admitido:
            tiene_marca = bool(
                marca_objetivo
                and descripcion
                and marca_objetivo.casefold() in descripcion.casefold()
            )
            coincide_external_id = bool(
                clave_idem_norm and external_id and external_id.casefold() == clave_idem_norm
            )
            mismo_cuit = bool(cuit_sol and cuit_cliente and cuit_cliente == cuit_sol)
            cuit_distinto = bool(cuit_sol and cuit_cliente and cuit_cliente != cuit_sol)
            mismo_importe = bool(
                importe is not None and importe_sol is not None and importe == importe_sol
            )
            nombre_cli_norm = _normalizar_texto_busqueda(nombre_cliente)
            mismo_nombre = bool(
                not cuit_distinto
                and nombre_sol_norm
                and nombre_cli_norm
                and (
                    nombre_cli_norm == nombre_sol_norm
                    or nombre_cli_norm.startswith(f"{nombre_sol_norm} (")
                )
            )
            if tiene_marca or coincide_external_id:
                coincidencia = COINCIDENCIA_MARCA_SOLICITUD
                motivo_coincidencia = (
                    f"Marca {marca_objetivo}"
                    if tiene_marca
                    else "Referencia de esta solicitud"
                )
            elif mismo_cuit and mismo_importe:
                coincidencia = COINCIDENCIA_EXACTA
                motivo_coincidencia = "Coincide CUIT e importe"
            elif mismo_cuit:
                coincidencia = COINCIDENCIA_PROBABLE
                motivo_coincidencia = "Coincide CUIT"
            elif not cuit_distinto and (mismo_nombre or mismo_importe):
                motivos: list[str] = []
                if mismo_nombre:
                    motivos.append("receptor")
                if mismo_importe:
                    motivos.append("importe")
                coincidencia = COINCIDENCIA_PROBABLE
                motivo_coincidencia = f"Coincide {', '.join(motivos)}"

        item = ItemListadoXubio(
            transaccion_id=tx_id,
            tipo_texto=tipo_texto,
            numero_documento=numero_doc,
            fecha=fecha_texto,
            nombre_cliente=nombre_cliente or "—",
            importe=importe,
            moneda=moneda,
            admitido=admitido,
            cuit_cliente=cuit_cliente,
            descripcion=descripcion,
            coincidencia=coincidencia,
            motivo_coincidencia=motivo_coincidencia,
        )
        subprioridad = 0 if (coincidencia != COINCIDENCIA_PROBABLE or mismo_cuit) else 1
        clave_orden = (
            _PRIORIDAD_COINCIDENCIA[coincidencia],
            subprioridad,
            -_orden_fecha_listado(fecha_texto),
            -tx_id,
        )
        items_con_clave.append((clave_orden, item))

    items_con_clave.sort(key=lambda par: par[0])
    return [item for _, item in items_con_clave[:limite]]


def listar_comprobantes_xubio(
    *,
    actor: Any,
    numero_publico: int,
    q: str | None = None,
    fecha_desde: date | str | None = None,
    fecha_hasta: date | str | None = None,
    limite: int = LIMITE_LISTADO_XUBIO,
    cliente: Any | None = None,
) -> list[ItemListadoXubio]:
    """Listado acotado de sólo lectura con filtro `q` y orden por coincidencia con la solicitud."""
    _exigir_xubio_habilitado()
    solicitud = autorizar_registro(actor, numero_publico)
    cliente_activo, _ = _resolver_cliente_y_config(cliente, exigir_emisor=True)
    if limite < 1:
        raise ValidacionVinculacionXubioError("El límite de listado debe ser positivo.")
    try:
        crudos = cliente_activo.listar_comprobantes_venta(
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
        )
    except ValueError as exc:
        raise ValidacionVinculacionXubioError(str(exc), codigo="FILTRO_FECHAS_INVALIDO") from exc

    return clasificar_y_filtrar_listado_xubio(
        crudos,
        solicitud=solicitud,
        q=q,
        limite=limite,
    )


def consultar_candidato_xubio(
    *,
    actor: Any,
    numero_publico: int,
    transaccion_id: int,
    cliente: Any | None = None,
) -> DiagnosticoCandidatoXubio:
    """Operación A: consulta Xubio fuera de transacción SQL y devuelve diagnóstico sin persistir."""
    _exigir_xubio_habilitado()
    solicitud = autorizar_registro(actor, numero_publico)
    tx_id = _validar_transaccion_id(transaccion_id)
    cliente_activo, config = _resolver_cliente_y_config(cliente, exigir_emisor=True)

    candidato, anulado = _obtener_candidato_desde_xubio(
        transaccion_id=tx_id,
        cliente=cliente_activo,
        config=config,
    )
    estado_local = _cargar_estado_local(
        solicitud=solicitud,
        candidato=candidato,
        empresa_xubio_id=config.empresa_id or "",
    )
    revision_actual = diagnostico(solicitud)["revision"]
    return evaluar_candidato_xubio(
        solicitud=solicitud,
        candidato=candidato,
        revision_solicitud=revision_actual,
        cuit_emisor_esperado=config.cuit_emisor or "",
        empresa_xubio_id=config.empresa_id or "",
        permitir_sin_cae=config.permitir_sin_cae,
        estado_local=estado_local,
        anulado=anulado,
    )


def _validar_diagnostico_para_confirmar(
    diag: DiagnosticoCandidatoXubio,
    *,
    confirmar_diferencia_importe: bool,
    motivo_diferencia: str,
    confirmar_enlace_manual: bool,
) -> str:
    """Aplica bloqueos duros y confirmaciones obligatorias; devuelve motivo limpio."""
    if diag.estado_local == ESTADO_LOCAL_COLISION_OTRA:
        raise ConflictoVinculacionXubioError(
            diag.bloqueos[0].mensaje,
            codigo="COMPROBANTE_YA_VINCULADO",
        )
    if diag.estado_local == ESTADO_LOCAL_YA_VINCULADO:
        raise ConflictoVinculacionXubioError(
            "Este comprobante de Xubio ya está vinculado a esta solicitud.",
            codigo="COMPROBANTE_YA_VINCULADO",
        )
    if diag.bloqueos:
        if "YA_TIENE_FACTURA" in diag.codigos_bloqueo:
            raise ConflictoVinculacionXubioError(
                next(b.mensaje for b in diag.bloqueos if b.codigo == "YA_TIENE_FACTURA"),
                codigo="YA_TIENE_FACTURA",
            )
        raise ValidacionVinculacionXubioError(
            [b.mensaje for b in diag.bloqueos],
            codigo=diag.bloqueos[0].codigo,
            diagnostico_candidato=diag,
        )

    errores_campos: dict[str, list[str]] = {}
    codigo_principal: str | None = None
    motivo_limpio = ""

    if diag.requiere_confirmacion_diferencia:
        if not confirmar_diferencia_importe:
            errores_campos["confirmar_diferencia_importe"] = [
                "Confirmá explícitamente la diferencia de importe para continuar."
            ]
            codigo_principal = codigo_principal or "DIFERENCIA_IMPORTE_SIN_CONFIRMAR"
        try:
            motivo_limpio = motivo_valido(motivo_diferencia, obligatorio=True)
        except ValidationError:
            errores_campos["motivo_diferencia"] = [
                "Indicá un motivo de hasta 2000 caracteres para la diferencia de importe."
            ]
            codigo_principal = codigo_principal or "MOTIVO_DIFERENCIA_OBLIGATORIO"

    if diag.requiere_confirmacion_enlace_manual and not confirmar_enlace_manual:
        errores_campos["confirmar_enlace_manual"] = [
            "Confirmá que querés enlazar este comprobante con el registro manual existente."
        ]
        codigo_principal = codigo_principal or "ENLACE_MANUAL_SIN_CONFIRMAR"

    if errores_campos:
        raise ValidacionVinculacionXubioError(
            errores_campos,
            codigo=codigo_principal or "CONFIRMACION_REQUERIDA",
            diagnostico_candidato=diag,
        )
    return motivo_limpio


def _nombre_archivo_pdf_xubio(letra: str, punto_venta: int, numero: int) -> str:
    return f"xubio-{letra}-{punto_venta:05d}-{numero:08d}.pdf"


def confirmar_vinculacion_xubio(
    *,
    actor: Any,
    numero_publico: int,
    transaccion_id: int,
    revision_esperada: str,
    confirmar_diferencia_importe: bool = False,
    motivo_diferencia: str = "",
    confirmar_enlace_manual: bool = False,
    recuperar_pdf: bool = True,
    guardar_sin_pdf_si_falla: bool = False,
    aceptar_respaldo: bool = False,
    cliente: Any | None = None,
) -> ResultadoVinculacionXubio:
    """Operación B: reconsulta y descarga fuera de SQL; persiste bajo locks y huella."""
    _exigir_xubio_habilitado()
    solicitud_previa = autorizar_registro(actor, numero_publico)
    tx_id = _validar_transaccion_id(transaccion_id)
    if not isinstance(revision_esperada, str) or not revision_esperada.strip():
        raise ValidacionVinculacionXubioError(
            "Falta la huella de revisión de la solicitud. Recargá el formulario.",
            codigo="REVISION_REQUERIDA",
        )
    revision_esperada = revision_esperada.strip()

    conf_diferencia = consentimiento_explicito(confirmar_diferencia_importe)
    conf_manual = consentimiento_explicito(confirmar_enlace_manual)
    quiere_pdf = consentimiento_explicito(recuperar_pdf)
    fallback_sin_pdf = consentimiento_explicito(guardar_sin_pdf_si_falla)
    aceptar = consentimiento_explicito(aceptar_respaldo)

    if quiere_pdf and not has_capability(actor, "documentos.incorporar"):
        raise PermissionDenied("No tenés permiso para incorporar archivos.")
    if aceptar and not puede_aceptar_al_registrar(actor):
        raise PermissionDenied(
            "No tenés permiso para aceptar el documento de respaldo al vincular."
        )
    if aceptar and not quiere_pdf:
        raise ValidacionVinculacionXubioError(
            {"aceptar_respaldo": "Sólo podés dar conformidad documental si recuperás el PDF."},
            codigo="CONFORMIDAD_SIN_PDF",
        )

    cliente_activo, config = _resolver_cliente_y_config(cliente, exigir_emisor=True)

    # Evita llamadas HTTP externas si la pantalla ya llegó obsoleta.
    if diagnostico(solicitud_previa)["revision"] != revision_esperada:
        raise ConflictoVinculacionXubioError(
            "El trámite cambió. Recargá el detalle antes de confirmar la vinculación.",
            codigo="REVISION_OBSOLETA",
        )

    # Fase externa (fuera de toda transacción SQL).
    candidato, anulado = _obtener_candidato_desde_xubio(
        transaccion_id=tx_id,
        cliente=cliente_activo,
        config=config,
    )
    estado_previo = _cargar_estado_local(
        solicitud=solicitud_previa,
        candidato=candidato,
        empresa_xubio_id=config.empresa_id or "",
    )
    diag_previo = evaluar_candidato_xubio(
        solicitud=solicitud_previa,
        candidato=candidato,
        revision_solicitud=revision_esperada,
        cuit_emisor_esperado=config.cuit_emisor or "",
        empresa_xubio_id=config.empresa_id or "",
        permitir_sin_cae=config.permitir_sin_cae,
        estado_local=estado_previo,
        anulado=anulado,
    )
    motivo_limpio = _validar_diagnostico_para_confirmar(
        diag_previo,
        confirmar_diferencia_importe=conf_diferencia,
        motivo_diferencia=motivo_diferencia,
        confirmar_enlace_manual=conf_manual,
    )

    necesita_descarga_pdf = quiere_pdf and not (
        diag_previo.estado_local == ESTADO_LOCAL_COINCIDE_MANUAL
        and diag_previo.comprobante_local_tiene_pdf
    )
    archivo_validado = None
    aviso_pdf = ""
    if necesita_descarga_pdf:
        try:
            pdf_descargado = cliente_activo.descargar_pdf_comprobante(candidato.transaccion_id)
            archivo_subido = SimpleUploadedFile(
                _nombre_archivo_pdf_xubio(
                    candidato.letra, candidato.punto_venta, candidato.numero
                ),
                pdf_descargado.contenido,
                content_type="application/pdf",
            )
            archivo_validado = pdf_comprobante(archivo_subido)
            estado_pdf = VinculoComprobanteXubio.EstadoPdf.DESCARGADO
        except (XubioPdfError, XubioNoDisponibleError, ArchivoInvalido):
            if not fallback_sin_pdf:
                raise
            archivo_validado = None
            estado_pdf = VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO
            aviso_pdf = (
                "El comprobante se vinculó sin PDF porque falló la descarga desde Xubio. "
                "Podés reintentar la descarga desde el detalle de la solicitud."
            )
    else:
        estado_pdf = VinculoComprobanteXubio.EstadoPdf.OMITIDO

    # Fase transaccional SQL local (cero llamadas HTTP dentro de este bloque).
    try:
        with operacion_documental() as escrituras:
            base = TramiteBase.objects.select_for_update().get(
                circuito="FACTURACION", numero_publico=numero_publico
            )
            solicitud = SolicitudFacturacion.objects.select_for_update().get(tramite_base=base)
            autorizar_registro(actor, numero_publico)
            if diagnostico(solicitud)["revision"] != revision_esperada:
                raise ConflictoVinculacionXubioError(
                    "El trámite cambió. Recargá el detalle antes de confirmar la vinculación.",
                    codigo="REVISION_OBSOLETA",
                )

            estado_lock = _cargar_estado_local(
                solicitud=solicitud,
                candidato=candidato,
                empresa_xubio_id=config.empresa_id or "",
            )
            diag_lock = evaluar_candidato_xubio(
                solicitud=solicitud,
                candidato=candidato,
                revision_solicitud=revision_esperada,
                cuit_emisor_esperado=config.cuit_emisor or "",
                empresa_xubio_id=config.empresa_id or "",
                permitir_sin_cae=config.permitir_sin_cae,
                estado_local=estado_lock,
                anulado=anulado,
            )
            motivo_limpio = _validar_diagnostico_para_confirmar(
                diag_lock,
                confirmar_diferencia_importe=conf_diferencia,
                motivo_diferencia=motivo_diferencia,
                confirmar_enlace_manual=conf_manual,
            )

            if diag_lock.estado_local == ESTADO_LOCAL_NUEVO:
                factura_origen = (
                    solicitud.comprobantes.filter(tipo="FACTURA").first()
                    if candidato.tipo != "FACTURA"
                    else None
                )
                documento = (
                    incorporar(
                        actor=actor,
                        referencia=str(base.referencia),
                        archivo=archivo_validado,
                        tipo=TIPOS_DOCUMENTALES[candidato.tipo],
                        procedencia="EXTERNO_XUBIO",
                        _escrituras=escrituras,
                    )
                    if archivo_validado is not None
                    else None
                )
                comprobante = ComprobanteExterno.objects.create(
                    solicitud=solicitud,
                    tipo=candidato.tipo,
                    cuit_emisor=candidato.cuit_emisor,
                    letra=candidato.letra,
                    punto_venta=candidato.punto_venta,
                    numero=candidato.numero,
                    fecha_emision=candidato.fecha_emision,
                    importe=candidato.importe,
                    procedencia="EXTERNO_XUBIO",
                    origen_aclaracion="",
                    factura_origen=factura_origen,
                    documento=documento,
                    actor_id=actor.subject_id,
                    motivo_correccion=motivo_limpio,
                )
                vinculo = VinculoComprobanteXubio.objects.create(
                    comprobante=comprobante,
                    empresa_xubio_id=config.empresa_id,
                    recurso_xubio=candidato.recurso_xubio,
                    transaccion_id=candidato.transaccion_id,
                    external_id=candidato.external_id or "",
                    cae=candidato.cae or "",
                    cae_vencimiento=candidato.cae_vencimiento,
                    estado_pdf=estado_pdf,
                    motivo_diferencia=motivo_limpio,
                    vigente=True,
                    actor_id=actor.subject_id,
                )
                if aceptar and documento is not None:
                    revisar(
                        actor=actor,
                        documento_id=documento.pk,
                        resultado="ACEPTADO",
                        motivo=(
                            "Conformidad del documento de respaldo al vincular el comprobante "
                            "desde Xubio."
                        ),
                        revision_esperada=0,
                    )
                _avisar_factura(comprobante)
                return ResultadoVinculacionXubio(
                    comprobante=comprobante,
                    vinculo=vinculo,
                    estado_pdf=estado_pdf,
                    documento=documento,
                    enlazado_a_manual=False,
                    aviso_pdf=aviso_pdf,
                )

            # Caso COINCIDE_MANUAL_MISMA_SOLICITUD
            previo = solicitud.comprobantes.select_for_update().get(
                pk=diag_lock.comprobante_local_id
            )
            respaldo_previo = respaldo_actual(previo, refrescar=True)
            if respaldo_previo is None and archivo_validado is not None:
                documento = incorporar(
                    actor=actor,
                    referencia=str(base.referencia),
                    archivo=archivo_validado,
                    tipo=TIPOS_DOCUMENTALES[previo.tipo],
                    procedencia="EXTERNO_XUBIO",
                    _escrituras=escrituras,
                )
                factura_vigente = solicitud.comprobantes.filter(tipo="FACTURA").first()
                ComprobanteExterno.objects.filter(pk=previo.pk).update(sustituido=True)
                motivo_sucesor = motivo_limpio or (
                    f"Enlace con Xubio (ID {candidato.transaccion_id}) "
                    "e incorporación del primer PDF."
                )
                comprobante = ComprobanteExterno.objects.create(
                    solicitud=solicitud,
                    tipo=previo.tipo,
                    cuit_emisor=previo.cuit_emisor,
                    letra=previo.letra,
                    punto_venta=previo.punto_venta,
                    numero=previo.numero,
                    fecha_emision=previo.fecha_emision,
                    importe=previo.importe,
                    procedencia="EXTERNO_XUBIO",
                    origen_aclaracion="",
                    factura_origen=None if previo.tipo == "FACTURA" else factura_vigente,
                    documento=documento,
                    actor_id=actor.subject_id,
                    reemplaza=previo,
                    motivo_correccion=motivo_sucesor,
                )
                estado_pdf_final = VinculoComprobanteXubio.EstadoPdf.DESCARGADO
                vinculo = VinculoComprobanteXubio.objects.create(
                    comprobante=comprobante,
                    empresa_xubio_id=config.empresa_id,
                    recurso_xubio=candidato.recurso_xubio,
                    transaccion_id=candidato.transaccion_id,
                    external_id=candidato.external_id or "",
                    cae=candidato.cae or "",
                    cae_vencimiento=candidato.cae_vencimiento,
                    estado_pdf=estado_pdf_final,
                    motivo_diferencia=motivo_limpio,
                    vigente=True,
                    actor_id=actor.subject_id,
                )
                if aceptar:
                    revisar(
                        actor=actor,
                        documento_id=documento.pk,
                        resultado="ACEPTADO",
                        motivo=(
                            "Conformidad del documento de respaldo al enlazar el comprobante "
                            "desde Xubio."
                        ),
                        revision_esperada=0,
                    )
                _avisar_factura(comprobante)
                return ResultadoVinculacionXubio(
                    comprobante=comprobante,
                    vinculo=vinculo,
                    estado_pdf=estado_pdf_final,
                    documento=documento,
                    enlazado_a_manual=True,
                    aviso_pdf="",
                )

            estado_pdf_manual = (
                VinculoComprobanteXubio.EstadoPdf.OMITIDO
                if respaldo_previo is not None
                else estado_pdf
            )
            vinculo = VinculoComprobanteXubio.objects.create(
                comprobante=previo,
                empresa_xubio_id=config.empresa_id,
                recurso_xubio=candidato.recurso_xubio,
                transaccion_id=candidato.transaccion_id,
                external_id=candidato.external_id or "",
                cae=candidato.cae or "",
                cae_vencimiento=candidato.cae_vencimiento,
                estado_pdf=estado_pdf_manual,
                motivo_diferencia=motivo_limpio,
                vigente=True,
                actor_id=actor.subject_id,
            )
            return ResultadoVinculacionXubio(
                comprobante=previo,
                vinculo=vinculo,
                estado_pdf=estado_pdf_manual,
                documento=respaldo_previo,
                enlazado_a_manual=True,
                aviso_pdf=aviso_pdf,
            )
    except ConflictoRevision as exc:
        raise ConflictoVinculacionXubioError(str(exc), codigo="REVISION_OBSOLETA") from exc
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
        if constraint in _CONSTRAINTS_CONFLICTO:
            raise ConflictoVinculacionXubioError(
                "El comprobante ya fue vinculado o cambió concurrentemente. Recargá el detalle.",
                codigo="COMPROBANTE_YA_VINCULADO",
            ) from exc
        raise


def _buscar_sucesor_pdf_ya_vinculado(
    solicitud: SolicitudFacturacion,
    comprobante_id: int,
) -> tuple[ComprobanteExterno, VinculoComprobanteXubio, Documento] | None:
    """Detecta un reintento repetido sobre un comprobante ya sustituido con PDF descargado."""
    previo = (
        ComprobanteExterno.todos.filter(solicitud=solicitud, pk=comprobante_id)
        .select_related("vinculo_xubio")
        .first()
    )
    if previo is None:
        return None
    try:
        vinc_previo = previo.vinculo_xubio
    except VinculoComprobanteXubio.DoesNotExist:
        return None

    actual = previo
    visitados = {actual.pk}
    while actual.sustituido:
        siguiente = (
            ComprobanteExterno.todos.filter(reemplaza_id=actual.pk)
            .select_related("documento", "vinculo_xubio")
            .first()
        )
        if siguiente is None or siguiente.pk in visitados:
            return None
        visitados.add(siguiente.pk)
        actual = siguiente

    vinc_actual = _vinculo_de_comprobante(actual)
    if vinc_actual is None:
        return None
    clave_previa = (
        vinc_previo.empresa_xubio_id,
        vinc_previo.recurso_xubio,
        vinc_previo.transaccion_id,
    )
    clave_actual = (
        vinc_actual.empresa_xubio_id,
        vinc_actual.recurso_xubio,
        vinc_actual.transaccion_id,
    )
    doc_actual = respaldo_actual(actual, refrescar=True)
    if (
        clave_actual == clave_previa
        and doc_actual is not None
        and vinc_actual.estado_pdf == VinculoComprobanteXubio.EstadoPdf.DESCARGADO
    ):
        return actual, vinc_actual, doc_actual
    return None


def reintentar_pdf_xubio(
    *,
    actor: Any,
    numero_publico: int,
    comprobante_id: int,
    revision_esperada: str,
    aceptar_respaldo: bool = False,
    cliente: Any | None = None,
) -> ResultadoReintentoPdfXubio:
    """Operación C: descarga el PDF del `transaccion_id` ya vinculado sin reemitir."""
    _exigir_xubio_habilitado()
    solicitud_previa = autorizar_registro(actor, numero_publico)
    if not has_capability(actor, "documentos.incorporar"):
        raise PermissionDenied("No tenés permiso para incorporar archivos.")
    aceptar = consentimiento_explicito(aceptar_respaldo)
    if aceptar and not puede_aceptar_al_registrar(actor):
        raise PermissionDenied("No tenés permiso para aceptar el documento de respaldo.")
    if not isinstance(revision_esperada, str) or not revision_esperada.strip():
        raise ValidacionVinculacionXubioError(
            "Falta la huella de revisión de la solicitud. Recargá el detalle.",
            codigo="REVISION_REQUERIDA",
        )
    revision_esperada = revision_esperada.strip()

    comprobante = (
        ComprobanteExterno.objects.filter(solicitud_id=solicitud_previa.pk, pk=comprobante_id)
        .select_related("documento", "vinculo_xubio")
        .prefetch_related(prefetch_actualizaciones_respaldo())
        .first()
    )
    if comprobante is None:
        ya_recuperado = _buscar_sucesor_pdf_ya_vinculado(solicitud_previa, comprobante_id)
        if ya_recuperado is not None:
            actual, vinc_actual, doc_actual = ya_recuperado
            return ResultadoReintentoPdfXubio(
                comprobante=actual,
                vinculo=vinc_actual,
                documento=doc_actual,
                ya_vinculado=True,
                codigo="PDF_YA_VINCULADO",
            )
        if ComprobanteExterno.todos.filter(
            solicitud=solicitud_previa, pk=comprobante_id
        ).exists():
            raise ConflictoVinculacionXubioError(
                "El comprobante cambió. Recargá el detalle.",
                codigo="REVISION_OBSOLETA",
            )
        raise ObjetoNoVisibleError

    vinculo = _vinculo_de_comprobante(comprobante)
    if vinculo is None:
        raise ValidacionVinculacionXubioError(
            "Este comprobante no tiene un vínculo técnico vigente con Xubio.",
            codigo="SIN_VINCULO_XUBIO",
        )

    doc_existente = respaldo_actual(comprobante, refrescar=True)
    if doc_existente is not None:
        return ResultadoReintentoPdfXubio(
            comprobante=comprobante,
            vinculo=vinculo,
            documento=doc_existente,
            ya_vinculado=True,
            codigo="PDF_YA_VINCULADO",
        )

    if diagnostico(solicitud_previa)["revision"] != revision_esperada:
        raise ConflictoVinculacionXubioError(
            "El trámite cambió. Recargá el detalle antes de reintentar la descarga.",
            codigo="REVISION_OBSOLETA",
        )

    cliente_activo, config = _resolver_cliente_y_config(cliente, exigir_emisor=False)
    if config.empresa_id and config.empresa_id != vinculo.empresa_xubio_id:
        raise XubioConfiguracionError(
            "El vínculo técnico pertenece a otra empresa de Xubio distinta de la configurada."
        )

    # Descarga externa fuera de la transacción SQL: únicamente GET /imprimirPDF + urlPdf.
    pdf_descargado = cliente_activo.descargar_pdf_comprobante(vinculo.transaccion_id)
    archivo_subido = SimpleUploadedFile(
        _nombre_archivo_pdf_xubio(comprobante.letra, comprobante.punto_venta, comprobante.numero),
        pdf_descargado.contenido,
        content_type="application/pdf",
    )
    archivo_validado = pdf_comprobante(archivo_subido)

    try:
        with operacion_documental() as escrituras:
            base = TramiteBase.objects.select_for_update().get(
                circuito="FACTURACION", numero_publico=numero_publico
            )
            solicitud = SolicitudFacturacion.objects.select_for_update().get(tramite_base=base)
            autorizar_registro(actor, numero_publico)
            previo = solicitud.comprobantes.select_for_update().filter(pk=comprobante.pk).first()
            if previo is None:
                ya_recuperado = _buscar_sucesor_pdf_ya_vinculado(solicitud, comprobante.pk)
                if ya_recuperado is not None:
                    actual, vinc_actual, doc_actual = ya_recuperado
                    return ResultadoReintentoPdfXubio(
                        comprobante=actual,
                        vinculo=vinc_actual,
                        documento=doc_actual,
                        ya_vinculado=True,
                        codigo="PDF_YA_VINCULADO",
                    )
                raise ConflictoVinculacionXubioError(
                    "El comprobante cambió. Recargá el detalle.",
                    codigo="REVISION_OBSOLETA",
                )

            vinculo_previo = (
                VinculoComprobanteXubio.objects.select_for_update()
                .filter(comprobante_id=previo.pk, vigente=True)
                .first()
            )
            if vinculo_previo is None:
                raise ConflictoVinculacionXubioError(
                    "El vínculo Xubio cambió. Recargá el detalle.",
                    codigo="REVISION_OBSOLETA",
                )

            doc_lock = respaldo_actual(previo, refrescar=True)
            if doc_lock is not None:
                return ResultadoReintentoPdfXubio(
                    comprobante=previo,
                    vinculo=vinculo_previo,
                    documento=doc_lock,
                    ya_vinculado=True,
                    codigo="PDF_YA_VINCULADO",
                )

            if diagnostico(solicitud)["revision"] != revision_esperada:
                raise ConflictoVinculacionXubioError(
                    "El trámite cambió. Recargá el detalle antes de reintentar la descarga.",
                    codigo="REVISION_OBSOLETA",
                )

            documento = incorporar(
                actor=actor,
                referencia=str(base.referencia),
                archivo=archivo_validado,
                tipo=TIPOS_DOCUMENTALES[previo.tipo],
                procedencia="EXTERNO_XUBIO",
                _escrituras=escrituras,
            )
            factura_vigente = solicitud.comprobantes.filter(tipo="FACTURA").first()
            VinculoComprobanteXubio.objects.filter(
                pk=vinculo_previo.pk, vigente=True
            ).update(vigente=False)
            ComprobanteExterno.objects.filter(pk=previo.pk).update(sustituido=True)
            nuevo = ComprobanteExterno.objects.create(
                solicitud=solicitud,
                tipo=previo.tipo,
                cuit_emisor=previo.cuit_emisor,
                letra=previo.letra,
                punto_venta=previo.punto_venta,
                numero=previo.numero,
                fecha_emision=previo.fecha_emision,
                importe=previo.importe,
                procedencia="EXTERNO_XUBIO",
                origen_aclaracion="",
                factura_origen=None if previo.tipo == "FACTURA" else factura_vigente,
                documento=documento,
                actor_id=actor.subject_id,
                reemplaza=previo,
                motivo_correccion=(
                    f"Recuperación de PDF desde Xubio (ID {vinculo_previo.transaccion_id})."
                ),
            )
            vinculo_nuevo = VinculoComprobanteXubio.objects.create(
                comprobante=nuevo,
                empresa_xubio_id=vinculo_previo.empresa_xubio_id,
                recurso_xubio=vinculo_previo.recurso_xubio,
                transaccion_id=vinculo_previo.transaccion_id,
                external_id=vinculo_previo.external_id,
                cae=vinculo_previo.cae,
                cae_vencimiento=vinculo_previo.cae_vencimiento,
                estado_pdf=VinculoComprobanteXubio.EstadoPdf.DESCARGADO,
                motivo_diferencia=vinculo_previo.motivo_diferencia,
                vigente=True,
                actor_id=actor.subject_id,
            )
            ItemLoteExportacionXubio.objects.filter(comprobante_id=previo.pk).update(
                comprobante=nuevo
            )
            if aceptar:
                revisar(
                    actor=actor,
                    documento_id=documento.pk,
                    resultado="ACEPTADO",
                    motivo=(
                        "Conformidad del documento de respaldo al recuperar el PDF desde Xubio."
                    ),
                    revision_esperada=0,
                )
            _avisar_factura(nuevo)
            return ResultadoReintentoPdfXubio(
                comprobante=nuevo,
                vinculo=vinculo_nuevo,
                documento=documento,
                ya_vinculado=False,
                codigo="DESCARGADO",
            )
    except ConflictoRevision as exc:
        raise ConflictoVinculacionXubioError(str(exc), codigo="REVISION_OBSOLETA") from exc
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
        if constraint in _CONSTRAINTS_CONFLICTO:
            raise ConflictoVinculacionXubioError(
                "El comprobante cambió concurrentemente. Recargá el detalle.",
                codigo="REVISION_OBSOLETA",
            ) from exc
        raise
