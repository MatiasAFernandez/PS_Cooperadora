"""Comando de diagnóstico de sólo lectura para verificar Xubio API 1.1 (#251)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from facturacion.integraciones.xubio import XubioClienteLectura, XubioError
from facturacion.integraciones.xubio_normalizacion import (
    PuntoVentaXubio,
    extraer_cuit_raw,
    normalizar_cliente,
    normalizar_comprobante_venta,
    normalizar_punto_venta,
)


def _extraer_id_entero_positivo(datos: Mapping[str, Any], claves: tuple[str, ...]) -> int | None:
    for clave in claves:
        valor = datos.get(clave)
        if isinstance(valor, bool) or valor is None:
            continue
        if isinstance(valor, int) and valor >= 1:
            return valor
        if isinstance(valor, str) and valor.strip().isdigit():
            entero = int(valor.strip())
            if entero >= 1:
                return entero
    return None


def _etiqueta_bool(valor: bool | None) -> str:
    if valor is None:
        return "desconocido"
    return "si" if valor else "no"


class Command(BaseCommand):
    help = (
        "Verifica en modo sólo lectura OAuth2, catálogos y, opcionalmente, "
        "un comprobante de venta y su PDF en Xubio API 1.1 sin imprimir secretos."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--comprobante-id",
            type=int,
            default=None,
            help="ID técnico (transaccionid) de un comprobante de venta para normalizar.",
        )
        parser.add_argument(
            "--probar-pdf",
            action="store_true",
            help="Descarga y valida el PDF del comprobante indicado con --comprobante-id.",
        )

    def crear_cliente(self) -> Any:
        return XubioClienteLectura()

    def handle(self, *args, **options):
        comprobante_id = options["comprobante_id"]
        probar_pdf = bool(options["probar_pdf"])

        if probar_pdf and comprobante_id is None:
            raise CommandError("La opción --probar-pdf requiere indicar --comprobante-id <ID>.")
        if comprobante_id is not None and comprobante_id < 1:
            raise CommandError("--comprobante-id debe ser un entero positivo.")

        try:
            cliente = self.crear_cliente()
            auth = cliente.autenticar()
            self.stdout.write(
                f"OAuth2 OK: token_type={auth.token_type} expires_in={auth.expires_in}s"
            )

            puntos_venta_raw = cliente.listar_puntos_venta()
            productos_raw = cliente.listar_productos_venta()
            monedas_raw = cliente.listar_monedas()
            categorias_raw = cliente.listar_categorias_fiscales()
            centros_costo_raw = cliente.listar_centros_costo()

            puntos_venta = [normalizar_punto_venta(item) for item in puntos_venta_raw]
            self.stdout.write(
                "Catálogos (sólo lectura): "
                f"puntos_venta={len(puntos_venta)}, "
                f"productos_venta={len(productos_raw)}, "
                f"monedas={len(monedas_raw)}, "
                f"categorias_fiscales={len(categorias_raw)}, "
                f"centros_costo={len(centros_costo_raw)}"
            )
            if puntos_venta:
                self.stdout.write("Puntos de venta:")
                for pv in puntos_venta:
                    self.stdout.write(
                        f"  - id={pv.punto_venta_id} nombre={pv.nombre} "
                        f"codigo={pv.codigo or '-'} "
                        f"modoNumeracion={pv.modo_numeracion or '-'} "
                        f"factElectronicaConXB={_etiqueta_bool(pv.facturacion_electronica_xubio)}"
                    )
            else:
                self.stdout.write("Puntos de venta: (ninguno)")

            if comprobante_id is not None:
                self._verificar_comprobante(
                    cliente=cliente,
                    comprobante_id=comprobante_id,
                    puntos_venta=puntos_venta,
                    probar_pdf=probar_pdf,
                )
        except XubioError as exc:
            raise CommandError(f"[{exc.codigo}] {exc.mensaje}") from exc

    def _verificar_comprobante(
        self,
        *,
        cliente: Any,
        comprobante_id: int,
        puntos_venta: list[PuntoVentaXubio],
        probar_pdf: bool,
    ) -> None:
        comprobante_raw = cliente.obtener_comprobante_venta(comprobante_id)

        cliente_norm = None
        raw_cliente = comprobante_raw.get("cliente")
        if isinstance(raw_cliente, Mapping):
            cuit_actual = extraer_cuit_raw(raw_cliente)
            tiene_cuit = isinstance(cuit_actual, str) and bool(cuit_actual.strip())
            if not tiene_cuit:
                cli_id = _extraer_id_entero_positivo(
                    raw_cliente, ("cliente_id", "clienteId", "ID", "id")
                )
                if cli_id is not None:
                    cliente_norm = normalizar_cliente(cliente.obtener_cliente(cli_id))

        pv_match: PuntoVentaXubio | None = None
        raw_pv = comprobante_raw.get("puntoVenta")
        if isinstance(raw_pv, Mapping):
            pv_id = _extraer_id_entero_positivo(raw_pv, ("puntoVentaId", "ID", "id"))
            if pv_id is not None:
                pv_match = next(
                    (pv for pv in puntos_venta if pv.punto_venta_id == pv_id),
                    None,
                )

        config = getattr(cliente, "config", None)
        candidato = normalizar_comprobante_venta(
            comprobante_raw,
            cliente=cliente_norm,
            punto_venta=pv_match,
            empresa_xubio_id=getattr(config, "empresa_id", None),
            cuit_emisor=getattr(config, "cuit_emisor", None),
        )
        self.stdout.write(
            "Comprobante normalizado: "
            f"transaccion_id={candidato.transaccion_id} "
            f"tipo={candidato.tipo} "
            f"numero={candidato.numero_documento} "
            f"fecha={candidato.fecha_emision.isoformat()} "
            f"importe={candidato.importe} {candidato.moneda_codigo} "
            f"cuit_receptor={candidato.cuit_receptor_xubio or 'sin CUIT'} "
            f"cae={candidato.cae or 'ausente'} "
            f"factElectronicaConXB={_etiqueta_bool(candidato.punto_venta_electronico)}"
        )

        if probar_pdf:
            pdf = cliente.descargar_pdf_comprobante(comprobante_id)
            self.stdout.write(
                "PDF descargado OK: "
                f"tamano_bytes={pdf.tamano_bytes} "
                f"sha256_prefijo={pdf.sha256[:16]} "
                f"content_type={pdf.content_type}"
            )
