# Despliegue de Cooperadora para Sistemas UTN FRRe

El paquete permite preparar una instalación con cuentas locales. Sistemas y
Cooperadora deben acordar el dominio, el SMTP, el resguardo y la ventana de
pase a producción. [Seguimiento del despliegue (#164)](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/164).

## Requisitos y topología

- Host Linux con Docker Engine y Compose v2, espacio persistente y acceso a GHCR.
  Si el paquete es privado, autenticá Docker con una credencial de lectura.
- DNS y certificado TLS para el dominio público. El proxy del host (Nginx,
  Caddy o Traefik) reenvía al puerto local `127.0.0.1:8000`. PostgreSQL 17
  escucha en la red interna de Compose. Gunicorn sirve Django y WhiteNoise
  sirve los estáticos recolectados en la imagen. Los adjuntos quedan privados.

Dentro del bloque HTTPS de Nginx, configurá el destino y reemplazá las cabeceras
de la solicitud. Si cambiás `APP_BIND_PORT`, actualizá el destino del proxy.

```nginx
location / {
    client_max_body_size 20m;
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

Ajustá el límite del cuerpo al total de archivos y campos admitidos por el
formulario. Django limita cada archivo a 5 MB. El `HEALTHCHECK` de la imagen
hace `GET /` desde el contenedor con el primer host permitido y
`X-Forwarded-Proto: https`. Acepta respuestas inferiores a 500, así que verificá
también la portada y el ingreso por la URL pública. [Dockerfile](../../Dockerfile).

## Instalación

Ubicá [`compose.prod.yaml`](../../compose.prod.yaml) y
[`.env.prod.example`](../../.env.prod.example) en el directorio del servicio.
Desde ahí, creá el archivo privado y definí una función para esta sesión de shell.

```sh
umask 077
cp -i .env.prod.example .env.prod
chmod 600 .env.prod
dc() { docker compose -f compose.prod.yaml --env-file .env.prod "$@"; }
```

1. Editá `.env.prod`. Reemplazá los marcadores de la clave Django y la contraseña
   PostgreSQL por valores aleatorios distintos (por ejemplo, ejecutá
   `openssl rand -hex 32` para cada uno). Configurá los hosts, orígenes HTTPS,
   URLs públicas y SMTP del entorno. La consola tiene prioridad para
   interpolar Compose, así que usá una sesión sin variables de desarrollo.
2. Fijá `APP_IMAGE_TAG` a una versión publicada en GHCR. Para un tag Git como
   `v1.2.3`, el tag de la imagen es `1.2.3`. Para fijar el contenido exacto
   usá `APP_IMAGE_TAG=1.2.3@sha256:<digest-publicado>`, con el digest de GHCR.
   [Publicación de imágenes en CI](../../.github/workflows/ci.yml).
3. Si usás un bind mount para `/app/private_documents`, prepará el directorio
   antes de iniciar `web`. Consultá el UID/GID con
   `dc run --rm --no-deps web id appuser` y asegurá que ese usuario pueda
   escribir en el directorio del host. Mantenelo fuera de las rutas públicas
   del proxy.

Con el PostgreSQL de Compose, ejecutá el bloque siguiente. Si Sistemas provee
PostgreSQL, configurá `DATABASE_URL` con la política TLS y la CA acordadas.
Django prioriza esa URL. En ese caso, hacé `dc pull web`, omití el arranque
de `db` y usá `dc up -d --no-deps --wait web` para iniciar la aplicación.
Los comandos `run --no-deps` siguen siendo los mismos.

```sh
(
    set -e
    dc config --quiet
    dc pull
    dc up -d --wait db
    dc run --rm --no-deps web python manage.py migrate --noinput
    dc run --rm --no-deps web python manage.py check --deploy --fail-level WARNING
    dc up -d --wait
    dc ps
)
```

## Alta inicial de Administración

Reemplazá la dirección de ejemplo por el buzón de la persona designada. Usá
`--correo-verificado` después de comprobar la titularidad del buzón. Django
pide la contraseña de manera interactiva.

```sh
dc exec web python manage.py precargar_centros_costo
dc exec web python manage.py shell -c "from django.contrib.auth import get_user_model; get_user_model().objects.create_user(username='admin_local', email='admin@cooperadora.ejemplo.test')"
dc exec web python manage.py changepassword admin_local
dc exec web python manage.py preparar_cuenta_local --username admin_local --correo-verificado --administrador
```

Desde la portada, elegí **Iniciar sesión** e ingresá con el correo y la
contraseña. Para asignar perfiles operativos, abrí **Usuarios**, seleccioná la
cuenta y entrá en **Gestionar perfiles**. Elegí los perfiles necesarios,
registrá el motivo y guardá. [Manual del administrador](manual-administrador.md#asignar-perfiles).

## Correo y tareas del host

Configurá el servidor SMTP, el remitente autorizado y las URLs públicas.
Probá la verificación y recuperación de cuentas con un buzón de prueba.

Si Sistemas confirma el uso de un relay SMTP interno en el puerto 25,
reemplazá el bloque SMTP de `.env.prod` con esta variante. Usá el host y el
remitente que indique Sistemas y dejá vacías las credenciales.

```dotenv
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=relay.ejemplo.test
EMAIL_PORT=25
EMAIL_USE_TLS=false
EMAIL_HOST_USER=
EMAIL_HOST_PASSWORD=
DEFAULT_FROM_EMAIL=cooperadora@ejemplo.test
```

`AVISOS_EMAIL_ENABLED=false` mantiene el correo de avisos de trámites
desactivado hasta que Sistemas y Cooperadora autoricen habilitarlo.
[Operación de avisos y correo](avisos-web-gastos.md).

- **Recordatorios de rendición.** Probá primero con
  `dc exec -T web python manage.py enviar_recordatorios_deuda --dry-run`.
  Este comando usa SMTP independientemente de `AVISOS_EMAIL_ENABLED`.
  Una vez autorizados los envíos, podés usar este ejemplo de crontab si la
  instalación está en `/opt/ps-cooperadora` y el usuario del cron tiene acceso
  a Docker. Controlá el contador `fallidos` del resumen.

  ```cron
  15 8 * * * docker compose -f /opt/ps-cooperadora/compose.prod.yaml --env-file /opt/ps-cooperadora/.env.prod exec -T web python manage.py enviar_recordatorios_deuda
  ```

- **Reconciliación de adjuntos.** Reservala para una ventana de mantenimiento.
  Pausá los crons, detené `web` con `dc stop web` y confirmá que no haya otros
  procesos de la aplicación escribiendo. Ejecutá
  `dc run --rm --no-deps web python manage.py reconciliar_archivos --aplicacion-detenida`.
  La opción confirma que ya detuviste las escrituras. Revisá el resultado antes
  de volver a iniciar `web` y reactivar los crons.
- **Reintentos por ID.** Los comandos `reintentar_aviso_*` recuperan avisos web
  por ID del hecho correspondiente. `correo_aviso_gasto` y
  `correo_aviso_facturacion` operan por ID de solicitud. El despacho de correo
  por lotes sigue en [#164](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/164).

## Resguardo, actualización y rollback

En UTN, los adjuntos usan el volumen privado local (`filesystem`). En staging
o entornos efímeros, `DOCUMENT_STORAGE_BACKEND=s3` habilita un bucket privado
compatible con S3 configurado con las variables de `.env.prod.example`.

Pausá los crons y las escrituras de la aplicación antes de copiar ambos
componentes. En un directorio privado nuevo fuera del checkout, guardá el
volcado de PostgreSQL y el contenido de `private_documents` del mismo corte.
El ejemplo supone que `/srv/respaldos` ya existe y tiene acceso restringido.

```sh
(
    set -eu
    umask 077
    dc stop web
    resguardo=$(mktemp -d /srv/respaldos/cooperadora.XXXXXXXX)
    dc exec -T db sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$resguardo/cooperadora.dump"
    dc run --rm --no-deps -T web tar -C /app/private_documents -cf - . > "$resguardo/private_documents.tar"
    printf 'Resguardo guardado en %s\n' "$resguardo"
)
```

Para PostgreSQL externo, coordiná el volcado o la copia con Sistemas durante
la misma pausa. Comprobá que ambas copias terminaron correctamente y conservá
junto al conjunto el digest y la referencia a la configuración privada.
Comprobá el resguardo con el [ensayo de restauración en Linux](#ensayar-la-restauración-en-linux).

Si la ventana era sólo para resguardo, iniciá `web` con
`dc up -d --no-deps --wait web` y reactivá los crons cuando el sitio esté disponible.

Para actualizar, prepará el resguardo con la versión en uso. Fijá el nuevo
digest en `.env.prod`, ejecutá `dc pull web`, revisá el plan con
`dc run --rm --no-deps web python manage.py migrate --plan` y repetí la
migración, `check --deploy` y el arranque de la instalación. Verificá por HTTPS
el ingreso y el acceso a adjuntos antes de reanudar los crons.

Si hace falta volver atrás y el esquema sigue siendo compatible, recuperá el
digest anterior en `.env.prod`, ejecutá `dc pull web` y recreá `web` con
`dc up -d --wait web` (agregá `--no-deps` con PostgreSQL externo).
Si se necesita recuperar el estado anterior, restaurá juntos el volcado y los
archivos de ese corte con las escrituras detenidas. Si ya hubo actividad con
la versión nueva, preservá esos datos y acordá su recuperación antes de restaurar.

### Ensayar la restauración en Linux

Usá un destino Linux aislado con PostgreSQL de Compose. Elegí un proyecto
Compose nuevo por intento (en el ejemplo, `ps-cooperadora-ensayo-01`).
Comprobá con `docker volume ls` que todavía no existan los volúmenes
`postgres_data` y `private_documents` con el prefijo de ese proyecto.
Reservá un puerto libre distinto del de producción. Mantené los crons del
ensayo detenidos y el destino aislado del SMTP de producción.

Para el ensayo, usá `cooperadora.dump` y `private_documents.tar` del mismo
corte sintético y el digest de la imagen registrado con ese respaldo.
Identificá un gasto del corte y una cuenta local de prueba que pueda consultarlo
y descargar su PDF. La cuenta debe tener usuario activo, aprobación y correo
verificado. Guardá el SHA-256 del PDF de origen para comprobar la descarga.
El ejemplo de adjuntos usa el backend `filesystem`.

Desde un directorio nuevo con los archivos del paquete, abrí una sesión sin
variables de otras instalaciones y prepará el entorno privado. `--env-file`
controla la interpolación de Compose. `APP_ENV_FILE` señala el archivo del
que Compose carga las variables de `web`.

```sh
umask 077
cp .env.prod.example .env.ensayo
chmod 600 .env.ensayo
ensayo() {
    APP_ENV_FILE=.env.ensayo docker compose -p ps-cooperadora-ensayo-01 \
        -f compose.prod.yaml --env-file .env.ensayo "$@"
}
```

En `.env.ensayo`, ajustá los valores siguientes y generá claves de ensayo
para Django y PostgreSQL como en la instalación. Fijá `APP_IMAGE_TAG` al
tag con el digest del resguardo. Configurá el dominio y certificado de
ensayo en el proxy HTTPS, con `proxy_pass http://127.0.0.1:18000;` y las
cabeceras del ejemplo de Nginx. El backend de correo `dummy` descarta los envíos.
`DATABASE_URL` tiene prioridad sobre `POSTGRES_*` en Django. Dejala vacía
para usar la base de Compose.

```dotenv
APP_IMAGE_TAG=1.2.3@sha256:<digest-del-resguardo>
APP_BIND_PORT=18000
DJANGO_ALLOWED_HOSTS=cooperadora-ensayo.ejemplo.test
DJANGO_CSRF_TRUSTED_ORIGINS=https://cooperadora-ensayo.ejemplo.test
POSTGRES_DB=cooperadora_ensayo
POSTGRES_HOST=db
POSTGRES_PORT=5432
DATABASE_URL=
DOCUMENT_STORAGE_BACKEND=filesystem
DOCUMENT_STORAGE_ROOT=/app/private_documents
LOCAL_IDENTITY_ENABLED=true
LOCAL_PUBLIC_BASE_URL=https://cooperadora-ensayo.ejemplo.test
AVISOS_PUBLIC_BASE_URL=https://cooperadora-ensayo.ejemplo.test
AVISOS_EMAIL_ENABLED=false
EMAIL_BACKEND=django.core.mail.backends.dummy.EmailBackend
```

Reemplazá `resguardo` por la ruta privada del corte. Antes de restaurar la
base vacía, el bloque exige que `DATABASE_URL` esté vacía y verifica el
host, el puerto y la base de Django. Extrae los adjuntos en el volumen de
`web` con el usuario `appuser` de la imagen.

```sh
(
    set -eu
    resguardo=/srv/respaldos/cooperadora.XXXXXXXX
    ensayo config --quiet
    ensayo pull
    ensayo run --rm --no-deps -T web python manage.py shell <<'PY'
import os

from django.conf import settings

if os.environ.get("DATABASE_URL", "").strip():
    raise SystemExit("Dejá DATABASE_URL vacía para el ensayo con PostgreSQL de Compose.")

db = settings.DATABASES["default"]
destino = (db["HOST"], db["PORT"], db["NAME"])
if destino != ("db", "5432", "cooperadora_ensayo"):
    raise SystemExit("Django no apunta a la base de ensayo.")
print("Base de ensayo:", *destino)
PY
    ensayo up -d --wait db
    ensayo exec -T db sh -c 'pg_restore --single-transaction --no-owner --no-privileges \
        -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$resguardo/cooperadora.dump"
    ensayo run --rm --no-deps -T web tar -C /app/private_documents --no-same-owner -xf - \
        < "$resguardo/private_documents.tar"
    ensayo run --rm --no-deps -T web python manage.py migrate --check
    ensayo run --rm --no-deps -T web python manage.py check --deploy --fail-level WARNING
    ensayo up -d --no-deps --wait web
)
```

Para dar el ensayo por válido, ingresá por HTTPS con la cuenta local sintética,
abrí el gasto y descargá su PDF desde la aplicación. Calculá la huella con
`sha256sum /ruta/al/pdf-descargado` y confirmá que coincide con la del PDF de
origen. Registrá el corte, el digest y el resultado de las comprobaciones.
Al terminar, detené el proyecto con `ensayo stop`.

**PostgreSQL administrado.** Coordiná con Sistemas la provisión de una base
vacía y aislada, el rol y los permisos de destino, y la restauración del
mismo corte con un `pg_restore` compatible o con la copia del proveedor.
Omití el arranque y la restauración de `db` de Compose. Configurá
`DATABASE_URL` con el host, puerto y base de ensayo y mantené la política TLS
acordada (por ejemplo, `sslmode=verify-full`) en ambos clientes. Si requiere
una CA propia, hacela accesible al cliente de restauración y montala en
`web` en modo de sólo lectura. Configurá `sslrootcert` con la ruta visible
para cada cliente. Comprobá el destino y las opciones TLS efectivas de
Django con los valores del ensayo y retomá el bloque desde la restauración
de adjuntos.

El [registro histórico de I2](entrega-y-recuperacion-i2.md#ensayar-copia-y-restauración-de-la-muestra)
documenta el ensayo de aquella versión.

## Opciones de identidad

- **Camino 1 · Cuentas locales disponibles.** Las personas solicitan una
  cuenta desde la portada o reciben una invitación, verifican su correo y
  esperan la aprobación de Cooperadora. Administración asigna los perfiles
  desde la aplicación.
- **Camino 2 · Integración opcional con Sysadmin.** Depende de confirmar la
  interfaz y la prueba de identidad con Sistemas. Mantené
  `SYSADMIN_IDENTITY_ENABLED=false` en el despliegue. La autorización operativa
  sigue a cargo de Cooperadora. [Simulación local](simulacion-sysadmin.md) ·
  [Contrato preparatorio](../contracts/identidad-sysadmin.md) · [#79](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/79).
