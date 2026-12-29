"""Ficha PDF de datos de solicitud; no emite comprobantes fiscales."""

from io import BytesIO
from xml.sax.saxutils import escape

from django.http import HttpResponse
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from comunes.templatetags.formato_ars import ars

from .forms import SolicitudFacturacionForm
from .views import FacturacionView


def generar_pdf(solicitud, *, numero_visible=None):
    if numero_visible is None:
        numero_visible = solicitud.numero_solicitante
    salida = BytesIO()
    estilos = getSampleStyleSheet()
    normal = ParagraphStyle("Texto", parent=estilos["BodyText"], fontSize=10, leading=14)
    titulo = ParagraphStyle(
        "Titulo",
        parent=estilos["Heading1"],
        textColor=colors.HexColor("#212529"),
        fontSize=18,
        leading=22,
    )

    def texto(valor):
        return Paragraph(escape(str(valor)).replace("\n", "<br/>"), normal)

    filas = []
    for nombre, campo in SolicitudFacturacionForm.base_fields.items():
        if nombre in {"archivo_comprobante", "retirar_comprobante"}:
            continue
        valor = getattr(solicitud, nombre, None)
        if nombre == "presento_comprobante_pago":
            valor = "Sí" if valor else "No"
        elif nombre == "importe_factura":
            valor = ars(valor)
        elif nombre == "importe_operacion_declarado" and valor not in (None, ""):
            valor = ars(valor)
        elif hasattr(campo, "choices"):
            valor = dict(campo.choices).get(valor, valor)
        elif nombre == "fecha_operacion_declarada" and valor:
            valor = valor.strftime("%d/%m/%Y")
        filas.append(
            [texto(campo.label), texto(valor if valor not in (None, "") else "Sin declarar")]
        )
    filas.insert(1, [texto("Correo del solicitante"), texto(solicitud.correo_solicitante)])
    tabla = Table(filas, colWidths=[58 * mm, 116 * mm], hAlign="LEFT", splitInRow=1)
    tabla.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f8f9fa")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#dee2e6")),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )
    ahora = timezone.localtime()
    contenido = [
        Paragraph("Solicitud para preparar facturación", titulo),
        texto("No es comprobante fiscal"),
        Spacer(1, 5 * mm),
        texto(f"Solicitud {numero_visible} de {solicitud.correo_solicitante}"),
        texto(
            f"Referencia interna facturacion:{solicitud.pk} · "
            f"Versión {solicitud.version_concurrencia}"
        ),
        texto(f"Estado: {solicitud.estado_seguimiento}"),
        texto(
            "Presentada: "
            + timezone.localtime(solicitud.fecha_presentacion).strftime("%d/%m/%Y %H:%M")
        ),
        texto("Exportada: " + ahora.strftime("%d/%m/%Y %H:%M %Z")),
        Spacer(1, 5 * mm),
        tabla,
        Spacer(1, 4 * mm),
        texto(
            "La declaración inicial de pago no acredita ingreso verificado. "
            "Los datos deben revisarse y completarse en el sistema de emisión externo."
        ),
    ]

    def pie(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.drawCentredString(
            A4[0] / 2,
            12 * mm,
            f"SysCoop · Solicitud {numero_visible} · No es comprobante fiscal · "
            f"Página {doc.page}",
        )
        canvas.restoreState()

    SimpleDocTemplate(
        salida,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=22 * mm,
        title=f"SysCoop — Solicitud de facturación {numero_visible}",
    ).build(contenido, onFirstPage=pie, onLaterPages=pie)
    return salida.getvalue()


class ExportarSolicitudPDFView(FacturacionView):
    def get(self, request, numero):
        solicitud = self.objeto(numero)
        numero_visible = solicitud.numero_visible
        respuesta = HttpResponse(
            generar_pdf(solicitud, numero_visible=numero_visible), content_type="application/pdf"
        )
        respuesta["Content-Disposition"] = (
            f'attachment; filename="solicitud-facturacion-{numero_visible}.pdf"'
        )
        respuesta["Cache-Control"] = "private, no-store"
        respuesta["X-Content-Type-Options"] = "nosniff"
        return respuesta
