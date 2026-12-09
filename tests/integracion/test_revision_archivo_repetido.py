"""Alcance del aviso por bytes idénticos en la revisión documental de Gastos."""

import re
from datetime import date

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from documentos.c01 import ProveedorDocumentalGastos
from documentos.models import Documento, RevisionDocumento
from documentos.revision import revisar
from documentos.services import incorporar
from gastos.models import EstadoSolicitud
from gastos.payments import registrar_pago_externo
from gastos.services import cerrar_solicitud_gasto
from identidad.services import actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import asegurar_cuenta_local
from tests.soporte_pagos import pdf_comprobante

CONTENIDO = b"%PDF-1.7\nRespaldo sintetico\n%%EOF"
DISTINTO = b"%PDF-1.7\nOtro respaldo sintetico\n%%EOF"
AVISO = 'id="aviso-archivo-repetido"'
TITULO_AVISO = "Archivo idéntico en otro gasto"


def _aportar(
    actor,
    solicitud,
    nombre,
    *,
    tipo=Documento.Tipo.FACTURA_PROVEEDOR,
    procedencia=Documento.Procedencia.SOLICITANTE,
    contenido=CONTENIDO,
    reemplaza=None,
    circuito="gastos",
):
    return incorporar(
        actor=actor,
        referencia=f"{circuito}:{solicitud.pk}",
        archivo=SimpleUploadedFile(nombre, contenido, "application/pdf"),
        tipo=tipo,
        procedencia=procedencia,
        reemplaza_id=reemplaza.pk if reemplaza else None,
    )


def _url_revision(documento):
    return reverse("documentos:revision", args=[documento.pk])


def _cliente(usuario, *, revisor=False, csrf=False):
    if revisor:
        usuario.groups.add(Group.objects.get_or_create(name="demo_documentos_revision")[0])
    cliente = Client(enforce_csrf_checks=csrf)
    cliente.force_login(usuario)
    return cliente


def _sin_aviso(respuesta):
    assert respuesta.status_code == 200
    html = respuesta.content.decode()
    assert AVISO not in html
    assert TITULO_AVISO not in html
    assert not respuesta.context.get("solicitudes_con_archivo_identico")
    assert not respuesta.context.get("hay_mas_coincidencias")


@pytest.fixture
def archivo_en_revision(escenario_comun):
    e = escenario_comun
    e.documento = _aportar(e.actor_a, e.gasto, "respaldo-actual.pdf")
    return e


def _cerrar_con_factura(staff, solicitud, factura):
    staff.groups.add(Group.objects.get_or_create(name="demo_gastos_cierre")[0])
    actor = actor_para_usuario(staff)
    pago = registrar_pago_externo(
        actor=actor,
        solicitud_id=solicitud.pk,
        monto_bruto="10.00",
        fecha_pago=date(2026, 11, 15),
        referencia_documental=str(factura.referencia_version),
        comprobante_bancario=pdf_comprobante(),
        document_provider=ProveedorDocumentalGastos(),
    )
    for documento in (factura, pago.comprobante_bancario):
        revisar(
            actor=actor,
            documento_id=documento.pk,
            resultado=RevisionDocumento.Resultado.ACEPTADO,
            motivo="",
            revision_esperada=0,
        )
    cerrar_solicitud_gasto(
        actor=actor, solicitud_id=solicitud.pk, expected_version=solicitud.version
    )


@pytest.mark.django_db(transaction=True)
def test_aviso_deduplica_gastos_ordena_limita_y_permite_aceptar(archivo_en_revision):
    e = archivo_en_revision
    cliente = _cliente(e.staff, revisor=True, csrf=True)
    gastos = [
        crear_gasto_sintetico(solicitante=e.b, estado=EstadoSolicitud.ACEPTADA) for _ in range(4)
    ]
    # Incorporar en el orden inverso diferencia el número del gasto del ID del archivo.
    tipos = (
        Documento.Tipo.FACTURA_PROVEEDOR,
        Documento.Tipo.TICKET_NO_FISCAL,
        Documento.Tipo.PRESUPUESTO_PROFORMA,
    )
    coincidencias = [
        _aportar(e.actor_b, gasto, f"coincidencia-{indice}.pdf", tipo=tipo)
        for indice, (gasto, tipo) in enumerate(zip(reversed(gastos[1:]), tipos, strict=True))
    ]
    coincidencias.append(_aportar(e.actor_b, gastos[-1], "otro-en-el-mismo-gasto.pdf"))
    _cerrar_con_factura(e.staff, gastos[-1], coincidencias[0])

    url = _url_revision(e.documento)
    esperados = tuple(gasto.pk for gasto in reversed(gastos[1:]))
    justo_tres = cliente.get(url)
    assert justo_tres.status_code == 200
    assert justo_tres.context["solicitudes_con_archivo_identico"] == esperados
    assert justo_tres.context["hay_mas_coincidencias"] is False
    assert "Hay más coincidencias visibles" not in justo_tres.content.decode()

    coincidencias.append(_aportar(e.actor_b, gastos[0], "cuarto-gasto.pdf"))
    assert all(doc.sha256 == e.documento.sha256 for doc in coincidencias)
    respuesta = cliente.get(url)
    assert respuesta.status_code == 200
    html = respuesta.content.decode()
    assert AVISO in html and TITULO_AVISO in html
    assert "Hay más coincidencias visibles" in html
    assert respuesta.context["solicitudes_con_archivo_identico"] == esperados
    assert respuesta.context["hay_mas_coincidencias"] is True

    enlaces = re.findall(r"<a\b[^>]+>", html)
    for pk in esperados:
        destino = reverse("gastos:detalle", args=[pk])
        (enlace,) = [tag for tag in enlaces if f'href="{destino}"' in tag]
        assert 'target="_blank"' in enlace
        assert re.search(r'\brel="[^"]*\bnoopener\b[^"]*"', enlace)
    destino_omitido = reverse("gastos:detalle", args=[gastos[0].pk])
    assert f'href="{destino_omitido}"' not in html
    assert e.documento.sha256 not in html
    assert all(doc.nombre_original not in html for doc in coincidencias)
    _sin_aviso(cliente.get(_url_revision(coincidencias[0])))

    datos = {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": 0}
    assert cliente.post(url, datos).status_code == 403
    datos["csrfmiddlewaretoken"] = cliente.cookies["csrftoken"].value
    assert cliente.post(url, datos).status_code == 302
    assert e.documento.revisiones.get().resultado == RevisionDocumento.Resultado.ACEPTADO


def test_aviso_excluye_otros_tipos_reemplazos_y_la_misma_solicitud(archivo_en_revision):
    e = archivo_en_revision
    cliente = _cliente(e.staff, revisor=True)
    otro = crear_gasto_sintetico(solicitante=e.b)
    mismo_nombre = _aportar(e.actor_b, otro, e.documento.nombre_original, contenido=DISTINTO)
    assert mismo_nombre.sha256 != e.documento.sha256
    _aportar(e.actor_a, e.gasto, "otro-archivo-de-esta-solicitud.pdf")

    anterior = _aportar(e.actor_b, otro, "version-anterior.pdf")
    vigente = _aportar(
        e.actor_staff,
        otro,
        "version-nueva.pdf",
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
        reemplaza=anterior,
        contenido=DISTINTO,
    )
    _aportar(e.actor_b, otro, "anexo.pdf", tipo=Documento.Tipo.ANEXO_SOLICITUD)
    atp = _aportar(
        e.actor_staff,
        otro,
        "atp.pdf",
        tipo=Documento.Tipo.CONSTANCIA_RETENCION_ATP,
        procedencia=Documento.Procedencia.EXTERNO_ATP,
    )
    pago = _aportar(
        e.actor_staff,
        otro,
        "pago.pdf",
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
    )
    cobro = _aportar(
        e.actor_b,
        e.factura,
        "facturacion.pdf",
        tipo=Documento.Tipo.COMPROBANTE_COBRO,
        circuito="facturacion",
    )
    _sin_aviso(cliente.get(_url_revision(e.documento)))
    for excluido in (anterior, atp, pago, cobro):
        _sin_aviso(cliente.get(_url_revision(excluido)))
    assert anterior.sha256 == e.documento.sha256 != vigente.sha256


def test_aviso_aplica_visibilidad_del_revisor_por_solicitud(archivo_en_revision):
    e = archivo_en_revision
    cliente = _cliente(e.a, revisor=True)
    visible = crear_gasto_sintetico(solicitante=e.a)
    _aportar(e.actor_a, visible, "documento-visible.pdf")
    reservados = [
        _aportar(
            e.actor_b,
            crear_gasto_sintetico(solicitante=e.b),
            f"documento-reservado-{indice}.pdf",
        )
        for indice in range(3)
    ]

    respuesta = cliente.get(_url_revision(e.documento))
    assert respuesta.status_code == 200
    html = respuesta.content.decode()
    assert AVISO in html and TITULO_AVISO in html
    assert respuesta.context["solicitudes_con_archivo_identico"] == (visible.pk,)
    assert respuesta.context["hay_mas_coincidencias"] is False
    assert "Hay más coincidencias visibles" not in html
    for reservado in reservados:
        destino_oculto = reverse("gastos:detalle", args=[reservado.solicitud_gasto_id])
        assert f'href="{destino_oculto}"' not in html
        assert reservado.nombre_original not in html
    assert cliente.get(_url_revision(reservados[0])).status_code == 404


@pytest.mark.django_db(transaction=True)
def test_lectura_de_adjuntos_o_metadatos_no_habilita_el_aviso(archivo_en_revision):
    e = archivo_en_revision
    otro = crear_gasto_sintetico(solicitante=e.b)
    _aportar(e.actor_b, otro, "documento-coincidente.pdf")
    revision_url = _url_revision(e.documento)
    _sin_aviso(_cliente(e.staff).get(revision_url))

    lector = get_user_model().objects.create_user(username="lector_adjuntos_sin_revision")
    asegurar_cuenta_local(lector)
    lector.groups.add(Group.objects.get_or_create(name="demo_lectura")[0])
    cliente = _cliente(lector)
    archivo = cliente.get(reverse("documentos:archivo", args=[e.documento.pk]))
    assert archivo.status_code == 200
    archivo.close()
    denegado = cliente.get(revision_url)
    assert denegado.status_code == 403
    assert AVISO.encode() not in denegado.content
    assert TITULO_AVISO.encode() not in denegado.content
