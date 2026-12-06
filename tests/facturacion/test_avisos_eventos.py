"""Recorridos web, correo y preferencias institucionales de la #78."""

from unittest.mock import Mock, patch

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import Client, override_settings
from django.urls import reverse

from avisos.configuracion import GRUPOS_AVISOS, aviso_habilitado
from avisos.correo import enviar_correos_solicitud
from avisos.models import Aviso, EstadoIntencionCorreo, TipoAviso
from avisos.services import generar_aviso_facturacion, programar_aviso_facturacion
from comunes.models import Circuito
from facturacion.comprobantes import registrar_comprobante
from facturacion.seguimiento import actualizar_respaldo, diagnostico
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from gastos.services import crear_solicitud_gasto
from tests.facturacion.test_avisos_observacion import _corregir, _observar, _presentar
from tests.facturacion.test_cierre import cobro, operador, pdf

pytestmark = pytest.mark.django_db(transaction=True)
BASE_URL = "http://127.0.0.1:8000"


@pytest.fixture(autouse=True)
def correo_simulado(settings):
    settings.LOCAL_IDENTITY_ENABLED = False
    settings.AVISOS_EMAIL_ENABLED = True
    settings.AVISOS_PUBLIC_BASE_URL = BASE_URL
    settings.DEFAULT_FROM_EMAIL = "avisos@example.invalid"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


def _cliente(usuario, **opciones):
    cliente = Client(**opciones)
    cliente.force_login(usuario)
    return cliente


def _factura(escenario, solicitud, con_pdf):
    return registrar_comprobante(
        actor=escenario.actores["o"], numero_publico=solicitud.pk,
        archivo_pdf=pdf() if con_pdf else None,
        datos={
            "tipo": "FACTURA", "cuit_emisor": "30712345671", "letra": "A",
            "punto_venta": "1", "numero": "1", "fecha_emision": "2026-12-01",
            "importe": "100.25",
        },
    )


@pytest.mark.parametrize("con_pdf", [True, False])
def test_cada_evento_avisara_al_perfil_correcto(escenario, datos, mailoutbox, con_pdf):
    titular = escenario.usuarios["a"]
    cooperadora = escenario.usuarios["o"]
    solicitud = _presentar(escenario, datos)
    presentacion = solicitud.eventos.get(tipo_evento="PRESENTACION")
    observacion = _observar(escenario, solicitud)
    _corregir(escenario, solicitud, datos)
    correccion = solicitud.eventos.get(tipo_evento="CORRECCION")
    factura = _factura(escenario, solicitud, con_pdf)
    ingreso = cobro(escenario, solicitud, confirmar=False)

    esperados = [
        (TipoAviso.NUEVA_SOLICITUD_FACTURACION, presentacion.pk, cooperadora),
        (TipoAviso.SOLICITUD_FACTURACION_OBSERVADA, observacion.pk, titular),
        (TipoAviso.SOLICITUD_FACTURACION_CORREGIDA, correccion.pk, cooperadora),
        (TipoAviso.FACTURA_REGISTRADA, factura.pk, titular),
        (TipoAviso.COBRO_INFORMADO, ingreso.pk, cooperadora),
    ]
    assert Aviso.objects.count() == len(mailoutbox) == len(esperados)
    for (tipo, origen, destinatario), correo in zip(esperados, mailoutbox, strict=True):
        aviso = Aviso.objects.select_related("intencion_correo").get(tipo=tipo)
        assert aviso.destinatario_id == destinatario.pk
        assert (aviso.origen_facturacion_id or aviso.evento_facturacion_id) == origen
        assert aviso.intencion_correo.estado == EstadoIntencionCorreo.ACEPTADO
        assert correo.to == [destinatario.email]
        assert BASE_URL + aviso.get_absolute_url() in correo.body
        assert BASE_URL + aviso.get_absolute_url() in correo.alternatives[0].content
        assert not correo.attachments
        assert solicitud.email_envio_factura not in correo.body

    vista_titular = _cliente(titular)
    vista_operador = _cliente(cooperadora)
    assert vista_titular.get(reverse("avisos:contador")).json()["no_leidos"] == 2
    assert vista_operador.get(reverse("avisos:contador")).json()["no_leidos"] == 3
    assert "Cobro registrado por el solicitante" in vista_operador.get(
        reverse("avisos:lista"),
    ).content.decode()
    assert "Factura registrada o actualizada" in vista_titular.get(
        reverse("avisos:lista"),
    ).content.decode()
    for rol in ("b", "l"):
        otro = _cliente(escenario.usuarios[rol])
        assert otro.get(reverse("avisos:contador")).json()["no_leidos"] == 0
        aviso = Aviso.objects.get(tipo=TipoAviso.NUEVA_SOLICITUD_FACTURACION)
        assert otro.post(reverse("avisos:leer", args=[aviso.pk])).status_code == 404


def test_respaldo_factura_actualizado_avisa_al_titular(escenario, datos, mailoutbox):
    solicitud = _presentar(escenario, datos)
    factura = _factura(escenario, solicitud, con_pdf=True)
    actualizacion = actualizar_respaldo(
        actor=operador(escenario), numero=solicitud.pk, clase="comprobante",
        objeto_id=factura.pk, archivo=pdf(), motivo="Imagen más legible",
        revision_esperada=diagnostico(solicitud)["revision"],
    )
    aviso = Aviso.objects.get(tipo=TipoAviso.RESPALDO_FACTURA_ACTUALIZADO)
    assert aviso.origen_facturacion_id == actualizacion.pk
    assert aviso.destinatario_id == escenario.usuarios["a"].pk
    assert mailoutbox[-1].to == [escenario.usuarios["a"].email]
    assert "Respaldo de factura actualizado" in mailoutbox[-1].subject


def test_solo_se_notifican_hechos_confirmados_y_el_reintento_es_idempotente(
    escenario, datos, mailoutbox
):
    tipo = TipoAviso.NUEVA_SOLICITUD_FACTURACION
    actor = escenario.actores["a"]
    with pytest.raises(ValidationError):
        presentar_solicitud_facturacion(
            actor=actor, datos={}, token_presentacion=emitir_token(actor)
        )
    assert not Aviso.objects.exists()
    assert not mailoutbox

    backend = Mock()
    backend.open.side_effect = OSError("Fallo SMTP sintético")
    with patch("avisos.correo.get_connection", return_value=backend):
        solicitud = _presentar(escenario, datos)

    evento = solicitud.eventos.get(tipo_evento="PRESENTACION")
    aviso = Aviso.objects.get(tipo=tipo)
    assert aviso.intencion_correo.estado == EstadoIntencionCorreo.FALLIDO
    assert not mailoutbox
    assert generar_aviso_facturacion(tipo, evento.pk, preparar_correo=True) == 0
    with patch("avisos.services.generar_aviso_facturacion") as generar:
        with transaction.atomic():
            programar_aviso_facturacion(tipo, evento.pk)
            transaction.set_rollback(True)
        generar.assert_not_called()
    opciones = dict(incluir_fallidos=True, circuito=Circuito.FACTURACION)
    resultados = enviar_correos_solicitud(solicitud.pk, **opciones)
    assert [resultado.estado for resultado in resultados] == [EstadoIntencionCorreo.ACEPTADO]
    assert enviar_correos_solicitud(solicitud.pk, **opciones) == []
    assert len(mailoutbox) == 1


def test_configuracion_restringe_el_circuito_y_desactiva_entregas(escenario, datos, mailoutbox):
    operador = escenario.usuarios["o"]
    gestion = _cliente(operador)
    facturacion = reverse("gestion:configuracion", args=[Circuito.FACTURACION])
    gastos = reverse("gestion:configuracion", args=[Circuito.GASTO])
    assert gestion.get(facturacion).status_code == 403
    assert gestion.post(facturacion, {}).status_code == 403
    operador.groups.add(Group.objects.get_or_create(name="demo_administracion")[0])
    assert _cliente(operador, enforce_csrf_checks=True).post(facturacion, {}).status_code == 403
    assert '<details id="gestion-avisos" class="ui-details card gestion-card">' in gestion.get(
        facturacion,
    ).content.decode()

    tipo_fac = TipoAviso.NUEVA_SOLICITUD_FACTURACION
    tipo_gasto = TipoAviso.NUEVA_SOLICITUD_GASTO
    backend = Mock()
    backend.open.side_effect = OSError("Fallo SMTP sintético")
    with patch("avisos.correo.get_connection", return_value=backend):
        previa = _presentar(escenario, datos)

    deshabilitar = {tipo_fac, tipo_gasto}
    for circuito, url in ((Circuito.FACTURACION, facturacion), (Circuito.GASTO, gastos)):
        elegidos = {
            tipo: "on" for _, tipos in GRUPOS_AVISOS[circuito]
            for tipo in tipos if tipo not in deshabilitar
        }
        assert gestion.post(url, elegidos).url == f"{url}?seccion=avisos#gestion-avisos"
    assert not aviso_habilitado(tipo_fac)
    assert not aviso_habilitado(tipo_gasto)

    _presentar(escenario, datos)
    crear_solicitud_gasto(
        actor=escenario.actores["a"], concepto="Prueba", monto_estimado="20.00",
        unidad_requirente="Laboratorio",
    )
    assert Aviso.objects.filter(tipo=tipo_fac).count() == 1
    assert not Aviso.objects.filter(tipo=tipo_gasto).exists()
    reintento = enviar_correos_solicitud(
        previa.pk, incluir_fallidos=True, circuito=Circuito.FACTURACION,
    )
    assert [resultado.codigo for resultado in reintento] == ["evento_deshabilitado"]
    assert not mailoutbox

    with override_settings(AVISOS_EMAIL_ENABLED=False):
        observacion = _observar(escenario, previa)
    aviso = Aviso.objects.get(evento_facturacion_id=observacion.pk)
    assert aviso.tipo == TipoAviso.SOLICITUD_FACTURACION_OBSERVADA
    assert not hasattr(aviso, "intencion_correo")

    tipo_observacion = TipoAviso.SOLICITUD_FACTURACION_OBSERVADA
    elegidos = {
        tipo: "on" for _, tipos in GRUPOS_AVISOS[Circuito.FACTURACION]
        for tipo in tipos if tipo != tipo_observacion
    }
    assert gestion.post(facturacion, elegidos).status_code == 302
    assert not aviso_habilitado(tipo_gasto)
    posterior = _presentar(escenario, datos)
    _observar(escenario, posterior)
    assert list(Aviso.objects.filter(solicitud_id=posterior.pk).values_list("tipo", flat=True)) == [
        tipo_fac,
    ]
    assert len(mailoutbox) == 1
