"""Comando idempotente para precargar los 34 centros de costo oficiales de Gastos."""

from django.core.management.base import BaseCommand

from gastos.catalogos_oficiales import precargar_centros_costo_oficiales


class Command(BaseCommand):
    help = "Precarga de forma idempotente los 34 centros de costo oficiales de Cooperadora."

    def handle(self, *args, **options) -> None:
        creados, existentes = precargar_centros_costo_oficiales()
        self.stdout.write(
            self.style.SUCCESS(
                f"Centros de costo oficiales procesados: {creados} creados, "
                f"{existentes} ya existentes."
            )
        )
