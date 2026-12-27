# Revisión documental — perfil de demo #24

## Actualización local — 10/11/2026

El registro de facturas/notas Xubio admite PDF opcional con la migración 0023.
Una referencia sin archivo no exige revisión documental ni bloquea por esa ausencia
el cierre/anulación. Un PDF aportado conserva sus controles. Otro origen, cobros
y gastos mantienen sus requisitos. Esta actualización sustituye las menciones
anteriores a PDF obligatorio para Xubio; la API sigue fuera del alcance. El envío declarado y el acuse voluntario
del titular se incorporan mediante 0024, sin requisitos nuevos de cierre. Ver [SPEC-018](../specs/018-matias-registro-externo-simplificado.md).


La dispensa de archivo de Xubio está descrita en el
[contrato propuesto de referencias](referencias-xubio.md), sin implementación.
No crea revisiones ficticias ni modifica este servicio: las versiones con archivo
real conservan sus reglas; cobros y gastos no reciben esa dispensa.

> Las vistas de la demo incorporan la consulta de pendientes de todos los tipos autorizados y origen externo alternativo aprobado el 25/10/2026. Los códigos documentales históricos se conservan; las etiquetas de facturas/notas ya no presuponen Xubio. Ver [SPEC-012](../specs/012-mejoras-demo-consultas.md).

Perfil preparado el 18/10/2026. Matías pidió avanzar con #24 y eligió incorporar
RECHAZADO además de ACEPTADO/OBSERVADO. Son decisiones del perfil técnico de demo;
Franco revisa la interfaz común y su consumidor de gastos. La asignación a cargos
reales y los requisitos documentales por etapa se validan después con Cooperadora.

## Operación y permisos

`documentos.revision.revisar(actor, documento_id, resultado, motivo,
revision_esperada)` registra un hecho sobre una versión exacta. Exige capacidad
independiente `documentos.revisar`, consulta de metadatos y acceso al trámite.
Leer, aportar, decidir o pagar no concede revisión; staff/superusuario no la
otorgan. La descarga conserva su capacidad independiente. Las capacidades se
resuelven en cada petición según el contrato de identidad vigente.

La preparación local `preparar_identidad_demo --facturacion --revision-documental`
asigna explícitamente el grupo `demo_documentos_revision` sólo a demo_o, junto
con metadatos/descarga. Sin la nueva opción no amplía facultades. No asigna pago,
no cambia contraseñas ni quita grupos existentes. Usar únicamente datos sintéticos.

## Resultados e historial

- Sin revisión: **PENDIENTE**, sin inventar actor ni fecha de revisión.
- **ACEPTADO**: conformidad de esa versión; motivo opcional.
- **OBSERVADO** y **RECHAZADO**: motivo obligatorio, hasta 2000 caracteres.

Cada revisión conserva documento, resultado, motivo, actor y hora del servidor.
Un nuevo resultado agrega otro hecho; no altera ni elimina los anteriores.
`RevisionDocumento.como_historial()` adapta ese hecho a EventoHistorialDTO,
con tipo `revision_documental`; el resultado documental no es un estado del
trámite. La pantalla usa el parcial común y escapa nombres y motivos.
El historial autorizado sigue consultable aunque cambie el resultado o se
reemplace el archivo. No se modifica el contenido ni el estado del trámite.

El alta interna de cobros de SPEC-006 permite declarar la conformidad del respaldo
y la verificación del ingreso en el mismo formulario (ajuste de demo aprobado el
25/10/2026). Usa este servicio y sus permisos, vigencia y bloqueos: registra ACEPTADO
con un motivo que identifica la declaración del mismo actor que informa y verifica
el cobro; no acredita revisión independiente. Una aceptación previa se conserva
sin duplicación y una revisión desfavorable no se sobrescribe desde el alta.
Los hechos se confirman o revierten junto con el cobro y su verificación. Otros
aportes y los cobros informados por el solicitante mantienen su revisión separada.
Para confirmar un cobro, el circuito exige una aceptación vigente de su respaldo
vinculado según [SPEC-006](../specs/006-matias-cobros.md).
El alta de facturas y notas externas también puede registrar la conformidad del
mismo actor usando este servicio, según [SPEC-005](../specs/005-matias-facturas-notas.md).

La consulta se autoriza con metadatos y acceso por objeto. Un objeto ajeno o
inexistente devuelve 404; sin capacidad suficiente se deniega con 403. La página
`/documentos/<id>/revision/` permite consultar y, con permiso, registrar por POST
con CSRF. La revisión muestra el documento de respaldo, su resultado y su
historial, con un enlace al detalle de la solicitud de origen. Para un documento
vinculado a un cobro de facturación, muestra el medio o cuenta de destino, la
operación, la fecha y el importe del registro asociado a esa versión. La
integración de la navegación propia de gastos sigue bajo responsabilidad de Franco en #28.

### Lectura de adjuntos de Gastos

El perfil **Lectura global de gastos** (`demo_lectura`) combina
`gastos.consultar_todas` y `gastos.consultar_adjuntos`. El visor y la descarga
consultan `GET /documentos/<id>/archivo/`. El servidor limita esta capacidad
a solicitudes visibles del circuito Gastos y a `FACTURA_PROVEEDOR`,
`PRESUPUESTO_PROFORMA`, `TICKET_NO_FISCAL` y `CONSTANCIA_RETENCION_ATP`.
Para el lector con esta capacidad, un adjunto fuera del alcance o inexistente
recibe la denegación 403 de la descarga sin permiso general.

La descarga general sigue autorizándose con `documentos.recuperar_contenido`.
Los metadatos genéricos y la pantalla de revisión requieren
`documentos.consultar_metadatos`. Cada escritura exige su capacidad y sus
guardas propias. Los originales autorizados pueden contener datos impresos.
La tarjeta de transferencia tiene una autorización independiente. [SPEC-013](../specs/013-franco-datos-operativos-transferencia.md)

### Coincidencias de respaldo comercial en Gastos

En el formulario habilitado para revisar un respaldo comercial vigente, el
servidor usa su SHA-256 almacenado para buscar versiones vigentes en otras
solicitudes visibles de Gastos. Se comparan facturas de proveedor, presupuestos
o proformas y tickets no fiscales. Las solicitudes cerradas también pueden
aparecer si son visibles y su archivo sigue vigente.

El aviso enlaza hasta tres solicitudes distintas por número descendente e indica
si hay más coincidencias visibles. Cada enlace abre el detalle protegido en otra
pestaña. El formulario permite registrar cualquier resultado con el aviso visible.

## Concurrencia, reemplazo y atomicidad

El formulario envía el ID de la última revisión vista, o cero si no existe.
El servicio bloquea la raíz documental, compartida con reemplazo y C01; revalida
visibilidad, vigencia y revisión esperada. Una revisión concurrente, un reenvío,
un resultado idéntico sin cambios o una versión reemplazada devuelve conflicto
(409). Una entrada inválida devuelve 400. El cliente debe recargar tras conflicto.

El consumidor de cierre de facturación (#27) agrega serialización por cabecera:
los aportes/reemplazos y revisiones de ese circuito bloquean primero su cabecera
y después la raíz. Así la resolución puede validar todos los respaldos bajo la
misma cabecera y excluir cambios concurrentes. CERRADA/ANULADA conservan consulta
y descarga autorizadas, pero deniegan aportes y revisiones posteriores. Las
guardas SQL aplican esa condición también a inserciones directas. Gastos y C01
conservan el orden y las reglas descritos en este contrato.

El registro de revisión es el propio hecho de historial: se escribe en una
transacción y un fallo no deja un resultado separado o evento parcial. PostgreSQL
protege resultados y motivos válidos e impide UPDATE/DELETE de revisiones incluso
por SQL directo. Las autorizaciones y la secuencia de revisión pertenecen al
servicio; escribir directamente en tablas no es una API de negocio.

Un reemplazo crea una versión sin revisiones. No hereda aceptación, observación
ni rechazo. La revisión de la versión anterior se conserva; no se permite seguir
revisando la versión reemplazada. Los archivos existentes no se tocan al revisar.

## Pendientes y consumidor C01

`version_aceptada(documento)` sólo informa si la última revisión es ACEPTADO y la
versión sigue vigente. Es una consulta interna sobre un documento ya autorizado;
no determina qué requisito de un circuito satisface ni cierra deudas/trámites.
Un consumidor que tome decisiones debe revalidar dentro de su transacción bajo
el bloqueo compartido con los escritores: raíz para C01/gastos y cabecera para
resolución de facturación. No debe confiar en una lectura previa de esta consulta.
Una carga, ausencia de revisión, OBSERVADO o RECHAZADO no acredita conformidad.

El adaptador C01 omite versiones OBSERVADO/RECHAZADO del selector y vuelve a
rechazarlas bajo el bloqueo transaccional. Una revisión no puede intercalarse
durante la verificación de pago hasta el commit/rollback. Se conserva la regla
explícita previa de demo: sin revisión, el respaldo permite el recorrido técnico,
sin afirmar conformidad ni cancelar deuda. El DTO de C01 no cambia. Los pagos
ya registrados no se modifican ni invalidan por una revisión posterior.

Antes de integrar, Franco debe revisar este ajuste del proveedor y su contrato;
#24 no se declara cerrada por implementar o probar esta propuesta. Las reglas
reales por tipo/etapa y los consumidores de cierre corresponden a #27/#28 y a
la validación de Cooperadora en #29.

## Migraciones y reproducción

0007 agrega la tabla sin revisar documentos históricos; 0008 instala las guardas
de auditoría. 0009 reemplaza la función para rechazar motivos sólo whitespace
(incluidos tabuladores, saltos de línea y espacios Unicode) igual que strip().
También corrige bases que ya aplicaron 0008, sin borrar ni reescribir revisiones.
Revertir 0009 no debilita la validación; las guardas de 0008 siguen vigentes.
No se alteran versiones ni archivos. Si ya existen revisiones,
ambas reversas se rechazan para conservar historial y guardas. Sin revisiones
se permite revertir/reaplicar en pruebas; con datos corregir hacia adelante.
Probar con PostgreSQL aislado, migraciones y almacenamiento temporal. La
evidencia técnica histórica de [#24](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/24)
(archivada en el historial Git) registra versión,
pruebas ejecutadas y límites.
