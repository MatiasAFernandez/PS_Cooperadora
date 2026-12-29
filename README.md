# SysCoop

**Sistema de Gestión de la Asociación Cooperadora — UTN Facultad Regional Resistencia (UTN FRRe)**

Plataforma web de gestión administrativa y financiera para la **Asociación Cooperadora de la UTN Facultad Regional Resistencia (UTN FRRe)**. Centraliza los circuitos de **Gastos y pagos** y **Facturación y cobros** con respaldos documentales privados, trazabilidad completa, reportes directivos e integración progresiva con Xubio.

> *Origen del repositorio:* iniciado en el marco de la Práctica Profesional Supervisada de Ingeniería en Sistemas de Información (UTN FRRe); el repositorio de código se mantiene en `MatiasAFernandez/PS_Cooperadora` por continuidad técnica.

[Resumen ejecutivo](#resumen-ejecutivo) · [Capacidades](#capacidades-del-sistema) ·
[Arquitectura](#arquitectura-e-ingeniería) · [Arranque local](#arranque-rápido-local-con-demo-poblada) ·
[Documentación](#documentación) · [Traspaso a Sistemas](#traspaso-a-sistemas-utn)

![Panel principal de Cooperadora](docs/guides/manuales-img/hero-inicio-cooperadora.png)

## Resumen ejecutivo

- **El problema:** la tramitación cotidiana de solicitudes de compra, reintegros, pedidos de facturación y rendiciones suele fragmentarse entre formularios aislados, correos y planillas, dificultando reconstruir decisiones, pagos, retenciones, cobros verificados y documentación adeudada.
- **La solución:** **SysCoop** reúne ambos circuitos en una única aplicación web modular con autorización verificada en servidor, historial inmutable por trámite, almacenamiento privado de respaldos, seguimiento para participantes externos de eventos/congresos y analítica directiva con ajuste por inflación (IPC).
- **Límite operativo claro:** las transferencias bancarias y la emisión fiscal definitiva (CAE) continúan ejecutándose por los canales externos de Cooperadora y Xubio; la plataforma registra hechos, respaldos y referencias y bloquea por construcción cualquier invocación a `/solicitarCAE`. La validación institucional definitiva, el acceso institucional (Sysadmin) y las hipótesis iniciales `H1–H4` ([SPEC-001](docs/specs/001-demostracion-gastos.md)) se coordinan con Cooperadora y Sistemas UTN FRRe.

## Capacidades del sistema

| Área | Capacidades implementadas |
| --- | --- |
| **Gastos y reintegros** | Doble flujo (*Compra directa* con catálogo de proveedores frecuentes y *Reintegro* con datos bancarios personales guardados y precargados); evaluación con reversión trazable, observación y subsanación; registro de pago externo con comprobante bancario y retención ATP (constancia separada); alertas y bloqueo preventivo por mora documental con plazos de rendición configurables preservados por pago; recordatorio manual y cierre administrativo. |
| **Facturación y cobros** | Experiencia rediseñada con importes localizados en formato `es-AR`, observación y corrección trazable; creación automática de cobro pendiente al declarar pago en el alta; registro, corrección y verificación de cobros parciales o totales; cierre permitido con saldo pendiente y registro de cobros posteriores sin reabrir; e importación masiva de solicitudes desde Excel/CSV con vista previa semáforo firmada. |
| **Integración Xubio (API 1.1)** | Integración opt-in, progresiva y reversible en **4 carriles**: referencia manual con PDF opcional (carril `0`), exportación Excel/CSV anti-duplicado y conciliación por `Factura.csv` (carril `1`), consulta/vinculación y descarga automática de PDF privado por API 1.1 en solo lectura (carril `2`) y emisión asistida por lote o individual con idempotencia por `externalId` y bloqueo duro de `/solicitarCAE` (carril `3`). Incluye envío de facturas por correo con PDF adjunto desde la plataforma y acuse voluntario del titular. |
| **Eventos y congresos públicos** | Administración de eventos/congresos con importes fijos o por categorías y filtros propios en bandeja y lotes Xubio; formulario público temporal **sin cuenta** para participantes externos con controles anti-abuso; y enlace privado de seguimiento, corrección y consulta mediante token con hash **SHA-256**. |
| **Reportes y analítica directiva** | Períodos unificados y filtros avanzados por fecha de operación en ambos circuitos; comparativa por modalidad (*Compra directa* vs. *Reintegro*) en Ejecución del ejercicio; importación de históricos (CSV/XLSX) y serie **IPC INDEC** con valuación en pesos constantes por defecto (con respaldo automático a nominales); estadísticas combinadas agrupadas por correo normalizado; e impresión A4 optimizada. |
| **Documentos protegidos y ZIP** | Almacenamiento privado fuera de `STATIC_ROOT` con versionado inmutable, validación por firma, MIME y extensión (máx. 5 MB), revisión documental independiente por versión, visor compartido y **descarga de paquetes ZIP documentales** desde las bandejas de Gastos (rendiciones y filtros ampliados) y Facturación (por solicitud y categorías). |
| **Identidad, 17 perfiles y avisos** | Cuentas locales verificadas, invitaciones, aprobación administrativa, bloqueos por circuito y administración de **17 perfiles granulares**, incluyendo el perfil **Contabilidad** de solo lectura global sobre Gastos, Facturación, reportes, históricos y descargas documentales/ZIP sin facultades de modificación. Bandeja y panel emergente de avisos internos con preferencias por evento y canal SMTP opt-in. |

## Arquitectura e ingeniería

- **Django 5.2 LTS modular sobre Python 3.11:** dependencias fijadas en [`requirements/base.txt`](requirements/base.txt) y reglas de negocio desacopladas de la capa HTTP y de plantillas.
- **PostgreSQL 17 con garantías fuertes en base de datos:** integridad referencial entre trámites y documentos, **triggers de inmutabilidad** para cabeceras, eventos e historiales *append-only*, bloqueos pesimistas transaccionales y **concurrencia optimista** por versión en operaciones críticas.
- **Almacenamiento privado dual (filesystem / S3):** soporte nativo para directorio local (`DOCUMENT_STORAGE_ROOT`) o almacenamiento privado compatible con **S3** (`DOCUMENT_STORAGE_BACKEND=s3`), sirviendo cada archivo únicamente tras comprobar autorización en servidor.
- **Mejora progresiva sin JavaScript y accesibilidad:** plantillas Django, HTML semántico, CSS nativo con tokens institucionales UTN FRRe 2026 (`static/css/tokens.css`), tema Claro/Oscuro/Sistema, recorridos críticos operativos sin JS y ergonomía verificada en escritorio (`1280 px`) y móvil (`390 px`, objetivos táctiles de `44 px`, contraste WCAG AA).
- **Calidad y CI/CD automatizados ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)):** `Ruff` (incluyendo reglas SAST `S`), `manage.py check --deploy --fail-level WARNING`, `pytest` sobre PostgreSQL 17, auditoría SCA con `pip-audit`, validación de [`compose.prod.yaml`](compose.prod.yaml), imagen Docker no-root verificada y escaneada con **Trivy**, publicación en GHCR en `main` y tags `v*`, y actualizaciones semanales vía [Dependabot](.github/dependabot.yml).

| Módulo | Responsabilidad |
| --- | --- |
| `gastos/` · `facturacion/` | Dominio, servicios, formularios, eventos públicos, lotes/API Xubio y descargas ZIP de cada circuito. |
| `identidad/` · `documentos/` | Cuentas locales, 17 perfiles y capacidades, datos bancarios personales, archivos privados y revisión por versión. |
| `avisos/` · `gestion/` · `comunes/` | Notificaciones web/correo, catálogos, formularios configurables, reportes/IPC, poblamiento sintético y cabecera común. |
| `cooperadora/` · `templates/` · `static/` | Configuración Django, enrutamiento, plantillas HTML, tokens CSS y JavaScript nativo progresivo. |

## Arranque rápido local con demo poblada

Ejecutá los comandos desde la raíz del repositorio. Requiere **Python 3.11** y **Docker con Compose v2** (si ya tenés PostgreSQL 17 local, podés omitir `docker compose` y ajustar los datos de conexión en `.env`).

### 1. Preparar el entorno virtual y la configuración

**Windows (PowerShell)**

```powershell
if (-not (Test-Path -LiteralPath .venv)) { py -3.11 -m venv .venv }
.\.venv\Scripts\Activate.ps1
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
python -m pip install -r requirements/dev.txt
```

**Linux / macOS (shell)**

```sh
test -d .venv || python3.11 -m venv .venv
. .venv/bin/activate
test -f .env || cp .env.example .env
python -m pip install -r requirements/dev.txt
```

Habilitá la identidad local y el proveedor documental en tu `.env` (guardá siempre las credenciales locales fuera de Git):

```dotenv
LOCAL_IDENTITY_ENABLED=true
LOCAL_PUBLIC_BASE_URL=http://127.0.0.1:8000
GASTOS_PAYMENT_DOCUMENT_PROVIDER=documentos.c01.ProveedorDocumentalGastos
```

> Si además querés probar correos de registro, verificación o recuperación localmente, descomentá el bloque SMTP de Mailpit en `.env` (ver [`.env.example`](.env.example) y la [guía de acceso local](docs/guides/acceso-local.md#2-configuración-de-entorno)).

### 2. Iniciar PostgreSQL, aplicar migraciones y poblar la demo en un paso

Levantá la base de datos (`db`, o sumá `--profile correo` para levantar Mailpit en `http://127.0.0.1:8026`), aplicá las migraciones y ejecutá `poblar_demo_sintetica` pasando una contraseña local de prueba **únicamente por variable de entorno** (`DEMO_LOCAL_PASSWORD`, nunca una clave real ni versionada):

**Windows (PowerShell)**

```powershell
docker compose up -d --wait db
python manage.py migrate
$env:DEMO_LOCAL_PASSWORD = "<tu-clave-local-de-prueba>"
python manage.py poblar_demo_sintetica --confirmar --crear-cuentas-locales
```

**Linux / macOS (shell)**

```sh
docker compose up -d --wait db
python manage.py migrate
DEMO_LOCAL_PASSWORD="<tu-clave-local-de-prueba>" python manage.py poblar_demo_sintetica --confirmar --crear-cuentas-locales
```

El comando preserva cuentas, contraseñas y configuración preexistentes, crea las cuentas sintéticas que falten (`admin.demo@example.test`, `operario.demo@example.test`, `solicitante.demo@example.test` y `contabilidad.demo@example.test`) y carga casos sintéticos completos de Gastos, Facturación, Eventos públicos, Históricos, IPC, documentos PDF y Avisos.

> Para iniciar una base vacía sin datos demo, omití `poblar_demo_sintetica`, ejecutá `python manage.py precargar_centros_costo` y creá un administrador inicial con `preparar_cuenta_local` según la [guía de acceso local](docs/guides/acceso-local.md).

### 3. Iniciar la aplicación

```sh
python manage.py runserver 127.0.0.1:8000
```

Abrí [http://127.0.0.1:8000/](http://127.0.0.1:8000/), ingresá con cualquiera de las cuentas sintéticas y la contraseña definida en `DEMO_LOCAL_PASSWORD`, y recorré los circuitos según cada perfil. Al terminar, detené Django con `Ctrl+C` y pausá Compose conservando el volumen de datos con `docker compose --profile correo stop`.

## Verificación técnica

Con el entorno virtual activo y PostgreSQL de prueba disponible (instancia aislada de datos reales), ejecutá los mismos controles locales que corre [CI](.github/workflows/ci.yml):

```sh
ruff check .
python manage.py check
python manage.py makemigrations --check --dry-run
pytest
```

## Documentación

El índice completo organizado por audiencia se encuentra en **[`docs/README.md`](docs/README.md)**.

| Documento | Propósito |
| --- | --- |
| [Índice maestro de documentación](docs/README.md) | Mapa completo de guías de usuario, operación, arquitectura, contratos y especificaciones. |
| [Manual del solicitante](docs/guides/manual-solicitante.md) | Presentación y seguimiento de Gastos y Facturación, datos bancarios y avisos. |
| [Manual del operario](docs/guides/manual-operario.md) | Evaluación, revisión documental, pagos/ATP, Xubio, eventos, cobros, ZIP y reportes. |
| [Manual de contabilidad](docs/guides/manual-contabilidad.md) | Consulta de solo lectura global, reportes, históricos y descargas documentales/ZIP. |
| [Manual del administrador](docs/guides/manual-administrador.md) | Cuentas, 17 perfiles, bloqueos, catálogos, plazos, formularios e importación histórica. |
| [Integración con Xubio para Sistemas UTN](docs/guides/integracion-xubio-sistemas.md) | Manual técnico y operativo de los 4 carriles Xubio API 1.1 y envío de facturas por correo. |
| [Despliegue en producción (Sistemas UTN)](docs/guides/despliegue-produccion-utn.md) | Instalación con `compose.prod.yaml`, resguardo DB/S3, actualización y rollback. |
| [Guía visual y de interfaz](docs/visual-guide/README.md) | Sistema de diseño UTN FRRe 2026, accesibilidad y mejora progresiva sin JS. |

## Traspaso a Sistemas UTN

La operación institucional se documenta en la [guía de despliegue para Sistemas UTN FRRe](docs/guides/despliegue-produccion-utn.md) junto con [`compose.prod.yaml`](compose.prod.yaml) y [`.env.prod.example`](.env.prod.example).

| Tema | Estado y referencia |
| --- | --- |
| **Despliegue y CI/CD** | Imagen Docker no-root validada y publicada en GHCR en `main` y tags `v*`, con despliegue automático a staging cuando los secretos están configurados. [CI](.github/workflows/ci.yml) · [Seguimiento (#164)](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/164) |
| **Integración Xubio** | Opt-in en 4 carriles reversibles por variables `XUBIO_*`; bloqueo duro de `/solicitarCAE`. [Manual Xubio](docs/guides/integracion-xubio-sistemas.md) · [Preparación histórica](docs/guides/preparacion-xubio.md) |
| **Acceso institucional** | El acceso web actual usa identidad local verificada. La integración futura con el padrón institucional (Sysadmin) cuenta con contrato y simulación sintética pendientes de acuerdo con Sistemas. [Contrato](docs/contracts/identidad-sysadmin.md) · [Simulación](docs/guides/simulacion-sysadmin.md) · [#79](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/79) |
| **Correo y avisos** | SMTP opcional para cuentas, envíos de facturas y avisos; `LOCAL_PUBLIC_BASE_URL` y `AVISOS_PUBLIC_BASE_URL` definen los enlaces. Los avisos web siguen activos aunque `AVISOS_EMAIL_ENABLED=false`. [Guía de avisos](docs/guides/avisos-web-gastos.md) |
| **Resguardo coordinado** | Almacenamiento privado en `DOCUMENT_STORAGE_ROOT` o S3 (`DOCUMENT_STORAGE_BACKEND=s3`). Respaldar y restaurar en conjunto la base PostgreSQL y los archivos privados. [Resguardo y rollback](docs/guides/despliegue-produccion-utn.md#resguardo-actualización-y-rollback) |

## Equipo y contribución

Desarrollado en el marco de la Práctica Profesional Supervisada de Ingeniería en Sistemas de Información (UTN Facultad Regional Resistencia) para la Asociación Cooperadora por **Matías Alejandro Fernández** y **Franco Damián Sánchez**.

Para contribuir o revisar cambios, consultá [`CONTRIBUTING.md`](CONTRIBUTING.md), [`docs/QUALITY.md`](docs/QUALITY.md), [`docs/WORKFLOW.md`](docs/WORKFLOW.md) y [`docs/specs/README.md`](docs/specs/README.md).
