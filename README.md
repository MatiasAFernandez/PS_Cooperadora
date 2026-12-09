# PS Cooperadora

Aplicación web de la Asociación Cooperadora de la UTN Facultad Regional
Resistencia. Permite presentar y seguir solicitudes de **Gastos y pagos** y
de **Facturación y cobros**. Conserva en cada trámite los respaldos, las
decisiones, las operaciones registradas y su historial.

[Funciones vigentes](#funciones-vigentes) · [Arranque local](#arranque-local) ·
[Manuales de usuario](#manuales-de-usuario) · [Entrega a Sistemas](#entrega-a-sistemas)

## Funciones vigentes

La versión integrada usa cuentas locales para el acceso web y se puede probar
con datos sintéticos. La validación operativa y el despliegue institucional se
coordinan con Cooperadora y Sistemas. Las hipótesis H1–H4 siguen en la
[especificación de demostración](docs/specs/001-demostracion-gastos.md).

| Circuito | Qué permite hacer |
| --- | --- |
| **Gastos y pagos** | Presentar compras directas y reintegros, evaluar y subsanar solicitudes, registrar pagos externos y retención ATP, rendir facturas, descargar rendiciones mensuales en ZIP y cerrar trámites. |
| **Facturación y cobros** | Pedir facturas con listas con búsqueda, observar y corregir solicitudes, registrar facturas y notas emitidas por fuera del sistema, informar y verificar cobros, y cerrar o anular trámites. |
| **Cuentas y permisos** | Registrar, verificar, invitar y aprobar cuentas locales, gestionar perfiles y actividad, y bloquear nuevas presentaciones por circuito. |
| **Documentos y avisos** | Incorporar, versionar y revisar archivos privados, consultar avisos de ambos circuitos y elegir qué eventos recibir. La bandeja muestra hasta seis avisos a la vez y permite desplazarse para ver el resto de la página. |
| **Configuración y reportes** | Administrar catálogos, bloqueos y formularios. Importar datos históricos de Gastos y Facturación en CSV o XLSX para los reportes. Consultar la evolución de Gastos en pesos nominales o ajustados por IPC. |

Las transferencias, la emisión fiscal y la operatoria bancaria se realizan por
los canales de Cooperadora. El sistema registra esos hechos. También admite
cargar manualmente las referencias de comprobantes de Xubio.

## Arquitectura y requisitos

- **Python 3.11 y Django 5.2 LTS**, con las dependencias fijadas en
  [`requirements/base.txt`](requirements/base.txt) y las herramientas de prueba
  en [`requirements/dev.txt`](requirements/dev.txt).
- **PostgreSQL 17** en el entorno de referencia y en CI. El
  [`compose.yaml`](compose.yaml) inicia PostgreSQL y, si se habilita el perfil
  `correo`, Mailpit para pruebas. La aplicación se ejecuta en el host.
- **Plantillas Django, CSS y JavaScript nativo**. Los estáticos se sirven desde
  `static/` en desarrollo y se recolectan en `staticfiles/`. Los documentos de
  trámites se almacenan aparte y el servidor comprueba los permisos al acceder.

| Código | Responsabilidad |
| --- | --- |
| `gastos/` · `facturacion/` | Reglas y recorridos de cada circuito. |
| `identidad/` · `documentos/` | Sesiones, permisos, perfiles, archivos protegidos y revisiones. |
| `avisos/` · `gestion/` · `comunes/` | Notificaciones, formularios, catálogos, reportes y datos compartidos. |
| `cooperadora/` · `templates/` · `static/` | Configuración Django, rutas e interfaz web. |

## Arranque local

Ejecutá los comandos desde la raíz del repositorio. Para probar registro y
recuperación de contraseña con correo capturado localmente, usá Docker con
Compose v2 y los servicios de PostgreSQL y Mailpit. Con un PostgreSQL existente,
configurá la conexión y omití el servicio `db` de Compose.

### 1. Preparar Python y la configuración

**Windows (PowerShell)**

```powershell
if (-not (Test-Path -LiteralPath .venv)) { py -3.11 -m venv .venv }
.\.venv\Scripts\Activate.ps1
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
```

**Linux (shell)**

```sh
test -d .venv || python3.11 -m venv .venv
. .venv/bin/activate
test -f .env || cp .env.example .env
```

En la misma terminal, instalá las dependencias.

```sh
python -m pip install -r requirements/dev.txt
```

Después de actualizar el repositorio, repetí la instalación en tu entorno
virtual y aplicá las migraciones del paso siguiente antes de iniciar Django.

Django lee `.env` desde la raíz y las variables del proceso tienen prioridad.
Revisá la configuración antes de migrar, especialmente si ya existe una base
local. Guardá las credenciales fuera del repositorio.

| Configuración | Qué revisar |
| --- | --- |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT` | Deben coincidir con la base de prueba. Si definís `DATABASE_URL`, Django usa esa conexión. Compose publica PostgreSQL en `127.0.0.1` y conserva los datos en un volumen. Si el puerto 5432 está ocupado, elegí otro en `POSTGRES_PORT` antes de iniciar Compose. Las credenciales de un volumen existente se administran en PostgreSQL. |
| `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS` | El ejemplo está preparado para desarrollo local. Sistemas debe definir los valores del entorno de destino. |
| `DOCUMENT_STORAGE_ROOT`, `DOCUMENTOS_MAX_UPLOAD_SIZE_BYTES` | Usá un directorio privado con permiso de escritura. El valor predeterminado es `private_documents/`. El máximo es 5 MB por archivo (5.000.000 bytes). La variable permite fijar un límite menor. |

Para probar el acceso web y el registro de pagos de Gastos, configurá estos
valores en tu `.env` local.

```dotenv
LOCAL_IDENTITY_ENABLED=true
LOCAL_PUBLIC_BASE_URL=http://127.0.0.1:8000
GASTOS_PAYMENT_DOCUMENT_PROVIDER=documentos.c01.ProveedorDocumentalGastos
```

El proveedor documental es necesario para registrar pagos de Gastos. Si vas a
probar verificación de correo, invitaciones o recuperación de contraseña,
descomentá también las variables SMTP de Mailpit. El puerto SMTP predeterminado
de Compose es `1025`. [Configuración de ejemplo](.env.example) ·
[Guía de acceso local](docs/guides/acceso-local.md#2-configuración-de-entorno)

### 2. Iniciar los servicios y aplicar migraciones

```sh
docker compose config --quiet
docker compose --profile correo up -d --wait db mailpit
python manage.py migrate
```

Si vas a probar sin correo, podés iniciar sólo la base con
`docker compose up -d --wait db`. Con PostgreSQL configurado fuera de Compose,
podés iniciar sólo el capturador con `docker compose --profile correo up -d mailpit`.
La bandeja de Mailpit se abre en
[127.0.0.1:8026](http://127.0.0.1:8026) cuando ese servicio está activo.

Para cargar los centros de costo oficiales de Gastos en una base nueva, ejecutá
`python manage.py precargar_centros_costo` después de las migraciones.

### 3. Preparar el primer administrador local

En una base de prueba nueva, creá una cuenta sintética y definí su contraseña
en el diálogo de Django. Ingresá con el **correo** de la cuenta. El nombre de
usuario se usa en los comandos de administración.

```sh
python manage.py shell -c "from django.contrib.auth import get_user_model; get_user_model().objects.create_user(username='admin_local', email='admin@example.test')"
python manage.py changepassword admin_local
python manage.py preparar_cuenta_local --username admin_local --correo-verificado --administrador
```

Usá `--correo-verificado` para una casilla sintética controlada en esta prueba
o para un buzón cuya titularidad se haya comprobado. El comando habilita la
administración de cuentas. Los permisos de operación, reportes y configuración
se asignan por separado desde las fichas de usuario.

### 4. Abrir la aplicación y probar el recorrido

```sh
python manage.py runserver 127.0.0.1:8000
```

1. Abrí la [portada](http://127.0.0.1:8000/), elegí **Iniciar sesión** e ingresá
   con el correo y la contraseña del administrador.
2. Desde **Usuarios** podés invitar a otra cuenta de prueba. También podés abrir
   **Solicitar cuenta** desde el ingreso. Para completar el alta, confirmá el
   correo desde Mailpit y aprobá la solicitud en **Solicitudes de cuenta**.
3. Ingresá con la cuenta solicitante y presentá un gasto o un pedido de factura.
   Usá otra cuenta con el perfil operativo pertinente para revisarlo y resolverlo.
   Los avisos y el historial ayudan a seguir qué acción falta y quién la realizó.

Si el navegador muestra «El acceso local no se encuentra habilitado», revisá
`LOCAL_IDENTITY_ENABLED` y reiniciá Django después de cambiarlo.

La [guía histórica de I2](docs/guides/entrega-y-recuperacion-i2.md) documenta la
verificación de ambos circuitos y el ensayo de recuperación de esa versión.
Al terminar, detené Django con `Ctrl+C` y, si levantaste los servicios de Compose,
ejecutá `docker compose --profile correo stop`. El volumen de datos se conserva.

## Manuales de usuario

| Rol | Recorrido |
| --- | --- |
| [Solicitante](docs/guides/manual-solicitante.md) | Crear una cuenta, presentar solicitudes, informar cobros y resolver pendientes. |
| [Operario](docs/guides/manual-operario.md) | Evaluar, revisar documentos, registrar pagos y cobros, cerrar trámites y consultar reportes. |
| [Administrador](docs/guides/manual-administrador.md) | Aprobar e invitar cuentas, asignar perfiles, gestionar bloqueos, configurar catálogos y formularios e importar históricos. |

## Entrega a Sistemas

La [guía de despliegue para Sistemas UTN FRRe](docs/guides/despliegue-produccion-utn.md)
cubre la instalación y operación con [`compose.prod.yaml`](compose.prod.yaml) y
[`.env.prod.example`](.env.prod.example).

| Tema | Estado y decisión pendiente |
| --- | --- |
| **Acceso institucional** | El ingreso desde la portada usa cuentas locales. La simulación de Sysadmin se ejecuta en pruebas con respuestas sintéticas. El acceso institucional queda pendiente de acordar la autenticación y el padrón con Sistemas. [Simulación](docs/guides/simulacion-sysadmin.md) · [Contrato](docs/contracts/identidad-sysadmin.md) · [#79](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/79) |
| **Despliegue** | GitHub Actions valida la configuración de Compose, prueba la imagen y la publica en GHCR en `main` y tags `v*`. Las integraciones a `main` despliegan a staging cuando ese entorno tiene sus secretos configurados. [Flujo de CI](.github/workflows/ci.yml) · [Seguimiento con Sistemas (#164)](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/164). |
| **Correo** | El correo de cuentas y el de avisos requieren SMTP configurado. `LOCAL_PUBLIC_BASE_URL` y `AVISOS_PUBLIC_BASE_URL` determinan los enlaces. Los avisos web siguen disponibles según el perfil aunque `AVISOS_EMAIL_ENABLED` esté desactivado. Consultá la [guía de avisos y operación del correo](docs/guides/avisos-web-gastos.md). |
| **Resguardo** | El backend predeterminado guarda documentos en `DOCUMENT_STORAGE_ROOT`. También se puede configurar un almacenamiento privado compatible con S3 mediante `DOCUMENT_STORAGE_BACKEND=s3`. Conservá y restaurá juntos la base y los documentos. [Configuración y resguardo](docs/guides/despliegue-produccion-utn.md#resguardo-actualización-y-rollback) |
| **Xubio** | La carga de referencias y respaldos es manual. La [preparación de Xubio para Sistemas](docs/guides/preparacion-xubio.md) reúne los datos a validar para una integración futura. |

Franco mantiene Gastos y pagos. Matías mantiene Facturación y cobros, e identidad
y documentos según las especificaciones. La división y el seguimiento se
documentan en [CONTRIBUTING.md](CONTRIBUTING.md) y el
[flujo de coordinación](docs/WORKFLOW.md).

## Verificación técnica

Con el entorno virtual activo y PostgreSQL de prueba disponible, ejecutá los
mismos controles locales de [GitHub Actions](.github/workflows/ci.yml) (donde además
se ejecutan `pip-audit`, validación y escaneo Trivy del `Dockerfile`, y publicación
de imagen en GHCR en `main` y tags `v*`; las actualizaciones semanales de
dependencias, imágenes y actions se proponen automáticamente vía
[Dependabot](.github/dependabot.yml)). `pytest` necesita
poder crear una base de prueba en el servidor configurado. Usá una instancia
aislada de los datos reales.

```sh
ruff check .
python manage.py check
python manage.py makemigrations --check --dry-run
pytest
```
