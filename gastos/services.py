"""Punto de entrada de los servicios de negocio de gastos."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Q

from comunes.models import Circuito, TramiteBase
from documentos.models import Documento
from documentos.operaciones import operacion_documental
from documentos.policy import ArchivoValidado, validar_archivo
from documentos.services import incorporar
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
from gastos.datos_transferencia import (
    CAMPOS_BANCARIOS_TRANSFERENCIA,
    MENSAJE_CBU_ALIAS_FRECUENTE,
    MENSAJE_CORREO_COMPROBANTE_INVALIDO,
    MENSAJE_PROVEEDOR_FRECUENTE_SOLO_COMPRA_DIRECTA,
    MENSAJE_REINTEGRO_SIN_TRANSFERENCIA_REENVIO,
    DatosTransferenciaInvalidInputError,
    ultima_revision_datos_transferencia_posterior,
    validar_datos_transferencia,
)
from gastos.deuda_documental import (
    DeudaDocumentalBloqueoError,
    DeudaDocumentalTitularDTO,
    ResumenDeudaDocumentalDTO,
    TramiteDeudaDocumentalDTO,
    _etiqueta_rendiciones_vencidas,
    _formatear_motivo_bloqueo_gastos,
    _tramite_deuda_documental,
    _vencimiento_factura_definitiva,
    contar_rendiciones_vencidas_solicitante,
    evaluar_mora_gastos_en_lote,
    obtener_deuda_documental_por_titular,
    vencimiento_para_pago,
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
    PlazosRendicionGastos,
    _validar_actor_parametros,
    _validar_valor_parametro_decimal,
    actualizar_base_imponible_atp,
    actualizar_parametro_decimal,
    calcular_vencimiento_rendicion,
    cambiar_limite_mora_gastos,
    cambiar_plazos_rendicion_gastos,
    limite_mora_gastos,
    obtener_base_imponible_atp,
    obtener_parametro_decimal,
    plazos_rendicion_gastos,
)
from gastos.proyeccion_documental import (
    EstadoRespaldoReintegro,
    evaluar_respaldo_vigente_reintegro,
    hay_respaldo_comercial_posterior,
    respaldos_comerciales_posteriores,
)
from gastos.queries import visible_expenses
from gastos.recordatorio_manual import (
    ContextoRecordatorioManualDTO,
    PendienteRecordatorioDTO,
    RecordatorioManualCooldownError,
    RecordatorioManualError,
    RecordatorioManualInputError,
    RecordatorioManualNoElegibleError,
    detectar_pendientes_recordatorio_manual,
    enviar_recordatorio_manual_gasto,
    evaluar_contexto_recordatorio_manual,
    puede_enviar_recordatorio_manual_actor,
)
from identidad.bloqueos_presentacion import exigir_presentacion_habilitada, registrar_cupo_agotado

__all__ = [
    "ACCIONES_DECISION_CON_MOTIVO_OBLIGATORIO",
    "ACCIONES_DECISION_GASTO",
    "CLAVE_PARAMETRO_ATP_BASE",
    "ConcurrencyConflictError",
    "ContextoRecordatorioManualDTO",
    "DeudaDocumentalBloqueoError",
    "DeudaDocumentalTitularDTO",
    "EvaluacionCierreDTO",
    "EvidenciaReenvioObservada",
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
    "PendienteRecordatorioDTO",
    "PlazosRendicionGastos",
    "RecordatorioManualCooldownError",
    "RecordatorioManualError",
    "RecordatorioManualInputError",
    "RecordatorioManualNoElegibleError",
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
    "calcular_vencimiento_rendicion",
    "cambiar_limite_mora_gastos",
    "cambiar_plazos_rendicion_gastos",
    "can_decide_expense",
    "cerrar_solicitud_gasto",
    "contar_rendiciones_vencidas_solicitante",
    "corregir_solicitud_gasto",
    "crear_solicitud_gasto",
    "decide_expense",
    "detectar_pendientes_recordatorio_manual",
    "enviar_recordatorio_manual_gasto",
    "evaluar_contexto_recordatorio_manual",
    "evaluar_evidencia_reenvio_observada",
    "evaluar_mora_gastos_en_lote",
    "evaluar_requisitos_cierre",
    "hay_respaldo_comercial_posterior",
    "limite_mora_gastos",
    "obtener_base_imponible_atp",
    "obtener_deuda_documental_por_titular",
    "obtener_observacion_pendiente",
    "obtener_parametro_decimal",
    "plazos_rendicion_gastos",
    "puede_cerrar_solicitud",
    "puede_corregir_solicitud",
    "puede_enviar_recordatorio_manual_actor",
    "validate_decision_content",
    "vencimiento_para_pago",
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
    confirmar_con_mora: bool = False,
) -> SolicitudGasto:
    """Ejecuta la decisión de gasto de forma atómica bajo la secuencia definitiva:

    1. Inicio de transacción y bloqueo de la solicitud visible (404 si es ajena o inexistente).
    2. Comprobación de capacidad y prohibición de decisión propia (403).
    3. Validación de acción, versión y motivo dentro del servicio (400).
    4. Comprobación de versión, transición y, al revertir, ausencia de pago o cierre (409).
    5. Al aceptar, exigencia de confirmación explícita si el solicitante registra mora (400).
    6. Escritura conjunta de estado, versión y evento; aviso sólo si no es reversión.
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

    # 6. Confirmación explícita obligatoria al aceptar si el solicitante tiene mora vencida
    if valid_action == "aceptar":
        mora_vencidas = contar_rendiciones_vencidas_solicitante(
            solicitud.solicitante_id,
            excluir_solicitud_id=solicitud.pk,
        )
        if mora_vencidas >= 1 and not bool(confirmar_con_mora):
            err = InvalidDecisionInputError(
                f"El solicitante registra {_etiqueta_rendiciones_vencidas(mora_vencidas)}. "
                "Debés marcar la confirmación explícita para aceptar la solicitud igual."
            )
            err.campo = "confirmar_con_mora"
            raise err

    # 7. Escritura conjunta atómica de estado, versión y evento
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


def _actor_puede_adjuntar_respaldo(actor: Any) -> bool:
    """Adjuntar respaldo exige aporte documental y visibilidad propia o global del gasto."""
    return has_capability(actor, "documentos.incorporar") and (
        has_capability(actor, "gastos.consultar_propias")
        or has_capability(actor, "gastos.consultar_todas")
    )


def _resolver_centro_costo_alta(
    centro_costo: Any,
    *,
    bloquear: bool = False,
) -> CentroCosto:
    """Resuelve y valida en BD un centro de costo existente y activo para el alta."""
    from gastos.forms import parse_pk_positivo_ascii

    if centro_costo is None or centro_costo == "":
        if not CentroCosto.objects.filter(activo=True).exists():
            raise ValidationError(
                {
                    "centro_costo": [
                        "No hay centros de costo activos configurados. Solicitá a Cooperadora "
                        "la configuración de un centro de costo antes de presentar."
                    ]
                }
            )
        raise ValidationError({"centro_costo": ["Seleccioná un centro de costo activo."]})

    if isinstance(centro_costo, CentroCosto):
        pk = parse_pk_positivo_ascii(centro_costo.pk)
    else:
        pk = parse_pk_positivo_ascii(centro_costo)

    if pk is None:
        raise ValidationError({"centro_costo": ["Seleccioná un centro de costo activo válido."]})

    qs = CentroCosto.objects.select_for_update() if bloquear else CentroCosto.objects
    obj = qs.filter(pk=pk).first()
    if obj is None:
        raise ValidationError({"centro_costo": ["El centro de costo seleccionado no existe."]})
    if not obj.activo:
        raise ValidationError(
            {"centro_costo": ["El centro de costo seleccionado se encuentra inactivo."]}
        )
    return obj


def _preparar_respaldo_alta(
    actor: Any,
    *,
    tipo_flujo: str,
    respaldo_archivo: Any,
    tipo_respaldo: Any,
) -> tuple[ArchivoValidado | None, str | None]:
    """Valida permisos, combinación modalidad/tipo y archivo antes de escribir en BD/storage."""
    from gastos.forms import TIPOS_RESPALDO_ALTA_VALIDOS

    if tipo_respaldo is None:
        tipo_norm = ""
    elif isinstance(tipo_respaldo, str):
        tipo_norm = tipo_respaldo.strip()
    else:
        raise ValidationError(
            {
                "tipo_respaldo": [
                    "Seleccioná un tipo de documento válido "
                    "(presupuesto/proforma o factura del proveedor)."
                ]
            }
        )

    if tipo_flujo == TipoFlujoGasto.REINTEGRO:
        if not _actor_puede_adjuntar_respaldo(actor):
            raise PermissionDenied(
                "Para presentar un reintegro necesitás permiso para incorporar documentos "
                "y adjuntar la factura del proveedor. Podés presentar una compra directa o "
                "solicitar el permiso a Administración."
            )
        if tipo_norm and tipo_norm != Documento.Tipo.FACTURA_PROVEEDOR:
            raise ValidationError(
                {
                    "tipo_respaldo": [
                        "En un reintegro sólo se admite una factura del proveedor como respaldo."
                    ]
                }
            )
        if respaldo_archivo is None:
            raise ValidationError(
                {"respaldo_archivo": ["En un reintegro debés adjuntar la factura del proveedor."]}
            )
        validado = (
            respaldo_archivo
            if isinstance(respaldo_archivo, ArchivoValidado)
            else validar_archivo(respaldo_archivo)
        )
        return validado, Documento.Tipo.FACTURA_PROVEEDOR

    # COMPRA_DIRECTA
    if tipo_norm and tipo_norm not in TIPOS_RESPALDO_ALTA_VALIDOS:
        raise ValidationError(
            {
                "tipo_respaldo": [
                    "Seleccioná un tipo de documento válido "
                    "(presupuesto/proforma o factura del proveedor)."
                ]
            }
        )
    if respaldo_archivo is None:
        return None, None
    if not _actor_puede_adjuntar_respaldo(actor):
        raise PermissionDenied("No tenés permiso para adjuntar el respaldo comercial.")
    if not tipo_norm:
        raise ValidationError(
            {
                "tipo_respaldo": [
                    "Indicá si el archivo adjunto es un presupuesto o proforma, "
                    "o una factura del proveedor."
                ]
            }
        )
    validado = (
        respaldo_archivo
        if isinstance(respaldo_archivo, ArchivoValidado)
        else validar_archivo(respaldo_archivo)
    )
    return validado, tipo_norm


def _validar_transferencia_alta_reintegro(
    *,
    tipo_flujo: str,
    datos_transferencia: Mapping[str, Any] | None,
    origen_proveedor_frecuente: bool,
    centro_costo_nombre: str,
) -> None:
    """Exige transferencia completa y manual en reintegros, prohibiendo el catálogo."""
    if tipo_flujo != TipoFlujoGasto.REINTEGRO:
        return
    if origen_proveedor_frecuente:
        raise ValidationError(
            {"proveedor_frecuente": [MENSAJE_PROVEEDOR_FRECUENTE_SOLO_COMPRA_DIRECTA]}
        )

    datos_normalizados = datos_transferencia
    if isinstance(datos_transferencia, Mapping):
        tiene_bancarios = any(
            isinstance(datos_transferencia.get(k), str)
            and datos_transferencia.get(k).strip()
            for k in CAMPOS_BANCARIOS_TRANSFERENCIA
        )
        if tiene_bancarios and not (datos_transferencia.get("centro_costo") or "").strip():
            datos_normalizados = {
                **datos_transferencia,
                "centro_costo": centro_costo_nombre,
            }

    try:
        datos_validos = validar_datos_transferencia(datos_normalizados)
    except DatosTransferenciaInvalidInputError as exc:
        if exc.campos_faltantes:
            raise ValidationError(
                {
                    campo: ["Este dato es obligatorio en un reintegro."]
                    for campo in exc.campos_faltantes
                }
            ) from exc
        mensaje = str(exc)
        if mensaje == MENSAJE_CBU_ALIAS_FRECUENTE:
            raise ValidationError({"cbu_alias": [mensaje]}) from exc
        if mensaje == MENSAJE_CORREO_COMPROBANTE_INVALIDO:
            raise ValidationError({"correo_comprobante": [mensaje]}) from exc
        raise ValidationError({"__all__": [mensaje]}) from exc

    if datos_validos is None:
        raise ValidationError(
            {
                campo: ["Este dato es obligatorio en un reintegro."]
                for campo in CAMPOS_BANCARIOS_TRANSFERENCIA
            }
        )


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
    respaldo_archivo: Any = None,
    tipo_respaldo: str | None = None,
    fecha_referencia: date | None = None,
    datos_formulario=None,
    archivos_formulario=None,
    _escrituras=None,
) -> SolicitudGasto:
    """Crea cabecera y solicitud juntas con valores fijados por el servidor.

    Exige un centro de costo existente y activo (G01), exige factura del proveedor
    en reintegros (G02) y valida la clasificación explícita del respaldo en compra
    directa (G03). Cuando hay escritura documental, administra `operacion_documental`
    (o usa `_escrituras`) para garantizar rollback y compensación de archivos.
    Aplica control determinista de mora documental (GAST-R07) para compras directas.
    """
    if not has_capability(actor, "gastos.presentar"):
        raise PermissionDenied("El actor no posee la capacidad 'gastos.presentar'.")

    if tipo_flujo is None or tipo_flujo == "":
        tipo_flujo = TipoFlujoGasto.COMPRA_DIRECTA
    if tipo_flujo not in TipoFlujoGasto.values:
        raise ValidationError({"tipo_flujo": ["Seleccioná una modalidad de gasto válida."]})

    monto_validado = _validar_monto_estimado_solicitud(monto_estimado)
    centro_costo_pre = _resolver_centro_costo_alta(centro_costo)
    archivo_validado, tipo_respaldo_resuelto = _preparar_respaldo_alta(
        actor,
        tipo_flujo=tipo_flujo,
        respaldo_archivo=respaldo_archivo,
        tipo_respaldo=tipo_respaldo,
    )
    _validar_transferencia_alta_reintegro(
        tipo_flujo=tipo_flujo,
        datos_transferencia=datos_transferencia,
        origen_proveedor_frecuente=bool(origen_proveedor_frecuente),
        centro_costo_nombre=centro_costo_pre.nombre,
    )

    from gastos.forms import SolicitudGastoForm

    entrada = datos_formulario.copy() if datos_formulario is not None else {}
    entrada.update(
        concepto=concepto,
        monto_estimado=monto_validado,
        unidad_requirente=unidad_requirente,
        tipo_flujo=tipo_flujo,
        centro_costo=centro_costo_pre.pk,
    )
    formulario = SolicitudGastoForm(entrada, archivos_formulario)
    if formulario.config_revision:
        if not formulario.is_valid():
            raise ValidationError({k: list(v) for k, v in formulario.errors.items()})

    tiene_archivos_adicionales = bool(
        archivos_formulario
        and any(archivos_formulario.get(clave) for clave in formulario.campos_adicionales)
    )
    requiere_escritura_documental = archivo_validado is not None or tiene_archivos_adicionales

    def _ejecutar_alta(escrituras_activas: Any):
        permiso = exigir_presentacion_habilitada(actor, Circuito.GASTO)
        resumen = verificar_deuda_documental_solicitante(
            actor, fecha_referencia=fecha_referencia, permiso=permiso, registrar=True,
        )
        motivo_bloqueo = permiso.mensaje_bloqueo_automatico(resumen.motivo_bloqueo)
        if motivo_bloqueo is not None:
            return None, motivo_bloqueo, resumen
        nueva = _guardar_solicitud_gasto(
            actor=actor,
            concepto=concepto,
            monto_estimado=monto_validado,
            unidad_requirente=unidad_requirente,
            tipo_flujo=tipo_flujo,
            centro_costo=centro_costo,
            datos_transferencia=datos_transferencia,
            origen_proveedor_frecuente=origen_proveedor_frecuente,
            archivo_validado=archivo_validado,
            tipo_respaldo=tipo_respaldo_resuelto,
            formulario=formulario,
            escrituras=escrituras_activas,
        )
        if permiso.cupo_restante == 1:
            registrar_cupo_agotado(actor, nueva.tramite_base, permiso)
            verificar_deuda_documental_solicitante(
                actor, fecha_referencia=fecha_referencia, registrar=True,
            )
        return nueva, None, resumen

    if requiere_escritura_documental and _escrituras is None:
        with operacion_documental() as escrituras_nuevas:
            solicitud, motivo, resumen_deuda = _ejecutar_alta(escrituras_nuevas)
    else:
        with transaction.atomic():
            solicitud, motivo, resumen_deuda = _ejecutar_alta(_escrituras)

    if solicitud is not None:
        return solicitud

    # El rechazo no revierte la observación cuando el servicio se llama directamente.
    raise DeudaDocumentalBloqueoError(
        motivo, solicitudes_en_mora=resumen_deuda.en_mora_para_bloqueo,
    )


def _guardar_solicitud_gasto(
    *,
    actor,
    concepto,
    monto_estimado,
    unidad_requirente,
    tipo_flujo,
    centro_costo,
    datos_transferencia,
    origen_proveedor_frecuente,
    archivo_validado,
    tipo_respaldo,
    formulario,
    escrituras,
) -> SolicitudGasto:
    from gestion.formularios import guardar_respuesta

    # Revalidación fresca bajo bloqueo de fila para cubrir bajas concurrentes.
    centro_costo_obj = _resolver_centro_costo_alta(centro_costo, bloquear=True)

    # Sincronización automática de Centro de Costo (GAST-R02)
    tiene_otros_campos = (
        isinstance(datos_transferencia, Mapping)
        and any(
            bool((datos_transferencia.get(k) or "").strip())
            for k in ("titular_nombre", "identificacion", "cbu_alias", "correo_comprobante")
        )
    )
    if (
        tiene_otros_campos
        and not (datos_transferencia.get("centro_costo") or "").strip()
    ):
        datos_transferencia = dict(datos_transferencia)
        datos_transferencia["centro_costo"] = centro_costo_obj.nombre

    _validar_transferencia_alta_reintegro(
        tipo_flujo=tipo_flujo,
        datos_transferencia=datos_transferencia,
        origen_proveedor_frecuente=bool(origen_proveedor_frecuente),
        centro_costo_nombre=centro_costo_obj.nombre,
    )
    datos_validos = validar_datos_transferencia(datos_transferencia)

    numero = _reservar_numero_solicitud_gasto()
    base = TramiteBase.objects.create(
        circuito=Circuito.GASTO,
        numero_publico=numero,
        solicitante_actor_id=str(actor.subject_id),
        centro_costo_codigo=centro_costo_obj.codigo[:50],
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
    if archivo_validado is not None:
        procedencia_respaldo = (
            Documento.Procedencia.INTERNO_COOPERADORA
            if has_capability(actor, "gastos.consultar_todas")
            else Documento.Procedencia.SOLICITANTE
        )
        incorporar(
            actor=actor,
            referencia=f"gastos:{solicitud.pk}",
            archivo=archivo_validado,
            tipo=tipo_respaldo,
            procedencia=procedencia_respaldo,
            _escrituras=escrituras,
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


@dataclass(frozen=True, slots=True)
class EvidenciaReenvioObservada:
    """Evidencia posterior a la observación vigente para reenviar sin editar datos básicos."""

    observacion: DecisionGasto | None = None
    revision_transferencia: RevisionDatosTransferencia | None = None
    respaldos_comerciales: tuple[Documento, ...] = ()
    estado_factura_reintegro: EstadoRespaldoReintegro | None = None
    falta_transferencia_reintegro: bool = False

    @property
    def tiene_transferencia(self) -> bool:
        return self.revision_transferencia is not None

    @property
    def tiene_respaldo(self) -> bool:
        return bool(self.respaldos_comerciales)

    @property
    def tiene_evidencia(self) -> bool:
        return self.tiene_transferencia or self.tiene_respaldo

    @property
    def bloqueada_por_factura_reintegro(self) -> bool:
        return (
            self.estado_factura_reintegro is not None
            and not self.estado_factura_reintegro.valido_para_subsanar
        )

    @property
    def bloqueada_por_transferencia_reintegro(self) -> bool:
        return self.falta_transferencia_reintegro

    @property
    def puede_reenviar(self) -> bool:
        return (
            self.observacion is not None
            and self.tiene_evidencia
            and not self.bloqueada_por_factura_reintegro
            and not self.bloqueada_por_transferencia_reintegro
        )


def evaluar_evidencia_reenvio_observada(
    actor: Any,
    solicitud: SolicitudGasto,
    observacion: DecisionGasto | None = None,
    *,
    bloquear: bool = False,
) -> EvidenciaReenvioObservada:
    """Evalúa evidencia posterior a la observación vigente para reenviar desde el detalle.

    Comparte el criterio entre la vista de detalle y ``corregir_solicitud_gasto`` bajo
    bloqueo. Admite una revisión de transferencia del mismo gasto posterior a la
    observación vigente, un respaldo comercial vigente y válido posterior, o ambos.
    En ``REINTEGRO`` comprueba además que exista una factura del proveedor vigente
    aceptada o pendiente de revisión y al menos una revisión de datos de transferencia.
    """
    if observacion is None:
        observacion = obtener_observacion_pendiente(solicitud)
    if observacion is None:
        return EvidenciaReenvioObservada()

    estado_factura = (
        evaluar_respaldo_vigente_reintegro(solicitud, bloquear=bloquear)
        if solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO
        else None
    )
    falta_transferencia = (
        solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO
        and not RevisionDatosTransferencia.objects.filter(
            solicitud_id=solicitud.pk
        ).exists()
    )
    revision_transferencia = ultima_revision_datos_transferencia_posterior(
        solicitud, observacion.fecha
    )
    respaldos = respaldos_comerciales_posteriores(actor, solicitud, observacion.fecha)
    return EvidenciaReenvioObservada(
        observacion=observacion,
        revision_transferencia=revision_transferencia,
        respaldos_comerciales=respaldos,
        estado_factura_reintegro=estado_factura,
        falta_transferencia_reintegro=falta_transferencia,
    )


def _validar_centro_costo_subsanacion(
    centro_costo: Any,
    centro_actual_id: int | None,
) -> CentroCosto | None:
    """Valida centro de costo en subsanación aplicando D2 con lectura fresca en BD."""
    from gastos.forms import parse_pk_positivo_ascii

    if centro_costo is None or centro_costo == "":
        if centro_actual_id is not None:
            raise InvalidSubsanacionInputError(
                "La solicitud ya tiene un centro de costo asignado y no puede quedar vacío."
            )
        if CentroCosto.objects.filter(activo=True).exists():
            raise InvalidSubsanacionInputError(
                "Seleccioná un centro de costo activo para reenviar la solicitud."
            )
        return None

    if isinstance(centro_costo, CentroCosto):
        cc_id = parse_pk_positivo_ascii(centro_costo.pk)
    else:
        cc_id = parse_pk_positivo_ascii(centro_costo)

    if cc_id is None:
        raise InvalidSubsanacionInputError("El centro de costo indicado no es válido.")

    obj = CentroCosto.objects.select_for_update().filter(pk=cc_id).first()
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
    reenviar_desde_detalle: bool = False,
    reenviar_por_respaldo: bool = False,
) -> SolicitudGasto:
    """Subsanación atómica por el titular, con edición básica o evidencia desde el detalle."""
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
    es_reenvio_desde_detalle = bool(reenviar_desde_detalle or reenviar_por_respaldo)
    if not es_reenvio_desde_detalle:
        solicitud.concepto, solicitud.monto_estimado, solicitud.centro_costo = (
            _validar_datos_subsanacion(solicitud, concepto, monto_estimado, centro_costo)
        )
        campos.extend(("concepto", "monto_estimado", "centro_costo"))

    if solicitud.version != version_int:
        raise ConcurrencyConflictError(
            f"Conflicto de concurrencia: versión esperada {version_int}, "
            f"actual en BD {solicitud.version}."
        )
    if es_reenvio_desde_detalle:
        evidencia = evaluar_evidencia_reenvio_observada(
            actor, solicitud, ultima_decision, bloquear=True
        )
        if evidencia.bloqueada_por_factura_reintegro:
            raise InvalidSubsanacionInputError(
                evidencia.estado_factura_reintegro.mensaje_error
            )
        if evidencia.bloqueada_por_transferencia_reintegro:
            raise InvalidSubsanacionInputError(
                MENSAJE_REINTEGRO_SIN_TRANSFERENCIA_REENVIO
            )
        if not evidencia.tiene_evidencia:
            raise InvalidTransitionError(
                "Actualizá los datos de transferencia o cargá o reemplazá un respaldo "
                "comercial válido posterior a la observación para reenviar."
            )
    elif solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO:
        estado_factura = evaluar_respaldo_vigente_reintegro(solicitud, bloquear=True)
        if not estado_factura.valido_para_subsanar:
            raise InvalidSubsanacionInputError(estado_factura.mensaje_error)
        if not RevisionDatosTransferencia.objects.filter(
            solicitud_id=solicitud.pk
        ).exists():
            raise InvalidSubsanacionInputError(
                MENSAJE_REINTEGRO_SIN_TRANSFERENCIA_REENVIO
            )

    solicitud.estado = EstadoSolicitud.PRESENTADA
    solicitud.version += 1
    solicitud.save(update_fields=campos)

    if not es_reenvio_desde_detalle:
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
