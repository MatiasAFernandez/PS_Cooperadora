# SPEC-004 — Presentación y revisión de solicitudes de facturación

## Retirada explícita de comprobante inicial sin uso vigente (`F01`)

Cuando una corrección retira expresamente `documento_comprobante_inicial` (`EventoFacturacion` de tipo `CORRECCION` con `esquema_version: 1` y valor explícito `null` en `despues.documento_comprobante_inicial`) y ese archivo no respalda ningún cobro vigente (no sustituido ni rectificado), el documento se conserva íntegramente como evidencia histórica descargable según permisos, pero deja de generar pendientes en bandeja o detalle, pasa a modo sólo lectura en `/documentos/<id>/revision/` (`POST` rechazado con `409`) y no puede reutilizarse en altas, actualizaciones ni correcciones de cobros.

## Selectores con búsqueda en el formulario

En la presentación y la corrección, Condición ante el IVA, Producto o servicio,
Centro de costo y Medio o cuenta admiten búsqueda y selección de una sola opción.
Con JavaScript se puede buscar por texto, recorrer las opciones con las flechas y
confirmar con Enter. Sin JavaScript se usan los selectores nativos. Se conservan
los catálogos configurados y la validación en el servidor.

## Ajuste de bandeja para #80

Con JavaScript, la bandeja muestra inicialmente hasta cinco solicitudes y permite
recorrer las demás de la misma página con desplazamiento vertical. La paginación
conserva 25 solicitudes por página. En escritorio y móvil, un clic o toque en la
fila abre el resumen lateral, y el enlace del título permite abrirlo por teclado.
Las acciones de fila conservan sus destinos. Sin JavaScript se muestra la página
completa y el enlace del título lleva al detalle.

## Ajuste de interfaz integrado el 26/11/2026 — Convergencia UX/UI (`D-3` / `D-5`)

Con conformidad de Matías dentro de la convergencia al sistema visual común (`docs/visual-guide/README.md`), la bandeja `/facturacion/` muestra las 25 filas completas de la página en escritorio (retirando el recorte vertical a 4 filas) y pasa a tarjetas apiladas sin desplazamiento horizontal en `< 960 px`, preservando la paginación, la numeración por perfil, el buscador por número/CUIT y el funcionamiento sin JavaScript. Las columnas distinguen solicitante y correo de envío, las acciones de fila usan `Ver detalle ›` más la acción operativa correspondiente, y los selectores de `/facturacion/nueva/` incorporan opción inicial `"Seleccioná…"` sin alterar las validaciones de servidor. Los cortes históricos de abajo conservan su contexto y reglas de dominio vigentes.

## Ajuste de interfaz solicitado el 02/11/2026 — #80

La pregunta sobre comprobante de pago se ubica inmediatamente antes de fecha,
número y archivo declarados. Con JavaScript, al cambiar a No se deshabilitan
los datos de operación y se conserva lo escrito para volver a elegir Sí.
La corrección conserva el respaldo previo salvo retirada
explícita, manteniendo su historia. Al elegir Sí, la interfaz y el servidor
exigen fecha, número de operación y comprobante con cualquier medio o cuenta.
En una corrección, el comprobante vigente satisface el requisito si se conserva.

Las columnas del listado se llaman ID de Solicitud y Fecha de Presentación; el
número conserva su significado por titular, sin reasignar claves. Una columna
Detalle ofrece Ver Detalle y el identificador deja de ser enlace. La región
accesible muestra cuatro filas y permite desplazamiento vertical; se conserva
la paginación de 25 registros y los filtros para todos los perfiles.

## Validación y alcance posterior al 29/10/2026

La demo del 29/10/2026 (acta histórica archivada en el historial Git) recorre presentación/observación/corrección y confirma poder aportar comprobante inicial cuando ya hubo pago. No valida individualmente todas las obligatoriedades ni delegaciones. #80 sigue la unificación de formularios comunidad/grupos y el recorrido compacto; [SPEC-015](015-matias-avisos-pendientes.md)/#78 especifica avisos y acceso a pendientes. Son cambios por realizar; el cierre técnico de #23 se conserva.

## Ajuste de demo aprobado por Matías el 26/10/2026 (PR #73)

Observaciones del solicitante es opcional, tanto al presentar como al corregir.
Puede omitirse o quedar vacío; no se exige texto de relleno. Esto no afecta al
motivo obligatorio de la operadora al observar una solicitud.

Para el titular, la numeración visible empieza en 1 y sigue el orden de sus
solicitudes operativas. La vista general de Cooperadora muestra el ID único y
secuencial del circuito de Facturación, independiente de Gastos. Se reutilizan
los identificadores ya asignados, que pueden tener saltos por operaciones
revertidas. El listado, el resumen, el detalle y la ficha PDF muestran el
número que corresponde a la cuenta. La búsqueda numérica usa ese mismo número
o el CUIT exacto.
La migración 0014 permite observaciones vacías conservando las demás condiciones
de datos operativos. No borra ni reescribe solicitudes ni eventos. Su reversa
exige que no existan solicitudes operativas con observaciones vacías.

Este ajuste sustituye la obligatoriedad provisional de observaciones descrita
en el corte histórico de abajo; no acredita validación institucional.

## Verificación técnica de #23 — 18/10/2026

El recorrido de demo se integró en #52 con revisión de Franco. La verificación
de cierre comprueba FAC-R01–R04, incluyendo el ciclo HTTP con CSRF real, reenvíos,
versiones incompatibles, propiedad, actores/fechas e historial común de #59.
La matriz histórica de evidencia de [#23](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/23)
(archivada en el historial Git) relaciona cada
criterio con pruebas y revisión. No fue necesario cambiar el comportamiento.

El cierre técnico usa el perfil provisional de demo descrito abajo. Conforme al
alcance ajustado de #20, Matías recoge la validación de Cooperadora después de
la demostración en #29; registra campos, catálogos, actores y excepciones que se
confirmen o cambien. No se declara esa validación completada por cerrar #23.

## Corte de implementación #23 — 16/10/2026

Se concreta el recorrido de demo PRESENTADA → OBSERVADA → PRESENTADA:
solo una persona con observar y acceso registra motivo no vacío; el titular con
corregir subsana lo observado conservando antes/después y observación atendida.
La nota adicional de corrección es opcional. Las transiciones son decisiones
técnicas del incremento, no una aprobación institucional nueva.

Se conserva D01: fecha/operación/archivo obligatorios con Sí y banco/Mercado
Pago; opcionales con No o cuenta corriente. No se rechaza Sí con cuenta corriente
ni un respaldo opcional parcial; se valida todo dato suministrado. No se confirma
cobro. La marca de obligatoriedad de los campos restantes, incluida observaciones,
es perfil provisional de demo pendiente de confirmación operativa.

El plan consolidado histórico de #21/#23 (archivado en el historial Git) fija campos,
catálogos, capacidades, conflictos, migraciones y recuperación de almacenamiento.
La [guía](../guides/recorrido-facturacion-i2.md) permite reproducir el recorrido.
Los pendientes históricos siguientes siguen sujetos a validación; no implican
que este corte haya agregado rechazo definitivo, cierre o revisión documental.

- Alcance técnico: presentación, consulta, observación y corrección de demo
  implementadas y verificadas. La confirmación operativa de campos, catálogos
  y transiciones se registra después de presentar la demo.
- Autor y responsable principal: Matías Alejandro Fernández.
- Issues I2: [#20](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/20)
  para validación y [#23](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/23)
  para el recorrido funcional.
- Rol de Franco: revisar navegación compartida y contrato de historial y acceso.
- Validador: personal de Cooperadora para campos, actores y observaciones.
- Plan: RF-002, M-E01, M-E02 y M-E05.

## Avance de #20 recibido el 15/10/2026

Según el registro histórico de decisiones de #20 (archivado en el historial Git),
fecha, número de operación y archivo son obligatorios al declarar un pago ya
presentado por banco o Mercado Pago; quedan opcionales si no se presentó o se
elige cuenta corriente. Se comunicaron CUIT de 11 dígitos con verificador,
importe positivo de dos decimales y validación del correo destinatario. El
solicitante consulta sólo sus trámites y corrige los observados. Un pago
declarado en el alta sólo crea información preliminar pendiente de verificación.
Falta confirmar si las otras 13 preguntas del formulario actual conservan su
obligatoriedad, los catálogos y las transiciones de observación, corrección y
rechazo.

## Problema y valor

El formulario actual y las comunicaciones posteriores no brindan una vista única
de la solicitud. Un solicitante debe poder presentarla y seguirla; Cooperadora
debe poder revisarla, observarla y recibir una corrección trazable.

## Alcance

### Incluye

- Presentación, consulta y detalle de una solicitud de facturación.
- Observación por personal autorizado y corrección por quien tenga permiso.
- Estado visible y trazabilidad de presentación, observación y corrección.
- Pantallas propias del recorrido; Django Admin sólo para tareas técnicas.

### No incluye

- Emitir facturas o notas desde el sistema; su registro se trata en SPEC-005.
- Registrar cobros, cancelación o cierre; se tratan en SPEC-006 y SPEC-007.
- Trasladar al nuevo sistema la obligatoriedad del formulario Google sin validar
  las condiciones y excepciones de cada paso.

## Requisitos verificables

- `FAC-R01`: una solicitud válida se crea con identidad presentadora y fecha
  asignadas por el servidor; una inválida no genera trámite.
- `FAC-R02`: el solicitante autorizado consulta estado y detalle de sus solicitudes
  sin acceder a las ajenas.
- `FAC-R03`: sólo personal autorizado registra una observación; la corrección
  conserva la observación previa y el actor de cada acción.
- `FAC-R04`: una acción enviada desde un estado incompatible se rechaza sin
  sobrescribir información vigente.

## Reglas de negocio

- El relevamiento inicial histórico de #20 (archivado en el historial Git)
  identifica 13 preguntas marcadas como obligatorias en la primera página del
  formulario actual. Fecha, número de operación y archivo de la sección de
  comprobante no llevan `*` en ese relevamiento. En el sistema, los tres campos
  son obligatorios al responder Sí, con cualquier medio o cuenta. Falta confirmar
  qué exigencias se conservan para las otras 13 preguntas y completar las
  transiciones y facultades de observación/corrección.
- Una corrección no borra el historial de lo presentado ni la observación.
- La protección de acceso se aplica a listas, detalle y acciones del servidor.

## Criterios de aceptación

1. Dado un formulario válido y una identidad autorizada, cuando se presenta,
   entonces aparece una solicitud consultable con su estado e historial inicial.
2. Dada una solicitud propia observada, cuando se corrige conforme a la regla
   validada, entonces se ve la nueva información y la observación anterior.
3. Dada una identidad ajena o sin facultad de observar, cuando intenta actuar
   mediante una petición directa, entonces no altera la solicitud.

## Datos, permisos y sensibilidad

- Datos visibles y marcados con `*` en la primera página del formulario actual:
  correo del presentador, respuesta sobre comprobante presentado, solicitante,
  CUIT y nombre del destinatario, condición IVA, correo de envío, detalle,
  importe, producto/servicio, centro de costo, medio/cuenta y observaciones.
  Fecha, número de operación y archivo de la
  sección de comprobante son visibles pero no llevan `*`. Su necesidad por
  estado y validación en el nuevo sistema siguen abiertas. El trámite agrega
  identificador, presentador, fechas, estado e historial.
- Capacidades del perfil de demo: facturacion.presentar y consulta propia para
  el solicitante; facturacion.observar y consulta global para la operadora;
  facturacion.corregir exige también titularidad y estado OBSERVADA. La consulta
  global de lectura no concede acciones. Su asignación a cargos reales queda
  sujeta a confirmación operativa.
- Datos sintéticos o anonimizados para pruebas: dos solicitantes, solicitudes y
  observaciones ficticias.

## Módulos e interfaces

- Módulo propietario: facturación, a cargo de Matías.
- Entradas y salidas: formulario de solicitud → trámite; observación/corrección →
  estado y evento consultables.
- Dependencias: SPEC-002 y contrato de historial de SPEC-007/009.
- Integración requerida: navegación común de Franco y documentos de SPEC-003.

## Estrategia de prueba y evidencia

- Pruebas unitarias: validación de datos y acciones permitidas por estado.
- Pruebas de integración: presentación, observación, corrección, acceso ajeno y
  petición desde estado desactualizado.
- Evidencia técnica: recorrido sintético solicitante → operadora → solicitante,
  historial, permisos y pruebas. La devolución de Cooperadora se registra en
  #29, con responsable Matías, después de presentar la demo.

## Preguntas abiertas

- ¿Se mantienen las 13 exigencias del formulario actual y qué catálogos se usan?
- ¿Cuántas rondas de observación/corrección se permiten y qué motivo se exige?
- ¿Qué transiciones, motivos y plazos completan los estados base? Ver preguntas
  P01-P10 y P15 de la consulta histórica a Cooperadora (archivada en el historial Git).

## Decisiones

| Fecha | Fuente | Decisión | Consecuencia |
|---|---|---|---|
| 2026-09-17 | Plan de Trabajo corregido | Matías desarrolla el recorrido completo de solicitudes de facturación. | Los campos y reglas quedan en borrador hasta el relevamiento y la validación. |
| 2026-10-09 | Formulario de factura y primera entrevista | Registrar el inventario y separar el proceso actual de propuestas para el nuevo sistema. | La spec sigue en borrador; no se aprueban todavía obligatoriedades ni transiciones para el nuevo sistema. |
| 2026-10-09 | Corrección del formulario de factura por el usuario | Registrar 13 marcas de obligatoriedad en la primera página y ninguna en los tres campos de comprobante. | P02 queda parcialmente respondida; las condiciones y validaciones para el nuevo sistema siguen sin confirmar. |
| 2026-10-18 | #52 revisada por Franco, #22 cerrada y aceptación HTTP de #23 | Verificar el perfil de demo PRESENTADA → OBSERVADA → PRESENTADA con historial, permisos y rechazo de reenvíos sin efectos. | Cierre técnico FAC-R01–R04; validación operativa posterior en #29, sin adelantar revisión documental, facturas, cobros ni cierre. |
