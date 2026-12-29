# Manual de contabilidad

**SysCoop · Asociación Cooperadora — UTN Facultad Regional Resistencia**

Usá esta guía si tenés asignado el perfil **Contabilidad**, diseñado para el equipo contable y auditoría con **sólo lectura global en Gastos y Facturación, acceso completo a reportes e históricos y descarga masiva de respaldos en ZIP y PDF**, sin acciones de creación ni modificación de trámites.

[Alcance y menú](#alcance-del-perfil-y-menú-disponible) · [Consulta de bandejas y ZIPs](#consulta-de-gastos-y-facturación-y-descarga-zip) · [Ejecución de Gastos](#ejecución-del-ejercicio-de-gastos) · [Histórico y evolución (IPC)](#reporte-histórico-y-evolución-ipc) · [Reporte de Facturación](#reporte-de-facturación-y-descarga-documental) · [Impresión y avisos](#impresión-a4-y-avisos)

---

## Alcance del perfil y menú disponible

El perfil **Contabilidad** reúne en una única asignación administrativa las capacidades de consulta global de ambos circuitos y descarga documental autorizada.

| Podés hacer con el perfil Contabilidad | Restringido (sólo lectura garantizada en servidor) |
| --- | --- |
| Consultar todas las solicitudes de **Gastos** y **Facturación**, sus estados, importes, pagos, comprobantes, cobros e historiales. | Presentar nuevas solicitudes de Gastos o Facturación. |
| Ver y descargar respaldos documentales vigentes (facturas, comprobantes bancarios, constancias ATP, recibos de cobro) y **Exportar PDF** en Facturación. | Evaluar, aceptar, observar, postergar, rechazar, revertir, cerrar o anular trámites. |
| Descargar paquetes masivos **ZIP** desde las bandejas de Gastos y Facturación, desde **Rendición contable (ZIP)** y desde **Documentación (ZIP)**. | Registrar o rectificar pagos externos, comprobantes Xubio, cobros, revisiones documentales o envíos por correo. |
| Consultar todos los reportes directivos (**Ejecución del ejercicio**, **Histórico y evolución** y **Reporte de facturación**) e imprimir en **A4**. | Acceder a datos bancarios privados (CBU/alias ni correo bancario de proveedores frecuentes) o modificar cuentas, parámetros, catálogos, históricos e IPC. |

### Menú lateral reducido

Al iniciar sesión, la barra lateral muestra únicamente los accesos pertinentes para tu tarea:

- **Trámites:** **Consultar gastos** y **Consultar facturación**.
- **Gestión:** **Reportes**.
- **Cuenta:** **Inicio** (con indicadores globales informativos), **Avisos** y el menú inferior de cuenta (**Mi cuenta**, **Cambiar contraseña**, **Tema** y **Cerrar sesión**).

No aparecen botones de creación (**Nueva solicitud**) ni secciones administrativas (**Usuarios**, **Configuración**).

## Consulta de Gastos y Facturación y descarga ZIP

### Bandeja de Gastos (`/gastos/`) y descarga ZIP

1. Abrí **Consultar gastos**. Podés buscar por concepto, número, nombre o correo del solicitante, filtrar por estado y desplegar **Filtros avanzados** para acotar por tipo de fecha y **Período unificado** (**Día exacto**, **Mes**, **Trimestre**, **Cuatrimestre**, **Semestre**, **Año** o **Rango de fechas**).
2. En cada fila elegí **Ver detalle ›** para inspeccionar importes, retención ATP, pago externo registrado, historial y respaldos (donde también disponés de **Descargar documentos (ZIP)** para ese expediente individual).
3. **Descarga masiva desde la bandeja:** tildá solicitudes específicas (o **Seleccionar página**) y pulsá **Descargar ZIP seleccionadas**, o descargá todo el conjunto filtrado con **Descargar ZIP filtradas**. El paquete admite solicitudes pagadas o aún sin pago (tope: **250 solicitudes**, **1.000 archivos** y **100 MiB**), organiza una carpeta por trámite e incluye un `indice.csv`.
4. Para descargar la **Rendición contable (ZIP)** con `resumen_rendicion.xlsx` y filtros contables adicionales, usá el botón superior **Rendición contable (ZIP)** (ver [Rendición contable de Gastos](#descargar-la-rendición-contable-de-gastos-en-zip)).

![Bandeja de Gastos vista con el perfil Contabilidad: menú lateral reducido, acciones de sólo lectura y barra de descarga ZIP.](manuales-img/contabilidad-bandeja.png)

*Ejemplo con datos sintéticos. Las filas muestran **Ver detalle ›** en lugar de acciones de decisión o pago.*

### Bandeja de Facturación (`/facturacion/`) y descarga ZIP por categorías

1. Abrí **Consultar facturación**. Podés buscar por número, solicitante, receptor o CUIT y combinar filtros por estado, **Origen** (internas o eventos públicos), **Evento** y **Período unificado**.
2. Al abrir un detalle disponés del botón **Exportar PDF** (ficha resumen de la solicitud), del bloque **Estado de cobro**, de los comprobantes externos (con visor y descarga de PDF) y del historial de cobros verificados.
3. **Descarga masiva desde la bandeja:** desplegá **Descargar documentación (ZIP)**, elegí las categorías que necesitás incluir (**Facturas emitidas**, **Notas de crédito y débito**, **Comprobantes de pago** y/o **PDF resumen de cada solicitud**) y pulsá **Descargar ZIP seleccionadas** (según las casillas tildadas en el listado) o **Descargar ZIP filtradas** (tope: **250 solicitudes**, **1.000 archivos** y **100 MiB**, con una carpeta por solicitud y un `indice.csv`).

## Ejecución del ejercicio de Gastos

Desde **Reportes → Gastos → Ejecución del ejercicio** (`/gestion/reportes/gastos/`) controlás el gasto ejecutado, los compromisos y las retenciones del ejercicio:

- **Indicadores principales:** **Gasto bruto ejecutado** (desglosado en **Neto** + **Retención ATP**), **Comprometido por pagar**, **Retenciones ATP del período** y **Pendientes hoy** (facturas definitivas y constancias ATP pendientes a nivel global).
- **Períodos unificados y filtros:** usá el selector de **Ejercicio** y las píldoras rápidas (**Año completo**, **1°/2°/3° Cuatr.**, **Mes anterior**), o desplegá **Más filtros** para elegir **Período detallado** (cuatrimestres, trimestres, semestres, mes específico, día exacto o rango de fechas), **Modalidad** y **Centro de costo**.
- **Gráficos y desglose:** **Evolución por cuatrimestre** (neto transferido + retención ATP apilados) y **Top centros de costo del período**, seguidos del **Desglose por centro de costo** completo.
- **Comparativa por modalidad (Compra directa vs. Reintegro):** muestra la barra de participación porcentual sobre el gasto bruto pagado del período y el cuadro completo con **Participación (%)**, **Solicitudes**, **Comprometido**, **Bruto pagado**, **Retención ATP** y **Neto transferido** para cada modalidad. Podés pulsar **Filtrar** en cualquiera de las dos filas para enfocar todo el reporte en esa modalidad y volver a pulsar **Quitar filtro** para restaurar el total.

![Reporte de Ejecución del ejercicio de Gastos con gráficos de evolución y tabla Comparativa por modalidad.](manuales-img/contabilidad-ejecucion-gastos.png)

*Ejemplo con datos sintéticos. La comparativa distingue peso porcentual, retenciones ATP y montos entre Compra directa y Reintegro.*

### Descargar la rendición contable de Gastos en ZIP

Pulsá **Rendición mensual (ZIP)** en la cabecera del reporte (o **Rendición contable (ZIP)** desde la bandeja de Gastos):

1. Seleccioná el período por **Mes** o **Rango de fechas** y el **Alcance** (**Todos los pagados** o **Solo trámites cerrados**).
2. En **Filtros contables y opciones del paquete**, combiná **Centro de costo**, **Solicitante**, **Proveedor**, **Modalidad**, **Estado documental** (completos o con faltantes), **Solo pagos con retención ATP**, la organización de carpetas (**Por fecha de pago**, **Por centro de costo**, **Por solicitante** o **Por tipo de documento**) y los tipos de respaldo (**Comprobantes bancarios**, **Constancias ATP**, **Facturas y respaldos comerciales**).
3. Pulsá **Consultar período**, revisá la vista previa con el semáforo documental (**Banco**, **Factura**, **ATP**) y descargá con **Descargar paquete ZIP**. El paquete contiene los respaldos disponibles, `indice.csv` y `resumen_rendicion.xlsx` (omitiendo CBU, alias y correos de comprobantes; tope operativo: **500 pagos y 100 MiB**).

## Reporte Histórico y evolución (IPC)

Abrí **Reportes → Gastos → Histórico y evolución** (`/gestion/reportes/historicos/`) para analizar series plurianuales combinando planillas históricas importadas y solicitudes registradas en el sistema:

- **Serie combinada sin doble conteo:** toma los lotes históricos activos hasta la última fecha importada (inclusive) y continúa con las solicitudes operativas del sistema a partir del día siguiente. En **Más filtros** podés elegir **Fuente** (`Serie combinada`, `Solo histórico importado` o `Solo solicitudes del sistema`), definir años o rango exacto de fechas y excluir años atípicos.
- **Valuación en Pesos constantes (IPC) por defecto:** cuando todos los meses con actividad del período filtrado tienen su índice IPC cargado, el reporte abre automáticamente en **Pesos constantes (IPC)** ajustados al último mes con índice disponible (indicado en **Base IPC**). Podés alternar en cualquier momento a **Pesos nominales** desde las píldoras de **Valuación**.
- **Fallback total a pesos nominales:** si falta al menos un mes de IPC dentro del período consultado, el reporte cambia íntegramente a **Pesos nominales** y muestra una advertencia con el listado de los meses faltantes. De este modo nunca se mezclan importes nominales con ajustados ni se interpolan índices; avisá a Administración para cargar los meses faltantes en **Configuración → Históricos e inflación**.
- **Referencias orientativas a precios de hoy:** con cobertura completa de IPC, el bloque proyecta el promedio mensual real del período filtrado a **3, 6 y 12 meses** a precios constantes (orden de magnitud orientativo, sin estimar inflación futura ni constituir presupuesto aprobado).
- **Distribución por correo del solicitante (correo normalizado):** combina solicitudes históricas con correo válido y solicitudes del sistema normalizando cada dirección en minúsculas y sin espacios. El ranking y su tabla desplegable informan por separado cuántas solicitudes provienen del **Histórico** y cuántas del **Sistema**. Los registros sin correo válido se informan en una nota aparte y nunca se agrupan por nombre ni bajo un ítem genérico.

![Reporte Histórico y evolución de Gastos en Pesos constantes IPC por defecto con indicadores, evolución anual y centros de costo.](manuales-img/contabilidad-historicos-ipc.png)

*Ejemplo con datos sintéticos. Desplazando hacia abajo se consultan la estacionalidad mensual, las referencias a 3/6/12 meses y la distribución por correo normalizado.*

## Reporte de Facturación y descarga documental

Abrí **Reportes → Facturación** (`/gestion/reportes/facturacion/`) para revisar la demanda, la facturación neta y el grado de cobranza:

- **Períodos unificados:** seleccioná el **Año de presentación** y el tramo (**Año completo**, cuatrimestres o trimestres), o desplegá **Más filtros** para consultar por **Semestres**, **Mes**, **Día exacto** o **Rango de fechas**.
- **Indicadores y evolución:** cantidad de solicitudes, **Importe solicitado**, **Facturado neto**, **Cobrado confirmado**, solicitud promedio, factura promedio y mediana, junto a los gráficos de volumen e importes y la tabla desplegable **Ver cifras por período**. Los lotes históricos activos de Facturación se suman al conteo y al importe solicitado; el facturado neto y lo cobrado confirmado corresponden a los registros del sistema.
- **Demanda por grupo y seguimiento operativo:** rankings ordenables por cantidad, importe solicitado o facturado neto (por centro de costo y por correo solicitante), más el cuadro de pendientes de Cooperadora/solicitante, **Saldo por confirmar** y **Excedente confirmado**.
- **Descarga documental por período (`Documentación (ZIP)`):** pulsá **Documentación (ZIP)** en la cabecera del reporte. La pantalla precarga el rango de fechas consultado (ajustable antes de confirmar) sobre la fecha de presentación de cada solicitud y genera un ZIP con una carpeta por trámite y un `indice.csv` (tope operativo: **1.000 archivos y 100 MiB**).

![Reporte de Facturación visto con el perfil Contabilidad mostrando indicadores clave, gráficos y el acceso a Documentación ZIP.](manuales-img/contabilidad-reporte-facturacion.png)

*Ejemplo con datos sintéticos. El botón **Documentación (ZIP)** traslada automáticamente el período seleccionado a la pantalla de descarga.*

## Impresión A4 y avisos

- **Imprimir A4:** los tres reportes directivos incluyen el botón **Imprimir A4**, que aplica automáticamente el encabezado institucional de Cooperadora y la paleta clara de impresión para generar papel o PDF limpio desde el navegador, incluso si trabajás en tema oscuro.
- **Avisos:** desde **Avisos** podés abrir el panel emergente de novedades o configurar en **Avisos → Preferencias** qué notificaciones recibir.
