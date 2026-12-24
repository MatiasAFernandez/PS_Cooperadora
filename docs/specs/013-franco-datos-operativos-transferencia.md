# SPEC-013 — Datos operativos y continuidad de transferencia en gastos

- Estado: borrador técnico para la entrega local de #74; no validado como regla institucional.
- Fecha: 27/10/2026.
- Responsable: Franco Damián Sánchez (gastos/pagos).
- Referencia: [Issue #74](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/74), relacionada con #15 y apoyada en SPEC-011 y el contrato `i2-pago-externo.md`.
- Revisión: avanzar con supuestos reversibles y preguntas explícitas para la demostración del 29/10.

## Problema y resultado

El gasto conserva concepto, importe estimado, unidad requirente, decisiones, documentos y pago externo, pero no los datos de destino necesarios para preparar una transferencia. El solicitante, el titular/beneficiario de la cuenta y el destinatario del comprobante pueden ser personas distintas. La vista tampoco debe hacer parecer que aceptar una solicitud equivale a pagarla, que un archivo equivale a una revisión o que registrar un pago cierra el trámite.

La entrega permite guardar y corregir los datos operativos como revisiones del mismo gasto, con actor y fecha fijados por el servidor; muestra esa información sólo a perfiles con autorización pertinente; y separa visualmente la solicitud, los datos de transferencia, el pago y los documentos. La factura posterior a una proforma se incorpora y revisa como documento nuevo, sin cambiar el pago ni cerrar el gasto.

## Alcance

- Datos de destino: nombre del titular/beneficiario, identificación informada, CBU o alias real, correo para remitir el comprobante y centro de costo informado.
- En la presentación inicial, el bloque de transferencia es opcional; si se completa, se guardan todos sus campos en la misma transacción. Si se omite, el titular puede completarlo más tarde sobre el mismo trámite.
- Una corrección crea una nueva revisión. Se conserva la anterior, junto con el actor y la hora del servidor; la pantalla autorizada distingue la revisión actual del historial.
- Supuesto técnico provisional de permisos: el titular que ya puede consultar sus propios gastos puede verlos; sólo el titular con `gastos.presentar` puede completar/corregir mientras la solicitud no esté rechazada ni tenga un PagoExterno. Un actor con `gastos.registrar_pago` sólo los consulta si además puede acceder al gasto por los controles de visibilidad existentes. `gastos.consultar_todas` por sí sola no revela datos bancarios. No se agrega una capacidad ni se modifica el adaptador de identidad en este incremento.
- Los datos se capturan como fueron informados. No se copian del email de sesión ni se presume que el titular es quien solicita. CBU/alias se guarda como un dato textual con límites de longitud; no se escribe “frecuente” como si fuera una cuenta. Identificación y centro de costo no se validan contra un padrón todavía inexistente; centro de costo no se confunde con unidad requirente.
- La falta de datos de transferencia no crea una solicitud distinta ni modifica el contrato C03. No se cambia el requisito documental vigente para registrar un PagoExterno ni se ejecuta una operación bancaria.
- La carga, consulta y descarga de comprobante bancario y constancia ATP reutiliza el proveedor documental y sus permisos actuales. Se explicita su diferencia respecto de factura/proforma del proveedor.
- Después de registrar el pago asociado a una proforma, el detalle indica si hay una factura vigente incorporada y su revisión propia. Un archivo incorporado no se presenta como aprobado, suficiente ni cierre.

## Fuera de alcance

No incluye datos reales, verificación bancaria, ejecución de transferencias, maestro de proveedores, valores “frecuentes”, catálogo/editor de centros de costo, envío de emails, retenciones, pagos múltiples, cambios al módulo de Matías, permisos institucionales o cierre contable. La corrección después del registro de pago queda bloqueada en esta demo para evitar cambiar retrospectivamente los datos operativos asociados al caso; Cooperadora debe confirmar si hace falta una regularización posterior distinta.

## Criterios de aceptación

1. Una presentación sin datos de transferencia sigue siendo válida. Una presentación con el bloque completo crea una única solicitud y una primera revisión; un bloque parcialmente completado explica qué falta y no deja una solicitud o revisión parcial.
2. El titular puede agregar o corregir datos en el mismo gasto mientras la solicitud no esté rechazada y todavía no tenga pago. Cada escritura crea una revisión con actor/fecha del servidor y conserva los valores anteriores.
3. Un titular ajeno, un lector global sin `gastos.registrar_pago`, un actor sin visibilidad o una sesión sin permiso no puede leer ni modificar estos datos. La denegación no revela datos ni deja escrituras.
4. La corrección y el registro del pago se serializan sobre el gasto. Si el PagoExterno se confirma primero, no se permite una revisión nueva; si la corrección termina primero, queda como revisión actual antes de registrar el pago.
5. El detalle mantiene independientes el estado de la solicitud, los datos de transferencia, el PagoExterno y el estado/revisión de documentos. No se habilita cierre ni se bloquea C03 por ausencia de datos de destino.
6. Sin factura/proforma habilitada, el registro de pago sigue deshabilitado y la pantalla explica el respaldo exigido, cómo aportarlo si el perfil tiene permiso y a quién acudir si no. C03 conserva sus verificaciones autoritativas.
7. Caso sintético factura→pago y caso proforma→pago→factura: la factura posterior es una versión real del proveedor documental, conserva su revisión independiente y no sustituye el respaldo que quedó referenciado por el pago.

## Datos, permisos y sensibilidad

`titular_nombre`, `identificacion` (CUIT/CUIL), `cbu_alias` y `correo_comprobante` son datos personales/financieros. Actor, revisión y fecha se fijan siempre en servidor y las pruebas usan cuentas y valores sintéticos. La regla vigente de exposición por vista y permiso es la siguiente:

| Vista / operación | Titular propio (sin `gastos.registrar_pago`) | Titular propio con rol combinado (ej. `presentar` + `consultar_todas`, sin `gastos.registrar_pago`) | Perfil con `gastos.registrar_pago` (sobre trámites visibles) | Lector global, solo decisión o terceros |
|---|---|---|---|---|
| **Bandeja `/gastos/`, vista rápida y búsqueda `q`** | `titular_nombre` e `identificacion` de la revisión vigente, sólo en sus trámites propios. Nunca `cbu_alias` ni `correo_comprobante`. | `titular_nombre` e `identificacion` de la revisión vigente, **sólo en sus trámites propios**; nunca expone ni permite inferir por `q` los de trámites ajenos. Nunca `cbu_alias` ni `correo_comprobante`. | `titular_nombre` e `identificacion` de la revisión vigente sobre trámites visibles. Nunca `cbu_alias` ni `correo_comprobante`. | Ningún dato de proveedor ni coincidencia/inferencia por búsqueda `q`. |
| **Detalle `/gastos/<id>/`, historial y edición `/datos-transferencia/` (carga manual)** | Todos los campos informados en su trámite. | Todos los campos informados en su trámite; denegado en trámites ajenos. | Todos los campos sobre trámites visibles. | Denegado. |
| **Detalle `/gastos/<id>/`, historial y edición `/datos-transferencia/` (origen catálogo `ProveedorFrecuente`)** | `titular_nombre`, `identificacion` y `centro_costo`; **`cbu_alias` y `correo_comprobante` permanecen ocultos** (resguardados en el catálogo de Cooperadora). *(Actualizado por G04 / Issue #296: ver nota al pie.)* | Igual que titular propio en su trámite; denegado en trámites ajenos. | Todos los campos, incluidos `cbu_alias` y `correo_comprobante`, sobre trámites visibles. | Denegado. |
| **Cronologías comunes y logs** | Ningún dato bancario ni de destino. | Ningún dato bancario ni de destino. | Ningún dato bancario ni de destino. | Ningún dato bancario ni de destino. |
| **Rendición contable autorizada (`indice.csv`, `resumen_rendicion.xlsx`)** | Denegado (`403`, requiere `gastos.consultar_todas` + `documentos.recuperar_contenido`). | `titular_nombre` e `identificacion` (proveedor/CUIT) si posee `gastos.consultar_todas` + `documentos.recuperar_contenido`. Nunca `cbu_alias` ni `correo_comprobante`. | `titular_nombre` e `identificacion` (proveedor/CUIT) si posee `gastos.consultar_todas` + `documentos.recuperar_contenido`. Nunca `cbu_alias` ni `correo_comprobante`. | `titular_nombre` e `identificacion` (proveedor/CUIT) si es Cooperadora con `gastos.consultar_todas` + `documentos.recuperar_contenido`; denegado (`403`) en caso contrario. Nunca `cbu_alias` ni `correo_comprobante`. |
| **Descarga ZIP individual (`/gastos/<id>/documentos-zip/`, `indice.csv`)** | `titular_nombre` e `identificacion` (proveedor/CUIT) en sus trámites propios (incluso sin pago) si posee `documentos.recuperar_contenido`; `403` si no. Nunca `cbu_alias` ni `correo_comprobante`. | `titular_nombre` e `identificacion` en trámites propios y, si posee `gastos.consultar_todas` + `documentos.recuperar_contenido`, en trámites visibles (incluso sin pago). Nunca `cbu_alias` ni `correo_comprobante`. | `titular_nombre` e `identificacion` sobre trámites visibles (incluso sin pago) si posee `documentos.recuperar_contenido`. Nunca `cbu_alias` ni `correo_comprobante`. | `titular_nombre` e `identificacion` (incluso sin pago) si es Cooperadora con `gastos.consultar_todas` + `documentos.recuperar_contenido`; `403` sin `documentos.recuperar_contenido`; `404` sin visibilidad. Nunca `cbu_alias` ni `correo_comprobante`. |

## Módulos e interfaces

- Propietario: `gastos` (modelo de revisiones, servicio transaccional, formulario y vistas/templates Django).
- Integraciones reutilizadas: `visible_expenses`, capacidades actuales, `PagoExterno`/C03, carga documental y proyección de revisiones ya disponibles.
- Migración aditiva sin backfill de datos inventados. Los gastos históricos permanecen sin revisión de transferencia hasta que el titular aporte datos.
- No se modifica `identidad`, `documentos`, el contrato C03 ni la interfaz de facturación.

## Prueba y evidencia

Pruebas focales de validación, alta/corrección e historial, acceso por titular y actor de pago, denegaciones por objeto/capacidad, transacción/concurrencia entre corrección y pago, y persistencia en PostgreSQL. Recorrido visual con dos escenarios y un intento bloqueado sin respaldo. Revisar migración/diff, `manage.py check`, `makemigrations --check`, Ruff y suite pertinente según el workflow. La prueba de navegador describe sólo la versión ejecutada.

## Preguntas para Cooperadora

- ¿Quién carga, consulta, verifica y corrige los datos, y puede alguien de Cooperadora corregir por el titular? ¿Cómo se regulariza un error detectado después del pago?
- ¿Qué significa exactamente “frecuente”, de qué fuente confiable proviene y quién mantiene ese valor? Hasta acordarlo, ingresar el CBU o alias real.
- ¿Quién selecciona y valida el centro de costo, y qué catálogo aplica? La demo lo guarda como texto informado, separado de la unidad requirente.
- ¿Se puede registrar el pago sin completar los datos del destino? Se preserva el contrato vigente y la decisión queda abierta.
- ¿Quién remite el comprobante, a qué correo y cómo se confirma la entrega? El campo de correo no envía mensajes.
- ¿Qué condición documental permite considerar atendida la factura posterior a proforma, y quién la confirma? Cargar o revisar un archivo no equivale por sí solo a cierre.

## Decisiones del corte técnico

| Fecha | Fuente | Decisión | Consecuencia |
|---|---|---|---|
| 27/10/2026 | Issue #74, SPEC-011 y contrato C03 | Agregar una revisión por gasto y corregir antes de registrar el pago; capture inicial opcional y corrección posterior sobre el mismo gasto. | No backfill ni política institucional; datos sintéticos y trazabilidad por revisión. |
| 27/10/2026 | Perfiles actuales de demo | Reutilizar permisos/visibilidad actuales; `consultar_todas` no concede lectura bancaria. | Sin cambios a la interfaz de identidad propiedad de Matías. |
| 27/10/2026 | Contrato C03 | Mantener inalterado el requisito documental del pago y dejar independiente el registro de cuenta destino. | La ausencia de datos de cuenta no altera autorización ni persistencia de PagoExterno. |
| 03/12/2026 | Evolución pre-demo (catálogo de proveedores frecuentes y búsqueda en `/gastos/`) | Consolidar en *Datos, permisos y sensibilidad* la matriz explícita por vista y permiso: habilitar `titular_nombre` e `identificacion` en bandeja, vista rápida y búsqueda `q` únicamente al titular propio (sólo sobre sus trámites, aun con roles combinados) y a `gastos.registrar_pago`, y mantener `cbu_alias` y `correo_comprobante` de catálogo ocultos al solicitante también tras guardar. | Regla sin contradicciones internas; CBU/alias y correo bancario jamás se exponen en listados/búsquedas ni desde el catálogo al solicitante, y lectores globales/terceros no reciben ni pueden inferir datos de proveedor. |
| 21/12/2026 | Issue #267 (rendición contable documental ZIP + Excel y ZIP individual) | Habilitar la inclusión de `titular_nombre` e `identificacion` (proveedor/CUIT) en `indice.csv` y `resumen_rendicion.xlsx` de la rendición contable autorizada (`gastos.consultar_todas` + `documentos.recuperar_contenido`), y en el ZIP individual para el titular propio o para Cooperadora con `gastos.consultar_todas` + `documentos.recuperar_contenido` (o `gastos.registrar_pago`), incluso sin pago registrado, por requerimiento operativo confirmado de Cooperadora. | `cbu_alias` y `correo_comprobante` permanecen estrictamente excluidos de toda exportación (CSV, XLSX y ZIP individual) y de logs; los metadatos de revisión documental (`estado_revision`) sólo se exponen con `documentos.consultar_metadatos`. |
| 24/12/2026 | Issue #296 (M2 · 5.3 + 5.5 / decisión G04) | Limitar el catálogo de proveedores frecuentes exclusivamente a `COMPRA_DIRECTA` (exigiendo datos de transferencia completos y manuales en `REINTEGRO`, admitiendo beneficiario distinto del solicitante) y permitir al solicitante verificar nombre/razón social, CUIT/CUIL, `cbu_alias` y `correo_comprobante` del proveedor seleccionado en compra directa y en el detalle/edición de su **propia** solicitud (incluido borrador 409). | No se amplía visibilidad a trámites ajenos (404/403), ni a lectores globales sin `gastos.registrar_pago`, ni a listados/búsquedas, ni al historial general neutro (`#295`), ni al ABM administrativo del catálogo (`/gastos/catalogos/`, `/gastos/proveedores/`). |
