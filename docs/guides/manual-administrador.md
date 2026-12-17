# Manual del administrador

**Asociación Cooperadora · UTN Facultad Regional Resistencia**

Usá esta guía para dar de alta cuentas, asignar perfiles, gestionar bloqueos, mantener los
catálogos y formularios e importar datos históricos. Desde la portada de Cooperadora, elegí
**Iniciar sesión** e ingresá con tu correo y contraseña.

[Altas e invitaciones](#altas-e-invitaciones) · [Perfiles](#asignar-perfiles) · [Bloqueos y suspensión](#bloqueos-y-suspensión) · [Configuración](#configurar-formularios-y-catálogos) · [Importar históricos](#importar-datos-históricos) · [Avisos](#personalizar-avisos)

**Administración de cuentas** abre **Solicitudes de cuenta** y **Usuarios**. **Configuración de
formularios** da acceso a **Configuración**, incluido el editor y la carga de datos históricos.
La consulta de reportes, la operación de trámites y las revisiones documentales dependen de
los permisos asignados para cada tarea.

## Altas e invitaciones

En **Inicio → Accesos directos**, la tarjeta **Solicitudes de cuenta** abre las altas pendientes.
En una instalación nueva, Sistemas prepara la primera cuenta de Administración por consola.
[Alta inicial de Administración](despliegue-produccion-utn.md#alta-inicial-de-administración).

### Evaluar una solicitud de cuenta

1. Abrí **Solicitudes de cuenta** y buscá el registro pendiente. Comprobá que corresponde a la
   persona que solicitó el acceso.
2. Revisá el estado del correo. La aprobación se habilita cuando la persona verificó su
   dirección. Si todavía falta la verificación, ayudala a reenviar el enlace desde el registro.
3. Usá **Aprobar solicitud** o **Rechazar solicitud**. El rechazo exige motivo. La aprobación
   habilita el perfil de **Solicitante**. Si la persona necesita tareas de operación, revisá sus
   perfiles desde **Usuarios**.

### Invitar a una persona

1. Abrí **Usuarios** y elegí **Nueva cuenta**. Cargá los datos de la persona y el correo que
   usará para ingresar.
2. Elegí **Crear y enviar invitación**. La persona abre el enlace, define su contraseña y
   confirma su correo. Su cuenta queda pendiente de aprobación administrativa.
3. Cuando el correo esté verificado, volvé a **Solicitudes de cuenta** para evaluar el alta.
   Para asignar otros perfiles, usá **Gestionar perfiles** en la ficha.
4. Si hace falta volver a enviar la invitación, abrí la ficha de la cuenta y usá el reenvío
   cuando esté disponible. La entrega del correo depende de la configuración del entorno.

La invitación no requiere que Administración defina ni comparta la contraseña de la persona.

## Asignar perfiles

1. En **Usuarios**, buscá por nombre o correo y abrí la ficha correcta. Revisá estado de
   aprobación, verificación de correo y actividad.
2. Elegí **Gestionar perfiles**. Seleccioná los perfiles que corresponden a las tareas de esa
   persona, ingresá un motivo y pulsá **Guardar perfiles**.
3. Verificá el resultado en la ficha y en el historial. Si otra persona cambió los perfiles
   mientras tenías la pantalla abierta, recargá y revisá la selección antes de guardar.

| Tarea | Perfil visible que conviene revisar |
| --- | --- |
| Presentar y seguir trámites propios | **Solicitante** |
| Evaluar gastos o registrar pagos externos | **Operación de gastos** o **Registro de pagos**, según la tarea |
| Cerrar gastos o gestionar excepciones de mora | **Cierre de gastos** (junto con visibilidad del trámite y consulta documental) o **Excepciones por urgencia de gastos** (junto con consulta global de gastos) |
| Operar facturación o confirmar cobros | **Operación de facturación** o **Verificación de cobros**, según la tarea |
| Incorporar, revisar, consultar o descargar respaldos | **Aporte documental**, **Revisión documental**, **Consulta documental** o **Descarga documental**, según la tarea |
| Consultar listados y reportes globales | **Lectura global de gastos** o **Lectura global de facturación** |
| Cerrar, anular o regularizar respaldos de facturación | **Cierre y regularización de facturación** y los permisos documentales que exija la acción |
| Administrar cuentas o editar formularios | **Administración de cuentas** o **Configuración de formularios**, según la tarea |

La ficha muestra los 16 perfiles del catálogo administrable. Asignar perfiles por sí solo no
aprueba, verifica ni reactiva una cuenta.

## Bloqueos y suspensión

![Listado de Permisos filtrado por una cuenta de ejemplo con Gastos y Facturación habilitados.](manuales-img/administrador.png)

*Ejemplo con datos ficticios. Revisá el nombre y el correo antes de guardar una medida.*

| Si necesitás… | Usá… | Qué efecto tiene |
| --- | --- | --- |
| Impedir nuevas altas en uno o ambos circuitos | **Permisos → Gestionar** | Impide presentar en los circuitos seleccionados. La cuenta conserva el acceso y las acciones permitidas sobre trámites existentes. |
| Suspender el acceso de la persona al sistema | **Desactivar cuenta** | La cuenta deja de estar activa. Su historia y trámites se conservan. |
| Resolver una urgencia frente a la mora documental de Gastos | **Excepción por urgencia**, con el perfil específico y consulta global de gastos | Suspende temporalmente el bloqueo automático por mora. Administración sigue gestionando por separado los bloqueos de presentación. |

**Bloquear o habilitar por circuito.** En **Gestión → Permisos**, usá la búsqueda por nombre o
correo y los filtros por circuito o estado (el listado está paginado) y elegí **Gestionar**. Marcá
**Bloquear** o **Habilitar** en los circuitos que corresponda. Si la mora impide presentar, podés
habilitar un cupo temporal de una solicitud por defecto y ajustar la cantidad. Completá el motivo
si corresponde, guardá los permisos y verificá el historial. Si Gastos está habilitado por una
excepción ante la mora, el detalle muestra su vencimiento.

**Ajustar el bloqueo automático por circuito.** Con permiso de configuración, abrí
**Configuración → Parámetros y bloqueos**. En **Gastos**, definí el máximo de compras
directas con rendición vencida permitido antes del bloqueo. Usá `0` para bloquear desde
el primer vencimiento. En **Facturación**, el bloqueo arranca desactivado. Podés marcar
**Activar bloqueo automático** y ajustar el límite de solicitudes sin cobro. Guardá los
cambios y consultá su historial en la misma sección.

**Desactivar o reactivar.** Abrí la acción en la ficha, verificá la cuenta e indicá el motivo.
Al reactivarse, la persona debe volver a ingresar. La reactivación conserva el estado de
aprobación y de verificación del correo. El sistema protege al último administrador habilitado.

Para corregir datos de identificación, usá **Editar datos** y revisá el historial de la ficha
tras guardar.

## Configurar formularios y catálogos

En **Gestión → Configuración**, el menú agrupa las secciones según tus permisos.

- **Catálogos** reúne **Centros de costo** y **Proveedores frecuentes**. Buscá por nombre y
  filtrá por activos o inactivos. El catálogo de proveedores también admite búsqueda por CUIT y
  requiere el perfil **Registro de pagos**. El sistema reserva el CBU, alias y correo bancario
  para los perfiles autorizados. Al desactivar un centro, los trámites anteriores conservan su
  referencia. Sistemas puede cargar los centros oficiales con `manage.py precargar_centros_costo`.
- **Reglas y formularios** reúne **Parámetros y bloqueos** y **Formularios**. Ahí se ajustan los
  límites de mora de ambos circuitos, la base de referencia para el recordatorio de retención ATP
  y los campos de cada formulario. El importe efectivamente retenido se carga al registrar el pago.
- **Datos históricos** contiene **Históricos e inflación**, con las planillas de ambos circuitos
  y la serie mensual de IPC.

Para ajustar formularios:

1. En **Configuración → Formularios**, elegí **Gastos** o **Facturación**. Usá **Editar** para
   ajustar etiquetas o ayudas de los campos existentes. Los campos protegidos conservan las
   condiciones que muestra el editor.
2. Usá **Agregar campo** si necesitás solicitar información adicional. Retirar un campo de las
   nuevas solicitudes conserva las respuestas históricas. Si cambiás una etiqueta de lista, mantené
   su código para identificar la opción existente.
3. Después de guardar, abrí de nuevo el formulario de solicitud y verificá que el cambio se vea
   como esperabas. Un formulario que quedó abierto antes del cambio puede pedir que lo vuelvas a
   abrir.

Para la consulta y lectura de indicadores, usá la [sección de reportes del manual del
operario](manual-operario.md#consultar-reportes). Si se necesita configurar el correo de la
instalación, Sistemas puede consultar la [guía técnica de acceso
local](acceso-local.md#2-configuración-de-entorno).

## Importar datos históricos

1. En **Configuración → Datos históricos → Históricos e inflación**, elegí **Gastos históricos**
   o **Facturación histórica**.
2. Prepará un CSV o XLSX de hasta 5 MiB y 20.000 filas. Incluí una solicitud cerrada por fila,
   gestionada fuera de la aplicación.
   - Para **Gastos**, incluí las columnas **Fecha** e **Importe**. También podés incluir
     **Centro de costo**, **Concepto** y **Estado**.
   - Para **Facturación**, abrí **Formato de la planilla de facturación** y copiá los 17
     encabezados en el orden indicado, empezando por **Marca temporal**. Completá la fecha de
     presentación y el importe solicitado en pesos, positivo y con hasta dos decimales.
     Conservá las demás columnas aunque sus celdas estén vacías.
3. Subí el archivo y elegí **Revisar planilla**. Comprobá las filas listas para importar, las
   duplicadas y las incidencias. **Confirmar importación** incorpora las filas válidas nuevas.
4. En **Lotes importados**, verificá el circuito, la cobertura y el estado del lote. Podés usar
   **Anular lote** para retirarlo de los cálculos y **Reactivar lote** para volver a incluirlo.

Cada circuito conserva sus lotes para reportes. Los históricos de Gastos se consultan en
**Reportes → Gastos → Histórico y evolución** y los de Facturación aportan al conteo y a los
importes solicitados en **Reportes → Facturación**. Las solicitudes importadas se consultan de
forma agregada en esos reportes. En **Índice de precios (IPC)** podés importar o completar la
serie mensual que usa el reporte de Gastos. [Formato y efecto de la importación](../specs/017-matias-historicos-proyecciones.md)

## Personalizar avisos

Si tenés acceso a **Avisos**, podés cambiar tus propias preferencias. Abrí
**Avisos → Preferencias**, elegí los eventos que querés recibir y seleccioná
**Guardar preferencias**. La elección se aplica a los avisos futuros de la bandeja y al
correo cuando ese canal está habilitado. [Consultar y marcar avisos](manual-solicitante.md#consultar-y-personalizar-avisos)
