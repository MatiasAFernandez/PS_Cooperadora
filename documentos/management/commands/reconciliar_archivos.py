"""Recuperación explícita de operaciones interrumpidas, con la aplicación detenida."""

import json
from pathlib import Path, PurePosixPath

from django.core.management.base import BaseCommand, CommandError

from documentos.operaciones import RegistroEscrituras
from documentos.services import almacenamiento
from documentos.storage import AlmacenamientoPrivadoS3


class Command(BaseCommand):
    help = "Reconcilia manifiestos privados; requiere detener las escrituras de la aplicación."

    def add_arguments(self, parser):
        parser.add_argument("--aplicacion-detenida", action="store_true")

    def handle(self, *args, **options):
        if not options["aplicacion_detenida"]:
            raise CommandError("Detené las escrituras y usá --aplicacion-detenida.")
        storage = almacenamiento()
        if isinstance(storage, AlmacenamientoPrivadoS3):
            try:
                nombres = storage.listar_manifiestos()
            except OSError as exc:
                raise CommandError("No se pudieron listar los manifiestos privados.") from exc
            leer_manifiesto = storage.leer_manifiesto
        else:
            carpeta = Path(storage.location) / ".operaciones"
            nombres = [manifiesto.name for manifiesto in sorted(carpeta.glob("*.json"))]

            def leer_manifiesto(nombre):
                return (carpeta / nombre).read_text(encoding="utf-8")

        for nombre in nombres:
            try:
                contenido = json.loads(leer_manifiesto(nombre))
                rutas = contenido["rutas"]
                if not isinstance(rutas, list):
                    raise ValueError
                for ruta in rutas:
                    if not isinstance(ruta, str):
                        raise ValueError
                    partes = PurePosixPath(ruta).parts
                    if (
                        len(partes) != 2
                        or partes[0] != "documentos"
                        or (partes[1] in {".", ".."} or "\\" in ruta)
                    ):
                        raise ValueError
            except (ValueError, KeyError, OSError) as exc:
                raise CommandError("Manifiesto inválido; requiere revisión privada.") from exc
            registro = RegistroEscrituras(storage, nombre_manifiesto=nombre, rutas=rutas)
            registro.compensar()
        self.stdout.write("Reconciliación finalizada; revisar los errores pendientes del registro.")
