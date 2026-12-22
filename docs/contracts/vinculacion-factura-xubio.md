# Vinculación de facturas existentes de Xubio y recuperación de PDF — contrato v1

- Fecha: 19/12/2026. Estado: **contrato de diseño (sin implementación de código ni conexión activa)**.
- Issue: [#247](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/247).
- Manual operativo vigente para Sistemas UTN: [integracion-xubio-sistemas.md](../guides/integracion-xubio-sistemas.md).
- Relación con fuentes vigentes: extiende [referencias-xubio.md](referencias-xubio.md) y conserva sin cambios las reglas de [SPEC-005](../specs/005-matias-facturas-notas.md), [SPEC-007](../specs/007-matias-seguimiento-cierre.md) y [SPEC-018](../specs/018-matias-registro-externo-simplificado.md).
- Alcance técnico: lectura de comprobantes ya emitidos en Xubio, vinculación controlada a una `SolicitudFacturacion` y descarga privada del PDF en `documentos`. **No incluye** emisión, numeración, solicitud de CAE, envío automático de correos ni escrituras en Xubio.

## 1. Propósito y límite de responsabilidad

Permitir que un operador autorizado consulte una factura ya emitida en Xubio, verifique sus datos frente a una solicitud abierta, la vincule sin duplicar registros y recupere su PDF privado al módulo `documentos` con reintento seguro ante fallos de descarga.

- **Xubio** conserva el comprobante emitido y expone consultas de lectura (`GET`) y generación de enlace temporal de PDF (`GET /imprimirPDF`).
- **Facturación** valida precondiciones, normaliza el candidato externo, exige confirmación humana explícita y registra el vínculo mediante el servicio local de comprobantes (`ComprobanteExterno`, inmutable, `procedencia = EXTERNO_XUBIO`).
- **`documentos`** almacena únicamente bytes reales verificados (`%PDF-`) descargados por el servidor y aplica sus controles de tamaño, versiones, permisos y revisión. No realiza llamadas HTTP a Xubio.
- **Independencia operativa:** la indisponibilidad de Xubio, la falta de credenciales o la desactivación de la integración no impiden el registro manual (`referencias-xubio.md`) ni el cierre/anulación de solicitudes (`SPEC-007`).

## 2. Identificación del comprobante y correspondencia local

Cada comprobante vinculado conserva **dos identificaciones complementarias**:

1. **Identidad fiscal local (obligatoria e inmutable en `ComprobanteExterno`):**
   - `cuit_emisor` (11 dígitos, obtenido de la configuración institucional de la empresa conectada, validado con dígito verificador).
   - `tipo`: únicamente `FACTURA`, `NOTA_CREDITO` o `NOTA_DEBITO` (correspondencia candidata con Xubio `tipo`: `1 -> FACTURA`, `2 -> NOTA_DEBITO`, `3 -> NOTA_CREDITO`; tipos `4` Recibo y `5` Informe Diario se rechazan).
   - `letra` (`A`–`Z`), `punto_venta` (`1`–`99999`) y `numero` (`1`–`99999999`), extraídos de `numeroDocumento` / `puntoVenta` según regla verificada en la etapa de implementación.
   - Mantiene las restricciones SQL vigentes: `uq_comprobante_identidad_externa` (única entre comprobantes vigentes `sustituido = False`) y `uq_una_factura_por_solicitud`.
2. **Identificación técnica de Xubio (única por comprobante lógico):**
   - Clave compuesta `(empresa_xubio_id, recurso_xubio, transaccion_id)`, donde `recurso_xubio = "comprobanteVentaBean"` y `transaccion_id` es el entero devuelto por `GET /comprobanteVentaBean/{id}`.
   - No sustituye la identidad fiscal ni identifica una solicitud por sí sola.
   - Se conserva a través de sucesores/correcciones del mismo comprobante lógico y es única entre vínculos vigentes (restricción SQL en PostgreSQL al implementar).
   - `externalId` de Xubio se registra sólo como dato informativo de trazabilidad cuando exista; no se asume como clave de solicitud ni habilita vinculación automática sin confirmación humana.

## 3. Entradas, salidas y flujo de operaciones

El límite arquitectónico es **consulta externa → candidato normalizado (sin persistir) → confirmación humana → escritura local transaccional**. No se mantienen transacciones SQL abiertas durante llamadas HTTP a Xubio ni se consulta Xubio en `GET` de detalle o al evaluar el cierre.

### 3.1 Operación A — Consultar candidato en Xubio (sólo lectura)

- **Entrada:**
  - `actor` autenticado.
  - `solicitud_id` (abierta y visible para el actor).
  - Criterio de búsqueda acotado: `transaccion_id` o rango `fecha_desde` / `fecha_hasta` (más filtros locales en memoria si el endpoint no filtra por receptor).
- **Llamadas externas permitidas:**
  - `POST /TokenEndpoint` (OAuth2 `client_credentials` en servidor, renovando según `expires_in`).
  - `GET /comprobanteVentaBean` (listado acotado) y `GET /comprobanteVentaBean/{transaccion_id}` (detalle obligatorio para leer totales, cliente y estado fiscal; no confiar en totales del listado ni de un `POST` previo).
  - `GET /clienteBean/{cliente_id}` cuando el detalle no incluya el CUIT del receptor.
- **Salida (candidato normalizado en memoria, nunca persistido):**
  - Identificación técnica (`empresa_xubio_id`, `recurso_xubio`, `transaccion_id`).
  - Datos fiscales normalizados: `tipo`, `cuit_emisor`, `letra`, `punto_venta`, `numero`, `fecha_emision`, `importe` (`Decimal` exacto de 2 decimales, sin `float`), `moneda_codigo`.
  - Datos del receptor en Xubio: `cliente_id`, `cuit_receptor_xubio` (normalizado a 11 dígitos sin guiones, si existe), `nombre_receptor_xubio`, `categoria_fiscal_xubio`.
  - Estado fiscal informativo: `cae` (cadena o nulo), `cae_vencimiento` (si existe), `punto_venta_electronico` (booleano/desconocido).
  - Diagnóstico frente a la solicitud destino: coincidencias, bloqueos duros, advertencias confirmables y estado de existencia local (`NUEVO`, `COINCIDE_MANUAL_MISMA_SOLICITUD`, `COLISION_OTRA_SOLICITUD`).

### 3.2 Operación B — Confirmar vinculación de factura existente (y descarga opcional/inicial de PDF)

- **Entrada:**
  - `actor` autenticado.
  - `solicitud_id` y `version_concurrencia` / huella de la vista.
  - `transaccion_id` seleccionado.
  - `confirmar_diferencia_importe` (booleano + `motivo_diferencia`, obligatorio sólo si el importe difiere del importe solicitado).
  - `confirmar_enlace_manual` (booleano, obligatorio sólo si ya existe un `ComprobanteExterno` manual con la misma identidad fiscal en la misma solicitud).
  - `recuperar_pdf` (booleano, predeterminado `True`).
  - `conformidad_documental` (booleano, predeterminado `False`; sólo aplicable si se recupera PDF y el actor posee permiso de revisión documental).
- **Secuencia transaccional (sin HTTP dentro de la transacción SQL):**
  1. Revalidar en servidor permisos, visibilidad de solicitud y estado abierto.
  2. Reconsultar `GET /comprobanteVentaBean/{transaccion_id}` (y `GET /clienteBean/{id}` si falta CUIT) fuera de la transacción para evitar vincular un candidato obsoleto.
  3. Validar precondiciones, discrepancias y política de autorización fiscal (sección 4).
  4. Si `recuperar_pdf = True`, invocar `GET /imprimirPDF?idtransaccion={transaccion_id}&tipoimpresion=1` y descargar el binario server-side desde `urlPdf` con timeout y límite de tamaño acotados, validando cabecera `%PDF-` y contenido no vacío.
     - Si la descarga del PDF falla, **no se aborta la posibilidad de trazabilidad ni se reemite nada**: se ofrece o bien persistir la vinculación válida sin PDF (estado `PDF_PENDIENTE_REINTENTO`, compatible con `referencias-xubio.md`) o bien devolver error acotado sin escritura parcial según el modo elegido en la confirmación, garantizando que el reintento posterior use la Operación C.
  5. Abrir transacción SQL bloqueando `TramiteBase` y `SolicitudFacturacion` en el orden vigente de Facturación (`SPEC-007`), verificar `version_concurrencia` / unicidad fiscal / unicidad técnica y persistir:
     - Caso `NUEVO`: crea `ComprobanteExterno` (`procedencia = EXTERNO_XUBIO`, `documento = doc_o_null`) + registro de vínculo técnico Xubio + (si hay PDF) `Documento` y, si corresponde, conformidad documental en la misma operación atómica.
     - Caso `COINCIDE_MANUAL_MISMA_SOLICITUD`: no crea una segunda factura ni sobrescribe campos inmutables; registra el enlace técnico Xubio al comprobante vigente existente (y si se aporta el primer PDF, aplica la regla de primer adjunto trazable de `referencias-xubio.md` sin `ActualizacionRespaldo(anterior=NULL)`).
  6. Registrar evento/historial con actor autenticado y fecha/hora del servidor.
- **Salida:** comprobante vigente vinculado, estado de recuperación del PDF (`DESCARGADO`, `OMITIDO`, `PENDIENTE_REINTENTO`), vínculo documental si existe e historial actualizado.

### 3.3 Operación C — Reintentar recuperación de PDF (idempotente, sin reemitir)

- **Entrada:** `actor`, `solicitud_id`, `comprobante_id` (vigente, con vínculo técnico Xubio y sin PDF asociado todavía), `version_concurrencia` / huella, `conformidad_documental` (opcional, según permisos).
- **Comportamiento:**
  - Verifica que el comprobante siga vigente, pertenezca a la solicitud abierta y no tenga ya un PDF vigente (si ya tiene PDF, devuelve respuesta idempotente indicando que el archivo ya fue recuperado, sin descargar ni duplicar nada).
  - Descarga el PDF desde Xubio usando el `transaccion_id` ya vinculado (sólo `GET /imprimirPDF` + descarga de `urlPdf`, **nunca** `POST` de emisión).
  - Persiste el primer PDF real bajo transacción SQL con el mecanismo trazable de primer adjunto (sin `ActualizacionRespaldo(anterior=NULL)`), actualiza la huella de resolución de `SPEC-007` y deja el documento en `PENDIENTE` (o `ACEPTADO` si el operador marcó conformidad conjunta con permiso de revisión).
  - Si vuelve a fallar la red o el PDF es inválido, no altera el comprobante ya vinculado ni deja archivos huérfanos en `documentos`.

## 4. Validaciones, invariantes y reglas de negocio

| Validación | Regla contractual | Resultado si falla |
|---|---|---|
| Estado de solicitud | Debe estar abierta (`PRESENTADA` u `OBSERVADA`, nunca `BORRADOR_TECNICO`, `CERRADA` ni `ANULADA`). | Bloqueo duro (`409`/`422`), sin cambios. |
| Tipo de comprobante | Sólo `1` (Factura), `2` (Nota de Débito) o `3` (Nota de Crédito). Presupuestos y recibos excluidos. | Bloqueo duro, sin cambios. |
| Empresa / emisor | El `cuit_emisor` configurado para la conexión debe coincidir con el emisor esperado (y con la factura de origen en caso de notas). | Bloqueo duro, sin cambios. |
| Moneda | Debe corresponder a ARS (`PESOS_ARGENTINOS`). No se realiza conversión de moneda. | Bloqueo duro, sin cambios. |
| Receptor (CUIT) | El CUIT normalizado del cliente en Xubio debe coincidir con `solicitud.cuit_receptor`. No se sustituye un receptor identificado por Consumidor Final genérico. | Bloqueo duro (`DISCREPANCIA_RECEPTOR`), sin cambios. |
| Importe | `Decimal` exacto (`0.01` a `9999999999.99`). Si coincide con `solicitud.importe_factura`, avanza directo; si difiere, muestra diferencia exacta y exige confirmación explícita con motivo (coherente con `SPEC-005`). | Advertencia bloqueante hasta confirmación explícita. |
| Autorización fiscal / estado | Si el entorno exige facturación electrónica (producción), requiere `CAE` no vacío y estado válido confirmado. En entorno de ensayo con punto de venta no electrónico (`factElectronicaConXB = 0`), sólo se admite vinculación si la configuración explícita del entorno permite comprobantes sin CAE y se rotula visiblemente como sin CAE. | Bloqueo duro en producción si falta CAE o el comprobante está anulado/inválido. |
| Unicidad fiscal y técnica | No puede duplicar `(cuit_emisor, tipo, letra, punto_venta, numero)` ni `(empresa_xubio_id, recurso_xubio, transaccion_id)` ni violar `uq_una_factura_por_solicitud`. | Enlace controlado sólo si es misma solicitud + misma identidad fiscal manual; en cualquier otro caso, rechazo explícito (`409`). |
| Integridad de PDF | Firma `%PDF-`, tipo MIME compatible, tamaño dentro del límite de `documentos`, descargado por servidor desde host permitido de Xubio. | Rechazo del archivo sin crear `Documento` vacío ni compensaciones incompletas. |

### Seguridad del enlace `urlPdf` y credenciales

- Credenciales OAuth2 (`client_id`, `client_secret`) y tokens Bearer viven exclusivamente en configuración/memoria de servidor; nunca en Git, HTML, respuestas JSON al cliente, URLs ni logs.
- `urlPdf` devuelta por `GET /imprimirPDF` puede permitir descarga sin cabecera `Authorization: Bearer`. Debe tratarse como **secreto efímero**:
  - Validar esquema HTTPS y dominio permitido de Xubio antes de descargar (prevención de SSRF).
  - Descargar inmediatamente en servidor con timeout y tope de bytes.
  - **Nunca** persistir `urlPdf` en base de datos, **nunca** registrarla en logs ni historial y **nunca** enviarla por correo al solicitante o al receptor.
- **Distinción de HTTP `401`:** la API de Xubio puede responder HTTP `401` con `FunctionalException` ante errores funcionales. Sólo renovar el token y reintentar una lectura una vez cuando la respuesta indique token inválido/expirado; ante error funcional, cortar y devolver error mapeado sin reintentar a ciegas.

## 5. Permisos por actor y objeto

| Operación | Capacidades requeridas en servidor | Autorización por objeto |
|---|---|---|
| Consultar candidato Xubio (Operación A) | `facturacion.registrar_factura_externa` | Solicitud visible, operativa y abierta. |
| Vincular factura sin PDF (Operación B, `recuperar_pdf = False` o fallback) | `facturacion.registrar_factura_externa` | Solicitud visible, operativa y abierta. |
| Vincular factura con PDF o reintentar PDF (Operaciones B y C) | `facturacion.registrar_factura_externa` + `documentos.incorporar` | Solicitud visible, operativa y abierta. |
| Marcar conformidad documental conjunta sobre el PDF recuperado | Las anteriores + capacidades vigentes de revisión y consulta de metadatos (`SPEC-005`) | Misma solicitud y versión documental recién incorporada. |
| Consultar comprobante vinculado / descargar PDF | Visibilidad de la solicitud; descarga requiere capacidad documental independiente (`SPEC-003` / `SPEC-005`) | Verificación por objeto incluso por URL directa; sin revelar metadatos protegidos ni datos bancarios/externos a usuarios sin permiso. |

- Un solicitante común o un lector sin `facturacion.registrar_factura_externa` recibe denegación (`403`/`404` según visibilidad) sin ejecutar llamadas a Xubio ni filtrar información externa.
- Las capacidades de cierre (`facturacion.cerrar`) o anulación (`facturacion.anular`) no habilitan por sí solas a consultar ni vincular comprobantes de Xubio.

## 6. Compatibilidad con `referencias-xubio.md` y `SPEC-007`

- **Registro manual intacto:** si Xubio no está configurado, está caído o devuelve error, el operador continúa registrando referencias manuales con o sin PDF según [referencias-xubio.md](referencias-xubio.md).
- **Pendientes y cierre (`SPEC-007`):**
  - Una factura vinculada desde Xubio **sin PDF** (por omisión o por fallo transitorio de descarga) satisface el registro de factura y no bloquea el cierre por ausencia de archivo, exactamente igual que una referencia manual `EXTERNO_XUBIO`.
  - Una factura vinculada **con PDF recuperado** ingresa a `documentos` en estado `PENDIENTE` (salvo conformidad conjunta autorizada). Mientras el PDF vigente esté `PENDIENTE`, `OBSERVADO` o `RECHAZADO`, bloquea el cierre y la anulación según `SPEC-007`.
  - No se permite desvincular ni borrar el PDF para eludir una observación o rechazo.
  - El cálculo de neto, seguimiento financiero y **huella de resolución** incorpora la vinculación, el enlace técnico y el primer PDF recuperado. Los eventos de correo/envío siguen fuera de la huella.
  - **Registrar o vincular una factura desde Xubio nunca acredita un cobro ni cierra el trámite automáticamente.** La verificación de cobros y sus respaldos permanecen intactos.

## 7. Manejo de errores e idempotencia

| Escenario de fallo | Código / diagnóstico esperado | Garantía de integridad |
|---|---|---|
| Timeout, red caída, HTTP `5xx` o cuota excedida en Xubio | Error acotado (`XUBIO_NO_DISPONIBLE`) | Sin cambios en BD ni archivos; operación manual disponible. |
| Credenciales inválidas o token no renovable | Error de configuración (`XUBIO_AUTENTICACION`) sin exponer secretos | Sin cambios en BD ni reintentos en bucle. |
| `transaccion_id` inexistente (`404`) o respuesta incompleta | Error acotado (`COMPROBANTE_NO_ENCONTRADO` / `RESPUESTA_INVALIDA`) | Sin candidato persistido. |
| Discrepancia de CUIT, moneda o tipo | Error de validación (`DISCREPANCIA_RECEPTOR` / `MONEDA_NO_ADMITIDA` / `TIPO_NO_ADMITIDO`) | Sin escritura parcial. |
| Reenvío concurrente de Operación B o pantalla obsoleta | Conflicto (`409`) por `version_concurrencia` / lock / constraints SQL | Un único `ComprobanteExterno` y un único vínculo técnico; sin duplicados ni eventos repetidos. |
| Fallo de descarga de `urlPdf` o binario corrupto | Estado `PDF_PENDIENTE_REINTENTO` o error de descarga acotado | No crea `Documento` vacío, no guarda `urlPdf`, no reemite comprobante; habilita Operación C. |
| Reintento repetido de Operación C cuando el PDF ya existe | Respuesta idempotente (`PDF_YA_VINCULADO`) | Sin nueva descarga ni duplicación de `Documento`. |

## 8. Ejemplos sintéticos verificables

Todos los datos siguientes son **sintéticos** (CUITs ficticios, identificadores de ensayo y dominios `.invalid`).

### Ejemplo 1 — Coincidencia válida (vinculación + PDF privado)

- **Contexto:** Solicitud `#410` (`PRESENTADA`), `cuit_receptor = "30700000011"`, `importe_factura = Decimal("45000.00")`, sin comprobante vigente. Emisor configurado: `cuit_emisor = "30700000999"`, `empresa_xubio_id = "EMP_DEMO_01"`.
- **Respuesta normalizada de `GET /comprobanteVentaBean/9001001`:**
  - `tipo = 1` (`FACTURA`), `numeroDocumento = "C-00004-00000123"`, `fecha = "2026-12-18"`, `importetotal = "45000.00"`, `moneda = "PESOS_ARGENTINOS"`, `cliente.cuit = "30-70000001-1"`, `CAE = "76500000000123"`.
- **Confirmación del operador:** `confirmar_diferencia_importe = False`, `recuperar_pdf = True`, `conformidad_documental = False`.
- **Resultado esperado:**
  - Se descarga PDF válido (`%PDF-`) desde `urlPdf` en servidor sin loguear el enlace.
  - Se crean atómicamente `ComprobanteExterno` (`Factura C 00004-00000123`, `45000.00 ARS`, `EXTERNO_XUBIO`), el vínculo técnico `(EMP_DEMO_01, comprobanteVentaBean, 9001001)` y `Documento` en estado `PENDIENTE`.
  - No se registra cobro ni se cierra la solicitud.

### Ejemplo 2 — Diferencias de receptor o de importe

- **Subcaso 2A (receptor distinto — bloqueo duro):**
  - Solicitud `#411` tiene `cuit_receptor = "30700000011"`. El comprobante `9001002` en Xubio pertenece al cliente `cuit = "20200000023"` (o a `Consumidor Final` sin CUIT).
  - **Resultado esperado:** rechazo inmediato con `DISCREPANCIA_RECEPTOR`, mostrando ambos CUITs al operador autorizado. No se crea comprobante, vínculo ni documento.
- **Subcaso 2B (importe distinto — advertencia + confirmación explícita):**
  - Solicitud `#412` tiene `cuit_receptor = "30700000011"` e `importe_factura = Decimal("45000.00")`. El comprobante `9001003` tiene el mismo CUIT receptor, ARS y `CAE` válido, pero `importetotal = Decimal("42500.00")`.
  - **Resultado esperado:** la vista previa marca la diferencia (`-2500.00 ARS`) y bloquea la confirmación mientras `confirmar_diferencia_importe = False` o falte `motivo_diferencia`. Con confirmación explícita y motivo, vincula el importe real del comprobante (`42500.00 ARS`) dejando el motivo en historial; el seguimiento financiero y el cierre se evalúan sobre el neto real de `42500.00 ARS`.

### Ejemplo 3 — Detección de duplicados y colisiones

- **Subcaso 3A (carga manual previa en la misma solicitud — enlace controlado):**
  - Solicitud `#413` ya tiene registrado manualmente `ComprobanteExterno` (`Factura C 00004-00000124`, `cuit_emisor = "30700000999"`, `EXTERNO_XUBIO`, sin PDF ni vínculo técnico). El operador consulta `9001004` con la misma identidad fiscal e importe.
  - **Resultado esperado:** diagnóstico `COINCIDE_MANUAL_MISMA_SOLICITUD`. Exige `confirmar_enlace_manual = True`. Al confirmar, enlaza `(EMP_DEMO_01, comprobanteVentaBean, 9001004)` al comprobante existente (y adjunta el primer PDF si se pidió) **sin crear una segunda factura** ni alterar campos inmutables.
- **Subcaso 3B (ya vinculado a otra solicitud o doble envío concurrente — rechazo):**
  - El comprobante `9001001` (`Factura C 00004-00000123`) ya está vinculado a la solicitud `#410`. Un operador intenta vincular `9001001` a la solicitud `#414` (o dispara dos `POST` simultáneos sobre `#410`).
  - **Resultado esperado:** rechazo con `409` (`COMPROBANTE_YA_VINCULADO`), sin reasignar la factura a `#414`, sin duplicar registros ni eventos y sin descargar ni almacenar archivos adicionales.

### Ejemplo 4 — Fallo en la recuperación del PDF y reintento seguro sin reemitir

- **Contexto:** Solicitud `#415` (`PRESENTADA`), comprobante `9001005` válido (`Factura C 00004-00000125`, coincidencia exacta). Al confirmar Operación B con `recuperar_pdf = True`, `GET /imprimirPDF` responde `200`, pero la descarga de `urlPdf` falla por timeout (`504`).
- **Resultado en el primer intento:**
  - Si el operador eligió guardar la vinculación ante fallo de PDF: se persiste `ComprobanteExterno` sin archivo (`documento = None`) y el vínculo técnico `(EMP_DEMO_01, comprobanteVentaBean, 9001005)` con estado `PDF_PENDIENTE_REINTENTO`. No se crea `Documento` vacío ni se persiste `urlPdf`.
  - El cierre de `#415` no queda bloqueado por la ausencia del PDF dispensado, pero el detalle ofrece la acción «Reintentar descarga de PDF desde Xubio» (Operación C).
- **Resultado en el reintento (Operación C):**
  - El operador ejecuta Operación C sobre el comprobante ya vinculado. El sistema ejecuta **únicamente** `GET /imprimirPDF?idtransaccion=9001005&tipoimpresion=1` + descarga de `urlPdf` (cero llamadas `POST` de emisión).
  - Al obtener el PDF válido, lo incorpora como primer adjunto trazable en `documentos` (`PENDIENTE`), actualiza la huella de resolución y pasa el estado a `DESCARGADO`. Un segundo clic posterior devuelve `PDF_YA_VINCULADO` de forma idempotente.

## 9. Validaciones externas pendientes antes de implementar

Las siguientes definiciones **no están aprobadas** por este contrato y deben confirmarse antes de habilitar la integración en producción (no bloquean pruebas técnicas aisladas en entorno de ensayo sin CAE):

### Cooperadora y contabilidad
1. Condición fiscal exacta de la Asociación Cooperadora en Xubio (tipo/letra de factura emitida, alícuotas o exenciones).
2. Plan contratado de Xubio y permisos efectivos de la App Cliente (incluyendo disponibilidad de centros de costo y puntos de venta).
3. Regla operativa ante diferencia de importe entre solicitud y factura emitida en Xubio (confirmación con motivo vs bloqueo duro) y tratamiento de Consumidor Final sin CUIT.
4. Confirmación de los formatos reales de `numeroDocumento`, `puntoVenta` y `CAE` en los comprobantes emitidos por Cooperadora.
5. Definición de quién queda autorizado a consultar/vincular comprobantes de Xubio y si las notas de crédito/débito también se vincularán por API en el primer tramo.

### Sistemas UTN / Infraestructura
6. Salida HTTPS permitida desde el servidor de la aplicación hacia los hosts oficiales de la API y descarga de PDF de Xubio.
7. Custodia de credenciales OAuth2 por entorno (variables/secretos gestionados fuera del repositorio) y política de rotación.
8. Límites de timeout, tamaño máximo de PDF y retención/copias de seguridad en `documentos`.

### Soporte técnico de Xubio
9. Disponibilidad de entorno de homologación o sandbox fiscal para validar comprobantes electrónicos con `CAE`.
10. Política de vigencia y restricciones de acceso de `urlPdf` devuelta por `GET /imprimirPDF`.
11. Límites de tasa (*rate limits*), paginación garantizada en `GET /comprobanteVentaBean` y semántica definitiva de códigos `401`/`FunctionalException`.
