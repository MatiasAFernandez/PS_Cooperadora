# Manual del operario

**Asociación Cooperadora · UTN Facultad Regional Resistencia**

Usá esta guía para evaluar solicitudes, revisar respaldos, registrar operaciones ya realizadas y
resolver trámites. También incluye la consulta de reportes para quienes tienen un perfil de
lectura global.

[Gastos](#gestionar-gastos) · [Revisión de documentos](#revisar-documentos) · [Facturación y cobros](#gestionar-facturación-y-cobros) · [Reportes](#consultar-reportes) · [Avisos](#personalizar-avisos)

Desde la portada de Cooperadora, elegí **Iniciar sesión** e ingresá con tu correo y contraseña.
En **Inicio**, consultá **Tu situación hoy** cuando haya indicadores y usá **Accesos directos**
para abrir los módulos habilitados. Evaluar un gasto, revisar sus documentos, registrar el pago
y cerrar son permisos distintos. Si falta una acción que necesitás, revisá primero el estado del
trámite y consultá a Administración por tu perfil.

## Personalizar avisos

Si tenés acceso a **Avisos**, podés cambiar tus propias preferencias. Abrí
**Avisos → Preferencias**, elegí los eventos que querés recibir y seleccioná
**Guardar preferencias**. La elección se aplica a los avisos futuros de la bandeja y al
correo cuando ese canal está habilitado. [Consultar y marcar avisos](manual-solicitante.md#consultar-y-personalizar-avisos)

## Gestionar gastos

### Encontrar y evaluar una solicitud

1. Abrí **Consultar gastos**. Usá **Requieren atención** para ver los pendientes o **Todas**
   para consultar el listado completo. Buscá por concepto, número, nombre o correo del
   solicitante según tu acceso; si contás con permiso de registro de pagos (o sobre tus propios
   trámites), también podés buscar por nombre o CUIT del proveedor (con o sin guiones). Podés
   combinar los filtros de estado, pendiente y fecha.
2. Abrí el detalle y revisá el importe, la modalidad y el respaldo disponible. En **Presentada**
   podés **Aceptar**, **Observar**, **Postergar** o **Rechazar**. En **Postergada** podés
   **Aceptar**, **Observar**, **Postergar de nuevo** o **Rechazar**.
3. Indicá el motivo al observar, postergar o rechazar. Si observás, explicá qué debe corregir el
   solicitante. Al reenviar, la solicitud vuelve a **Presentada** con el historial anterior.
   Si postergás de nuevo, la solicitud sigue en **Postergada** y el historial conserva
   los motivos de ambas decisiones.

Para devolver a evaluación una solicitud **Aceptada**, **Rechazada**, **Observada** o
**Postergada**, usá **Revertir decisión** e ingresá el motivo. La acción está disponible
si todavía no existe un pago ni un cierre. El trámite vuelve a **Presentada** y conserva
la decisión original en el historial.

![Detalle de gasto presentado con acciones de evaluación, importe y estado.](manuales-img/operario.png)

*Ejemplo con datos ficticios. Las acciones dependen del estado y los permisos de quien
consulta.*

### Registrar un pago externo

Hacé el pago por el canal habitual de Cooperadora. El sistema guarda el registro y su respaldo.

1. Abrí un gasto **Aceptado** y elegí **Registrar pago externo**. En una **Compra directa**, el
   respaldo comercial habilitado puede ser factura, presupuesto o proforma. En un **Reintegro**,
   se requiere un comprobante fiscal habilitado.
2. Seleccioná el respaldo comercial. Cargá la fecha, el importe bruto, la retención ATP si
   corresponde y el comprobante bancario en PDF. Completá la referencia bancaria si la tenés. El
   neto se calcula como **bruto menos retención**.
3. Si hubo retención, adjuntá la constancia ATP en el mismo acto o usá **Incorporar constancia
   ATP** después. Si necesitás corregir importes, fecha o respaldo antes del cierre, elegí
   **Rectificar pago** e indicá el motivo.
4. De forma optativa, en el bloque **Envío de comprobantes al proveedor** del detalle (si contás
   con permiso de registro de pagos y descarga documental), podés remitir por correo el
   comprobante bancario y/o la constancia ATP con trazabilidad de envíos. Esta acción no
   condiciona ni bloquea el cierre administrativo.

El recordatorio preventivo de ATP usa la base imponible cargada por Cooperadora; no se aplica una
alícuota automática. Registrá siempre el importe efectivamente retenido.

### Controlar la rendición y cerrar un gasto

- Abrí **Reportes → Gastos → Ejecución del ejercicio**. En **Pendientes hoy**, elegí **Ver por
  titular** para ver las compras directas pagadas que todavía requieren una factura definitiva.
  Cada trámite indica el vencimiento y si falta un archivo o requiere corrección. La factura
  vigente en revisión o aceptada resuelve ese pendiente. Revisá por separado los requisitos
  del cierre.
- Quien tenga consulta global de gastos y el perfil de **Excepciones por urgencia de gastos**
  puede registrar una excepción temporal desde la ficha del titular, con motivo y vencimiento.
  También puede revocarla con motivo. La excepción suspende temporalmente el impedimento por
  mora y conserva la rendición pendiente. El bloqueo administrativo se gestiona por separado.
  El entorno también admite recordatorios parametrizables de rendición mediante
  `manage.py enviar_recordatorios_deuda`.
- En el detalle, consultá **Cierre administrativo**. Para cerrar se requiere que el gasto esté
  aceptado y pagado, y que estén **Aceptados** los respaldos vigentes de factura definitiva,
  comprobante bancario y constancia ATP cuando hubo retención. Con permiso de cierre, elegí
  **Cerrar trámite**, revisá el resumen y confirmá. La observación del cierre es opcional.

El cierre deja la solicitud en consulta y conserva su historial. Antes de confirmar, resolvé
cualquier corrección de pago o de documentos.

## Revisar documentos

Para revisar respaldos comerciales de Gastos, entrá desde **Gastos con respaldos por
revisar** o **Revisar respaldos** en **Inicio**. También podés abrir **Requieren atención**
en Gastos y elegir **Revisión documental pendiente**. El conteo indica cuántos gastos
tienen al menos un respaldo vigente sin revisar, incluidos los ya pagados que siguen
abiertos. Elegí **Revisar respaldos** para ir directo a **Respaldo comercial**. Al volver
a la bandeja, se recuperan los filtros que usaste.

1. Abrí **Revisar** desde el respaldo del trámite. Usá **Ver archivo** o la descarga si tu
   perfil la permite. Cotejá el archivo con la solicitud o el movimiento asociado.
2. Registrá **Aceptado**, **Observado** o **Rechazado**. Para observar o rechazar, explicá qué
   falta o qué debe cambiar. Una versión reemplazada conserva su historial y la nueva requiere
   su propia revisión. Si era el último respaldo sin revisar, el gasto sale del filtro
   documental hasta que se incorpore otro respaldo sin revisar.
3. Si aparece **Archivo idéntico en otro gasto**, revisá la coincidencia antes de decidir. Abrí
   el otro trámite desde el aviso si tu perfil lo permite. La coincidencia identifica archivos
   iguales y requiere evaluación del caso.

La aceptación de un archivo registra conformidad documental. La verificación de que se recibió
dinero se hace en el cobro correspondiente.

## Gestionar facturación y cobros

### Revisar el pedido y registrar el comprobante externo

1. Abrí **Consultar facturación** o **Solicitud de facturación**, según tu perfil. Usá
   **Requieren atención**, la búsqueda por número, solicitante, receptor o CUIT y los filtros
   disponibles.
2. En el detalle, verificá los datos del receptor, el concepto, los importes y el respaldo de
   pago declarado, si existe. Si hace falta corregir el pedido, usá **Observar solicitud** e
   indicá el motivo. El solicitante puede corregir y reenviar desde su detalle.
3. Una vez emitida la factura por el canal habitual, usá **Registrar factura o nota externa**.
   Cargá la identificación, la fecha y el importe tal como figuran en el comprobante. El PDF es
   opcional para **Xubio** y obligatorio para **Otro origen**.
4. Para corregir datos de un comprobante vigente o agregarle su PDF, usá **Modificar
   comprobante** e indicá el motivo. Las notas de crédito o débito nuevas se registran desde
   **Registrar factura o nota externa**.

Si ya enviaste el comprobante por correo, podés declararlo al cargarlo o elegir **Informar envío
por correo** en el detalle. La acción deja registro del envío realizado por fuera de la
plataforma. La confirmación de recepción por parte del titular es voluntaria.

### Informar y verificar ingresos

1. Si necesitás informar un cobro o un anticipo, completá medio, número de operación, fecha,
   importe en pesos y respaldo. Registrá cada ingreso parcial por separado. Si el solicitante
   declaró una operación en el pedido inicial, registrala como cobro cuando corresponda y
   reutilizá su respaldo sólo si es el archivo de esa misma operación. Si retiró el comprobante
   inicial durante una corrección y ese archivo no respalda ningún cobro vigente, queda
   conservado en el historial para consulta autorizada pero ya no aparece como pendiente de
   revisión ni puede reutilizarse en cobros.
2. Aceptá el respaldo vigente mediante revisión documental. Luego abrí **Verificar ingreso**,
   cotejá el ingreso real y elegí el resultado. Si lo rechazás, registrá el motivo.
3. Si confirmaste un ingreso por error, elegí **Rectificar ingreso** mientras el trámite esté
   abierto e indicá el motivo. El cobro rectificado sale del total confirmado y el historial
   conserva lo ocurrido.

Si la pantalla ofrece **Cotejé el ingreso externo y doy conformidad al documento de respaldo**,
usá esa opción sólo después de hacer ambas comprobaciones. Sin esa confirmación conjunta, el
cobro informado queda pendiente de verificación.

### Cerrar o anular

En el detalle, revisá **Pendientes y resolución**. La pantalla indica qué resolver y enlaza al
registro correspondiente.

- Para **Cerrar trámite**, verificá que exista una factura, que el neto sea positivo y que los
  cobros confirmados lo cubran. Resolvé las observaciones, los ingresos pendientes y las
  revisiones de los respaldos que marque el detalle. Si el trámite queda **Cobrada en
  revisión**, todavía resta completar el cierre.
- Para **Anular trámite**, completá el motivo y resolvé los pendientes que exige la pantalla,
  incluidos los ingresos por verificar. La acción conserva los ingresos registrados y la
  anulación fiscal se realiza por el canal externo, cuando corresponda.

Si la pantalla te pide recargar, volvé al detalle y revisá los datos y pendientes actuales antes
de confirmar.

## Consultar reportes

Con consulta global, abrí **Reportes** y elegí **Gastos** o **Facturación** según tus permisos.
En Gastos, elegí **Ejecución del ejercicio** o **Histórico y evolución**. Revisá el período y
los filtros antes de comparar cifras.

| Reporte | Qué mirar |
| --- | --- |
| **Gastos → Ejecución del ejercicio** | Gastos pagados, compromisos, retenciones y rendiciones pendientes. Usá **Pendientes hoy** para el seguimiento y **Rendición mensual (ZIP)** para armar el paquete documental. |
| **Gastos → Histórico y evolución** | Evolución por año o mes. En **Más filtros** podés ver el histórico importado, las solicitudes del sistema o la serie combinada. Con cobertura de IPC, podés comparar en pesos constantes y consultar referencias orientativas a 3, 6 y 12 meses a precios de hoy. |
| **Facturación** | Cantidad de solicitudes, monto solicitado, facturado neto, cobrado confirmado y pendientes. Elegí año, cuatrimestre o trimestre según la fecha de presentación. Usá **Ver cifras por período** y los rankings por centro de costo o correo. |

En Facturación, las solicitudes de los lotes históricos activos se suman al conteo y a los
importes solicitados del período. El facturado neto, el cobrado confirmado y los pendientes
se calculan con los comprobantes y los trámites registrados en el sistema.

### Descargar documentación de Facturación en ZIP

En **Reportes → Facturación**, aplicá un período y elegí **Documentación (ZIP)**.
La pantalla toma las fechas del reporte. Podés ajustarlas antes de pulsar
**Descargar ZIP**. El filtro usa la fecha de presentación de cada solicitud.

El ZIP agrupa los respaldos vigentes por solicitud e incluye un `indice.csv`
para ubicar cada archivo. La descarga requiere consulta global de Facturación y
permiso de descarga documental. Si el paquete supera los 1.000 archivos o los
100 MiB, elegí un período más corto.

### Descargar la rendición mensual en ZIP

En **Reportes → Gastos → Ejecución del ejercicio**, elegí **Rendición mensual (ZIP)**. Con
permiso de consulta global de Gastos y descarga documental, podés generar el paquete del
mes según la fecha de pago de cada gasto.

1. Elegí **Año** y **Mes**. En **Alcance**, podés incluir **Todos los pagados del
   mes** o elegir **Solo trámites cerrados** para quedarte con los pagados de ese
   mes que ya tengan cierre.
2. En **Opciones del paquete (organización y documentos)**, elegí **Por fecha de
   pago** (predeterminado), **Por centro de costo**, **Por solicitante** o **Por
   tipo de documento** para organizar las carpetas. En **Documentos a incluir**,
   marcá una o más opciones entre **Comprobantes bancarios**, **Constancias ATP**
   y **Facturas y respaldos comerciales**.
3. Elegí **Consultar mes** y revisá la vista previa. Luego elegí **Descargar paquete ZIP**.
   El ZIP incluye los documentos seleccionados que estén disponibles y un `indice.csv`
   con el detalle de los gastos del período y alcance elegidos.

En un perfil de lectura, consultá el detalle y los respaldos disponibles con tus permisos. Los
datos bancarios se muestran sólo a los perfiles habilitados para verlos en ese trámite.
