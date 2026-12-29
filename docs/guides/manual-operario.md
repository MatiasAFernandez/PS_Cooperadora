# Manual del operario

**SysCoop · Asociación Cooperadora — UTN Facultad Regional Resistencia**

Usá esta guía para evaluar solicitudes de gasto, revisar respaldos, registrar pagos externos con retención ATP, cerrar trámites, operar facturación y cobros, vincular o emitir comprobantes con Xubio, administrar eventos públicos y descargar paquetes documentales en ZIP.

[Bandejas, períodos y ZIP](#bandejas-períodos-y-descargas-zip) · [Gestionar gastos](#gestionar-gastos) · [Revisar documentos](#revisar-documentos) · [Facturación y cobros](#gestionar-facturación-y-cobros) · [Eventos públicos](#eventos-públicos-sin-cuenta) · [Reportes y rendición](#consultar-reportes-y-rendición) · [Móvil y avisos](#uso-en-celular-y-avisos)

---

## Acceso e Inicio

Desde la portada de Cooperadora, elegí **Iniciar sesión** e ingresá con tu correo y contraseña. En **Inicio**, **Tu situación hoy** resume los trámites por decidir, listos para pagar, facturas definitivas pendientes y facturaciones por emitir, junto a los **Accesos directos** de los módulos habilitados para tu cuenta.

Evaluar gastos, revisar documentos, registrar pagos, cerrar trámites, operar facturación y verificar cobros corresponden a perfiles independientes. Si no ves una acción, revisá primero el estado del trámite y consultá a Administración por tus perfiles asignados.

## Bandejas, períodos y descargas ZIP

Tanto **Consultar gastos** (`/gastos/`) como **Consultar facturación** (`/facturacion/`) comparten la misma lógica de trabajo:

- **Pestañas rápidas:** **Todas** y **Requieren atención** (con contador en vivo de pendientes según tus permisos).
- **Búsqueda y filtros avanzados:** buscá por número, concepto, solicitante, receptor, proveedor o CUIT (con o sin guiones), y combiná filtros de estado, pendiente y fecha.
- **Períodos unificados:** en el selector de fecha podés filtrar por **Todas las fechas**, **Día exacto**, **Mes**, **Trimestre**, **Cuatrimestre**, **Semestre**, **Año** o **Rango de fechas**. En **Filtros avanzados** de Gastos también podés elegir si filtrar por fecha de presentación o fecha de pago.
- **Paquetes ZIP desde bandeja:** con consulta global y permiso de descarga documental, podés tildar solicitudes concretas (**Seleccionar página** o casillas por fila) y pulsar **Descargar ZIP seleccionadas**, o descargar todas las que coinciden con los filtros activos con **Descargar ZIP filtradas** (tope operativo: 250 solicitudes, 1.000 archivos y 100 MiB por paquete, con una carpeta por trámite y un `indice.csv`).

![Bandeja de Gastos del operario mostrando pestañas, filtros de período y barra de descarga ZIP documental.](manuales-img/operario.png)

*Ejemplo con datos sintéticos. El botón **Rendición contable (ZIP)** abre el paquete contable completo por período.*

## Gestionar gastos

### Evaluar una solicitud y controlar la mora documental

1. Abrí **Consultar gastos** y entrá en el detalle del trámite. Verificá concepto, modalidad (**Compra directa** o **Reintegro**), centro de costo, importe estimado y respaldo comercial.
2. En **Presentada** podés **Aceptar**, **Observar**, **Postergar** o **Rechazar**. En **Postergada** podés **Aceptar**, **Observar**, **Postergar de nuevo** o **Rechazar**.
3. Ingresá un motivo claro al observar, postergar o rechazar. Si observás, detallá qué debe corregir el titular (al reenviar, la solicitud vuelve a **Presentada** conservando el historial).
4. **Advertencia de mora documental en solicitudes activas:** si el solicitante registra compras directas anteriores con factura definitiva vencida, el detalle muestra el banner **Advertencia: mora documental del solicitante** con el botón **Consultar rendiciones vencidas**. Para **Aceptar** (o luego **Registrar pago externo**) a pesar de esa mora, debés marcar obligatoriamente la casilla de confirmación explícita **Confirmo aceptar esta solicitud aun con N rendición/es vencida/s del solicitante**.

### Enviar un recordatorio manual al solicitante

Cuando una solicitud abierta tiene al menos un pendiente real del titular (**solicitud observada**, **datos de transferencia faltantes**, **factura definitiva pendiente** o **documentación observada/rechazada**), el panel lateral del detalle muestra el desplegable **Recordar pendiente al solicitante**:

1. Seleccioná el pendiente a recordar (si hay más de uno vigente) y agregá de forma opcional una nota breve de hasta 300 caracteres.
2. Pulsá **Enviar recordatorio al solicitante**. El sistema genera un aviso interno para el titular y, si el correo de avisos está habilitado, envía un correo electrónico.
3. Para evitar envíos repetidos, rige un período de espera configurable por entorno (24 horas por defecto) entre recordatorios sobre la misma solicitud; durante ese plazo el bloque informa desde qué fecha y hora volverá a habilitarse.

### Registrar un pago externo y retención ATP

El pago se realiza por el canal bancario habitual de Cooperadora y luego se registra en la plataforma:

1. Abrí un gasto **Aceptado** y elegí **Registrar pago externo**. En **Compra directa** se admite presupuesto, proforma o factura vigente; en **Reintegro** se exige factura fiscal y datos de transferencia completos. Si el solicitante tiene mora documental vencida, el formulario también muestra la advertencia y exige marcar la casilla de confirmación.
2. Ingresá **Fecha del hecho**, **Monto bruto** (en formato argentino `es-AR`) y **Retención ATP Chaco** si corresponde. El **Neto transferido** se calcula automáticamente como `bruto - retención`. Si el monto bruto alcanza la base configurada, aparece un recordatorio preventivo (no aplica una alícuota automática); podés usar el desplegable **Calcular un importe a partir de un porcentaje** como referencia orientativa.
3. Adjuntá el **Comprobante bancario** (PDF, JPG o PNG) y seleccioná el **Respaldo comercial** asociado.
4. **Flujo ATP simplificado:** la tarjeta **Constancia de retención ATP** aparece únicamente cuando informás una retención mayor a `$ 0,00`. Podés adjuntar el PDF de la constancia y su referencia en el mismo acto, o dejarla pendiente e incorporarla más adelante con **Incorporar constancia ATP** desde el detalle.
5. Antes del cierre podés corregir fecha, importes o respaldos mediante **Rectificar pago** indicando el motivo. De manera optativa, desde **Envío de comprobantes al proveedor** (con permiso de pagos y descarga documental) podés enviar por correo el comprobante bancario y/o la constancia ATP con trazabilidad; este envío no bloquea el cierre.

### Revertir una decisión

Si necesitás devolver a **Presentada** una solicitud **Aceptada**, **Observada**, **Postergada** o **Rechazada**, abrí el desplegable **Revertir decisión** al pie del detalle, ingresá el motivo y confirmá con **Confirmar reversión**. La acción está disponible mientras no exista pago externo ni cierre administrativo y conserva la decisión previa en el historial. Las revisiones de datos de transferencia en el historial mantienen un registro neutro sin exponer CBU/alias a perfiles sin permiso de pagos.

### Controlar la rendición y cerrar un gasto

- En **Reportes → Gastos → Ejecución del ejercicio**, usá **Pendientes hoy → Ver por titular** para seguir las compras directas pagadas sin factura definitiva y sus vencimientos.
- Quien tenga consulta global y el perfil **Excepciones por urgencia de gastos** puede otorgar o revocar una excepción temporal con motivo y vencimiento desde la ficha del titular (suspende temporalmente el bloqueo por mora sin cancelar la rendición pendiente).
- En el detalle, el bloque **Cierre administrativo** lista los requisitos faltantes. Cuando el gasto está aceptado y pagado y todos los respaldos obligatorios vigentes (factura definitiva, comprobante bancario y constancia ATP si hubo retención) figuran **Aceptados**, elegí **Cerrar trámite** y confirmá. El cierre es definitivo y habilita la consulta histórica y descarga.

![Detalle de gasto en vista del operario con advertencia de mora documental, cierre administrativo, descarga ZIP y pago externo con retención ATP.](manuales-img/operario-gasto-detalle.png)

*Ejemplo con datos sintéticos. El botón **Descargar documentos (ZIP)** en Respaldo comercial descarga todos los archivos vigentes del trámite.*

## Revisar documentos

Ingresá desde **Inicio → Revisar respaldos** (o **Gastos → Requieren atención → Revisión documental pendiente**). El indicador cuenta los gastos abiertos con al menos un respaldo vigente sin revisar, incluidos los ya pagados.

1. Elegí **Revisar** junto al documento. Usá **Ver archivo** (visor integrado) o **Descargar** según tus permisos y cotejá el comprobante con la solicitud.
2. Registrá **Aceptado**, **Observado** o **Rechazado**. Para observar o rechazar explicá claramente qué falta o debe corregirse. Cada nueva versión subida por el solicitante requiere su propia revisión.
3. Si aparece la alerta **Archivo idéntico en otro gasto**, verificá el trámite coincidente antes de aprobar.

Aceptar un respaldo otorga conformidad documental; en Facturación, confirmar que el dinero ingresó se realiza por separado en **Verificar ingreso**.

## Gestionar facturación y cobros

### Bandeja, filtros, importación masiva y ZIP documental

Desde **Consultar facturación** (`/facturacion/`) disponés de:

- **Filtros por estado, período, origen y evento:** filtrá solicitudes internas o provenientes de **Eventos públicos**, por evento específico y por período unificado (`Día exacto`, `Mes`, `Trimestre`, `Cuatrimestre`, `Semestre`, `Año` o `Rango de fechas`).
- **Accesos superiores:** **Eventos** (ABM de eventos públicos), **Xubio y lotes** (exportación Excel/CSV, conciliación y emisión asistida) e **Importar planilla** (si contás con permiso de presentación).
- **Importación masiva Excel / CSV:** desde **Importar planilla** (`/facturacion/importar/`) podés descargar la plantilla oficial `.xlsx` o `.csv`, subir hasta **200 filas y 2 MiB**, revisar la vista previa semáforo (con detección de duplicados y errores) y confirmar la carga masiva fila por fila.
- **Descarga documental en ZIP desde la bandeja:** desplegá **Descargar documentación (ZIP)**, elegí las categorías a incluir (**Facturas emitidas**, **Notas de crédito y débito**, **Comprobantes de pago** y/o **PDF resumen de cada solicitud**) y pulsá **Descargar ZIP seleccionadas** (con las casillas marcadas en la tabla) o **Descargar ZIP filtradas** (tope: 250 solicitudes, 1.000 archivos y 100 MiB, con carpetas por solicitud e `indice.csv`).

![Bandeja de Facturación del operario con filtros de origen y evento y panel desplegable de descarga ZIP por categorías.](manuales-img/operario-facturacion-bandeja.png)

*Ejemplo con datos sintéticos. El resumen lateral rápido se abre haciendo clic sobre el título de cada fila.*

### Evaluar el pedido, emitir o vincular comprobantes y enviar por correo

1. Abrí el detalle de la solicitud. En la cabecera podés descargar la ficha completa en PDF mediante **Exportar PDF**.
2. Si faltan datos o hay errores, usá **Devolver con observación → Observar solicitud** en la columna lateral e indicá el motivo.
3. En **Comprobantes externos**, según los carriles activos en tu entorno, podés:
   - **Emitir factura en Xubio** (o **Reintentar emisión en Xubio** ante un error de emisión sin duplicar comprobantes) desde el detalle o en tanda desde **Xubio y lotes** (nunca invoca `/solicitarCAE`; la autorización ARCA se gestiona según la guía técnica).
   - **Vincular desde Xubio** (búsqueda individual o conciliación masiva API/CSV con descarga automática del PDF privado).
   - **Registrar manualmente** una factura, nota de crédito o nota de débito externa (PDF opcional para Xubio y obligatorio para otro origen).
   - Para el procedimiento completo de lotes Excel/CSV, API sólo lectura, emisión asistida y CAE/ARCA, consultá la [guía técnica y operativa de integración con Xubio](integracion-xubio-sistemas.md).
4. **Bloque unificado de envío del comprobante:** dentro de cada comprobante, abrí **Enviar o informar envío del comprobante**:
   - **Enviar comprobante por correo (con PDF adjunto):** envía el PDF vinculado directamente desde la plataforma al destinatario (editable sólo para ese envío) con nota adicional opcional de hasta 500 caracteres. Tiene un cooldown anti-duplicado de 60 segundos; si falla el correo, la factura y el PDF se conservan intactos y podés reintentar el envío sin reemitir.
   - **Informar envío realizado fuera del sistema:** deja trazabilidad de un correo enviado por fuera de la plataforma. En ambos casos, el titular recibe el aviso interno y puede registrar su acuse voluntario.
5. Para ajustar datos de un comprobante o incorporarle su PDF luego, usá **Modificar comprobante** con motivo.

![Detalle de solicitud de facturación con Exportar PDF, Estado de cobro, Comprobantes externos, bloque unificado de envío y Devolver con observación.](manuales-img/operario-facturacion-detalle.png)

*Ejemplo con datos sintéticos. El estado de cobro resume neto facturado, cobrado confirmado y restante por cobrar.*

### Verificar ingresos, cerrar con saldo pendiente y anular

- **Cobro pendiente automático:** si el solicitante informó un comprobante al presentar la solicitud, el sistema ya lo muestra como **Cobro #1 (Pendiente)** en **Cobros externos (ARS)**.
- **Verificación y rectificación:** revisá y aceptá el respaldo documental y luego abrí **Verificar ingreso** para confirmar o rechazar el cobro real (si la pantalla ofrece la confirmación conjunta de respaldo e ingreso, usala sólo tras verificar ambos). Si confirmaste un ingreso por error, usá **Rectificar ingreso** con motivo; para ajustes de datos o respaldo usá **Modificar cobro**.
- **Cerrar trámite (incluido cierre con saldo pendiente):** revisá **Pendientes y resolución**. El cierre exige factura vigente, neto positivo y cero observaciones o ingresos pendientes de verificación. Si existe **saldo pendiente de cobro**, el sistema muestra una advertencia y permite confirmar igualmente el cierre: los **cobros posteriores al cierre** pueden registrarse y verificarse desde el detalle **sin reabrir el trámite**.
- **Anular trámite:** requiere resolver ingresos pendientes de verificación e ingresar el motivo de anulación. Conserva el historial y los cobros registrados; la anulación fiscal se realiza en el sistema de facturación externo.

## Eventos públicos sin cuenta

Desde **Facturación → Eventos** (`/facturacion/eventos-gestion/`) administrás los eventos y congresos que reciben pedidos de facturación sin requerir cuenta local:

1. Elegí **+ Nuevo evento** (o **Editar** en uno existente) y definí nombre, identificador público (`slug`), fechas de vigencia, **Estado** (**Borrador**, **Activo** o **Cerrado**), centro de costo y producto/servicio por defecto, prefijo de detalle, código de acceso opcional, exigencia de comprobante de pago y **Modo de importe** (**Libre**, **Importe fijo** o **Categorías predefinidas** con sus montos).
2. Activá el evento cuando esté listo y usá **Copiar** sobre la URL pública para compartirla con los participantes.
3. Usá **Ver solicitudes** para abrir la bandeja filtrada por ese evento y **Emitir lote** para enviarlo directamente al Centro de Lotes Xubio.
4. **Seguimiento privado por token:** cada solicitud presentada sin cuenta genera un enlace privado temporal para el participante. Desde la tarjeta **Seguimiento privado del participante** en el detalle de la solicitud podés consultar su estado y reenviar o renovar el enlace por correo (con cooldown de 60 segundos) para que la persona corrija observaciones, cargue cobros o descargue su factura.

![Pantalla de administración de Eventos y congresos con estados, vigencia, modos de importe y acciones rápidas.](manuales-img/operario-eventos.png)

*Ejemplo con datos sintéticos. Los enlaces públicos sólo aceptan envíos cuando el evento está **Activo** y dentro de su vigencia.*

## Consultar reportes y rendición

Con consulta global, abrí **Reportes** para acceder a **Gastos → Ejecución del ejercicio**, **Gastos → Histórico y evolución** y **Facturación**. Todos los reportes ofrecen períodos unificados e **Imprimir A4**. Para el detalle completo de indicadores, comparativa por modalidad, ajuste por IPC y rankings por correo, consultá el [Manual de contabilidad](manual-contabilidad.md).

### Descargar la rendición contable de Gastos en ZIP

Abrí **Rendición contable (ZIP)** desde la bandeja de Gastos o **Rendición mensual (ZIP)** desde **Reportes → Gastos → Ejecución del ejercicio**:

1. Elegí el período por **Mes** o **Rango de fechas** y el **Alcance** (**Todos los pagados** o **Solo trámites cerrados**).
2. Desplegá **Filtros contables y opciones del paquete** para filtrar por **Centro de costo**, **Solicitante**, **Proveedor**, **Modalidad** (Compra directa o Reintegro), **Estado documental** (completos o con faltantes), marcar **Solo pagos con retención ATP**, elegir la organización de carpetas (**Por fecha de pago**, **Por centro de costo**, **Por solicitante** o **Por tipo de documento**) y marcar los documentos a incluir (**Comprobantes bancarios**, **Constancias ATP**, **Facturas y respaldos comerciales**).
3. Pulsá **Consultar período** para revisar el semáforo documental y los totales, y luego **Descargar paquete ZIP**. El archivo incluye los respaldos seleccionados, `indice.csv` y `resumen_rendicion.xlsx` (omitiendo CBU, alias y correos bancarios; tope: 500 pagos y 100 MiB).

## Uso en celular y avisos

Las bandejas y detalles se adaptan automáticamente a pantallas móviles con tarjetas legibles, controles táctiles de 44 px y cero desplazamiento horizontal. En escritorio o celular, el acceso **Avisos** abre el panel emergente de novedades recientes; desde **Avisos → Preferencias** podés elegir qué eventos recibir. [Consultar y personalizar avisos](manual-solicitante.md#avisos-emergentes-y-preferencias).

![Bandeja móvil de Gastos del operario en 390 px con filtros, pestañas de atención y descarga ZIP.](manuales-img/operario-movil.png)

*Vista móvil sintética (390 × 844 px) en tema claro.*
