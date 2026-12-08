"""Envía recordatorios idempotentes de rendición documental (factura definitiva pendiente)."""

from datetime import date

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from gastos.recordatorios_deuda import ejecutar_recordatorios_deuda


class Command(BaseCommand):
    help = (
        "Envía recordatorios de rendición documental por correo a titulares con compras directas "
        "pagadas próximas a vencer o vencidas (idempotente por solicitud y hito)."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Simula la ejecución sin enviar correos ni persistir registros.",
        )
        parser.add_argument(
            "--dias-antes",
            type=int,
            default=None,
            help=(
                "Días de anticipación previos al vencimiento "
                f"(por defecto: GASTOS_RENDICION_RECORDATORIO_DIAS="
                f"{getattr(settings, 'GASTOS_RENDICION_RECORDATORIO_DIAS', 3)})."
            ),
        )
        parser.add_argument(
            "--fecha",
            type=str,
            default="",
            help="Fecha de referencia ISO (YYYY-MM-DD) para pruebas o ensayos locales.",
        )

    def handle(self, *args, **options) -> None:
        dias_antes = options["dias_antes"]
        if dias_antes is not None and dias_antes < 1:
            raise CommandError("--dias-antes debe ser un entero mayor o igual a 1.")

        fecha_ref = None
        if options["fecha"]:
            try:
                fecha_ref = date.fromisoformat(options["fecha"].strip())
            except ValueError as exc:
                raise CommandError("--fecha debe tener formato YYYY-MM-DD.") from exc

        resumen = ejecutar_recordatorios_deuda(
            dias_anticipacion=dias_antes,
            fecha_referencia=fecha_ref,
            dry_run=bool(options["dry_run"]),
        )
        etiqueta = "[SIMULACIÓN] " if resumen.dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{etiqueta}Recordatorios de deuda ({resumen.fecha_referencia.isoformat()}, "
                f"ventana {resumen.dias_anticipacion}d): "
                f"evaluados={resumen.evaluados}, candidatos={resumen.candidatos}, "
                f"enviados={resumen.enviados}, ya_enviados={resumen.omitidos_ya_enviados}, "
                f"sin_correo={resumen.sin_correo}, fallidos={resumen.fallidos}."
            )
        )
