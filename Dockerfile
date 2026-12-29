ARG PYTHON_BASE_IMAGE=python:3.11-slim
FROM ${PYTHON_BASE_IMAGE}

LABEL org.opencontainers.image.source="https://github.com/MatiasAFernandez/PS_Cooperadora" \
      org.opencontainers.image.description="SysCoop — Sistema de Gestión de la Asociación Cooperadora UTN FRRe"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DJANGO_DEBUG=false

WORKDIR /app

# CI cambia esta revisión en cada intento para consultar los parches de Debian.
ARG APT_CACHE_REVISION
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && adduser --disabled-password --gecos "" appuser

COPY requirements/base.txt requirements/prod.txt ./requirements/
RUN pip install --upgrade pip \
    && pip install -r requirements/prod.txt \
    && pip uninstall -y setuptools wheel pip \
    && rm -rf /usr/local/lib/python3.11/ensurepip/_bundled

COPY manage.py ./
COPY avisos/ ./avisos/
COPY comunes/ ./comunes/
COPY cooperadora/ ./cooperadora/
COPY documentos/ ./documentos/
COPY facturacion/ ./facturacion/
COPY gastos/ ./gastos/
COPY gestion/ ./gestion/
COPY identidad/ ./identidad/
COPY static/ ./static/
COPY templates/ ./templates/

RUN mkdir -p /app/private_documents /app/staticfiles \
    && DJANGO_DEBUG=false \
       DJANGO_SECRET_KEY=build-only-static-key-0123456789abcdefghijklmnopqrstuvwxyz \
       POSTGRES_PASSWORD=build-only-unused-password \
       python manage.py collectstatic --noinput \
    && chown -R appuser:appuser /app/private_documents /app/staticfiles

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import http.client, os, sys; port = int(os.environ.get('PORT', '8000')); host = (os.environ.get('DJANGO_ALLOWED_HOSTS', 'localhost').split(',')[0].strip() or 'localhost'); conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3); conn.request('GET', '/', headers={'Host': host, 'X-Forwarded-Proto': 'https'}); resp = conn.getresponse(); sys.exit(0 if resp.status < 500 else 1)"

CMD ["sh", "-c", "exec gunicorn cooperadora.wsgi:application --bind 0.0.0.0:${PORT:-8000} --workers ${GUNICORN_WORKERS:-2} --timeout ${GUNICORN_TIMEOUT:-60} --forwarded-allow-ips=\"${GUNICORN_FORWARDED_ALLOW_IPS:-127.0.0.1}\""]
