"""Almacenamiento privado y reconciliación con S3 en memoria."""

import json
from io import BytesIO, StringIO

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from django.contrib.auth.models import Group
from django.core.exceptions import ImproperlyConfigured, SuspiciousFileOperation
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.http import FileResponse
from django.urls import reverse

from documentos.models import Documento
from documentos.operaciones import RegistroEscrituras, operacion_documental
from documentos.services import AlmacenamientoNoDisponible, almacenamiento, incorporar
from documentos.storage import AlmacenamientoPrivadoS3
from identidad.services import actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import activar_identidad_local, asegurar_cuenta_local

BUCKET = "documentos-privados"
PREFIJO = "staging/cooperadora"
RUTA = "documentos/" + "a" * 32
PDF = b"%PDF-1.7\nArchivo sintetico\n%%EOF"


def _error_s3(codigo, operacion):
    return ClientError({"Error": {"Code": codigo, "Message": "detalle privado"}}, operacion)


class ClienteS3EnMemoria:
    def __init__(self):
        self.objetos = {}
        self.escrituras = []
        self.errores = {}
        self.cuerpo = None

    def _verificar(self, operacion):
        if operacion in self.errores:
            raise self.errores[operacion]

    def put_object(self, **parametros):
        self._verificar("PutObject")
        self.escrituras.append(parametros)
        self.objetos[parametros["Bucket"], parametros["Key"]] = parametros["Body"]

    def get_object(self, *, Bucket, Key):
        self._verificar("GetObject")
        if (Bucket, Key) not in self.objetos:
            raise _error_s3("NoSuchKey", "GetObject")
        self.cuerpo = BytesIO(self.objetos[Bucket, Key])
        return {"Body": self.cuerpo}

    def head_object(self, *, Bucket, Key):
        self._verificar("HeadObject")
        if (Bucket, Key) not in self.objetos:
            raise _error_s3("404", "HeadObject")

    def delete_object(self, *, Bucket, Key):
        self._verificar("DeleteObject")
        self.objetos.pop((Bucket, Key), None)

    def get_paginator(self, nombre):
        assert nombre == "list_objects_v2"
        return self

    def paginate(self, *, Bucket, Prefix):
        for bucket, clave in self.objetos:
            if bucket == Bucket and clave.startswith(Prefix):
                yield {"Contents": [{"Key": clave}]}
        yield {}


@pytest.fixture
def cliente_s3():
    return ClienteS3EnMemoria()


def _storage(cliente, prefijo=""):
    return AlmacenamientoPrivadoS3(
        bucket=BUCKET,
        region="auto",
        access_key_id="clave-sintetica",
        secret_access_key="secreto-sintetico",
        prefix=prefijo,
        client=cliente,
    )


@pytest.fixture
def configuracion_s3(settings):
    settings.DEBUG = False
    settings.DOCUMENT_STORAGE_BACKEND = "s3"
    settings.DOCUMENT_STORAGE_S3_BUCKET = BUCKET
    settings.DOCUMENT_STORAGE_S3_ENDPOINT_URL = "https://objetos.example.test"
    settings.DOCUMENT_STORAGE_S3_REGION = "auto"
    settings.DOCUMENT_STORAGE_S3_ACCESS_KEY_ID = "clave-sintetica"
    settings.DOCUMENT_STORAGE_S3_SECRET_ACCESS_KEY = "secreto-sintetico"
    settings.DOCUMENT_STORAGE_S3_PREFIX = PREFIJO
    return settings


def test_el_backend_predeterminado_es_filesystem_y_exige_una_ruta_privada(settings, tmp_path):
    del settings.DOCUMENT_STORAGE_BACKEND
    settings.STATIC_ROOT = tmp_path / "static"
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "privado"
    storage = almacenamiento()
    assert isinstance(storage, FileSystemStorage)
    assert storage.location == str(settings.DOCUMENT_STORAGE_ROOT.resolve())

    settings.DOCUMENT_STORAGE_ROOT = settings.STATIC_ROOT / "documentos"
    with pytest.raises(ImproperlyConfigured, match="STATIC_ROOT"):
        almacenamiento()


@pytest.mark.parametrize(
    ("opcion", "valor"),
    [
        ("DOCUMENT_STORAGE_BACKEND", "otro"),
        ("DOCUMENT_STORAGE_S3_BUCKET", None),
        ("DOCUMENT_STORAGE_S3_ACCESS_KEY_ID", None),
        ("DOCUMENT_STORAGE_S3_SECRET_ACCESS_KEY", None),
        ("DOCUMENT_STORAGE_S3_ENDPOINT_URL", "http://objetos.example.test"),
        ("DOCUMENT_STORAGE_S3_ENDPOINT_URL", "https:///sin-host"),
        ("DOCUMENT_STORAGE_S3_ENDPOINT_URL", "https://[host-invalido"),
        ("DOCUMENT_STORAGE_S3_PREFIX", "staging/../cooperadora"),
        ("DOCUMENT_STORAGE_S3_PREFIX", r"staging\cooperadora"),
    ],
)
def test_configuracion_invalida_falla_al_construir(configuracion_s3, opcion, valor):
    setattr(configuracion_s3, opcion, valor)
    with pytest.raises(ImproperlyConfigured, match=opcion):
        almacenamiento()


@pytest.mark.parametrize("endpoint", [None, "https://objetos.example.test", "http://s3.test"])
def test_cliente_diferido_con_configuracion_s3(configuracion_s3, cliente_s3, monkeypatch, endpoint):
    configuracion_s3.DOCUMENT_STORAGE_S3_ENDPOINT_URL = endpoint
    configuracion_s3.DEBUG = endpoint == "http://s3.test"
    llamadas = []

    def crear_cliente(servicio, **parametros):
        llamadas.append((servicio, parametros))
        return cliente_s3

    monkeypatch.setattr("documentos.storage.boto3.client", crear_cliente)
    storage = almacenamiento()
    assert storage.identidad_almacenamiento() == ("s3", endpoint or "", BUCKET, PREFIJO)
    assert not llamadas
    assert not storage.exists(RUTA)
    assert not storage.exists(RUTA)

    [(servicio, parametros)] = llamadas
    assert servicio == "s3"
    assert parametros["endpoint_url"] == endpoint
    assert parametros["region_name"] == "auto"
    assert parametros["aws_access_key_id"] == "clave-sintetica"
    assert parametros["aws_secret_access_key"] == "secreto-sintetico"
    config = parametros["config"]
    assert config.s3 == ({"addressing_style": "path"} if endpoint else None)
    assert config.signature_version == "s3v4"
    assert config.connect_timeout == 5
    assert config.read_timeout == 15
    assert config.retries == {"max_attempts": 2}
    assert config.request_checksum_calculation == "when_required"
    assert config.response_checksum_validation == "when_required"
    assert config.ignore_configured_endpoint_urls


@pytest.mark.parametrize("prefijo", ["", PREFIJO])
def test_ciclo_de_archivo_privado_usa_claves_logicas(cliente_s3, prefijo):
    storage = _storage(cliente_s3, prefijo)
    clave = f"{prefijo}/{RUTA}" if prefijo else RUTA
    assert not storage.exists(RUTA)
    assert storage.save(RUTA, ContentFile(PDF)) == RUTA
    assert storage.exists(RUTA)
    assert cliente_s3.objetos == {(BUCKET, clave): PDF}
    assert cliente_s3.escrituras == [{
        "Bucket": BUCKET, "Key": clave, "Body": PDF,
        "ContentType": "application/octet-stream",
    }]

    with storage.open(RUTA, "rb") as archivo:
        assert archivo.name == RUTA
        assert archivo.read() == PDF
    assert cliente_s3.cuerpo.closed
    with pytest.raises(ValueError, match="rb"):
        storage.open(RUTA, "r")
    for metodo in (storage.url, storage.path):
        with pytest.raises(NotImplementedError, match="Almacenamiento privado"):
            metodo(RUTA)

    storage.delete(RUTA)
    storage.delete(RUTA)
    assert not storage.exists(RUTA)


def test_guardar_elige_otra_clave_posix_si_el_nombre_ya_existe(cliente_s3):
    storage = _storage(cliente_s3)
    storage.save(RUTA, ContentFile(PDF))
    alternativo = storage.save(RUTA, ContentFile(b"otra version"))
    assert alternativo.startswith("documentos/")
    assert alternativo != RUTA
    assert cliente_s3.objetos[BUCKET, RUTA] == PDF
    assert cliente_s3.objetos[BUCKET, alternativo] == b"otra version"


@pytest.mark.parametrize(
    "nombre",
    ["", "/documentos/a", "documentos/../a", r"documentos\a", "publico/a", ".operaciones/a.json"],
)
def test_rechaza_claves_invalidas_en_las_operaciones_publicas(cliente_s3, nombre):
    storage = _storage(cliente_s3)
    with pytest.raises(SuspiciousFileOperation):
        storage.save(nombre, ContentFile(PDF))
    for metodo in (storage.open, storage.exists, storage.delete):
        with pytest.raises(SuspiciousFileOperation):
            metodo(nombre)


@pytest.mark.parametrize(
    ("metodo", "operacion"),
    [
        ("save", "PutObject"),
        ("open", "GetObject"),
        ("exists", "HeadObject"),
        ("delete", "DeleteObject"),
    ],
)
@pytest.mark.parametrize("tipo_error", ["servidor", "conexion"])
def test_traduce_fallos_de_s3_a_oserror(cliente_s3, metodo, operacion, tipo_error):
    storage = _storage(cliente_s3)
    cliente_s3.errores[operacion] = (
        _error_s3("500", operacion)
        if tipo_error == "servidor"
        else EndpointConnectionError(endpoint_url="https://detalle-privado.test")
    )
    argumentos = (RUTA, ContentFile(PDF)) if metodo == "save" else (RUTA,)
    with pytest.raises(OSError, match="objeto S3") as exc:
        getattr(storage, metodo)(*argumentos)
    assert "privado" not in str(exc.value)


@pytest.mark.parametrize("codigo", ["404", "NoSuchKey", "NotFound"])
def test_exists_devuelve_false_solo_si_no_hay_objeto(cliente_s3, codigo):
    storage = _storage(cliente_s3)
    cliente_s3.errores["HeadObject"] = _error_s3(codigo, "HeadObject")
    assert storage.exists(RUTA) is False


def test_cierra_body_si_falla_la_lectura(cliente_s3, monkeypatch):
    class CuerpoInterrumpido(BytesIO):
        def read(self, *args):
            raise EndpointConnectionError(endpoint_url="https://objetos.example.test")

    cuerpo = CuerpoInterrumpido()
    monkeypatch.setattr(cliente_s3, "get_object", lambda **kwargs: {"Body": cuerpo})
    with pytest.raises(OSError, match="leer"):
        _storage(cliente_s3).open(RUTA)
    assert cuerpo.closed


def test_ciclo_de_manifiestos_privados_paginados(cliente_s3):
    storage = _storage(cliente_s3, PREFIJO)
    contenido = '{"estado": "pendiente", "rutas": [], "nota": "reconciliación"}'
    storage.guardar_manifiesto("z.json", contenido)
    storage.guardar_manifiesto("a.json", contenido)
    for clave in (
        f"{PREFIJO}/.operaciones/subcarpeta/b.json",
        f"{PREFIJO}/.operaciones/z.tmp",
        ".operaciones/otro-prefijo.json",
    ):
        cliente_s3.objetos[BUCKET, clave] = b""

    assert storage.listar_manifiestos() == ["a.json", "z.json"]
    assert cliente_s3.objetos[BUCKET, f"{PREFIJO}/.operaciones/z.json"] == contenido.encode()
    assert storage.leer_manifiesto("z.json") == contenido
    assert all("ACL" not in parametros for parametros in cliente_s3.escrituras)
    storage.borrar_manifiesto("z.json")
    storage.borrar_manifiesto("z.json")
    assert storage.listar_manifiestos() == ["a.json"]


def test_registro_compara_identidades_s3_y_persiste_nombres_logicos(cliente_s3):
    storage = _storage(cliente_s3, PREFIJO)
    registro = RegistroEscrituras(storage)
    registro.registrar(_storage(cliente_s3, PREFIJO), RUTA)
    with pytest.raises(RuntimeError, match="almacenamiento cambió"):
        registro.registrar(_storage(cliente_s3, "otro/prefijo"), RUTA)

    [nombre] = storage.listar_manifiestos()
    assert json.loads(storage.leer_manifiesto(nombre)) == {"estado": "activa", "rutas": [RUTA]}
    registro.terminar()
    assert storage.listar_manifiestos() == []


@pytest.fixture
def backend_s3(configuracion_s3, cliente_s3, monkeypatch):
    monkeypatch.setattr("documentos.storage.boto3.client", lambda *args, **kwargs: cliente_s3)
    return cliente_s3


@pytest.fixture
def adjunto_gasto(settings, client, django_user_model):
    activar_identidad_local(settings)
    usuario = django_user_model.objects.create_user(username="solicitante_s3")
    asegurar_cuenta_local(usuario)
    for grupo in ("demo_solicitante", "demo_documentos_aporte", "demo_documentos_descarga"):
        usuario.groups.add(Group.objects.get_or_create(name=grupo)[0])
    gasto = crear_gasto_sintetico(
        concepto="Gasto de prueba", monto_estimado="1.00", unidad_requirente="Demo",
        solicitante=usuario,
    )
    client.force_login(usuario)
    return {
        "actor": actor_para_usuario(usuario),
        "referencia": f"gastos:{gasto.pk}",
        "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
        "procedencia": Documento.Procedencia.SOLICITANTE,
    }


def _pdf():
    return SimpleUploadedFile("prueba.pdf", PDF, content_type="application/pdf")


@pytest.mark.django_db
def test_incorporacion_y_descarga_privada_con_fallos_s3(backend_s3, adjunto_gasto, client):
    backend_s3.errores["PutObject"] = _error_s3("500", "PutObject")
    with pytest.raises(AlmacenamientoNoDisponible):
        incorporar(**adjunto_gasto, archivo=_pdf())
    assert not Documento.objects.exists()
    assert not backend_s3.objetos

    del backend_s3.errores["PutObject"]
    documento = incorporar(**adjunto_gasto, archivo=_pdf())
    assert documento.archivo.startswith("documentos/")
    assert backend_s3.objetos[BUCKET, f"{PREFIJO}/{documento.archivo}"] == PDF

    url = reverse("documentos:archivo", args=[documento.pk])
    respuesta = client.get(url)
    assert isinstance(respuesta, FileResponse)
    assert respuesta.status_code == 200
    assert respuesta["Cache-Control"] == "private, no-store"
    assert b"".join(respuesta.streaming_content) == PDF

    backend_s3.errores["GetObject"] = _error_s3("500", "GetObject")
    assert client.get(url).status_code == 503


@pytest.mark.django_db(transaction=True)
def test_reconciliar_s3_conserva_referencias_y_borra_huerfanos(backend_s3, adjunto_gasto):
    backend_s3.errores["DeleteObject"] = _error_s3("500", "DeleteObject")
    storage = almacenamiento()
    with operacion_documental() as registro:
        documento = incorporar(**adjunto_gasto, archivo=_pdf(), _escrituras=registro)
        registro.registrar(storage, RUTA)
        storage.save(RUTA, ContentFile(PDF))
    del backend_s3.errores["DeleteObject"]

    [nombre] = storage.listar_manifiestos()
    assert json.loads(storage.leer_manifiesto(nombre)) == {
        "estado": "confirmando", "rutas": [documento.archivo, RUTA],
    }
    assert storage.exists(RUTA)
    call_command("reconciliar_archivos", aplicacion_detenida=True, stdout=StringIO())
    assert not storage.exists(RUTA)
    assert storage.exists(documento.archivo)
    assert Documento.objects.filter(pk=documento.pk, archivo=documento.archivo).exists()
    assert storage.listar_manifiestos() == []
