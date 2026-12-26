"""Comando de gestión para poblar un entorno demo/staging con casos sintéticos completos."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from gestion.demo_sintetica import (
    PASSWORD_ENV_DEFAULT,
    OpcionesPoblamientoDemo,
    ResumenPoblamientoDemo,
    poblar_demo_sintetica,
)


class Command(BaseCommand):
    """Puebla la base con casos sintéticos completos preservando cuentas y configuración."""

    help = (
        "Puebla un entorno de demostración o staging con casos sintéticos completos de Gastos, "
        "Facturación, Eventos, Históricos, IPC y Avisos, preservando cuentas y configuración."
    )

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--confirmar",
            action="store_true",
            default=False,
            help="Confirma explícitamente la ejecución del poblamiento sintético.",
        )
        parser.add_argument(
            "--permitir-sin-debug",
            action="store_true",
            default=False,
            help="Autoriza ejecutar el comando cuando DJANGO_DEBUG=False (p. ej. staging Render).",
        )
        parser.add_argument(
            "--limpiar-datos-demo",
            action="store_true",
            default=False,
            help=(
                "Trunca únicamente tablas transaccionales (sin CASCADE) y borra archivos "
                "documentales previos preservando cuentas, permisos y configuración."
            ),
        )
        parser.add_argument(
            "--asegurar-perfiles",
            action="store_true",
            default=False,
            help=(
                "Agrega los grupos faltantes del rol a cuentas existentes sin quitar grupos "
                "ajenos ni modificar contraseñas ni datos personales."
            ),
        )
        parser.add_argument(
            "--crear-cuentas-locales",
            action="store_true",
            default=False,
            help=(
                "Crea cuentas locales sintéticas aprobadas para los roles no resueltos, "
                "tomando la contraseña únicamente de la variable indicada por --password-env."
            ),
        )
        parser.add_argument(
            "--password-env",
            type=str,
            default=PASSWORD_ENV_DEFAULT,
            help=(
                "Nombre de la variable de entorno con la contraseña inicial para "
                f"--crear-cuentas-locales (por defecto: {PASSWORD_ENV_DEFAULT})."
            ),
        )
        parser.add_argument(
            "--admin",
            type=str,
            default=None,
            help="Correo o username de la cuenta existente de Administrador (o DEMO_CUENTA_ADMIN).",
        )
        parser.add_argument(
            "--operario",
            type=str,
            default=None,
            help="Correo o username de la cuenta existente de Operario (o DEMO_CUENTA_OPERARIO).",
        )
        parser.add_argument(
            "--solicitante",
            type=str,
            default=None,
            help=(
                "Correo o username de la cuenta existente de Solicitante "
                "(o DEMO_CUENTA_SOLICITANTE)."
            ),
        )
        parser.add_argument(
            "--contabilidad",
            type=str,
            default=None,
            help=(
                "Correo o username de la cuenta existente de Contabilidad "
                "(o DEMO_CUENTA_CONTABILIDAD)."
            ),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        opciones = OpcionesPoblamientoDemo(
            confirmar=bool(options["confirmar"]),
            permitir_sin_debug=bool(options["permitir_sin_debug"]),
            limpiar_datos_demo=bool(options["limpiar_datos_demo"]),
            asegurar_perfiles=bool(options["asegurar_perfiles"]),
            crear_cuentas_locales=bool(options["crear_cuentas_locales"]),
            password_env=str(options["password_env"] or PASSWORD_ENV_DEFAULT),
            admin=options["admin"],
            operario=options["operario"],
            solicitante=options["solicitante"],
            contabilidad=options["contabilidad"],
        )
        resumen = poblar_demo_sintetica(opciones)
        self._imprimir_resumen(resumen)

    def _imprimir_resumen(self, resumen: ResumenPoblamientoDemo) -> None:
        self.stdout.write(self.style.SUCCESS("Poblamiento sintético completado exitosamente."))
        self.stdout.write("")
        self.stdout.write("Cuentas asociadas por rol:")
        for rol in ("admin", "operario", "solicitante", "contabilidad"):
            info = resumen.cuentas_principales[rol]
            estado = "creada" if info.creada else "preservada"
            extra = (
                f" | grupos agregados: {', '.join(info.grupos_agregados)}"
                if info.grupos_agregados and not info.creada
                else ""
            )
            self.stdout.write(
                f"  - {rol:<13}: {info.user.username} <{info.cuenta.email}> ({estado}{extra})"
            )
        self.stdout.write(
            f"  - secundarias  : {resumen.secundarias_creadas} creadas, "
            f"{resumen.secundarias_existentes} existentes"
        )
        self.stdout.write("")
        self.stdout.write("Resumen de datos sintéticos:")
        if resumen.archivos_eliminados:
            self.stdout.write(
                f"  - Limpieza previa : {resumen.archivos_eliminados} archivo(s) eliminado(s)"
            )
        estado_bancarios = "creados" if resumen.datos_bancarios_creados else "preservados"
        self.stdout.write(
            f"  - Catálogos       : Centros de costo ({resumen.centros_costo_creados} creados, "
            f"{resumen.centros_costo_existentes} existentes), "
            f"Proveedores frecuentes ({resumen.proveedores_creados} creados, "
            f"{resumen.proveedores_existentes} existentes), "
            f"Bancarios solicitante ({estado_bancarios})"
        )
        self.stdout.write(
            f"  - Gastos          : {resumen.gastos_creados} solicitudes "
            f"({resumen.gastos_pagados} pagadas, {resumen.gastos_cerrados} cerradas, "
            f"{resumen.gastos_subsanaciones} subsanación, "
            f"{resumen.gastos_recordatorios_manuales} recordatorio manual)"
        )
        self.stdout.write(
            f"  - Facturación     : {resumen.facturacion_creadas} solicitudes "
            f"({resumen.facturacion_comprobantes} comprobantes, "
            f"{resumen.facturacion_cobros} cobros, "
            f"{resumen.facturacion_envios} envíos, "
            f"{resumen.facturacion_confirmaciones} confirmación, "
            f"{resumen.facturacion_enlaces_eventos} enlaces de evento)"
        )
        self.stdout.write(f"  - Eventos públicos: {resumen.eventos_creados} eventos")
        self.stdout.write(
            f"  - Históricos e IPC: {resumen.historico_gastos_registros} gastos históricos, "
            f"{resumen.historico_facturacion_registros} facturación histórica, "
            f"{resumen.ipc_meses} meses de IPC"
        )
        self.stdout.write(
            f"  - Documentos PDF  : {resumen.documentos_totales} versiones almacenadas"
        )
        self.stdout.write(
            f"  - Avisos internos : Operario ({resumen.avisos_operario_leidos} leídos / "
            f"{resumen.avisos_operario_no_leidos} no leídos), "
            f"Solicitante ({resumen.avisos_solicitante_leidos} leídos / "
            f"{resumen.avisos_solicitante_no_leidos} no leídos) | "
            f"IntencionCorreo pendientes: {resumen.intenciones_correo_pendientes}"
        )
