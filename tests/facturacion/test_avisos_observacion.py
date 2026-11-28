"""El primer aviso de Facturación parte de una observación confirmada."""

import re
from io import StringIO
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from avisos.correo import enviar_correos_solicitud
from avisos.models import Aviso, EstadoIntencionCorreo, IntencionCorreo, TipoAviso
from avisos.services import generar_aviso_observacion_facturacion
from comunes.models import Circuito
from facturacion.models import EventoFacturacion
from facturacion.workflow import (
    ConflictoConcurrenciaError,
    corregir_solicitud_facturacion,
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db(transaction=True)

TIPO = TipoAviso.SOLICITUD_FACTURACION_OBSERVADA
MOTIVO = "Precisar el período para completar la revisión"
BASE_URL = "http://127.0.0.1:8000"


@pytest.fixture(autouse=True)
def configurar_avisos(settings):
    settings.LOCAL_IDENTITY_ENABLED = False
    settings.AVISOS_EMAIL_ENABLED = True
    settings.AVISOS_PUBLIC_BASE_URL = BASE_URL
    settings.DEFAULT_FROM_EMAIL = "avisos@example.invalid"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


def _presentar(escenario, datos, titular="a"):
    actor = escenario.actores[titular]
    return presentar_solicitud_facturacion(
        actor=actor,
        datos=datos,
        token_presentacion=emitir_token(actor),
    )


def _observar(escenario, solicitud, motivo=MOTIVO):
    observada = observar_solicitud_facturacion(
        actor=escenario.actores["o"],
        numero_publico=solicitud.pk,
        motivo=motivo,
        version_esperada=solicitud.version_concurrencia,
    )
    return observada.eventos.filter(tipo_evento="OBSERVACION").latest("pk")


def _fallo_smtp():
    backend = Mock()
    backend.open.side_effect = OSError("Fallo de conexión SMTP sintético")
    return patch("avisos.correo.get_connection", return_value=backend)


def _reintentar(solicitud):
    return enviar_correos_solicitud(
        solicitud.pk, incluir_fallidos=True, circuito=Circuito.FACTURACION
    )


def test_aviso_confirmado_usa_el_numero_visible_del_titular(escenario, datos, mailoutbox):
    _presentar(escenario, datos, "b")
    solicitud = _presentar(escenario, datos)
    assert solicitud.numero_solicitante == 1
    assert solicitud.pk != solicitud.numero_solicitante

    titular = escenario.usuarios["a"]
    titular.email = "titular.actualizado@example.invalid"
    titular.save(update_fields=["email"])
    assert titular.email not in {solicitud.correo_solicitante, solicitud.email_envio_factura}

    with transaction.atomic():
        evento = _observar(escenario, solicitud)
        assert not Aviso.objects.filter(tipo=TIPO).exists()
        assert not mailoutbox

    aviso = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=evento.pk)
    assert aviso.destinatario_id == titular.pk
    assert aviso.solicitud_id == solicitud.tramite_base.numero_publico
    assert aviso.intencion_correo.estado == EstadoIntencionCorreo.ACEPTADO
    assert len(mailoutbox) == 1
    mensaje = mailoutbox[0]
    assert mensaje.to == [titular.email]
    assert mensaje.attachments == []
    assert not re.search(rf"#{solicitud.pk}\b", mensaje.subject)
    ruta = reverse("facturacion:detalle", args=[solicitud.pk])
    enlace = f"{BASE_URL}{ruta}#observacion-pendiente"
    fecha = timezone.localtime(evento.fecha_hora).strftime("%d/%m/%Y")
    html, tipo_mime = mensaje.alternatives[0]
    assert tipo_mime == "text/html"
    for parte in (mensaje.body, html):
        assert enlace in parte
        assert fecha in parte
        assert re.search(r"#1\b", parte)
        assert MOTIVO not in parte
        assert solicitud.email_envio_factura not in parte


def test_rollback_de_la_observacion_descarta_el_aviso(escenario, datos, mailoutbox):
    solicitud = _presentar(escenario, datos)
    with transaction.atomic():
        evento = _observar(escenario, solicitud)
        transaction.set_rollback(True)

    solicitud.refresh_from_db()
    assert solicitud.estado == "PRESENTADA"
    assert not EventoFacturacion.objects.filter(pk=evento.pk).exists()
    assert not Aviso.objects.filter(tipo=TIPO).exists()
    assert not mailoutbox


def test_canal_apagado_preserva_el_aviso_web_y_filtra_otros_eventos(escenario, datos, mailoutbox):
    solicitud = _presentar(escenario, datos)
    presentacion = solicitud.eventos.get(tipo_evento="PRESENTACION")
    assert generar_aviso_observacion_facturacion(presentacion.pk, preparar_correo=True) == 0
    assert not Aviso.objects.filter(tipo=TIPO).exists()

    with override_settings(AVISOS_EMAIL_ENABLED=False):
        evento = _observar(escenario, solicitud)

    aviso = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=evento.pk)
    assert not IntencionCorreo.objects.filter(aviso=aviso).exists()
    assert not mailoutbox


def test_reenvio_y_reintento_reutilizan_la_misma_intencion(escenario, datos, mailoutbox):
    solicitud = _presentar(escenario, datos)
    with _fallo_smtp():
        evento = _observar(escenario, solicitud)

    aviso = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=evento.pk)
    intencion = aviso.intencion_correo
    assert intencion.estado == EstadoIntencionCorreo.FALLIDO
    assert not mailoutbox

    with pytest.raises(ConflictoConcurrenciaError):
        _observar(escenario, solicitud)
    assert solicitud.eventos.filter(tipo_evento="OBSERVACION").count() == 1
    assert generar_aviso_observacion_facturacion(evento.pk, preparar_correo=True) == 0
    with pytest.raises(IntegrityError), transaction.atomic():
        Aviso.objects.create(
            destinatario_id=aviso.destinatario_id,
            tipo=TIPO,
            evento_facturacion_id=evento.pk,
            solicitud_id=aviso.solicitud_id,
        )

    _reintentar(solicitud)
    intencion.refresh_from_db()
    assert intencion.estado == EstadoIntencionCorreo.ACEPTADO
    assert intencion.intentos == 2
    assert IntencionCorreo.objects.filter(aviso__tipo=TIPO).count() == 1
    assert _reintentar(solicitud) == []
    assert len(mailoutbox) == 1


@pytest.mark.parametrize("reobservada", [False, True])
def test_reintento_omite_la_observacion_anterior_tras_corregir(
    escenario, datos, mailoutbox, reobservada
):
    solicitud = _presentar(escenario, datos)
    with _fallo_smtp():
        anterior = _observar(escenario, solicitud)
    aviso_anterior = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=anterior.pk)
    intencion = aviso_anterior.intencion_correo
    assert intencion.estado == EstadoIntencionCorreo.FALLIDO

    solicitud.refresh_from_db()
    corregida = corregir_solicitud_facturacion(
        actor=escenario.actores["a"],
        numero_publico=solicitud.pk,
        datos=dict(datos, detalle_factura="Período octubre"),
        version_esperada=solicitud.version_concurrencia,
    )
    assert Aviso.objects.filter(tipo=TIPO).count() == 1

    if reobservada:
        nueva = _observar(escenario, corregida, motivo="Ampliar el detalle del servicio")
        aviso_nuevo = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=nueva.pk)
        assert aviso_nuevo.intencion_correo.estado == EstadoIntencionCorreo.ACEPTADO

    _reintentar(solicitud)
    intencion.refresh_from_db()
    assert intencion.estado == EstadoIntencionCorreo.OMITIDO
    assert intencion.codigo_resultado == "observacion_vencida"
    assert Aviso.objects.filter(pk=aviso_anterior.pk).exists()
    assert len(mailoutbox) == int(reobservada)


def test_bandeja_compartida_aplica_titularidad_y_csrf(escenario, datos):
    titular = escenario.usuarios["a"]
    titular.groups.set([Group.objects.get(name="demo_facturacion_solicitante")])
    _presentar(escenario, datos, "b")
    solicitud = _presentar(escenario, datos)
    with override_settings(AVISOS_EMAIL_ENABLED=False):
        evento = _observar(escenario, solicitud)
    aviso = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=evento.pk)

    gasto = crear_gasto_sintetico(solicitante=escenario.usuarios["b"], pk=solicitud.pk)
    aviso_gasto = Aviso.objects.create(
        tipo=TipoAviso.NUEVA_SOLICITUD_GASTO, destinatario=titular, solicitud_id=gasto.pk
    )
    ajeno = Aviso.objects.create(
        tipo=TIPO,
        destinatario=escenario.usuarios["o"],
        evento_facturacion_id=evento.pk,
        solicitud_id=solicitud.pk,
    )
    bandeja = reverse("avisos:lista")
    contador = reverse("avisos:contador")
    leer = reverse("avisos:leer", args=[aviso.pk])
    enlace = aviso.get_absolute_url()
    titulo = "Solicitud de facturación #1 observada"

    cliente = Client(enforce_csrf_checks=True)
    cliente.force_login(titular)
    inicio = cliente.get(reverse("identidad:inicio")).content.decode()
    assert "Ver avisos" in inicio
    assert f'data-avisos-contador-url="{contador}"' in inicio
    assert "avisos/contador.js" in inicio
    respuesta = cliente.get(bandeja)
    assert respuesta.status_code == 200
    contenido = respuesta.content.decode()
    assert titulo in contenido
    assert enlace in contenido
    assert f"Nueva solicitud de gasto #{gasto.pk}" not in contenido
    assert MOTIVO not in contenido
    assert cliente.get(contador).json() == {"no_leidos": 1}

    operadora = Client()
    operadora.force_login(escenario.usuarios["o"])
    assert titulo not in operadora.get(bandeja).content.decode()
    assert operadora.get(contador).json() == {"no_leidos": 0}
    assert operadora.post(leer).status_code == 404
    assert operadora.post(reverse("avisos:leer", args=[ajeno.pk])).status_code == 404

    titular.groups.add(Group.objects.get(name="demo_operadora"))
    contenido = cliente.get(bandeja).content.decode()
    assert titulo in contenido
    assert aviso_gasto.get_absolute_url() in contenido
    assert cliente.get(contador).json() == {"no_leidos": 2}
    assert cliente.get(leer).status_code == 405
    assert cliente.post(leer).status_code == 403
    assert cliente.post(
        leer, {"csrfmiddlewaretoken": cliente.cookies["csrftoken"].value}
    ).status_code == 302
    assert cliente.get(contador).json() == {"no_leidos": 1}


def test_comandos_de_correo_separan_solicitudes_con_el_mismo_numero(
    escenario, datos, mailoutbox
):
    solicitud = _presentar(escenario, datos)
    with override_settings(AVISOS_EMAIL_ENABLED=False):
        evento = _observar(escenario, solicitud)
    aviso_facturacion = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=evento.pk)
    gasto = crear_gasto_sintetico(solicitante=escenario.usuarios["b"], pk=solicitud.pk)
    aviso_gasto = Aviso.objects.create(
        tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
        destinatario=escenario.usuarios["o"],
        solicitud_id=gasto.pk,
    )
    facturacion, gasto_intencion = [
        IntencionCorreo.objects.create(aviso=aviso, estado=EstadoIntencionCorreo.INCIERTO)
        for aviso in (aviso_facturacion, aviso_gasto)
    ]

    for comando, tipo, ajena in (
        ("correo_aviso_facturacion", TIPO, gasto_intencion),
        ("correo_aviso_gasto", TipoAviso.NUEVA_SOLICITUD_GASTO, facturacion),
    ):
        salida = StringIO()
        call_command(comando, str(solicitud.pk), stdout=salida)
        assert f"tipo={tipo}" in salida.getvalue()
        assert f"intencion={ajena.pk} aviso=" not in salida.getvalue()
        with pytest.raises(CommandError, match="No existe la intención"):
            call_command(
                comando, str(solicitud.pk), "--conciliar-envio", str(ajena.pk),
                "--resultado", "aceptado",
            )
        ajena.refresh_from_db()
        assert ajena.estado == EstadoIntencionCorreo.INCIERTO

    call_command(
        "correo_aviso_facturacion", str(solicitud.pk), "--conciliar-envio", str(facturacion.pk),
        "--resultado", "reintentar", "--confirmar-riesgo-duplicado", stdout=StringIO(),
    )
    IntencionCorreo.objects.filter(pk=gasto_intencion.pk).update(
        estado=EstadoIntencionCorreo.FALLIDO
    )
    call_command("correo_aviso_facturacion", str(solicitud.pk), "--reintentar", stdout=StringIO())
    facturacion.refresh_from_db()
    gasto_intencion.refresh_from_db()
    assert facturacion.estado == EstadoIntencionCorreo.ACEPTADO
    assert gasto_intencion.estado == EstadoIntencionCorreo.FALLIDO
    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == [escenario.usuarios["a"].email]
