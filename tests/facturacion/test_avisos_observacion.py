"""El primer aviso de Facturación parte de una observación confirmada."""

import re
from dataclasses import replace
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, OperationalError, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from avisos.correo import enviar_correos_solicitud
from avisos.models import (
    TIPOS_FACTURACION_NUEVOS,
    Aviso,
    EstadoIntencionCorreo,
    IntencionCorreo,
    PreferenciaAviso,
    TipoAviso,
)
from avisos.services import generar_aviso_observacion_facturacion
from comunes.models import Circuito
from facturacion.models import EventoFacturacion
from facturacion.seguimiento import diagnostico, resolver_tramite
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
    settings.AVISOS_EMAIL_ENABLED = True
    settings.AVISOS_PUBLIC_BASE_URL = BASE_URL
    settings.DEFAULT_FROM_EMAIL = "avisos@example.invalid"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    # Este módulo comprueba el aviso de observación y sus reintentos de forma aislada.
    PreferenciaAviso.objects.bulk_create(
        [PreferenciaAviso(tipo=tipo, habilitado=False) for tipo in TIPOS_FACTURACION_NUEVOS]
    )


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


def _corregir(escenario, solicitud, datos):
    solicitud.refresh_from_db()
    return corregir_solicitud_facturacion(
        actor=escenario.actores["a"],
        numero_publico=solicitud.pk,
        datos=dict(datos, detalle_factura="Período octubre"),
        version_esperada=solicitud.version_concurrencia,
    )


def _abrir_aviso(cliente, aviso):
    respuesta = cliente.get(aviso.get_absolute_url().split("#", 1)[0])
    assert respuesta.status_code == 200
    return respuesta.content.decode()


def _seccion(contenido, titulo):
    patron = rf'<section\b[^>]*\baria-labelledby="{titulo}"[^>]*>.*?</section>'
    coincidencia = re.search(patron, contenido, re.DOTALL)
    assert coincidencia is not None, titulo
    return coincidencia.group()


def test_aviso_confirmado_usa_el_numero_visible_del_titular(escenario, datos, mailoutbox):
    _presentar(escenario, datos, "b")
    primera = _presentar(escenario, datos)
    _presentar(escenario, datos, "b")
    segunda = _presentar(escenario, datos)
    solicitudes = (primera, segunda)
    assert [solicitud.numero_solicitante for solicitud in solicitudes] == [1, 2]
    assert all(solicitud.pk != solicitud.numero_solicitante for solicitud in solicitudes)

    titular = escenario.usuarios["a"]
    titular.email = "titular.actualizado@example.invalid"
    titular.save(update_fields=["email"])
    titular.cuenta_local.email = titular.email
    titular.cuenta_local.save(update_fields=["email"])

    with transaction.atomic():
        eventos = [_observar(escenario, solicitud) for solicitud in solicitudes]
        assert not Aviso.objects.filter(tipo=TIPO).exists()
        assert not mailoutbox

    cliente = Client()
    cliente.force_login(titular)
    respuesta = cliente.get(reverse("avisos:lista"))
    assert respuesta.status_code == 200
    numeros_visibles = {
        item["aviso"].evento_facturacion_id: item["numero_visible"]
        for item in respuesta.context["avisos"]
        if item["es_observacion_facturacion"]
    }
    assert numeros_visibles == {eventos[0].pk: 1, eventos[1].pk: 2}
    bandeja = respuesta.content.decode()

    assert len(mailoutbox) == 2
    for solicitud, evento, mensaje in zip(solicitudes, eventos, mailoutbox, strict=True):
        assert titular.email not in {solicitud.correo_solicitante, solicitud.email_envio_factura}
        aviso = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=evento.pk)
        assert aviso.destinatario_id == titular.pk
        assert aviso.solicitud_id == solicitud.tramite_base.numero_publico
        assert aviso.intencion_correo.estado == EstadoIntencionCorreo.ACEPTADO
        assert mensaje.to == [titular.email]
        assert mensaje.attachments == []
        numero_visible = solicitud.numero_solicitante
        assert re.search(rf"#{numero_visible}\b", mensaje.subject)
        assert not re.search(rf"#{solicitud.pk}\b", mensaje.subject)
        ruta = reverse("facturacion:detalle", args=[solicitud.pk])
        url = f"{ruta}?observacion={evento.pk}#observacion-pendiente"
        assert aviso.get_absolute_url() == url
        assert f'Solicitud de facturación #{numero_visible} observada' in bandeja
        assert f'href="{url}"' in bandeja
        fecha = timezone.localtime(evento.fecha_hora).strftime("%d/%m/%Y")
        html, tipo_mime = mensaje.alternatives[0]
        assert tipo_mime == "text/html"
        for parte in (mensaje.body, html):
            assert f"{BASE_URL}{url}" in parte
            assert fecha in parte
            assert re.search(rf"#{numero_visible}\b", parte)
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

    corregida = _corregir(escenario, solicitud, datos)
    assert Aviso.objects.filter(tipo=TIPO).count() == 1

    if reobservada:
        nueva = _observar(escenario, corregida, motivo="Ampliar el detalle del servicio")
        aviso_nuevo = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=nueva.pk)
        assert aviso_nuevo.intencion_correo.estado == EstadoIntencionCorreo.ACEPTADO

    backend = Mock()
    with patch("avisos.correo.get_connection", return_value=backend):
        [resultado] = _reintentar(solicitud)

    backend.open.assert_not_called()
    backend.send_messages.assert_not_called()
    assert resultado.estado == EstadoIntencionCorreo.OMITIDO
    assert resultado.codigo == "observacion_vencida"
    assert resultado.ejecutado
    intencion.refresh_from_db()
    assert intencion.estado == EstadoIntencionCorreo.OMITIDO
    assert intencion.codigo_resultado == "observacion_vencida"
    assert Aviso.objects.filter(pk=aviso_anterior.pk).exists()
    assert len(mailoutbox) == int(reobservada)


def test_reintento_revalida_si_el_titular_corrige_al_abrir_smtp(escenario, datos, mailoutbox):
    solicitud = _presentar(escenario, datos)
    with _fallo_smtp():
        evento = _observar(escenario, solicitud)
    aviso = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=evento.pk)
    intencion = aviso.intencion_correo
    assert intencion.estado == EstadoIntencionCorreo.FALLIDO

    def corregir_al_abrir():
        _corregir(escenario, solicitud, datos)
        return True

    backend = Mock()
    backend.open.side_effect = corregir_al_abrir
    backend.send_messages.return_value = 1
    with patch("avisos.correo.get_connection", return_value=backend):
        [resultado] = _reintentar(solicitud)

    solicitud.refresh_from_db()
    assert solicitud.estado == "PRESENTADA"
    backend.open.assert_called_once_with()
    backend.send_messages.assert_not_called()
    backend.close.assert_called_once_with()
    assert resultado.intencion_id == intencion.pk
    assert resultado.estado == EstadoIntencionCorreo.OMITIDO
    assert resultado.codigo == "observacion_vencida"
    assert resultado.ejecutado
    intencion.refresh_from_db()
    assert intencion.estado == EstadoIntencionCorreo.OMITIDO
    assert intencion.codigo_resultado == "observacion_vencida"
    assert intencion.aceptado_en is None
    assert not mailoutbox


def test_error_de_vigencia_con_smtp_abierto_permite_reintentar(escenario, datos, mailoutbox):
    solicitud = _presentar(escenario, datos)
    with _fallo_smtp():
        evento = _observar(escenario, solicitud)
    intencion = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=evento.pk).intencion_correo
    assert intencion.estado == EstadoIntencionCorreo.FALLIDO

    backend = Mock()

    def consultar_vigencia(evento_id):
        assert evento_id == evento.pk
        if backend.open.called:
            raise OperationalError("Error transitorio de consulta simulado")
        return True

    with (
        patch("avisos.correo.get_connection", return_value=backend),
        patch("avisos.correo.observacion_facturacion_vigente", side_effect=consultar_vigencia),
    ):
        [resultado] = _reintentar(solicitud)

    backend.open.assert_called_once_with()
    backend.send_messages.assert_not_called()
    backend.close.assert_called_once_with()
    intencion.refresh_from_db()
    assert intencion.estado == resultado.estado == EstadoIntencionCorreo.FALLIDO
    assert intencion.codigo_resultado == resultado.codigo == "db_vigencia_observacion_error"
    assert resultado.intencion_id == intencion.pk
    assert resultado.ejecutado
    assert intencion.intentos == 2
    assert not mailoutbox

    call_command(
        "correo_aviso_facturacion", str(solicitud.pk), "--reintentar", stdout=StringIO()
    )
    intencion.refresh_from_db()
    assert intencion.estado == EstadoIntencionCorreo.ACEPTADO
    assert intencion.intentos == 3
    assert len(mailoutbox) == 1


def test_enlace_conserva_motivo_y_accion_de_la_observacion_vigente(escenario, datos):
    instante_anterior = timezone.now() - timedelta(hours=1)
    with patch("django.utils.timezone.now", return_value=instante_anterior):
        solicitud = _presentar(escenario, datos)
        anterior = _observar(escenario, solicitud)
    aviso_anterior = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=anterior.pk)
    corregida = _corregir(escenario, solicitud, datos)
    enlace_corregir = f'href="{reverse("facturacion:corregir", args=[solicitud.pk])}"'

    cliente = Client()
    cliente.force_login(escenario.usuarios["a"])
    contenido = _abrir_aviso(cliente, aviso_anterior)
    historica = _seccion(contenido, "titulo-observacion-anterior")
    assert "Observación anterior" in historica
    assert "Esta observación fue atendida." in historica
    assert MOTIVO in historica
    fecha = timezone.localtime(anterior.fecha_hora).strftime("%d/%m/%Y %H:%M")
    assert fecha in historica
    assert 'id="titulo-observacion-vigente"' not in contenido
    assert enlace_corregir not in contenido

    motivo_nuevo = "Ampliar el detalle del servicio antes de facturar"
    nueva = _observar(escenario, corregida, motivo=motivo_nuevo)
    fecha_nueva = timezone.localtime(nueva.fecha_hora).strftime("%d/%m/%Y %H:%M")
    assert fecha != fecha_nueva
    aviso_nuevo = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=nueva.pk)
    assert Aviso.objects.filter(tipo=TIPO, solicitud_id=solicitud.pk).count() == 2

    contenido = _abrir_aviso(cliente, aviso_anterior)
    historica = _seccion(contenido, "titulo-observacion-anterior")
    pendiente = _seccion(contenido, "titulo-observacion-vigente")
    assert "Esta observación fue reemplazada por una posterior." in historica
    assert MOTIVO in historica
    assert fecha in historica
    assert motivo_nuevo not in historica
    assert enlace_corregir not in historica
    assert "Observación pendiente" in pendiente
    assert motivo_nuevo in pendiente
    assert fecha_nueva in pendiente
    assert fecha not in pendiente
    assert fecha_nueva not in historica
    assert enlace_corregir in pendiente
    assert contenido.count(enlace_corregir) == 1

    contenido = _abrir_aviso(cliente, aviso_nuevo)
    assert 'id="titulo-observacion-anterior"' not in contenido
    pendiente = _seccion(contenido, "titulo-observacion-vigente")
    assert motivo_nuevo in pendiente
    assert fecha_nueva in pendiente
    assert enlace_corregir in pendiente
    assert contenido.count(enlace_corregir) == 1

    cliente.force_login(escenario.usuarios["l"])
    contenido = _abrir_aviso(cliente, aviso_anterior)
    assert MOTIVO in _seccion(contenido, "titulo-observacion-anterior")
    assert motivo_nuevo in _seccion(contenido, "titulo-observacion-vigente")
    assert enlace_corregir not in contenido

    cliente.force_login(escenario.usuarios["b"])
    respuesta = cliente.get(aviso_anterior.get_absolute_url().split("#", 1)[0])
    assert respuesta.status_code == 404
    assert MOTIVO not in respuesta.content.decode()


def test_parametro_observacion_ignora_eventos_invalidos_y_ajenos(escenario, datos):
    solicitud = _presentar(escenario, datos)
    presentacion = solicitud.eventos.get(tipo_evento="PRESENTACION")
    _observar(escenario, solicitud)
    otra = _presentar(escenario, datos, "b")
    motivo_ajeno = "Motivo reservado de otra solicitud sintética"
    ajena = _observar(escenario, otra, motivo=motivo_ajeno)

    cliente = Client()
    cliente.force_login(escenario.usuarios["a"])
    ruta = reverse("facturacion:detalle", args=[solicitud.pk])
    valores = ("abc", 0, -1, 2**63, presentacion.pk, ajena.pk, ajena.pk + 1)
    for valor in valores:
        respuesta = cliente.get(ruta, {"observacion": valor})
        assert respuesta.status_code == 200
        contenido = respuesta.content.decode()
        assert 'id="titulo-observacion-anterior"' not in contenido
        assert motivo_ajeno not in contenido
        assert MOTIVO in _seccion(contenido, "titulo-observacion-vigente")


def test_aviso_de_solicitud_anulada_conserva_ambos_motivos(escenario, datos):
    solicitud = _presentar(escenario, datos)
    evento = _observar(escenario, solicitud)
    aviso = Aviso.objects.get(tipo=TIPO, evento_facturacion_id=evento.pk)
    solicitud.refresh_from_db()
    operadora = escenario.actores["o"]
    motivo = "Anulación de la solicitud sintética por cancelación del servicio"
    resolver_tramite(
        actor=replace(operadora, capabilities=operadora.capabilities | {"facturacion.anular"}),
        numero=solicitud.pk,
        accion="anular",
        revision_esperada=diagnostico(solicitud)["revision"],
        motivo=motivo,
    )

    cliente = Client()
    cliente.force_login(escenario.usuarios["a"])
    contenido = _abrir_aviso(cliente, aviso)
    historica = _seccion(contenido, "titulo-observacion-anterior")
    anulacion = _seccion(contenido, "titulo-motivo-anulacion")
    assert "La solicitud fue anulada." in historica
    assert MOTIVO in historica
    assert motivo in anulacion
    assert 'id="titulo-observacion-vigente"' not in contenido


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
    inicio = cliente.get(reverse("cuentas:inicio")).content.decode()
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
