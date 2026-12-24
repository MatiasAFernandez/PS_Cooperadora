"""Pruebas focalizadas para observación y subsanación de solicitudes de gasto (#134)."""

from datetime import UTC, datetime
from decimal import Decimal
from threading import Barrier, Thread
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import pytest
from django.contrib.auth.models import Group
from django.core import mail
from django.db import IntegrityError, connections
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse
from pytest_django.asserts import assertContains, assertNotContains

from avisos.models import Aviso, IntencionCorreo, TipoAviso
from avisos.services import generar_aviso_decision_gasto
from documentos.models import Documento, RevisionDocumento
from documentos.revision import revisar
from documentos.services import incorporar
from gastos.datos_transferencia import registrar_revision_datos_transferencia
from gastos.models import (
    CentroCosto,
    DecisionGasto,
    EstadoSolicitud,
    PagoExterno,
    ProveedorFrecuente,
    RevisionDatosTransferencia,
    SolicitudGasto,
    SubsanacionGasto,
    TipoFlujoGasto,
)
from gastos.proyeccion_documental import EstadoRespaldoReintegro
from gastos.services import (
    ConcurrencyConflictError,
    EvidenciaReenvioObservada,
    InvalidDecisionInputError,
    InvalidSubsanacionInputError,
    InvalidTransitionError,
    can_decide_expense,
    corregir_solicitud_gasto,
    decide_expense,
    puede_corregir_solicitud,
    validate_decision_content,
)
from gastos.views_detalle import _resumen_cambios_observada
from identidad.services import Actor
from tests.soporte_gastos import crear_gasto_sintetico, enlace_renderizado, formulario_renderizado
from tests.soporte_pagos import pdf_comprobante


def _actor(user: Any, caps: set[str]) -> Actor:
    return Actor(subject_id=user.pk, capabilities=frozenset(caps))


def _client_como(user: Any, caps: list[str] | set[str]) -> Client:
    client = Client()
    client.force_login(user)
    session = client.session
    session["demo_capabilities"] = sorted(caps)
    session.save()
    return client


@pytest.mark.django_db
def test_observar_matriz_y_validacion_motivo(
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    accounts, _ = demo_accounts
    user_a = accounts["demo_a"]
    user_o = accounts["demo_o"]
    actor_o = _actor(user_o, {"gastos.decidir", "gastos.consultar_todas"})

    gasto = crear_gasto_sintetico(
        concepto="Equipamiento",
        monto_estimado=Decimal("10000.00"),
        unidad_requirente="Depto Sistemas",
        solicitante=user_a,
    )

    assert can_decide_expense(actor_o, gasto, "observar") is True

    with pytest.raises(InvalidDecisionInputError):
        validate_decision_content(action="observar", expected_version=0, motivo="   ")
    with pytest.raises(InvalidDecisionInputError):
        validate_decision_content(action="observar", expected_version=0, motivo="abc\x00def")

    decide_expense(
        actor=actor_o,
        solicitud_id=gasto.pk,
        action="postergar",
        expected_version=0,
        motivo="Falta definir prioridad",
    )
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.POSTERGADA
    assert can_decide_expense(actor_o, gasto, "observar") is True

    decide_expense(
        actor=actor_o,
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=1,
        motivo="Corregir concepto y monto",
    )
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.OBSERVADA
    assert gasto.version == 2

    for accion in ("aceptar", "observar", "postergar", "rechazar"):
        assert can_decide_expense(actor_o, gasto, accion) is False
    with pytest.raises(InvalidTransitionError):
        decide_expense(
            actor=actor_o,
            solicitud_id=gasto.pk,
            action="aceptar",
            expected_version=2,
            motivo="",
        )


@pytest.mark.django_db(transaction=True)
def test_subsanacion_completa_historial_inmutabilidad_y_concurrencia(
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    accounts, _ = demo_accounts
    user_a = accounts["demo_a"]
    user_o = accounts["demo_o"]
    actor_a = _actor(user_a, {"gastos.presentar", "gastos.consultar_propias"})
    actor_o = _actor(user_o, {"gastos.decidir", "gastos.consultar_todas"})

    cc_viejo = CentroCosto.objects.create(codigo="CC-OLD", nombre="Centro Viejo", activo=True)
    cc_nuevo = CentroCosto.objects.create(codigo="CC-NEW", nombre="Centro Nuevo", activo=True)

    gasto = crear_gasto_sintetico(
        concepto="Concepto inicial",
        monto_estimado=Decimal("1500.00"),
        unidad_requirente="Laboratorio",
        solicitante=user_a,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=cc_viejo,
    )
    decide_expense(
        actor=actor_o,
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=0,
        motivo="Detallar equipo e imputar centro nuevo",
    )

    corregida = corregir_solicitud_gasto(
        actor=actor_a,
        solicitud_id=gasto.pk,
        expected_version=1,
        concepto="Concepto corregido",
        monto_estimado=Decimal("2450.50"),
        centro_costo=cc_nuevo,
    )
    corregida.refresh_from_db()
    assert corregida.estado == EstadoSolicitud.PRESENTADA
    assert corregida.version == 2
    assert corregida.concepto == "Concepto corregido"
    assert corregida.monto_estimado == Decimal("2450.50")
    assert corregida.centro_costo_id == cc_nuevo.pk
    assert corregida.tramite_base.centro_costo_codigo == "CC-NEW"
    assert corregida.tipo_flujo == TipoFlujoGasto.COMPRA_DIRECTA
    assert corregida.unidad_requirente == "Laboratorio"
    assert corregida.solicitante_id == user_a.pk

    sub = SubsanacionGasto.objects.get(solicitud=corregida)
    assert sub.concepto_anterior == "Concepto inicial"
    assert sub.concepto_nuevo == "Concepto corregido"
    assert sub.monto_anterior == Decimal("1500.00")
    assert sub.monto_nuevo == Decimal("2450.50")
    assert sub.centro_costo_anterior_id == cc_viejo.pk
    assert sub.centro_costo_nuevo_id == cc_nuevo.pk

    # Inmutabilidad de SubsanacionGasto
    with pytest.raises(IntegrityError):
        SubsanacionGasto.objects.filter(pk=sub.pk).update(concepto_nuevo="Tamper")
    with pytest.raises(IntegrityError):
        SubsanacionGasto.objects.bulk_update([sub], ["concepto_nuevo"])
    with pytest.raises(IntegrityError):
        SubsanacionGasto.objects.filter(pk=sub.pk).delete()
    with pytest.raises(IntegrityError):
        sub.save()
    with pytest.raises(IntegrityError):
        sub.delete()

    # Operador reevalúa tras reenvío y segunda observación admite concurrencia protegida
    decide_expense(
        actor=actor_o,
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=2,
        motivo="Segunda revisión",
    )
    corregir_solicitud_gasto(
        actor=actor_a,
        solicitud_id=gasto.pk,
        expected_version=3,
        concepto="Concepto final",
        monto_estimado=Decimal("3000.00"),
        centro_costo=cc_nuevo,
    )
    with pytest.raises(InvalidTransitionError):
        corregir_solicitud_gasto(
            actor=actor_a,
            solicitud_id=gasto.pk,
            expected_version=3,
            concepto="Reintento ilegal",
            monto_estimado=Decimal("3100.00"),
            centro_costo=cc_nuevo,
        )

    # Versión obsoleta mientras sigue observada -> ConcurrencyConflictError
    decide_expense(
        actor=actor_o,
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=4,
        motivo="Tercera observación",
    )
    with pytest.raises(ConcurrencyConflictError):
        corregir_solicitud_gasto(
            actor=actor_a,
            solicitud_id=gasto.pk,
            expected_version=4,
            concepto="Versión vieja",
            monto_estimado=Decimal("3200.00"),
            centro_costo=cc_nuevo,
        )
    assert SubsanacionGasto.objects.filter(solicitud=gasto).count() == 2


@pytest.mark.django_db
def test_centro_costo_inactivo_actual_vs_otro_y_nulo(
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    accounts, _ = demo_accounts
    user_a = accounts["demo_a"]
    user_o = accounts["demo_o"]
    actor_a = _actor(user_a, {"gastos.presentar", "gastos.consultar_propias"})
    actor_o = _actor(user_o, {"gastos.decidir", "gastos.consultar_todas"})

    cc_actual = CentroCosto.objects.create(codigo="CC-A", nombre="Actual", activo=True)
    cc_otro_inactivo = CentroCosto.objects.create(
        codigo="CC-B", nombre="Otro Inactivo", activo=False
    )

    gasto = crear_gasto_sintetico(
        concepto="Reactivos",
        monto_estimado=Decimal("500.00"),
        unidad_requirente="Química",
        solicitante=user_a,
        centro_costo=cc_actual,
    )
    cc_actual.activo = False
    cc_actual.save(update_fields=["activo"])

    decide_expense(
        actor=actor_o,
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=0,
        motivo="Ajustar monto",
    )

    with pytest.raises(InvalidSubsanacionInputError):
        corregir_solicitud_gasto(
            actor=actor_a,
            solicitud_id=gasto.pk,
            expected_version=1,
            concepto="Reactivos",
            monto_estimado=Decimal("600.00"),
            centro_costo=cc_otro_inactivo.pk,
        )
    with pytest.raises(InvalidSubsanacionInputError):
        corregir_solicitud_gasto(
            actor=actor_a,
            solicitud_id=gasto.pk,
            expected_version=1,
            concepto="Reactivos",
            monto_estimado=Decimal("600.00"),
            centro_costo=999999,
        )

    # Conservar el centro inactivo actual sí está permitido
    corregir_solicitud_gasto(
        actor=actor_a,
        solicitud_id=gasto.pk,
        expected_version=1,
        concepto="Reactivos ajustados",
        monto_estimado=Decimal("600.00"),
        centro_costo=cc_actual.pk,
    )
    gasto.refresh_from_db()
    assert gasto.centro_costo_id == cc_actual.pk


@pytest.mark.django_db
def test_vistas_permisos_para_corregir(
    demo_accounts: tuple[dict[str, Any], str],
    create_actor: Any,
) -> None:
    accounts, _ = demo_accounts
    user_a = accounts["demo_a"]
    user_b = accounts["demo_b"]
    user_o = accounts["demo_o"]

    user_sin_cap, _ = create_actor("titular_sin_cap", ["gastos.consultar_todas"])
    gasto_sin_cap = crear_gasto_sintetico(
        concepto="Sin permiso presentar",
        monto_estimado=Decimal("900.00"),
        unidad_requirente="Administración",
        solicitante=user_sin_cap,
    )
    decide_expense(
        actor=_actor(user_o, {"gastos.decidir", "gastos.consultar_todas"}),
        solicitud_id=gasto_sin_cap.pk,
        action="observar",
        expected_version=0,
        motivo="Revisar concepto",
    )
    client_sin_cap = Client()
    client_sin_cap.force_login(user_sin_cap)
    resp_det_sin = client_sin_cap.get(
        reverse("gastos:detalle", kwargs={"pk": gasto_sin_cap.pk})
    )
    assert resp_det_sin.status_code == 200
    assert (
        "No tenés permiso para corregir y reenviar solicitudes"
        in resp_det_sin.content.decode("utf-8")
    )
    resp_corregir_sin = client_sin_cap.get(
        reverse("gastos:corregir", kwargs={"pk": gasto_sin_cap.pk})
    )
    assert resp_corregir_sin.status_code == 403

    gasto = crear_gasto_sintetico(
        concepto="Papelería",
        monto_estimado=Decimal("1200.00"),
        unidad_requirente="Administración",
        solicitante=user_a,
    )
    decide_expense(
        actor=_actor(user_o, {"gastos.decidir", "gastos.consultar_todas"}),
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=0,
        motivo="Especificar cantidad",
    )

    # Otro usuario sin visibilidad -> 404; operador con visibilidad global sin ser titular -> 403
    client_b = Client()
    client_b.force_login(user_b)
    assert client_b.get(reverse("gastos:corregir", kwargs={"pk": gasto.pk})).status_code == 404
    client_o = Client()
    client_o.force_login(user_o)
    assert client_o.get(reverse("gastos:corregir", kwargs={"pk": gasto.pk})).status_code == 403

    client_a = _client_como(user_a, ["gastos.presentar", "gastos.consultar_propias"])
    resp_get_corregir = client_a.get(reverse("gastos:corregir", kwargs={"pk": gasto.pk}))
    assert resp_get_corregir.status_code == 200
    html_corregir = resp_get_corregir.content.decode("utf-8")
    assert 'class="solicitud-detalle nueva-solicitud"' in html_corregir
    assert "solicitud_importe.js" in html_corregir
    # Con PagoExterno existente nunca puede corregir
    gasto.refresh_from_db()
    PagoExterno.objects.create(
        solicitud=gasto,
        importe=Decimal("1000.00"),
        monto_bruto=Decimal("1000.00"),
        monto_retencion_atp=Decimal("0.00"),
        fecha_pago="2026-11-15",
        referencia_externa="REF-1",
        referencia_documental="DOC-1",
        huella_idempotencia="h" * 64,
    )
    actor_a = _actor(user_a, {"gastos.presentar", "gastos.consultar_propias"})
    assert puede_corregir_solicitud(actor_a, gasto) is False


@pytest.mark.django_db
@pytest.mark.parametrize("sigue_observada", [True, False], ids=["observada-de-nuevo", "revertida"])
def test_conflicto_de_subsanacion_conserva_borrador_y_bandeja(
    demo_accounts: tuple[dict[str, Any], str],
    csrf_auth_client: Any,
    django_capture_on_commit_callbacks: Any,
    settings: Any,
    sigue_observada: bool,
) -> None:
    settings.AVISOS_EMAIL_ENABLED = False
    cuentas, _ = demo_accounts
    decisor = _actor(cuentas["demo_o"], {"gastos.decidir", "gastos.consultar_todas"})
    centro_actual = CentroCosto.objects.create(codigo="bloque6-taller", nombre="Taller sintético")
    centro_borrador = CentroCosto.objects.create(codigo="bloque6-aula", nombre="Aula sintética")
    gasto = crear_gasto_sintetico(
        solicitante=cuentas["demo_a"], concepto="Papelería", monto_estimado=Decimal("1200.00"),
        centro_costo=centro_actual,
    )
    avisos = Aviso.objects.filter(solicitud_id=gasto.pk)
    cliente, _ = csrf_auth_client(cuentas["demo_a"])

    def decidir(accion: str, version: int, motivo: str) -> SolicitudGasto:
        with django_capture_on_commit_callbacks(execute=True):
            return decide_expense(
                actor=decisor, solicitud_id=gasto.pk, action=accion,
                expected_version=version, motivo=motivo,
            )

    def enviar_sin_escrituras(
        destino: str, datos: dict[str, str], estado_http: int
    ) -> HttpResponse:
        decisiones_antes = gasto.decisiones.count()
        avisos_antes = avisos.count()
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            respuesta = cliente.post(destino, datos)
        assert respuesta.status_code == estado_http
        assert not callbacks
        assert gasto.decisiones.count() == decisiones_antes
        assert avisos.count() == avisos_antes
        assert not gasto.subsanaciones.exists()
        return respuesta

    original = "Especificar cantidad"
    decidir("observar", 0, original)
    origen = urlencode({
        "q": "papelería & resmas", "estado": "observada", "periodo": "mes",
        "mes": "12", "anio": "2026", "page": "2",
    })
    query = urlencode({"bandeja": origen})
    detalle = reverse("gastos:detalle", args=[gasto.pk])
    detalle_con_origen = f"{detalle}?{query}"
    lista_con_origen = f"{reverse('gastos:lista')}?{origen}"
    corregir = reverse("gastos:corregir", args=[gasto.pk])

    enlace_corregir = enlace_renderizado(cliente.get(detalle_con_origen), "Corregir solicitud")
    assert enlace_corregir == f"{corregir}?{query}"
    pantalla = cliente.get(enlace_corregir)
    destino, datos = formulario_renderizado(pantalla, corregir)
    assert destino == corregir
    assert datos["version"] == "1"
    assert datos["bandeja"] == origen
    assert enlace_renderizado(pantalla, "Cancelar") == detalle_con_origen
    for texto, abrir, ancla in (
        ("Datos de transferencia", "transferencia", "datos-transferencia"),
        ("Documentos del trámite", "respaldo", "cargar-respaldo"),
    ):
        enlace = enlace_renderizado(pantalla, texto)
        assert enlace == f"{detalle}?abrir={abrir}&{query}#{ancla}"

    borrador = "Papelería resmas x10"
    datos.update(concepto=borrador, monto_estimado="-5", centro_costo=str(centro_borrador.pk))
    invalida = enviar_sin_escrituras(destino, datos, 400)
    cancelar = enlace_renderizado(invalida, "Cancelar")
    assert cancelar == detalle_con_origen
    assert enlace_renderizado(cliente.get(cancelar), "Volver al listado") == lista_con_origen
    destino, datos = formulario_renderizado(invalida, corregir)
    assert datos["bandeja"] == origen
    datos["monto_estimado"] = "1850,00"

    decidir("revertir", 1, "Revisar la observación inicial")
    if sigue_observada:
        decidir("observar", 2, "Adjuntar un detalle actualizado")
    conflicto = enviar_sin_escrituras(destino, datos, 409)
    html = conflicto.content.decode()
    assert original not in html
    assert borrador in html
    assert enlace_renderizado(conflicto, "Volver al detalle") == detalle_con_origen
    if not sigue_observada:
        assert "Estado actual</dt><dd>Presentada" in html
        assert "Observación vigente" not in html
        assert f'action="{corregir}"' not in html
        assert "1850,00" in html
        assert centro_borrador.nombre in html
        enviar_sin_escrituras(destino, {**datos, "monto_estimado": "-5"}, 409)
        assert cliente.get(enlace_corregir)["Location"] == detalle_con_origen
        assert enlace_renderizado(cliente.get(detalle_con_origen), "Volver al listado") == (
            lista_con_origen
        )
        return

    assert "Adjuntar un detalle actualizado" in html
    assert "Datos vigentes de la solicitud" in html
    assert f">{gasto.concepto}</dd>" in html
    assert "1.200,00" in html
    assert f">{centro_actual.nombre}</dd>" in html
    assert "Confirmar corrección y reenviar" in html
    destino, reintento = formulario_renderizado(conflicto, corregir)
    assert reintento["version"] == "3"
    assert reintento["concepto"] == borrador
    assert reintento["monto_estimado"] == "1850,00"
    assert reintento["centro_costo"] == str(centro_borrador.pk)
    assert reintento["bandeja"] == origen
    assert enlace_renderizado(conflicto, "Cancelar") == detalle_con_origen

    # La versión del 409 también queda obsoleta si hay otro cambio antes de confirmar.
    decidir("revertir", 3, "Actualizar el pedido de corrección")
    vigente = decidir("observar", 4, "Confirmar cantidad y centro de costo")
    otro_conflicto = enviar_sin_escrituras(destino, reintento, 409)
    assert "Confirmar cantidad y centro de costo" in otro_conflicto.content.decode()
    destino, reintento = formulario_renderizado(otro_conflicto, corregir)
    assert reintento["version"] == str(vigente.version)
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        guardada = cliente.post(destino, reintento, follow=True)
    assert guardada.redirect_chain == [(detalle_con_origen, 302)]
    assert guardada.status_code == 200
    assert len(callbacks) == 1
    assert gasto.decisiones.count() == 5
    subsanacion = gasto.subsanaciones.get()
    assert subsanacion.decision_observacion.motivo == "Confirmar cantidad y centro de costo"
    assert subsanacion.concepto_nuevo == borrador
    assert subsanacion.centro_costo_nuevo_id == centro_borrador.pk
    aviso = avisos.get(tipo=TipoAviso.SOLICITUD_GASTO_CORREGIDA)
    assert (aviso.origen_gasto_id, aviso.destinatario_id) == (subsanacion.pk, decisor.subject_id)
    assert "Subsanación de solicitud" in guardada.content.decode()
    assert "1.850,00" in guardada.content.decode()
    assert enlace_renderizado(guardada, "Volver al listado") == lista_con_origen


@pytest.mark.django_db
def test_guardar_y_reenviar_admite_los_datos_actuales_sin_respaldo(
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    accounts, _ = demo_accounts
    titular = accounts["demo_a"]
    gasto = crear_gasto_sintetico(solicitante=titular, monto_estimado=Decimal("1234.56"))
    decide_expense(
        actor=_actor(accounts["demo_o"], {"gastos.decidir", "gastos.consultar_todas"}),
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=gasto.version,
        motivo="Revisar concepto.",
    )
    gasto.refresh_from_db()
    cliente = _client_como(titular, {"gastos.presentar", "gastos.consultar_propias"})
    respuesta = cliente.post(
        reverse("gastos:corregir", args=[gasto.pk]),
        {"version": gasto.version, "concepto": gasto.concepto, "monto_estimado": "1.234,56"},
    )

    assert respuesta.status_code == 302
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.PRESENTADA
    evento = gasto.subsanaciones.get()
    assert evento.concepto_anterior == evento.concepto_nuevo == gasto.concepto
    assert evento.monto_anterior == evento.monto_nuevo == Decimal("1234.56")


@pytest.mark.django_db(transaction=True)
def test_avisos_observada_y_reenvio_no_emite_nueva_solicitud(
    demo_accounts: tuple[dict[str, Any], str],
    settings: Any,
) -> None:
    settings.AVISOS_EMAIL_ENABLED = False
    mail.outbox.clear()
    accounts, _ = demo_accounts
    user_a = accounts["demo_a"]
    user_o = accounts["demo_o"]
    gasto = crear_gasto_sintetico(
        concepto="Servicio técnico",
        monto_estimado=Decimal("4000.00"),
        unidad_requirente="Taller",
        solicitante=user_a,
    )
    decide_expense(
        actor=_actor(user_o, {"gastos.decidir", "gastos.consultar_todas"}),
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=0,
        motivo="Adjuntar detalle",
    )
    decision = DecisionGasto.objects.get(
        solicitud=gasto, estado_resultante=EstadoSolicitud.OBSERVADA
    )
    assert decision.get_estado_resultante_display() == "Observada"

    aviso = Aviso.objects.filter(
        destinatario=user_a,
        tipo=TipoAviso.DECISION_SOLICITUD_GASTO,
        decision_id=decision.pk,
    ).first()
    assert aviso is not None
    assert IntencionCorreo.objects.filter(aviso=aviso).count() == 0
    assert len(mail.outbox) == 0

    # Reenvío no genera aviso nueva_solicitud_gasto para operadores
    avisos_previos = Aviso.objects.filter(
        solicitud_id=gasto.pk,
        tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
    ).count()
    corregir_solicitud_gasto(
        actor=_actor(user_a, {"gastos.presentar", "gastos.consultar_propias"}),
        solicitud_id=gasto.pk,
        expected_version=1,
        concepto="Servicio técnico detallado",
        monto_estimado=Decimal("4000.00"),
        centro_costo=None,
    )
    avisos_post = Aviso.objects.filter(
        solicitud_id=gasto.pk,
        tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
    ).count()
    assert avisos_post == avisos_previos
    assert generar_aviso_decision_gasto(decision.pk, preparar_correo=False) == 0


@pytest.mark.django_db(transaction=True)
def test_concurrencia_real_subsanacion_postgresql(
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    """Concurrencia real en PostgreSQL: dos subsanaciones simultáneas a la misma versión."""
    accounts, _ = demo_accounts
    user_a = accounts["demo_a"]
    user_o = accounts["demo_o"]

    gasto = crear_gasto_sintetico(
        concepto="Equipamiento laboratorio",
        monto_estimado=Decimal("10000.00"),
        unidad_requirente="Física",
        solicitante=user_a,
    )
    decide_expense(
        actor=_actor(user_o, {"gastos.decidir", "gastos.consultar_todas"}),
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=0,
        motivo="Detallar equipamiento",
    )

    url = reverse("gastos:corregir", kwargs={"pk": gasto.pk})
    barrier = Barrier(2)
    results: list[int | Exception | None] = [None, None]
    payloads = [
        {
            "version": "1",
            "concepto": "Equipamiento laboratorio lote A",
            "monto_estimado": "10500,00",
            "centro_costo": "",
        },
        {
            "version": "1",
            "concepto": "Equipamiento laboratorio lote B",
            "monto_estimado": "11250,00",
            "centro_costo": "",
        },
    ]

    def worker(idx: int) -> None:
        connections.close_all()
        try:
            client = Client()
            client.force_login(user_a)
            barrier.wait(timeout=10)
            resp = client.post(url, payloads[idx])
            results[idx] = resp.status_code
        except Exception as exc:
            results[idx] = exc
        finally:
            connections.close_all()

    t1 = Thread(target=worker, args=(0,))
    t2 = Thread(target=worker, args=(1,))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert not t1.is_alive(), "El hilo 1 quedó bloqueado."
    assert not t2.is_alive(), "El hilo 2 quedó bloqueado."

    status_codes = sorted(r for r in results if isinstance(r, int))
    assert status_codes == [302, 409], f"Resultados inesperados de concurrencia: {results}"

    winner_idx = results.index(302)
    expected_concepto = payloads[winner_idx]["concepto"]
    expected_monto = (
        Decimal("10500.00") if winner_idx == 0 else Decimal("11250.00")
    )

    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.PRESENTADA
    assert gasto.version == 2
    assert gasto.concepto == expected_concepto
    assert gasto.monto_estimado == expected_monto

    subsanaciones = SubsanacionGasto.objects.filter(solicitud=gasto)
    assert subsanaciones.count() == 1
    assert subsanaciones.first().autor == user_a


DATOS_TRANSFERENCIA_244 = {
    "titular_nombre": "Proveedor Sintético 244 SRL",
    "identificacion": "30-71244001-9",
    "cbu_alias": "alias.sintetico.244",
    "correo_comprobante": "pagos244@sintetico.test",
    "centro_costo": "Laboratorio 244",
}

DATOS_TRANSFERENCIA_244_REV2 = {
    "titular_nombre": "Proveedor Sintético 244 Actualizado",
    "identificacion": "30-71244002-7",
    "cbu_alias": "alias.corregido.244",
    "correo_comprobante": "pagos244.nuevo@sintetico.test",
    "centro_costo": "Laboratorio 244",
}


def test_evidencia_y_resumen_reenvio_observada_sin_bd() -> None:
    """Valida reglas puras de elegibilidad y que el resumen no exponga datos bancarios."""
    fecha = datetime(2026, 12, 19, 15, 30, tzinfo=UTC)
    obs = SimpleNamespace(pk=1, fecha=fecha)
    rev1 = SimpleNamespace(
        numero_revision=1,
        fecha_hora=fecha,
        titular_nombre="Proveedor Oculto SA",
        identificacion="30-79999999-1",
        cbu_alias="cbu.confidencial.244",
        correo_comprobante="secreto@proveedor.test",
    )
    rev2 = SimpleNamespace(
        numero_revision=2,
        fecha_hora=fecha,
        titular_nombre="Proveedor Oculto SA",
        identificacion="30-79999999-1",
        cbu_alias="cbu.confidencial.v2",
        correo_comprobante="secreto2@proveedor.test",
    )
    doc_nuevo = SimpleNamespace(
        reemplaza_id=None,
        nombre_original="presupuesto-244.pdf",
        fecha_incorporacion=fecha,
        get_tipo_display=lambda: "Presupuesto o proforma",
    )
    doc_reemplazo = SimpleNamespace(
        reemplaza_id=10,
        nombre_original="factura-244-v2.pdf",
        fecha_incorporacion=fecha,
        get_tipo_display=lambda: "Factura de proveedor",
    )
    factura_invalida = EstadoRespaldoReintegro(
        estado="observada",
        documento_id=5,
        valido_para_subsanar=False,
        etiqueta_estado="Observada",
        mensaje_ayuda="Reemplazá la factura observada.",
        mensaje_error="La factura vigente fue observada.",
    )
    factura_valida = EstadoRespaldoReintegro(
        estado="aceptada",
        documento_id=6,
        valido_para_subsanar=True,
        etiqueta_estado="Aceptada",
        mensaje_ayuda="Factura vigente aceptada.",
        mensaje_error="",
    )

    assert EvidenciaReenvioObservada().puede_reenviar is False
    assert EvidenciaReenvioObservada(observacion=obs).puede_reenviar is False

    solo_transf_v1 = EvidenciaReenvioObservada(observacion=obs, revision_transferencia=rev1)
    assert solo_transf_v1.puede_reenviar is True
    resumen_v1 = _resumen_cambios_observada(solo_transf_v1)
    assert len(resumen_v1) == 1
    assert resumen_v1[0]["titulo"] == "Datos de transferencia"
    assert "informados (revisión 1)" in resumen_v1[0]["detalle"]

    ambos = EvidenciaReenvioObservada(
        observacion=obs,
        revision_transferencia=rev2,
        respaldos_comerciales=(doc_nuevo, doc_reemplazo),
    )
    assert ambos.puede_reenviar is True
    resumen_ambos = _resumen_cambios_observada(ambos)
    assert [item["titulo"] for item in resumen_ambos] == [
        "Datos de transferencia",
        "Respaldo comercial incorporado",
        "Respaldo comercial reemplazado",
    ]
    assert "actualizados (revisión 2)" in resumen_ambos[0]["detalle"]
    assert "presupuesto-244.pdf" in resumen_ambos[1]["detalle"]
    assert "factura-244-v2.pdf" in resumen_ambos[2]["detalle"]
    texto_resumen = " ".join(f"{item['titulo']} {item['detalle']}" for item in resumen_ambos)
    for dato_sensible in (
        "Proveedor Oculto SA",
        "30-79999999-1",
        "cbu.confidencial.v2",
        "secreto2@proveedor.test",
    ):
        assert dato_sensible not in texto_resumen

    reintegro_bloqueado = EvidenciaReenvioObservada(
        observacion=obs,
        revision_transferencia=rev2,
        estado_factura_reintegro=factura_invalida,
    )
    assert reintegro_bloqueado.tiene_transferencia is True
    assert reintegro_bloqueado.bloqueada_por_factura_reintegro is True
    assert reintegro_bloqueado.puede_reenviar is False

    reintegro_habilitado = EvidenciaReenvioObservada(
        observacion=obs,
        revision_transferencia=rev2,
        estado_factura_reintegro=factura_valida,
    )
    assert reintegro_habilitado.puede_reenviar is True


def _seccion_observacion_html(html: str) -> str:
    inicio = html.index('id="observacion-solicitud"')
    fin = html.index("</section>", inicio)
    return html[inicio:fin]


@pytest.mark.django_db
@pytest.mark.parametrize("modo", ["transferencia", "ambos"])
def test_reenvio_desde_detalle_tras_transferencia_sola_y_ambos(
    demo_accounts: tuple[dict[str, Any], str],
    csrf_auth_client: Any,
    django_capture_on_commit_callbacks: Any,
    settings: Any,
    modo: str,
) -> None:
    settings.AVISOS_EMAIL_ENABLED = False
    cuentas, _ = demo_accounts
    titular = cuentas["demo_a"]
    decisor = cuentas["demo_o"]
    for grupo in ("documentos_aporte", "documentos_metadatos"):
        titular.groups.add(Group.objects.get_or_create(name=grupo)[0])
    actor_o = _actor(decisor, {"gastos.decidir", "gastos.consultar_todas"})
    centro = CentroCosto.objects.create(codigo="lab-244", nombre="Laboratorio 244", activo=True)
    gasto = crear_gasto_sintetico(
        concepto="Equipamiento sintético 244",
        monto_estimado=Decimal("3450.75"),
        unidad_requirente="Depto Química",
        solicitante=titular,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centro,
    )
    registrar_revision_datos_transferencia(
        actor=_actor(titular, {"gastos.presentar", "gastos.consultar_propias"}),
        solicitud_id=gasto.pk,
        datos=DATOS_TRANSFERENCIA_244,
    )
    with django_capture_on_commit_callbacks(execute=True):
        decide_expense(
            actor=actor_o,
            solicitud_id=gasto.pk,
            action="observar",
            expected_version=0,
            motivo="Corregí el alias de transferencia antes de reenviar.",
        )
    gasto.refresh_from_db()
    observacion = gasto.decisiones.get()
    version_observada = gasto.version
    datos_originales = (gasto.concepto, gasto.monto_estimado, gasto.centro_costo_id)

    origen = urlencode({"q": "equipamiento", "estado": "observada", "atencion": "1"})
    query = urlencode({"bandeja": origen})
    url_detalle = reverse("gastos:detalle", args=[gasto.pk])
    url_detalle_bandeja = f"{url_detalle}?{query}"
    url_lista_bandeja = f"{reverse('gastos:lista')}?{origen}"
    url_corregir = reverse("gastos:corregir", args=[gasto.pk])
    url_transferencia = reverse("gastos:datos-transferencia", args=[gasto.pk])

    cliente, token = csrf_auth_client(titular)
    detalle_inicial = cliente.get(url_detalle_bandeja)
    assertContains(detalle_inicial, "Corregí el alias de transferencia antes de reenviar.")
    assertNotContains(detalle_inicial, "Reenviar a revisión")
    assertNotContains(detalle_inicial, "Cambios registrados tras la observación")

    with django_capture_on_commit_callbacks(execute=True):
        resp_transf = cliente.post(
            url_transferencia,
            {
                "csrfmiddlewaretoken": token,
                "bandeja": origen,
                **DATOS_TRANSFERENCIA_244_REV2,
            },
        )
    assert resp_transf.status_code == 302
    assert resp_transf.url == url_detalle_bandeja
    gasto.refresh_from_db()
    assert (gasto.estado, gasto.version) == (EstadoSolicitud.OBSERVADA, version_observada)
    assert not gasto.subsanaciones.exists()
    assert not Aviso.objects.filter(
        solicitud_id=gasto.pk, tipo=TipoAviso.SOLICITUD_GASTO_CORREGIDA
    ).exists()

    if modo == "ambos":
        with django_capture_on_commit_callbacks(execute=True):
            resp_doc = cliente.post(
                reverse("gastos:documentos", args=[gasto.pk]),
                {
                    "csrfmiddlewaretoken": token,
                    "archivo": pdf_comprobante("presupuesto-244.pdf"),
                    "tipo": Documento.Tipo.PRESUPUESTO_PROFORMA,
                    "procedencia": Documento.Procedencia.SOLICITANTE,
                    "reemplaza_id": "",
                    "origen_aporte": "detalle",
                    "bandeja": origen,
                },
            )
        assert resp_doc.status_code == 302
        assert resp_doc.url == f"{url_detalle_bandeja}#respaldo-documental"
        gasto.refresh_from_db()
        assert (gasto.estado, gasto.version) == (EstadoSolicitud.OBSERVADA, version_observada)
        assert not gasto.subsanaciones.exists()
        assert not Aviso.objects.filter(
            solicitud_id=gasto.pk, tipo=TipoAviso.SOLICITUD_GASTO_CORREGIDA
        ).exists()

    detalle = cliente.get(url_detalle_bandeja)
    html_detalle = detalle.content.decode("utf-8")
    assertContains(detalle, "Reenviar a revisión", count=1)
    assertContains(detalle, "Corregir solicitud")
    bloque_obs = _seccion_observacion_html(html_detalle)
    assert "Corregí el alias de transferencia antes de reenviar." in bloque_obs
    assert "Cambios registrados tras la observación" in bloque_obs
    assert "Datos de transferencia:" in bloque_obs
    assert "actualizados (revisión 2)" in bloque_obs
    if modo == "ambos":
        assert "Respaldo comercial incorporado:" in bloque_obs
        assert "presupuesto-244.pdf" in bloque_obs
    # El bloque de observación no expone datos bancarios adicionales.
    for valor_bancario in (
        DATOS_TRANSFERENCIA_244_REV2["titular_nombre"],
        DATOS_TRANSFERENCIA_244_REV2["identificacion"],
        DATOS_TRANSFERENCIA_244_REV2["cbu_alias"],
        DATOS_TRANSFERENCIA_244_REV2["correo_comprobante"],
    ):
        assert valor_bancario not in bloque_obs

    destino, datos_form = formulario_renderizado(detalle, url_corregir)
    assert destino == f"{url_corregir}#observacion-solicitud"
    assert datos_form["accion"] == "reenviar_desde_detalle"
    assert datos_form["version"] == str(version_observada)
    assert datos_form["bandeja"] == origen

    # Sin CSRF -> 403
    datos_sin_csrf = {k: v for k, v in datos_form.items() if k != "csrfmiddlewaretoken"}
    assert cliente.post(url_corregir, datos_sin_csrf).status_code == 403

    # Confirmar reenvío ignora campos básicos inyectados y registra 1 subsanación y 1 aviso.
    datos_con_inyeccion = {
        **datos_form,
        "concepto": "Intento alterar concepto",
        "monto_estimado": "1,00",
        "centro_costo": "",
    }
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        resp_reenvio = cliente.post(url_corregir, datos_con_inyeccion)
    assert resp_reenvio.status_code == 302
    assert resp_reenvio.url == f"{url_detalle_bandeja}#top"
    assert len(callbacks) == 1

    gasto.refresh_from_db()
    assert (gasto.estado, gasto.version) == (EstadoSolicitud.PRESENTADA, version_observada + 1)
    assert (gasto.concepto, gasto.monto_estimado, gasto.centro_costo_id) == datos_originales
    assert gasto.tramite_base.centro_costo_codigo == centro.codigo
    sub = gasto.subsanaciones.get()
    assert sub.decision_observacion_id == observacion.pk
    assert sub.autor_id == titular.pk
    aviso = Aviso.objects.get(
        solicitud_id=gasto.pk,
        tipo=TipoAviso.SOLICITUD_GASTO_CORREGIDA,
        origen_gasto_id=sub.pk,
    )
    assert aviso.destinatario_id == decisor.pk

    final = cliente.get(resp_reenvio.url)
    assertNotContains(final, "Reenviar a revisión")
    assert enlace_renderizado(final, "Volver al listado") == url_lista_bandeja

    # Doble envío -> 409 con error visible aunque el estado ya sea Presentada y sin duplicar avisos.
    with django_capture_on_commit_callbacks(execute=True) as callbacks_dup:
        duplicado = cliente.post(url_corregir, datos_form)
    assert duplicado.status_code == 409
    assert not callbacks_dup
    html_dup = duplicado.content.decode("utf-8")
    assert 'id="observacion-solicitud"' in html_dup
    assert "ya no admite subsanación" in html_dup
    assert enlace_renderizado(duplicado, "Volver al listado") == url_lista_bandeja
    assert gasto.subsanaciones.count() == 1
    assert Aviso.objects.filter(
        solicitud_id=gasto.pk, tipo=TipoAviso.SOLICITUD_GASTO_CORREGIDA
    ).count() == 1

    # Una nueva observación posterior no reutiliza la evidencia del ciclo anterior.
    with django_capture_on_commit_callbacks(execute=True):
        decide_expense(
            actor=actor_o,
            solicitud_id=gasto.pk,
            action="observar",
            expected_version=gasto.version,
            motivo="Nueva observación tras el primer reenvío.",
        )
    gasto.refresh_from_db()
    detalle_obs2 = cliente.get(url_detalle_bandeja)
    assertContains(detalle_obs2, "Nueva observación tras el primer reenvío.")
    assertNotContains(detalle_obs2, "Reenviar a revisión")
    assertNotContains(detalle_obs2, "Cambios registrados tras la observación")
    resp_obs2_sin_ev = cliente.post(
        url_corregir,
        {
            "csrfmiddlewaretoken": datos_form["csrfmiddlewaretoken"],
            "accion": "reenviar_desde_detalle",
            "version": str(gasto.version),
            "bandeja": origen,
        },
    )
    assert resp_obs2_sin_ev.status_code == 409
    assert gasto.subsanaciones.count() == 1


@pytest.mark.django_db
def test_reenvio_por_transferencia_proveedor_frecuente_no_expone_bancarios(
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    cuentas, _ = demo_accounts
    titular = cuentas["demo_a"]
    operador = cuentas["demo_o"]
    proveedor = ProveedorFrecuente.objects.create(
        nombre="Editorial Técnica Sintética",
        identificacion="30-71999888-2",
        cbu_alias="editorial.secreto.coop",
        correo_comprobante="tesoreria.secreto@editorial.test",
        activo=True,
    )
    gasto = crear_gasto_sintetico(
        concepto="Libros de cátedra",
        monto_estimado=Decimal("8900.00"),
        solicitante=titular,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    decide_expense(
        actor=_actor(operador, {"gastos.decidir", "gastos.consultar_todas"}),
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=0,
        motivo="Elegí el proveedor frecuente del catálogo.",
    )
    gasto.refresh_from_db()

    cliente_titular = Client()
    cliente_titular.force_login(titular)
    resp_guardar = cliente_titular.post(
        reverse("gastos:datos-transferencia", args=[gasto.pk]),
        {"proveedor_frecuente": str(proveedor.pk)},
    )
    assert resp_guardar.status_code == 302
    rev = RevisionDatosTransferencia.objects.get(solicitud=gasto)
    assert rev.origen_proveedor_frecuente is True

    detalle_titular = cliente_titular.get(reverse("gastos:detalle", args=[gasto.pk]))
    html_titular = detalle_titular.content.decode("utf-8")
    assertContains(detalle_titular, "Reenviar a revisión", count=1)
    seccion_obs = _seccion_observacion_html(html_titular)
    assert "informados (revisión 1)" in seccion_obs
    assert proveedor.cbu_alias not in seccion_obs
    assert proveedor.correo_comprobante not in seccion_obs
    # Decisión G04 (#296): el titular verifica CBU/alias y correo de su propia solicitud en detalle
    assert proveedor.cbu_alias in html_titular
    assert proveedor.correo_comprobante in html_titular

    # Operador sin gastos.registrar_pago no ve datos bancarios ni el bloque de cambios del titular.
    cliente_op = Client()
    cliente_op.force_login(operador)
    detalle_op = cliente_op.get(reverse("gastos:detalle", args=[gasto.pk]))
    html_op = detalle_op.content.decode("utf-8")
    assertNotContains(detalle_op, "Reenviar a revisión")
    assertNotContains(detalle_op, "Cambios registrados tras la observación")
    for secreto in (
        proveedor.nombre,
        proveedor.identificacion,
        proveedor.cbu_alias,
        proveedor.correo_comprobante,
    ):
        assert secreto not in html_op

    resp_reenvio = cliente_titular.post(
        reverse("gastos:corregir", args=[gasto.pk]),
        {"accion": "reenviar_desde_detalle", "version": str(gasto.version)},
    )
    assert resp_reenvio.status_code == 302
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.PRESENTADA
    assert gasto.subsanaciones.count() == 1


@pytest.mark.django_db
def test_reenvio_por_transferencia_en_reintegro_preserva_requisito_factura(
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    cuentas, _ = demo_accounts
    titular = cuentas["demo_a"]
    operador = cuentas["demo_o"]
    for grupo in ("documentos_aporte", "documentos_metadatos"):
        titular.groups.add(Group.objects.get_or_create(name=grupo)[0])
    for grupo in ("documentos_revision", "documentos_metadatos"):
        operador.groups.add(Group.objects.get_or_create(name=grupo)[0])
    actor_a = _actor(
        titular,
        {"gastos.presentar", "gastos.consultar_propias", "documentos.incorporar"},
    )
    actor_o = _actor(
        operador,
        {
            "gastos.decidir",
            "gastos.consultar_todas",
            "documentos.revisar",
            "documentos.consultar_metadatos",
        },
    )
    cliente = Client()
    cliente.force_login(titular)

    # 1. Reintegro con factura observada: actualizar transferencia no habilita reenvío (400).
    reint_obs = crear_gasto_sintetico(
        concepto="Reintegro con factura observada",
        monto_estimado=Decimal("2500.00"),
        solicitante=titular,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )
    fac_mala = incorporar(
        actor=actor_a,
        referencia=f"gastos:{reint_obs.pk}",
        archivo=pdf_comprobante("factura-borrosa.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    revisar(
        actor=actor_o,
        documento_id=fac_mala.pk,
        resultado=RevisionDocumento.Resultado.OBSERVADO,
        motivo="Imagen ilegible.",
        revision_esperada=0,
    )
    decide_expense(
        actor=actor_o,
        solicitud_id=reint_obs.pk,
        action="observar",
        expected_version=0,
        motivo="Corregí la factura y el CBU.",
    )
    reint_obs.refresh_from_db()
    registrar_revision_datos_transferencia(
        actor=actor_a, solicitud_id=reint_obs.pk, datos=DATOS_TRANSFERENCIA_244
    )

    detalle_bloq = cliente.get(reverse("gastos:detalle", args=[reint_obs.pk]))
    assertContains(detalle_bloq, "Cambios registrados tras la observación")
    assertContains(detalle_bloq, "Respaldo fiscal requerido para reenviar")
    assertNotContains(detalle_bloq, "Reenviar a revisión")
    resp_400 = cliente.post(
        reverse("gastos:corregir", args=[reint_obs.pk]),
        {"accion": "reenviar_desde_detalle", "version": str(reint_obs.version)},
    )
    assert resp_400.status_code == 400
    assertContains(resp_400, "factura del proveedor vigente fue observada", status_code=400)
    reint_obs.refresh_from_db()
    assert reint_obs.estado == EstadoSolicitud.OBSERVADA
    assert not reint_obs.subsanaciones.exists()

    # 2. Reintegro con factura previa aceptada: actualizar transferencia habilita reenvío.
    reint_ok = crear_gasto_sintetico(
        concepto="Reintegro con factura vigente aceptada",
        monto_estimado=Decimal("4200.00"),
        solicitante=titular,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )
    fac_ok = incorporar(
        actor=actor_a,
        referencia=f"gastos:{reint_ok.pk}",
        archivo=pdf_comprobante("factura-ok.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    revisar(
        actor=actor_o,
        documento_id=fac_ok.pk,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
        revision_esperada=0,
    )
    decide_expense(
        actor=actor_o,
        solicitud_id=reint_ok.pk,
        action="observar",
        expected_version=0,
        motivo="Corregí el alias de tu cuenta para el reintegro.",
    )
    reint_ok.refresh_from_db()
    registrar_revision_datos_transferencia(
        actor=actor_a, solicitud_id=reint_ok.pk, datos=DATOS_TRANSFERENCIA_244
    )

    detalle_ok = cliente.get(reverse("gastos:detalle", args=[reint_ok.pk]))
    assertContains(detalle_ok, "Reenviar a revisión", count=1)
    assertNotContains(detalle_ok, "Respaldo fiscal requerido para reenviar")
    resp_ok = cliente.post(
        reverse("gastos:corregir", args=[reint_ok.pk]),
        {"accion": "reenviar_desde_detalle", "version": str(reint_ok.version)},
    )
    assert resp_ok.status_code == 302
    reint_ok.refresh_from_db()
    assert reint_ok.estado == EstadoSolicitud.PRESENTADA
    assert reint_ok.subsanaciones.count() == 1


@pytest.mark.django_db
def test_reenvio_desde_detalle_evidencia_invalida_nueva_obs_permisos_y_borrador(
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    cuentas, _ = demo_accounts
    titular = cuentas["demo_a"]
    ajeno = cuentas["demo_b"]
    operador = cuentas["demo_o"]
    actor_a = _actor(titular, {"gastos.presentar", "gastos.consultar_propias"})
    actor_o = _actor(operador, {"gastos.decidir", "gastos.consultar_todas"})

    gasto = crear_gasto_sintetico(
        concepto="Servicio observado 244",
        monto_estimado=Decimal("1800.00"),
        solicitante=titular,
    )
    otro_gasto = crear_gasto_sintetico(
        concepto="Otro gasto del mismo titular",
        monto_estimado=Decimal("900.00"),
        solicitante=titular,
    )
    # Revisión anterior a la observación no habilita reenvío.
    registrar_revision_datos_transferencia(
        actor=actor_a, solicitud_id=gasto.pk, datos=DATOS_TRANSFERENCIA_244
    )
    decide_expense(
        actor=actor_o,
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=0,
        motivo="Primera observación de transferencia.",
    )
    gasto.refresh_from_db()
    # Revisión posterior en otro gasto tampoco habilita reenvío en este trámite.
    registrar_revision_datos_transferencia(
        actor=actor_a, solicitud_id=otro_gasto.pk, datos=DATOS_TRANSFERENCIA_244_REV2
    )

    origen = urlencode({"estado": "observada", "page": "2"})
    query = urlencode({"bandeja": origen})
    url_detalle = f"{reverse('gastos:detalle', args=[gasto.pk])}?{query}"
    url_lista = f"{reverse('gastos:lista')}?{origen}"
    url_corregir = reverse("gastos:corregir", args=[gasto.pk])
    url_transferencia = reverse("gastos:datos-transferencia", args=[gasto.pk])

    cliente_a = Client()
    cliente_a.force_login(titular)
    cliente_b = Client()
    cliente_b.force_login(ajeno)
    cliente_o = Client()
    cliente_o.force_login(operador)

    assertNotContains(cliente_a.get(url_detalle), "Reenviar a revisión")
    sin_evidencia = cliente_a.post(
        url_corregir,
        {
            "accion": "reenviar_desde_detalle",
            "version": str(gasto.version),
            "bandeja": origen,
        },
    )
    assert sin_evidencia.status_code == 409
    assertContains(
        sin_evidencia,
        "Actualizá los datos de transferencia o cargá o reemplazá un respaldo comercial",
        status_code=409,
    )
    assert enlace_renderizado(sin_evidencia, "Volver al listado") == url_lista

    # Versión inválida -> 400 conservando filtros.
    ver_invalida = cliente_a.post(
        url_corregir,
        {"accion": "reenviar_desde_detalle", "version": "abc", "bandeja": origen},
    )
    assert ver_invalida.status_code == 400
    assert enlace_renderizado(ver_invalida, "Volver al listado") == url_lista

    # Error de validación en transferencia conserva borrador, filtros y estado Observada.
    borrador_invalido = cliente_a.post(
        url_transferencia,
        {
            "bandeja": origen,
            "titular_nombre": "Borrador Transferencia Conservado",
            "identificacion": "",
            "cbu_alias": "",
            "correo_comprobante": "",
        },
    )
    assert borrador_invalido.status_code == 400
    html_borrador = borrador_invalido.content.decode("utf-8")
    assert "Borrador Transferencia Conservado" in html_borrador
    assert enlace_renderizado(borrador_invalido, "Volver al listado") == url_lista
    assertNotContains(borrador_invalido, "Reenviar a revisión", status_code=400)
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.OBSERVADA

    # Permisos: ajeno -> 404, operador -> 403.
    payload_obs1 = {
        "accion": "reenviar_desde_detalle",
        "version": str(gasto.version),
        "bandeja": origen,
    }
    assert cliente_b.post(url_corregir, payload_obs1).status_code == 404
    assert cliente_o.post(url_corregir, payload_obs1).status_code == 403

    # Registrar transferencia posterior y probar reversión + nueva observación (obsoleta).
    registrar_revision_datos_transferencia(
        actor=actor_a, solicitud_id=gasto.pk, datos=DATOS_TRANSFERENCIA_244_REV2
    )
    assertContains(cliente_a.get(url_detalle), "Reenviar a revisión", count=1)

    decide_expense(
        actor=actor_o,
        solicitud_id=gasto.pk,
        action="revertir",
        expected_version=gasto.version,
        motivo="Ampliar motivo de observación.",
    )
    decide_expense(
        actor=actor_o,
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=gasto.version + 1,
        motivo="Segunda observación vigente.",
    )
    gasto.refresh_from_db()

    # El envío con la versión de la 1.ª observación da 409 y la evidencia vieja ya no vale.
    obsoleto = cliente_a.post(url_corregir, payload_obs1)
    assert obsoleto.status_code == 409
    assertContains(obsoleto, "La solicitud cambió", status_code=409)
    assertContains(obsoleto, "Segunda observación vigente.", status_code=409)
    assertNotContains(obsoleto, "Reenviar a revisión", status_code=409)
    assert enlace_renderizado(obsoleto, "Volver al listado") == url_lista

    sin_evidencia_obs2 = cliente_a.post(
        url_corregir,
        {
            "accion": "reenviar_desde_detalle",
            "version": str(gasto.version),
            "bandeja": origen,
        },
    )
    assert sin_evidencia_obs2.status_code == 409
    assert not gasto.subsanaciones.exists()

    # Nueva revisión posterior a la 2da observación habilita, pero sin gastos.presentar -> 403.
    registrar_revision_datos_transferencia(
        actor=actor_a, solicitud_id=gasto.pk, datos=DATOS_TRANSFERENCIA_244
    )
    titular.groups.remove(Group.objects.get(name="gastos_solicitante"))
    titular.groups.add(Group.objects.get_or_create(name="gastos_lectura")[0])
    assertNotContains(cliente_a.get(url_detalle), "Reenviar a revisión")
    assert (
        cliente_a.post(
            url_corregir,
            {"accion": "reenviar_desde_detalle", "version": str(gasto.version)},
        ).status_code
        == 403
    )
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.OBSERVADA
    assert not gasto.subsanaciones.exists()


@pytest.mark.django_db(transaction=True)
def test_concurrencia_real_reenvio_desde_detalle_postgresql(
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    """Dos reenvíos simultáneos desde el detalle se serializan en PostgreSQL (302 y 409)."""
    cuentas, _ = demo_accounts
    titular = cuentas["demo_a"]
    operador = cuentas["demo_o"]
    gasto = crear_gasto_sintetico(
        concepto="Equipamiento concurrente 244",
        monto_estimado=Decimal("7500.00"),
        solicitante=titular,
    )
    decide_expense(
        actor=_actor(operador, {"gastos.decidir", "gastos.consultar_todas"}),
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=0,
        motivo="Actualizar datos de transferencia.",
    )
    registrar_revision_datos_transferencia(
        actor=_actor(titular, {"gastos.presentar", "gastos.consultar_propias"}),
        solicitud_id=gasto.pk,
        datos=DATOS_TRANSFERENCIA_244,
    )
    gasto.refresh_from_db()
    url = reverse("gastos:corregir", kwargs={"pk": gasto.pk})
    barrier = Barrier(2)
    results: list[int | Exception | None] = [None, None]

    def worker(idx: int) -> None:
        connections.close_all()
        try:
            client = Client()
            client.force_login(titular)
            barrier.wait(timeout=10)
            resp = client.post(
                url,
                {"accion": "reenviar_desde_detalle", "version": str(gasto.version)},
            )
            results[idx] = resp.status_code
        except Exception as exc:
            results[idx] = exc
        finally:
            connections.close_all()

    t1 = Thread(target=worker, args=(0,))
    t2 = Thread(target=worker, args=(1,))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert not t1.is_alive(), "El hilo 1 quedó bloqueado."
    assert not t2.is_alive(), "El hilo 2 quedó bloqueado."
    assert sorted(r for r in results if isinstance(r, int)) == [302, 409]
    gasto.refresh_from_db()
    assert gasto.estado == EstadoSolicitud.PRESENTADA
    assert gasto.version == 2
    assert SubsanacionGasto.objects.filter(solicitud=gasto).count() == 1
