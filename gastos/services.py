"""Punto de entrada de los servicios de negocio de gastos."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Q

from comunes.models import Circuito, TramiteBase
from gastos._servicios_comunes import (
    ConcurrencyConflictError,
    ExpenseError,
    ExpenseNotFoundError,
    ExpensePermissionDeniedError,
    InvalidCierreInputError,
    InvalidDecisionInputError,
    InvalidSubsanacionInputError,
    InvalidTransitionError,
    _validar_version_entera,
)
from gastos.auth import has_capability
from gastos.cierre import (
    EvaluacionCierreDTO,
    PendienteCierreDTO,
    _actor_tiene_metadatos,
    _calcular_huella_cierre,
    _evaluar_documento_pago_cierre,
    _facturas_vigentes_candidatas,
    cerrar_solicitud_gasto,
    evaluar_requisitos_cierre,
    puede_cerrar_solicitud,
)
from gastos.datos_transferencia import validar_datos_transferencia
from gastos.deuda_documental import (
    DeudaDocumentalBloqueoError,
    DeudaDocumentalTitularDTO,
    ResumenDeudaDocumentalDTO,
    TramiteDeudaDocumentalDTO,
    _formatear_motivo_bloqueo_gastos,
    _tramite_deuda_documental,
    _vencimiento_factura_definitiva,
    evaluar_mora_gastos_en_lote,
    obtener_deuda_documental_por_titular,
    verificar_deuda_documental_solicitante,
)
from gastos.models import (
    CentroCosto,
    DecisionGasto,
    EstadoSolicitud,
    PagoExterno,
    RevisionDatosTransferencia,
    SolicitudGasto,
    SubsanacionGasto,
    TipoFlujoGasto,
)
from gastos.parametros import (
    CLAVE_PARAMETRO_ATP_BASE,
    MAX_PARAMETRO_DECIMAL,
    MAX_TRAMITES_MORA_PERMITIDOS,
    MIN_PARAMETRO_DECIMAL,
    VALOR_DEFECTO_ATP_BASE,
    _validar_actor_parametros,
    _validar_valor_parametro_decimal,
    actualizar_base_imponible_atp,
    actualizar_parametro_decimal,
    cambiar_limite_mora_gastos,
    limite_mora_gastos,
    obtener_base_imponible_atp,
    obtener_parametro_decimal,
)
from gastos.proyeccion_documental import hay_respaldo_comercial_posterior
from gastos.queries import visible_expenses
from identidad.bloqueos_presentacion import exigir_presentacion_habilitada, registrar_cupo_agotado

__all__ = [
    "ACCIONES_DECISION_CON_MOTIVO_OBLIGATORIO",
    "ACCIONES_DECISION_GASTO",
    "CLAVE_PARAMETRO_ATP_BASE",
    "ConcurrencyConflictError",
    "DeudaDocumentalBloqueoError",
    "DeudaDocumentalTitularDTO",
    "EvaluacionCierreDTO",
    "ExpenseError",
    "ExpenseNotFoundError",
    "ExpensePermissionDeniedError",
    "InvalidCierreInputError",
    "InvalidDecisionInputError",
    "InvalidSubsanacionInputError",
    "InvalidTransitionError",
    "MAX_PARAMETRO_DECIMAL",
    "MAX_TRAMITES_MORA_PERMITIDOS",
    "MIN_PARAMETRO_DECIMAL",
    "PendienteCierreDTO",
    "ResumenDeudaDocumentalDTO",
    "TRANSICIONES_DECISION_GASTO",
    "TramiteDeudaDocumentalDTO",
    "VALOR_DEFECTO_ATP_BASE",
    "_actor_tiene_metadatos",
    "_calcular_huella_cierre",
    "_evaluar_documento_pago_cierre",
    "_facturas_vigentes_candidatas",
    "_formatear_motivo_bloqueo_gastos",
    "_tramite_deuda_documental",
    "_validar_actor_parametros",
    "_validar_valor_parametro_decimal",
    "_vencimiento_factura_definitiva",
    "actualizar_base_imponible_atp",
    "actualizar_parametro_decimal",
    "cambiar_limite_mora_gastos",
    "can_decide_expense",
    "cerrar_solicitud_gasto",
    "corregir_solicitud_gasto",
    "crear_solicitud_gasto",
    "decide_expense",
    "evaluar_mora_gastos_en_lote",
    "evaluar_requisitos_cierre",
    "limite_mora_gastos",
    "obtener_base_imponible_atp",
    "obtener_deuda_documental_por_titular",
    "obtener_observacion_pendiente",
    "obtener_parametro_decimal",
    "puede_cerrar_solicitud",
    "puede_corregir_solicitud",
    "validate_decision_content",
    "verificar_deuda_documental_solicitante",
]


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
        "postergar": EstadoSolicitud.POSTERGADA,
        "rechazar": EstadoSolicitud.RECHAZADA,
        "revertir": EstadoSolicitud.PRESENTADA,
    },
    EstadoSolicitud.OBSERVADA: {"revertir": EstadoSolicitud.PRESENTADA},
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
    - Para 'revertir', exige además que no haya pago externo ni cierre.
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


def obtener_observacion_pendiente(solicitud: SolicitudGasto) -> DecisionGasto | None:
    """Devuelve la última decisión si es una observación aún sin subsanar."""
    ultima_decision = solicitud.decisiones.order_by("-fecha", "-id").first()
    if (
        ultima_decision is None
        or ultima_decision.solicitud_id != solicitud.pk
        or ultima_decision.estado_resultante != EstadoSolicitud.OBSERVADA
        or SubsanacionGasto.objects.filter(decision_observacion=ultima_decision).exists()
    ):
        return None
    return ultima_decision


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


def _validar_datos_subsanacion(
    solicitud: SolicitudGasto,
    concepto: Any,
    monto_estimado: Any,
    centro_costo: Any,
) -> tuple[str, Decimal, CentroCosto | None]:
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
    return concepto_limpio, monto_dec.quantize(Decimal("0.01")), centro_nuevo


@transaction.atomic
def corregir_solicitud_gasto(
    *,
    actor: Any,
    solicitud_id: int,
    expected_version: Any,
    concepto: Any = None,
    monto_estimado: Any = None,
    centro_costo: Any = None,
    reenviar_por_respaldo: bool = False,
) -> SolicitudGasto:
    """Subsanación atómica por el titular, con edición de datos o aporte documental."""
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
            f"La solicitud está {solicitud.get_estado_display()} y ya no admite subsanación."
        )
    if PagoExterno.objects.filter(solicitud_id=solicitud.pk).exists():
        raise InvalidTransitionError(
            "No se puede corregir una solicitud que ya registra un pago externo."
        )

    ultima_decision = obtener_observacion_pendiente(solicitud)
    if ultima_decision is None:
        raise InvalidTransitionError(
            "No existe una observación vigente pendiente de subsanar para esta solicitud."
        )

    version_int = _validar_version_entera(expected_version, InvalidSubsanacionInputError)
    concepto_anterior = solicitud.concepto
    monto_anterior = solicitud.monto_estimado
    centro_anterior_id = solicitud.centro_costo_id
    campos = ["estado", "version"]
    if not reenviar_por_respaldo:
        solicitud.concepto, solicitud.monto_estimado, solicitud.centro_costo = (
            _validar_datos_subsanacion(solicitud, concepto, monto_estimado, centro_costo)
        )
        campos.extend(("concepto", "monto_estimado", "centro_costo"))

    if solicitud.version != version_int:
        raise ConcurrencyConflictError(
            f"Conflicto de concurrencia: versión esperada {version_int}, "
            f"actual en BD {solicitud.version}."
        )
    if reenviar_por_respaldo and not hay_respaldo_comercial_posterior(
        actor, solicitud, ultima_decision.fecha
    ):
        raise InvalidTransitionError(
            "Cargá o reemplazá un respaldo comercial posterior a la observación para reenviar."
        )

    solicitud.estado = EstadoSolicitud.PRESENTADA
    solicitud.version += 1
    solicitud.save(update_fields=campos)

    if not reenviar_por_respaldo:
        tramite_base = solicitud.tramite_base
        centro_nuevo = solicitud.centro_costo
        nuevo_codigo = centro_nuevo.codigo[:50] if centro_nuevo else None
        if tramite_base.centro_costo_codigo != nuevo_codigo:
            tramite_base.centro_costo_codigo = nuevo_codigo
            tramite_base.save(update_fields=["centro_costo_codigo"])

    subsanacion = SubsanacionGasto.objects.create(
        solicitud=solicitud,
        decision_observacion=ultima_decision,
        autor_id=actor.subject_id,
        concepto_anterior=concepto_anterior,
        concepto_nuevo=solicitud.concepto,
        monto_anterior=monto_anterior,
        monto_nuevo=solicitud.monto_estimado,
        centro_costo_anterior_id=centro_anterior_id,
        centro_costo_nuevo_id=solicitud.centro_costo_id,
        estado_anterior=EstadoSolicitud.OBSERVADA,
        estado_resultante=EstadoSolicitud.PRESENTADA,
    )
    from avisos.models import TipoAviso
    from avisos.services import programar_aviso_evento_gasto

    programar_aviso_evento_gasto(TipoAviso.SOLICITUD_GASTO_CORREGIDA, subsanacion.pk)
    return solicitud
