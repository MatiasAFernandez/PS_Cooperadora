# SPEC-007 — Estados, historial, pendientes y cierre de facturación

## Bloqueo de nuevas solicitudes por facturas sin cobro

El bloqueo automático de Facturación está desactivado por defecto, también al
actualizar una instalación existente. Desde **Configuración → Parámetros y
bloqueos → Facturación**, quien tiene `gestion.configurar` puede activarlo,
desactivarlo y ajustar el límite. El límite guardado se conserva al desactivar
el bloqueo.

Con el bloqueo activo, se comprueban las solicitudes abiertas de la misma cuenta
por su identificador de titular. Cuenta cada solicitud presentada u observada con
factura vigente y sin cobro vigente registrado. Basta con registrar un cobro en una de ellas para
que esa solicitud deje de contar, con independencia de su verificación. Las
solicitudes cerradas o anuladas quedan fuera del cálculo.

Al alcanzar el límite, el sistema impide crear nuevas solicitudes de facturación
y muestra cómo regularizar. El límite inicial es tres. Se comprueba al abrir el
formulario y al presentar, sin un plazo de espera adicional. Los trámites
previos admiten consulta, corrección y registro de cobros según los permisos
vigentes.
El bloqueo se levanta al quedar por debajo del límite, siempre que la cuenta
pueda presentar también según los bloqueos administrativos de [SPEC-014](014-matias-administracion-catalogos-capacidades.md).
Esa especificación define el cupo temporal y el tratamiento de los permisos
indefinidos concedidos con anterioridad.

## Ajuste de interfaz integrado el 26/11/2026 — Convergencia UX/UI (`D-5`)

Con conformidad de Matías dentro de la convergencia al sistema visual común (`docs/visual-guide/README.md`), «Cerrar trámite» en `/facturacion/<n>/` se muestra deshabilitado con explicación cuando subsisten pendientes y solicita una confirmación explícita en dos pasos (`<details>` «Confirmar cierre del trámite») cuando el trámite está listo, manteniendo sin cambios la regla de no exigir motivo de cierre ni modificar los controles SQL o de concurrencia. En la presentación del historial (Facturación, Gastos y Documentos) se conservan intactos los `actor_id` del contrato `EventoHistorialDTO` y se muestran nombres visibles para perfiles con consulta general o revisión, o rótulos neutros (`Titular` / `Cooperadora`) para solicitantes.

## Actualización local — 10/11/2026

El registro de facturas/notas Xubio admite PDF opcional con la migración 0023.
Una referencia sin archivo no exige revisión documental ni bloquea por esa ausencia
el cierre/anulación. Un PDF aportado conserva sus controles. Otro origen, cobros
y gastos mantienen sus requisitos. Esta actualización sustituye las menciones
anteriores a PDF obligatorio para Xubio; la API sigue fuera del alcance. El envío declarado y el acuse voluntario
del titular se incorporan mediante 0024, sin requisitos nuevos de cierre. Ver [SPEC-018](../specs/018-matias-registro-externo-simplificado.md).


## Validación y alcance posterior al 29/10/2026

La demo del 29/10/2026 (acta histórica archivada en el historial Git) muestra cierre explícito tras dos cobros y conserva historial. No acredita aprobación de cada excepción de cancelación/anulación. #76/[SPEC-018](018-matias-registro-externo-simplificado.md) debe adaptar conjuntamente el cierre si se dispensa duplicar el archivo de Xubio; volver opcional el formulario no basta. Las reglas técnicas de abajo siguen vigentes hasta integrar ese cambio y no se trasladan a gastos.

El [contrato propuesto de referencias Xubio](../contracts/referencias-xubio.md)
del 10/11/2026 precisa esa adaptación de cierre/anulación y sus escenarios de
aceptación. Es preparación documental: no activa la dispensa ni modifica los
controles financieros, documentales o SQL existentes.

> Ajustes de consulta aprobados el 25/10/2026: diferencia neto/confirmado, impedimentos con nombres específicos y lista de revisiones por atender. Las reglas de cierre no cambian. Ver [SPEC-012](012-mejoras-demo-consultas.md).

- Estado: perfil provisional de demo confirmado para #27; validación institucional
  separada. No incluye regularización de diferencias ni devolución de ingresos.
- Autor y responsable principal: Matías Alejandro Fernández.
- Issue I2: [#27](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/27).
- Rol de Franco: acordar contrato de eventos y presentación del historial común.
- Validador: personal de Cooperadora para decisiones, pendientes y cancelación.
- Plan: RF-002, RF-006, RNF-002 y M-E08.

## Avance de #20 recibido el 15/10/2026

El registro histórico de decisiones de #20 (archivado en el historial Git)
comunica estados `PRESENTADA`, `OBSERVADA`, `FACTURADA_PENDIENTE_COBRO`,
`COBRADA_EN_REVISION`, `CERRADA` y `ANULADA`, sin reapertura de estados
terminales. Para cerrar se exige factura, neto cubierto por cobros verificados o
nota de crédito total, y comprobantes de cobro aceptados. El perfil del
22/10/2026 precisa las condiciones técnicas descritas abajo. Las asignaciones
institucionales y retenciones/comisiones siguen pendientes. La resolución y su
evento se guardan juntos o no se guardan.

## Problema y valor

Cooperadora y solicitantes necesitan conocer el estado vigente y reconstruir qué
ocurrió con cada solicitud de facturación. El cierre debe reflejar el tratamiento
de cancelación y documentación, sin perder observaciones ni operaciones previas.

## Alcance

### Incluye

- Estado actual y eventos de presentación, observación, corrección, registro de
  comprobantes/cobros, cancelación y cierre según el flujo validado.
- Visualización de pendientes y del historial después del cierre.
- Control de transiciones y consistencia de registros relacionados.

### No incluye

- Definir aquí la regla de deuda documental tras un pago de gastos (RF-005), que
  pertenece al circuito de Franco y requiere integración posterior.
- Cerrar automáticamente una solicitud al registrar una factura o un cobro.
- Borrar o reescribir eventos históricos para corregir un trámite.

## Requisitos verificables

- `SEG-R01`: cada trámite muestra un estado actual coherente con sus eventos.
- `SEG-R02`: cada acción relevante conserva tipo, actor y fecha, incluso después
  del cierre.
- `SEG-R03`: una transición no permitida o repetida desde una vista obsoleta se
  rechaza sin aplicar cambios parciales ni duplicar eventos.
- `SEG-R04`: los pendientes y la cancelación son verificables desde facturas,
  notas, cobros y documentos asociados, conforme a reglas validadas.
  El detalle enlaza cada pendiente con la sección o el registro relacionado.
- `SEG-R05`: sólo una persona con capacidad de cierre puede cerrar un trámite que
  satisface las condiciones acordadas.

## Reglas de negocio

- Se aplica el perfil explícito descrito a continuación. Registrar una factura,
  cobro, revisión o nota nunca cierra ni anula automáticamente.
- Una acción y su evento se guardan juntos o no se guardan.
- El historial conserva la secuencia de decisiones y operaciones sin permitir
  que un usuario ajeno lea el trámite.

### Estado de solicitud y seguimiento financiero

PRESENTADA y OBSERVADA conservan el flujo de #23. Corregir una observación vuelve
a PRESENTADA. Mientras está PRESENTADA, el seguimiento se deriva de hechos:
sin factura, Presentada; con factura y cobertura insuficiente,
FACTURADA_PENDIENTE_COBRO; con neto no negativo cubierto,
COBRADA_EN_REVISION. El cierre admite cobertura exacta o con excedente y exige
neto positivo.

La lista, las tarjetas de atención, el resumen lateral, el detalle y el PDF
muestran un solo estado vigente por solicitud. Los estados financieros
intermedios se calculan al consultar; no se duplican columnas ni se escriben
transiciones durante GET, ni se inventan eventos o actores para datos históricos.
OBSERVADA conserva prioridad y bloquea el cierre normal hasta corregirse.

CERRADA y ANULADA son resoluciones persistidas, explícitas y terminales. No
admiten reapertura, cambios de datos, facturas/notas, cobros/verificaciones,
aportes/reemplazos, nuevas revisiones documentales ni cambios de respaldo. Se
conservan historial, metadatos y descargas según sus capacidades independientes.

### Cierre normal

- Factura registrada y neto estrictamente positivo en ARS.
- Cobros CONFIRMADOS por un total mayor o igual al neto, sin tolerancia ni redondeo
  adicional. Los pendientes bloquean el cierre y los rechazados no cuentan como ingreso.
- Al verificar un cobro, se advierte si su importe supera el solicitado o si su
  confirmación haría que el total confirmado supere el neto. El detalle muestra
  el excedente confirmado y presenta un saldo pendiente de cero cuando hay cobertura.
- Respaldos vinculados de factura, todas sus notas y todos los cobros confirmados
  vigentes con última revisión ACEPTADO. Archivos históricos o sin relación con
  esos hechos no se convierten en requisitos adicionales.
- La operación bancaria/Mercado Pago declarada inicialmente debe registrarse como
  cobro con su medio/cuenta y operación y recibir verificación explícita. No se
  ignora la declaración ni se convierte automáticamente su importe en recibido.
- El cierre con excedente registra la resolución del trámite. Descuentos,
  retenciones, comisiones y regularizaciones monetarias siguen fuera del perfil.

### Anulación

Se admite con cualquier neto y con ingresos ya verificados. Los ingresos
pendientes de verificación bloquean la anulación. Si hay factura o notas, sus
respaldos vigentes deben estar aceptados. La operación declarada inicialmente
también requiere resolución como cobro.
La anulación conserva los cobros y sus resultados. Las devoluciones y
regularizaciones se gestionan fuera del sistema y, si corresponde, pueden
mencionarse en el motivo de anulación. La anulación del trámite no ejecuta una
anulación fiscal en Xubio.

### Actualización trazable de respaldo

Los registros de #25/#26 y sus FK originales siguen inmutables. Una
ActualizacionRespaldo agrega un hecho con registro afectado, versión anterior,
versión nueva, actor, fecha y motivo. La versión nueva debe ser sucesora vigente
del mismo trámite, tipo y serie y no respaldar otro registro. El PDF continúa
siendo obligatorio para comprobantes externos. No se reescriben importes,
operaciones, verificaciones ni archivos anteriores.

El operador puede seleccionar una sucesora existente o subir el archivo y vincularlo
en una operación documental atómica. Una carga nueva exige incorporación; no
hereda aceptación. El diagnóstico exige la aceptación de la versión vinculada
actual. La declaración inicial conserva su historia; una corrección explícita con
archivo continúa la serie vigente si su versión compartida ya fue reemplazada.

### Permisos y concurrencia

Cerrar, anular y actualizar respaldo tienen capacidades explícitas separadas:
`facturacion.cerrar`, `facturacion.anular`, `facturacion.actualizar_respaldo`.
No se deducen de registrar comprobantes/cobros o revisar PDFs. El comando demo
asigna el grupo de resolución sólo a O cuando se usa `--resolucion-facturacion`;
sin la opción no amplía permisos ni revoca un grupo previamente asignado.
Resolver o actualizar requiere también metadatos y cada acción exige acceso al objeto.
Una cuenta sin metadatos consulta el diagnóstico financiero autorizado, pero no
recibe los motivos de actualizaciones, identificadores ni resultados documentales;
la sección documental se presenta neutral, sin inferir presencia o suficiencia.
La anulación y la actualización de respaldo exigen motivo de hasta 2000
caracteres. El cierre registra la completitud del trámite sin exigir motivo.
La interfaz pide el motivo de resolución únicamente al elegir anular.
El detalle de una solicitud cerrada omite Acciones inmediatas. Para una
solicitud anulada, ese lugar muestra el motivo del evento de anulación.

La resolución recibe una huella de revisión calculada desde estado/versión,
comprobantes, cobros/verificaciones, aportes/revisiones y actualizaciones de vínculo.
Revalida bajo la cabecera bloqueada: cualquier cambio relevante invalida la pantalla
anterior (409). La huella controla frescura, no sustituye autorización.
Facturación toma cabecera antes de solicitud y raíces documentales. Revisión y
reemplazo de facturación toman la misma cabecera antes de la raíz; gastos/C01
mantienen su contrato y orden. SQL protege operaciones posteriores a terminales,
las condiciones de resolución, el motivo de anulación y la preservación del evento terminal.

### Excepción acotada de comunicación

El titular puede confirmar recepción de un envío ya informado después del cierre
o anulación. Este hecho separado no cambia el estado ni los hechos financieros,
no requiere reapertura y no habilita nuevas declaraciones de envío en terminales.
Envío/recepción son informativos y no forman parte de la huella de resolución,
porque no alteran ninguna de sus condiciones. Ver SPEC-018 y el contrato de referencias.

## Criterios de aceptación

1. Dado un trámite con presentación, observación y corrección, cuando un usuario
   autorizado consulta el detalle, entonces ve el estado y los eventos con actor
   y fecha en orden.
2. Dado un intento de cerrar con un pendiente exigible, cuando se solicita el
   cierre, entonces se deniega y el estado e historial permanecen intactos.
3. Dada una acción enviada dos veces o desde un estado anterior, cuando llega la
   segunda petición, entonces no reemplaza la resolución ni duplica el evento.

## Datos, permisos y sensibilidad

- Datos requeridos: estado, eventos con tipo/actor/fecha, motivo cuando la regla
  lo exija, y pendientes derivados de datos asociados.
- Roles autorizados: lectores del trámite y operadores con capacidades concretas
  de observación, cancelación y cierre por validar.
- Datos sintéticos o anonimizados para pruebas: recorridos ficticios completos e
  incompletos, con intentos de transición inválida.

## Módulos e interfaces

- Módulo propietario: estados de facturación, a cargo de Matías; contrato de
  historial compartido acordado con Franco.
- Entradas y salidas: acción válida + estado vigente → nuevo estado y evento;
  consulta → estado, pendientes e historial.
- Dependencias: SPEC-004, SPEC-005, SPEC-006 y SPEC-002/003.
- Integración requerida: SPEC-009 para eventos y presentación común con gastos.

## Estrategia de prueba y evidencia

- Pruebas unitarias: transiciones y cálculo de pendientes una vez validados.
- Pruebas de integración: operaciones atómicas, petición repetida, permisos y
  persistencia del historial tras cierre.
- Demostración o evidencia: recorrido ficticio hasta cancelación/cierre y otro
  bloqueado por un pendiente.

## Preguntas abiertas

- Validación institucional del perfil y de las personas/cargos facultados.

## Decisiones

| Fecha | Fuente | Decisión | Consecuencia |
|---|---|---|---|
| 2026-09-17 | Plan de Trabajo corregido | Mantener estado e historial de cada trámite hasta después del cierre. | Se necesitan reglas de transición y cierre validadas antes de implementar. |
| 2026-10-22 | Confirmación de Matías para #27 | Cierre con igualdad exacta y respaldos aceptados; anulación restringida; capacidades explícitas, motivos y terminales sin reapertura; actualización documental trazable. | Perfil provisional de demo, sin regularización monetaria ni cambios en gastos. |
