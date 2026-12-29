# Manual técnico y operativo de integración con Xubio para Sistemas UTN

**SysCoop · Asociación Cooperadora — UTN Facultad Regional Resistencia**

- **Estado:** manual operativo vigente sobre la base implementada en **SysCoop** (carriles manual, Excel/CSV, API sólo lectura, emisión asistida por lote e individual y envío de facturas por correo con PDF desde la plataforma).
- **Audiencia:** equipo de Sistemas UTN FRRe y administración técnica de Asociación Cooperadora.
- **Referencias relacionadas:**
  - [Despliegue y traspaso a Sistemas UTN (`despliegue-produccion-utn.md`)](despliegue-produccion-utn.md)
  - [Manual de contabilidad (`manual-contabilidad.md`)](manual-contabilidad.md)
  - [Preparación histórica y referencias manuales (`preparacion-xubio.md`)](preparacion-xubio.md)
  - [Contrato de vinculación y recuperación de PDF (`vinculacion-factura-xubio.md`)](../contracts/vinculacion-factura-xubio.md)
  - [Datos operativos y rendición documental de Gastos (`013-franco-datos-operativos-transferencia.md`)](../specs/013-franco-datos-operativos-transferencia.md)
- **Alcance de seguridad:** todos los ejemplos, CUITs, identificadores, correos y capturas de este manual son **100 % sintéticos**. Ninguna credencial, token ni URL firmada de Xubio se versiona en Git.

---

## 1. Visión general y 4 carriles progresivos (opt-in y reversibles)

La integración con Xubio en **SysCoop** es **opt-in, progresiva y reversible por configuración de entorno**. Ningún carril elimina al anterior: ante caída de Xubio, vencimiento de credenciales o decisión operativa de volver atrás, el sistema sigue funcionando sin migraciones ni cambios de código.

| Carril | Activación | Rutas principales | Qué resuelve | Dependencia de Xubio API |
| --- | --- | --- | --- | --- |
| **0. Referencia manual** | Siempre activo | `/facturacion/<numero>/comprobantes/nuevo/`, `/facturacion/<numero>/comprobantes/<comprobante_id>/envio/`, `/facturacion/<numero>/comprobantes/<comprobante_id>/enviar-correo/` | Registro manual de factura o nota externa (`procedencia=EXTERNO_XUBIO`) con PDF opcional, envío declarado o envío SMTP con PDF desde la plataforma y acuse voluntario del titular. | Ninguna |
| **1. Sólo Excel + CSV** | `XUBIO_ENABLED=false` (default) | `/facturacion/xubio/`, `/facturacion/xubio/conciliar/`, `/facturacion/importar/` | Exportación anti-duplicado de lotes (`clientes_xubio.xlsx` + `facturas_xubio.xls` + instrucciones) y conciliación masiva por `Factura.csv`. | Ninguna |
| **2. API sólo lectura** | `XUBIO_ENABLED=true`, `XUBIO_EMISION_ENABLED=false` | `/facturacion/<numero>/comprobantes/xubio/`, `/facturacion/xubio/conciliar/`, `/facturacion/<numero>/comprobantes/<comprobante_id>/xubio/pdf/` | Consulta y vinculación individual de comprobantes existentes, conciliación masiva API con descarga de PDF privado y reintento idempotente de PDF. | OAuth2 + `GET` únicamente |
| **3. API emisión asistida** | `XUBIO_ENABLED=true`, `XUBIO_EMISION_ENABLED=true` | `/facturacion/xubio/emitir/`, `/facturacion/xubio/lotes/<lote_id>/reintentar-emision/`, `/facturacion/<numero>/comprobantes/xubio/emitir/` | Alta/reutilización de cliente por CUIT, creación de facturas (`tipo=1`) en lote o de forma individual, lectura posterior de totales, vinculación, descarga automática de PDF (sin `/solicitarCAE`) y envío opt-in por correo. | OAuth2 + `GET` + `POST` acotado |

### Carril 0 — Referencia manual (respaldo permanente)

Permite registrar facturas, notas de crédito y notas de débito emitidas por fuera del sistema sin requerir PDF obligatorio cuando la procedencia es Xubio (`EXTERNO_XUBIO`). Conserva la trazabilidad de envíos declarados por correo y acuses voluntarios sin acoplarse a la disponibilidad de Xubio.

### Carril 1 — Sólo Excel (`XUBIO_ENABLED=false`)

Opera completamente sin credenciales ni tráfico saliente hacia Xubio:

1. **Carga masiva previa de solicitudes (opcional, #264):** desde `/facturacion/importar/` (`facturacion/importacion_solicitudes.py`), un operador con permiso puede importar planillas `.xlsx` o `.csv` (hasta `MAX_FILAS_IMPORTACION = 200` filas y `MAX_ARCHIVO_IMPORTACION = 2 MiB`) con plantilla descargable, vista previa semáforo firmada con HMAC (`django.core.signing`) e idempotencia determinística por fila antes de pasar al Centro de Lotes.
2. **Centro de Lotes Xubio (`/facturacion/xubio/`):** `facturacion/lotes_xubio.py` y `facturacion/xubio_excel.py` seleccionan solicitudes en estado `PRESENTADA` sin factura vigente ni ítem pendiente en otro lote (control anti-duplicado respaldado por restricciones SQL en PostgreSQL) y generan un paquete ZIP determinístico con tres archivos:
   - `clientes_xubio.xlsx` (`openpyxl`, hoja `Clientes`, **18 columnas exactas `A..R`**), deduplicado por CUIT (11 dígitos en formato texto `@`).
   - `facturas_xubio.xls` (`xlwt`, formato BIFF8 / Excel 2003, hoja `Sheet0`, **18 columnas exactas `A..R`**, **2 filas por factura** —cabecera e ítem— unidas por `NUMERODECONTROL`), imprimiendo la marca de conciliación `[COOP-SOL-<id>]` en la columna `OBSERVACIONES`.
   - `INSTRUCCIONES_IMPORTACION.txt` con el resumen fiscal del lote y el orden obligatorio de carga en Xubio (`1. Clientes -> 2. Comprobantes de Venta -> 3. CAE y conciliación`).
3. **Conciliación masiva por CSV (`/facturacion/xubio/conciliar/`):** `facturacion/conciliacion_xubio.py` lee `Factura.csv` exportado desde Xubio (codificación UTF-8 / UTF-8 con BOM, separador `;`, tope `MAX_BYTES_CSV_XUBIO = 2 MB` y `MAX_FILAS_CSV_XUBIO = 1000`), empareja por marca `[COOP-SOL-<id>]` o identidad fiscal, muestra vista previa semáforo y registra los comprobantes sin PDF bajo confirmación explícita.

### Carril 2 — API sólo lectura (`XUBIO_ENABLED=true`, `XUBIO_EMISION_ENABLED=false`)

Agrega lectura HTTPS segura contra Xubio API 1.1 (`facturacion/integraciones/xubio.py` y `xubio_normalizacion.py`) sin realizar escrituras en Xubio:

- **Vinculación individual (`/facturacion/<id>/comprobantes/xubio/`):** `facturacion/vinculacion_xubio.py` ofrece pre-búsqueda acotada por ventana de fechas (hasta 30 días, `LIMITE_LISTADO_XUBIO = 50`) o búsqueda directa por `transaccion_id`, normaliza el candidato en memoria sin persistirlo, exige confirmación humana explícita y descarga el PDF privado en `documentos`.
- **Conciliación masiva vía API (`/facturacion/xubio/conciliar/`):** consulta comprobantes por lote o rango de fechas (`MAX_CONSULTA_LISTADO_API = 50`), clasifica cada candidato en vista previa semáforo y vincula con descarga de PDF en tandas acotadas de hasta **`MAX_TANDA_CONCILIACION_API = 20`** comprobantes por ejecución.
- **Reintento idempotente de PDF (`/facturacion/<id>/comprobantes/<comprobante_id>/xubio/pdf/`):** si falló únicamente la descarga del PDF (`estado_pdf = PENDIENTE_REINTENTO`), reintenta sólo `GET /imprimirPDF` + descarga del binario, sin duplicar el comprobante ni emitir nada.

### Carril 3 — API emisión asistida (`XUBIO_ENABLED=true`, `XUBIO_EMISION_ENABLED=true`)

Habilita la creación controlada de facturas en Xubio tanto por lotes desde el Centro de Lotes (`/facturacion/xubio/` y `/facturacion/xubio/emitir/`) como de forma individual desde el detalle de cada solicitud (`facturacion/integraciones/xubio_emision.py`, `facturacion/emision_xubio.py` y `facturacion/views_emision_individual.py`). Para el detalle oficial de endpoints de emisión y clientes, ver [Facturar con la API paso a paso](https://ayuda.xubio.com/es-ar/como-facturo-con-la-api/) y [Crear y consultar clientes con la API](https://ayuda.xubio.com/es-ar/como-creo-clientes-con-la-api/).

- **Emisión por lotes (`/facturacion/xubio/emitir/` y `/facturacion/xubio/lotes/<lote_id>/reintentar-emision/`):** tanda acotada de máximo **`MAX_TANDA_EMISION_API = 15`** solicitudes por ejecución o reintento.
- **Emisión individual desde el detalle (#277, `/facturacion/<numero>/comprobantes/xubio/emitir/`):** implementada en `facturacion/views_emision_individual.py` (`EmitirFacturaXubioView`). Convive con el Centro de Lotes (`/facturacion/xubio/` y `/facturacion/xubio/emitir/`) y reutiliza el mismo motor de `facturacion/lotes_xubio.py` y `facturacion/emision_xubio.py` mediante un **lote unitario** (`[solicitud.pk]`), preservando las mismas garantías anti-duplicado en PostgreSQL y la clave de idempotencia (`externalId`).
  - Ante un fallo en estado `ERROR_EMISION`, permite reintentar de forma segura reutilizando el mismo `externalId` (`reintentar_emision_lote_api`) sin duplicar el comprobante en Xubio.
  - Descarga automáticamente el PDF privado si el actor posee `documentos.incorporar`; si falla únicamente el PDF, vincula el comprobante con `estado_pdf = PENDIENTE_REINTENTO` y ofrece el reintento idempotente de PDF (`/facturacion/<numero>/comprobantes/<comprobante_id>/xubio/pdf/`) sin volver a emitir.
  - Incluye una casilla **opt-in** (desmarcada por defecto) para enviar la factura por correo con el PDF adjunto al finalizar la emisión.
- **Dos modos de endpoint configurables (`XUBIO_MODO_EMISION`):**
  - `comprobante_venta` (default): usa `POST /comprobanteVentaBean` y soporta autonumeración asistida (`calcular_siguiente_numero_comprobante`) para puntos de venta en modo `editablesugerido` / manual.
  - `facturar`: usa `POST /facturar`, reservado exclusivamente a puntos de venta automáticos (validado proactivamente antes de emitir; ver [Crear y configurar puntos de venta](https://ayuda.xubio.com/es-ar/como-creo-mis-puntos-de-venta-de-facturacion/)).
- **Lectura posterior y PDF automáticos:** tras cada `POST`, ejecuta obligatoriamente `GET /comprobanteVentaBean/{transaccion_id}` para obtener número y totales reales, descarga el PDF privado si el actor tiene `documentos.incorporar` y vincula el comprobante atómicamente. Si falla sólo el PDF, vincula con `PENDIENTE_REINTENTO` y **nunca reemite**.
- **Bloqueo duro de `/solicitarCAE`:** el cliente rechaza por construcción cualquier invocación a `/solicitarCAE` (`XubioOperacionProhibidaError`), nunca emite notas de crédito/débito (`tipo=1` fijo), nunca acredita cobros (`condicionDePago=1`) y nunca dispara correos de factura desde Xubio.

### Envío de factura por correo con PDF adjunto desde la plataforma (#278)

Complementa todos los carriles (manual, Excel/CSV, API sólo lectura y emisión asistida) permitiendo remitir el comprobante con su PDF privado adjunto directamente desde **SysCoop**:

- **Ruta y motor:** `POST /facturacion/<numero>/comprobantes/<comprobante_id>/enviar-correo/` (`EnviarComprobanteCorreoView` en `facturacion/views_envios.py`, servicio `enviar_comprobante_por_correo` en `facturacion/envios.py`). Utiliza `EmailMultiAlternatives` con las plantillas `templates/facturacion/email/factura_enviada.txt` y `templates/facturacion/email/factura_enviada.html`, adjuntando el PDF privado recuperado desde `documentos`.
- **Separación estricta respecto a Xubio:** **SysCoop** **NO invoca `/enviarTransaccionPorMail`** de Xubio; todo envío se realiza exclusivamente a través del servidor SMTP institucional configurado en la aplicación (`EMAIL_*` + `AVISOS_EMAIL_ENABLED`).
- **SMTP fuera de transacciones SQL:** la lectura del PDF y la entrega SMTP se ejecutan siempre **fuera de `transaction.atomic()`**; recién tras obtener el resultado se registra el hecho auditable inmutable (`EnvioComprobante`, canal `PLATAFORMA_EMAIL`) en una transacción SQL corta.
- **Integración opt-in en emisión individual:** la casilla de envío al emitir en `/facturacion/<numero>/comprobantes/xubio/emitir/` aparece **desmarcada por defecto**. Si el envío SMTP falla tras emitir, la factura y su PDF quedan igualmente emitidos y vinculados, registrando el intento en estado `FALLIDO` para reintentar luego desde el detalle sin reemitir.
- **Controles operativos y de integridad:**
  - **Cooldown de reenvío:** `COOLDOWN_ENVIO_FACTURA_SEGUNDOS = 60` segundos por comprobante y destinatario tras un envío `ENVIADO`.
  - **Nota opcional acotada:** hasta `MAX_NOTA_ADICIONAL = 500` caracteres en el cuerpo del correo.
  - **Protección de acuses y visibilidad:** el trigger SQL `facturacion_proteger_correo` bloquea registrar `ConfirmacionRecepcion` sobre intentos en estado `FALLIDO`, y la vista de detalle oculta los intentos `FALLIDO` al titular de la solicitud (visibles sólo para gestión).
  - **Respaldo manual permanente y aviso interno:** convive con la declaración manual de envío externo (`DeclararEnvioView`, `/facturacion/<numero>/comprobantes/<comprobante_id>/envio/`). Independientemente del envío SMTP, al registrar cualquier factura se programa el aviso interno `FACTURA_REGISTRADA` y el titular conserva acceso a descargar el PDF desde el detalle.

---

## 2. Capturas de referencia (datos 100 % sintéticos)

Las vistas mantienen los controles y jerarquía de la interfaz vigente tanto en escritorio (`1280×800`) como en móvil (`390×844`):

### Vinculación individual (`/facturacion/<numero>/comprobantes/xubio/`)

![Vinculación individual Xubio — escritorio 1280px](xubio-img/vincular-individual-1280.png)

![Vinculación individual Xubio — móvil 390px](xubio-img/vincular-individual-390.png)

### Emisión individual asistida (`/facturacion/<numero>/comprobantes/xubio/emitir/`)

![Emisión individual Xubio — escritorio 1280px](xubio-img/emitir-individual-1280.png)

![Emisión individual Xubio — móvil 390px](xubio-img/emitir-individual-390.png)

### Detalle de solicitud — envío de factura por correo y respaldo manual (`/facturacion/<numero>/`)

![Detalle con envío de factura por correo — escritorio 1280px](xubio-img/detalle-envio-correo-1280.png)

![Detalle con envío de factura por correo — móvil 390px](xubio-img/detalle-envio-correo-390.png)

### Centro de Lotes Xubio — Excel y emisión asistida (`/facturacion/xubio/`)

![Centro de Lotes Xubio — escritorio 1280px](xubio-img/centro-lotes-1280.png)

![Centro de Lotes Xubio — móvil 390px](xubio-img/centro-lotes-390.png)

### Conciliación masiva API y CSV (`/facturacion/xubio/conciliar/`)

![Conciliación masiva Xubio — escritorio 1280px](xubio-img/conciliacion-masiva-1280.png)

![Conciliación masiva Xubio — móvil 390px](xubio-img/conciliacion-masiva-390.png)

### Tarjeta de configuración de sólo lectura (`/gestion/configuracion/FACTURACION/?seccion=parametros`)

![Tarjeta de configuración Xubio — escritorio 1280px](xubio-img/configuracion-xubio-1280.png)

---

## 3. Configuración paso a paso para Sistemas UTN

### 3.1 Alta de App Cliente OAuth2 en Xubio y custodia de secretos

1. Ingresar a la cuenta institucional de Xubio con usuario administrador y crear una **App Cliente** (ver [Cómo usar la API y crear App Cliente](https://ayuda.xubio.com/es-ar/como-uso-api/); flujo OAuth2 `client_credentials` sobre `POST https://xubio.com/API/1.1/TokenEndpoint` con autenticación HTTP Basic `Client-ID:Secret-ID`, ver [Obtener un access token OAuth2](https://ayuda.xubio.com/es-ar/como-obtengo-un-access-token-de-la-api/)).
2. Verificar que la App corresponda exactamente a la empresa emisora de Asociación Cooperadora y registrar `XUBIO_CLIENT_ID` y `XUBIO_CLIENT_SECRET` exclusivamente en el gestor de secretos o archivo `.env` del servidor (con permisos restringidos al usuario de servicio), **nunca en Git, contenedores ni tickets**.
3. Asegurar salida HTTPS (puerto `443`) desde el servidor de aplicación hacia los hosts de `XUBIO_ALLOWED_HOSTS` (`xubio.com` y `main.xubio.com` por defecto).

### 3.2 Referencia completa de variables `XUBIO_*` (`cooperadora/settings.py`)

Todas las variables viven en el bloque `XUBIO_*` de `cooperadora/settings.py` y se validan al iniciar Django o al cargar la configuración (`cargar_config_xubio` / `cargar_config_emision_xubio`):

| Variable | Valor por defecto | Validación | Efecto |
| --- | --- | --- | --- |
| `XUBIO_ENABLED` | `False` | Booleano (`1/true/yes/on`) | Habilita los carriles API (Carril 2 y base para Carril 3). En `False`, sólo operan Carril 0 y Carril 1. |
| `XUBIO_API_BASE_URL` | `https://xubio.com/API/1.1` | HTTPS estricto, puerto 443, sin query/credenciales, host en `XUBIO_ALLOWED_HOSTS` | Base URL de Xubio API 1.1. |
| `XUBIO_ALLOWED_HOSTS` | `xubio.com,main.xubio.com` | Lista separada por comas de hostnames válidos (no vacía) | Allowlist SSRF para API, `/TokenEndpoint`, descarga de `urlPdf` y redirecciones. |
| `XUBIO_CLIENT_ID` | `None` | Obligatoria si `XUBIO_ENABLED=True`; sin `:` ni caracteres de control | Client-ID OAuth2 de la App Cliente. |
| `XUBIO_CLIENT_SECRET` | `None` | Obligatoria si `XUBIO_ENABLED=True`; sin caracteres de control | Secret-ID OAuth2 (enmascarado en `__repr__` y errores). |
| `XUBIO_EMPRESA_ID` | `None` | Obligatoria para vincular/emitir (<= 100 chars) | Identificador estable de empresa para la clave técnica `(empresa_xubio_id, recurso_xubio, transaccion_id)`. |
| `XUBIO_CUIT_EMISOR` | `None` | 11 dígitos sin guiones con dígito verificador (`validar_cuit`) | CUIT del emisor configurado; se valida en vinculación y emisión. Nunca hardcodear en código. |
| `XUBIO_TIMEOUT_SECONDS` | `20` | Entero entre `1` y `60` | Timeout por solicitud HTTPS hacia Xubio y descarga de `urlPdf`. |
| `XUBIO_PERMITIR_SIN_CAE` | `False` | Booleano | En producción debe ser `False` (exige CAE). `True` sólo para staging/ensayos sin ARCA. |
| `XUBIO_EXPORT_CUENTA_CONTABLE_CLIENTES` | `Deudores por Venta` | Texto no vacío (<= 120 chars en lote) | Valor por defecto de la columna `Cuenta contable*` en `clientes_xubio.xlsx`. |
| `XUBIO_EXPORT_PRODUCTO_DEFAULT` | `""` (vacío) | Texto opcional (<= 120 chars) | Producto/servicio por defecto si no hay coincidencia en `XUBIO_MAPEO_PRODUCTOS_JSON`. |
| `XUBIO_EXPORT_LETRA_DEFAULT` | `C` | Una única letra `A–Z` (`ImproperlyConfigured` si falla) | Letra precargada en el Centro de Lotes (Excel y emisión API). |
| `XUBIO_EXPORT_PUNTO_VENTA_DEFAULT` | `00001` | Entero `1..99999`, normalizado a 5 dígitos | Punto de venta precargado en el Centro de Lotes. |
| `XUBIO_EXPORT_MODO_IVA_DEFAULT` | `EXENTO_SIN_IVA` | `EXENTO_SIN_IVA`, `GRAVADO_PRECIO_FINAL` o `GRAVADO_NETO_MAS_IVA` | Modo de cálculo de IVA precargado en el Centro de Lotes. |
| `XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT` | `21` | `Decimal` finito entre `0` y `100` | Alícuota porcentual precargada cuando el modo IVA es gravado. |
| `XUBIO_MAPEO_PRODUCTOS_JSON` | `{}` | Objeto JSON `{clave_str: valor_str}` | Traduce `producto_servicio` local (código o etiqueta) al nombre/código de `ProductoVentaBean` en Xubio. |
| `XUBIO_MAPEO_CENTROS_COSTO_JSON` | `{}` | Objeto JSON `{clave_str: valor_str}` | Traduce `centro_costo` local al nombre/código de `centroDeCostoBean` en Xubio. |
| `XUBIO_MAPEO_CONDICION_IVA_JSON` | `{}` | Objeto JSON `{CondicionIVA: categoria_xubio}` | Overrides explícitos hacia las 6 categorías de Xubio (`RI`, `EX`, `CF`, `MT`, `CE`, `NA`). |
| `XUBIO_EMISION_ENABLED` | `False` | Booleano | Activa Carril 3. Sólo tiene efecto si `XUBIO_ENABLED=True`. |
| `XUBIO_MODO_EMISION` | `comprobante_venta` | `comprobante_venta` o `facturar` | Selecciona `POST /comprobanteVentaBean` o `POST /facturar`. |
| `XUBIO_PUNTO_VENTA_ID` | `None` | Entero positivo (`>= 1`) | `puntoVentaId` técnico de Xubio (obtenido con `verificar_xubio`). Obligatorio en Carril 3. |
| `XUBIO_DEPOSITO_ID` | `None` | Entero positivo opcional | Si se configura, envía `deposito: {"ID": <id>}` en el payload de emisión. |
| `XUBIO_CIRCUITO_CONTABLE_ID` | `None` | Entero positivo opcional | Si se configura, envía `circuitoContable: {"ID": <id>}` en el payload de emisión. |

#### Variables de entorno de correo institucional (`cooperadora/settings.py`)

El envío de facturas por correo con PDF adjunto (#278) y los avisos de la plataforma comparten el bloque SMTP de `cooperadora/settings.py` (sin invocar Xubio):

| Variable | Valor por defecto | Validación / tipo | Efecto |
| --- | --- | --- | --- |
| `AVISOS_EMAIL_ENABLED` | `False` | Booleano (`1/true/yes/on`) | Habilita el envío de correos desde la plataforma (avisos y facturas con PDF). En `False`, `POST .../enviar-correo/` responde HTTP `503`. |
| `EMAIL_BACKEND` | `django.core.mail.backends.smtp.EmailBackend` | Ruta punteada de backend Django | Backend de correo de Django (SMTP en producción). |
| `DEFAULT_FROM_EMAIL` | `cooperadora@example.invalid` | Dirección de correo remitente | Remitente (`From`) de los correos de facturas y avisos. |
| `EMAIL_HOST` | `localhost` | Hostname SMTP | Servidor SMTP institucional. |
| `EMAIL_PORT` | `587` | Entero (puerto TCP) | Puerto del servidor SMTP. |
| `EMAIL_HOST_USER` | `""` (vacío) | Texto (credencial SMTP) | Usuario de autenticación SMTP (custodiar fuera de Git). |
| `EMAIL_HOST_PASSWORD` | `""` (vacío) | Texto (secreto SMTP) | Contraseña o app password SMTP (custodiar fuera de Git). |
| `EMAIL_USE_TLS` | `True` | Booleano | Activa STARTTLS al conectar con el servidor SMTP. |
| `AVISOS_PUBLIC_BASE_URL` | `http://127.0.0.1:8000` (si `DEBUG=True`) o `""` (si `DEBUG=False`) | URL base pública sin barra final | URL base para enlaces internos en correos de avisos (`FACTURA_REGISTRADA`, etc.). |

> **Nota técnica:** `EMAIL_TIMEOUT = 10` (segundos) está definido de forma fija en `cooperadora/settings.py` (no se sobreescribe por variable de entorno) para acotar bloqueos ante caídas SMTP.

### 3.3 Ejemplos `.env.prod` sintéticos por carril

#### Carril 1 — Sólo Excel y conciliación CSV (sin credenciales API)

```dotenv
XUBIO_ENABLED=false
XUBIO_EMISION_ENABLED=false
XUBIO_EXPORT_LETRA_DEFAULT=C
XUBIO_EXPORT_PUNTO_VENTA_DEFAULT=00004
XUBIO_EXPORT_MODO_IVA_DEFAULT=EXENTO_SIN_IVA
XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT=0
XUBIO_EXPORT_CUENTA_CONTABLE_CLIENTES=Deudores por Venta
XUBIO_EXPORT_PRODUCTO_DEFAULT=Servicios Educativos
XUBIO_MAPEO_PRODUCTOS_JSON={"CURSOS":"Cursos y Capacitacion","ARANCELES":"Aranceles"}
XUBIO_MAPEO_CENTROS_COSTO_JSON={"EXTENSION":"Extension Universitaria"}
```

#### Carril 2 — API sólo lectura (vinculación individual, conciliación masiva y PDF privado)

```dotenv
XUBIO_ENABLED=true
XUBIO_EMISION_ENABLED=false
XUBIO_API_BASE_URL=https://xubio.com/API/1.1
XUBIO_ALLOWED_HOSTS=xubio.com,main.xubio.com
XUBIO_CLIENT_ID=app_demo_sistemas_reemplazar
XUBIO_CLIENT_SECRET=secreto_demo_reemplazar_fuera_de_git
XUBIO_EMPRESA_ID=COOP_DEMO_PROD
XUBIO_CUIT_EMISOR=30700000997
XUBIO_TIMEOUT_SECONDS=20
XUBIO_PERMITIR_SIN_CAE=false
```

#### Carril 3 — API emisión asistida (sobre Carril 2, sin `/solicitarCAE`)

```dotenv
# Mantener todas las variables de Carril 2 y agregar:
XUBIO_EMISION_ENABLED=true
XUBIO_MODO_EMISION=comprobante_venta
XUBIO_PUNTO_VENTA_ID=12345
# Opcionales sólo si la cuenta contable de Cooperadora los exige:
# XUBIO_DEPOSITO_ID=101
# XUBIO_CIRCUITO_CONTABLE_ID=1
```

#### Correo institucional para envío de facturas con PDF y avisos (independiente de Xubio)

```dotenv
AVISOS_EMAIL_ENABLED=true
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
DEFAULT_FROM_EMAIL=cooperadora.demo@ejemplo.invalid
EMAIL_HOST=smtp.ejemplo.invalid
EMAIL_PORT=587
EMAIL_HOST_USER=smtp_demo_reemplazar
EMAIL_HOST_PASSWORD=secreto_smtp_reemplazar_fuera_de_git
EMAIL_USE_TLS=true
AVISOS_PUBLIC_BASE_URL=https://cooperadora.ejemplo.invalid
```

### 3.4 Diagnóstico de sólo lectura (`verificar_xubio` y panel de configuración)

Antes de habilitar Carril 2 o Carril 3, ejecutar el comando de diagnóstico `facturacion/management/commands/verificar_xubio.py` (no escribe nada en Xubio ni imprime secretos):

```bash
# 1. Verificar OAuth2 y listar catálogos + puntos de venta (puntoVentaId, modoNumeracion, factElectronicaConXB)
python manage.py verificar_xubio

# 2. Verificar normalización de un comprobante existente y descarga de PDF privado
python manage.py verificar_xubio --comprobante-id 9001001 --probar-pdf
```

Salida esperada (valores sintéticos):

```text
OAuth2 OK: token_type=bearer expires_in=3600s
Catálogos (sólo lectura): puntos_venta=2, productos_venta=8, monedas=2, categorias_fiscales=6, centros_costo=4
Puntos de venta:
  - id=12345 nombre=PV 00004 Electronico codigo=00004 modoNumeracion=automatico factElectronicaConXB=si
  - id=12346 nombre=PV 00005 Manual codigo=00005 modoNumeracion=editablesugerido factElectronicaConXB=no
```

Además, los usuarios con acceso a gestión pueden auditar la configuración activa sin ver secretos en **`/gestion/configuracion/FACTURACION/?seccion=parametros`** (construido por `resumen_configuracion_xubio` en `facturacion/xubio_mapeos.py`, que omite `XUBIO_CLIENT_ID`, `XUBIO_CLIENT_SECRET`, tokens, valores de `XUBIO_EMPRESA_ID` y enlaces `urlPdf`).

---

## 4. Seguridad y controles implementados

- **Tratamiento de `urlPdf` como secreto efímero (`facturacion/integraciones/xubio.py`):**
  - `GET /imprimirPDF` devuelve una `urlPdf` temporal que puede descargarse sin cabecera `Authorization: Bearer`.
  - `_descargar_url_pdf` valida esquema `https`, puerto `443`, ausencia de credenciales embebidas y pertenencia exacta a `XUBIO_ALLOWED_HOSTS` (tanto en la URL inicial como en hasta `MAX_REDIRECTS_PDF = 2` redirecciones, mitigando SSRF).
  - La descarga se realiza en streaming server-side acotada a `limite_archivo().bytes` (tope 5 MB de `documentos`), verifica MIME (`application/pdf` o `application/octet-stream`) y cabecera mágica `%PDF-`.
  - `urlPdf` **nunca** se persiste en base de datos, **nunca** se registra en logs ni historial y **nunca** se envía por correo; además `_sanitizar_texto_error` redacta URLs, tokens `Bearer`/`Basic` y `client_secret` de cualquier mensaje de error.
- **Distinción de HTTP `401` (`_clasificar_error_401`):**
  - La API de Xubio puede responder HTTP `401` tanto por token expirado como por errores de negocio (`FunctionalException` / `codeResponse=400`).
  - El cliente renueva el token y reintenta **una única vez** sólo cuando detecta marcadores OAuth2 (`invalid_token`, `expired_token`, etc.). Ante `FunctionalException`, corta de inmediato con `XubioFuncionalError` sin reintentar a ciegas.
- **Cero llamadas HTTP dentro de transacciones SQL:**
  - En vinculación individual (`vinculacion_xubio.py`), conciliación masiva (`conciliacion_xubio.py`) y emisión asistida (`emision_xubio.py`), toda comunicación HTTPS con Xubio (catálogos, alta de clientes, emisión, `GET` de totales y descarga de PDF) ocurre **fuera** de `transaction.atomic()` y `operacion_documental()`. Las transacciones SQL son cortas y bloquean `TramiteBase` y `SolicitudFacturacion` en orden determinístico.
- **Defensa contra Formula Injection (`facturacion/xubio_excel.py`):**
  - Todo texto libre exportado a `clientes_xubio.xlsx` y `facturas_xubio.xls` pasa por `sanitizar_celda_texto`, que elimina caracteres de control y antepone `'` a valores que comiencen con `=`, `+`, `-`, `@`, `\t` o `\r`.
- **Bloqueo duro de `/solicitarCAE` y allowlist de escritura (`facturacion/integraciones/xubio_emision.py`):**
  - `_validar_recurso_escritura` bloquea `solicitarcae` (case-insensitive y tras `urllib.parse.unquote`) lanzando `XubioOperacionProhibidaError` y restringe `POST` únicamente a `/clienteBean`, `/comprobanteVentaBean` y `/facturar`.
- **Permisos en servidor e independencia de `facturacion.presentar`:**
  - Consultar/vincular comprobantes y gestionar lotes exige `facturacion.registrar_factura_externa`.
  - Incorporar el PDF descargado en `documentos` exige adicionalmente `documentos.incorporar`.
  - Marcar conformidad documental conjunta exige las capacidades de revisión documental de `SPEC-005`.
  - Un solicitante con `facturacion.presentar`, un perfil con sólo `facturacion.cerrar` / `facturacion.anular`, o el perfil **Contabilidad** (sólo lectura global + descargas documentales, incluido el ZIP documental por categorías desde la bandeja de Facturación) recibe `403`/`404` en servidor sobre las rutas de lotes, vinculación o emisión Xubio sin disparar llamadas salientes.

---

## 5. Matriz de brechas: Cuenta trial vs Cuenta real de Cooperadora

Durante el desarrollo se realizaron pruebas en vivo contra una cuenta **trial** de Xubio para validar formatos Excel, OAuth2, catálogos, emisión y descarga de PDF. La tabla siguiente separa con claridad qué se comprobó empíricamente y qué debe validar Sistemas UTN junto con Cooperadora en la cuenta real:

| Eje | Observado empíricamente en cuenta trial | Cuenta real de Cooperadora (pendiente de validación institucional) | Variable / módulo exacto a ajustar |
| --- | --- | --- | --- |
| **1. Condición fiscal, Letra e IVA** | Emisor *Responsable Inscripto*; Factura `B` con IVA 21 % incluido (`GRAVADO_PRECIO_FINAL`). Se comprobó que en Factura `B` Xubio toma `PRECIO`/`IMPORTE` como precio final y desglosa el IVA internamente (sólo Factura `A` discrimina neto + columna `IVA`, evitando doble división). | Referencia pública institucional de UTN FRRe: Asociación Cooperadora figura como **IVA Sujeto Exento** → corresponde **Factura `C`** (cód. 011), `EXENTO_SIN_IVA` e IVA `$ 0,00` (ya defaults del código). Confirmar con contabilidad antes de activar; **nunca** hardcodear el CUIT institucional en el repositorio. | `XUBIO_CUIT_EMISOR`, `XUBIO_EXPORT_LETRA_DEFAULT=C`, `XUBIO_EXPORT_MODO_IVA_DEFAULT=EXENTO_SIN_IVA`, `XUBIO_EXPORT_ALICUOTA_IVA_DEFAULT=0`; lógica en `calcular_importes_excel_xubio` (`facturacion/xubio_mapeos.py`). |
| **2. CAE y ARCA** | Trial sin delegación ni certificado ARCA (`factElectronicaConXB=no`); validado con `XUBIO_PERMITIR_SIN_CAE=true` sólo para staging. | Operación real con facturación electrónica y **CAE de 14 dígitos** ante ARCA (`XUBIO_PERMITIR_SIN_CAE=false`). Ver sección 5.1 con las dos vías para Sistemas UTN. | `XUBIO_PERMITIR_SIN_CAE=false`; bloqueo duro en `facturacion/integraciones/xubio_emision.py` y `facturacion/emision_xubio.py`. |
| **3. Punto de venta y modo de numeración** | `POST /facturar` rechazó puntos de venta editables/manuales (sólo acepta PV automático; protegido proactivamente por `punto_venta_requiere_numeracion_manual`). `POST /comprobanteVentaBean` operó correctamente en `editablesugerido`/manual con autonumeración asistida (`calcular_siguiente_numero_comprobante`) sin cargar correlativo inicial. | Inspeccionar los puntos de venta reales con `python manage.py verificar_xubio`: si el PV institucional tiene `modoNumeracion=automatico`, puede elegirse `facturar` o `comprobante_venta`; si es `editablesugerido`/manual, usar `comprobante_venta`. | `XUBIO_PUNTO_VENTA_ID`, `XUBIO_MODO_EMISION`, `XUBIO_EXPORT_PUNTO_VENTA_DEFAULT`; lógica en `resolver_catalogos_emision` (`xubio_emision.py`). |
| **4. Forma de pago (`condicionDePago`), depósito y circuito contable** | `construir_payload_comprobante_xubio` envía `condicionDePago=1` (Cuenta Corriente, sin registrar cobranza) y omite `deposito` y `circuitoContable` (`None`), verificado OK en vivo. | En un ejemplar público histórico de Cooperadora aparece condición de venta **Contado**. Confirmar con la contadora si en Xubio la factura se registra en Cuenta Corriente (`1`, conciliando cobros aparte) o Contado, y si la empresa exige depósito o circuito contable explícito. | `XUBIO_DEPOSITO_ID`, `XUBIO_CIRCUITO_CONTABLE_ID`; campo `condicionDePago` en `construir_payload_comprobante_xubio` (`facturacion/integraciones/xubio_emision.py`). |
| **5. Clientes: CUIT vs DNI y homónimos** | En Xubio `Nombre*` es único globalmente (rechaza duplicados por nombre aunque el CUIT sea distinto). Mitigado con desambiguación `"Nombre (XX-XXXXXXXX-X)"` en Excel y reintento automático en API. | Hoy el dominio exige CUIT/CUIL de 11 dígitos (`validar_cuit`), sin admitir DNI solo para alumnos *Consumidor Final*. Evaluar con Cooperadora si requieren facturar con DNI (extensión futura en `SolicitudFacturacion`, `validation.py`, `xubio_excel.py` y `xubio_emision.py`). | `desambiguar_nombre_homonimo` (`xubio_mapeos.py`), `crear_cliente_con_desambiguacion` (`xubio_emision.py`), `validar_cuit` (`facturacion/validation.py`). |
| **6. Catálogos, subdominios `urlPdf`, lotes heterogéneos y cuotas SMTP** | Catálogos mapeados por JSON; `urlPdf` descargada desde `main.xubio.com`; guardrails de lotes heterogéneos activos en `lotes_xubio.py`; SysCoop no envía correos de factura desde Xubio. | Cargar nombres exactos de productos y centros de costo reales en JSON; si Xubio redirige `urlPdf` a otro subdominio, sumarlo a `XUBIO_ALLOWED_HOSTS`. En emisor Exento casi todos los lotes serán Factura `C` homogéneos (separar lote aparte sólo si hubiera Factura `E` exterior). Mantener cuotas SMTP de avisos (`AVISOS_EMAIL_ENABLED`) independientes del envío de facturas en Xubio. | `XUBIO_MAPEO_PRODUCTOS_JSON`, `XUBIO_MAPEO_CENTROS_COSTO_JSON`, `XUBIO_MAPEO_CONDICION_IVA_JSON`, `XUBIO_EXPORT_PRODUCTO_DEFAULT`, `XUBIO_ALLOWED_HOSTS`, `AVISOS_EMAIL_ENABLED`. |
| **7. Gastos / Compras en Xubio** | No se implementó exportación tabular de gastos hacia Xubio. En Gastos, la entrega contable se cubre hoy con la **Rendición contable documental en ZIP** (#267 y filtros ampliados por período, centro, solicitante, proveedor, modalidad y estado documental en #319: comprobante bancario, constancia ATP, factura del proveedor, `indice.csv` y `resumen_rendicion.xlsx`, excluyendo `cbu_alias` y `correo_comprobante`) y la descarga ZIP directa desde ambas bandejas (#319 y #320), accesibles también desde el perfil **Contabilidad** (#321). | **Pregunta abierta para Cooperadora:** confirmar si registran compras/proveedores en Xubio o si la rendición documental ZIP y las descargas por bandeja cubren el circuito contable actual sin integración adicional. | `docs/specs/013-franco-datos-operativos-transferencia.md` (no modificar integración de Facturación para Gastos). |

### 5.1 Sección destacada: CAE y ARCA — dos vías para Sistemas UTN

Por diseño de seguridad fiscal, **SysCoop** **no invoca `/solicitarCAE`** ni administra certificados digitales de ARCA. Frente a la cuenta real de Cooperadora con facturación electrónica, Sistemas UTN cuenta con dos vías:

#### Vía A — Operación inmediata sin tocar código (recomendada para salida a producción)

1. Configurar `XUBIO_PERMITIR_SIN_CAE=false`.
2. Emitir o importar los borradores/comprobantes en Xubio (Carril 1 Excel o Carril 3 emisión asistida sin CAE) y **solicitar el CAE de 14 dígitos directamente desde la interfaz de Xubio** (donde reside la delegación y el certificado ARCA).
3. En **SysCoop**, vincular individualmente (`/facturacion/<id>/comprobantes/xubio/`) o conciliar masivamente (`/facturacion/xubio/conciliar/`) en modo API: el sistema valida que el `CAE` esté informado, descarga el PDF autorizado y lo resguarda en `documentos`.

#### Vía B — Evolución futura si Sistemas homologa ARCA por API

Si en una etapa posterior Sistemas UTN decide autorizar CAE vía API desde la aplicación, los puntos exactos a extender son:
- `facturacion/integraciones/xubio_emision.py` (`_validar_recurso_escritura` y `_RECURSOS_ESCRITURA_PERMITIDOS`, actualmente con bloqueo duro sobre `/solicitarCAE`).
- `facturacion/emision_xubio.py` (orquestación por ítem tras `emitir_comprobante` y antes de descargar el PDF).

**Requisitos previos obligatorios antes de abrir Vía B:**
1. Certificado ARCA homologado (ver [Configurar facturas electrónicas y delegación WebService ante ARCA](https://ayuda.xubio.com/es-ar/como-configuro-facturas-electronicas/)) y punto de venta verificado con `factElectronicaConXB=si` mediante `python manage.py verificar_xubio`.
2. **Idempotencia estricta de extremo a extremo:** persistir el `transaccion_id` antes de solicitar CAE y reconsultar `GET /comprobanteVentaBean/{id}` ante timeouts para jamás re-emitir ni duplicar una factura fiscal ante ARCA.
3. **Manejo explícito de rechazos ARCA** (CUIT receptor inválido, fecha fuera de ventana de 5/10 días, inconsistencia de alícuotas) sin marcar la solicitud como conciliada ni dejar estados ambiguos.
4. **Aprobación institucional y contable** sobre responsabilidad fiscal, auditoría de actor que solicita CAE y circuito de notas de crédito ante errores de emisión.

### 5.2 Evoluciones futuras condicionadas a validación contable con Cooperadora

Las siguientes capacidades quedan explícitamente fuera del alcance actual hasta contar con confirmación contable e institucional de Asociación Cooperadora:

1. **Desglose multi-renglón / ítems múltiples por solicitud:** hoy cada solicitud genera un único renglón de comprobante (`1` ítem por solicitud en Excel y en el payload API). Soportar múltiples renglones/productos por solicitud requerirá extender el modelo de solicitud, la validación de totales y la generación de ítems en `xubio_excel.py` y `xubio_emision.py`.
2. **Registro de cobranzas y aplicaciones en Xubio (`aplicacionBean`):** actualmente la emisión asistida envía `condicionDePago=1` (Cuenta Corriente) y **no** acredita cobros ni aplica recibos en Xubio (ver [Consultar y aplicar comprobantes/cobranzas con la API](https://ayuda.xubio.com/es-ar/como-aplico-comprobantes-con-la-api/)). Si contabilidad decide sincronizar cobros registrados en **SysCoop**, deberá definirse el mapeo de cuentas de tesorería y la idempotencia de imputaciones.
3. **Eventual homologación de `/solicitarCAE`:** sujeta a la validación y requisitos detallados en **§5.1 Vía B** (certificado ARCA en Xubio, idempotencia por `transaccion_id`, tratamiento de rechazos y circuito de notas de crédito).

---

## 6. Checklist de paso a producción y diagnóstico rápido

### Checklist de habilitación por entorno

- [ ] Confirmar con Cooperadora condición fiscal real (Factura `C` / Exento vs RI), `condicionDePago`, depósito/circuito contable y política de DNI/CUIT.
- [ ] Cargar secretos OAuth2 (`XUBIO_CLIENT_ID`, `XUBIO_CLIENT_SECRET`) fuera de Git y verificar `XUBIO_CUIT_EMISOR` y `XUBIO_EMPRESA_ID`.
- [ ] Confirmar `XUBIO_PERMITIR_SIN_CAE=false` en producción.
- [ ] Ejecutar `python manage.py verificar_xubio` y anotar `puntoVentaId`, `modoNumeracion` y `factElectronicaConXB`.
- [ ] Probar lectura y descarga de PDF de un comprobante real autorizado: `python manage.py verificar_xubio --comprobante-id <ID> --probar-pdf`.
- [ ] Completar `XUBIO_MAPEO_PRODUCTOS_JSON`, `XUBIO_MAPEO_CENTROS_COSTO_JSON` y `XUBIO_EXPORT_PRODUCTO_DEFAULT` contra los catálogos reales listados.
- [ ] Verificar `/gestion/configuracion/FACTURACION/?seccion=parametros` (resumen correcto, sin secretos expuestos).
- [ ] Si se activa Carril 3 (`XUBIO_EMISION_ENABLED=true`), configurar `XUBIO_PUNTO_VENTA_ID` y `XUBIO_MODO_EMISION` coherentes con `modoNumeracion` y probar primero con 1 solicitud sintética o en entorno de homologación.
- [ ] Si se habilita el envío de facturas por correo desde la plataforma (`AVISOS_EMAIL_ENABLED=true`), configurar credenciales SMTP (`EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `DEFAULT_FROM_EMAIL`, `EMAIL_USE_TLS`, `AVISOS_PUBLIC_BASE_URL`) fuera de Git y validar un envío de prueba con PDF adjunto.

### Diagnóstico rápido de errores comunes

| Síntoma / código | Causa más frecuente | Acción correctiva |
| --- | --- | --- |
| `XUBIO_AUTENTICACION` (HTTP 401/403) | `XUBIO_CLIENT_ID` o `XUBIO_CLIENT_SECRET` inválidos, App revocada o sin permisos. | Revisar credenciales en `.env` del servidor y probar `python manage.py verificar_xubio`. |
| `XUBIO_ERROR_FUNCIONAL` (HTTP 401 con `FunctionalException` o HTTP 400) | Error de negocio de Xubio (dato faltante, categoría fiscal o producto inexistente, numeración duplicada). No es token vencido. | Leer el detalle sanitizado del error en pantalla/lote y ajustar el parámetro o catálogo en Xubio. |
| `El punto de venta configurado tiene numeración editable/manual y el modo 'facturar'...` | Se configuró `XUBIO_MODO_EMISION=facturar` apuntando a un PV con `modoNumeracion=editablesugerido`/manual. | Cambiar a `XUBIO_MODO_EMISION=comprobante_venta` o apuntar `XUBIO_PUNTO_VENTA_ID` a un PV con `modoNumeracion=automatico`. |
| `CAE_OBLIGATORIO` al vincular o conciliar | El comprobante en Xubio aún no tiene CAE y `XUBIO_PERMITIR_SIN_CAE=false`. | Solicitar el CAE en Xubio y volver a consultar/conciliar. No activar `XUBIO_PERMITIR_SIN_CAE=true` en producción. |
| `XUBIO_PDF_ERROR` («bloqueado por política de seguridad») | `urlPdf` o su redirección apunta a un subdominio no listado en `XUBIO_ALLOWED_HOSTS`, o el servidor no devolvió un `%PDF-` válido. | Verificar el host oficial de descarga de Xubio y agregarlo a `XUBIO_ALLOWED_HOSTS` (sin comodines); luego usar «Reintentar descarga de PDF» (Operación C). |
| Error de cliente homónimo / nombre duplicado | Ya existe un cliente en Xubio con el mismo `Nombre*` y otro CUIT. | El exportador Excel y la emisión API desambiguan automáticamente como `Nombre (XX-XXXXXXXX-X)`; si persiste en carga manual previa, unificar el cliente en Xubio. |
| `XUBIO_POST_LECTURA_ERROR` | El `POST` creó el comprobante en Xubio (informa `transaccion_id`), pero falló el `GET` posterior de totales. | **No volver a emitir** sin revisar: verificar ese `transaccion_id` en Xubio y vincularlo desde Carril 2 (individual o conciliación API). |
| `Falta el producto/servicio de Xubio` o no existe en catálogo | `producto_servicio` local no está mapeado ni hay `XUBIO_EXPORT_PRODUCTO_DEFAULT` válido en `ProductoVentaBean`. | Configurar `XUBIO_MAPEO_PRODUCTOS_JSON` o `XUBIO_EXPORT_PRODUCTO_DEFAULT` con el nombre/código exacto en Xubio. |
| HTTP `503` al enviar factura por correo (`EnvioCorreoDeshabilitadoError`) | `AVISOS_EMAIL_ENABLED=false` en el entorno. | Habilitar `AVISOS_EMAIL_ENABLED=true` junto con las credenciales SMTP institucionales, o usar el respaldo manual (`DeclararEnvioView`). |
| «Ya se envió este comprobante a ese correo hace menos de un minuto» | Actuó el cooldown anti-duplicado (`COOLDOWN_ENVIO_FACTURA_SEGUNDOS = 60`). | Esperar `60 s` antes de reenviar al mismo destinatario; el envío previo ya quedó registrado en el historial. |
| Error SMTP al enviar factura (estado `FALLIDO`, con o sin emisión previa) | Caída temporal del servidor SMTP, credenciales inválidas o timeout (`EMAIL_TIMEOUT = 10 s`). | **No volver a emitir** en Xubio: la factura y su PDF ya quedaron guardados. Corregir SMTP y reintentar sólo el envío desde el detalle (`/facturacion/<numero>/comprobantes/<comprobante_id>/enviar-correo/`). |

---

## 7. Referencias y enlaces oficiales de Xubio

Enlaces oficiales de documentación técnica y centro de ayuda de Xubio verificados para consulta de Sistemas UTN:

| Recurso oficial | Enlace | Qué consulta Sistemas |
| --- | --- | --- |
| Documentación técnica API 1.1 | https://xubio.com/API/documentation/index.html | Referencia interactiva de endpoints, esquemas JSON, códigos HTTP y contratos de Xubio API 1.1. |
| Cómo usar la API y crear App Cliente (`Client-ID` / `Secret-ID`) | https://ayuda.xubio.com/es-ar/como-uso-api/ | Alta de App Cliente en la cuenta institucional y generación de credenciales OAuth2 (`XUBIO_CLIENT_ID` / `XUBIO_CLIENT_SECRET`). |
| Obtener un access token OAuth2 (`POST /API/1.1/TokenEndpoint`) | https://ayuda.xubio.com/es-ar/como-obtengo-un-access-token-de-la-api/ | Flujo `client_credentials` con HTTP Basic, vencimiento de tokens y pruebas de autenticación. |
| Facturar con la API paso a paso (`POST /facturar`, `/comprobanteVentaBean`, `/solicitarCAE`, `/imprimirPDF`) | https://ayuda.xubio.com/es-ar/como-facturo-con-la-api/ | Estructura de comprobantes de venta, diferencias entre `/facturar` y `/comprobanteVentaBean`, descarga de PDF y flujo de CAE. |
| Crear y consultar clientes con la API (`clienteBean`) | https://ayuda.xubio.com/es-ar/como-creo-clientes-con-la-api/ | Alta y búsqueda de clientes por CUIT, categorías fiscales (`RI`, `EX`, `CF`, `MT`, `CE`, `NA`) y restricción de nombre único. |
| Consultar y aplicar comprobantes/cobranzas con la API (`aplicacionBean`) | https://ayuda.xubio.com/es-ar/como-aplico-comprobantes-con-la-api/ | Referencia para la evolución futura de cobranzas/imputaciones en Xubio (ver §5.2). |
| Configurar facturas electrónicas y delegación WebService ante ARCA | https://ayuda.xubio.com/es-ar/como-configuro-facturas-electronicas/ | Delegación de WebServices y certificado digital ante ARCA para emitir con CAE desde Xubio (ver §5.1). |
| Crear y configurar puntos de venta de facturación en Xubio | https://ayuda.xubio.com/es-ar/como-creo-mis-puntos-de-venta-de-facturacion/ | Alta de puntos de venta, modos de numeración (`automatico` vs `editablesugerido`/manual) y vínculo con `XUBIO_PUNTO_VENTA_ID` y `XUBIO_MODO_EMISION`. |
