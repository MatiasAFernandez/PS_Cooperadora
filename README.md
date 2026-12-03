# PS Cooperadora

Sistema web para la gestión y el seguimiento de solicitudes de facturación,
gastos y pagos de la Asociación Cooperadora de la UTN Facultad Regional
Resistencia.

## Estado

Aplicación web modular en Django 5.2 + PostgreSQL 17 con identidad visual
unificada **Cooperadora UTN FRRe (2026)**, lista para la demostración
integrada ante la Asociación Cooperadora de la UTN Facultad Regional Resistencia.
Franco mantiene el circuito de gastos/pagos; Matías mantiene el circuito de
facturación/cobros y los componentes comunes de identidad, documentos y gestión.

Estado confirmado a diciembre de 2026:

- **Acceso unificado (`/cuentas/acceso/`):** gestión de Cuentas Locales con
  registro, verificación por correo, aprobación administrativa, invitaciones,
  restablecimiento de clave y asignación de perfiles (16 perfiles operativos,
  incluyendo cierre y excepciones de Gastos), además de bloqueos de presentación
  por circuito. La identidad de demo (`DEMO_IDENTITY_ENABLED`) queda apagada por
  defecto y reservada a entornos de prueba.
- **Gastos y pagos:** alta alineada al formulario operativo de Cooperadora
  (34 centros de costo oficiales vía `manage.py precargar_centros_costo`,
  catálogo de proveedores frecuentes sin exponer CBU/alias al solicitante),
  decisiones con reversión trazable, respaldo documental con visor y aviso de
  archivo repetido, pago externo con retención ATP y rectificación, envío manual
  optativo de comprobantes al proveedor, seguimiento de deuda documental con
  excepciones por urgencia, recordatorios parametrizables (`manage.py
  enviar_recordatorios_deuda`) y cierre administrativo inmutable.
- **Facturación y cobros:** presentación, observación/corrección trazable,
  registro externo de factura (Xubio con PDF opcional), cobros verificados,
  rectificaciones, configuración de mora, envío al cliente y cierre/anulación.
- **Transversal:** bandeja de avisos web y correos HTML+TXT institucionales,
  reportes cuatrimestrales/anuales, formularios configurables y empaquetado listo
  para ensayo de despliegue (`requirements/prod.txt`, `Dockerfile`).

Límites vigentes (fuera de alcance hasta la validación con Cooperadora y Sistemas):

- Las hipótesis de demostración **H1–H4** siguen pendientes de confirmación con
  la operadora y la contadora de Cooperadora.
- La integración real con cuentas docentes vía API de Sistemas UTN (`#79`), el
  despliegue productivo institucional (`#164`), la migración de históricos
  2019–2026 con proyecciones ajustadas y el paquete mensual automático (ZIP/CSV)
  quedan para después de la demostración. El contrato preparatorio de identidad
  está en [`docs/contracts/identidad-institucional-propuesta.md`](docs/contracts/identidad-institucional-propuesta.md).

Documentación de referencia:

- [Manual de usuario de Gastos (ilustrado)](docs/guides/manual-gastos.md)
- [Guía de acceso local](docs/guides/acceso-local.md)
- [Guía de facturación #21/#23](docs/guides/recorrido-facturacion-i2.md)
- [Guía de entrega y recuperación I2](docs/guides/entrega-y-recuperacion-i2.md) y
  [ficha de #29](docs/evidence/i2-29-verificacion-entrega.md)
- [Guía de consultas y exportación](docs/guides/mejoras-demo-consultas.md)
- [Preparación de Xubio para Sistemas](docs/guides/preparacion-xubio.md)
- [Guía de administración](docs/guides/administracion-formularios-reportes.md)
- [Guía de avisos de Gastos](docs/guides/avisos-web-gastos.md)

La base técnica usa:

- Python 3.11;
- Django 5.2 LTS;
- PostgreSQL 17;
- pytest y Ruff;
- GitHub Actions para validación continua.

La interfaz se mantiene dentro de plantillas Django con mejora progresiva sin
dependencia obligatoria de JavaScript. Incorporar un framework de frontend
separado requiere una necesidad concreta y una decisión del equipo.

## Puesta en marcha local en Windows

La [guía de avisos de Gastos](docs/guides/avisos-web-gastos.md) describe
destinatarios, bandeja, lectura y recuperación de avisos web y por correo de
solicitudes nuevas. El correo requiere activación explícita y no reemplaza los
pendientes operativos.

Requisitos: Python 3.11 y Docker Desktop iniciado con el motor de contenedores
Linux disponible. Ejecutar desde la raíz de este repositorio. Crear el entorno
virtual sólo si todavía no existe.

```powershell
if (-not (Test-Path -LiteralPath .venv)) { py -3.11 -m venv .venv }
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements/dev.txt
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
```

Revisar `.env` antes de continuar. Django carga exclusivamente el archivo `.env`
de la raíz del proyecto mediante `python-dotenv`; Docker Compose lo usa para
resolver su configuración. En ambos casos las variables del proceso tienen
prioridad. Para mantener la misma interpretación, usar valores literales simples
en este archivo. No se necesita `.env` cuando todas las variables se proporcionan
desde el proceso, como en CI.

```powershell
docker compose config --quiet
docker compose up -d --wait db
python manage.py migrate
python manage.py runserver 127.0.0.1:8000
```

PostgreSQL se publica sólo en `127.0.0.1`; el puerto local se define con
`POSTGRES_PORT`. Si ese puerto está ocupado, elegir otro en `.env` antes de iniciar
el servicio. El volumen `postgres_data` conserva la base: modificar sus variables
de inicialización no cambia las credenciales de una base ya creada. No borrar el
volumen para resolver un problema de conexión sin revisar primero su contenido.

Los valores de ejemplo y la configuración con depuración son para desarrollo
local con datos sintéticos. Las condiciones de despliegue y uso real se
definirán con Sistemas antes de habilitarlos.

La identidad sintética de I1 se habilita sólo de forma explícita. La
[guía local de identidad de demo](docs/guides/identidad-demo-local.md) explica
cómo preparar las cuentas A, B, O y L sin publicar contraseñas.

Para validar el proyecto:

```powershell
ruff check .
python manage.py check
python manage.py makemigrations --check --dry-run
pytest
```

Al terminar, detener el servidor con `Ctrl+C` y PostgreSQL con
`docker compose stop db`. Esto conserva los datos del volumen.

El contrato de configuración sigue la documentación de
[python-dotenv](https://pypi.org/project/python-dotenv/) y la
[precedencia de Docker Compose](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/).

## Empaquetado para staging sintético

El repositorio incluye una base mínima para ensayar el despliegue con
`DJANGO_DEBUG=false`, **Gunicorn** y **WhiteNoise** (`requirements/prod.txt` y
`Dockerfile`). Usar **exclusivamente datos sintéticos** en entornos gratuitos o
de prueba externos hasta definir la infraestructura institucional con Sistemas
UTN (`#164`).

Variables esenciales en staging/producción:

- `DJANGO_DEBUG=false` y `DJANGO_SECRET_KEY` (clave aleatoria de 50+ caracteres)
- `DJANGO_ALLOWED_HOSTS` y `DJANGO_CSRF_TRUSTED_ORIGINS` (`https://<dominio>`)
- `LOCAL_IDENTITY_ENABLED=true`, `DEMO_IDENTITY_ENABLED=false`
- `LOCAL_PUBLIC_BASE_URL=https://<dominio>` y `AVISOS_PUBLIC_BASE_URL=https://<dominio>`
- `DATABASE_URL=postgresql://...` (o `POSTGRES_DB/USER/PASSWORD/HOST/PORT`)
- `DOCUMENT_STORAGE_ROOT=/ruta/persistente/privada` (fuera de estáticos públicos)
- `GASTOS_PAYMENT_DOCUMENT_PROVIDER=documentos.c01.ProveedorDocumentalGastos`
- `EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`,
  `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `DEFAULT_FROM_EMAIL`

Verificación previa al despliegue:

```powershell
python manage.py check --deploy
```

## Forma de trabajo

- El acuerdo de ramas, Issues y Pull Requests está en
  [`CONTRIBUTING.md`](CONTRIBUTING.md).
- Las decisiones técnicas se registran en [`docs/decisions`](docs/decisions).
- Las funcionalidades que lo justifiquen parten de una especificación breve en
  [`docs/specs`](docs/specs).

No se deben versionar credenciales, archivos `.env`, datos reales de la
Cooperadora ni documentos con información personal o financiera.
