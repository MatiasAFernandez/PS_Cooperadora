"""Disparo, recuperación y vigencia del aviso de factura observada."""

from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.mail.backends.locmem import EmailBackend
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from avisos.correo import enviar_correos_solicitud
from avisos.models import Aviso, EstadoIntencionCorreo, IntencionCorreo, PreferenciaAviso, TipoAviso
from avisos.permisos import avisos_autorizados_queryset
from avisos.services import generar_aviso_factura_observada
from documentos.c01 import ProveedorDocumentalGastos
from documentos.models import Documento, RevisionDocumento
from documentos.revision import revisar
from documentos.services import incorporar
from gastos.models import EstadoSolicitud
from gastos.payments import registrar_pago_externo
from identidad.services import actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import activar_identidad_local, asegurar_cuenta_local
from tests.soporte_pagos import pdf_comprobante

pytestmark = pytest.mark.django_db(transaction=True)

TIPO_AVISO = TipoAviso.FACTURA_OBSERVADA_GASTO
MOTIVO = "Detalle interno sintético de la revisión"
BASE_URL = "http://127.0.0.1:8000"


def _usuario(nombre, *grupos):
    usuario = get_user_model().objects.create_user(
        username=nombre, email=f"{nombre}@sintetico.test"
    )
    asegurar_cuenta_local(usuario)
    usuario.groups.add(*(Group.objects.get_or_create(name=grupo)[0] for grupo in grupos))
    return usuario


def _aportar(caso, tipo, nombre, *, reemplaza=None):
    return incorporar(
        actor=actor_para_usuario(caso.titular),
        referencia=f"gastos:{caso.solicitud.pk}",
        archivo=pdf_comprobante(nombre),
        tipo=tipo,
        procedencia=Documento.Procedencia.SOLICITANTE,
        reemplaza_id=reemplaza,
    )


@pytest.fixture
def caso(settings, tmp_path):
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "documentos"
    activar_identidad_local(settings)
    settings.AVISOS_EMAIL_ENABLED = True
    settings.AVISOS_PUBLIC_BASE_URL = BASE_URL
    settings.DEFAULT_FROM_EMAIL = "avisos@sintetico.test"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    titular = _usuario("titular_factura", "gastos_solicitante", "documentos_aporte")
    revisor = _usuario(
        "revisor_factura",
        "gastos_operacion",
        "gastos_pago",
        "documentos_aporte",
        "documentos_metadatos",
        "documentos_revision",
    )
    PreferenciaAviso.objects.create(
        destinatario=revisor, tipo=TipoAviso.RESPALDO_GASTO_INCORPORADO, habilitado=False,
    )
    caso = SimpleNamespace(
        titular=titular,
        revisor=actor_para_usuario(revisor),
        solicitud=crear_gasto_sintetico(solicitante=titular, estado=EstadoSolicitud.ACEPTADA),
    )
    caso.proforma = _aportar(caso, Documento.Tipo.PRESUPUESTO_PROFORMA, "proforma-sintetica.pdf")
    caso.factura = _aportar(caso, Documento.Tipo.FACTURA_PROVEEDOR, "factura-sintetica.pdf")
    return caso


def _pagar(caso):
    with override_settings(AVISOS_EMAIL_ENABLED=False):
        registrar_pago_externo(
            actor=caso.revisor,
            solicitud_id=caso.solicitud.pk,
            monto_bruto="10.00",
            fecha_pago=timezone.localdate(),
            referencia_documental=str(caso.proforma.referencia_version),
            comprobante_bancario=pdf_comprobante(),
            document_provider=ProveedorDocumentalGastos(),
        )


def _revisar(caso, *, documento=None, anterior=0, resultado="OBSERVADO", motivo=MOTIVO):
    return revisar(
        actor=caso.revisor,
        documento_id=(documento or caso.factura).pk,
        resultado=resultado,
        motivo=motivo,
        revision_esperada=anterior,
    )


def _fallo_smtp():
    backend = Mock()
    backend.open.side_effect = OSError("Fallo SMTP sintético")
    return patch("avisos.correo.get_connection", return_value=backend)


def test_aviso_y_correo_salen_despues_del_commit_real(caso, mailoutbox, monkeypatch):
    _pagar(caso)
    enviar = EmailBackend.send_messages
    estados_atomic = []

    def verificar_commit(self, mensajes):
        estados_atomic.append(connection.in_atomic_block)
        aviso = Aviso.objects.get(tipo=TIPO_AVISO)
        assert RevisionDocumento.objects.filter(pk=aviso.revision_documento_id).exists()
        assert IntencionCorreo.objects.filter(aviso=aviso).exists()
        return enviar(self, mensajes)

    monkeypatch.setattr(EmailBackend, "send_messages", verificar_commit)
    with transaction.atomic():
        revision = _revisar(caso)
        assert not Aviso.objects.filter(tipo=TIPO_AVISO).exists()
        assert not mailoutbox

    aviso = Aviso.objects.get(tipo=TIPO_AVISO, revision_documento_id=revision.pk)
    assert aviso.destinatario_id == caso.titular.pk
    assert aviso.solicitud_id == caso.solicitud.pk
    assert estados_atomic == [False]
    assert aviso.intencion_correo.estado == EstadoIntencionCorreo.ACEPTADO
    assert len(mailoutbox) == 1
    mensaje = mailoutbox[0]
    assert mensaje.to == [caso.titular.email]
    assert mensaje.attachments == []
    enlace = f"{BASE_URL}/gastos/{caso.solicitud.pk}/#respaldo-documental"
    for parte in (mensaje.body, mensaje.alternatives[0][0]):
        assert enlace in parte
        assert MOTIVO not in parte
        assert caso.factura.nombre_original not in parte

    with pytest.raises(IntegrityError), transaction.atomic():
        Aviso.objects.create(
            destinatario=caso.titular,
            tipo=TIPO_AVISO,
            revision_documento_id=revision.pk,
            solicitud_id=caso.solicitud.pk,
        )


def test_rollback_de_revision_no_genera_aviso_ni_correo(caso, mailoutbox):
    _pagar(caso)
    with transaction.atomic():
        revision = _revisar(caso)
        transaction.set_rollback(True)

    assert not RevisionDocumento.objects.filter(pk=revision.pk).exists()
    assert not Aviso.objects.filter(tipo=TIPO_AVISO).exists()
    assert not mailoutbox


def test_revision_previa_al_pago_y_proforma_no_notifican(caso, mailoutbox):
    antes_del_pago = _revisar(caso)
    _pagar(caso)
    revision_de_proforma = _revisar(caso, documento=caso.proforma)

    for revision in (antes_del_pago, revision_de_proforma):
        assert generar_aviso_factura_observada(revision.pk) == 0
    assert not Aviso.objects.filter(tipo=TIPO_AVISO).exists()
    assert not mailoutbox


def test_editar_motivo_conserva_aviso_y_permite_reintentar_correo(caso, mailoutbox):
    _pagar(caso)
    with _fallo_smtp():
        revision = _revisar(caso)
    aviso = Aviso.objects.get(tipo=TIPO_AVISO)
    intencion = aviso.intencion_correo
    assert intencion.estado == EstadoIntencionCorreo.FALLIDO
    assert intencion.codigo_resultado == "smtp_conexion_error"
    assert not mailoutbox

    marca_lectura = timezone.now()
    aviso.leida_en = marca_lectura
    aviso.save(update_fields=["leida_en"])
    editada = _revisar(caso, anterior=revision.pk, motivo="Se corrigió el detalle del motivo")
    assert generar_aviso_factura_observada(editada.pk, preparar_correo=True) == 0
    assert generar_aviso_factura_observada(revision.pk, preparar_correo=True) == 0
    assert Aviso.objects.filter(tipo=TIPO_AVISO).count() == 1
    aviso.refresh_from_db()
    assert aviso.leida_en == marca_lectura

    enviar_correos_solicitud(caso.solicitud.pk, incluir_fallidos=True)
    intencion.refresh_from_db()
    assert intencion.estado == EstadoIntencionCorreo.ACEPTADO
    assert intencion.intentos == 2
    assert len(mailoutbox) == 1
    assert enviar_correos_solicitud(caso.solicitud.pk, incluir_fallidos=True) == []


@pytest.mark.parametrize("cambio", ["reemplazo", "aceptacion", "nueva_observacion"])
def test_reintento_omite_observacion_que_perdio_vigencia(caso, mailoutbox, cambio):
    _pagar(caso)
    with _fallo_smtp():
        original = _revisar(caso)
    aviso = Aviso.objects.get(tipo=TIPO_AVISO, revision_documento_id=original.pk)
    assert aviso.intencion_correo.estado == EstadoIntencionCorreo.FALLIDO

    if cambio == "reemplazo":
        reemplazo = _aportar(
            caso,
            Documento.Tipo.FACTURA_PROVEEDOR,
            "factura-sintetica-corregida.pdf",
            reemplaza=caso.factura.pk,
        )
        nueva = _revisar(caso, documento=reemplazo)
        assert Aviso.objects.get(
            tipo=TIPO_AVISO, revision_documento_id=nueva.pk
        ).intencion_correo.estado == EstadoIntencionCorreo.ACEPTADO
    else:
        aceptada = _revisar(caso, anterior=original.pk, resultado="ACEPTADO", motivo="")
        if cambio == "nueva_observacion":
            nueva = _revisar(caso, anterior=aceptada.pk)
            assert Aviso.objects.get(
                tipo=TIPO_AVISO, revision_documento_id=nueva.pk
            ).intencion_correo.estado == EstadoIntencionCorreo.ACEPTADO

    cantidad_enviada = 0 if cambio == "aceptacion" else 1
    enviar_correos_solicitud(caso.solicitud.pk, incluir_fallidos=True)
    aviso.intencion_correo.refresh_from_db()
    assert aviso.intencion_correo.estado == EstadoIntencionCorreo.OMITIDO
    assert aviso.intencion_correo.codigo_resultado == "observacion_vencida"
    actor_titular = actor_para_usuario(caso.titular)
    assert avisos_autorizados_queryset(actor_titular).filter(pk=aviso.pk).exists()
    assert len(mailoutbox) == cantidad_enviada


def test_reintento_omite_factura_aceptada_al_abrir_smtp(caso, mailoutbox):
    _pagar(caso)
    with _fallo_smtp():
        original = _revisar(caso)
    aviso = Aviso.objects.get(tipo=TIPO_AVISO, revision_documento_id=original.pk)
    intencion = aviso.intencion_correo
    assert intencion.estado == EstadoIntencionCorreo.FALLIDO

    backend = Mock()
    backend.open.side_effect = lambda: _revisar(
        caso, anterior=original.pk, resultado="ACEPTADO", motivo=""
    )
    with patch("avisos.correo.get_connection", return_value=backend):
        (resultado,) = enviar_correos_solicitud(caso.solicitud.pk, incluir_fallidos=True)

    backend.open.assert_called_once_with()
    backend.send_messages.assert_not_called()
    backend.close.assert_called_once_with()
    intencion.refresh_from_db()
    assert intencion.estado == resultado.estado == EstadoIntencionCorreo.OMITIDO
    assert intencion.codigo_resultado == resultado.codigo == "observacion_vencida"
    assert resultado.intencion_id == intencion.pk
    assert resultado.ejecutado
    assert intencion.intentos == 2
    assert not mailoutbox


def test_fallo_poscommit_conserva_revision_y_permite_recuperacion_web(caso, mailoutbox):
    _pagar(caso)
    with patch(
        "avisos.services.generar_aviso_factura_observada",
        side_effect=RuntimeError("Fallo sintético al persistir el aviso"),
    ):
        revision = _revisar(caso)

    assert RevisionDocumento.objects.filter(pk=revision.pk).exists()
    assert not Aviso.objects.filter(tipo=TIPO_AVISO).exists()
    salida = StringIO()
    call_command("reintentar_aviso_factura_observada", revision.pk, stdout=salida)
    assert "1 nuevos" in salida.getvalue()
    aviso = Aviso.objects.get(tipo=TIPO_AVISO, revision_documento_id=revision.pk)
    assert not IntencionCorreo.objects.filter(aviso=aviso).exists()
    assert not mailoutbox


def test_bandeja_contador_y_marcado_solo_para_el_titular(caso, mailoutbox):
    _pagar(caso)
    with override_settings(AVISOS_EMAIL_ENABLED=False):
        revision = _revisar(caso)
    aviso = Aviso.objects.get(tipo=TIPO_AVISO, revision_documento_id=revision.pk)
    assert not IntencionCorreo.objects.filter(aviso=aviso).exists()
    assert not mailoutbox
    aviso_leer = reverse("avisos:leer", args=[aviso.pk])
    bandeja = reverse("avisos:lista")
    contador = reverse("avisos:contador")

    titular = Client(enforce_csrf_checks=True)
    titular.force_login(caso.titular)
    cantidad = titular.get(contador).json()["no_leidos"]
    respuesta = titular.get(bandeja)
    contenido = respuesta.content.decode()
    assert "Factura observada" in contenido
    assert "Ver documentos" in contenido
    assert aviso.get_absolute_url() in contenido
    assert timezone.localtime(revision.fecha).strftime("%d/%m/%Y %H:%M") in contenido
    assert MOTIVO not in contenido
    assert titular.get(aviso_leer).status_code == 405
    assert titular.post(aviso_leer).status_code == 403

    lector = _usuario("consulta_global", "gastos_lectura")
    otro_gasto = crear_gasto_sintetico(solicitante=lector)
    aviso_cruzado = Aviso.objects.create(
        destinatario=lector, tipo=TIPO_AVISO,
        revision_documento_id=revision.pk, solicitud_id=otro_gasto.pk,
    )
    ajeno = Client()
    ajeno.force_login(lector)
    assert ajeno.get(bandeja).context["avisos"] == []
    assert ajeno.get(contador).json()["no_leidos"] == 0
    assert ajeno.post(aviso_leer).status_code == 404
    assert ajeno.post(reverse("avisos:leer", args=[aviso_cruzado.pk])).status_code == 404

    assert titular.post(
        aviso_leer, {"csrfmiddlewaretoken": titular.cookies["csrftoken"].value}
    ).status_code == 302
    assert titular.get(contador).json()["no_leidos"] == cantidad - 1
    aviso.refresh_from_db()
    assert aviso.leida_en is not None
