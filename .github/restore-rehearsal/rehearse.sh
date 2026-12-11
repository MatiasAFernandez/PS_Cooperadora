#!/usr/bin/env bash
set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != true || "${RUNNER_OS:-}" != Linux ]]; then
    printf '%s\n' 'Este ensayo requiere un runner Linux de GitHub Actions.' >&2
    exit 1
fi

umask 077
scratch=$(mktemp -d "$RUNNER_TEMP/cooperadora-restore.XXXXXXXX")
prefix=cooperadora-164-"$GITHUB_RUN_ID"-"$GITHUB_RUN_ATTEMPT"
origen="$prefix-origen"
destino="$prefix-destino"
proxy="$prefix-proxy"
https_url=https://127.0.0.1:18443

compose() {
    local proyecto=$1
    shift
    local env_file="$scratch/$proyecto.env"
    APP_ENV_FILE="$env_file" docker compose -f compose.prod.yaml \
        -p "$proyecto" --env-file "$env_file" "$@"
}

cleanup() {
    docker rm -f "$proxy" >/dev/null 2>&1 || true
    compose "$destino" down -v --remove-orphans >/dev/null 2>&1 || true
    compose "$origen" down -v --remove-orphans >/dev/null 2>&1 || true
    rm -rf -- "$scratch"
}
trap 'rm -rf -- "$scratch"' EXIT

preparar_env() {
    local proyecto=$1 nombre_db=$2 puerto=$3 django_key db_password
    django_key=$(openssl rand -hex 36)
    db_password=$(openssl rand -hex 24)
    cat > "$scratch/$proyecto.env" <<EOF
APP_IMAGE_TAG=$APP_IMAGE_TAG
APP_BIND_PORT=$puerto
DATABASE_URL=
POSTGRES_DB=$nombre_db
POSTGRES_USER=cooperadora_ensayo
POSTGRES_PASSWORD=$db_password
POSTGRES_HOST=db
POSTGRES_PORT=5432
DJANGO_DEBUG=false
DJANGO_SECRET_KEY=$django_key
DJANGO_ALLOWED_HOSTS=127.0.0.1
DJANGO_CSRF_TRUSTED_ORIGINS=$https_url
DJANGO_BEHIND_PROXY=true
DJANGO_SECURE_SSL_REDIRECT=true
DOCUMENT_STORAGE_BACKEND=filesystem
DOCUMENT_STORAGE_ROOT=/app/private_documents
GASTOS_PAYMENT_DOCUMENT_PROVIDER=documentos.c01.ProveedorDocumentalGastos
LOCAL_IDENTITY_ENABLED=true
LOCAL_PUBLIC_BASE_URL=$https_url
AVISOS_PUBLIC_BASE_URL=$https_url
SYSADMIN_IDENTITY_ENABLED=false
AVISOS_EMAIL_ENABLED=false
EMAIL_BACKEND=django.core.mail.backends.dummy.EmailBackend
EOF
}

comprobar_base() {
    local proyecto=$1 nombre_db=$2
    compose "$proyecto" run --rm --no-deps -T -e "REHEARSAL_DB=$nombre_db" web python - <<'PY'
import os

from django.conf import settings


if os.environ.get("DATABASE_URL", "").strip():
    raise SystemExit("DATABASE_URL debe estar vacía para el ensayo con PostgreSQL de Compose.")

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cooperadora.settings")
db = settings.DATABASES["default"]
destino = (db["HOST"], db["PORT"], db["NAME"])
if destino != ("db", "5432", os.environ["REHEARSAL_DB"]):
    raise SystemExit("Django no apunta a la base aislada de este proyecto Compose.")
PY
}

preparar_proxy() {
    local tls="$scratch/tls"
    mkdir "$tls"
    cat > "$tls/ca.ext" <<'EOF'
[req]
distinguished_name = dn
[dn]
[ca_ext]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
EOF
    openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
        -config "$tls/ca.ext" -extensions ca_ext \
        -subj '/CN=CA del ensayo de restauracion' -keyout "$tls/ca.key" \
        -out "$tls/ca.pem" >/dev/null 2>&1
    openssl req -new -newkey rsa:2048 -nodes \
        -subj '/CN=127.0.0.1' -keyout "$tls/web.key" -out "$tls/web.csr" >/dev/null 2>&1
    cat > "$tls/web.ext" <<'EOF'
[server_ext]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:127.0.0.1
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
EOF
    openssl x509 -req -days 1 -in "$tls/web.csr" -CA "$tls/ca.pem" -CAkey "$tls/ca.key" \
        -CAcreateserial -extfile "$tls/web.ext" -extensions server_ext -out "$tls/web.pem"
    mkdir "$scratch/nginx"
    cat > "$scratch/nginx/ensayo.conf" <<'EOF'
server {
    listen 127.0.0.1:18443 ssl;
    server_name 127.0.0.1;
    ssl_certificate /ensayo/web.pem;
    ssl_certificate_key /ensayo/web.key;
    location / {
        proxy_pass http://127.0.0.1:18000;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
EOF
    docker run --detach --name "$proxy" --network host \
        --mount "type=bind,source=$scratch/nginx,target=/etc/nginx/conf.d,readonly" \
        --mount "type=bind,source=$tls,target=/ensayo,readonly" nginx:1.28-alpine
    curl --silent --show-error --fail --cacert "$tls/ca.pem" --noproxy '*' \
        --retry 8 --retry-connrefused --retry-delay 2 --max-time 5 \
        "$https_url/cuentas/acceso/" --output /dev/null
}

preparar_env "$origen" cooperadora_origen 18001
preparar_env "$destino" cooperadora_ensayo 18000
for proyecto in "$origen" "$destino"; do
    for volumen in postgres_data private_documents; do
        if docker volume inspect "$proyecto"_"$volumen" >/dev/null 2>&1; then
            printf '%s\n' 'El proyecto de ensayo ya tiene volúmenes.' >&2
            exit 1
        fi
    done
    compose "$proyecto" config --quiet
    contenedores=$(compose "$proyecto" ps --all --quiet)
    if [[ -n "$contenedores" ]]; then
        printf '%s\n' 'El proyecto de ensayo ya tiene contenedores.' >&2
        exit 1
    fi
done
if docker container inspect "$proxy" >/dev/null 2>&1; then
    printf '%s\n' 'El nombre del proxy de ensayo ya está en uso.' >&2
    exit 1
fi
trap cleanup EXIT

printf '%s\n' 'Preparar el origen sintético.'
compose "$origen" pull
comprobar_base "$origen" cooperadora_origen
compose "$origen" up -d --wait --wait-timeout 90 db
compose "$origen" run --rm --no-deps -T web python manage.py migrate --noinput
REHEARSAL_PASSWORD=$(openssl rand -hex 24)
export REHEARSAL_PASSWORD
compose "$origen" run --rm --no-deps -T -e REHEARSAL_PASSWORD web python - \
    < .github/restore-rehearsal/seed.py > "$scratch/manifiesto.json"
compose "$origen" stop web
compose "$origen" exec -T db sh -c \
    'exec pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$scratch/cooperadora.dump"
compose "$origen" run --rm --no-deps -T web tar -C /app/private_documents -cf - . \
    > "$scratch/private_documents.tar"

printf '%s\n' 'Restaurar el corte en el destino aislado.'
comprobar_base "$destino" cooperadora_ensayo
compose "$destino" up -d --wait --wait-timeout 90 db
compose "$destino" exec -T db sh -c \
    'exec pg_restore --single-transaction --no-owner --no-privileges -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    < "$scratch/cooperadora.dump"
compose "$destino" run --rm --no-deps -T web tar -C /app/private_documents --no-same-owner -xf - \
    < "$scratch/private_documents.tar"
compose "$destino" run --rm --no-deps -T web python manage.py migrate --check
compose "$destino" run --rm --no-deps -T web \
    python manage.py check --deploy --fail-level WARNING
compose "$destino" up -d --no-deps --wait --wait-timeout 90 web
preparar_proxy

{
    printf '### Ensayo de restauración #164\n\n'
    printf -- '- Imagen de aplicación: %s\n' "$APP_IMAGE_TAG"
    printf '%s\n' '- Restauración en PostgreSQL 17, adjuntos y comprobaciones de Django: OK.'
    python3 .github/restore-rehearsal/verify_https.py "$scratch/manifiesto.json" "$scratch/tls/ca.pem"
} | tee -a "$GITHUB_STEP_SUMMARY"
