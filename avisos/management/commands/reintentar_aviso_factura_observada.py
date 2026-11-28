"""Recupera el aviso web de una observación de factura por su revisión."""

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import DatabaseError

from avisos.services import generar_aviso_factura_observada


class Command(BaseCommand):
    help = "Recupera el aviso web de una revisión elegible de factura observada."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("revision_documento_id", type=int)

    def handle(self, *args: Any, revision_documento_id: int, **options: Any) -> None:
        if revision_documento_id <= 0:
            raise CommandError("El identificador de revisión debe ser un entero positivo.")
        try:
            creados = generar_aviso_factura_observada(revision_documento_id)
        except DatabaseError as exc:
            raise CommandError(
                f"Error al recuperar el aviso de la revisión #{revision_documento_id}."
            ) from exc
        self.stdout.write(
            f"Aviso procesado para revisión #{revision_documento_id}: {creados} nuevos."
        )
