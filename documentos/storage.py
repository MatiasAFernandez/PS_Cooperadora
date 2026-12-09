"""Selección del almacenamiento privado y adaptador de objetos S3."""

from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, SuspiciousFileOperation
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage


def _es_nombre_manifiesto(nombre: str) -> bool:
    return (
        nombre.endswith(".json")
        and "\\" not in nombre
        and PurePosixPath(nombre).name == nombre
    )


class AlmacenamientoPrivadoS3(Storage):
    def __init__(
        self, bucket, region, access_key_id, secret_access_key,
        endpoint_url=None, prefix="", client=None,
    ):
        ruta_prefijo = PurePosixPath(prefix)
        if prefix and (
            ruta_prefijo.is_absolute()
            or not ruta_prefijo.parts
            or ruta_prefijo.as_posix() != prefix
            or ".." in prefix
            or "\\" in prefix
        ):
            raise ImproperlyConfigured("DOCUMENT_STORAGE_S3_PREFIX debe ser una ruta relativa.")
        self.bucket = bucket
        self.region = region
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.endpoint_url = endpoint_url
        self.prefix = prefix
        self._client = client

    @property
    def _cliente(self):
        if self._client is None:
            self._client = boto3.client(
                "s3",
                endpoint_url=self.endpoint_url,
                region_name=self.region,
                aws_access_key_id=self.access_key_id,
                aws_secret_access_key=self.secret_access_key,
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"} if self.endpoint_url else None,
                    connect_timeout=5,
                    read_timeout=15,
                    retries={"max_attempts": 2},
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
                    ignore_configured_endpoint_urls=True,
                ),
            )
        return self._client

    def _con_prefijo(self, nombre: str) -> str:
        return f"{self.prefix}/{nombre}" if self.prefix else nombre

    def _clave_documento(self, nombre: str) -> str:
        ruta = PurePosixPath(nombre)
        if (
            len(ruta.parts) != 2
            or ruta.parts[0] != "documentos"
            or ".." in ruta.parts
            or "\\" in nombre
            or ruta.as_posix() != nombre
        ):
            raise SuspiciousFileOperation("Clave documental inválida.")
        return self._con_prefijo(nombre)

    def _clave_manifiesto(self, nombre: str) -> str:
        if not _es_nombre_manifiesto(nombre):
            raise SuspiciousFileOperation("Nombre de manifiesto inválido.")
        return self._con_prefijo(f".operaciones/{nombre}")

    def get_available_name(self, name, max_length=None):
        name = str(name)
        self._clave_documento(name)
        return super().get_available_name(name, max_length=max_length).replace("\\", "/")

    def is_name_available(self, name, max_length=None):
        # Django usa el separador del sistema para generar nombres alternativos.
        return super().is_name_available(name.replace("\\", "/"), max_length=max_length)

    def _leer_objeto(self, clave: str) -> bytes:
        try:
            cuerpo = self._cliente.get_object(Bucket=self.bucket, Key=clave)["Body"]
            try:
                return cuerpo.read()
            finally:
                cuerpo.close()
        except (ClientError, BotoCoreError):
            raise OSError("No se pudo leer el objeto S3.") from None

    def _guardar_objeto(self, clave: str, contenido: bytes, formato: str) -> None:
        try:
            self._cliente.put_object(
                Bucket=self.bucket, Key=clave, Body=contenido, ContentType=formato,
            )
        except (ClientError, BotoCoreError):
            raise OSError("No se pudo guardar el objeto S3.") from None

    def _borrar_objeto(self, clave: str) -> None:
        try:
            self._cliente.delete_object(Bucket=self.bucket, Key=clave)
        except (ClientError, BotoCoreError):
            raise OSError("No se pudo borrar el objeto S3.") from None

    def _open(self, name, mode="rb"):
        if mode != "rb":
            raise ValueError("El almacenamiento privado requiere el modo rb.")
        return ContentFile(self._leer_objeto(self._clave_documento(name)), name=name)

    def _save(self, name, content):
        self._guardar_objeto(
            self._clave_documento(name), content.read(), "application/octet-stream",
        )
        return name

    def delete(self, name):
        self._borrar_objeto(self._clave_documento(name))

    def exists(self, name):
        clave = self._clave_documento(name)
        try:
            self._cliente.head_object(Bucket=self.bucket, Key=clave)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise OSError("No se pudo consultar el objeto S3.") from None
        except BotoCoreError:
            raise OSError("No se pudo consultar el objeto S3.") from None
        return True

    def url(self, name):
        raise NotImplementedError("Almacenamiento privado sin URL ni ruta local.")

    def path(self, name):
        raise NotImplementedError("Almacenamiento privado sin URL ni ruta local.")

    def identidad_almacenamiento(self) -> tuple[str, str, str, str]:
        return ("s3", self.endpoint_url or "", self.bucket, self.prefix)

    def guardar_manifiesto(self, nombre: str, contenido: str) -> None:
        self._guardar_objeto(
            self._clave_manifiesto(nombre), contenido.encode("utf-8"), "application/json",
        )

    def leer_manifiesto(self, nombre: str) -> str:
        return self._leer_objeto(self._clave_manifiesto(nombre)).decode("utf-8")

    def borrar_manifiesto(self, nombre: str) -> None:
        self._borrar_objeto(self._clave_manifiesto(nombre))

    def listar_manifiestos(self) -> list[str]:
        prefijo = self._con_prefijo(".operaciones/")
        nombres = []
        try:
            paginador = self._cliente.get_paginator("list_objects_v2")
            for pagina in paginador.paginate(Bucket=self.bucket, Prefix=prefijo):
                for objeto in pagina.get("Contents", ()):
                    clave = objeto["Key"]
                    nombre = clave.removeprefix(prefijo)
                    if clave.startswith(prefijo) and _es_nombre_manifiesto(nombre):
                        nombres.append(nombre)
        except (ClientError, BotoCoreError):
            raise OSError("No se pudieron listar los manifiestos S3.") from None
        return sorted(nombres)


def construir_almacenamiento() -> Storage:
    backend = getattr(settings, "DOCUMENT_STORAGE_BACKEND", "filesystem")
    if backend == "filesystem":
        raiz = Path(settings.DOCUMENT_STORAGE_ROOT).resolve()
        raiz_estatica = Path(settings.STATIC_ROOT).resolve()
        if raiz == raiz_estatica or raiz_estatica in raiz.parents:
            raise ImproperlyConfigured("DOCUMENT_STORAGE_ROOT no puede estar bajo STATIC_ROOT.")
        return FileSystemStorage(location=raiz, base_url=None)
    if backend != "s3":
        raise ImproperlyConfigured("DOCUMENT_STORAGE_BACKEND debe ser filesystem o s3.")

    bucket = settings.DOCUMENT_STORAGE_S3_BUCKET
    access_key_id = settings.DOCUMENT_STORAGE_S3_ACCESS_KEY_ID
    secret_access_key = settings.DOCUMENT_STORAGE_S3_SECRET_ACCESS_KEY
    if not bucket or not access_key_id or not secret_access_key:
        raise ImproperlyConfigured(
            "S3 requiere DOCUMENT_STORAGE_S3_BUCKET, DOCUMENT_STORAGE_S3_ACCESS_KEY_ID "
            "y DOCUMENT_STORAGE_S3_SECRET_ACCESS_KEY."
        )
    endpoint_url = settings.DOCUMENT_STORAGE_S3_ENDPOINT_URL
    if endpoint_url and not settings.DEBUG:
        try:
            endpoint = urlsplit(endpoint_url)
            endpoint_https = endpoint.scheme == "https" and bool(endpoint.hostname)
        except ValueError:
            endpoint_https = False
        if not endpoint_https:
            raise ImproperlyConfigured("DOCUMENT_STORAGE_S3_ENDPOINT_URL debe usar HTTPS con host.")

    return AlmacenamientoPrivadoS3(
        bucket=bucket,
        region=settings.DOCUMENT_STORAGE_S3_REGION,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        endpoint_url=endpoint_url,
        prefix=settings.DOCUMENT_STORAGE_S3_PREFIX,
    )
