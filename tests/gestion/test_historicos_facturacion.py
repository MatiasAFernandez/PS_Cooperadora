import csv
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO, StringIO
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from openpyxl import Workbook

from comunes.models import TramiteBase
from facturacion.importacion_historica import ENCABEZADOS, analizar_archivo, confirmar_lote
from facturacion.models import ComprobanteExterno, SolicitudFacturacion
from facturacion.models_cobros import CobroExterno
from facturacion.models_historicos import RegistroFacturacionHistorica
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from gastos import importacion_historica as historicos_gastos
from gastos.models_historicos import LoteImportacionHistorica
from gestion import previa_historica
from gestion.reportes import reporte_facturacion

pytestmark = pytest.mark.django_db


def _respuesta(fecha, importe="1.234,50", correo="equipo@example.invalid"):
    return [
        fecha, correo, "Sí", "Solicitante sintético", "20999999990", "Cliente sintético",
        "Consumidor Final", "destino@example.invalid", "Servicio sintético", importe,
        "Análisis", "GISTAQ", "Mercado Pago", "", "", "00001", "https://example.invalid/a",
    ]


def _csv(filas, *, encabezados=None):
    contenido = StringIO()
    escritor = csv.writer(contenido, delimiter=";")
    escritor.writerow(ENCABEZADOS.values() if encabezados is None else encabezados)
    escritor.writerows(filas)
    return SimpleUploadedFile("facturacion.csv", contenido.getvalue().encode("utf-8-sig"))


def test_csv_y_xlsx_conservan_la_fecha_y_distinguen_envios_del_mismo_dia(administrador):
    csv_original = _csv([_respuesta("31/03/2024 08:15:00")])
    confirmar_lote(analizar_archivo(csv_original), administrador.user)

    libro = Workbook()
    libro.active.append(list(ENCABEZADOS.values()))
    libro.active.append(_respuesta(datetime(2024, 3, 31, 8, 15), 1234.50))
    libro.active.append(_respuesta(datetime(2024, 3, 31, 8, 16), 1234.50))
    hoja_vacia = libro.create_sheet("Sin respuestas")
    hoja_vacia.append(list(ENCABEZADOS.values()))
    contenido = BytesIO()
    libro.save(contenido)
    plan = analizar_archivo(SimpleUploadedFile("facturacion.xlsx", contenido.getvalue()))
    assert (len(plan["filas"]), plan["duplicadas"]) == (1, 1)
    lote = confirmar_lote(plan, administrador.user)
    assert lote.fecha_minima == lote.fecha_maxima == date(2024, 3, 31)
    assert lote.registros_facturacion.get().importe_solicitado == Decimal("1234.50")
    with pytest.raises(ValidationError, match="Ya se importaron"):
        confirmar_lote(plan, administrador.user)


def test_valida_orden_y_fecha_de_presentacion_sin_leer_fecha_de_pago():
    encabezados = list(ENCABEZADOS.values())
    encabezados[0], encabezados[-3] = encabezados[-3], encabezados[0]
    with pytest.raises(ValidationError, match="El orden de las columnas"):
        analizar_archivo(_csv([_respuesta("2024-04-01")], encabezados=encabezados))
    sin_fecha = _respuesta("", correo="correo mal escrito")
    sin_fecha[-3] = "02/04/2024"
    valida = _respuesta("01/04/2024", correo="correo mal escrito")
    plan = analizar_archivo(_csv([sin_fecha, valida]))
    assert plan["con_error"] == 1
    assert "Marca temporal inválida" in plan["errores"][0]
    assert [fila["fecha"] for fila in plan["filas"]] == ["2024-04-01"]
    assert plan["filas"][0]["correo"] == ""


@pytest.mark.django_db(transaction=True)
def test_importacion_por_configuracion_lotes_y_reporte(
    administrador, escenario, datos, monkeypatch, tmp_path,
):
    monkeypatch.setattr(previa_historica, "_storage", lambda: FileSystemStorage(location=tmp_path))
    fecha_operativa = datetime.fromisoformat("2024-04-04T12:00:00-03:00")
    with patch("facturacion.workflow.timezone.now", return_value=fecha_operativa):
        actor = escenario.actores["a"]
        presentar_solicitud_facturacion(
            actor=actor, datos=datos, token_presentacion=emitir_token(actor)
        )
    modelos = (SolicitudFacturacion, TramiteBase, ComprobanteExterno, CobroExterno)
    antes = [modelo.objects.count() for modelo in modelos]
    lote_gastos = historicos_gastos.confirmar_lote(
        historicos_gastos.analizar_archivo(
            SimpleUploadedFile("gastos.csv", b"Fecha,Importe\n2024-04-01,250.00\n")
        ),
        administrador.user,
    )
    url_facturacion = reverse("gestion:configuracion_historicos_facturacion")
    url_gastos = reverse("gestion:configuracion_historicos")
    cliente = Client(enforce_csrf_checks=True)
    cliente.force_login(administrador.user)
    inicio = cliente.get(url_facturacion)
    assert inicio.status_code == 200
    assert 'aria-current="page">Facturación histórica' in inicio.content.decode()
    assert list(inicio.context["encabezados_facturacion"]) == list(ENCABEZADOS.values())
    assert not list(inicio.context["lotes"])
    assert "Importar gastos históricos" in cliente.get(url_gastos).content.decode()
    csrf = cliente.cookies["csrftoken"].value

    previa = cliente.post(url_facturacion, {
        "accion": "previsualizar", "csrfmiddlewaretoken": csrf,
        "archivo": _csv([_respuesta("2024-04-01", "200,00"), _respuesta("2024-04-02", "-10")]),
    })
    assert previa.status_code == 200
    assert previa.context["previa"]["validas"] == 1
    assert previa.context["previa"]["con_error"] == 1
    assert "equipo@example.invalid" not in previa.content.decode()
    assert not RegistroFacturacionHistorica.objects.exists()
    confirmacion = {
        "accion": "confirmar", "token": previa.context["token"], "csrfmiddlewaretoken": csrf,
    }
    assert cliente.post(url_gastos, confirmacion).status_code == 400
    assert cliente.post(url_facturacion, confirmacion).url == url_facturacion
    assert cliente.post(url_facturacion, confirmacion).status_code == 400
    assert [modelo.objects.count() for modelo in modelos] == antes
    lote = LoteImportacionHistorica.objects.get(circuito="FACTURACION")
    assert list(cliente.get(url_gastos).context["lotes"]) == [lote_gastos]
    assert list(cliente.get(url_facturacion).context["lotes"]) == [lote]
    assert lote.registros_facturacion.get().correo_solicitante == "equipo@example.invalid"

    reporte_url = reverse("gestion:reporte_facturacion")
    seguimiento = cliente.get(reporte_url, {"anio": 2024, "trimestre": 2})
    assert seguimiento.status_code == 200
    reporte = seguimiento.context["reporte"]
    assert (reporte["cantidad"], reporte["cantidad_historica"]) == (2, 1)
    assert reporte["solicitado"] == Decimal("300.25")
    assert reporte["periodos"][0]["solicitado"] == Decimal("300.25")
    assert reporte["neto"] == reporte["confirmado"] == reporte["facturas"] == 0
    assert reporte["pendientes_operador"][0]["cantidad"] == 1
    assert "Incluye 1 solicitud histórica" in seguimiento.content.decode()
    assert reporte_facturacion(2024, trimestre=1)["cantidad_historica"] == 0

    estado_facturacion = reverse("gestion:estado_lote_historico_facturacion", args=[lote.pk])
    estado_gastos = reverse("gestion:estado_lote_historico", args=[lote.pk])
    accion = {"accion": "anular", "csrfmiddlewaretoken": csrf}
    assert cliente.post(estado_facturacion, {"accion": "anular"}).status_code == 403
    assert cliente.post(estado_gastos, accion).status_code == 404
    assert cliente.post(estado_facturacion, accion).url == url_facturacion
    assert reporte_facturacion(2024)["cantidad_historica"] == 0
    assert cliente.post(estado_facturacion, dict(accion, accion="reactivar")).url == url_facturacion
    assert reporte_facturacion(2024)["cantidad_historica"] == 1

    cliente.force_login(escenario.usuarios["a"])
    assert cliente.get(url_facturacion).status_code == 403
    assert cliente.get(reporte_url, {"anio": 2024}).status_code == 403
