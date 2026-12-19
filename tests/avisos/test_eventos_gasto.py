"""Avisos operativos de Gastos desde sus productores hasta la bandeja y el correo."""

from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.core.mail.backends.locmem import EmailBackend
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from avisos.correo import procesar_intencion_correo
from avisos.models import (
    TIPOS_GASTO_CON_ORIGEN,
    Aviso,
    EstadoIntencionCorreo,
    IntencionCorreo,
    PreferenciaAviso,
    TipoAviso,
)
from avisos.services import generar_aviso_evento_gasto
from documentos.models import Documento
from documentos.policy import ArchivoInvalido
from documentos.services import almacenamiento, incorporar
from gastos.models import CentroCosto, EstadoSolicitud, SolicitudGasto, TipoFlujoGasto
from gastos.services import decide_expense
from identidad.services import actor_para_usuario
from tests.avisos.test_http import AJAX, _crear_usuario
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import activar_identidad_local
from tests.soporte_pagos import pdf_comprobante, pdf_falso

pytestmark = pytest.mark.django_db(transaction=True)

RESPALDO = TipoAviso.RESPALDO_GASTO_INCORPORADO
REENVIO = TipoAviso.SOLICITUD_GASTO_CORREGIDA
BASE_URL = "http://127.0.0.1:8000"
NOMBRE_ARCHIVO = "respaldo-privado-sintetico.pdf"


@pytest.fixture
def caso(settings, tmp_path):
    activar_identidad_local(settings)
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "privado"
    settings.AVISOS_EMAIL_ENABLED = True
    settings.AVISOS_PUBLIC_BASE_URL = BASE_URL
    settings.DEFAULT_FROM_EMAIL = "avisos@sintetico.test"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    revision = ["documentos_revision", "documentos_metadatos"]
    titular = _crear_usuario(
        "autor_aviso", grupos=[
            "gastos_solicitante", "gastos_operacion", "documentos_aporte", "documentos_metadatos",
        ],
    )
    decisor = _crear_usuario("decisor_aviso", grupos=["gastos_operacion", "gastos_lectura"])
    revisor = _crear_usuario("revisor_aviso", grupos=["gastos_lectura", *revision])
    mixto = _crear_usuario("mixto_aviso", grupos=["gastos_operacion", *revision])
    ajeno = _crear_usuario("ajeno_aviso", grupos=["gastos_solicitante", *revision])
    _crear_usuario(
        "sin_cuenta_aviso", grupos=["gastos_operacion", *revision], con_cuenta_local=False,
    )
    return SimpleNamespace(
        titular=titular, decisor=decisor, revisor=revisor, mixto=mixto, ajeno=ajeno,
        cliente=_cliente(titular), decisores={decisor.pk, mixto.pk},
        operadores={decisor.pk, revisor.pk, mixto.pk},
        raiz=settings.DOCUMENT_STORAGE_ROOT,
    )


def _cliente(usuario):
    cliente = Client()
    cliente.force_login(usuario)
    return cliente


def _alta(caso):
    centro, _ = CentroCosto.objects.get_or_create(codigo="SINT", defaults={"nombre": "Sintético"})
    return caso.cliente.post(
        reverse("gastos:presentar"),
        {
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "concepto": "Concepto privado sintético",
            "monto_estimado": "1200,00",
            "centro_costo": centro.pk,
            "tipo_respaldo": Documento.Tipo.PRESUPUESTO_PROFORMA,
            "respaldo_archivo": pdf_comprobante(NOMBRE_ARCHIVO),
        },
    )


def _subir(caso, gasto, *, tipo=Documento.Tipo.FACTURA_PROVEEDOR, reemplaza=None, archivo=None):
    return caso.cliente.post(
        reverse("gastos:documentos", args=[gasto.pk]),
        {
            "archivo": archivo if archivo is not None else pdf_comprobante(NOMBRE_ARCHIVO),
            "tipo": tipo,
            "procedencia": Documento.Procedencia.INTERNO_COOPERADORA,
            "reemplaza_id": reemplaza.pk if reemplaza else "",
            "origen_aporte": "detalle",
        },
    )


def _observar(caso, gasto):
    decide_expense(
        actor=actor_para_usuario(caso.decisor),
        solicitud_id=gasto.pk, action="observar", expected_version=gasto.version,
        motivo="Observación privada sintética.",
    )
    gasto.refresh_from_db()


def _actualizar_transferencia(caso, gasto):
    return caso.cliente.post(
        reverse("gastos:datos-transferencia", args=[gasto.pk]),
        {
            "titular_nombre": "Proveedor Aviso Sintético SRL",
            "identificacion": "30-71244009-5",
            "cbu_alias": "alias.aviso.sintetico",
            "correo_comprobante": "aviso.prov@sintetico.test",
            "centro_costo": "Sintético",
        },
    )


def _reenviar(caso, gasto, *, por_respaldo=False, desde_detalle=False):
    datos = {"version": gasto.version}
    if desde_detalle:
        datos["accion"] = "reenviar_desde_detalle"
    elif por_respaldo:
        datos["accion"] = "reenviar_por_respaldo"
    else:
        datos.update(
            concepto="Concepto corregido sintético",
            monto_estimado="55,00",
            centro_costo=gasto.centro_costo_id or "",
        )
    return caso.cliente.post(reverse("gastos:corregir", args=[gasto.pk]), datos)


def _tipos_gasto(usuario):
    form = _cliente(usuario).get(reverse("avisos:lista")).context["preferencias"]
    return {
        campo.name: campo.value()
        for grupo, campos in form.campos_por_grupo() if grupo == "Gastos · Cooperadora"
        for campo in campos
    }


def _preferencias(cliente, *excluir):
    form = cliente.get(reverse("avisos:lista")).context["preferencias"]
    return cliente.post(
        reverse("avisos:guardar_preferencias"),
        {
            "estado_preferencias": form["estado_preferencias"].value(),
            **{tipo: "on" for tipo in form.tipos_disponibles if tipo not in excluir},
        },
    )


def test_alta_con_respaldo_avisa_por_separado_y_tras_confirmar(caso, mailoutbox, monkeypatch):
    envio_original = EmailBackend.send_messages
    envios_confirmados = []

    def verificar_commit(self, mensajes):
        envios_confirmados.append((connection.in_atomic_block, Documento.objects.count()))
        return envio_original(self, mensajes)

    monkeypatch.setattr(EmailBackend, "send_messages", verificar_commit)
    assert _alta(caso).status_code == 302
    gasto = SolicitudGasto.objects.get()
    respaldo = gasto.documentos.get()
    assert gasto.estado == EstadoSolicitud.PRESENTADA
    assert respaldo.tipo == Documento.Tipo.PRESUPUESTO_PROFORMA
    assert set(Aviso.objects.filter(tipo=TipoAviso.NUEVA_SOLICITUD_GASTO).values_list(
        "destinatario_id", flat=True,
    )) == caso.decisores
    avisos = Aviso.objects.filter(tipo=RESPALDO, origen_gasto_id=respaldo.pk, solicitud_id=gasto.pk)
    assert set(avisos.values_list("destinatario_id", flat=True)) == caso.operadores
    assert envios_confirmados == [(False, 1)] * 5
    assert len(mailoutbox) == 5

    avisos_respaldo = [m for m in mailoutbox if "Respaldo comercial incorporado" in m.subject]
    assert {m.to[0] for m in avisos_respaldo} == {
        caso.decisor.email, caso.revisor.email, caso.mixto.email,
    }
    destino = reverse("gastos:detalle", args=[gasto.pk]) + "#respaldo-documental"
    for mensaje in avisos_respaldo:
        assert mensaje.attachments == []
        for cuerpo in (mensaje.body, mensaje.alternatives[0].content):
            assert str(gasto.pk) in cuerpo
            assert BASE_URL + destino in cuerpo
            assert NOMBRE_ARCHIVO not in cuerpo
            assert gasto.concepto not in cuerpo
            assert caso.titular.email not in cuerpo

    assert _tipos_gasto(caso.decisor) == {
        TipoAviso.NUEVA_SOLICITUD_GASTO: True, REENVIO: True, RESPALDO: True,
    }
    assert _tipos_gasto(caso.revisor) == {RESPALDO: True}
    assert _cliente(caso.revisor).get(destino).status_code == 200
    assert _cliente(caso.ajeno).get(destino).status_code == 404


@pytest.mark.parametrize("modo", ["edicion", "respaldo", "transferencia", "ambos"])
def test_ambos_reenvios_por_http_avisan_una_vez(caso, mailoutbox, modo):
    gasto = crear_gasto_sintetico(solicitante=caso.titular)
    _observar(caso, gasto)
    if modo in ("transferencia", "ambos"):
        assert _actualizar_transferencia(caso, gasto).status_code == 302
        gasto.refresh_from_db()
        assert gasto.estado == EstadoSolicitud.OBSERVADA
        assert not Aviso.objects.filter(tipo=REENVIO).exists()
        assert not [m for m in mailoutbox if "Solicitud reenviada a revisión" in m.subject]
    if modo in ("respaldo", "ambos"):
        assert _subir(caso, gasto, tipo=Documento.Tipo.TICKET_NO_FISCAL).status_code == 302
        gasto.refresh_from_db()
        assert gasto.estado == EstadoSolicitud.OBSERVADA
        documento = gasto.documentos.get()
        assert Aviso.objects.filter(tipo=RESPALDO, origen_gasto_id=documento.pk).count() == 3
        assert not Aviso.objects.filter(tipo=REENVIO).exists()

    por_respaldo = modo == "respaldo"
    desde_detalle = modo in ("transferencia", "ambos")
    assert _reenviar(
        caso, gasto, por_respaldo=por_respaldo, desde_detalle=desde_detalle
    ).status_code == 302
    assert _reenviar(
        caso, gasto, por_respaldo=por_respaldo, desde_detalle=desde_detalle
    ).status_code == 409
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.PRESENTADA
    subsanacion = gasto.subsanaciones.get()
    destinatarios = Aviso.objects.filter(tipo=REENVIO, origen_gasto_id=subsanacion.pk)
    assert set(destinatarios.values_list("destinatario_id", flat=True)) == caso.decisores
    aviso = destinatarios.get(destinatario=caso.decisor, solicitud_id=gasto.pk)
    bandeja = _cliente(caso.decisor)
    respuesta = bandeja.get(reverse("avisos:lista"))
    assert any(
        item["aviso"] == aviso and item["fecha_evento"] == subsanacion.fecha
        for item in respuesta.context["avisos"]
    )
    assert aviso.get_absolute_url() == reverse("gastos:detalle", args=[gasto.pk])
    assert "Solicitud reenviada a revisión" in respuesta.content.decode()
    assert len([m for m in mailoutbox if "Solicitud reenviada a revisión" in m.subject]) == 2


def test_reemplazo_conserva_el_aviso_historico_y_el_reproceso_es_idempotente(caso, mailoutbox):
    gasto = crear_gasto_sintetico(solicitante=caso.titular)
    assert _subir(caso, gasto).status_code == 302
    anterior = gasto.documentos.get()
    aviso = Aviso.objects.get(tipo=RESPALDO, origen_gasto_id=anterior.pk, destinatario=caso.revisor)
    intencion = aviso.intencion_correo
    cliente = _cliente(caso.revisor)
    assert cliente.post(reverse("avisos:leer", args=[aviso.pk]), **AJAX).status_code == 200
    aviso.refresh_from_db()
    leida_en = aviso.leida_en
    assert leida_en is not None

    assert _subir(caso, gasto, reemplaza=anterior).status_code == 302
    nueva = gasto.documentos.get(reemplaza=anterior)
    assert generar_aviso_evento_gasto(RESPALDO, anterior.pk, preparar_correo=True) == 0
    aviso.refresh_from_db()
    assert aviso.leida_en == leida_en
    assert aviso.intencion_correo.pk == intencion.pk
    assert aviso.intencion_correo.intentos == intencion.intentos == 1
    assert cliente.get(reverse("avisos:contador")).json() == {"no_leidos": 1}
    respuesta = cliente.get(reverse("avisos:lista"))
    assert {
        (item["aviso"].origen_gasto_id, item["titulo_gasto"], item["fecha_evento"])
        for item in respuesta.context["avisos"]
    } == {
        (anterior.pk, "Respaldo comercial incorporado", anterior.fecha_incorporacion),
        (nueva.pk, "Respaldo comercial reemplazado", nueva.fecha_incorporacion),
    }
    assert len([m for m in mailoutbox if "Respaldo comercial reemplazado" in m.subject]) == 3


def test_rollback_exterior_del_alta_y_subsanacion_descarta_los_avisos(caso, mailoutbox):
    def incorporar_y_revertir(**kwargs):
        documento = incorporar(**kwargs)
        assert Documento.objects.filter(pk=documento.pk).exists()
        assert not Aviso.objects.exists()
        raise ArchivoInvalido("Rechazo sintético después de guardar el archivo.")

    with patch("gastos.services.incorporar", side_effect=incorporar_y_revertir):
        assert _alta(caso).status_code == 400
    assert not SolicitudGasto.objects.exists()
    assert not Documento.objects.exists()
    assert not Aviso.objects.exists()
    assert not list(caso.raiz.glob("documentos/*"))
    assert not mailoutbox

    gasto = crear_gasto_sintetico(
        solicitante=caso.titular,
        centro_costo=CentroCosto.objects.get(codigo="SINT"),
    )
    _observar(caso, gasto)
    with transaction.atomic():
        assert _reenviar(caso, gasto).status_code == 302
        assert gasto.subsanaciones.exists()
        assert not Aviso.objects.filter(tipo=REENVIO).exists()
        transaction.set_rollback(True)
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.OBSERVADA
    assert not gasto.subsanaciones.exists()
    assert not Aviso.objects.filter(tipo=REENVIO).exists()


def test_rechazos_de_carga_anexos_y_reversion_no_avisan(caso):
    gasto = crear_gasto_sintetico(solicitante=caso.titular)
    assert _subir(caso, gasto, archivo=pdf_falso()).status_code == 400
    cerrado = crear_gasto_sintetico(solicitante=caso.titular, estado=EstadoSolicitud.RECHAZADA)
    with pytest.raises(PermissionDenied, match="terminal"):
        incorporar(
            actor=actor_para_usuario(caso.titular), referencia=f"gastos:{cerrado.pk}",
            archivo=pdf_comprobante(NOMBRE_ARCHIVO), tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
            procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
        )
    assert not Documento.objects.exists()
    anexo = incorporar(
        actor=actor_para_usuario(caso.titular), referencia=f"gastos:{gasto.pk}",
        archivo=pdf_comprobante(NOMBRE_ARCHIVO), tipo=Documento.Tipo.ANEXO_SOLICITUD,
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
    )
    assert generar_aviso_evento_gasto(RESPALDO, anexo.pk) == 0
    _observar(caso, gasto)
    assert _cliente(caso.decisor).post(
        reverse("gastos:decidir", args=[gasto.pk]),
        {"action": "revertir", "version": gasto.version, "motivo": "Motivo sintético."},
    ).status_code == 302
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.PRESENTADA
    assert not gasto.subsanaciones.exists()
    assert not Aviso.objects.filter(tipo__in=TIPOS_GASTO_CON_ORIGEN).exists()


def test_fallo_generando_aviso_preserva_tramite_y_archivo(caso, caplog):
    gasto = crear_gasto_sintetico(solicitante=caso.titular)
    _observar(caso, gasto)
    with patch("avisos.services.generar_aviso_evento_gasto", side_effect=OSError("Fallo de aviso")):
        assert _subir(caso, gasto).status_code == 302
        assert _reenviar(caso, gasto, por_respaldo=True).status_code == 302
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.PRESENTADA
    assert gasto.subsanaciones.count() == 1
    assert almacenamiento().exists(gasto.documentos.get().archivo)
    assert not Aviso.objects.filter(tipo__in=TIPOS_GASTO_CON_ORIGEN).exists()
    assert "Error al generar aviso" in caplog.text


def test_preferencias_revocacion_y_reintento_revalidan_antes_del_correo(caso, mailoutbox):
    gasto = crear_gasto_sintetico(solicitante=caso.titular)
    fallo_smtp = Mock()
    fallo_smtp.open.side_effect = OSError("Fallo SMTP sintético")
    with patch("avisos.correo.get_connection", return_value=fallo_smtp):
        assert _subir(caso, gasto).status_code == 302
    previo = gasto.documentos.get()
    intenciones = IntencionCorreo.objects.filter(aviso__tipo=RESPALDO)
    assert intenciones.count() == 3
    assert {i.estado for i in intenciones} == {EstadoIntencionCorreo.FALLIDO}
    assert almacenamiento().exists(previo.archivo)
    assert not mailoutbox

    decisor = _cliente(caso.decisor)
    revisor = _cliente(caso.revisor)
    assert _preferencias(decisor, RESPALDO).status_code == 302
    assert decisor.get(reverse("avisos:contador")).json() == {"no_leidos": 1}
    metadatos = Group.objects.get(name="documentos_metadatos")

    def revocar_al_abrir():
        caso.revisor.groups.remove(metadatos)

    reintento = Mock()
    reintento.open.side_effect = revocar_al_abrir
    reintento.send_messages.return_value = 1
    with patch("avisos.correo.get_connection", return_value=reintento):
        call_command("correo_aviso_gasto", gasto.pk, reintentar=True, stdout=StringIO())

    resultado_por_usuario = dict(
        intenciones.values_list("aviso__destinatario_id", "codigo_resultado"),
    )
    assert resultado_por_usuario == {
        caso.decisor.pk: "evento_deshabilitado", caso.revisor.pk: "sin_permisos",
        caso.mixto.pk: "smtp_aceptado",
    }
    reintento.send_messages.assert_called_once()
    assert reintento.send_messages.call_args.args[0][0].to == [caso.mixto.email]
    aviso_revisor = Aviso.objects.get(tipo=RESPALDO, destinatario=caso.revisor)
    assert revisor.get(reverse("avisos:contador")).json() == {"no_leidos": 0}
    assert revisor.post(reverse("avisos:leer", args=[aviso_revisor.pk]), **AJAX).status_code == 404
    assert revisor.post(reverse("avisos:leer_todos"), **AJAX).json()["actualizados"] == 0
    assert RESPALDO not in _tipos_gasto(caso.revisor)

    assert _subir(caso, gasto, reemplaza=previo).status_code == 302
    desactivado = gasto.documentos.get(reemplaza=previo)
    assert _preferencias(decisor).status_code == 302
    preferencia = PreferenciaAviso.objects.get(destinatario=caso.decisor, tipo=RESPALDO)
    assert preferencia.habilitado and preferencia.recibir_desde > desactivado.fecha_incorporacion
    assert generar_aviso_evento_gasto(RESPALDO, desactivado.pk, preparar_correo=True) == 0
    assert Aviso.objects.filter(tipo=RESPALDO, destinatario=caso.decisor).count() == 1

    with override_settings(AVISOS_EMAIL_ENABLED=False):
        assert _subir(caso, gasto, reemplaza=desactivado).status_code == 302
        with pytest.raises(CommandError, match="deshabilitado"):
            call_command("correo_aviso_gasto", gasto.pk, reintentar=True)
    vigente = gasto.documentos.get(reemplaza=desactivado)
    avisos = Aviso.objects.filter(tipo=RESPALDO, origen_gasto_id=vigente.pk)
    assert set(avisos.values_list("destinatario_id", flat=True)) == caso.decisores
    assert not IntencionCorreo.objects.filter(aviso__in=avisos).exists()
    assert len(mailoutbox) == 1


@pytest.mark.parametrize("tipo", TIPOS_GASTO_CON_ORIGEN)
def test_origen_ajeno_se_excluye_de_bandeja_contador_marcado_y_correo(caso, tipo):
    gasto = crear_gasto_sintetico(solicitante=caso.titular)
    if tipo == RESPALDO:
        assert _subir(caso, gasto).status_code == 302
        origen_id = gasto.documentos.get().pk
    else:
        _observar(caso, gasto)
        assert _reenviar(caso, gasto).status_code == 302
        origen_id = gasto.subsanaciones.get().pk
    otra = crear_gasto_sintetico(solicitante=caso.titular)
    destinatario = _crear_usuario("decisor_inconsistente", grupos=["gastos_operacion"])
    aviso = Aviso.objects.create(
        destinatario=destinatario, tipo=tipo, solicitud_id=otra.pk, origen_gasto_id=origen_id,
    )
    intencion = IntencionCorreo.objects.create(aviso=aviso)
    cliente = _cliente(destinatario)
    assert cliente.get(reverse("avisos:lista")).context["avisos"] == []
    assert cliente.get(reverse("avisos:contador")).json() == {"no_leidos": 0}
    assert cliente.post(reverse("avisos:leer", args=[aviso.pk]), **AJAX).status_code == 404
    with patch("avisos.correo.get_connection") as conectar:
        assert procesar_intencion_correo(intencion.pk).estado == EstadoIntencionCorreo.OMITIDO
        conectar.assert_not_called()


def test_migracion_revierte_solo_avisos_preferencias_e_intenciones_nuevos(django_user_model):
    usuario = django_user_model.objects.create_user(username="usuario-migracion-avisos")
    anteriores = {TipoAviso.NUEVA_SOLICITUD_GASTO: {}, TipoAviso.FACTURA_REGISTRADA: {
        "origen_facturacion_id": 31,
    }}
    anteriores_ids, intenciones_ids, preferencias_ids = [], [], []
    marca = timezone.now()
    for tipo, fuente in anteriores.items():
        aviso = Aviso.objects.create(
            destinatario=usuario, tipo=tipo, solicitud_id=1, leida_en=marca, **fuente,
        )
        anteriores_ids.append(aviso.pk)
        intenciones_ids.append(IntencionCorreo.objects.create(
            aviso=aviso, estado=EstadoIntencionCorreo.ACEPTADO, intentos=1, aceptado_en=marca,
        ).pk)
        preferencias_ids.append(PreferenciaAviso.objects.create(
            destinatario=usuario, tipo=tipo, habilitado=False, recibir_desde=marca,
        ).pk)

    for tipo in TIPOS_GASTO_CON_ORIGEN:
        datos = {"destinatario": usuario, "tipo": tipo, "solicitud_id": 1}
        with pytest.raises(IntegrityError), transaction.atomic():
            Aviso.objects.create(**datos)
        PreferenciaAviso.objects.create(destinatario=usuario, tipo=tipo)
        for origen in (11, 12):
            aviso = Aviso.objects.create(**datos, origen_gasto_id=origen)
            IntencionCorreo.objects.create(aviso=aviso)
        with pytest.raises(IntegrityError), transaction.atomic():
            Aviso.objects.create(**(datos | {"solicitud_id": 2}), origen_gasto_id=12)
        with pytest.raises(IntegrityError), transaction.atomic():
            Aviso.objects.create(**datos, decision_id=16, origen_gasto_id=16)
    with pytest.raises(IntegrityError), transaction.atomic():
        Aviso.objects.create(
            destinatario=usuario, tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
            solicitud_id=2, origen_gasto_id=13,
        )

    base = [("avisos", "0009_preferenciaaviso_recibir_desde")]
    finales = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        executor = MigrationExecutor(connection)
        executor.migrate(base)
        apps = executor.loader.project_state(base).apps
        for modelo, ids in (
            ("Aviso", anteriores_ids), ("IntencionCorreo", intenciones_ids),
            ("PreferenciaAviso", preferencias_ids),
        ):
            registros = apps.get_model("avisos", modelo).objects.values_list("pk", flat=True)
            assert set(registros) == set(ids)
    finally:
        MigrationExecutor(connection).migrate(finales)

    leidos = Aviso.objects.filter(leida_en=marca).values_list("pk", flat=True)
    assert set(leidos) == set(anteriores_ids)
    aceptadas = IntencionCorreo.objects.filter(
        estado=EstadoIntencionCorreo.ACEPTADO, intentos=1, aceptado_en=marca,
    )
    assert set(aceptadas.values_list("pk", flat=True)) == set(intenciones_ids)
    assert set(PreferenciaAviso.objects.filter(
        habilitado=False, recibir_desde=marca,
    ).values_list("pk", flat=True)) == set(preferencias_ids)
