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
  positivo y el centro de costo. Por criterio de diseño acordado para la
  continuidad de registros previos (sin migración retroactiva y pendiente de
  validación institucional formal cuando corresponda): una solicitud que ya tenía
  centro no puede quedar vacía (si su centro fue desactivado puede conservarlo o
  elegir otro activo); una solicitud preexistente sin centro exige elegir uno
  activo si existe catálogo activo, y sólo conserva la ausencia si no hay centros
  activos configurados. En `REINTEGRO`, además, el reenvío exige contar con una
  `FACTURA_PROVEEDOR` vigente aceptada o pendiente de revisión (sin exigir volver
  a subirla si sólo se corrigen otros datos, y bloqueando si está ausente,
  observada, rechazada o reemplazada). La transacción sincroniza
  `TramiteBase.centro_costo_codigo`. También se puede reenviar con los datos actuales.
- **Reenviar a revisión** se ofrece en **Respaldo comercial** con un respaldo
  comercial vigente del mismo trámite incorporado o reemplazado después de la
  observación (en `COMPRA_DIRECTA`: presupuesto/proforma, factura o ticket; en
  `REINTEGRO`: exclusivamente `FACTURA_PROVEEDOR` vigente pendiente o aceptada).
  El respaldo puede estar pendiente de revisión documental. Cargar o reemplazar
  conserva el estado `Observada`. Al confirmar el reenvío se comprueba la evidencia
  y se toman el concepto, el importe y el centro de costo de la fila bloqueada.
- Ambos recorridos guardan `Presentada`, incrementan la versión y registran en la
  misma transacción una única `SubsanacionGasto` inmutable vinculada a la observación.
  El evento queda en la cronología común (`tipo_evento="subsanacion_gasto"`).

## Avisos, interfaz y verificación
- Los avisos web y por correo de decisión existentes representan el estado `Observada` mediante `get_estado_resultante_display()`.
- La subsanación reintegra la solicitud al filtro `Pendiente de decisión`. Al confirmar
  cualquiera de los dos reenvíos se programa **Solicitud reenviada a revisión** por
  `SubsanacionGasto` para las cuentas habilitadas con `gastos.decidir` y acceso a la
  solicitud, con enlace al detalle. La reversión de una decisión no genera ese aviso.
- Cada versión comercial incorporada o reemplazada mientras el trámite admite
  aportes genera su propio aviso por `Documento`, incluido el respaldo del alta.
  Lo reciben las cuentas habilitadas con acceso al gasto y `gastos.decidir`, o con
  `documentos.revisar`, consulta de metadatos y acceso al documento. El enlace abre
  **Respaldo comercial** en el detalle vigente. Cargar mientras está `Observada`
  genera el aviso documental y deja pendiente la confirmación del reenvío.
- Los dos avisos excluyen al autor, se generan tras confirmar la transacción y
  respetan las preferencias de cada destinatario. Cada destinatario recibe un
  aviso por hecho, aunque tenga ambos perfiles. El canal de correo y la recuperación
  de envíos se describen en la [guía de Avisos de Gastos](../guides/avisos-web-gastos.md).
- El detalle muestra el motivo vigente y **Corregir solicitud** para el titular
  habilitado. **Reenviar a revisión** es un formulario propio en **Respaldo comercial**,
  funciona sin JavaScript y conserva el retorno a la bandeja. La edición conserva
  el origen al guardar, cancelar y recuperarse de un error.
- La edición conserva el borrador ante `400` y `409`. Si el gasto todavía admite
  subsanación tras un conflicto, muestra la observación y los datos vigentes para
  que el titular confirme el reenvío del borrador sobre la versión que revisó.
  Si el gasto ya no admite subsanación, muestra el estado actual, el borrador
  copiable y el enlace al detalle. Cada reintento comprueba la versión en el servicio.
- Verificar por HTTP el aporte y el reemplazo seguidos de confirmación, el rechazo
  de respaldos anteriores o ajenos, el permiso, la versión obsoleta y el reenvío
  repetido. Comprobar que se conserven los datos de la solicitud y que haya una sola
  subsanación. Probar el detalle a 390×844 y 1280×800, con teclado y JavaScript
  desactivado.
