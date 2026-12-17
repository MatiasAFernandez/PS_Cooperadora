from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.db import connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from comunes.models import Circuito
from facturacion.models import (
    CambioLimiteMoraFacturacion,
    ConfiguracionMoraFacturacion,
    SolicitudFacturacion,
)
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from gastos.excepciones_deuda import otorgar_excepcion_deuda, revocar_excepcion_deuda
from gastos.models import SolicitudGasto
from gastos.services import DeudaDocumentalBloqueoError, crear_solicitud_gasto
from gestion.permisos import AccionPermiso, CambioPermiso, cambiar_permiso
from identidad.models import AlcanceBloqueoPresentacion, CambioBloqueoPresentacion, CuentaLocal
from identidad.models import TipoCambioPermiso as Tipo
from identidad.services import Actor, actor_para_usuario
from tests.facturacion.test_cierre import aceptar, cobro, factura, resolver
from tests.gastos.test_alertas_deuda_documental import _crear_compra_directa_pagada
from tests.soporte_gastos import asegurar_centro_costo_activo
from tests.soporte_identidad import activar_identidad_local, asegurar_cuenta_local

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def cuentas(settings, tmp_path):
    activar_identidad_local(settings)
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "privado"
    grupos = {
        nombre: Group.objects.get_or_create(name=f"local_{nombre}")[0]
        for nombre in ("administracion", "solicitante")
    }
    resultado = {}
    for nombre, grupo in (("admin", "administracion"), ("titular", "solicitante"),
                          ("otra", "solicitante")):
        email = f"{nombre}@example.invalid"
        user = get_user_model().objects.create_user(username=nombre, email=email)
        user.groups.add(grupos[grupo])
        resultado[nombre] = asegurar_cuenta_local(user, nombre_completo=nombre)
    return resultado


def _cliente(cuenta, **opciones):
    client = Client(**opciones)
    client.force_login(cuenta.user)
    return client


def _guardar(
    client, url, alcance, revision, motivo="Motivo sintético", accion=AccionPermiso.BLOQUEAR,
    cupo=None,
):
    circuitos = Circuito.values if alcance == "AMBOS" else [alcance]
    datos = {"revision": revision}
    for circuito in circuitos:
        prefijo = circuito.lower()
        datos[f"{prefijo}-accion"] = accion
        datos[f"{prefijo}-motivo"] = motivo
        if cupo is not None:
            datos[f"{prefijo}-cupo"] = cupo
    return client.post(url, datos)


def _revision(cuenta):
    evento = CambioBloqueoPresentacion.objects.filter(
        titular=cuenta.user, autor__isnull=False,
    ).first()
    return evento.pk if evento else 0


def test_bloqueo_por_circuito_se_aplica_en_ambas_altas(cuentas, datos):
    titular = cuentas["titular"]
    admin = _cliente(cuentas["admin"])
    client = _cliente(titular)
    otra = _cliente(cuentas["otra"])
    gestion_url = reverse("gestion:permisos_solicitante", args=[titular.pk])
    gasto_url = reverse("gastos:presentar")
    fac_url = reverse("facturacion:presentar")
    centro = asegurar_centro_costo_activo()
    gasto = dict(concepto="Gasto sintético", monto_estimado="123.45",
                 unidad_requirente="Laboratorio", tipo_flujo="COMPRA_DIRECTA",
                 centro_costo=str(centro.pk))
    detalle_fac = client.post(
        fac_url, dict(datos, token_presentacion=emitir_token(actor_para_usuario(titular.user))),
    ).url
    detalle_gasto = client.post(gasto_url, gasto).url
    revisar = (
        (Circuito.FACTURACION, AccionPermiso.BLOQUEAR, False, True),
        (Circuito.GASTO, AccionPermiso.BLOQUEAR, True, True),
        (Circuito.FACTURACION, AccionPermiso.HABILITAR, True, False),
        (Circuito.GASTO, AccionPermiso.HABILITAR, False, False),
    )
    revision = 0
    for alcance, accion, bloquea_gasto, bloquea_fac in revisar:
        token = emitir_token(actor_para_usuario(titular.user))
        assert _guardar(admin, gestion_url, alcance, revision, accion=accion).url == gestion_url
        cambio = CambioBloqueoPresentacion.objects.first()
        assert cambio.autor_id == cuentas["admin"].user_id
        revision = cambio.pk
        alta_gasto = client.get(gasto_url)
        alta_fac = client.get(fac_url)
        assert alta_gasto.status_code == (403 if bloquea_gasto else 200)
        assert alta_fac.status_code == (403 if bloquea_fac else 200)
        assert client.get(detalle_gasto).status_code == client.get(detalle_fac).status_code == 200
        respuesta_gasto = client.post(gasto_url, gasto)
        respuesta_fac = client.post(fac_url, dict(datos, token_presentacion=token))
        assert respuesta_gasto.status_code == (400 if bloquea_gasto else 302)
        assert respuesta_fac.status_code == (400 if bloquea_fac else 302)
        for respuesta, bloqueada in (
            (respuesta_gasto, bloquea_gasto), (alta_gasto, bloquea_gasto),
            (respuesta_fac, bloquea_fac), (alta_fac, bloquea_fac),
        ):
            if bloqueada:
                assert "La administración bloqueó" in respuesta.content.decode()
                assert "Motivo sintético" in respuesta.content.decode()
        assert otra.get(gasto_url).status_code == otra.get(fac_url).status_code == 200

    assert SolicitudGasto.objects.count() == SolicitudFacturacion.objects.operativas().count() == 3
    assert CambioBloqueoPresentacion.objects.count() == 4
    assert "Motivo sintético" in admin.get(gestion_url).content.decode()


def test_administracion_deniega_csrf_permisos_y_ediciones_obsoletas(cuentas):
    titular = cuentas["titular"]
    url = reverse("gestion:permisos_solicitante", args=[titular.pk])
    admin = _cliente(cuentas["admin"])
    solicitante = _cliente(titular)
    csrf = _cliente(cuentas["admin"], enforce_csrf_checks=True)
    gastos = AlcanceBloqueoPresentacion.GASTOS
    ambas = AlcanceBloqueoPresentacion.AMBOS

    assert "Gestionar permisos" in admin.get(reverse("cuentas:usuario_detalle",
                                                    args=[titular.pk])).content.decode()
    assert solicitante.get(url).status_code == 403
    assert _guardar(solicitante, url, gastos, 0).status_code == 403
    assert _guardar(csrf, url, gastos, 0).status_code == 403
    assert _guardar(admin, url, gastos, 0, accion="invalida").status_code == 400
    assert _guardar(admin, url, gastos, 0, accion=AccionPermiso.HABILITAR).status_code == 409
    assert not CambioBloqueoPresentacion.objects.exists()

    assert _guardar(admin, url, gastos, 0, motivo="  ").status_code == 302
    assert _guardar(admin, url, gastos, 0).status_code == 409
    assert _guardar(admin, url, ambas, 0).status_code == 409
    evento = CambioBloqueoPresentacion.objects.get()
    assert evento.alcance == gastos and evento.motivo == ""


def _solicitudes_facturacion(escenario, datos, cantidad):
    actor = escenario.actores["a"]
    return [
        presentar_solicitud_facturacion(
            actor=actor, datos=datos, token_presentacion=emitir_token(actor),
        )
        for _ in range(cantidad)
    ]


@pytest.mark.parametrize("guardar_configuracion", [False, True])
def test_mora_desactivada_por_defecto_permite_presentar(escenario, datos, guardar_configuracion):
    if guardar_configuracion:
        ConfiguracionMoraFacturacion.objects.create(pk=1, limite_solicitudes=2)
    cliente = Client()
    cliente.force_login(escenario.usuarios["a"])
    for numero, solicitud in enumerate(_solicitudes_facturacion(escenario, datos, 3), 1):
        factura(escenario, solicitud, numero=numero)

    nueva_url = reverse("facturacion:presentar")
    assert cliente.get(nueva_url).status_code == 200
    token = emitir_token(escenario.actores["a"])
    assert cliente.post(nueva_url, dict(datos, token_presentacion=token)).status_code == 302


def test_mora_bloquea_el_alta_y_permite_registrar_un_cobro(escenario, datos):
    ConfiguracionMoraFacturacion.objects.create(pk=1, bloqueo_activo=True)
    cliente, otra = Client(), Client()
    cliente.force_login(escenario.usuarios["a"])
    otra.force_login(escenario.usuarios["b"])
    sin_factura, primera, segunda, tercera = _solicitudes_facturacion(escenario, datos, 4)
    nueva_url = reverse("facturacion:presentar")
    factura(escenario, primera, numero=1)
    factura(escenario, segunda, numero=2)
    factura(escenario, segunda, numero=4, tipo="NOTA_CREDITO", importe="1.00")
    assert cliente.get(nueva_url).status_code == 200

    factura(escenario, tercera, numero=3)
    respuesta = cliente.get(nueva_url)
    assert respuesta.status_code == 403
    assert "con factura y sin cobros (3)" in respuesta.content.decode()
    token = emitir_token(escenario.actores["a"])
    respuesta = cliente.post(nueva_url, dict(datos, token_presentacion=token))
    assert respuesta.status_code == 400
    assert "con factura y sin cobros (3)" in respuesta.content.decode()
    assert SolicitudFacturacion.objects.count() == 4
    assert otra.get(nueva_url).status_code == 200
    assert cliente.get(reverse("facturacion:detalle", args=[sin_factura.pk])).status_code == 200
    assert cliente.get(reverse("facturacion:registrar_cobro", args=[primera.pk])).status_code == 200

    registro = cobro(escenario, primera, confirmar=False)
    assert registro.resultado == "PENDIENTE"
    assert cliente.get(nueva_url).status_code == 200
    assert cliente.post(nueva_url, dict(datos, token_presentacion=token)).status_code == 302


def test_administrador_configura_el_umbral_y_una_anulada_deja_de_contar(escenario, datos):
    titular, admin = Client(), Client()
    titular.force_login(escenario.usuarios["a"])
    operador = escenario.usuarios["o"]
    admin.force_login(operador)
    config_url = reverse("gestion:configuracion", args=["GASTO"])
    parametros_url = f"{config_url}?seccion=parametros"
    nueva_url = reverse("facturacion:presentar")
    activar = {
        "action": "actualizar_mora_facturacion",
        "bloqueo_activo": "on",
        "limite_solicitudes": "2",
    }
    assert admin.post(config_url, activar).status_code == 403
    operador.groups.add(Group.objects.get_or_create(name="gestion_configuracion")[0])
    redireccion = admin.get(reverse("gestion:permisos"))
    assert redireccion.status_code == 302 and redireccion.url == parametros_url
    pagina = admin.get(config_url, {"seccion": "parametros"})
    assert pagina.status_code == 200
    interruptor = pagina.context["mora_facturacion_form"]["bloqueo_activo"]
    assert interruptor.value() is False
    assert 'role="switch"' in str(interruptor)
    assert pagina.context["mora_facturacion_form"]["limite_solicitudes"].value() == 3
    assert pagina.context["mora_gastos_form"]["max_tramites_vencidos"].value() == 2
    assert "Bloqueo por mora — Gastos" in pagina.content.decode()
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(operador)
    assert csrf.post(config_url, activar).status_code == 403
    invalida = admin.post(
        config_url, dict(activar, limite_solicitudes="0"),
    )
    assert invalida.status_code == 400 and invalida.context["seccion"] == "parametros"
    assert admin.post(
        config_url, dict(activar, limite_solicitudes="2.5"),
    ).status_code == 400
    assert not ConfiguracionMoraFacturacion.objects.exists()

    primera, segunda = _solicitudes_facturacion(escenario, datos, 2)
    respaldo = factura(escenario, primera, numero=1).documento
    factura(escenario, segunda, numero=2)
    assert admin.post(config_url, activar).url == f"{parametros_url}#bloqueo-mora-facturacion"
    assert titular.get(nueva_url).status_code == 403
    assert admin.get(parametros_url).context["mora_facturacion_form"]["bloqueo_activo"].value()
    assert admin.post(config_url, dict(activar, limite_solicitudes="4")).status_code == 302
    assert titular.get(nueva_url).status_code == 200
    assert admin.post(config_url, activar).status_code == 302
    assert titular.get(nueva_url).status_code == 403
    assert admin.post(
        config_url, {"action": "actualizar_mora_facturacion", "limite_solicitudes": "2"},
    ).status_code == 302
    assert titular.get(nueva_url).status_code == 200
    token = emitir_token(escenario.actores["a"])
    assert titular.post(nueva_url, dict(datos, token_presentacion=token)).status_code == 302
    assert admin.post(config_url, activar).status_code == 302
    assert admin.post(config_url, activar).status_code == 302
    assert titular.get(nueva_url).status_code == 403
    configuracion = ConfiguracionMoraFacturacion.objects.get()
    assert configuracion.bloqueo_activo and configuracion.limite_solicitudes == 2
    assert list(CambioLimiteMoraFacturacion.objects.values_list(
        "bloqueo_anterior", "bloqueo_nuevo", "anterior", "nuevo",
    )) == [
        (False, True, 2, 2), (True, False, 2, 2), (True, True, 4, 2),
        (True, True, 2, 4), (False, True, 3, 2),
    ]
    assert "Bloqueo por mora — Facturación" not in admin.get(
        reverse("gestion:configuracion", args=["FACTURACION"]),
    ).content.decode()

    aceptar(escenario, respaldo)
    resolver(escenario, primera, accion="anular")
    assert titular.get(nueva_url).status_code == 200


def test_listado_filtra_por_nombre_correo_y_circuito(cuentas):
    otra = cuentas["otra"]
    otra.user.groups.set([Group.objects.create(name="gastos_solicitante")])
    titular = cuentas["titular"]
    titular.user.groups.set([Group.objects.create(name="facturacion_solicitante")])
    client = _cliente(cuentas["admin"])
    url = reverse("gestion:permisos")

    def ids(**filtros):
        respuesta = client.get(url, filtros)
        assert respuesta.status_code == 200
        return {cuenta.pk for cuenta, _ in respuesta.context["filas"]}

    assert ids() == {otra.user_id, titular.user_id}
    assert ids(circuito=Circuito.GASTO) == {otra.user_id}
    assert ids(circuito=Circuito.FACTURACION) == {titular.user_id}
    assert ids(q="OTRA@EXAMPLE") == {otra.user_id}
    assert ids(q="TITULAR") == {titular.user_id}
    assert ids(q="titular", circuito=Circuito.GASTO) == set()
    titular.estado = CuentaLocal.Estado.PENDIENTE
    titular.save(update_fields=["estado"])
    pendiente = client.get(url, {"q": "titular"}).content.decode()
    assert "Cuenta pendiente" in pendiente and "Habilitado" in pendiente
    titular.estado = CuentaLocal.Estado.APROBADA
    titular.save(update_fields=["estado"])
    assert _cliente(titular).get(url).status_code == 403
    detalle = reverse("gestion:permisos_solicitante", args=[titular.pk])
    assert _guardar(client, detalle, Circuito.GASTO, 0).status_code == 400


def test_conserva_bloqueo_y_autor_anteriores(cuentas):
    titular, admin = cuentas["titular"], cuentas["admin"]
    anterior = CambioBloqueoPresentacion.objects.create(
        titular=titular.user, autor=admin.user, alcance=Circuito.GASTO, motivo="Decisión anterior",
    )
    solicitante, administrador = _cliente(titular), _cliente(admin)
    detalle = reverse("gestion:permisos_solicitante", args=[titular.pk])
    assert solicitante.get(reverse("gastos:presentar")).status_code == 403
    assert solicitante.get(reverse("facturacion:presentar")).status_code == 200
    assert "Decisión anterior" in administrador.get(detalle).content.decode()
    assert _guardar(
        administrador, detalle, Circuito.GASTO, anterior.pk, accion=AccionPermiso.HABILITAR,
    ).status_code == 302
    assert solicitante.get(reverse("gastos:presentar")).status_code == 200
    assert CambioBloqueoPresentacion.objects.filter(titular=titular.user).count() == 2


def test_guardado_simultaneo_revalida_los_dos_circuitos_en_una_transaccion(cuentas):
    titular, admin = cuentas["titular"], _cliente(cuentas["admin"])
    detalle = reverse("gestion:permisos_solicitante", args=[titular.pk])

    def acciones():
        pagina = admin.get(detalle)
        resultado = []
        for estado, form in pagina.context["paneles"]:
            accion = form["accion"]
            html = accion.as_widget()
            assert 'type="checkbox"' in html and "checked" not in html
            assert "cupo" not in form.fields
            resultado.append((estado.circuito, accion.label, form.fields["accion"].widget.accion))
        return resultado

    assert acciones() == [
        (circuito, "Bloquear solicitudes", AccionPermiso.BLOQUEAR) for circuito in Circuito.values
    ]
    assert admin.post(detalle, {"revision": 0}).status_code == 302
    assert not CambioBloqueoPresentacion.objects.filter(titular=titular.user).exists()
    assert _guardar(admin, detalle, Circuito.GASTO, 0).status_code == 302
    assert acciones() == [
        (Circuito.GASTO, "Habilitar presentaciones", AccionPermiso.HABILITAR),
        (Circuito.FACTURACION, "Bloquear solicitudes", AccionPermiso.BLOQUEAR),
    ]
    edicion = {
        "revision": _revision(titular),
        "gasto-accion": AccionPermiso.HABILITAR,
        "gasto-motivo": "Se resolvió la revisión",
        "facturacion-accion": AccionPermiso.HABILITAR,
    }
    assert admin.post(detalle, edicion).status_code == 409
    assert _cliente(titular).get(reverse("gastos:presentar")).status_code == 403
    edicion["facturacion-accion"] = AccionPermiso.BLOQUEAR
    assert admin.post(detalle, edicion).status_code == 302
    assert acciones() == [
        (Circuito.GASTO, "Bloquear solicitudes", AccionPermiso.BLOQUEAR),
        (Circuito.FACTURACION, "Habilitar presentaciones", AccionPermiso.HABILITAR),
    ]
    assert CambioBloqueoPresentacion.objects.filter(
        titular=titular.user, tipo=Tipo.RETIRO, motivo="Se resolvió la revisión",
    ).count() == 1


def test_lista_desplazable_incluye_solicitantes_mas_alla_de_las_cinco_filas(cuentas):
    grupo = cuentas["titular"].user.groups.get()
    for numero in range(6):
        usuario = get_user_model().objects.create_user(username=f"solicitante_{numero}")
        usuario.groups.add(grupo)
        CuentaLocal.objects.create(
            user=usuario, email=f"persona-{numero}@example.invalid",
            nombre_completo=f"Sintético {numero}",
        )
    respuesta = _cliente(cuentas["admin"]).get(reverse("gestion:permisos"))
    assert len(respuesta.context["filas"]) == 8
    html = respuesta.content.decode()
    assert 'aria-label="Listado de solicitantes"' in html
    assert "Sintético 5" in html


def test_cupo_concurrente_gasta_solo_una_alta_por_circuito(escenario, cuentas, datos):
    titular, admin = cuentas["titular"], _cliente(cuentas["admin"])
    gestion = reverse("gestion:permisos_solicitante", args=[titular.pk])
    actor = actor_para_usuario(titular.user)
    anterior = presentar_solicitud_facturacion(
        actor=actor, datos=datos, token_presentacion=emitir_token(actor),
    )
    assert _guardar(admin, gestion, "AMBOS", 0).status_code == 302
    ConfiguracionMoraFacturacion.objects.create(pk=1, bloqueo_activo=True, limite_solicitudes=1)
    factura(escenario, anterior, numero=1)
    for numero in range(3):
        _crear_compra_directa_pagada(
            titular.user, f"Compra vencida {numero}", timezone.localdate() - timedelta(days=60),
        )
    for cupo in ("0", "1.5"):
        assert _guardar(
            admin, gestion, "AMBOS", _revision(titular), accion=AccionPermiso.HABILITAR, cupo=cupo,
        ).status_code == 400
    assert _guardar(
        admin, gestion, "AMBOS", _revision(titular), accion=AccionPermiso.HABILITAR,
    ).status_code == 302
    fac_url = reverse("facturacion:presentar")
    post_valido = dict(datos, token_presentacion=emitir_token(actor))
    client = _cliente(titular)
    assert client.post(fac_url, {**post_valido, "importe_factura": "-1"}).status_code == 400
    assert client.get(fac_url).status_code == 200
    clientes = [_cliente(titular) for _ in range(2)]
    turno = Barrier(2, timeout=10)

    def enviar(cliente):
        try:
            token = emitir_token(actor)
            turno.wait()
            return cliente.post(fac_url, dict(datos, token_presentacion=token)).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(enviar, clientes)) == [302, 400]
    assert SolicitudFacturacion.objects.operativas().count() == 2
    assert client.get(fac_url).status_code == 403
    assert "última habilitación temporal" in client.get(fac_url).content.decode()
    gastos = reverse("gastos:presentar")
    bandeja_gastos = reverse("gastos:lista")
    assert not client.get(bandeja_gastos).context["resumen_deuda"].tiene_bloqueo
    assert client.get(gastos).status_code == 200
    centro = asegurar_centro_costo_activo()
    assert client.post(gastos, {
        "concepto": "Compra sintética", "monto_estimado": "25.00",
        "unidad_requirente": "Laboratorio", "tipo_flujo": "COMPRA_DIRECTA",
        "centro_costo": str(centro.pk),
    }).status_code == 302
    respuesta = client.get(gastos)
    assert respuesta.context["resumen_deuda"].tiene_bloqueo
    assert "última habilitación temporal" in respuesta.content.decode()
    assert client.get(bandeja_gastos).context["resumen_deuda"].tiene_bloqueo
    cobro(SimpleNamespace(actores={"a": actor}), anterior, confirmar=False)
    assert client.get(fac_url).status_code == 200
    assert set(CambioBloqueoPresentacion.objects.filter(
        titular=titular.user, tipo=Tipo.FIN_CUPO,
    ).values_list("alcance", flat=True)) == set(Circuito.values)


def test_servicio_de_gastos_audita_el_rechazo_y_muestra_el_cupo(cuentas):
    titular = cuentas["titular"]
    actor = actor_para_usuario(titular.user)
    admin = _cliente(cuentas["admin"])
    client = _cliente(titular)
    detalle = reverse("gestion:permisos_solicitante", args=[titular.pk])
    alta = reverse("gastos:presentar")
    bandeja = reverse("gastos:lista")
    fecha_pago = timezone.localdate() - timedelta(days=60)
    for numero in range(3):
        _crear_compra_directa_pagada(titular.user, f"Compra vencida {numero}", fecha_pago)

    centro = asegurar_centro_costo_activo()
    datos = dict(actor=actor, concepto="Gasto sintético", monto_estimado="25.00",
                 unidad_requirente="Laboratorio", centro_costo=centro)
    eventos = CambioBloqueoPresentacion.objects.filter(titular=titular.user, alcance=Circuito.GASTO)
    for _ in range(2):
        with pytest.raises(DeudaDocumentalBloqueoError) as error:
            crear_solicitud_gasto(**datos)
        assert len(error.value.solicitudes_en_mora) == 3
    assert eventos.filter(tipo=Tipo.MORA).count() == 1
    assert SolicitudGasto.objects.filter(solicitante=titular.user).count() == 3

    motivo = "Concesión sintética para dos altas"
    respuesta = _guardar(admin, detalle, Circuito.GASTO, _revision(titular), motivo=motivo,
                         accion=AccionPermiso.HABILITAR, cupo=2)
    assert respuesta.status_code == 302
    for url in (alta, bandeja):
        assert "Te quedan 2 solicitudes en el cupo temporal." in client.get(url).content.decode()

    crear_solicitud_gasto(**datos)
    assert "Te queda 1 solicitud en el cupo temporal." in client.get(alta).content.decode()
    crear_solicitud_gasto(**datos)
    with pytest.raises(DeudaDocumentalBloqueoError, match=motivo):
        crear_solicitud_gasto(**datos)
    assert eventos.filter(tipo=Tipo.FIN_CUPO).count() == 1
    assert eventos.filter(tipo=Tipo.MORA).count() == 2
    assert SolicitudGasto.objects.filter(solicitante=titular.user).count() == 5


def test_gestion_distingue_la_excepcion_por_urgencia_vigente(cuentas, settings):
    settings.GASTOS_EXCEPCIONES_DEUDA_ENABLED = True
    titular = cuentas["titular"]
    admin = _cliente(cuentas["admin"])
    detalle = reverse("gestion:permisos_solicitante", args=[titular.pk])
    lista = reverse("gestion:permisos")
    gestor = Actor(cuentas["admin"].user_id, frozenset({
        "gastos.consultar_todas", "gastos.gestionar_excepciones_deuda",
    }))
    fecha_pago = timezone.localdate() - timedelta(days=60)
    for numero in range(3):
        _crear_compra_directa_pagada(titular.user, f"Compra vencida {numero}", fecha_pago)

    excepcion = otorgar_excepcion_deuda(
        actor=gestor, titular_id=titular.user_id, motivo="Urgencia sintética",
        vence_en=timezone.now() + timedelta(days=2),
    )
    assert "Habilitado por excepción" in admin.get(lista).content.decode()
    assert "Excepción por urgencia vigente hasta el" in admin.get(detalle).content.decode()
    assert _guardar(admin, detalle, Circuito.GASTO, _revision(titular)).status_code == 302
    assert "Habilitado por excepción" not in admin.get(lista).content.decode()
    assert "Excepción por urgencia vigente hasta el" in admin.get(detalle).content.decode()

    revocar_excepcion_deuda(actor=gestor, titular_id=titular.user_id, excepcion_id=excepcion.pk,
                           motivo="Revocación sintética")
    respuesta = admin.get(detalle).content.decode()
    assert "Excepción por urgencia vigente hasta el" not in respuesta
    assert "rendición de factura definitiva vencida" in respuesta


def test_perdon_historico_de_gastos_preserva_pendientes(cuentas):
    titular, admin = cuentas["titular"], _cliente(cuentas["admin"])
    client = _cliente(titular)
    gestion = reverse("gestion:permisos_solicitante", args=[titular.pk])
    nueva = reverse("gastos:presentar")
    fecha_pago = timezone.localdate() - timedelta(days=60)

    for numero in range(3):
        _crear_compra_directa_pagada(titular.user, f"Compra anterior {numero}", fecha_pago)
    respuesta = admin.get(reverse("gestion:permisos"))
    assert "Bloqueado" in respuesta.content.decode()
    assert admin.get(gestion).context["estados"][0].bloqueado
    eventos_mora = CambioBloqueoPresentacion.objects.filter(titular=titular.user, tipo=Tipo.MORA)
    # DB-03: las lecturas GET en Permisos no generan escrituras en base de datos.
    assert eventos_mora.count() == 0
    assert client.get(nueva).context["resumen_deuda"].tiene_bloqueo
    assert eventos_mora.count() == 1

    CambioBloqueoPresentacion.objects.create(
        titular=titular.user, autor=cuentas["admin"].user, alcance=Circuito.GASTO,
        tipo=Tipo.PERDON, motivo="Permiso anterior al cambio de interfaz",
    )
    resumen = client.get(nueva).context["resumen_deuda"]
    assert resumen.total_en_mora == 3
    assert not resumen.tiene_bloqueo

    for numero in range(3):
        _crear_compra_directa_pagada(titular.user, f"Compra posterior {numero}", fecha_pago)
        resumen = client.get(nueva).context["resumen_deuda"]
        assert resumen.tiene_bloqueo == (numero == 2)
    assert len(resumen.en_mora_para_bloqueo) == 3
    assert resumen.total_en_mora == 6
    assert eventos_mora.count() == 2


def test_cupo_por_mora_facturacion_deja_de_bloquear_si_se_regulariza(escenario, cuentas, datos):
    ConfiguracionMoraFacturacion.objects.create(pk=1, bloqueo_activo=True)
    titular, admin = cuentas["titular"], _cliente(cuentas["admin"])
    actor = actor_para_usuario(titular.user)
    client = _cliente(titular)
    gestion = reverse("gestion:permisos_solicitante", args=[titular.pk])
    nueva = reverse("facturacion:presentar")
    solicitudes = [
        presentar_solicitud_facturacion(
            actor=actor, datos=datos, token_presentacion=emitir_token(actor),
        )
        for _ in range(3)
    ]
    for numero, solicitud in enumerate(solicitudes, 1):
        factura(escenario, solicitud, numero=numero)
    respuesta_solicitante = client.get(nueva)
    assert respuesta_solicitante.status_code == 403
    assert "Registrá los cobros en tus trámites para volver a presentar." in (
        respuesta_solicitante.content.decode()
    )
    respuesta_admin = admin.get(gestion)
    assert respuesta_admin.status_code == 200
    aviso_admin = (
        "La cuenta alcanzó el límite de solicitudes abiertas con factura y sin cobros (3)."
    )
    assert f'<p class="gestion-section-sub">{aviso_admin}</p>' in respuesta_admin.content.decode()
    por_circuito = {estado.circuito: form for estado, form in respuesta_admin.context["paneles"]}
    assert "cupo" not in por_circuito[Circuito.GASTO].fields
    assert por_circuito[Circuito.FACTURACION]["cupo"].value() == 1
    assert _guardar(
        admin, gestion, Circuito.FACTURACION, 0, accion=AccionPermiso.HABILITAR, cupo=2,
    ).status_code == 302
    assert all(
        "cupo" not in form.fields for _, form in admin.get(gestion).context["paneles"]
    )
    for _ in range(2):
        assert client.get(nueva).status_code == 200
        assert client.post(
            nueva, dict(datos, token_presentacion=emitir_token(actor)),
        ).status_code == 302
    respuesta = client.get(nueva)
    assert respuesta.status_code == 403
    assert "Motivo sintético" in respuesta.content.decode()
    respuesta_post = client.post(nueva, dict(datos, token_presentacion=emitir_token(actor)))
    assert respuesta_post.status_code == 400
    assert "Motivo sintético" in respuesta_post.content.decode()
    eventos = CambioBloqueoPresentacion.objects.filter(titular=titular.user)
    assert eventos.filter(tipo=Tipo.MORA).count() == 2
    cobro(SimpleNamespace(actores={"a": actor}), solicitudes[0], confirmar=False)
    assert client.get(nueva).status_code == 200
    assert eventos.filter(tipo=Tipo.FIN_MORA).count() == 2


def test_perdon_historico_facturacion_excluye_solicitudes_anteriores(escenario, cuentas, datos):
    titular = cuentas["titular"]
    actor = actor_para_usuario(titular.user)
    nueva = reverse("facturacion:presentar")
    client = _cliente(titular)
    ConfiguracionMoraFacturacion.objects.create(pk=1, bloqueo_activo=True, limite_solicitudes=2)

    def presentar_con_factura(numero):
        solicitud = presentar_solicitud_facturacion(
            actor=actor, datos=datos, token_presentacion=emitir_token(actor),
        )
        return factura(escenario, solicitud, numero=numero)

    presentar_con_factura(1)
    presentar_con_factura(2)
    assert client.get(nueva).status_code == 403
    CambioBloqueoPresentacion.objects.create(
        titular=titular.user, autor=cuentas["admin"].user, alcance=Circuito.FACTURACION,
        tipo=Tipo.PERDON, motivo="Permiso anterior al cambio de interfaz",
    )
    assert client.get(nueva).status_code == 200
    presentar_con_factura(3)
    assert client.get(nueva).status_code == 200
    presentar_con_factura(4)
    assert client.get(nueva).status_code == 403
    assert SolicitudFacturacion.objects.operativas().count() == 4


def test_administrador_local_lista_y_gestiona_solicitantes(escenario, datos):
    usuario_admin = get_user_model().objects.create_user(username="admin_local_sintetico")
    usuario_admin.groups.add(Group.objects.get(name="local_administracion"))
    admin = _cliente(asegurar_cuenta_local(usuario_admin))

    titular = escenario.usuarios["a"]
    cuenta = titular.cuenta_local
    cuenta.nombre_completo = "Ana Sintética"
    cuenta.save(update_fields=["nombre_completo"])
    otra = escenario.usuarios["b"]
    otra.groups.remove(Group.objects.get(name="facturacion_solicitante"))
    url = reverse("gestion:permisos")
    detalle = reverse("gestion:permisos_solicitante", args=[cuenta.pk])

    pagina = admin.get(url)
    assert pagina.status_code == 200
    assert {cuenta.pk for cuenta, _ in pagina.context["filas"]} == {titular.pk, otra.pk}
    html = pagina.content.decode()
    assert all(
        texto in html
        for texto in ("Solicitante", "Permisos por circuito", titular.email, detalle)
    )
    for filtro in ({"q": "ANA SINTÉTICA"}, {"q": titular.email.upper()},
                   {"circuito": Circuito.FACTURACION}):
        respuesta = admin.get(url, filtro)
        assert [cuenta.pk for cuenta, _ in respuesta.context["filas"]] == [titular.pk]
    assert len(admin.get(url, {"circuito": Circuito.GASTO}).context["filas"]) == 2

    operador = escenario.usuarios["o"]
    operador.groups.add(Group.objects.get(name="gestion_configuracion"))
    config = Client()
    config.force_login(operador)
    resp_cfg = config.get(url)
    assert resp_cfg.status_code == 302
    assert resp_cfg.url == f"{reverse('gestion:configuracion', args=['GASTO'])}?seccion=parametros"
    assert config.get(detalle).status_code == 403
    assert _guardar(config, detalle, "AMBOS", 0).status_code == 403

    client = Client()
    client.force_login(titular)
    gasto_url = reverse("gastos:presentar")
    facturacion_url = reverse("facturacion:presentar")
    assert _guardar(admin, detalle, "AMBOS", 0).status_code == 302
    assert client.get(gasto_url).status_code == client.get(facturacion_url).status_code == 403

    revision = CambioBloqueoPresentacion.objects.filter(titular=titular).first().pk
    assert _guardar(
        admin, detalle, Circuito.FACTURACION, revision, accion=AccionPermiso.HABILITAR,
    ).status_code == 302
    datos = dict(datos, token_presentacion=emitir_token(escenario.actores["a"]))
    assert client.post(facturacion_url, datos).status_code == 302
    assert client.get(facturacion_url).status_code == 200
    assert client.get(gasto_url).status_code == 403
    assert "Bloqueo manual retirado" in admin.get(detalle).content.decode()
    decisiones = CambioBloqueoPresentacion.objects.filter(titular=titular, autor=usuario_admin)
    assert decisiones.count() == 3


def test_permisos_requiere_cuenta_local_y_perfil_solicitante(cuentas):
    administrador = cuentas["admin"]
    titular = cuentas["titular"]
    ajeno = get_user_model().objects.create_user(
        username="solicitante_sin_cuenta", email="sin.cuenta@example.invalid",
    )
    ajeno.groups.add(*titular.user.groups.all())
    esperados = {titular.user_id, cuentas["otra"].user_id}
    accesible = reverse("gestion:permisos_solicitante", args=[titular.pk])
    restringido = reverse("gestion:permisos_solicitante", args=[administrador.pk])
    client = _cliente(administrador)
    url = reverse("gestion:permisos")
    for circuito in ("", *Circuito.values):
        pagina = client.get(url, {"circuito": circuito})
        assert pagina.status_code == 200
        assert {cuenta.pk for cuenta, _ in pagina.context["filas"]} == esperados
    assert client.get(url, {"q": ajeno.email}).context["filas"] == []
    assert client.get(accesible).status_code == 200
    assert client.get(restringido).status_code == 404
    assert _guardar(client, restringido, Circuito.GASTO, 0).status_code == 404
    with pytest.raises(PermissionDenied):
        cambiar_permiso(
            actor=actor_para_usuario(administrador.user), titular_id=ajeno.pk, revision=0,
            cambios_por_circuito={Circuito.GASTO: CambioPermiso(AccionPermiso.BLOQUEAR)},
        )
    assert not CambioBloqueoPresentacion.objects.filter(titular=ajeno).exists()
