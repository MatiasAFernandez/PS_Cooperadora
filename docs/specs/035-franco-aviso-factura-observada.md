# SPEC-035 — Aviso de factura observada en Gastos

Implementación del primer evento documental de [#128](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/128).
Responsable de Gastos y Avisos, Franco Damián Sánchez. El disparador queda para validar en demo.

## Evento y destinatario

- Al registrar una revisión que cambia a **Observada** una versión vigente de tipo
  `FACTURA_PROVEEDOR` de una compra directa, avisar al titular si el pago externo
  ya estaba registrado. El momento del registro surge de `EventoPagoExterno.fecha_hora`.
- Una revisión observada con un motivo actualizado pertenece a la misma observación.
  Observar otra versión o volver a observar tras otro resultado inicia otro aviso.
- El titular es el solicitante con identidad operativa y acceso a ese gasto.
  Bandeja, contador, marcado, generación y envío comprueban la relación entre
  revisión, factura, trámite y destinatario.

## Bandeja y correo

Mostrar **Factura observada**, número de solicitud y fecha de la revisión de
origen. **Ver documentos** abre la sección Documentos del detalle protegido,
donde se consulta el motivo y se ofrece reemplazar según los permisos vigentes.
El aviso informa un hecho histórico y el marcado se hace por POST con CSRF.
El asunto y cuerpo del correo contienen sólo el evento, el número de solicitud,
la fecha y el enlace. El PDF y el motivo se consultan en el trámite.

La referencia de origen es `RevisionDocumento.pk`. Tras confirmar la revisión,
guardar un aviso por revisión y titular. Si el canal está habilitado, asociar
una intención de correo al aviso nuevo en la misma transacción y enviar después
de confirmarla. Los reintentos conservan el aviso y su fecha de lectura.

Antes de enviar o reintentar, omitir el correo si la factura fue reemplazada,
hubo un resultado posterior distinto de **Observada** o el trámite fue cerrado.
Una observación posterior tiene su propia intención. El aviso web original
sigue disponible mientras el titular tenga acceso al gasto.

## Operación y aceptación

El contrato documental aporta la revisión confirmada. Avisos resuelve el
destinatario, presenta el hecho y gestiona el correo. Una falla posterior al
commit se registra con el ID de revisión y permite recuperación web por ese ID,
siempre que la revisión haya iniciado una observación elegible. El correo
existente se consulta o reintenta por solicitud con los comandos de la
[guía operativa](../guides/avisos-web-gastos.md).

Verificar con datos sintéticos las transiciones de revisión, la cronología del
pago, rollback, reintento, destinatarios ajenos y relaciones de origen cruzadas.
Comprobar bandeja, contador, marcado y enlace a la corrección en escritorio,
móvil y sin JavaScript. Verificar el correo de texto y HTML con Mailpit local.
