# Manual del administrador

**SysCoop · Asociación Cooperadora — UTN Facultad Regional Resistencia**

Usá esta guía para aprobar solicitudes de cuenta, invitar usuarios, asignar los 17 perfiles administrables, gestionar bloqueos y cupos temporales, configurar parámetros de mora y plazos de rendición, mantener catálogos y formularios e importar datos históricos y series de IPC.

[Menú Usuarios y altas](#menú-usuarios-altas-e-invitaciones) · [Asignar perfiles (17)](#asignar-perfiles-catálogo-de-17-perfiles) · [Bloqueos y suspensión](#bloqueos-cupos-y-suspensión) · [Configuración y parámetros](#configurar-parámetros-catálogos-y-formularios) · [Históricos e IPC](#importar-datos-históricos-y-serie-ipc) · [Avisos y guías técnicas](#avisos-y-referencias-para-sistemas-utn)

---

## Menú Usuarios, altas e invitaciones

Desde la portada de Cooperadora, elegí **Iniciar sesión** e ingresá con tu correo y contraseña.

En el menú lateral bajo **Gestión**, el acceso **Usuarios** reúne las tres subsecciones de administración de cuentas mediante pestañas superiores:

- **Usuarios:** padrón de cuentas locales, alta por invitación (**+ Nueva cuenta**), edición de datos, asignación de perfiles y actividad.
- **Solicitudes de cuenta:** altas autogestionadas pendientes de aprobación administrativa.
- **Permisos:** bloqueos de presentación por circuito y cupos temporales por solicitante.

*(Si una cuenta sólo tiene el perfil **Configuración de formularios** sin **Administración de cuentas**, el menú lateral muestra directamente el enlace **Permisos** y **Configuración**.)*

![Sección Usuarios agrupada con las pestañas Usuarios, Solicitudes de cuenta y Permisos.](manuales-img/administrador.png)

*Ejemplo con datos sintéticos. Desde la barra superior alternás entre padrón de usuarios, solicitudes pendientes y permisos por circuito.*

En una instalación nueva, Sistemas UTN prepara la primera cuenta de Administración por consola. Consultá [Alta inicial de Administración](despliegue-produccion-utn.md#alta-inicial-de-administración).

### Evaluar una solicitud de cuenta

1. Abrí **Usuarios → Solicitudes de cuenta** y ubicá el registro pendiente. Comprobá que corresponde a la persona que pidió acceso.
2. Verificá que el correo figure **Verificado** (la aprobación se habilita recién tras confirmar el enlace). Si falta la verificación, indicale que reenvíe el enlace desde el registro.
3. Elegí **Aprobar solicitud** o **Rechazar solicitud** (el rechazo exige motivo). Aprobar habilita el perfil **Solicitante**; si requiere funciones operativas, contables o administrativas, revisá sus perfiles desde la pestaña **Usuarios**.

### Invitar a una persona

1. En **Usuarios → Usuarios**, elegí **+ Nueva cuenta**. Cargá nombre completo, correo electrónico y datos opcionales.
2. Elegí **Crear y enviar invitación**. La persona recibe un enlace para definir su contraseña y confirmar su correo; su cuenta queda pendiente de aprobación administrativa.
3. Una vez verificado el correo, evaluá el alta en **Solicitudes de cuenta** y luego ajustá perfiles desde **Gestionar perfiles**. Si necesitás reenviar la invitación, usá el botón correspondiente en la ficha de la cuenta.

## Asignar perfiles (catálogo de 17 perfiles)

1. En **Usuarios**, buscá por nombre, correo o área habitual y abrí **Ver ficha ›**. Revisá el estado de aprobación, la verificación del correo y la actividad.
2. Elegí **Gestionar perfiles**, marcá los perfiles que correspondan a la función de la persona, ingresá un **Motivo** obligatorio y pulsá **Guardar perfiles**.
3. Verificá el cambio en la ficha y su historial. Si otro administrador modificó perfiles mientras tenías el formulario abierto, recargá antes de guardar.

El catálogo fijo ofrece **17 perfiles administrables**, agrupados por área funcional:

| Grupo | Perfiles del catálogo | Alcance principal |
| --- | --- | --- |
| **Acceso y administración** | **Solicitante**, **Contabilidad**, **Administración de cuentas**, **Configuración de formularios** | Presentación propia (`Solicitante`); **sólo lectura global en Gastos y Facturación, reportes, históricos y descargas ZIP/PDF sin modificación** (`Contabilidad`, ver [Manual de contabilidad](manual-contabilidad.md)); gestión de cuentas y perfiles (`Administración de cuentas`); parámetros, catálogos, formularios e históricos (`Configuración de formularios`). |
| **Gastos y pagos** | **Operación de gastos**, **Registro de pagos**, **Cierre de gastos**, **Excepciones por urgencia de gastos**, **Lectura global de gastos** | Consulta y decisión de gastos, registro/rectificación de pagos externos y catálogo de proveedores, cierre administrativo (requiere visibilidad y consulta documental), excepciones temporales por mora (junto con consulta global) y lectura global. |
| **Facturación y cobros** | **Operación de facturación**, **Lectura global de facturación**, **Verificación de cobros**, **Cierre y regularización de facturación** | Consulta, observación y registro/emisión externa de facturas y cobros; lectura global; verificación y rectificación de ingresos; cierre, anulación y actualización de respaldos. |
| **Documentación** | **Aporte documental**, **Revisión documental**, **Consulta documental**, **Descarga documental** | Incorporación, revisión de conformidad, lectura de metadatos y visualización/descarga autorizada de archivos y paquetes ZIP. |

![Pantalla Gestionar perfiles mostrando el catálogo de 17 perfiles con Contabilidad seleccionado.](manuales-img/administrador-perfiles.png)

*Ejemplo con datos sintéticos. Un administrador no puede modificar sus propios perfiles y el sistema protege siempre al último administrador local habilitado.*

Asignar o quitar perfiles **no aprueba, verifica ni activa** una cuenta.

## Bloqueos, cupos y suspensión

| Si necesitás… | Dónde hacerlo | Efecto |
| --- | --- | --- |
| Impedir nuevas solicitudes en Gastos y/o Facturación | **Usuarios → Permisos → Gestionar** | Bloquea nuevas presentaciones en los circuitos elegidos. La cuenta conserva acceso y acciones permitidas sobre sus trámites existentes. |
| Habilitar presentaciones excepcionales con mora en Gastos | **Usuarios → Permisos → Gestionar** | Permite asignar un **cupo temporal** (una solicitud por defecto, ajustable) sin borrar las rendiciones vencidas. |
| Resolver una urgencia temporal por mora documental | **Excepción por urgencia** (perfil específico + consulta global de Gastos) | Suspende temporalmente el bloqueo automático por mora hasta una fecha límite, conservando la rendición pendiente. |
| Suspender el acceso completo al sistema | **Ficha del usuario → Desactivar cuenta** | Desactiva el ingreso conservando historial y trámites. Al reactivar, la persona vuelve a iniciar sesión; el sistema impide desactivar al último administrador habilitado. |

En **Usuarios → Permisos**, buscá por nombre o correo, filtrá por circuito o estado y elegí **Gestionar** para bloquear, habilitar o asignar cupo temporal con trazabilidad en el historial. Para corregir nombre, correo, área, CUIT/CUIL o legajo de una cuenta, usá **Editar datos** desde la ficha.

## Configurar parámetros, catálogos y formularios

En **Gestión → Configuración**, las opciones se agrupan en tres bloques según tus permisos:

### 1. Catálogos

- **Centros de costo:** administra el listado activo para imputar gastos y reportes. El repositorio incluye **34 centros de costo oficiales** que Sistemas puede precargar de forma idempotente con `manage.py precargar_centros_costo`. Buscá por nombre o sinónimos y filtrá por activos/inactivos; desactivar un centro preserva las referencias históricas en trámites previos.
- **Proveedores frecuentes:** disponible con el perfil **Registro de pagos**. Permite cargar y mantener proveedores habituales (nombre/razón social, CUIT/CUIL, CBU o alias y correo para comprobantes). Este catálogo está habilitado **únicamente para Compra directa en Gastos** (no aplica a reintegros) y mantiene resguardados el CBU/alias y el correo bancario para los perfiles autorizados.

### 2. Reglas y formularios

#### Parámetros y bloqueos (`/gestion/configuracion/GASTO/?seccion=parametros`)

Reúne todas las reglas operativas con historial auditable de cada cambio:

- **Base imponible de referencia para retención ATP:** importe umbral que dispara el recordatorio preventivo al registrar pagos externos en Gastos (no aplica una alícuota automática).
- **Bloqueo por mora — Gastos:** define la cantidad máxima de compras directas con rendición de factura definitiva vencida antes de bloquear nuevas presentaciones. Usá `0` para bloquear desde el primer vencimiento.
- **Plazos de rendición y recordatorio — Gastos:** permite ajustar en pantalla cuatro parámetros sin intervención de código:
  - **Plazo general de rendición (días):** días corridos desde la fecha de pago (`1` a `365`; por defecto `15`).
  - **Ventana de fin de mes (últimos días):** cantidad de últimos días del mes que habilitan el plazo ampliado (`1` a `28`; por defecto `7`).
  - **Día límite del mes siguiente:** día tope del mes siguiente para pagos efectuados en esa ventana (`1` a `28`; por defecto `15`).
  - **Anticipación del recordatorio (días):** días previos al vencimiento para el aviso automático por correo (`1` a `30`; por defecto `3`).
  - **Regla de preservación:** los cambios **sólo aplican a pagos nuevos** (cada pago ya registrado conserva sus plazos congelados) y **siempre prevalece la fecha límite más favorable** para el titular.
- **Bloqueo por mora — Facturación:** optativo; inicia **Desactivado**. Podés activarlo mediante el interruptor y definir el límite entero (desde `1`) de solicitudes abiertas con factura emitida y sin cobros registrados antes de bloquear nuevas presentaciones.
- **Integración con Xubio (sólo lectura):** muestra el estado efectivo de las variables `XUBIO_*` del servidor (carril activo, modo de emisión, punto de venta, CAE obligatorio y cantidad de mapeos) sin exponer credenciales ni secretos.

![Pantalla de Configuración en Parámetros y bloqueos mostrando Bloqueo por mora y Plazos de rendición de Gastos.](manuales-img/administrador-parametros.png)

*Ejemplo con datos sintéticos. Cada sección conserva un historial paginado de modificaciones con fecha y autor.*

#### Formularios

En **Configuración → Formularios**, elegí **Gastos** o **Facturación** para administrar campos adicionales y ajustar etiquetas o textos de ayuda de los campos base:

1. Usá **Agregar campo** para solicitar información adicional (texto, número, fecha, lista o adjunto).
2. Retirar un campo de nuevas presentaciones conserva intactas las respuestas históricas. Si cambiás la etiqueta de una opción de lista, conservá su código interno.
3. Después de guardar, abrí el formulario del circuito para comprobar el resultado.

## Importar datos históricos y serie IPC

En **Configuración → Datos históricos → Históricos e inflación** (`/gestion/configuracion/historicos/`) disponés de tres pestañas:

1. **Gastos históricos:** subí un archivo `.xlsx` o `.csv` (hasta 5 MiB y 20.000 filas) con una solicitud cerrada por fila gestionada fuera del sistema. Columnas principales: **Fecha**, **Importe**, **Centro de costo**, **Concepto**, **Estado** y la columna opcional de **Correo** del solicitante (se normaliza en minúsculas y sin espacios para alimentar el ranking combinado por correo en reportes, sin crear trámites operativos ni almacenar CBU/alias).
2. **Facturación histórica:** desplegá **Formato de la planilla de facturación** y respetá los **17 encabezados oficiales** (comenzando por **Marca temporal**). El reporte utiliza fecha de presentación, importe solicitado, centro de costo y correo válido normalizado del solicitante; el resto de las columnas permite detectar filas duplicadas.
3. **Vista previa y lotes:** elegí **Revisar planilla** para controlar filas válidas, duplicadas e incidencias antes de pulsar **Confirmar importación**. En **Lotes importados** podés usar **Anular lote** o **Reactivar lote** en cualquier momento sin perder auditoría.
4. **Índice de precios (IPC):**
   - Usá **Importar CSV** para cargar el archivo oficial del INDEC (`serie_ipc_divisiones.csv`, extrae automáticamente el **Nivel general nacional**) o un CSV propio con formato `AAAA-MM`.
   - Para actualizaciones mensuales rápidas, elegí **+ Agregar mes**, ingresá el mes, año y el porcentaje de inflación mensual publicado por el INDEC (por ejemplo `2,2`) y el sistema encadena automáticamente el nivel del índice.
   - Con la serie completa, el reporte **Histórico y evolución** abre por defecto en **Pesos constantes (IPC)**; si faltara algún mes del período filtrado, cae íntegramente a **Pesos nominales** avisando qué meses faltan cargar.

![Sección Históricos e inflación mostrando la carga de planillas de gastos históricos, el lote importado activo y la pestaña Índice de precios (IPC).](manuales-img/administrador-historicos.png)

*Ejemplo con datos sintéticos. Los lotes anulados se retiran de los reportes sin eliminar el registro de auditoría.*

## Avisos y referencias para Sistemas UTN

- **Avisos personales:** abrí **Avisos → Preferencias** para elegir tus notificaciones ([panel y preferencias](manual-solicitante.md#avisos-emergentes-y-preferencias)).
- **Operación diaria y reportes:** consultá el [Manual del operario](manual-operario.md) y el [Manual de contabilidad](manual-contabilidad.md).
- **Despliegue, variables de entorno y Xubio (Sistemas UTN):** consultá la [Guía de despliegue y traspaso a Sistemas UTN](despliegue-produccion-utn.md), el [Manual técnico y operativo de integración con Xubio](integracion-xubio-sistemas.md) y la [Guía de acceso local](acceso-local.md#2-configuración-de-entorno).
