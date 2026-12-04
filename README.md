# PS Cooperadora

Sistema web para la gestión y el seguimiento de solicitudes de facturación,
gastos y pagos de la Asociación Cooperadora de la UTN Facultad Regional
Resistencia.

## Estado

Demostración local con los recorridos de gastos y de presentación, observación
y corrección de solicitudes de facturación. Franco mantiene gastos/pagos;
Matías mantiene facturación/cobros y los componentes comunes acordados.
La [guía de facturación #21/#23](docs/guides/recorrido-facturacion-i2.md)
describe cuentas, permisos, documentos y recuperación con datos sintéticos.
Los perfiles provisionales de demo no constituyen reglas institucionales.

La [guía de entrega y recuperación I2](docs/guides/entrega-y-recuperacion-i2.md)
reúne la verificación integrada, preparación de muestra y ensayo de copia y
restauración de base y archivos. La [ficha de #29](docs/evidence/i2-29-verificacion-entrega.md)
separa resultados técnicos de demostración, validación y horas reales pendientes.

La [especificación de I1](docs/specs/001-demostracion-gastos.md) define el recorrido
propuesto, sus hipótesis de demostración y las consultas pendientes. El reparto
inicial de componentes comunes requiere revisión breve con Matías. El uso
productivo se prevé para 2027, con terminación deseada durante 2026, según Franco.
H1–H4 siguen pendientes de validación con la operadora de Cooperadora; conservar
esta preparación en Git no las convierte en reglas definitivas ni inicia I1.

La base propuesta usa:

- Python 3.11;
- Django 5.2 LTS;
- PostgreSQL 17 para desarrollo local;
- pytest y Ruff;
- GitHub Actions para validación continua.

La interfaz se mantiene, por ahora, dentro de Django. Incorporar un framework de
frontend separado requiere una necesidad concreta y una decisión del equipo.

La [guía de consultas y exportación](docs/guides/mejoras-demo-consultas.md)
describe los ajustes aprobados tras el ensayo local: estilos comunes, filtros de
presentación, respaldos por revisar, diferencia financiera, origen alternativo y
PDF de solicitud (sin emisión fiscal ni integración con Xubio).

La [preparación de Xubio para Sistemas](docs/guides/preparacion-xubio.md) reúne
las fuentes, mapeos y puntos de extensión para una conexión futura fuera del
alcance del proyecto. Incluye el contrato propuesto de referencias sin duplicar
PDF. El registro manual de Xubio admite PDF opcional desde la migración 0023;
la conexión API continúa fuera del alcance.

La [guía de administración](docs/guides/administracion-formularios-reportes.md)
describe la cuenta administradora local, los formularios configurables con campos
esenciales protegidos y las pestañas de Reporte/Configuración por circuito.

## Manuales de usuario

| Rol | Qué podés hacer |
| --- | --- |
| [Solicitante](docs/guides/manual-solicitante.md) | Crear tu cuenta, presentar gastos y pedidos de facturación, informar cobros y resolver pendientes. |
| [Operario](docs/guides/manual-operario.md) | Evaluar, revisar, registrar pagos y cobros, cerrar trámites y consultar reportes. |
| [Administrador](docs/guides/manual-administrador.md) | Aprobar e invitar cuentas, gestionar perfiles y bloqueos, y configurar formularios. |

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

## Forma de trabajo

- El acuerdo de ramas, Issues y Pull Requests está en
  [`CONTRIBUTING.md`](CONTRIBUTING.md).
- Las decisiones técnicas se registran en [`docs/decisions`](docs/decisions).
- Las funcionalidades que lo justifiquen parten de una especificación breve en
  [`docs/specs`](docs/specs).

No se deben versionar credenciales, archivos `.env`, datos reales de la
Cooperadora ni documentos con información personal o financiera.
