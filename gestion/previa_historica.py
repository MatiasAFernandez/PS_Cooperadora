"""Conserva una vista previa normalizada de corta duración por sesión."""

import hashlib
import json
import logging
import re
from datetime import timedelta
from pathlib import Path
from tempfile import gettempdir
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.utils import timezone

CLAVE_SESION = "previa_importacion_gastos"
VIGENCIA = timedelta(minutes=30)
PATRON = re.compile(r"[a-f0-9]{32}\.json")
logger = logging.getLogger(__name__)


def _storage():
    instancia = hashlib.sha256(settings.SECRET_KEY.encode()).hexdigest()[:24]
    return FileSystemStorage(
        location=Path(gettempdir()) / f"cooperadora-historicos-{instancia}",
        file_permissions_mode=0o600,
        directory_permissions_mode=0o700,
    )


def _vencida(storage, nombre):
    return storage.get_modified_time(nombre) < timezone.now() - VIGENCIA


def guardar_previa(request, plan):
    storage = _storage()
    try:
        _, archivos = storage.listdir("")
    except FileNotFoundError:
        archivos = []
    for nombre in archivos:
        if PATRON.fullmatch(nombre):
            try:
                if _vencida(storage, nombre):
                    storage.delete(nombre)
            except FileNotFoundError:
                continue
    nombre = storage.save(f"{uuid4().hex}.json", ContentFile(json.dumps(plan).encode("utf-8")))
    descartar_previa(request)
    request.session[CLAVE_SESION] = nombre
    return nombre


def leer_previa(request, token):
    nombre = request.session.get(CLAVE_SESION)
    if not nombre or token != nombre:
        raise ValidationError("La vista previa ya no está disponible. Volvé a cargar el archivo.")
    storage = _storage()
    try:
        if not _vencida(storage, nombre):
            with storage.open(nombre, "r") as archivo:
                return json.load(archivo)
        descartar_previa(request)
    except FileNotFoundError:
        request.session.pop(CLAVE_SESION, None)
    raise ValidationError("La vista previa venció. Volvé a cargar el archivo.")


def descartar_previa(request, *, token=None):
    nombre = request.session.get(CLAVE_SESION)
    if nombre and (token is None or token == nombre):
        request.session.pop(CLAVE_SESION)
        try:
            _storage().delete(nombre)
        except OSError:
            logger.warning("La vista previa histórica quedó pendiente de limpieza.")
