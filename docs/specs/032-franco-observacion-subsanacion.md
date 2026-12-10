# SPEC-032 — Observación y subsanación de solicitudes de gasto

Fecha: 15/11/2026. Responsable principal: Franco Damián Sánchez (Gastos).
Estado: integrada en `main` mediante PR #135; seguimiento en [#134](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/134).
Base: `RF-003`, `F-E06`, [SPEC-020](020-franco-doble-flujo-atp-ux.md) y [SPEC-030](030-franco-avisos-decision-gastos.md).
No modifica Facturación, pagos externos, cierre de trámite (`F-E08`) ni reglas institucionales pendientes (`Q1`–`Q5`).

## Problema, valor y límites
La evaluación de gastos admitía aceptar, postergar o rechazar una solicitud, pero carecía de una instancia explícita de **observación** que permitiera al titular subsanar datos básicos de la solicitud y reenviarla a evaluación con trazabilidad completa.

La observación permite al titular subsanar los datos de la solicitud o su respaldo comercial y confirmar el reenvío a evaluación. La modalidad (`tipo_flujo`), la identidad del trámite, el titular, la unidad requirente y los registros históricos son inmutables.

## Transiciones y reglas de negocio

- **Observar** exige un motivo válido, registra `DecisionGasto` y programa el aviso de
  decisión al titular. Las transiciones del operador, incluida la reversión de una
  observación, se rigen por [SPEC-034](034-franco-reversion-decision-gasto.md).
- **Subsanar** requiere visibilidad (`404` para trámites inexistentes o fuera del
  alcance del actor), titularidad y `gastos.presentar` (`403`). El `POST` a
  `gastos:corregir` valida CSRF y la versión esperada. Con la solicitud bloqueada
  comprueba que siga `Observada`, que no registre pago y que su última decisión sea
  una observación pendiente de subsanar. Una entrada inválida devuelve `400`.
  Un conflicto de estado, observación, versión o evidencia documental devuelve `409`.
- **Guardar y reenviar** permite corregir el concepto, el importe estimado
  positivo y el centro de costo. El centro es opcional y se puede conservar el
  asignado. Una nueva selección debe estar activa. La transacción sincroniza
  `TramiteBase.centro_costo_codigo`. También se puede reenviar con los datos actuales.
- **Reenviar a revisión** se ofrece en **Respaldo comercial** con un presupuesto o
  proforma, factura o ticket vigente del mismo trámite, incorporado o reemplazado
  después de la observación. El respaldo puede estar pendiente de revisión documental.
  Cargar o reemplazar conserva el estado `Observada`. Al confirmar el reenvío se
  comprueba la evidencia y se toman el concepto, el importe y el centro de costo
  de la fila bloqueada.
- Ambos recorridos guardan `Presentada`, incrementan la versión y registran en la
  misma transacción una única `SubsanacionGasto` inmutable vinculada a la observación.
  El evento queda en la cronología común (`tipo_evento="subsanacion_gasto"`).

## Avisos, interfaz y verificación
- Los avisos web y por correo de decisión existentes representan el estado `Observada` mediante `get_estado_resultante_display()`.
- La subsanación reintegra la solicitud al filtro `Pendiente de decisión`. Los avisos de reenvío quedan fuera de este corte.
- El detalle muestra el motivo vigente y **Corregir solicitud** para el titular
  habilitado. **Reenviar a revisión** es un formulario propio en **Respaldo comercial**,
  funciona sin JavaScript y conserva el retorno a la bandeja. El formulario de
  edición conserva los valores ingresados ante `400` y `409`.
- Verificar por HTTP el aporte y el reemplazo seguidos de confirmación, el rechazo
  de respaldos anteriores o ajenos, el permiso, la versión obsoleta y el reenvío
  repetido. Comprobar que se conserven los datos de la solicitud y que haya una sola
  subsanación. Probar el detalle a 390×844 y 1280×800, con teclado y JavaScript
  desactivado.
