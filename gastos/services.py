"""Servicios de negocio para el módulo de gastos."""

import hashlib
from calendar import monthrange
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connection, transaction
from django.db.models import Q, Subquery
from django.utils import timezone

from comunes.models import Circuito, TramiteBase
from documentos.models import Documento, RevisionDocumento
from documentos.services import bloquear_serie
from gastos.auth import has_capability
from gastos.datos_transferencia import validar_datos_transferencia
from gastos.excepciones_deuda import (
    excepcion_deuda_vigente,
    excepciones_deuda_vigentes_en_lote,
)
from gastos.models import (
    CambioLimiteMoraGastos,
    CentroCosto,
    CierreGasto,
    ConfiguracionMoraGastos,
    DecisionGasto,
    EstadoSolicitud,
    PagoExterno,
    ParametroOperativo,
    RevisionDatosTransferencia,
    SolicitudGasto,
    SubsanacionGasto,
    TipoFlujoGasto,
)
from gastos.queries import compras_directas_con_deuda_documental, visible_expenses
from identidad.bloqueos_presentacion import (
    PermisoPresentacion,
    exigir_presentacion_habilitada,
    observar_mora,
    permiso_para_actor,
    registrar_cupo_agotado,
)
from identidad.services import Actor


class ExpenseError(Exception):
    """Excepción base para errores de negocio del módulo de gastos."""


class ExpenseNotFoundError(ExpenseError):
    """Solicitud no encontrada o no visible para el actor (HTTP 404)."""


class ExpensePermissionDeniedError(ExpenseError):
    """Actor no autorizado para decidir sobre la solicitud (HTTP 403)."""


class InvalidDecisionInputError(ExpenseError):
    """Acción, versión o motivo inválidos validados dentro del servicio (HTTP 400)."""


class InvalidSubsanacionInputError(ExpenseError):
    """Datos o versión inválidos al subsanar una solicitud observada (HTTP 400)."""


class InvalidCierreInputError(ExpenseError):
    """Observación, huella o versión inválidos al cerrar una solicitud (HTTP 400)."""


class ConcurrencyConflictError(ExpenseError):
    """Versión desactualizada de la solicitud (HTTP 409)."""


class InvalidTransitionError(ExpenseError):
    """Transición no permitida desde el estado actual en base de datos (HTTP 409)."""


class DeudaDocumentalBloqueoError(ExpenseError):
    """Lanzada cuando un solicitante supera el máximo permitido de trámites en mora documental."""

    def __init__(
        self,
        mensaje: str,
        solicitudes_en_mora: tuple[Any, ...] | list[Any] = (),
    ) -> None:
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.solicitudes_en_mora = tuple(solicitudes_en_mora)


TRANSICIONES_DECISION_GASTO: dict[str, dict[str, str]] = {
    EstadoSolicitud.PRESENTADA: {
        "aceptar": EstadoSolicitud.ACEPTADA,
        "observar": EstadoSolicitud.OBSERVADA,
        "postergar": EstadoSolicitud.POSTERGADA,
        "rechazar": EstadoSolicitud.RECHAZADA,
    },
    EstadoSolicitud.POSTERGADA: {
        "aceptar": EstadoSolicitud.ACEPTADA,
        "observar": EstadoSolicitud.OBSERVADA,
        "rechazar": EstadoSolicitud.RECHAZADA,
    },
    EstadoSolicitud.ACEPTADA: {"revertir": EstadoSolicitud.PRESENTADA},
    EstadoSolicitud.RECHAZADA: {"revertir": EstadoSolicitud.PRESENTADA},
}

ACCIONES_DECISION_GASTO = frozenset(
    accion for destinos in TRANSICIONES_DECISION_GASTO.values() for accion in destinos
)
ACCIONES_DECISION_CON_MOTIVO_OBLIGATORIO = frozenset(
    {"observar", "postergar", "rechazar", "revertir"}
)


def _reversion_bloqueada(solicitud: SolicitudGasto) -> bool:
    """Indica si un pago externo o un cierre persistidos impiden revertir la decisión.

    Es la única guarda de ambos hechos, compartida por la consulta y la escritura.
    """
    return SolicitudGasto.objects.filter(
        Q(pago_externo__isnull=False) | Q(cierre__isnull=False),
        pk=solicitud.pk,
    ).exists()


def can_decide_expense(
    actor: Any,
    expense: SolicitudGasto,
    action: str,
    *,
    ya_visible: bool = False,
    tiene_pago: bool | None = None,
    tiene_cierre: bool | None = None,
) -> bool:
    """Verifica si el actor puede ejecutar una acción de decisión sobre la solicitud.

    Garantías del contrato v1:
    - Consulta pura sin escrituras ni efectos secundarios en base de datos.
    - Actor ausente o acción desconocida retorna False.
    - Exige capacidad 'gastos.decidir'.
    - Exige que la solicitud sea visible para el actor según visible_expenses(actor).
    - Exige que el solicitante sea distinto del actor (prohibición de auto-decisión H2).
    - Exige que la transición solicitada sea válida desde el estado actual.
    - Para 'revertir', exige ACEPTADA o RECHAZADA y ausencia de pago externo y cierre.
    """
    if actor is None or not isinstance(action, str):
        return False

    if action not in TRANSICIONES_DECISION_GASTO.get(expense.estado, {}):
        return False

    if not has_capability(actor, "gastos.decidir"):
        return False

    # Prohibición provisional de auto-decisión de demo (H2)
    if expense.solicitante_id == actor.subject_id:
        return False

    # Comprobación de visibilidad efectiva
    if not ya_visible and not visible_expenses(actor).filter(pk=expense.pk).exists():
        return False

    if action != "revertir":
        return True
    if tiene_pago is not None and tiene_cierre is not None:
        return not (tiene_pago or tiene_cierre)
    return not _reversion_bloqueada(expense)


def _validar_version_entera(expected_version: Any, exc_cls: type[ExpenseError]) -> int:
    """Valida que expected_version sea un entero no negativo sin truncar ni aceptar bool."""
    if isinstance(expected_version, bool) or expected_version is None:
        raise exc_cls("La versión esperada debe ser un entero no negativo.")

    if isinstance(expected_version, str):
        val = expected_version.strip()
        if not (val.isascii() and val.isdigit()):
            raise exc_cls("La versión esperada debe ser un entero no negativo.")
        try:
            return int(val)
        except ValueError:
            raise exc_cls("La versión esperada debe ser un entero no negativo.") from None
    if isinstance(expected_version, int) and not isinstance(expected_version, bool):
        if expected_version < 0:
            raise exc_cls("La versión esperada debe ser un entero no negativo.")
        return expected_version
    raise exc_cls("La versión esperada debe ser un entero no negativo.")


def validate_decision_content(
    *,
    action: Any,
    expected_version: Any,
    motivo: Any,
) -> tuple[str, int, str]:
    """Valida acción, versión y motivo dentro del servicio tras verificar acceso."""
    if not isinstance(action, str) or action not in ACCIONES_DECISION_GASTO:
        raise InvalidDecisionInputError(f"Acción de decisión desconocida: '{action}'.")

    version_int = _validar_version_entera(expected_version, InvalidDecisionInputError)

    motivo_raw = str(motivo) if motivo is not None else ""
    if "\x00" in motivo_raw:
        raise InvalidDecisionInputError("El motivo no puede contener caracteres nulos (NUL).")

    motivo_limpio = motivo_raw.strip()
    if action in ACCIONES_DECISION_CON_MOTIVO_OBLIGATORIO and not motivo_limpio:
        raise InvalidDecisionInputError(
            f"El motivo es obligatorio para la acción '{action}' y no puede contener sólo espacios."
        )

    return action, version_int, motivo_limpio


@transaction.atomic
def decide_expense(
    *,
    actor: Any,
    solicitud_id: int,
    action: Any,
    expected_version: Any,
    motivo: Any,
) -> SolicitudGasto:
    """Ejecuta la decisión de gasto de forma atómica bajo la secuencia definitiva:

    1. Inicio de transacción y bloqueo de la solicitud visible (404 si es ajena o inexistente).
    2. Comprobación de capacidad y prohibición de decisión propia (403).
    3. Validación de acción, versión y motivo dentro del servicio (400).
    4. Comprobación de versión, transición y, al revertir, ausencia de pago o cierre (409).
    5. Escritura conjunta de estado, versión y evento; aviso sólo si no es reversión.
    """
    if actor is None:
        raise ExpensePermissionDeniedError("Se requiere un actor autenticado.")

    # 1. Obtener y bloquear exclusivamente sobre visible_expenses(actor)
    solicitud = (
        visible_expenses(actor)
        .select_for_update()
        .filter(pk=solicitud_id)
        .first()
    )
    if solicitud is None:
        # Objeto ajeno o inexistente: 404 estricto (precede a validación de contenido)
        raise ExpenseNotFoundError(f"Solicitud #{solicitud_id} no visible o inexistente.")

    # 2. Comprobar capacidad gastos.decidir y solicitante != actor
    if not has_capability(actor, "gastos.decidir"):
        # Visible sin permiso: 403 (precede a validación de contenido)
        raise ExpensePermissionDeniedError("El actor no posee la capacidad 'gastos.decidir'.")

    if solicitud.solicitante_id == actor.subject_id:
        # Intento de decisión sobre gasto propio: 403 (precede a validación de contenido)
        raise ExpensePermissionDeniedError(
            "No está permitido decidir sobre una solicitud propia (H2)."
        )

    # 3. Validación de acción, versión y motivo dentro del servicio tras accesos
    valid_action, valid_version, valid_motivo = validate_decision_content(
        action=action,
        expected_version=expected_version,
        motivo=motivo,
    )

    # 4. Comprobación de versión vigente sobre la fila bloqueada
    if solicitud.version != valid_version:
        raise ConcurrencyConflictError(
            f"Conflicto de concurrencia: versión esperada {valid_version}, "
            f"actual en BD {solicitud.version}."
        )

    # 5. Transición permitida y, al revertir, ausencia de pago externo o cierre
    destinos = TRANSICIONES_DECISION_GASTO.get(solicitud.estado, {})
    if valid_action not in destinos:
        raise InvalidTransitionError(
            f"Transición '{valid_action}' no permitida desde estado actual '{solicitud.estado}'."
        )
    if valid_action == "revertir" and _reversion_bloqueada(solicitud):
        raise InvalidTransitionError(
            "No se puede revertir una decisión con pago externo o cierre persistidos."
        )

    # 6. Escritura conjunta atómica de estado, versión y evento
    nuevo_estado = destinos[valid_action]
    estado_anterior = solicitud.estado

    solicitud.estado = nuevo_estado
    solicitud.version += 1
    solicitud.save(update_fields=["estado", "version"])

    decision = DecisionGasto.objects.create(
        solicitud=solicitud,
        autor_id=actor.subject_id,
        motivo=valid_motivo,
        estado_anterior=estado_anterior,
        estado_resultante=nuevo_estado,
    )

    if not decision.es_reversion:
        from avisos.services import programar_aviso_decision_gasto

        programar_aviso_decision_gasto(decision.pk)

    return solicitud


def _reservar_numero_solicitud_gasto() -> int:
    """Reserva un número libre y avanza la secuencia propia de gastos.

    PostgreSQL entrega valores únicos por transacción concurrente. Si la
    secuencia quedó detrás de números históricos cargados explícitamente, se
    descarta el valor ocupado y se solicita el siguiente; nunca se reutiliza una
    cabecera huérfana.
    """
    with connection.cursor() as cursor:
        while True:
            cursor.execute(
                "SELECT nextval(pg_get_serial_sequence('gastos_solicitudgasto', 'id'))"
            )
            numero = cursor.fetchone()[0]
            ocupado = SolicitudGasto.objects.filter(pk=numero).exists() or (
                TramiteBase.objects.filter(
                    circuito=Circuito.GASTO, numero_publico=numero
                ).exists()
            )
            if not ocupado:
                return numero


MAX_TRAMITES_MORA_PERMITIDOS = ConfiguracionMoraGastos.LIMITE_PREDETERMINADO


def limite_mora_gastos() -> int:
    """Devuelve el máximo vigente de trámites vencidos permitidos en Gastos."""
    valor = (
        ConfiguracionMoraGastos.objects.filter(pk=1)
        .values_list("max_tramites_vencidos", flat=True)
        .first()
    )
    return MAX_TRAMITES_MORA_PERMITIDOS if valor is None else valor


@transaction.atomic
def cambiar_limite_mora_gastos(actor: Any, limite: int) -> None:
    """Actualiza el límite de trámites vencidos de Gastos y registra auditoría si cambia."""
    if not has_capability(actor, "gestion.configurar"):
        raise PermissionDenied("No posee permisos para configurar bloqueos.")
    if type(limite) is not int or not 0 <= limite <= 2_147_483_647:
        raise ValidationError("Ingresá un número entero mayor o igual a 0.")
    configuracion, _ = ConfiguracionMoraGastos.objects.select_for_update().get_or_create(pk=1)
    anterior = configuracion.max_tramites_vencidos
    if anterior != limite:
        configuracion.max_tramites_vencidos = limite
        configuracion.save(update_fields=["max_tramites_vencidos"])
        CambioLimiteMoraGastos.objects.create(
            autor_id=actor.subject_id,
            anterior=anterior,
            nuevo=limite,
        )


@dataclass(frozen=True)
class TramiteDeudaDocumentalDTO:
    """Detalle de una solicitud en seguimiento por deuda documental."""

    solicitud: SolicitudGasto
    fecha_pago: date
    fecha_vencimiento: date
    dias_transcurridos: int
    en_mora: bool
    factura_para_corregir: bool

    @property
    def solicitud_id(self) -> int:
        return self.solicitud.pk

    @property
    def concepto(self) -> str:
        return self.solicitud.concepto


@dataclass(frozen=True)
class ResumenDeudaDocumentalDTO:
    """Consolidado de deudas documentales para un solicitante."""

    solicitudes_pendientes: tuple[TramiteDeudaDocumentalDTO, ...] = ()
    solicitudes_en_mora: tuple[TramiteDeudaDocumentalDTO, ...] = ()
    max_mora_permitida: int = MAX_TRAMITES_MORA_PERMITIDOS
    excepcion_urgencia_hasta: datetime | None = None
    mora_computable: tuple[TramiteDeudaDocumentalDTO, ...] | None = None
    cupo_restante: int = 0
    motivo_habilitacion_anterior: str = ""

    @property
    def total_pendientes(self) -> int:
        return len(self.solicitudes_pendientes)

    @property
    def total_en_mora(self) -> int:
        return len(self.solicitudes_en_mora)

    @property
    def tiene_deuda(self) -> bool:
        return len(self.solicitudes_pendientes) > 0

    @property
    def en_mora_para_bloqueo(self) -> tuple[TramiteDeudaDocumentalDTO, ...]:
        if self.mora_computable is None:
            return self.solicitudes_en_mora
        return self.mora_computable

    @property
    def tiene_bloqueo(self) -> bool:
        return (
            len(self.en_mora_para_bloqueo) > self.max_mora_permitida
            and self.excepcion_urgencia_hasta is None
            and not self.cupo_restante
        )

    @property
    def motivo_bloqueo(self) -> str | None:
        if not self.tiene_bloqueo:
            return None
        return _formatear_motivo_bloqueo_gastos(
            len(self.en_mora_para_bloqueo), self.max_mora_permitida
        )


def _formatear_motivo_bloqueo_gastos(cantidad_en_mora: int, limite: int) -> str:
    return (
        f"El solicitante registra {cantidad_en_mora} trámites con rendición de "
        f"factura definitiva vencida (límite permitido: {limite}). "
        "Debe regularizar los comprobantes pendientes antes de presentar nuevas solicitudes."
    )


@dataclass(frozen=True)
class DeudaDocumentalTitularDTO:
    """Rendiciones pendientes de la cuenta titular de las solicitudes."""

    titular_id: int
    nombre: str
    tramites: tuple[TramiteDeudaDocumentalDTO, ...]

    @property
    def total_vencidas(self) -> int:
        return sum(tramite.en_mora for tramite in self.tramites)


def _vencimiento_factura_definitiva(fecha_pago: date) -> date:
    vencimiento = fecha_pago + timedelta(days=settings.GASTOS_RENDICION_DIAS_GRACIA)
    ultimo_dia = monthrange(fecha_pago.year, fecha_pago.month)[1]
    if fecha_pago.day > ultimo_dia - settings.GASTOS_RENDICION_ULTIMOS_DIAS_MES:
        inicio_mes_siguiente = fecha_pago.replace(day=ultimo_dia) + timedelta(days=1)
        vencimiento_fin_de_mes = inicio_mes_siguiente.replace(
            day=settings.GASTOS_RENDICION_DIA_MES_SIGUIENTE
        )
        vencimiento = max(vencimiento, vencimiento_fin_de_mes)
    return vencimiento


def _tramite_deuda_documental(
    solicitud: SolicitudGasto, fecha_actual: date
) -> TramiteDeudaDocumentalDTO:
    fecha_pago = solicitud.pago_externo.fecha_pago
    vencimiento = _vencimiento_factura_definitiva(fecha_pago)
    return TramiteDeudaDocumentalDTO(
        solicitud=solicitud,
        fecha_pago=fecha_pago,
        fecha_vencimiento=vencimiento,
        dias_transcurridos=max(0, (fecha_actual - fecha_pago).days),
        en_mora=fecha_actual > vencimiento,
        factura_para_corregir=solicitud.factura_para_corregir,
    )


def verificar_deuda_documental_solicitante(
    actor: Any,
    *,
    fecha_referencia: date | None = None,
    permiso: PermisoPresentacion | None = None,
    registrar: bool = False,
    limite_mora: int | None = None,
) -> ResumenDeudaDocumentalDTO:
    """Evalúa los vencimientos de rendición del titular según GAST-R07."""
    user_id = (
        getattr(actor, "subject_id", None)
        or getattr(actor, "pk", None)
        or getattr(actor, "id", None)
    )
    if user_id is None:
        return ResumenDeudaDocumentalDTO()

    fecha_actual = fecha_referencia if fecha_referencia is not None else timezone.localdate()

    solicitudes_qs = (
        compras_directas_con_deuda_documental()
        .filter(solicitante_id=user_id)
        .select_related("pago_externo", "tramite_base")
        .order_by("pago_externo__fecha_pago", "pk")
    )
    if limite_mora is None:
        solicitudes_qs = solicitudes_qs.annotate(
            limite_mora_vigente=Subquery(
                ConfiguracionMoraGastos.objects.filter(pk=1).values("max_tramites_vencidos")[:1]
            )
        )
    solicitudes = list(solicitudes_qs)

    pendientes: list[TramiteDeudaDocumentalDTO] = []
    en_mora: list[TramiteDeudaDocumentalDTO] = []

    for solicitud in solicitudes:
        item = _tramite_deuda_documental(solicitud, fecha_actual)
        pendientes.append(item)
        if item.en_mora:
            en_mora.append(item)

    if limite_mora is not None:
        limite = limite_mora
    elif solicitudes:
        valor_config = solicitudes[0].limite_mora_vigente
        limite = MAX_TRAMITES_MORA_PERMITIDOS if valor_config is None else valor_config
    else:
        # Sin solicitudes pendientes no se emite una consulta extra a ConfiguracionMoraGastos
        # para preservar el presupuesto de 1 query; no afecta al bloqueo (tiene_bloqueo=False).
        limite = MAX_TRAMITES_MORA_PERMITIDOS

    supera_limite = len(en_mora) > limite
    if permiso is None and not registrar and not supera_limite:
        return ResumenDeudaDocumentalDTO(
            solicitudes_pendientes=tuple(pendientes),
            solicitudes_en_mora=tuple(en_mora),
            max_mora_permitida=limite,
        )
    if permiso is None:
        permiso = permiso_para_actor(Actor(user_id, frozenset()), Circuito.GASTO)
    excepcion = excepcion_deuda_vigente(user_id) if supera_limite else None
    computables = tuple(
        item for item in en_mora
        if permiso.perdon_desde is None
        or item.solicitud.tramite_base.creado_en > permiso.perdon_desde
    )
    resumen = ResumenDeudaDocumentalDTO(
        solicitudes_pendientes=tuple(pendientes),
        solicitudes_en_mora=tuple(en_mora),
        max_mora_permitida=limite,
        excepcion_urgencia_hasta=excepcion.vence_en if excepcion else None,
        mora_computable=computables,
        cupo_restante=permiso.cupo_restante,
        motivo_habilitacion_anterior=permiso.motivo_habilitacion_anterior,
    )
    if registrar:
        observar_mora(
            actor, Circuito.GASTO, permiso, resumen.motivo_bloqueo,
            lambda vigente: verificar_deuda_documental_solicitante(
                actor,
                fecha_referencia=fecha_referencia,
                permiso=vigente,
                limite_mora=limite,
            ).motivo_bloqueo,
        )
    return resumen


def evaluar_mora_gastos_en_lote(
    permisos_por_titular: Mapping[int, PermisoPresentacion],
    *,
    fecha_referencia: date | None = None,
    limite_mora: int | None = None,
) -> dict[int, tuple[str | None, datetime | None]]:
    """Evalúa mora documental y excepciones vigentes de múltiples titulares en O(1) consultas."""
    if not permisos_por_titular:
        return {}
    limite = limite_mora if limite_mora is not None else limite_mora_gastos()
    fecha_actual = fecha_referencia if fecha_referencia is not None else timezone.localdate()
    titulares_ids = list(permisos_por_titular.keys())

    filas = (
        compras_directas_con_deuda_documental()
        .filter(solicitante_id__in=titulares_ids)
        .values_list("solicitante_id", "pago_externo__fecha_pago", "tramite_base__creado_en")
    )
    total_en_mora: dict[int, int] = {}
    computables: dict[int, int] = {}
    for solicitante_id, fecha_pago, creado_en in filas:
        if fecha_actual > _vencimiento_factura_definitiva(fecha_pago):
            total_en_mora[solicitante_id] = total_en_mora.get(solicitante_id, 0) + 1
            permiso = permisos_por_titular[solicitante_id]
            if permiso.perdon_desde is None or creado_en > permiso.perdon_desde:
                computables[solicitante_id] = computables.get(solicitante_id, 0) + 1

    superan_limite = [
        titular_id for titular_id in titulares_ids if total_en_mora.get(titular_id, 0) > limite
    ]
    excepciones = excepciones_deuda_vigentes_en_lote(superan_limite)

    resultado: dict[int, tuple[str | None, datetime | None]] = {}
    for titular_id, permiso in permisos_por_titular.items():
        excepcion_hasta = excepciones.get(titular_id)
        en_mora_comp = computables.get(titular_id, 0)
        tiene_bloqueo = (
            en_mora_comp > limite and excepcion_hasta is None and not permiso.cupo_restante
        )
        motivo = (
            _formatear_motivo_bloqueo_gastos(en_mora_comp, limite) if tiene_bloqueo else None
        )
        resultado[titular_id] = (motivo, excepcion_hasta)
    return resultado


def obtener_deuda_documental_por_titular(
    *, fecha_referencia: date | None = None
) -> tuple[DeudaDocumentalTitularDTO, ...]:
    """Proyección para la consulta global, ordenada por el primer vencimiento."""
    fecha_actual = fecha_referencia if fecha_referencia is not None else timezone.localdate()
    solicitudes = compras_directas_con_deuda_documental().select_related(
        "solicitante", "pago_externo"
    )
    tramites_ordenados = sorted(
        (_tramite_deuda_documental(solicitud, fecha_actual) for solicitud in solicitudes),
        key=lambda tramite: (tramite.fecha_vencimiento, tramite.solicitud_id),
    )
    por_titular: dict[int, list[TramiteDeudaDocumentalDTO]] = {}
    for tramite in tramites_ordenados:
        por_titular.setdefault(tramite.solicitud.solicitante_id, []).append(tramite)

    titulares = []
    for titular_id, tramites in por_titular.items():
        solicitante = tramites[0].solicitud.solicitante
        titulares.append(
            DeudaDocumentalTitularDTO(
                titular_id=titular_id,
                nombre=solicitante.get_full_name().strip() or solicitante.get_username(),
                tramites=tuple(tramites),
            )
        )
    return tuple(titulares)


def _validar_monto_estimado_solicitud(monto_estimado: Any) -> Decimal:
    """Valida que monto_estimado sea un Decimal finito en [0.01, 9999999999.99]."""
    if isinstance(monto_estimado, bool) or monto_estimado is None:
        raise ValidationError(
            {"monto_estimado": ["El importe estimado debe ser un monto positivo en ARS."]}
        )
    if isinstance(monto_estimado, Decimal):
        monto = monto_estimado
    elif isinstance(monto_estimado, (int, float)):
        try:
            monto = Decimal(str(monto_estimado))
        except (InvalidOperation, ValueError) as exc:
            raise ValidationError(
                {"monto_estimado": ["El importe estimado debe ser un monto válido en ARS."]}
            ) from exc
    elif isinstance(monto_estimado, str):
        texto = monto_estimado.strip()
        if not texto:
            raise ValidationError(
                {"monto_estimado": ["El importe estimado debe ser un monto positivo en ARS."]}
            )
        try:
            monto = Decimal(texto)
        except (InvalidOperation, ValueError) as exc:
            raise ValidationError(
                {"monto_estimado": ["El importe estimado debe ser un monto válido en ARS."]}
            ) from exc
    else:
        raise ValidationError(
            {"monto_estimado": ["El importe estimado debe ser un monto válido en ARS."]}
        )

    if not monto.is_finite() or monto <= Decimal("0") or monto < Decimal("0.01"):
        raise ValidationError(
            {"monto_estimado": ["El importe estimado debe ser un monto positivo en ARS."]}
        )
    exponent = monto.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        raise ValidationError(
            {"monto_estimado": ["El importe estimado debe ser positivo con hasta dos decimales."]}
        )
    if monto > MAX_PARAMETRO_DECIMAL:
        raise ValidationError(
            {"monto_estimado": ["El importe estimado excede el máximo permitido."]}
        )
    return monto.quantize(Decimal("0.01"))


def crear_solicitud_gasto(
    *,
    actor: Any,
    concepto: str,
    monto_estimado: Any,
    unidad_requirente: str = "",
    tipo_flujo: str = TipoFlujoGasto.COMPRA_DIRECTA,
    centro_costo: Any = None,
    datos_transferencia: Mapping[str, Any] | None = None,
    origen_proveedor_frecuente: bool = False,
    fecha_referencia: date | None = None,
    datos_formulario=None, archivos_formulario=None, _escrituras=None,
) -> SolicitudGasto:
    """Crea cabecera y solicitud juntas con valores fijados por el servidor.

    La capacidad se revalida dentro del servicio, el número público se reserva
    con la secuencia de PostgreSQL. Admite la especificación de la modalidad
    operativa (tipo_flujo) y la imputación a un centro de costo del catálogo.
    Si se selecciona un centro de costo y no se ingresó texto libre en la
    transferencia, el nombre del centro se sincroniza automáticamente en la
    revisión de datos de transferencia.
    Aplica control determinista de mora documental (GAST-R07) para compras directas.
    """
    if not has_capability(actor, "gastos.presentar"):
        raise PermissionDenied("El actor no posee la capacidad 'gastos.presentar'.")

    monto_validado = _validar_monto_estimado_solicitud(monto_estimado)

    from gastos.forms import SolicitudGastoForm

    entrada = datos_formulario.copy() if datos_formulario is not None else {}
    entrada.update(
        concepto=concepto,
        monto_estimado=monto_validado,
        unidad_requirente=unidad_requirente,
        tipo_flujo=tipo_flujo,
        centro_costo=getattr(centro_costo, "pk", centro_costo) or "",
    )
    formulario = SolicitudGastoForm(entrada, archivos_formulario)
    if formulario.config_revision:
        if not formulario.is_valid():
            raise ValidationError({k: list(v) for k, v in formulario.errors.items()})

    with transaction.atomic():
        permiso = exigir_presentacion_habilitada(actor, Circuito.GASTO)
        resumen_deuda = verificar_deuda_documental_solicitante(
            actor, fecha_referencia=fecha_referencia, permiso=permiso, registrar=True,
        )
        motivo = permiso.mensaje_bloqueo_automatico(resumen_deuda.motivo_bloqueo)
        if motivo is None:
            solicitud = _guardar_solicitud_gasto(
                actor=actor, concepto=concepto, monto_estimado=monto_validado,
                unidad_requirente=unidad_requirente, tipo_flujo=tipo_flujo,
                centro_costo=centro_costo, datos_transferencia=datos_transferencia,
                origen_proveedor_frecuente=origen_proveedor_frecuente,
                formulario=formulario, escrituras=_escrituras,
            )
            if permiso.cupo_restante == 1:
                registrar_cupo_agotado(actor, solicitud.tramite_base, permiso)
                verificar_deuda_documental_solicitante(
                    actor, fecha_referencia=fecha_referencia, registrar=True,
                )
            return solicitud

    # El rechazo no revierte la observación cuando el servicio se llama directamente.
    raise DeudaDocumentalBloqueoError(
        motivo, solicitudes_en_mora=resumen_deuda.en_mora_para_bloqueo,
    )


def _guardar_solicitud_gasto(
    *, actor, concepto, monto_estimado, unidad_requirente, tipo_flujo,
    centro_costo, datos_transferencia, origen_proveedor_frecuente,
    formulario, escrituras,
) -> SolicitudGasto:
    from gestion.formularios import guardar_respuesta

    if tipo_flujo not in TipoFlujoGasto.values:
        tipo_flujo = TipoFlujoGasto.COMPRA_DIRECTA

    centro_costo_obj = None
    if isinstance(centro_costo, CentroCosto):
        centro_costo_obj = centro_costo
    elif isinstance(centro_costo, int):
        centro_costo_obj = CentroCosto.objects.filter(pk=centro_costo).first()

    # Sincronización automática de Centro de Costo (GAST-R02)
    tiene_otros_campos = (
        isinstance(datos_transferencia, Mapping)
        and any(
            bool((datos_transferencia.get(k) or "").strip())
            for k in ("titular_nombre", "identificacion", "cbu_alias", "correo_comprobante")
        )
    )
    if (
        centro_costo_obj is not None
        and tiene_otros_campos
        and not (datos_transferencia.get("centro_costo") or "").strip()
    ):
        datos_transferencia = dict(datos_transferencia)
        datos_transferencia["centro_costo"] = centro_costo_obj.nombre

    datos_validos = validar_datos_transferencia(datos_transferencia)

    numero = _reservar_numero_solicitud_gasto()
    base = TramiteBase.objects.create(
        circuito=Circuito.GASTO,
        numero_publico=numero,
        solicitante_actor_id=str(actor.subject_id),
        centro_costo_codigo=centro_costo_obj.codigo[:50] if centro_costo_obj else None,
    )
    solicitud = SolicitudGasto.objects.create(
        pk=numero,
        tramite_base=base,
        concepto=concepto,
        monto_estimado=monto_estimado,
        unidad_requirente=unidad_requirente,
        solicitante_id=actor.subject_id,
        tipo_flujo=tipo_flujo,
        centro_costo=centro_costo_obj,
        estado=EstadoSolicitud.PRESENTADA,
        version=0,
    )
    if datos_validos is not None:
        RevisionDatosTransferencia.objects.create(
            solicitud=solicitud,
            numero_revision=1,
            actor_id=actor.subject_id,
            origen_proveedor_frecuente=bool(origen_proveedor_frecuente),
            **datos_validos,
        )
    guardar_respuesta(actor=actor, tramite=base, form=formulario, escrituras=escrituras)

    from avisos.services import programar_aviso_nueva_solicitud

    programar_aviso_nueva_solicitud(solicitud.pk)
    return solicitud


CLAVE_PARAMETRO_ATP_BASE = "ATP_BASE_IMPONIBLE"
VALOR_DEFECTO_ATP_BASE = Decimal("90000.00")
MIN_PARAMETRO_DECIMAL = Decimal("0.00")
MAX_PARAMETRO_DECIMAL = Decimal("9999999999.99")


def obtener_parametro_decimal(clave: str, default: Decimal) -> Decimal:
    """Recupera un parámetro decimal de base de datos con fallback determinista en código.

    Garantiza que sobre bases vacías o en ejecuciones de prueba (como muestra_entrega)
    sin filas en ParametroOperativo no se produzcan excepciones ni se altere el hash.
    """
    try:
        valor = (
            ParametroOperativo.objects.filter(clave=clave)
            .values_list("valor_decimal", flat=True)
            .first()
        )
        if valor is not None:
            return Decimal(str(valor))
    except (DatabaseError, InvalidOperation, TypeError, ValueError):
        pass
    return default


def obtener_base_imponible_atp() -> Decimal:
    """Devuelve la base imponible vigente para retenciones de ATP provincial."""
    return obtener_parametro_decimal(CLAVE_PARAMETRO_ATP_BASE, VALOR_DEFECTO_ATP_BASE)


def _validar_actor_parametros(actor: Any) -> Any:
    """Exige un actor autorizado para modificar parámetros operativos de Gastos."""
    if actor is None or not (
        has_capability(actor, "gastos.decidir")
        or has_capability(actor, "gastos.registrar_pago")
        or has_capability(actor, "gestion.configurar")
    ):
        raise PermissionDenied(
            "El actor no posee permisos para modificar parámetros operativos de gastos."
        )
    return actor


def _validar_valor_parametro_decimal(valor: Any) -> Decimal:
    """Valida que el parámetro decimal sea finito y esté en [0.00, 9999999999.99]."""
    if not isinstance(valor, Decimal) or not valor.is_finite():
        raise ValidationError("El valor del parámetro debe ser un número decimal finito.")
    if valor < MIN_PARAMETRO_DECIMAL or valor > MAX_PARAMETRO_DECIMAL:
        raise ValidationError(
            "El valor del parámetro debe estar entre 0,00 y 9.999.999.999,99."
        )
    return valor


@transaction.atomic
def actualizar_parametro_decimal(
    *,
    clave: str,
    valor: Decimal,
    actor: Any = None,
    descripcion: str = "",
) -> ParametroOperativo:
    """Crea o actualiza un parámetro decimal operativo validando permiso y rango."""
    _validar_actor_parametros(actor)
    valor_validado = _validar_valor_parametro_decimal(valor)
    user_id = getattr(actor, "subject_id", None) or getattr(actor, "pk", None)
    param, _ = ParametroOperativo.objects.update_or_create(
        clave=clave,
        defaults={
            "valor_decimal": valor_validado,
            "descripcion": descripcion,
            "modificado_por_id": user_id,
        },
    )
    return param


@transaction.atomic
def actualizar_base_imponible_atp(
    *,
    base_imponible: Decimal,
    actor: Any,
) -> ParametroOperativo:
    """Actualiza de forma atómica la base imponible vigente de retención ATP."""
    return actualizar_parametro_decimal(
        clave=CLAVE_PARAMETRO_ATP_BASE,
        valor=base_imponible,
        actor=actor,
        descripcion="Base imponible mínima sujeta a retención ATP",
    )


def puede_corregir_solicitud(actor: Any, solicitud: SolicitudGasto | None) -> bool:
    """Indica si el titular efectivo puede corregir y reenviar una solicitud observada."""
    if actor is None or solicitud is None:
        return False
    if solicitud.solicitante_id != actor.subject_id:
        return False
    if not has_capability(actor, "gastos.presentar"):
        return False
    if solicitud.estado != EstadoSolicitud.OBSERVADA:
        return False
    if PagoExterno.objects.filter(solicitud_id=solicitud.pk).exists():
        return False
    return visible_expenses(actor).filter(pk=solicitud.pk).exists()


def _validar_centro_costo_subsanacion(
    centro_costo: Any,
    centro_actual_id: int | None,
) -> CentroCosto | None:
    """Valida que el centro de costo sea None, activo o el ya asignado a la solicitud."""
    if centro_costo is None or centro_costo == "":
        return None
    if isinstance(centro_costo, CentroCosto):
        obj = centro_costo
    else:
        try:
            cc_id = int(str(centro_costo).strip())
        except (TypeError, ValueError) as exc:
            raise InvalidSubsanacionInputError("El centro de costo indicado no es válido.") from exc
        obj = CentroCosto.objects.filter(pk=cc_id).first()
        if obj is None:
            raise InvalidSubsanacionInputError("El centro de costo seleccionado no existe.")
    if not obj.activo and obj.pk != centro_actual_id:
        raise InvalidSubsanacionInputError(
            "El centro de costo seleccionado se encuentra inactivo."
        )
    return obj


@transaction.atomic
def corregir_solicitud_gasto(
    *,
    actor: Any,
    solicitud_id: int,
    expected_version: Any,
    concepto: Any,
    monto_estimado: Any,
    centro_costo: Any = None,
) -> SolicitudGasto:
    """Subsanación atómica por el titular de una solicitud observada.

    Orden de guardas:
    1. Actor autenticado y visibilidad (404 si ajena/inexistente).
    2. Titularidad efectiva y capacidad 'gastos.presentar' (403).
    3. Estado OBSERVADA, ausencia de PagoExterno y última decisión OBSERVADA sin subsanar (409).
    4. Validación de versión y campos editables (400).
    5. Control de concurrencia optimista por versión (409).
    6. Actualización de SolicitudGasto, TramiteBase y creación de SubsanacionGasto.
    """
    if actor is None:
        raise ExpensePermissionDeniedError("Se requiere un actor autenticado.")

    solicitud = (
        visible_expenses(actor)
        .select_for_update()
        .filter(pk=solicitud_id)
        .first()
    )
    if solicitud is None:
        raise ExpenseNotFoundError(f"Solicitud #{solicitud_id} no visible o inexistente.")

    if solicitud.solicitante_id != actor.subject_id:
        raise ExpensePermissionDeniedError(
            "Solo el titular de la solicitud puede corregirla."
        )
    if not has_capability(actor, "gastos.presentar"):
        raise ExpensePermissionDeniedError(
            "El actor no posee la capacidad 'gastos.presentar'."
        )

    if solicitud.estado != EstadoSolicitud.OBSERVADA:
        raise InvalidTransitionError(
            f"Solo se pueden corregir solicitudes observadas (estado actual: '{solicitud.estado}')."
        )
    if PagoExterno.objects.filter(solicitud_id=solicitud.pk).exists():
        raise InvalidTransitionError(
            "No se puede corregir una solicitud que ya registra un pago externo."
        )

    ultima_decision = solicitud.decisiones.order_by("-fecha", "-id").first()
    if (
        ultima_decision is None
        or ultima_decision.solicitud_id != solicitud.pk
        or ultima_decision.estado_resultante != EstadoSolicitud.OBSERVADA
        or SubsanacionGasto.objects.filter(decision_observacion=ultima_decision).exists()
    ):
        raise InvalidTransitionError(
            "No existe una observación vigente pendiente de subsanar para esta solicitud."
        )

    version_int = _validar_version_entera(expected_version, InvalidSubsanacionInputError)

    concepto_raw = "" if concepto is None else str(concepto)
    if "\x00" in concepto_raw:
        raise InvalidSubsanacionInputError("El concepto no puede contener caracteres nulos.")
    concepto_limpio = concepto_raw.strip()
    if not concepto_limpio:
        raise InvalidSubsanacionInputError("El concepto o justificación es obligatorio.")
    if len(concepto_limpio) > 255:
        raise InvalidSubsanacionInputError("El concepto no puede superar los 255 caracteres.")

    if isinstance(monto_estimado, bool) or monto_estimado is None:
        raise InvalidSubsanacionInputError("El importe estimado debe ser un monto positivo en ARS.")
    try:
        monto_dec = Decimal(str(monto_estimado).strip())
    except (InvalidOperation, ValueError) as exc:
        raise InvalidSubsanacionInputError(
            "El importe estimado debe ser un monto válido en ARS."
        ) from exc
    if not monto_dec.is_finite() or monto_dec <= Decimal("0") or monto_dec.as_tuple().exponent < -2:
        raise InvalidSubsanacionInputError(
            "El importe estimado debe ser positivo con hasta dos decimales."
        )
    if monto_dec > Decimal("9999999999.99"):
        raise InvalidSubsanacionInputError("El importe estimado excede el máximo permitido.")

    centro_nuevo = _validar_centro_costo_subsanacion(centro_costo, solicitud.centro_costo_id)

    if solicitud.version != version_int:
        raise ConcurrencyConflictError(
            f"Conflicto de concurrencia: versión esperada {version_int}, "
            f"actual en BD {solicitud.version}."
        )

    concepto_anterior = solicitud.concepto
    monto_anterior = solicitud.monto_estimado
    centro_anterior = solicitud.centro_costo

    solicitud.concepto = concepto_limpio
    solicitud.monto_estimado = monto_dec.quantize(Decimal("0.01"))
    solicitud.centro_costo = centro_nuevo
    solicitud.estado = EstadoSolicitud.PRESENTADA
    solicitud.version += 1
    solicitud.save(
        update_fields=["concepto", "monto_estimado", "centro_costo", "estado", "version"]
    )

    tramite_base = solicitud.tramite_base
    nuevo_codigo = centro_nuevo.codigo[:50] if centro_nuevo else None
    if tramite_base.centro_costo_codigo != nuevo_codigo:
        tramite_base.centro_costo_codigo = nuevo_codigo
        tramite_base.save(update_fields=["centro_costo_codigo"])

    SubsanacionGasto.objects.create(
        solicitud=solicitud,
        decision_observacion=ultima_decision,
        autor_id=actor.subject_id,
        concepto_anterior=concepto_anterior,
        concepto_nuevo=solicitud.concepto,
        monto_anterior=monto_anterior,
        monto_nuevo=solicitud.monto_estimado,
        centro_costo_anterior=centro_anterior,
        centro_costo_nuevo=centro_nuevo,
        estado_anterior=EstadoSolicitud.OBSERVADA,
        estado_resultante=EstadoSolicitud.PRESENTADA,
    )
    return solicitud


@dataclass(frozen=True, slots=True)
class PendienteCierreDTO:
    """Pendiente objetivo que impide cerrar administrativamente una solicitud."""

    codigo: str
    mensaje: str
    ancla: str = ""
    documento_id: int | None = None
    tipo_accion: str = ""


@dataclass(frozen=True, slots=True)
class EvaluacionCierreDTO:
    """Resultado determinista de las precondiciones de cierre para una solicitud."""

    ya_cerrada: bool
    puede_cerrar: bool
    pendientes: tuple[PendienteCierreDTO, ...] = ()
    pago: PagoExterno | None = None
    documento_fiscal: Documento | None = None
    revision_fiscal: RevisionDocumento | None = None
    documento_comprobante_pago: Documento | None = None
    revision_comprobante_pago: RevisionDocumento | None = None
    documento_constancia_atp: Documento | None = None
    revision_constancia_atp: RevisionDocumento | None = None
    huella_cierre: str = ""


def _actor_tiene_metadatos(actor: Any) -> bool:
    return has_capability(actor, "documentos.consultar_metadatos") or has_capability(
        actor, "documentos.ver_metadatos"
    )


def _calcular_huella_cierre(
    *,
    solicitud: SolicitudGasto,
    pago: PagoExterno,
    doc_fiscal: Documento,
    rev_fiscal: RevisionDocumento,
    doc_banco: Documento,
    rev_banco: RevisionDocumento,
    doc_atp: Documento | None,
    rev_atp: RevisionDocumento | None,
) -> str:
    payload = "|".join(
        str(x)
        for x in (
            solicitud.pk,
            solicitud.version,
            pago.version,
            doc_fiscal.pk,
            rev_fiscal.pk,
            doc_banco.pk,
            rev_banco.pk,
            doc_atp.pk if doc_atp else 0,
            rev_atp.pk if rev_atp else 0,
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _evaluar_documento_pago_cierre(
    doc: Documento | None,
    *,
    codigo_base: str,
    etiqueta: str,
    mensaje_faltante: str,
    tipo_accion_faltante: str,
    ancla_faltante: str,
) -> tuple[Documento | None, RevisionDocumento | None, PendienteCierreDTO | None]:
    if doc is None:
        return (
            None,
            None,
            PendienteCierreDTO(
                codigo=f"{codigo_base}_faltante",
                mensaje=mensaje_faltante,
                ancla=ancla_faltante,
                tipo_accion=tipo_accion_faltante,
            ),
        )
    if Documento.objects.filter(reemplaza_id=doc.pk).exists():
        return (
            None,
            None,
            PendienteCierreDTO(
                codigo=f"{codigo_base}_reemplazado",
                mensaje=(
                    f"{etiqueta} fue reemplazado por fuera del pago; rectificá el pago "
                    "para vincular la versión vigente."
                ),
                ancla="#pago-externo",
                tipo_accion="rectificar_pago",
            ),
        )
    rev = doc.revisiones.order_by("-id").first()
    if rev is None:
        return (
            None,
            None,
            PendienteCierreDTO(
                codigo=f"{codigo_base}_sin_revision",
                mensaje=f"{etiqueta} pendiente de revisión.",
                ancla="#pago-externo",
                documento_id=doc.pk,
                tipo_accion="revision",
            ),
        )
    if rev.resultado == RevisionDocumento.Resultado.OBSERVADO:
        return (
            None,
            None,
            PendienteCierreDTO(
                codigo=f"{codigo_base}_observado",
                mensaje=f"{etiqueta} observado.",
                ancla="#pago-externo",
                documento_id=doc.pk,
                tipo_accion="revision",
            ),
        )
    if rev.resultado == RevisionDocumento.Resultado.RECHAZADO:
        return (
            None,
            None,
            PendienteCierreDTO(
                codigo=f"{codigo_base}_rechazado",
                mensaje=f"{etiqueta} rechazado.",
                ancla="#pago-externo",
                documento_id=doc.pk,
                tipo_accion="revision",
            ),
        )
    return doc, rev, None


def _facturas_vigentes_candidatas(
    solicitud: SolicitudGasto,
    pago: PagoExterno | None,
) -> list[Documento]:
    ids_pago = {
        doc_id
        for doc_id in (
            pago.comprobante_bancario_id if pago else None,
            pago.constancia_atp_id if pago else None,
        )
        if doc_id is not None
    }
    qs = Documento.objects.filter(
        Q(solicitud_gasto=solicitud) | Q(tramite_base_id=solicitud.tramite_base_id),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        sucesor__isnull=True,
    )
    if ids_pago:
        qs = qs.exclude(pk__in=ids_pago)
    return list(qs.order_by("-id"))


def evaluar_requisitos_cierre(
    solicitud: SolicitudGasto,
    *,
    pago: PagoExterno | None = None,
    pago_verificado: bool = False,
    tiene_cierre: bool | None = None,
) -> EvaluacionCierreDTO:
    """Evalúa de forma determinista las precondiciones de RF-005 para el cierre."""
    cerrada = (
        tiene_cierre
        if tiene_cierre is not None
        else CierreGasto.objects.filter(solicitud_id=solicitud.pk).exists()
    )
    if cerrada:
        return EvaluacionCierreDTO(ya_cerrada=True, puede_cerrar=False)

    pendientes: list[PendienteCierreDTO] = []
    if solicitud.estado != EstadoSolicitud.ACEPTADA:
        pendientes.append(
            PendienteCierreDTO(
                codigo="estado_no_aceptada",
                mensaje="La solicitud debe estar en estado Aceptada para poder cerrarse.",
            )
        )

    pago_actual = (
        pago
        if (pago is not None or pago_verificado)
        else PagoExterno.objects.filter(solicitud_id=solicitud.pk).first()
    )
    if pago_actual is None:
        pendientes.append(
            PendienteCierreDTO(
                codigo="pago_faltante",
                mensaje="Falta registrar el pago externo.",
                ancla="#pago-externo",
                tipo_accion="pago",
            )
        )

    facturas_vigentes = _facturas_vigentes_candidatas(solicitud, pago_actual)
    doc_fiscal: Documento | None = None
    rev_fiscal: RevisionDocumento | None = None
    for cand in facturas_vigentes:
        ultima = cand.revisiones.order_by("-id").first()
        if ultima is not None and ultima.resultado == RevisionDocumento.Resultado.ACEPTADO:
            doc_fiscal = cand
            rev_fiscal = ultima
            break

    if doc_fiscal is None:
        if not facturas_vigentes:
            pendientes.append(
                PendienteCierreDTO(
                    codigo="factura_faltante",
                    mensaje="Falta incorporar la factura de proveedor definitiva.",
                    ancla="#cargar-respaldo",
                    tipo_accion="aporte",
                )
            )
        else:
            reciente = facturas_vigentes[0]
            rev_reciente = reciente.revisiones.order_by("-id").first()
            if rev_reciente is None:
                pendientes.append(
                    PendienteCierreDTO(
                        codigo="factura_sin_revision",
                        mensaje="Factura de proveedor pendiente de revisión.",
                        ancla="#respaldo-documental",
                        documento_id=reciente.pk,
                        tipo_accion="revision",
                    )
                )
            elif rev_reciente.resultado == RevisionDocumento.Resultado.OBSERVADO:
                pendientes.append(
                    PendienteCierreDTO(
                        codigo="factura_observada",
                        mensaje="Factura de proveedor observada.",
                        ancla="#respaldo-documental",
                        documento_id=reciente.pk,
                        tipo_accion="revision",
                    )
                )
            else:
                pendientes.append(
                    PendienteCierreDTO(
                        codigo="factura_rechazada",
                        mensaje="Factura de proveedor rechazada.",
                        ancla="#respaldo-documental",
                        documento_id=reciente.pk,
                        tipo_accion="revision",
                    )
                )

    doc_banco: Documento | None = None
    rev_banco: RevisionDocumento | None = None
    doc_atp: Documento | None = None
    rev_atp: RevisionDocumento | None = None
    if pago_actual is not None:
        doc_banco, rev_banco, err_banco = _evaluar_documento_pago_cierre(
            pago_actual.comprobante_bancario,
            codigo_base="comprobante_banco",
            etiqueta="Comprobante bancario",
            mensaje_faltante="Falta incorporar el comprobante bancario del pago.",
            tipo_accion_faltante="rectificar_pago",
            ancla_faltante="#pago-externo",
        )
        if err_banco is not None:
            pendientes.append(err_banco)

        if pago_actual.monto_retencion_atp > Decimal("0.00"):
            doc_atp, rev_atp, err_atp = _evaluar_documento_pago_cierre(
                pago_actual.constancia_atp,
                codigo_base="constancia_atp",
                etiqueta="Constancia ATP",
                mensaje_faltante="Falta incorporar la constancia de retención ATP.",
                tipo_accion_faltante="atp",
                ancla_faltante="#pago-externo",
            )
            if err_atp is not None:
                pendientes.append(err_atp)

    puede_cerrar = (
        not pendientes
        and pago_actual is not None
        and doc_fiscal is not None
        and rev_fiscal is not None
        and doc_banco is not None
        and rev_banco is not None
        and (
            pago_actual.monto_retencion_atp <= Decimal("0.00")
            or (doc_atp is not None and rev_atp is not None)
        )
    )
    huella = (
        _calcular_huella_cierre(
            solicitud=solicitud,
            pago=pago_actual,
            doc_fiscal=doc_fiscal,
            rev_fiscal=rev_fiscal,
            doc_banco=doc_banco,
            rev_banco=rev_banco,
            doc_atp=doc_atp,
            rev_atp=rev_atp,
        )
        if puede_cerrar
        else ""
    )
    return EvaluacionCierreDTO(
        ya_cerrada=False,
        puede_cerrar=puede_cerrar,
        pendientes=tuple(pendientes),
        pago=pago_actual,
        documento_fiscal=doc_fiscal,
        revision_fiscal=rev_fiscal,
        documento_comprobante_pago=doc_banco,
        revision_comprobante_pago=rev_banco,
        documento_constancia_atp=doc_atp,
        revision_constancia_atp=rev_atp,
        huella_cierre=huella,
    )


def puede_cerrar_solicitud(
    actor: Any,
    solicitud: SolicitudGasto,
    *,
    evaluacion_cierre: EvaluacionCierreDTO | None = None,
    ya_visible: bool = False,
) -> bool:
    """Indica si el actor tiene autoridad para acceder al cierre y el trámite es elegible."""
    if actor is None or solicitud is None:
        return False
    if not has_capability(actor, "gastos.cerrar") or not _actor_tiene_metadatos(actor):
        return False
    if not ya_visible and not visible_expenses(actor).filter(pk=solicitud.pk).exists():
        return False
    evaluacion = (
        evaluacion_cierre
        if evaluacion_cierre is not None
        else evaluar_requisitos_cierre(solicitud)
    )
    return evaluacion.puede_cerrar


@transaction.atomic
def cerrar_solicitud_gasto(
    *,
    actor: Any,
    solicitud_id: int,
    expected_version: Any,
    huella_cierre: str | None = None,
    observacion: Any = "",
) -> CierreGasto:
    """Cierra administrativamente un gasto conforme bajo locks canónicos e idempotencia."""
    if actor is None:
        raise ExpensePermissionDeniedError("Se requiere un actor autenticado.")

    solicitud_inicial = visible_expenses(actor).filter(pk=solicitud_id).first()
    if solicitud_inicial is None:
        raise ExpenseNotFoundError(f"Solicitud #{solicitud_id} no visible o inexistente.")

    if not has_capability(actor, "gastos.cerrar") or not _actor_tiene_metadatos(actor):
        raise ExpensePermissionDeniedError(
            "El actor no posee las capacidades requeridas para cerrar solicitudes."
        )

    version_int = _validar_version_entera(expected_version, InvalidCierreInputError)

    obs_texto = "" if observacion is None else observacion
    if not isinstance(obs_texto, str) or "\x00" in obs_texto:
        raise InvalidCierreInputError("La observación debe ser texto válido.")
    obs_limpia = obs_texto.strip()
    if len(obs_limpia) > 2000:
        raise InvalidCierreInputError("La observación no puede superar los 2000 caracteres.")

    if huella_cierre is not None and not isinstance(huella_cierre, str):
        raise InvalidCierreInputError("La huella de confirmación es inválida.")

    # 1. Lock canónico: SolicitudGasto -> PagoExterno -> raíces documentales ordenadas
    solicitud = visible_expenses(actor).select_for_update().filter(pk=solicitud_id).first()
    if solicitud is None:
        raise ExpenseNotFoundError(f"Solicitud #{solicitud_id} no visible o inexistente.")
    if not has_capability(actor, "gastos.cerrar") or not _actor_tiene_metadatos(actor):
        raise ExpensePermissionDeniedError(
            "El actor no posee las capacidades requeridas para cerrar solicitudes."
        )

    if CierreGasto.objects.filter(solicitud_id=solicitud.pk).exists():
        raise InvalidTransitionError("La solicitud ya fue cerrada administrativamente.")
    if solicitud.estado != EstadoSolicitud.ACEPTADA:
        raise InvalidTransitionError(
            f"No se puede cerrar la solicitud desde el estado '{solicitud.estado}'."
        )

    pago = (
        PagoExterno.objects.select_for_update(of=("self",))
        .filter(solicitud_id=solicitud.pk)
        .first()
    )
    if pago is None:
        raise InvalidTransitionError("La solicitud no tiene un pago externo registrado.")

    docs_a_bloquear: list[Documento] = _facturas_vigentes_candidatas(solicitud, pago)
    if pago.comprobante_bancario_id:
        docs_a_bloquear.append(pago.comprobante_bancario)
    if pago.constancia_atp_id:
        docs_a_bloquear.append(pago.constancia_atp)

    series_vistas: set[str] = set()
    for doc in sorted(docs_a_bloquear, key=lambda d: str(d.serie)):
        serie_str = str(doc.serie)
        if serie_str not in series_vistas:
            series_vistas.add(serie_str)
            bloquear_serie(doc)

    # 2. Reevaluar precondiciones bajo todos los locks
    evaluacion = evaluar_requisitos_cierre(solicitud, pago=pago)
    if not evaluacion.puede_cerrar:
        mensaje = (
            evaluacion.pendientes[0].mensaje
            if evaluacion.pendientes
            else "La solicitud no reúne los requisitos documentales para el cierre."
        )
        raise InvalidTransitionError(mensaje)

    # 3. Validar versión esperada y huella de confirmación
    if solicitud.version != version_int:
        raise ConcurrencyConflictError(
            f"Conflicto de concurrencia: versión esperada {version_int}, "
            f"actual en BD {solicitud.version}."
        )
    if huella_cierre is not None and huella_cierre != evaluacion.huella_cierre:
        raise ConcurrencyConflictError(
            "La documentación o el pago cambiaron antes de confirmar el cierre."
        )

    if (
        evaluacion.documento_fiscal is None
        or evaluacion.revision_fiscal is None
        or evaluacion.documento_comprobante_pago is None
        or evaluacion.revision_comprobante_pago is None
    ):
        raise InvalidTransitionError(
            "La solicitud no reúne los requisitos documentales para el cierre."
        )

    cierre = CierreGasto.objects.create(
        solicitud=solicitud,
        actor_id=actor.subject_id,
        observacion=obs_limpia,
        pago_version=pago.version,
        documento_fiscal=evaluacion.documento_fiscal,
        revision_fiscal=evaluacion.revision_fiscal,
        documento_comprobante_pago=evaluacion.documento_comprobante_pago,
        revision_comprobante_pago=evaluacion.revision_comprobante_pago,
        documento_constancia_atp=evaluacion.documento_constancia_atp,
        revision_constancia_atp=evaluacion.revision_constancia_atp,
    )
    solicitud.version += 1
    solicitud.save(update_fields=["version"])
    return cierre
