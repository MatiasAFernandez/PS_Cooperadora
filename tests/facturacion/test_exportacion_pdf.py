"""Regresión de la ficha PDF con un detalle más alto que una página."""

import re
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from reportlab import rl_config

from facturacion.exportacion import generar_pdf


def test_pdf_divide_la_fila_del_detalle_y_numera_cada_pagina(datos, monkeypatch):
    inicio = "Inicio <b>insumo</b> & control"
    fin = "Fin <i>servicio</i> &amp; literal"
    renglones = [f"Renglón de prueba {numero}" for numero in range(1, 81)]
    campos = datos | {
        "detalle_factura": "\n".join([inicio, *renglones, fin]),
        "importe_factura": Decimal(datos["importe_factura"]),
    }
    solicitud = SimpleNamespace(
        **campos,
        pk=123,
        numero_solicitante=7,
        correo_solicitante="solicitante@example.invalid",
        version_concurrencia=1,
        estado_seguimiento="Presentada",
        fecha_presentacion=datetime(2026, 12, 9, 12, tzinfo=UTC),
        fecha_operacion_declarada=None,
        numero_operacion_declarado="",
        importe_operacion_declarado=None,
    )

    # La ficha usa un flujo de contenido por página. Sin comprimir se puede leer el texto.
    monkeypatch.setattr(rl_config, "pageCompression", 0)
    pdf = generar_pdf(solicitud)

    assert pdf.startswith(b"%PDF-")
    flujos = re.findall(rb"^stream\r?\n(.*?)^endstream\b", pdf, re.MULTILINE | re.DOTALL)
    assert len(flujos) == len(re.findall(rb"/Type /Page\b", pdf))
    assert len(flujos) > 1

    # ReportLab puede repartir una línea de texto entre varios operadores Tj.
    textos_por_pagina = [re.findall(rb"\(((?:\\.|[^\\()])*)\) Tj\b", flujo) for flujo in flujos]
    assert inicio.encode("ascii") in b"".join(textos_por_pagina[0])
    assert any(fin.encode("ascii") in b"".join(textos) for textos in textos_por_pagina[1:])

    # ReportLab escribe los caracteres de Helvetica fuera de ASCII con escapes octales.
    pie = rb"SysCoop \267 Solicitud 7 \267 No es comprobante fiscal \267 P\341gina %d"
    for numero, textos in enumerate(textos_por_pagina, start=1):
        assert pie % numero in textos
