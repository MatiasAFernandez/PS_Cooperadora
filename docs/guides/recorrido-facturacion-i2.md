# Recorrido local de facturación — solicitudes y comprobantes externos

> Registro histórico de I2. El adaptador de demostración de este recorrido se retiró de la versión actual.

## Acceso y atención — ajuste de #80/#78/#87

### Presentación visual

Facturación reutiliza la tipografía Montserrat, la grilla de 1140 px y los tokens
de la [guía institucional](../visual-guide/README.md), igual que el circuito de
gastos. El listado agrupa filtros y tarjetas de atención; el detalle separa datos,
comprobantes, cobros, resolución e historial en paneles. Los formularios usan dos
columnas en escritorio y una en pantallas pequeñas. Los controles tienen una
altura mínima de 44 px; las tablas conservan desplazamiento horizontal.

Las píldoras acompañan el texto del estado: observaciones y cobros pendientes en
ámbar, ingresos confirmados en verde, rechazados en rojo y trámites terminales
en neutro. La revisión documental y la confirmación del ingreso siguen siendo
acciones independientes; el color no modifica permisos ni condiciones de cierre.

### Recorrido de atención

El solicitante entra por Solicitud de Facturación; Nueva solicitud permanece
dentro del listado. Las tarjetas previas a los filtros muestran como máximo
dos trámites con acciones propias; Cooperadora ve hasta tres y su siguiente
acción. El detalle comienza con las acciones inmediatas. El listado muestra
cuatro filas con desplazamiento vertical, manteniendo paginación y filtros.

En el formulario, elegir Sí en comprobante de pago exige fecha, número de
operación y archivo con cualquier medio o cuenta. Elegir No oculta los datos
de la operación. Alternar no borra lo
escrito en pantalla. Opción 35 ya no se ofrece para nuevas cargas/correcciones.

En Cobros externos, abrir **Modificar cobro** e indicar el motivo. Si sólo
cambia el documento vinculado de un ingreso confirmado, se conserva la
confirmación. Si cambian sus datos, se rectifica la confirmación previa y
Cooperadora revisa el documento y verifica el importe corregido. El historial
conserva las versiones con el mismo número de cobro. Consultar
[SPEC-019](../specs/019-matias-correccion-cobros.md).

En **Comprobantes externos registrados**, usar **Modificar comprobante externo**
para corregir datos transcritos o actualizar el PDF de una factura o nota.
El neto se calcula con los registros vigentes. Las notas nuevas se cargan
por separado con **Registrar factura o nota externa**.

## Avisos de Facturación

Al observar una solicitud presentada, el titular recibe una novedad en **Avisos**,
accesible desde Inicio y la navegación. **Ver solicitud** abre el motivo en
**Observación pendiente** y permite ir a **Corregir solicitud**. La fecha del aviso
corresponde al evento registrado. La bandeja conserva ese historial al corregir.

El titular también recibe un aviso cuando Cooperadora registra o modifica la
factura externa o actualiza su respaldo. Los operadores habilitados reciben un
aviso cuando el titular presenta la solicitud, informa o corrige un cobro o vuelve a
presentarla después de atender una observación.

Para elegir qué eventos recibir, entrar a **Avisos**, desplegar **Mis
preferencias** y guardar las casillas. Las opciones se agrupan por circuito y
rol. Los cambios se aplican a la cuenta conectada, al aviso web y al correo
cuando el entorno lo habilita. La bandeja conserva los avisos ya registrados.
Al reactivar un evento, los avisos se retoman desde ese momento. Si otra pestaña
guardó cambios, revisá los valores actualizados antes de guardar de nuevo.

El correo usa la dirección de la identidad activa del destinatario autorizado.
Para probarlo con datos sintéticos, usar la configuración local de Mailpit de la
[guía de Avisos](avisos-web-gastos.md#preparación-y-configuración).

El comando `correo_aviso_facturacion <numero_publico>` consulta las intenciones
de esa solicitud. Admite `--reintentar` para pendientes y fallidas, además de
`--conciliar-envio` con los modos de la
[operación común de correo](avisos-web-gastos.md#estados-de-envío-y-operación-correo_aviso_gasto).
El reintento omite las observaciones que perdieron vigencia, los cobros
reemplazados y los eventos anteriores a la última reactivación de la preferencia.
Los detalles del evento y del destinatario están en
[SPEC-015](../specs/015-matias-avisos-pendientes.md).

Para habilitar estos avisos, aplicá las migraciones `avisos.0007` a `avisos.0009`
mediante `manage.py migrate`. Revertir `0009` retira la fecha de reactivación de
cada preferencia y revertir `0008` retira las preferencias personales. Revertir
también `0007` retira los tipos nuevos de avisos de Facturación y sus intenciones
de correo, y conserva los trámites y avisos que admite el esquema anterior.

## Recorrido base

Usar exclusivamente datos y documentos sintéticos. Este recorrido cubre la
presentación, observación y corrección de solicitudes, el registro de comprobantes
y cobros externos, la verificación independiente del ingreso y la resolución
explícita del trámite. No realiza emisión fiscal ni transferencias. Las obligatoriedades del formulario relevado son un
perfil provisional de demo.

## Preparación

Para actualizar una instalación existente, detener el servidor, ejecutar
`python manage.py migrate` y volver a iniciarlo. Este corte incorpora las
migraciones de Facturación 0016 a 0022, incluidas las rectificaciones de cobros
y las versiones de comprobantes externos. El código nuevo requiere ese esquema
para consultar los registros vigentes.

Desde una versión con solicitudes, revisión documental, comprobantes de #25 y
cobros de #26 y resolución de #27, con el entorno Python
activado, dependencias instaladas y PostgreSQL local configurado en .env (ver README):

```powershell
python manage.py migrate
python manage.py preparar_identidad_demo --facturacion --revision-documental --verificacion-cobros --resolucion-facturacion
python manage.py changepassword demo_a
python manage.py changepassword demo_b
python manage.py changepassword demo_o
python manage.py changepassword demo_l
python manage.py runserver 127.0.0.1:8000
```

Habilitar DEMO_IDENTITY_ENABLED=true solo en el entorno local. El comando no
publica ni establece contraseñas reutilizables. Si encuentra otro correo o una
configuración peligrosa de una cuenta, informa colisión; no reemplazarla a ciegas.
Sin --facturacion se mantiene la preparación I1; repetir no quita grupos conocidos.
`--revision-documental` habilita de forma optativa la revisión para demo_o y le
asigna metadatos/descarga. Omitirlo conserva el recorrido de facturación sin
ampliar esa capacidad; no revoca un grupo ya asignado. No otorga permiso de pago.

## Recorrido

1. Entrar en /demo/acceso/ como demo_a. Desde inicio abrir facturación o navegar
   a /facturacion/. Crear solicitud con datos ficticios completos. Para el CUIT
   sintético de pruebas puede usarse 30712345671; no representa un receptor real.
2. Con No/cuenta corriente puede omitirse el respaldo. Con Sí y banco/Mercado
   Pago completar fecha, operación y archivo PDF/JPEG/PNG hasta 5 MB.
3. El detalle muestra PRESENTADA, metadatos del servidor e historial.
   El reenvío del mismo formulario se rechaza; no crea otra solicitud.
4. Salir y entrar como demo_o. Abrir el detalle y observar con motivo no vacío.
5. Volver como demo_a, abrir Corregir, completar lo observado y reenviar. La
   nota de corrección es opcional. Se conserva la versión anterior.
6. En la corrección, la tarjeta muestra el respaldo guardado. Seleccionar o
   arrastrar otro archivo prepara su reemplazo. La cruz prepara el retiro, que
   puede deshacerse antes de guardar. El historial conserva el archivo anterior.
7. demo_b no ve la solicitud de A ni la obtiene por URL directa (404).
   demo_l consulta todas sin modificar ni recibir descarga documental por defecto.
8. Comprobar teclado, etiquetas, mensajes y datos conservados ante errores.
   Si el formulario falla tras seleccionar un archivo, volver a seleccionarlo.

El pago declarado queda pendiente de verificación. La revisión documental se abre
desde el detalle mediante el enlace del respaldo, como explica la sección siguiente.
El registro de comprobantes y cobros externos se describe a continuación.

Cada solicitante ve su numeración propia desde 1. La operadora ve el ID único
del circuito de Facturación, con una secuencia propia separada de Gastos.
El listado muestra el ID y, en **Solicitante**, el correo de envío de
la factura. Seleccionar una fila o tarjeta de atención abre el resumen lateral.
Con teclado, usar Enter o Espacio. Cerrar con Escape, la cruz o un clic en el fondo.
Los íconos de información se ubican arriba a la derecha y muestran la ayuda al
pasar el cursor o al recibir el foco.
El resumen muestra el neto junto a la suma de cobros pendientes y confirmados.
El total registrado se muestra en gris si queda por debajo del neto, en verde
si coincide y en amarillo con la etiqueta **Excedente** si lo supera.
**Ver Detalle** abre la solicitud completa. Los formularios aceptan seleccionar
archivos o arrastrarlos al campo de carga.
La búsqueda numérica usa el número visible para la cuenta o el CUIT exacto.
**Observaciones (opcional)** puede quedar vacío tanto al
presentar como al corregir. Aplicar la migración 0014 antes de usar este cambio;
no borra datos. Su reversa exige no tener solicitudes con observaciones vacías.

Los cobros se numeran desde 1 dentro de cada solicitud. **Constatar Ingreso**
permite registrar el resultado. Para confirmarlo, primero hay que aceptar el
documento de respaldo vigente. Las tarjetas muestran por separado
el estado del ingreso y el de la revisión documental.

Si se confirmó un ingreso por error, en el detalle de un trámite abierto usá
**Rectificar ingreso** en ese cobro e ingresá el motivo. El historial muestra la
confirmación original y la rectificación. El cobro rectificado sale del total
confirmado y el detalle recalcula el saldo pendiente. Aplicar la migración 0020.

Al registrar un cobro como operadora, **Cotejé el ingreso externo y doy
conformidad al documento de respaldo** empieza desmarcada. Marcala expresamente sólo después de
cotejar el ingreso y el respaldo. Esta opción requiere
los permisos explícitos de registro, verificación, revisión documental y metadatos.
Guarda cobro, conformidad del respaldo y confirmación en una sola operación,
conservando actor y fecha; no representa revisión por otra persona. Sin marcar,
el cobro queda pendiente. El solicitante continúa informando cobros pendientes.
Un respaldo previamente observado/rechazado debe resolver su revisión antes de
usar esta opción; no se altera el historial anterior ni se confirma ningún cobro
ya existente automáticamente. El cierre del trámite sigue siendo independiente.

Los historiales muestran primero el evento más reciente, resaltado como **Último
evento**. Por defecto se ven hasta tres eventos. **Ver historial completo**
despliega los anteriores; **Colapsar historial** vuelve a mostrar sólo los tres
recientes. El orden y el despliegue no modifican los hechos registrados.
El cierre y la anulación son acciones explícitas del recorrido de resolución.
Ambos circuitos usan la navegación y el parcial de historial comunes de #59.
Cada módulo conserva sus reglas de estado y permisos por objeto.

## Factura y notas externas

1. Como demo_o, abrir una solicitud y **Registrar factura o nota externa**.
   Completar Factura, CUIT sintético 30712345671, letra A, punto de venta 1,
   número ficticio único, fecha, importe 100,25 y PDF sintético hasta 5 MB.
2. Guardar y comprobar identificación, procedencia Xubio, actor/fecha, PDF e
   historial en el detalle. El estado de la solicitud se conserva.
3. Registrar una nota de crédito por 10,10 y una de débito por 1,05, cada una con
   número propio, mismo emisor/letra y PDF. Se vinculan a la factura del trámite;
   el neto informativo resulta 91,20. Pueden registrarse más notas.
4. Una segunda factura o la misma identidad en otro trámite devuelve conflicto.
   Una nota sin factura, datos inválidos o archivo distinto de PDF se rechazan.
   Ante error se conservan los campos; volver a seleccionar el PDF.
5. A consulta sus registros y descarga con su permiso documental. B no accede
   al detalle ni al archivo de A, incluso por URL. L consulta el registro pero
   no registra ni recibe descarga por defecto.

Los registros son inmutables y conservan la versión exacta del PDF. La revisión
documental es independiente: registrar no acepta el respaldo ni acredita un cobro.
El neto no convierte monedas ni cierra el trámite, incluso si llega a cero o es
negativo. La [spec](../specs/005-matias-facturas-notas.md) delimita el perfil demo.

## Cobros y anticipos en ARS

1. Como A, presentar una solicitud sintética sin pago declarado. Abrir
   **Informar cobro o anticipo**. Elegir BNA común, operación ficticia única,
   fecha e importe 60,10 y adjuntar un PDF/JPEG/PNG sintético de hasta 5 MB.
   El resultado es PENDIENTE, incluso si registra O. No exige factura previa.
2. Informar otro parcial por 40,15 con operación y respaldo propios. Si la solicitud
   ya tenía comprobante inicial, puede elegirse como respaldo en lugar de subir
   otro. No reutilizar la misma versión para dos cobros ni el mismo número de
   operación en la misma cuenta, incluso en otra solicitud.
3. Aceptar ambos respaldos en revisión documental. Como O, preparado explícitamente
   con `--verificacion-cobros`, abrir
   **Constatar Ingreso**. Confirmar ambos: total confirmado 100,25 ARS. Rechazar
   exige motivo; el rechazado se conserva pero no suma al confirmado. Una
   verificación registrada no se edita ni repite; una corrección requiere un
   diseño posterior, no borrar historia ni inventar otra operación.
4. El registro inicial no verifica automáticamente el dinero ni el PDF. Revisar
   el PDF sigue siendo otra acción. Si la factura se emite después, se consulta
   con los cobros del mismo trámite sin duplicarlos. El estado del trámite no cambia.
5. A informa y consulta sus cobros; B no accede a ellos ni descarga su archivo.
   L consulta sin informar, verificar ni descargar por defecto. Quitar el grupo de
   verificación a O revoca la acción en la siguiente petición. Preparar facturación
   sin la opción no otorga esa capacidad, ni revoca un grupo ya asignado.
6. Ante datos inválidos o duplicado se conservan los campos, con respuesta 400 o
   409; si adjuntaste un archivo, volver a seleccionarlo. Un respaldo existente
   conserva su selección mientras siga disponible.

Se registra lo efectivamente recibido en ARS. Descuentos, retenciones, comisiones,
conversión de monedas y cierre quedan fuera de este corte. Los importes pendientes,
confirmados y rechazados aparecen separados: no representan por sí solos saldo
cancelado ni suficiencia documental. Ver [SPEC-006](../specs/006-matias-cobros.md).

## Pendientes, cierre y anulación

1. Completar la solicitud, registrar factura por 100,25 ARS y cobros confirmados
   por 60,10 y 40,15. En revisión documental, aceptar la factura y los dos respaldos
   de ingreso. No hace falta aceptar archivos ajenos a esos registros. Las notas
   que existan también requieren respaldo aceptado.
2. El detalle muestra un solo estado vigente. Con el neto cubierto por ingresos
   confirmados, muestra **Cobrada en revisión** hasta que se resuelva el trámite.
   **Estado de cobro**, debajo de **Acciones inmediatas**, muestra el neto, el
   importe confirmado y el saldo pendiente. En la vista de Cooperadora,
   **Pendientes y resolución** enumera las condiciones de cierre y anulación.
   Seleccioná un pendiente para ir a la sección o al registro correspondiente.
3. Entrar como O preparado con `--resolucion-facturacion` y pulsar **Cerrar trámite**.
   El cierre se registra sin completar un motivo. Se exige neto positivo, cobertura
   total con ingresos confirmados y ausencia de cobros pendientes, además de las
   aceptaciones. Aplicar las migraciones hasta 0017 para cerrar con excedente y sin
   motivo. Si se declaró una transferencia en el formulario inicial, registrar su
   medio y operación como cobro y verificarlo.
4. Un faltante, un neto negativo, una observación pendiente o un respaldo sin
   aceptación vigente impiden cerrar. Al verificar, se advierte si el cobro supera
   el importe solicitado o si la confirmación supera el neto acumulado. Un dato
   cambiado desde que se abrió el detalle devuelve 409 y conserva el motivo de
   anulación si se ingresó. Recargar para decidir sobre el diagnóstico actual.
5. **Anular trámite** exige motivo, ausencia de ingresos pendientes de verificación
   y aceptación de los respaldos de factura y notas que existan. Se admite cualquier
   neto y se conservan los ingresos confirmados. Aplicar las migraciones hasta 0019.
   Una devolución o regularización externa se puede mencionar en el motivo.
   La anulación del trámite no ejecuta una anulación fiscal externa.
6. CERRADA y ANULADA son definitivos. Consultar historial y descargar con permiso
   sigue disponible; nuevas operaciones, revisiones y reapertura se deniegan.
   Sin el grupo de resolución no se habilita la acción por ser operador/revisor.
   Resolver requiere también metadatos. Una cuenta sin esa capacidad recibe una
   sección documental neutral y no ve los motivos de actualización de respaldos.

## Sustituir el respaldo vinculado a un registro

1. Antes de resolver el trámite, como O abrir **Actualizar vínculo del documento de respaldo**
   en la factura/nota o cobro. Elegir una sucesora vigente existente de la misma
   serie/tipo/trámite, o adjuntar un archivo nuevo y motivo (una sola opción).
2. Una carga nueva crea la sucesora y su vínculo en una operación; requiere permiso
   de incorporación. Factura/nota requiere PDF; cobro admite PDF/JPEG/PNG hasta
   5 MB. Los errores conservan motivo/selección y requieren seleccionar el archivo
   nuevamente. Un rollback no deja vínculo ni archivo nuevos a medias.
3. El historial registra objeto, vínculo anterior/nuevo, motivo, actor y fecha.
   Los importes, operaciones y verificaciones no cambian. La nueva versión no
   hereda aceptación y bloquea el cierre hasta revisarse como ACEPTADO.
4. La FK original y las versiones anteriores siguen conservadas. Si ese respaldo
   se compartía con la declaración inicial y luego A corrige con otro archivo,
   su carga continúa la serie vigente; no borra el vínculo histórico del cobro.
   El operador debe actualizar explícitamente el vínculo si vuelve a reemplazarse.

Las condiciones completas y los límites de regularización están en
[SPEC-007](../specs/007-matias-seguimiento-cierre.md).

## Revisión documental

1. Presentar como demo_a una solicitud sintética con respaldo. En el detalle,
   abrir **Revisión de documentos de respaldo** y el enlace de la versión. A puede consultar
   el historial con metadatos y acceso a su trámite; no recibe permiso de revisión.
2. Entrar como demo_o, preparado con `--revision-documental`, y abrir ese mismo
   enlace. La página exige acceso al trámite y metadatos; para registrar exige
   además `documentos.revisar`. La descarga mantiene su capacidad independiente.
3. Sin revisiones aparece **Pendiente**. Seleccionar **Aceptado**, **Observado**
   o **Rechazado**; observar/rechazar exige un motivo con texto. Guardar conserva
   resultado, actor y fecha. El historial autorizado muestra los hechos anteriores.
4. Un reenvío o una revisión desde una versión desactualizada devuelve conflicto;
   recargar antes de volver a operar. Una revisión sin permiso o sin CSRF no cambia
   nada. Un documento ajeno o inexistente no se revela por URL directa.
5. Observar la solicitud y corregirla como A con otro archivo conserva la versión
   anterior y sus revisiones. El reemplazo empieza **Pendiente**; no hereda la
   conformidad anterior. La versión reemplazada conserva historial de consulta,
   pero ya no admite nuevas revisiones.

Revisar no verifica el ingreso declarado ni cierra pagos, deudas o trámites.
En el proveedor de gastos, Observado/Rechazado se omite del selector y se deniega
al registrar; un pago ya registrado no se modifica. La tolerancia de demo para
documentos aún sin revisión no acredita conformidad ni cumplimiento documental.
El [contrato](../contracts/revision-documental-i2.md) precisa esa separación.

## Fallos y recuperación

Los servicios de presentación/corrección y registro de comprobantes son dueños
de la transacción exterior.
No envolverlos en otro atomic ni activar ATOMIC_REQUESTS para estas vistas.
El storage compensa archivos nuevos tras rollback y conserva versiones anteriores.
La recuperación es de mejor esfuerzo: una caída o commit incierto deja un
manifiesto bajo DOCUMENT_STORAGE_ROOT/.operaciones y un registro de error.

Detener todas las escrituras de la aplicación antes de reconciliar:

```powershell
python manage.py reconciliar_archivos --aplicacion-detenida
```

El comando procesa rutas de sus manifiestos privados y conserva cualquier
archivo referenciado por Documento. Si la base o el borrado fallan, el manifiesto
permanece para reintento. No ejecutarlo con peticiones activas ni eliminar
manualmente respaldos existentes.

## Verificación

```powershell
ruff check .
python manage.py check
python manage.py makemigrations --check --dry-run
pytest
```

Las pruebas usan PostgreSQL real, storage temporal y cuentas sintéticas. Cubren
HTTP/CSRF, D01, objetos ajenos, revocación, snapshots, conexiones concurrentes,
rollback y commit incierto. La prueba de aceptación de #23 completa el ciclo HTTP
con CSRF válido, consulta autorizada e intentos repetidos o incompatibles sin
efectos. La evidencia histórica de cierre de [#23](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/23)
(archivada en el historial Git)
registra la revisión de Franco en #52 y las verificaciones de la versión actual.
La devolución de Cooperadora se recoge en #29; las pruebas no acreditan SSO ni
aceptación institucional.
