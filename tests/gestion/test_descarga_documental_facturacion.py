import csv
import io
from datetime import date, datetime
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse

from documentos.services import almacenamiento, incorporar
from facturacion import descarga_documental
from facturacion.seguimiento import actualizar_respaldo, diagnostico
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from tests.facturacion.test_cierre import cobro, factura, operador, pdf, resolver

pytestmark = pytest.mark.django_db(transaction=True)


def _presentar(escenario, datos, fecha):
    actor = escenario.actores["a"]
    with patch("facturacion.workflow.timezone.now", return_value=datetime.fromisoformat(fecha)):
        return presentar_solicitud_facturacion(
            actor=actor, datos=datos, token_presentacion=emitir_token(actor),
        )


def _anexo(escenario, solicitud, *, reemplaza_id=None):
    return incorporar(
        actor=escenario.actores["a"], referencia=f"facturacion:{solicitud.pk}",
        archivo=pdf(), tipo="ANEXO_SOLICITUD", procedencia="SOLICITANTE",
        reemplaza_id=reemplaza_id,
    )


def test_zip_respeta_fecha_local_y_exporta_solo_respaldos_vigentes(escenario, datos):
    solicitud = _presentar(escenario, datos, "2026-04-01T01:30:00+00:00")
    fuera = _presentar(escenario, datos, "2026-04-01T03:00:00+00:00")
    anulada = _presentar(escenario, datos, "2026-03-31T12:00:00-03:00")
    _anexo(escenario, fuera)
    _anexo(escenario, anulada)
    resolver(escenario, anulada, accion="anular")
    anexo = _anexo(escenario, solicitud)
    comprobante = factura(escenario, solicitud)
    nota = factura(escenario, solicitud, tipo="NOTA_DEBITO", numero=2, importe="1.50")
    ingreso = cobro(escenario, solicitud, confirmar=False)
    version = actualizar_respaldo(
        actor=operador(escenario), numero=solicitud.pk, clase="comprobante",
        objeto_id=comprobante.pk, archivo=pdf(), motivo="Respaldo legible",
        revision_esperada=diagnostico(solicitud)["revision"],
    )

    cliente = Client(enforce_csrf_checks=True)
    cliente.force_login(escenario.usuarios["o"])
    url = reverse("gestion:descarga_documental_facturacion")
    enlace = f"{url}?desde=2026-01-01&amp;hasta=2026-03-31"
    reporte = cliente.get(reverse("gestion:reporte_facturacion"), {"anio": 2026, "trimestre": 1})
    assert enlace in reporte.content.decode()
    pagina = cliente.get(url, {"desde": "2026-01-01", "hasta": "2026-03-31"})
    assert pagina.context["form"].cleaned_data["hasta"] == date(2026, 3, 31)
    filtros = {"desde": "2026-03-31", "hasta": "2026-03-31"}
    assert cliente.post(url, filtros).status_code == 403
    filtros["csrfmiddlewaretoken"] = cliente.cookies[settings.CSRF_COOKIE_NAME].value
    respuesta = cliente.post(url, filtros)
    assert respuesta.status_code == 200
    assert respuesta["Content-Type"] == "application/zip"
    assert "documentacion_facturacion_2026-03-31_2026-03-31.zip" in respuesta["Content-Disposition"]
    assert "private" in respuesta["Cache-Control"] and "no-store" in respuesta["Cache-Control"]
    assert respuesta["X-Content-Type-Options"] == "nosniff"
    docs = (anexo, version.nuevo, nota.documento, ingreso.documento)
    esperados = {
        f"solicitud_{solicitud.pk}/{doc.tipo.lower()}_{doc.pk}_v{doc.version}.pdf": doc
        for doc in docs
    }
    with ZipFile(io.BytesIO(b"".join(respuesta.streaming_content))) as paquete:
        assert set(paquete.namelist()) == {"indice.csv", *esperados}
        for nombre in esperados:
            assert paquete.read(nombre).startswith(b"%PDF-")
        indice = csv.DictReader(
            io.StringIO(paquete.read("indice.csv").decode("utf-8-sig")), delimiter=";",
        )
        filas = list(indice)
    assert {fila["archivo"] for fila in filas} == esperados.keys()
    assert {fila["fecha_presentacion"] for fila in filas} == {"2026-03-31"}
    assert {fila["solicitud"] for fila in filas} == {str(solicitud.pk)}
    assert {fila["version"] for fila in filas} == {"1", "2"}


def test_acceso_a_zip_exige_consulta_global_y_descarga_documental(escenario):
    url = reverse("gestion:descarga_documental_facturacion")
    filtros = {"desde": "2026-01-01", "hasta": "2026-03-31"}
    cliente = Client()
    assert cliente.get(url).status_code == 302
    for perfil in ("a", "l"):
        cliente.force_login(escenario.usuarios[perfil])
        assert cliente.get(url).status_code == 403
        assert cliente.post(url, filtros).status_code == 403
    reporte = cliente.get(reverse("gestion:reporte_facturacion"))
    assert reporte.status_code == 200
    assert "Documentación (ZIP)" not in reporte.content.decode()


def test_descarga_rechaza_periodos_invalidos_y_vacios(escenario):
    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    url = reverse("gestion:descarga_documental_facturacion")
    invalido = {"desde": "2026-02-01", "hasta": "2026-01-01"}
    assert cliente.get(url, invalido).status_code == 400
    assert cliente.post(url, invalido).status_code == 400
    respuesta = cliente.post(url, {"desde": "2026-01-01", "hasta": "2026-02-01"})
    assert respuesta.status_code == 400
    assert "No hay documentación" in respuesta.context["error_descarga"]


def test_descarga_entrega_un_paquete_completo_o_informa_el_error(escenario, datos, monkeypatch):
    solicitud = _presentar(escenario, datos, "2026-03-12T12:00:00-03:00")
    documento = factura(escenario, solicitud).documento
    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    url = reverse("gestion:descarga_documental_facturacion")
    filtros = {"desde": "2026-03-01", "hasta": "2026-03-31"}
    with monkeypatch.context() as limites:
        limites.setattr(descarga_documental, "MAX_BYTES", 1)
        respuesta = cliente.post(url, filtros)
        assert respuesta.status_code == 400
        assert "supera los 100 MiB" in respuesta.context["error_descarga"]
    almacenamiento().delete(documento.archivo)
    respuesta = cliente.post(url, filtros)
    assert respuesta.status_code == 400
    assert not respuesta.streaming
    assert "No se pudo leer toda la documentación" in respuesta.context["error_descarga"]
