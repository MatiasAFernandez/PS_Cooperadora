"""Pruebas Issue #295 (G07: Revertir decisión bajo historial; G08: historial de transferencia)."""

import re
from decimal import Decimal
from typing import Any

import pytest
from django.test import override_settings
from django.urls import reverse

from gastos.datos_transferencia import datos_de_revision, registrar_revision_datos_transferencia
from gastos.models import EstadoSolicitud, PagoExterno, RevisionDatosTransferencia
from gastos.payments import registrar_pago_externo
from gastos.services import decide_expense
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_pagos import pdf_comprobante

DATOS_REV_1 = {
    "titular_nombre": "Beneficiario Sintetico Uno",
    "identificacion": "20-30111222-3",
    "cbu_alias": "ALIAS.PRUEBA.295.UNO",
    "correo_comprobante": "beneficiario.uno.295@example.test",
    "centro_costo": "CC-SINT-295-UNO",
}

DATOS_REV_2 = {
    "titular_nombre": "Beneficiario Sintetico Dos",
    "identificacion": "27-30333444-5",
    "cbu_alias": "ALIAS.PRUEBA.295.DOS",
    "correo_comprobante": "beneficiario.dos.295@example.test",
    "centro_costo": "CC-SINT-295-DOS",
}

VALORES_SENSIBLES = tuple(DATOS_REV_1.values()) + tuple(DATOS_REV_2.values())


def _crear_gasto(titular: Any, *, estado: str = EstadoSolicitud.PRESENTADA):
    return crear_gasto_sintetico(
        concepto="Compra sintética Issue 295",
        monto_estimado=Decimal("3200.00"),
        unidad_requirente="Unidad sintética 295",
        solicitante=titular,
        estado=estado,
    )


def _tag_revertir(html: str):
    return re.search(r'<details\b[^>]*\sid="revertir-decision"[^>]*>', html)


# --------------------------------------------------------------------------- #
# G07 — Posición y comportamiento de «Revertir decisión»
# --------------------------------------------------------------------------- #


@pytest.mark.django_db
def test_g07_revertir_decision_aparece_debajo_del_historial_y_plegada_por_defecto(
    create_actor: Any, auth_client: Any
) -> None:
    titular, _ = create_actor("titular_295_g07", ["gastos.presentar", "gastos.consultar_propias"])
    operadora, actor_op = create_actor(
        "operadora_295_g07", ["gastos.decidir", "gastos.consultar_todas"]
    )
    solicitud = _crear_gasto(titular)
    solicitud = decide_expense(
        actor=actor_op,
        solicitud_id=solicitud.pk,
        action="aceptar",
        expected_version=solicitud.version,
        motivo="Aprobación sintética para prueba G07",
    )

    detalle = reverse("gastos:detalle", kwargs={"pk": solicitud.pk})
    respuesta = auth_client(operadora).get(detalle)
    assert respuesta.status_code == 200
    html = respuesta.content.decode()

    pos_historial = html.index('id="historial-heading"')
    pos_revertir = html.index('id="revertir-decision"')
    pos_aside = html.index('<aside class="sd-side">')
    assert pos_historial < pos_revertir < pos_aside

    tag_revertir = _tag_revertir(html)
    assert tag_revertir is not None
    assert re.search(r"\sopen(?:\s|=|>)", tag_revertir.group()) is None


@pytest.mark.django_db
def test_g07_revertir_decision_se_reabre_en_error_de_validacion_debajo_del_historial(
    create_actor: Any, auth_client: Any
) -> None:
    titular, _ = create_actor("titular_295_err", ["gastos.presentar", "gastos.consultar_propias"])
    operadora, actor_op = create_actor(
        "operadora_295_err", ["gastos.decidir", "gastos.consultar_todas"]
    )
    solicitud = _crear_gasto(titular)
    solicitud = decide_expense(
        actor=actor_op,
        solicitud_id=solicitud.pk,
        action="aceptar",
        expected_version=solicitud.version,
        motivo="Aprobación inicial",
    )

    decidir = reverse("gastos:decidir", kwargs={"pk": solicitud.pk})
    respuesta = auth_client(operadora).post(
        decidir,
        {"action": "revertir", "version": solicitud.version, "motivo": "   "},
    )
    assert respuesta.status_code == 400
    html = respuesta.content.decode()

    assert html.index('id="historial-heading"') < html.index('id="revertir-decision"')
    tag_revertir = _tag_revertir(html)
    assert tag_revertir is not None
    assert re.search(r"\sopen(?:\s|=|>)", tag_revertir.group()) is not None
    assert "data-detail-decision-error" in html

    solicitud.refresh_from_db()
    assert solicitud.estado == EstadoSolicitud.ACEPTADA


# --------------------------------------------------------------------------- #
# G08 — Eventos de datos de transferencia en el historial general
# --------------------------------------------------------------------------- #


@pytest.mark.django_db
def test_g08_como_historial_es_estrictamente_neutro(create_actor: Any) -> None:
    titular, actor_titular = create_actor(
        "titular_295_dto", ["gastos.presentar", "gastos.consultar_propias"]
    )
    solicitud = _crear_gasto(titular)
    rev1 = registrar_revision_datos_transferencia(
        actor=actor_titular, solicitud_id=solicitud.pk, datos=DATOS_REV_1
    )
    rev2 = registrar_revision_datos_transferencia(
        actor=actor_titular, solicitud_id=solicitud.pk, datos=DATOS_REV_2
    )

    dto1 = rev1.como_historial()
    dto2 = rev2.como_historial()

    assert dto1.evento_id == rev1.pk
    assert dto1.tramite_ref == f"gastos:{solicitud.pk}"
    assert dto1.tipo_evento == "datos_transferencia_registrados"
    assert dto1.actor_id == str(titular.pk)
    assert dto1.fecha_hora == rev1.fecha_hora
    assert dto1.estado_resultante is None
    assert dto1.motivo_o_detalle == "Revisión 1."

    assert dto2.evento_id == rev2.pk
    assert dto2.tramite_ref == f"gastos:{solicitud.pk}"
    assert dto2.tipo_evento == "datos_transferencia_actualizados"
    assert dto2.actor_id == str(titular.pk)
    assert dto2.fecha_hora == rev2.fecha_hora
    assert dto2.estado_resultante is None
    assert dto2.motivo_o_detalle == "Revisión 2."

    for dto in (dto1, dto2):
        texto = f"{dto.tipo_evento} {dto.motivo_o_detalle} {dto.estado_resultante}"
        for sensible in VALORES_SENSIBLES:
            assert sensible not in texto
        assert "frecuente" not in texto.lower()


@pytest.mark.django_db(transaction=True)
@override_settings(AVISOS_EMAIL_ENABLED=False)
def test_g08_historial_cronologico_para_titular_tesoreria_y_lector_global_sin_fugas(
    actor_factory: Any,
    auth_client: Any,
    monkeypatch: Any,
    fake_document_provider: Any,
) -> None:
    titular, actor_titular = actor_factory(("gastos.presentar", "gastos.consultar_propias"))
    titular.first_name = "Ana"
    titular.last_name = "Titular"
    titular.save(update_fields=["first_name", "last_name"])

    evaluador, actor_eval = actor_factory(("gastos.decidir", "gastos.consultar_todas"))
    tesoreria, actor_tes = actor_factory(
        ("gastos.registrar_pago", "gastos.consultar_todas", "documentos.incorporar")
    )
    lector, actor_lector = actor_factory(("gastos.consultar_todas",))

    solicitud = _crear_gasto(titular)
    rev1 = registrar_revision_datos_transferencia(
        actor=actor_titular, solicitud_id=solicitud.pk, datos=DATOS_REV_1
    )
    solicitud = decide_expense(
        actor=actor_eval,
        solicitud_id=solicitud.pk,
        action="aceptar",
        expected_version=solicitud.version,
        motivo="Aprobada para pago",
    )
    rev2 = registrar_revision_datos_transferencia(
        actor=actor_titular, solicitud_id=solicitud.pk, datos=DATOS_REV_2
    )
    pago = registrar_pago_externo(
        actor=actor_tes,
        solicitud_id=solicitud.pk,
        monto_bruto="3200.00",
        monto_retencion_atp="0.00",
        fecha_pago="2026-10-28",
        referencia_externa="TRF-295-SINT",
        referencia_documental="doc-sintetico-295",
        comprobante_bancario=pdf_comprobante(),
        document_provider=fake_document_provider(),
    )

    detalle_url = reverse("gastos:detalle", kwargs={"pk": solicitud.pk})
    orden_esperado = [
        "datos_transferencia_registrados",
        "decision_gasto",
        "datos_transferencia_actualizados",
        "pago_externo_registrado",
    ]

    for usuario, actor_vista, puede_ver_sensibles in (
        (titular, actor_titular, True),
        (tesoreria, actor_tes, True),
        (lector, actor_lector, False),
        (evaluador, actor_eval, False),
    ):
        monkeypatch.setattr(
            "gastos.views_comunes.resolve_actor",
            lambda _request, a=actor_vista: a,
        )
        resp = auth_client(usuario, actor_vista).get(detalle_url)
        assert resp.status_code == 200
        tipos = [ev.tipo_evento for ev in resp.context["cronologia"]]
        assert tipos == orden_esperado

        html = resp.content.decode()
        assert "Datos de transferencia registrados" in html
        assert "Datos de transferencia actualizados" in html
        assert "Revisión 1." in html
        assert "Revisión 2." in html

        if puede_ver_sensibles:
            assert resp.context["datos_transferencia_autorizado"] is True
            assert len(resp.context["datos_transferencia"]) == 2
        else:
            assert resp.context["datos_transferencia"] is None
            assert resp.context["datos_transferencia_autorizado"] is False
            assert resp.context["datos_transferencia_actual"] is None
            assert resp.context["datos_transferencia_historial"] == ()
            for sensible in VALORES_SENSIBLES:
                assert sensible not in html
            # El actor del evento de transferencia se resolvió con nombre visible, no actor #<id>
            eventos_transf = [
                ev
                for ev in resp.context["cronologia_presentacion"]
                if ev.tipo_evento.startswith("datos_transferencia_")
            ]
            assert [ev.actor_visible for ev in eventos_transf] == ["Ana Titular", "Ana Titular"]

    # Revisiones previas y pago externo permanecen intactos
    revisiones_db = list(
        RevisionDatosTransferencia.objects.filter(solicitud_id=solicitud.pk).order_by(
            "numero_revision"
        )
    )
    assert [r.pk for r in revisiones_db] == [rev1.pk, rev2.pk]
    assert datos_de_revision(revisiones_db[0]) == DATOS_REV_1
    assert datos_de_revision(revisiones_db[1]) == DATOS_REV_2
    pago_db = PagoExterno.objects.get(solicitud_id=solicitud.pk)
    assert pago_db.pk == pago.pk
    assert pago_db.referencia_externa == "TRF-295-SINT"
    assert pago_db.importe == Decimal("3200.00")
