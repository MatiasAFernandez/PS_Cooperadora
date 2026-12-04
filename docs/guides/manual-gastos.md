# Manual de usuario del módulo de Gastos — Cooperadora UTN FRRe

Este manual describe cómo operar el circuito de **Gastos y Pagos** en la plataforma de la **Asociación Cooperadora de la UTN Facultad Regional Resistencia**, desde el ingreso único con Cuentas Locales hasta la presentación, evaluación, revisión documental, pago externo, envío optativo al proveedor, seguimiento de mora y cierre administrativo.

---

## Flujo general del trámite

```mermaid
flowchart LR
    A["1. Presentada\n(Solicitante)"] --> B{"2. Evaluación\n(Cooperadora)"}
    B -->|Aceptar| C["Aceptada"]
    B -->|Observar| O["Observada\n(Corregir y reenviar)"]
    O --> A
    B -->|Postergar| P["Postergada"]
    P --> B
    B -->|Rechazar| R["Rechazada"]
    C --> D["3. Pago externo registrado\n(Bruto · ATP · Neto · Comprobante)"]
    D -.->|Opcional 1 clic| E["Envío al proveedor\n(Banco + ATP por correo)"]
    D --> F["4. Rendición documental\n(Factura definitiva aceptada)"]
    F --> G["5. Cierre administrativo\n(Trámite cerrado e inmutable)"]
```

---

## 1. Acceso y roles en el circuito

El ingreso a la plataforma se realiza desde la pantalla única de **Cuentas Locales** (`/cuentas/acceso/`) con correo electrónico y contraseña (ver [guía de acceso local](acceso-local.md)). Quienes todavía no tengan usuario pueden pedir alta desde **Solicitar cuenta** (con verificación por correo y aprobación administrativa) o recibir una invitación directa.

![Acceso único con Cuentas Locales de Cooperadora UTN FRRe](manual-img/01-acceso-cuentas-locales.png)

Según los perfiles asignados en **Administración → Usuarios**, podés operar como:

- **Solicitante:** presenta solicitudes, elige proveedores frecuentes o informa datos de transferencia antes del pago, corrige solicitudes observadas y adjunta o reemplaza respaldos.
- **Operación de gastos:** evalúa solicitudes (*Aceptar*, *Observar*, *Postergar*, *Rechazar*) y puede **revertir decisiones** con motivo antes del pago o cierre.
- **Registro de pagos:** registra pagos externos, retenciones ATP y rectificaciones, administra catálogos y puede **enviar comprobantes al proveedor** por correo en 1 clic.
- **Revisión documental:** revisa archivos con visor integrado y alerta de archivo repetido (`SHA-256`).
- **Cierre de gastos y Excepciones:** ejecuta el **cierre administrativo** (`SPEC-033`) y otorga o revoca **excepciones temporales por urgencia** ante mora documental.
- **Lectura global / Dirección:** consulta bandejas, reportes directivos y respaldos autorizados manteniendo reservados los datos bancarios (CBU/alias).

---

## 2. Modalidades: compra directa vs. reintegro

- **Compra directa a proveedor:** Cooperadora abona directamente al proveedor. Podés presentar el gasto con un **presupuesto o proforma**, pero tras el pago debés subir la **factura definitiva del proveedor** dentro del plazo de gracia para evitar mora documental.
- **Reintegro a solicitante:** abonás primero el gasto y Cooperadora te reintegra el importe. Exige contar con la **factura o ticket fiscal** antes de registrar el pago y no genera mora posterior.

---

## 3. Presentar una solicitud de gasto (`/gastos/presentar/`)

1. En el menú lateral elegí **Solicitud de gasto** y hacé clic en **+ Nueva solicitud**.
2. Completá los campos principales:
   - **Concepto / observaciones:** descripción clara del gasto y su destino.
   - **Importe estimado · ARS:** monto en formato argentino (`es-AR`, por ejemplo `85400,00`; se formatea automáticamente al salir del campo).
   - **Modalidad de gasto:** *Compra directa a proveedor* o *Reintegro a solicitante*.
   - **Centro de costo:** seleccioná el área correspondiente del catálogo oficial de **34 centros de costo** activos.
3. *(Opcional)* Desplegá **Respaldo del gasto** para adjuntar el presupuesto/proforma o la factura inicial (PDF, JPG o PNG).
4. *(Opcional)* Desplegá **Datos de transferencia bancaria**:
   - **Proveedor frecuente (recomendado):** seleccioná un proveedor habitual del catálogo de Cooperadora. Por privacidad (`SPEC-013`), el selector muestra exclusivamente **Nombre · CUIT** y nunca expone el CBU/alias en el navegador; al guardar, el servidor crea una instantánea inmutable para tesorería.
   - **Carga manual:** si no es proveedor frecuente, dejá *"Cargar datos bancarios manualmente…"* y completá los cuatro campos obligatorios (*Titular o empresa de la cuenta*, *CUIT / CUIL*, *CBU o alias real* — sin escribir el literal `"frecuente"` — y *Correo para el comprobante*).
5. Hacé clic en **Enviar solicitud**.

![Formulario de presentación de gasto con Proveedor frecuente seleccionado](manual-img/03-gastos-presentar-proveedor.png)

> **Importante:** si registrás compras directas pagadas con rendición vencida por encima del máximo permitido, o si tenés un bloqueo de presentación activo en Gastos, la pantalla muestra el detalle de trámites a regularizar y bloquea nuevas altas hasta regularizarlos o contar con una excepción vigente.

![Bandeja de solicitudes del titular con aviso de rendiciones pendientes](manual-img/04-gastos-bandeja-bloqueo.png)

---

## 4. Bandeja, evaluación y reversión de decisiones

En **Solicitudes de gasto** (`/gastos/`) podés usar la pestaña **Requieren atención**, buscar por concepto, número, solicitante, **proveedor o CUIT** (con o sin guiones, sobre trámites visibles según `SPEC-013`), filtrar por estado/pendiente/fecha y abrir la **vista rápida** sin perder tus filtros.

![Bandeja operativa de solicitudes de gasto](manual-img/05-gastos-bandeja-operadora.png)

Al abrir una solicitud en estado **Presentada** (o **Postergada**), quien evalúa puede:

- **Aceptar:** habilita la solicitud para el registro del pago externo (motivo opcional).
- **Observar:** devuelve el trámite al solicitante en estado **Observada** para su corrección (**motivo obligatorio**).
- **Postergar:** deja el trámite en espera (**motivo obligatorio**).
- **Rechazar:** deniega definitivamente el trámite (**motivo obligatorio**).
- **Revertir decisión:** si una solicitud fue **Aceptada** o **Rechazada** por error y todavía **no tiene pago externo ni cierre**, podés desplegar **Revertir decisión**, consignar el motivo obligatorio y devolverla a **Presentada** conservando la trazabilidad en el historial.

![Detalle de solicitud con controles de evaluación y respaldos comerciales](manual-img/06-gastos-detalle-decision.png)

---

## 5. Corregir y reenviar una solicitud observada

1. En el detalle del trámite observado, leé la fecha y el **Motivo** vigente y pulsá **Corregir solicitud**.
2. Editá **Concepto / observaciones**, **Monto estimado** y/o **Centro de costo** y confirmá con **Guardar y reenviar**.
3. El trámite vuelve a **Presentada** dejando el evento **Subsanación de solicitud** en la cronología. Si necesitás corregir datos bancarios o archivos, usá las secciones **Datos de transferencia** o **Respaldo comercial** del detalle.

---

## 6. Documentos: visor, reemplazo, revisión y aviso de archivo repetido

- **Incorporar o reemplazar:** desde **Respaldo comercial** podés subir un nuevo archivo o pulsar **Reemplazar** sobre una versión vigente. Cada versión anterior se conserva como historial inmutable.
- **Visor y descarga:** los perfiles autorizados pueden previsualizar PDF e imágenes en línea mediante **Ver archivo** o bajar el archivo con **Descargar**.
- **Revisión documental (`/documentos/<id>/revision/`):** registra el resultado **Aceptado**, **Observado** (motivo obligatorio) o **Rechazado** (motivo obligatorio).
- **Detección de archivo repetido:** si la huella criptográfica (`SHA-256`) coincide con un archivo cargado en otra solicitud, la pantalla muestra el aviso **Archivo idéntico en otro gasto** con enlace directo al otro trámite.

![Revisión documental con alerta de archivo idéntico en otro gasto](manual-img/07-documento-revision-repetido.png)

---

## 7. Pago externo, retención ATP, rectificación y envío al proveedor

El sistema **no ejecuta transferencias bancarias ni opera con home banking**: registra y audita pagos realizados por fuera de la aplicación.

1. Sobre una solicitud **Aceptada** con respaldo compatible, hacé clic en **Registrar pago externo** (disponés del botón **Copiar** junto al CBU/alias en *Datos de transferencia*).
2. Cargá la **fecha de pago**, el **monto bruto**, la **retención ATP Chaco** (con soporte de sugerencia según los parámetros vigentes), la **referencia bancaria externa** y el **comprobante bancario** (obligatorio).
3. Si la retención ATP es mayor a `$ 0`, podés adjuntar la **constancia ATP** en el mismo acto o luego mediante **Incorporar constancia ATP**.
4. Para corregir datos o comprobantes antes del cierre, utilizá **Rectificar pago** con motivo obligatorio (conserva historial de versiones *Antes / Después*).

### Envío manual de comprobantes al proveedor (optativo)

En la tarjeta **Pago externo** del detalle, quienes tienen permiso de registro de pagos y lectura documental disponen del bloque **Envío de comprobantes al proveedor**:

1. Desplegá **Enviar comprobantes al proveedor**.
2. Verificá o editá el **Correo electrónico del proveedor** (prellenado desde la última revisión de datos de transferencia).
3. Seleccioná los archivos a adjuntar (**Comprobante bancario** y/o **Constancia de retención ATP**) y pulsá **Enviar al proveedor**.
4. El sistema envía un correo institucional **Cooperadora UTN FRRe** con los adjuntos y registra fecha, destinatario, actor y estado (`Enviado` / `Fallido`). **Este envío es optativo y jamás bloquea ni condiciona el cierre administrativo.**

![Bloque de Pago externo con visor documental y envío de comprobantes al proveedor](manual-img/08-gastos-detalle-pago-envio-proveedor.png)

---

## 8. Mora documental, excepciones por urgencia y recordatorios

- Las **compras directas** pagadas sin factura definitiva vigente (en revisión o aceptada) muestran su **fecha de vencimiento** (plazo ordinario + extensión de gracia hasta el día 15 del mes siguiente para pagos de fin de mes).
- Desde **Reporte → Pendientes hoy → Ver por titular** (`/gastos/reportes/deuda-documental/`) se consulta el listado agrupado por solicitante.
- Quienes cuentan con el perfil **Excepciones por urgencia de gastos** pueden otorgar (o revocar) una **excepción temporal** con fecha límite y motivo obligatorio desde la ficha del titular, levantando temporalmente el bloqueo de presentación sin cerrar los pendientes.
- Para avisar por correo antes y al vencer el plazo, el sistema provee el comando idempotente `python manage.py enviar_recordatorios_deuda` (configurable vía `GASTOS_RENDICION_RECORDATORIO_DIAS` y testeable con `--dry-run`).

![Tablero de rendiciones pendientes por titular y acceso a excepciones por urgencia](manual-img/09-gastos-deuda-y-excepcion.png)

---

## 9. Cierre administrativo explícito

El cierre administrativo certifica que un gasto pagado cuenta con toda su documentación obligatoria revisada y **Aceptada**:

- Solicitud **Aceptada** con **pago externo registrado**.
- **Factura de proveedor definitiva** vigente y **Aceptada** (presupuestos, proformas o tickets no fiscales no habilitan el cierre).
- **Comprobante bancario** vigente y **Aceptado**.
- Si hubo retención ATP > 0: **Constancia ATP** vigente y **Aceptada**.

Cuando se cumplen todos los requisitos, se habilita **Cerrar trámite** en el detalle. Al confirmar (con observación opcional), el trámite queda marcado como **Cerrada**, deja de computarse como deuda documental y bloquea modificaciones o nuevas cargas posteriores.

---

## 10. Avisos, reportes, catálogos y uso móvil

- **Avisos (`/avisos/`):** centraliza alertas de solicitudes, decisiones, pagos y facturas observadas (junto con el circuito de Facturación), con enlaces directos al motivo pendiente. Ver [guía de avisos](avisos-web-gastos.md).

![Bandeja unificada de avisos web](manual-img/12-avisos-unificados.png)

- **Catálogos y parámetros (`/gastos/administracion/catalogos/`):** administración de los **34 centros de costo** (alta solo con nombre y código interno automático), el catálogo de **Proveedores frecuentes** —ambos con switch reversible *Activo / Inactivo* y edición modal desde el ícono lápiz— y los **Parámetros de retención ATP** (ver [guía de administración y reportes](administracion-formularios-reportes.md)).

![Gestión de Proveedores frecuentes y parámetros ATP en Catálogos](manual-img/13b-catalogos-proveedores-atp.png)

- **Reporte directivo de Gastos (`/gestion/reportes/gastos/`):** KPIs de ejecución (bruto, retención ATP, neto), comprometido por pagar, pendientes globales, evolución cuatrimestral, desglose por centro de costo e impresión A4.

![Reporte directivo de Gastos 2026](manual-img/14-reportes-gastos-2026.png)

- **Uso en celular y modo oscuro:** todas las bandejas, formularios y detalles son responsivos (`390 px`) con tema claro y oscuro seleccionable desde el perfil del menú lateral.

![Vista móvil de solicitudes de gasto](manual-img/16-vista-movil-gastos.png)
