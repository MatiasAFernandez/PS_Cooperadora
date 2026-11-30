import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from facturacion.models import SolicitudFacturacion
from facturacion.workflow import emitir_token
from gastos.models import SolicitudGasto
from identidad.models import AlcanceBloqueoPresentacion, CambioBloqueoPresentacion, CuentaLocal
from identidad.services import actor_para_usuario

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def cuentas(settings, tmp_path):
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "privado"
    grupos = {
        nombre: Group.objects.create(name=f"local_{nombre}")
        for nombre in ("administracion", "solicitante")
    }
    resultado = {}
    for nombre, grupo in (("admin", "administracion"), ("titular", "solicitante"),
                          ("otra", "solicitante")):
        email = f"{nombre}@example.invalid"
        user = get_user_model().objects.create_user(username=nombre, email=email)
        user.groups.add(grupos[grupo])
        resultado[nombre] = CuentaLocal.objects.create(
            user=user, email=email, nombre_completo=nombre,
            estado=CuentaLocal.Estado.APROBADA, email_verificado_en=timezone.now(),
        )
    return resultado


def _cliente(cuenta, **opciones):
    client = Client(**opciones)
    client.force_login(cuenta.user)
    return client


def _guardar(client, url, alcance, revision, motivo="Motivo sintético"):
    return client.post(url, dict(alcance=alcance, motivo=motivo, revision=revision))


def test_bloqueo_por_circuito_se_aplica_en_ambas_altas(cuentas, datos):
    titular = cuentas["titular"]
    admin = _cliente(cuentas["admin"])
    client = _cliente(titular)
    otra = _cliente(cuentas["otra"])
    gestion_url = reverse("cuentas:usuario_bloqueo_presentacion", args=[titular.pk])
    ficha_url = reverse("cuentas:usuario_detalle", args=[titular.pk])
    gasto_url = reverse("gastos:presentar")
    fac_url = reverse("facturacion:presentar")
    gasto = dict(concepto="Gasto sintético", monto_estimado="123.45",
                 unidad_requirente="Laboratorio", tipo_flujo="COMPRA_DIRECTA")
    detalle_fac = client.post(
        fac_url, dict(datos, token_presentacion=emitir_token(actor_para_usuario(titular.user))),
    ).url
    detalle_gasto = client.post(gasto_url, gasto).url
    revisar = (
        (AlcanceBloqueoPresentacion.FACTURACION, False, True),
        (AlcanceBloqueoPresentacion.AMBOS, True, True),
        (AlcanceBloqueoPresentacion.GASTOS, True, False),
        (AlcanceBloqueoPresentacion.NINGUNO, False, False),
    )
    revision = 0
    for alcance, bloquea_gasto, bloquea_fac in revisar:
        token = emitir_token(actor_para_usuario(titular.user))
        assert _guardar(admin, gestion_url, alcance, revision).url == ficha_url
        cambio = CambioBloqueoPresentacion.objects.first()
        assert cambio.autor_id == cuentas["admin"].user_id
        revision = cambio.pk
        assert client.get(gasto_url).status_code == (403 if bloquea_gasto else 200)
        assert client.get(fac_url).status_code == (403 if bloquea_fac else 200)
        assert client.get(detalle_gasto).status_code == client.get(detalle_fac).status_code == 200
        respuesta_gasto = client.post(gasto_url, gasto)
        respuesta_fac = client.post(fac_url, dict(datos, token_presentacion=token))
        assert respuesta_gasto.status_code == (400 if bloquea_gasto else 302)
        assert respuesta_fac.status_code == (400 if bloquea_fac else 302)
        for respuesta, bloqueada in ((respuesta_gasto, bloquea_gasto),
                                    (respuesta_fac, bloquea_fac)):
            if bloqueada:
                assert "La administración bloqueó" in respuesta.content.decode()
        assert otra.get(gasto_url).status_code == otra.get(fac_url).status_code == 200

    assert SolicitudGasto.objects.count() == SolicitudFacturacion.objects.operativas().count() == 3
    assert CambioBloqueoPresentacion.objects.count() == 4
    assert "Motivo sintético" in admin.get(gestion_url).content.decode()


def test_administracion_deniega_csrf_permisos_y_ediciones_obsoletas(cuentas):
    titular = cuentas["titular"]
    url = reverse("cuentas:usuario_bloqueo_presentacion", args=[titular.pk])
    admin = _cliente(cuentas["admin"])
    solicitante = _cliente(titular)
    csrf = _cliente(cuentas["admin"], enforce_csrf_checks=True)
    gastos = AlcanceBloqueoPresentacion.GASTOS
    ambas = AlcanceBloqueoPresentacion.AMBOS

    assert "Gestionar bloqueos" in admin.get(reverse("cuentas:usuario_detalle",
                                                    args=[titular.pk])).content.decode()
    assert solicitante.get(url).status_code == 403
    assert _guardar(solicitante, url, gastos, 0).status_code == 403
    assert _guardar(csrf, url, gastos, 0).status_code == 403
    assert _guardar(admin, url, "INVALIDO", 0).status_code == 400
    assert _guardar(admin, url, gastos, 0, motivo="  ").status_code == 400
    assert not CambioBloqueoPresentacion.objects.exists()

    assert _guardar(admin, url, gastos, 0).status_code == 302
    assert _guardar(admin, url, gastos, 0).status_code == 302
    assert _guardar(admin, url, ambas, 0).status_code == 409
    assert CambioBloqueoPresentacion.objects.get().alcance == gastos
