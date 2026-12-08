"""Autorización, concurrencia y reintentos de avisos en los dos circuitos."""

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth.models import Group
from django.core.mail import get_connection
from django.core.management import call_command
from django.db import connections
from django.urls import reverse
from django.utils import timezone

from avisos.configuracion import PreferenciasAvisosForm
from avisos.correo import procesar_intencion_correo
from avisos.models import Aviso, EstadoIntencionCorreo, IntencionCorreo, PreferenciaAviso, TipoAviso
from avisos.services import generar_aviso_facturacion
from facturacion.cobros import verificar_cobro
from gastos.services import crear_solicitud_gasto
from identidad.actividad_usuarios import cambiar_actividad_cuenta
from identidad.models import CuentaLocal
from identidad.services import actor_para_usuario
from tests.facturacion import test_avisos_eventos as eventos
from tests.facturacion.test_avisos_eventos import correo_simulado as correo_simulado
from tests.facturacion.test_avisos_observacion import _fallo_smtp, _presentar
from tests.facturacion.test_cierre import cobro, operador
from tests.facturacion.test_correccion_cobros import corregir

pytestmark = pytest.mark.django_db(transaction=True)


def _gasto(escenario):
    return crear_solicitud_gasto(
        actor=escenario.actores["a"], concepto="Compra de prueba", monto_estimado="20.00",
        unidad_requirente="Laboratorio",
    )


def _datos_formulario(form, *desactivar):
    return {
        "estado_preferencias": form["estado_preferencias"].value(),
        **{
            campo.name: "on"
            for _, campos in form.campos_por_grupo()
            for campo in campos
            if campo.name not in desactivar
        },
    }


@pytest.mark.parametrize("facturacion", [False, True], ids=["gastos", "facturacion"])
def test_suspender_la_cuenta_mientras_conecta_impide_el_envio(
    escenario, datos, settings, django_user_model, facturacion,
):
    settings.LOCAL_IDENTITY_ENABLED = True
    receptor = escenario.usuarios["o"]
    cuenta = CuentaLocal.objects.create(
        user=receptor, nombre_completo="Operadora de prueba", email="operadora@example.invalid",
        estado=CuentaLocal.Estado.APROBADA, email_verificado_en=timezone.now(),
    )
    admin = django_user_model.objects.create_user(username="admin-avisos")
    admin.groups.add(Group.objects.get_or_create(name="local_administracion")[0])
    CuentaLocal.objects.create(
        user=admin, nombre_completo="Administración de prueba", email="admin@example.invalid",
        estado=CuentaLocal.Estado.APROBADA, email_verificado_en=timezone.now(),
    )
    with _fallo_smtp():
        if facturacion:
            _presentar(escenario, datos)
        else:
            _gasto(escenario)
    intencion = IntencionCorreo.objects.get(aviso__destinatario=receptor)
    assert intencion.estado == EstadoIntencionCorreo.FALLIDO

    backend = Mock()
    backend.open.side_effect = lambda: cambiar_actividad_cuenta(
        actor_para_usuario(admin), cuenta.pk, False, "Suspensión de prueba", True,
    )
    with patch("avisos.correo.get_connection", return_value=backend):
        resultado = procesar_intencion_correo(intencion.pk)

    assert (resultado.estado, resultado.codigo) == (EstadoIntencionCorreo.OMITIDO, "sin_permisos")
    backend.send_messages.assert_not_called()
    backend.close.assert_called_once_with()


@pytest.mark.parametrize("cambio", ["perfil", "correo_valido", "correo_invalido"])
def test_envio_revalida_perfil_y_direccion_al_abrir_smtp(escenario, datos, cambio):
    receptor = escenario.usuarios["o"]
    destino = "direccion-vigente@example.invalid" if cambio == "correo_valido" else ""
    with _fallo_smtp():
        _presentar(escenario, datos)
    intencion = IntencionCorreo.objects.get(aviso__destinatario=receptor)

    def actualizar_destino():
        if cambio == "perfil":
            receptor.groups.set(escenario.usuarios["l"].groups.all())
        else:
            receptor.email = destino
            receptor.save(update_fields=["email"])

    backend = Mock()
    backend.open.side_effect = actualizar_destino
    backend.send_messages.return_value = 1
    with patch("avisos.correo.get_connection", return_value=backend):
        resultado = procesar_intencion_correo(intencion.pk)

    if cambio == "correo_valido":
        assert resultado.estado == EstadoIntencionCorreo.ACEPTADO
        assert backend.send_messages.call_args.args[0][0].to == [destino]
        intencion.refresh_from_db()
        assert intencion.direccion_ultimo_intento == destino
    else:
        codigo = "sin_permisos" if cambio == "perfil" else "correo_destinatario_invalido"
        assert resultado.codigo == codigo
        backend.send_messages.assert_not_called()


def test_reactivar_solo_permite_avisos_de_hechos_nuevos(escenario, datos, mailoutbox):
    receptor = escenario.usuarios["o"]
    cliente = eventos._cliente(receptor)
    tipos = (TipoAviso.NUEVA_SOLICITUD_GASTO, TipoAviso.NUEVA_SOLICITUD_FACTURACION)
    with _fallo_smtp():
        _gasto(escenario)
        _presentar(escenario, datos)
    previas = list(IntencionCorreo.objects.all())
    assert len(previas) == 2
    assert all(i.estado == EstadoIntencionCorreo.FALLIDO for i in previas)

    assert eventos._preferencias(cliente, *tipos).status_code == 302
    gasto_silenciado = _gasto(escenario)
    facturacion_silenciada = _presentar(escenario, datos)
    assert Aviso.objects.count() == 2

    assert eventos._preferencias(cliente).status_code == 302
    corte = PreferenciaAviso.objects.get(destinatario=receptor, tipo=tipos[0]).recibir_desde
    assert gasto_silenciado.fecha_creacion < corte
    assert eventos._preferencias(cliente).status_code == 302
    assert PreferenciaAviso.objects.get(destinatario=receptor, tipo=tipos[0]).recibir_desde == corte
    call_command("reintentar_aviso_gasto", gasto_silenciado.pk, stdout=StringIO())
    presentacion = facturacion_silenciada.eventos.get(tipo_evento="PRESENTACION")
    assert generar_aviso_facturacion(tipos[1], presentacion.pk, preparar_correo=True) == 0

    for intencion in previas:
        resultado = procesar_intencion_correo(intencion.pk)
        assert resultado.estado == EstadoIntencionCorreo.OMITIDO
        assert resultado.codigo == "evento_deshabilitado"
    assert Aviso.objects.count() == 2
    assert not mailoutbox

    _gasto(escenario)
    _presentar(escenario, datos)
    assert Aviso.objects.count() == 4
    assert len(mailoutbox) == 2


def test_reactivar_durante_la_conexion_tambien_omite_el_correo_anterior(escenario, datos):
    usuario = escenario.usuarios["o"]
    cliente = eventos._cliente(usuario)
    with _fallo_smtp():
        _presentar(escenario, datos)
    intencion = IntencionCorreo.objects.get(aviso__destinatario=usuario)

    def reactivar():
        assert eventos._preferencias(cliente, intencion.aviso.tipo).status_code == 302
        assert eventos._preferencias(cliente).status_code == 302

    backend = Mock()
    backend.open.side_effect = reactivar
    with patch("avisos.correo.get_connection", return_value=backend):
        resultado = procesar_intencion_correo(intencion.pk)

    assert (resultado.estado, resultado.codigo) == (
        EstadoIntencionCorreo.OMITIDO, "evento_deshabilitado",
    )
    backend.open.assert_called_once_with()
    backend.send_messages.assert_not_called()


@pytest.mark.parametrize("durante_conexion", [False, True])
def test_reintento_omite_cobro_reemplazado_y_conserva_aviso(
    escenario, datos, mailoutbox, durante_conexion,
):
    solicitud = _presentar(escenario, datos)
    with _fallo_smtp():
        anterior = cobro(escenario, solicitud, confirmar=False)
    aviso = Aviso.objects.get(tipo=TipoAviso.COBRO_INFORMADO, origen_facturacion_id=anterior.pk)
    verificar_cobro(
        actor=operador(escenario), numero=solicitud.pk, cobro_id=anterior.pk,
        datos={"resultado": "RECHAZADO", "motivo": "Importe incorrecto"},
    )
    backend = Mock()

    def reemplazar():
        with patch("avisos.correo.get_connection", side_effect=get_connection):
            corregir(escenario, solicitud, anterior)

    if durante_conexion:
        backend.open.side_effect = reemplazar
    else:
        reemplazar()
    with patch("avisos.correo.get_connection", return_value=backend):
        resultado = procesar_intencion_correo(aviso.intencion_correo.pk)

    assert (resultado.estado, resultado.codigo) == (
        EstadoIntencionCorreo.OMITIDO, "cobro_reemplazado",
    )
    assert backend.open.called == durante_conexion
    backend.send_messages.assert_not_called()
    receptor = eventos._cliente(escenario.usuarios["o"])
    assert receptor.get(reverse("avisos:contador")).json()["no_leidos"] == 3
    assert Aviso.objects.filter(tipo=TipoAviso.COBRO_INFORMADO).count() == 2
    assert len(mailoutbox) == 2


def test_guardado_desactualizado_muestra_valores_vigentes(escenario):
    usuario = escenario.usuarios["o"]
    primera = eventos._cliente(usuario)
    segunda = eventos._cliente(usuario)
    bandeja = reverse("avisos:lista")
    guardar = reverse("avisos:guardar_preferencias")
    tipo_a = TipoAviso.NUEVA_SOLICITUD_FACTURACION
    tipo_b = TipoAviso.NUEVA_SOLICITUD_GASTO
    form_a = primera.get(bandeja).context["preferencias"]
    form_b = segunda.get(bandeja).context["preferencias"]

    assert primera.post(guardar, _datos_formulario(form_a, tipo_a)).status_code == 302
    respuesta = segunda.post(guardar, _datos_formulario(form_b, tipo_b), follow=True)

    assert "Revisá los valores actuales y volvé a guardar." in respuesta.content.decode()
    assert not respuesta.context["preferencias"][tipo_a].value()
    assert respuesta.context["preferencias"][tipo_b].value()

    for datos in (
        {"estado_preferencias": form_a["estado_preferencias"].value() + "alterado"},
        _datos_formulario(form_a, tipo_a, tipo_b),
    ):
        otro = eventos._cliente(escenario.usuarios["a"])
        assert otro.post(guardar, datos).status_code == 400


def test_guardados_simultaneos_validan_preferencias_bajo_el_mismo_bloqueo(escenario):
    actor = escenario.actores["o"]
    inicial = PreferenciasAvisosForm(actor=actor)
    inicio = Barrier(2, timeout=10)
    tipos = (TipoAviso.NUEVA_SOLICITUD_FACTURACION, TipoAviso.NUEVA_SOLICITUD_GASTO)

    def guardar(tipo):
        try:
            form = PreferenciasAvisosForm(_datos_formulario(inicial, tipo), actor=actor)
            assert form.is_valid()
            inicio.wait()
            return form.guardar()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        trabajos = [pool.submit(guardar, tipo) for tipo in tipos]
        assert sorted(t.result(timeout=15) for t in trabajos) == [False, True]

    guardadas = PreferenciaAviso.objects.filter(destinatario_id=actor.subject_id, habilitado=False)
    assert guardadas.count() == 1
