# Despliegue y traspaso de SysCoop para Sistemas UTN FRRe

**SysCoop · Asociación Cooperadora — UTN Facultad Regional Resistencia**

Esta guía permite preparar, operar y traspasar a producción una instalación de **SysCoop** con cuentas locales, almacenamiento privado de documentos, correo institucional e integración opt-in con Xubio. Sistemas y Cooperadora deben acordar el dominio, el SMTP, el resguardo, la política de Xubio/CAE y la ventana de pase a producción. [Seguimiento del despliegue (#164)](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/164).

[Requisitos y topología](#requisitos-y-topología) · [Instalación](#instalación) · [Variables vigentes](#variables-de-entorno-vigentes) · [Alta inicial y perfiles](#alta-inicial-de-administración) · [Integración Xubio y ARCA](#integración-con-xubio-y-arcacae) · [Correo y tareas](#correo-y-tareas-del-host) · [Demo sólo en staging](#entornos-de-prueba-y-staging-poblar_demo_sintetica) · [Resguardo y rollback](#resguardo-actualización-y-rollback) · [Identidad](#opciones-de-identidad) · [Checklist de traspaso](#checklist-de-traspaso-a-sistemas-utn)

---

## Requisitos y topología

- Host Linux con Docker Engine y Compose v2, espacio persistente y acceso a GHCR. Si el paquete es privado, autenticá Docker con una credencial de lectura.
- DNS y certificado TLS para el dominio público. El proxy del host (Nginx, Caddy o Traefik) reenvía al puerto local `127.0.0.1:8000`. PostgreSQL 17 escucha en la red interna de Compose. Gunicorn sirve Django y WhiteNoise sirve los estáticos recolectados en la imagen. Los adjuntos quedan en almacenamiento privado sin exposición HTTP directa.

Dentro del bloque HTTPS de Nginx, configurá el destino y reemplazá las cabeceras de la solicitud. Si cambiás `APP_BIND_PORT`, actualizá el destino del proxy.

```nginx
location / {
    client_max_body_size 20m;
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

Ajustá el límite del cuerpo al total de archivos y campos admitidos por el formulario. Django limita cada archivo a 5 MB (`DOCUMENTOS_MAX_UPLOAD_SIZE_BYTES=5000000`). El `HEALTHCHECK` de la imagen hace `GET /` desde el contenedor con el primer host permitido y `X-Forwarded-Proto: https`. Acepta respuestas inferiores a 500, así que verificá también la portada y el ingreso por la URL pública. [Dockerfile](../../Dockerfile).

## Instalación

Ubicá [`compose.prod.yaml`](../../compose.prod.yaml) y [`.env.prod.example`](../../.env.prod.example) en el directorio del servicio. Desde ahí, creá el archivo privado y definí una función para esta sesión de shell.

```sh
umask 077
cp -i .env.prod.example .env.prod
chmod 600 .env.prod
dc() { docker compose -f compose.prod.yaml --env-file .env.prod "$@"; }
```

1. Editá `.env.prod`. Reemplazá los marcadores de la clave Django y la contraseña PostgreSQL por valores aleatorios distintos (por ejemplo, ejecutá `openssl rand -hex 32` para cada uno). Configurá los hosts, orígenes HTTPS, URLs públicas y SMTP del entorno. La consola tiene prioridad para interpolar Compose, así que usá una sesión sin variables de desarrollo.
2. Fijá `APP_IMAGE_TAG` a una versión publicada en GHCR. Para un tag Git como `v1.2.3`, el tag de la imagen es `1.2.3`. Para fijar el contenido exacto usá `APP_IMAGE_TAG=1.2.3@sha256:<digest-publicado>`, con el digest de GHCR. [Publicación de imágenes en CI](../../.github/workflows/ci.yml).
3. Si usás un bind mount para `/app/private_documents`, prepará el directorio antes de iniciar `web`. Consultá el UID/GID con `dc run --rm --no-deps web id appuser` y asegurá que ese usuario pueda escribir en el directorio del host. Mantenelo fuera de las rutas públicas del proxy.

Con el PostgreSQL de Compose, ejecutá el bloque siguiente. Si Sistemas provee PostgreSQL, configurá `DATABASE_URL` con la política TLS y la CA acordadas. Django prioriza esa URL. En ese caso, hacé `dc pull web`, omití el arranque de `db` y usá `dc up -d --no-deps --wait web` para iniciar la aplicación. Los comandos `run --no-deps` siguen siendo los mismos.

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

## Variables de entorno vigentes

Además de las claves base de Django, PostgreSQL y almacenamiento en [`.env.prod.example`](../../.env.prod.example), las siguientes variables controlan el comportamiento operativo y las integraciones vigentes en `cooperadora/settings.py`:

| Variable | Valor por defecto | Rango / formato | Función |
| --- | --- | --- | --- |
| `POSTGRES_DISABLE_SERVER_SIDE_CURSORS` | `true` | Booleano (`true`/`false`) | Desactiva cursores server-side en PostgreSQL para compatibilidad con poolers en modo transacción (PgBouncer / Neon). Mantener en `true` si se usa pooler. |
| `AVISOS_EMAIL_ENABLED` | `false` | Booleano | Habilita el envío SMTP de avisos de trámites, recordatorios manuales y facturas con PDF adjunto desde la plataforma. Mantener en `false` hasta acordar SMTP con Sistemas. |
| `AVISOS_PUBLIC_BASE_URL` | `""` en producción (`http://127.0.0.1:8000` con `DEBUG=true`) | URL HTTPS sin barra final | URL base para enlaces internos incluidos en correos de avisos y seguimiento de eventos. |
| `GASTOS_RECORDATORIO_MANUAL_COOLDOWN_HORAS` | `24` | Entero `1..168` | Horas mínimas de espera entre recordatorios manuales enviados desde el detalle de un mismo gasto. |
| `EVENTO_SEGUIMIENTO_TTL_DIAS` | `30` | Entero `1..365` | Días de vigencia del enlace privado temporal enviado a participantes de eventos públicos sin cuenta. |
| `GASTOS_RENDICION_DIAS_GRACIA`, `GASTOS_RENDICION_ULTIMOS_DIAS_MES`, `GASTOS_RENDICION_DIA_MES_SIGUIENTE`, `GASTOS_RENDICION_RECORDATORIO_DIAS` | `15`, `7`, `15`, `3` | Enteros (`1..365`, `1..28`, `1..28`, `1..30`) | Valores iniciales de respaldo para plazos de rendición de Gastos; una vez en operación, Administración los ajusta desde **Configuración → Parámetros y bloqueos** (cada pago preserva sus plazos congelados). |
| `XUBIO_ENABLED` / `XUBIO_EMISION_ENABLED` | `false` / `false` | Booleanos | Activan progresivamente el Carril 2 (API sólo lectura) y el Carril 3 (emisión asistida sin `/solicitarCAE`). En `false`, operan igualmente los carriles manual y Excel/CSV. |
| `XUBIO_CLIENT_ID`, `XUBIO_CLIENT_SECRET`, `XUBIO_EMPRESA_ID`, `XUBIO_CUIT_EMISOR` | `None` | Credenciales OAuth2 y CUIT emisor (11 dígitos) | Custodiar **exclusivamente en `.env.prod` o gestor de secretos fuera de Git**. |
| `XUBIO_PERMITIR_SIN_CAE` | `false` | Booleano | **Obligatoriamente `false` en producción** (exige CAE de 14 dígitos al vincular/conciliar). Usar `true` únicamente en homologación/trial sin ARCA. |
| `XUBIO_MODO_EMISION`, `XUBIO_PUNTO_VENTA_ID`, `XUBIO_DEPOSITO_ID`, `XUBIO_CIRCUITO_CONTABLE_ID`, `XUBIO_ALLOWED_HOSTS`, `XUBIO_MAPEO_*_JSON`, `XUBIO_EXPORT_*` | `comprobante_venta`, `None`, `xubio.com,main.xubio.com`, `{}` | Ver referencia completa | Controlan el endpoint de emisión, punto de venta, allowlist SSRF de `urlPdf` y mapeos de catálogos hacia Xubio. Detalle completo en [`integracion-xubio-sistemas.md`](integracion-xubio-sistemas.md#32-referencia-completa-de-variables-xubio_-cooperadorasettingspy). |

## Alta inicial de Administración

Reemplazá la dirección de ejemplo por el buzón de la persona designada. Usá `--correo-verificado` después de comprobar la titularidad del buzón. Django pide la contraseña de manera interactiva.

```sh
dc exec web python manage.py precargar_centros_costo
dc exec web python manage.py shell -c "from django.contrib.auth import get_user_model; get_user_model().objects.create_user(username='admin_local', email='admin@cooperadora.ejemplo.test')"
dc exec web python manage.py changepassword admin_local
dc exec web python manage.py preparar_cuenta_local --username admin_local --correo-verificado --administrador
```

El comando `precargar_centros_costo` crea de forma idempotente los **34 centros de costo oficiales** de Cooperadora.

Desde la portada, elegí **Iniciar sesión** e ingresá con el correo y la contraseña. En **Gestión → Usuarios** (agrupado en las pestañas **Usuarios**, **Solicitudes de cuenta** y **Permisos**), seleccioná cada cuenta y entrá en **Gestionar perfiles** para asignar cualquiera de los **17 perfiles administrables** —incluido el perfil **Contabilidad** (sólo lectura global en Gastos y Facturación, reportes, históricos y descargas ZIP/PDF sin acciones de modificación)—. Consultá el [Manual del administrador](manual-administrador.md#asignar-perfiles-catálogo-de-17-perfiles) y el [Manual de contabilidad](manual-contabilidad.md).

## Integración con Xubio y ARCA/CAE

La integración con Xubio en **SysCoop** es **opt-in, progresiva y reversible** mediante configuración de entorno (sin migraciones ni cambios de código para subir o bajar de carril):

- **Carril 0 (Referencia manual)** y **Carril 1 (Sólo Excel/CSV + conciliación `Factura.csv`):** operan con `XUBIO_ENABLED=false` y sin credenciales externas.
- **Carril 2 (API sólo lectura):** `XUBIO_ENABLED=true`, `XUBIO_EMISION_ENABLED=false`. Habilita vinculación individual, conciliación masiva vía API y descarga segura server-side del PDF privado (sin persistir `urlPdf`).
- **Carril 3 (API emisión asistida):** `XUBIO_ENABLED=true`, `XUBIO_EMISION_ENABLED=true`. Permite emitir facturas por lote o individualmente (`comprobante_venta` o `facturar`) manteniendo el **bloqueo duro sobre `/solicitarCAE`**.
- **CAE y ARCA:** por diseño de seguridad fiscal, **SysCoop** **no invoca `/solicitarCAE`** ni custodia certificados digitales de ARCA. En producción debe mantenerse `XUBIO_PERMITIR_SIN_CAE=false`: los comprobantes se autorizan en Xubio (donde reside la delegación WebService ante ARCA) y luego se vinculan o concilian con su CAE de 14 dígitos y PDF autorizado.
- **Diagnóstico de sólo lectura antes de activar producción:** ejecutar `dc exec web python manage.py verificar_xubio` (y opcionalmente `--comprobante-id <ID> --probar-pdf`) para validar OAuth2, puntos de venta (`puntoVentaId`, `modoNumeracion`, `factElectronicaConXB`) y descarga de PDF sin realizar escrituras.

Para la configuración completa de variables `XUBIO_*`, matriz de brechas **cuenta trial vs. cuenta real de Cooperadora**, vías de CAE/ARCA y diagnóstico de errores, consultá el [Manual técnico y operativo de integración con Xubio para Sistemas UTN](integracion-xubio-sistemas.md).

## Correo y tareas del host

Configurá el servidor SMTP, el remitente autorizado y las URLs públicas (`LOCAL_PUBLIC_BASE_URL` y `AVISOS_PUBLIC_BASE_URL`). Probá la verificación, recuperación de cuentas y envío de una factura con PDF adjunto con un buzón de prueba.

Si Sistemas confirma el uso de un relay SMTP interno en el puerto 25, reemplazá el bloque SMTP de `.env.prod` con esta variante. Usá el host y el remitente que indique Sistemas y dejá vacías las credenciales.

```dotenv
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=relay.ejemplo.test
EMAIL_PORT=25
EMAIL_USE_TLS=false
EMAIL_HOST_USER=
EMAIL_HOST_PASSWORD=
DEFAULT_FROM_EMAIL=cooperadora@ejemplo.test
```

`AVISOS_EMAIL_ENABLED=false` mantiene desactivados los correos de avisos de trámites, recordatorios manuales y el envío de facturas por correo desde la plataforma hasta que Sistemas y Cooperadora autoricen habilitarlos. [Operación de avisos y correo](avisos-web-gastos.md).

- **Recordatorios de rendición.** Probá primero con `dc exec -T web python manage.py enviar_recordatorios_deuda --dry-run`. Este comando usa SMTP independientemente de `AVISOS_EMAIL_ENABLED`. Una vez autorizados los envíos, podés usar este ejemplo de crontab si la instalación está en `/opt/ps-cooperadora` y el usuario del cron tiene acceso a Docker. Controlá el contador `fallidos` del resumen.

  ```cron
  15 8 * * * docker compose -f /opt/ps-cooperadora/compose.prod.yaml --env-file /opt/ps-cooperadora/.env.prod exec -T web python manage.py enviar_recordatorios_deuda
  ```

- **Reconciliación de adjuntos.** Reservala para una ventana de mantenimiento. Pausá los crons, detené `web` con `dc stop web` y confirmá que no haya otros procesos de la aplicación escribiendo. Ejecutá `dc run --rm --no-deps web python manage.py reconciliar_archivos --aplicacion-detenida`. La opción confirma que ya detuviste las escrituras. Revisá el resultado antes de volver a iniciar `web` y reactivar los crons.
- **Reintentos por ID.** Los comandos `reintentar_aviso_*` recuperan avisos web por ID del hecho correspondiente. `correo_aviso_gasto` y `correo_aviso_facturacion` operan por ID de solicitud. El despacho de correo por lotes sigue en [#164](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/164).

## Entornos de prueba y staging (`poblar_demo_sintetica`)

> [!CAUTION]
> **`poblar_demo_sintetica` es exclusivamente para entornos de prueba, demostración o staging. NUNCA debe ejecutarse en producción.** Con `--limpiar-datos-demo` trunca todas las tablas transaccionales y elimina los archivos físicos documentales del almacenamiento configurado.

Cuando Sistemas o Cooperadora necesiten preparar un entorno efímero de pruebas o capacitación con datos 100 % sintéticos (34 centros de costo, proveedores frecuentes, gastos y facturaciones en todos los estados, eventos públicos, históricos 2024–2025, serie IPC y avisos sin disparar correos SMTP reales):

1. El comando exige `--confirmar` y, si `DJANGO_DEBUG=false` (p. ej. staging), también `--permitir-sin-debug`.
2. Para crear cuentas locales sintéticas (administrador, operario, solicitante y contabilidad), pasá `--crear-cuentas-locales` y definí temporalmente en memoria la variable `DEMO_LOCAL_PASSWORD` (nunca la guardes en Git ni en `.env.prod`).
3. Si el entorno ya tiene cuentas de prueba creadas, el comando las preserva intactas (sin cambiar contraseñas ni datos personales) y podés asociarlas con `--admin`, `--operario`, `--solicitante` y `--contabilidad` (o `--asegurar-perfiles`).

```sh
# Ejemplo exclusivo para entorno de staging/prueba aislado (NUNCA en producción):
DEMO_LOCAL_PASSWORD='<clave-temporal-en-memoria>' \
  dc exec -T -e DEMO_LOCAL_PASSWORD web python manage.py poblar_demo_sintetica \
    --confirmar --permitir-sin-debug --limpiar-datos-demo --crear-cuentas-locales
```

## Resguardo, actualización y rollback

En UTN, los adjuntos usan el volumen privado local (`filesystem`). En staging o entornos efímeros, `DOCUMENT_STORAGE_BACKEND=s3` habilita un bucket privado compatible con S3 configurado con las variables de `.env.prod.example`.

Pausá los crons y las escrituras de la aplicación antes de copiar ambos componentes. En un directorio privado nuevo fuera del checkout, guardá el volcado de PostgreSQL y el contenido de `private_documents` del mismo corte. El ejemplo supone que `/srv/respaldos` ya existe y tiene acceso restringido.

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

Para PostgreSQL externo, coordiná el volcado o la copia con Sistemas durante la misma pausa. Comprobá que ambas copias terminaron correctamente y conservá junto al conjunto el digest y la referencia a la configuración privada. Comprobá el resguardo con el [ensayo de restauración en Linux](#ensayar-la-restauración-en-linux).

Si la ventana era sólo para resguardo, iniciá `web` con `dc up -d --no-deps --wait web` y reactivá los crons cuando el sitio esté disponible.

Para actualizar, prepará el resguardo con la versión en uso. Fijá el nuevo digest en `.env.prod`, ejecutá `dc pull web`, revisá el plan con `dc run --rm --no-deps web python manage.py migrate --plan` y repetí la migración, `check --deploy` y el arranque de la instalación. Verificá por HTTPS el ingreso y el acceso a adjuntos antes de reanudar los crons.

Si hace falta volver atrás y el esquema sigue siendo compatible, recuperá el digest anterior en `.env.prod`, ejecutá `dc pull web` y recreá `web` con `dc up -d --wait web` (agregá `--no-deps` con PostgreSQL externo). Si se necesita recuperar el estado anterior, restaurá juntos el volcado y los archivos de ese corte con las escrituras detenidas. Si ya hubo actividad con la versión nueva, preservá esos datos y acordá su recuperación antes de restaurar.

### Ensayar la restauración en Linux

Usá un destino Linux aislado con PostgreSQL de Compose. Elegí un proyecto Compose nuevo por intento (en el ejemplo, `ps-cooperadora-ensayo-01`). Comprobá con `docker volume ls` que todavía no existan los volúmenes `postgres_data` y `private_documents` con el prefijo de ese proyecto. Reservá un puerto libre distinto del de producción. Mantené los crons del ensayo detenidos y el destino aislado del SMTP de producción.

Para el ensayo, usá `cooperadora.dump` y `private_documents.tar` del mismo corte sintético y el digest de la imagen registrado con ese respaldo. Identificá un gasto del corte y una cuenta local de prueba que pueda consultarlo y descargar su PDF. La cuenta debe tener usuario activo, aprobación y correo verificado. Guardá el SHA-256 del PDF de origen para comprobar la descarga. El ejemplo de adjuntos usa el backend `filesystem`.

Desde un directorio nuevo con los archivos del paquete, abrí una sesión sin variables de otras instalaciones y prepará el entorno privado. `--env-file` controla la interpolación de Compose. `APP_ENV_FILE` señala el archivo del que Compose carga las variables de `web`.

```sh
umask 077
cp .env.prod.example .env.ensayo
chmod 600 .env.ensayo
ensayo() {
    APP_ENV_FILE=.env.ensayo docker compose -p ps-cooperadora-ensayo-01 \
        -f compose.prod.yaml --env-file .env.ensayo "$@"
}
```

En `.env.ensayo`, ajustá los valores siguientes y generá claves de ensayo para Django y PostgreSQL como en la instalación. Fijá `APP_IMAGE_TAG` al tag con el digest del resguardo. Configurá el dominio y certificado de ensayo en el proxy HTTPS, con `proxy_pass http://127.0.0.1:18000;` y las cabeceras del ejemplo de Nginx. El backend de correo `dummy` descarta los envíos. `DATABASE_URL` tiene prioridad sobre `POSTGRES_*` en Django. Dejala vacía para usar la base de Compose.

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

Reemplazá `resguardo` por la ruta privada del corte. Antes de restaurar la base vacía, el bloque exige que `DATABASE_URL` esté vacía y verifica el host, el puerto y la base de Django. Extrae los adjuntos en el volumen de `web` con el usuario `appuser` de la imagen.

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

Para dar el ensayo por válido, ingresá por HTTPS con la cuenta local sintética, abrí el gasto y descargá su PDF desde la aplicación. Calculá la huella con `sha256sum /ruta/al/pdf-descargado` y confirmá que coincide con la del PDF de origen. Registrá el corte, el digest y el resultado de las comprobaciones. Al terminar, detené el proyecto con `ensayo stop`.

**PostgreSQL administrado.** Coordiná con Sistemas la provisión de una base vacía y aislada, el rol y los permisos de destino, y la restauración del mismo corte con un `pg_restore` compatible o con la copia del proveedor. Omití el arranque y la restauración de `db` de Compose. Configurá `DATABASE_URL` con el host, puerto y base de ensayo y mantené la política TLS acordada (por ejemplo, `sslmode=verify-full`) en ambos clientes. Si requiere una CA propia, hacela accesible al cliente de restauración y montala en `web` en modo de sólo lectura. Configurá `sslrootcert` con la ruta visible para cada cliente. Comprobá el destino y las opciones TLS efectivas de Django con los valores del ensayo y retomá el bloque desde la restauración de adjuntos.

El [registro histórico de I2](entrega-y-recuperacion-i2.md#ensayar-copia-y-restauración-de-la-muestra) documenta el ensayo de aquella versión.

## Opciones de identidad

- **Camino 1 · Cuentas locales disponibles.** Las personas solicitan una cuenta desde la portada o reciben una invitación, verifican su correo y esperan la aprobación de Cooperadora. Administración asigna cualquiera de los **17 perfiles administrables** desde **Usuarios → Gestionar perfiles** (incluido **Contabilidad**).
- **Camino 2 · Integración opcional con Sysadmin.** Depende de confirmar la interfaz y la prueba de identidad con Sistemas. Mantené `SYSADMIN_IDENTITY_ENABLED=false` en el despliegue. La autorización operativa sigue a cargo de Cooperadora. [Simulación local](simulacion-sysadmin.md) · [Contrato preparatorio](../contracts/identidad-sysadmin.md) · [#79](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/79).

## Checklist de traspaso a Sistemas UTN

Confirmá cada punto con Sistemas UTN FRRe y Asociación Cooperadora antes de habilitar el acceso productivo:

- [ ] **Dominio, TLS y proxy inverso:** DNS apuntando al host, certificado HTTPS vigente, cabeceras `Host`/`X-Forwarded-For`/`X-Forwarded-Proto`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS` y `DJANGO_BEHIND_PROXY=true`, pasando `manage.py check --deploy --fail-level WARNING`.
- [ ] **Secretos y base de datos:** `.env.prod` con permisos `0600` fuera de Git, claves aleatorias únicas para Django y PostgreSQL, `POSTGRES_DISABLE_SERVER_SIDE_CURSORS=true` si hay pooler, y `manage.py migrate --noinput` aplicado.
- [ ] **SMTP institucional y correos:** servidor SMTP o relay puerto 25 acordado, `DEFAULT_FROM_EMAIL`, `LOCAL_PUBLIC_BASE_URL` y `AVISOS_PUBLIC_BASE_URL` en HTTPS, prueba real de verificación/recuperación de cuenta, decisión acordada para activar `AVISOS_EMAIL_ENABLED` y cron diario de `enviar_recordatorios_deuda` verificado primero con `--dry-run`.
- [ ] **Respaldos y recuperación:** esquema periódico de copia sincronizada de PostgreSQL + `private_documents` fuera del repositorio, con al menos un ensayo de restauración validado mediante `sha256sum` de un PDF descargado.
- [ ] **Alta inicial, catálogos y perfiles:** ejecutado `precargar_centros_costo` (34 centros oficiales), creada la cuenta inicial de Administración con `preparar_cuenta_local`, revisados los **17 perfiles** (incluido **Contabilidad** para auditoría/lectura contable) y confirmado que `poblar_demo_sintetica` **no** se corre en producción.
- [ ] **Integración Xubio (cuenta real vs. trial) y CAE/ARCA:** definidas credenciales OAuth2 reales y `XUBIO_CUIT_EMISOR` fuera de Git, `XUBIO_PERMITIR_SIN_CAE=false`, ejecutado `python manage.py verificar_xubio`, confirmada la condición fiscal real (Factura `C` / Exento vs. RI), mapeos JSON de productos/centros de costo y la vía acordada para emisión y solicitud de CAE ante ARCA según [`integracion-xubio-sistemas.md`](integracion-xubio-sistemas.md).
- [ ] **Identidad:** `LOCAL_IDENTITY_ENABLED=true` y `SYSADMIN_IDENTITY_ENABLED=false` hasta confirmación formal del contrato institucional.
