"""Recorridos web, correo y preferencias institucionales de la #78."""

from unittest.mock import Mock, patch

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, override_settings
from django.urls import reverse

from avisos.correo import enviar_correos_solicitud
from avisos.models import Aviso, EstadoIntencionCorreo, IntencionCorreo, PreferenciaAviso, TipoAviso
from avisos.services import generar_aviso_facturacion, programar_aviso_facturacion
from comunes.models import Circuito
from facturacion.cobros import verificar_cobro
from facturacion.comprobantes import registrar_comprobante
from facturacion.seguimiento import actualizar_respaldo, diagnostico
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from gastos.services import crear_solicitud_gasto
from tests.facturacion.test_avisos_observacion import _corregir, _observar, _presentar
from tests.facturacion.test_cierre import cobro, operador, pdf
from tests.facturacion.test_correccion_cobros import corregir
from tests.soporte_gastos import asegurar_centro_costo_activo

pytestmark = pytest.mark.django_db(transaction=True)
BASE_URL = "http://127.0.0.1:8000"


@pytest.fixture(autouse=True)
def correo_simulado(settings):
    settings.AVISOS_EMAIL_ENABLED = True
    settings.AVISOS_PUBLIC_BASE_URL = BASE_URL
    settings.DEFAULT_FROM_EMAIL = "avisos@example.invalid"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


def _cliente(usuario, **opciones):
    cliente = Client(**opciones)
    cliente.force_login(usuario)
    return cliente


def _factura(escenario, solicitud, con_pdf, numero_externo="1"):
    return registrar_comprobante(
        actor=escenario.actores["o"], numero_publico=solicitud.pk,
        archivo_pdf=pdf() if con_pdf else None,
        datos={
            "tipo": "FACTURA", "cuit_emisor": "30712345671", "letra": "A",
            "punto_venta": "1", "numero": numero_externo, "fecha_emision": "2026-12-01",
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
        assert correo.subject.startswith("[SysCoop · Cooperadora UTN FRRe]")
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


def test_cobro_corregido_vuelve_a_avisar_a_cooperadora(escenario, datos, mailoutbox):
    solicitud = _presentar(escenario, datos)
    previo = cobro(escenario, solicitud, confirmar=False)
    verificar_cobro(
        actor=operador(escenario), numero=solicitud.pk, cobro_id=previo.pk,
        datos={"resultado": "RECHAZADO", "motivo": "Importe incorrecto"},
    )

    nuevo = corregir(escenario, solicitud, previo, importe="100.25")
    avisos = Aviso.objects.filter(tipo=TipoAviso.COBRO_INFORMADO)
    assert set(avisos.values_list("origen_facturacion_id", flat=True)) == {previo.pk, nuevo.pk}
    aviso = avisos.get(origen_facturacion_id=nuevo.pk)
    assert aviso.destinatario_id == escenario.usuarios["o"].pk
    assert aviso.intencion_correo.estado == EstadoIntencionCorreo.ACEPTADO
    assert len(mailoutbox) == 3
    assert generar_aviso_facturacion(TipoAviso.COBRO_INFORMADO, nuevo.pk) == 0


def test_reintento_respeta_la_preferencia_cambiada_al_abrir_smtp(escenario, datos):
    usuario = escenario.usuarios["o"]
    tipo = TipoAviso.NUEVA_SOLICITUD_FACTURACION
    backend = Mock()
    backend.open.side_effect = OSError("Fallo SMTP sintético")
    with patch("avisos.correo.get_connection", return_value=backend):
        solicitud = _presentar(escenario, datos)
    aviso = Aviso.objects.get(destinatario=usuario, tipo=tipo)
    assert aviso.intencion_correo.estado == EstadoIntencionCorreo.FALLIDO

    def desactivar():
        PreferenciaAviso.objects.create(destinatario=usuario, tipo=tipo, habilitado=False)

    reintento = Mock()
    reintento.open.side_effect = desactivar
    reintento.send_messages.return_value = 1
    with patch("avisos.correo.get_connection", return_value=reintento):
        [resultado] = enviar_correos_solicitud(
            solicitud.pk, incluir_fallidos=True, circuito=Circuito.FACTURACION,
        )
    assert resultado.estado == EstadoIntencionCorreo.OMITIDO
    assert resultado.codigo == "evento_deshabilitado"
    assert _cliente(usuario).get(reverse("avisos:contador")).json()["no_leidos"] == 1
    reintento.send_messages.assert_not_called()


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


def _preferencias(cliente, *excluir, **extra):
    form = cliente.get(reverse("avisos:lista")).context["preferencias"]
    tipos = [campo.name for _, campos in form.campos_por_grupo() for campo in campos]
    return cliente.post(
        reverse("avisos:guardar_preferencias"),
        {
            "estado_preferencias": form["estado_preferencias"].value(),
            **{tipo: "on" for tipo in tipos if tipo not in excluir},
            **extra,
        },
    )


def test_formulario_previo_no_desactiva_eventos_habilitados_por_un_cambio_de_perfil(escenario):
    titular = escenario.usuarios["a"]
    cliente = _cliente(titular)
    form = cliente.get(reverse("avisos:lista")).context["preferencias"]
    tipos = [campo.name for _, campos in form.campos_por_grupo() for campo in campos]
    nuevo_tipo = TipoAviso.NUEVA_SOLICITUD_FACTURACION
    desactivado = TipoAviso.FACTURA_REGISTRADA
    assert nuevo_tipo not in tipos
    assert desactivado in tipos
    titular.groups.add(*escenario.usuarios["o"].groups.all())

    respuesta = cliente.post(
        reverse("avisos:guardar_preferencias"),
        {
            "estado_preferencias": form["estado_preferencias"].value(),
            **{tipo: "on" for tipo in tipos if tipo != desactivado},
        },
    )

    assert respuesta.status_code == 302
    preferencias = PreferenciaAviso.objects.filter(destinatario=titular)
    assert not preferencias.filter(tipo=nuevo_tipo).exists()
    assert not preferencias.get(tipo=desactivado).habilitado
    assert cliente.get(reverse("avisos:lista")).context["preferencias"][nuevo_tipo].value()


def test_preferencias_solo_permiten_editar_eventos_y_datos_de_la_cuenta(escenario):
    titular = escenario.usuarios["a"]
    operador = escenario.usuarios["o"]
    solicitante = _cliente(titular)
    lector = _cliente(escenario.usuarios["l"])
    ruta = reverse("avisos:guardar_preferencias")
    bandeja = reverse("avisos:lista")
    facturacion = reverse("gestion:configuracion", args=[Circuito.FACTURACION])
    control_preferencias = b'id="avisos-preferencias"'
    assert control_preferencias in solicitante.get(bandeja).content
    assert control_preferencias not in lector.get(bandeja).content
    assert lector.post(ruta).status_code == Client().post(ruta).status_code == 403
    assert _cliente(titular, enforce_csrf_checks=True).post(ruta).status_code == 403

    facultad = Group.objects.get_or_create(name="gestion_configuracion")[0]
    operador.groups.add(facultad)
    gestion = _cliente(operador)
    assert control_preferencias not in gestion.get(facturacion).content
    assert gestion.post(facturacion, {"action": "guardar_preferencias"}).status_code == 400

    tipo_operador = TipoAviso.NUEVA_SOLICITUD_FACTURACION
    tipo_titular = TipoAviso.FACTURA_REGISTRADA
    formulario = solicitante.get(bandeja).context["preferencias"]
    assert tipo_titular in formulario.fields
    assert tipo_operador not in formulario.fields
    assert tipo_titular not in gestion.get(bandeja).context["preferencias"].fields
    guardado = _preferencias(
        solicitante, tipo_titular, destinatario_id=operador.pk,
        estado="no_leidos", **{tipo_operador.value: "on"},
    )
    assert guardado.url == f"{bandeja}?estado=no_leidos&seccion=preferencias#avisos-preferencias"
    assert not PreferenciaAviso.objects.filter(destinatario=operador).exists()
    assert not PreferenciaAviso.objects.filter(tipo=tipo_operador).exists()
    assert not PreferenciaAviso.objects.get(destinatario=titular, tipo=tipo_titular).habilitado


def test_operadores_eligen_aviso_y_reintento_por_cuenta(escenario, datos, mailoutbox):
    operador = escenario.usuarios["o"]
    otra_operadora = escenario.usuarios["l"]
    otra_operadora.groups.add(*operador.groups.all())
    cliente = _cliente(operador)
    tipo_fac = TipoAviso.NUEVA_SOLICITUD_FACTURACION
    tipo_gasto = TipoAviso.NUEVA_SOLICITUD_GASTO
    backend = Mock()
    backend.open.side_effect = OSError("Fallo SMTP sintético")
    with patch("avisos.correo.get_connection", return_value=backend):
        previa = _presentar(escenario, datos)

    guardado = _preferencias(cliente, tipo_fac, tipo_gasto)
    assert guardado.url == "/avisos/?estado=todos&seccion=preferencias#avisos-preferencias"
    reintento = enviar_correos_solicitud(
        previa.pk, incluir_fallidos=True, circuito=Circuito.FACTURACION,
    )
    assert {resultado.codigo for resultado in reintento} == {
        "evento_deshabilitado", "smtp_aceptado",
    }
    previo = Aviso.objects.get(tipo=tipo_fac, solicitud_id=previa.pk, destinatario=operador)
    assert previo.intencion_correo.estado == EstadoIntencionCorreo.OMITIDO
    assert cliente.get(reverse("avisos:contador")).json()["no_leidos"] == 1

    nueva = _presentar(escenario, datos)
    gasto = crear_solicitud_gasto(
        actor=escenario.actores["a"], concepto="Prueba", monto_estimado="20.00",
        unidad_requirente="Laboratorio", centro_costo=asegurar_centro_costo_activo(),
    )
    for tipo, solicitud in ((tipo_fac, nueva), (tipo_gasto, gasto)):
        aviso = Aviso.objects.get(tipo=tipo, solicitud_id=solicitud.pk)
        assert aviso.destinatario_id == otra_operadora.pk
    assert [correo.to for correo in mailoutbox] == [[otra_operadora.email]] * 3

    assert _preferencias(cliente, tipo_gasto).status_code == 302
    assert not PreferenciaAviso.objects.get(destinatario=operador, tipo=tipo_gasto).habilitado
    posterior = _presentar(escenario, datos)
    assert Aviso.objects.filter(tipo=tipo_fac, solicitud_id=posterior.pk).count() == 2


def test_solicitante_configura_sus_avisos_y_puede_cambiar_el_valor_inicial(
    escenario, datos, mailoutbox,
):
    titular = escenario.usuarios["a"]
    otro_titular = escenario.usuarios["b"]
    cliente = _cliente(titular)
    tipo_observacion = TipoAviso.SOLICITUD_FACTURACION_OBSERVADA
    tipo_factura = TipoAviso.FACTURA_REGISTRADA
    PreferenciaAviso.objects.create(tipo=tipo_observacion, habilitado=False)
    form = cliente.get(reverse("avisos:lista")).context["preferencias"]
    assert not form[tipo_observacion].value()
    assert form[tipo_factura].value()
    assert _preferencias(cliente, tipo_factura).status_code == 302

    previa = _presentar(escenario, datos)
    otra = _presentar(escenario, datos, titular="b")
    _factura(escenario, previa, con_pdf=True)
    _factura(escenario, otra, con_pdf=True, numero_externo="2")
    assert Aviso.objects.get(tipo=tipo_factura).destinatario_id == otro_titular.pk
    assert mailoutbox[-1].to == [otro_titular.email]

    with override_settings(AVISOS_EMAIL_ENABLED=False):
        observacion = _observar(escenario, _presentar(escenario, datos))
    aviso = Aviso.objects.get(evento_facturacion_id=observacion.pk)
    assert aviso.tipo == tipo_observacion
    assert aviso.destinatario_id == titular.pk
    assert not hasattr(aviso, "intencion_correo")
    otra_observacion = _observar(escenario, _presentar(escenario, datos, titular="b"))
    assert not Aviso.objects.filter(evento_facturacion_id=otra_observacion.pk).exists()


def test_reversion_de_migraciones_preserva_avisos_anteriores(django_user_model):
    titular = django_user_model.objects.create_user(username="titular-sintetico")
    previo = Aviso.objects.create(
        destinatario=titular, tipo=TipoAviso.NUEVA_SOLICITUD_GASTO, solicitud_id=1,
    )
    intencion_previa = IntencionCorreo.objects.create(aviso=previo)
    for origen_id in (10, 11):
        nuevo = Aviso.objects.create(
            destinatario=titular, tipo=TipoAviso.FACTURA_REGISTRADA, solicitud_id=1,
            origen_facturacion_id=origen_id,
        )
        IntencionCorreo.objects.create(aviso=nuevo)
    PreferenciaAviso.objects.create(tipo=TipoAviso.FACTURA_REGISTRADA, habilitado=False)
    PreferenciaAviso.objects.create(tipo=TipoAviso.FACTURA_REGISTRADA, destinatario=titular)
    finales = MigrationExecutor(connection).loader.graph.leaf_nodes()

    try:
        intermedio = [("avisos", "0007_eventos_facturacion_y_preferencias")]
        executor = MigrationExecutor(connection)
        executor.migrate(intermedio)
        apps = executor.loader.project_state(intermedio).apps
        preferencia = apps.get_model("avisos", "PreferenciaAviso").objects.get()
        assert preferencia.tipo == TipoAviso.FACTURA_REGISTRADA and not preferencia.habilitado

        anterior = [("avisos", "0006_aviso_observacion_facturacion")]
        executor = MigrationExecutor(connection)
        executor.migrate(anterior)
        apps = executor.loader.project_state(anterior).apps
        assert list(apps.get_model("avisos", "Aviso").objects.values_list("pk", flat=True)) == [
            previo.pk,
        ]
        assert list(
            apps.get_model("avisos", "IntencionCorreo").objects.values_list("pk", flat=True),
        ) == [intencion_previa.pk]
    finally:
        MigrationExecutor(connection).migrate(finales)

    assert Aviso.objects.get().pk == previo.pk
    assert IntencionCorreo.objects.get().pk == intencion_previa.pk
