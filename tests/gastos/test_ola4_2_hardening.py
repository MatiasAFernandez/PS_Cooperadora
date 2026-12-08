"""Pruebas de hardening web y seguridad de Etapa 4.2 (SEC-06 y SEC-08)."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from gastos.envio_proveedor import (
    COOLDOWN_ENVIO_SEGUNDOS,
    EnvioProveedorError,
    enviar_comprobantes_al_proveedor,
)
from gastos.models import (
    EnvioComprobanteProveedor,
    EstadoSolicitud,
    RevisionDatosTransferencia,
)
from gastos.payments import registrar_pago_externo
from identidad.services import Actor
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_pagos import pdf_comprobante

REPO_ROOT = Path(__file__).resolve().parents[2]


def _assert_never_cache(response) -> None:
    cc = (response.get("Cache-Control") or "").lower()
    assert "no-store" in cc, f"Falta no-store en Cache-Control: {cc!r}"
    assert "private" in cc, f"Falta private en Cache-Control: {cc!r}"


def _crear_gasto_pagado_para_hardening(solicitante, pagador_actor, fake_document_provider):
    gasto = crear_gasto_sintetico(
        concepto="Compra sintética hardening 4.2",
        monto_estimado=Decimal("120000.00"),
        unidad_requirente="",
        solicitante=solicitante,
        estado=EstadoSolicitud.ACEPTADA,
    )
    RevisionDatosTransferencia.objects.create(
        solicitud=gasto,
        numero_revision=1,
        actor_id=solicitante.pk,
        titular_nombre="Proveedor Sintético S.A.",
        identificacion="30-70000111-9",
        cbu_alias="CBU.SINTETICO.HARDENING",
        correo_comprobante="cobranzas@proveedor-sintetico.test",
        centro_costo="Sistemas",
    )
    actor_full = Actor(
        subject_id=pagador_actor.subject_id,
        capabilities=pagador_actor.capabilities
        | {
            "gastos.registrar_pago",
            "gastos.consultar_todas",
            "documentos.incorporar",
            "documentos.consultar_metadatos",
            "documentos.ver_metadatos",
            "documentos.recuperar_contenido",
        },
    )
    pago = registrar_pago_externo(
        actor=actor_full,
        solicitud_id=gasto.pk,
        monto_bruto="120000.00",
        monto_retencion_atp="3600.00",
        fecha_pago="2026-11-15",
        referencia_externa="TRF-42-001",
        referencia_atp="",
        referencia_documental="doc-respaldo-sintetico",
        comprobante_bancario=pdf_comprobante("banco_42.pdf"),
        constancia_atp=None,
        incorporar_atp_despues=True,
        document_provider=fake_document_provider(),
    )
    return gasto, pago, actor_full


@pytest.mark.django_db(transaction=True)
def test_vistas_bancarias_y_financieras_emiten_never_cache(
    settings,
    almacenamiento_temporal,
    capacidad_registrar_pago,
    create_actor,
    auth_client,
    fake_document_provider,
    monkeypatch,
) -> None:
    """SEC-06: vistas bancarias/financieras emiten Cache-Control no-store y private."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[])
    solicitante, _ = create_actor("sol_nc_42", ["gastos.presentar"])
    operadora, actor_op = create_actor("op_nc_42", ["gastos.decidir"])
    gasto_aceptado = crear_gasto_sintetico(
        concepto="Gasto aceptado sin pago",
        monto_estimado=Decimal("80000.00"),
        unidad_requirente="",
        solicitante=solicitante,
        estado=EstadoSolicitud.ACEPTADA,
    )
    gasto_pagado, _, actor_full = _crear_gasto_pagado_para_hardening(
        solicitante, actor_op, fake_document_provider
    )
    actor_op_total = Actor(
        subject_id=actor_full.subject_id,
        capabilities=actor_full.capabilities | {"gastos.administrar_catalogos"},
    )

    client_sol = auth_client(solicitante)
    resp_transfer = client_sol.get(
        reverse("gastos:datos-transferencia", kwargs={"pk": gasto_aceptado.pk})
    )
    assert resp_transfer.status_code in {200, 302}
    _assert_never_cache(resp_transfer)

    monkeypatch.setattr("gastos.views_comunes.resolve_actor", lambda req: actor_op_total)
    client_op = auth_client(operadora)
    for url in (
        reverse("gastos:detalle", kwargs={"pk": gasto_pagado.pk}),
        reverse("gastos:pagar", kwargs={"pk": gasto_aceptado.pk}),
        reverse("gastos:pago_rectificar", kwargs={"pk": gasto_pagado.pk}),
        reverse("gastos:pago_atp", kwargs={"pk": gasto_pagado.pk}),
        reverse("gastos:gestion_catalogos"),
    ):
        resp = client_op.get(url)
        assert resp.status_code in {200, 302}, f"Status inesperado en {url}: {resp.status_code}"
        _assert_never_cache(resp)


@pytest.mark.django_db
def test_decidir_rechaza_get_con_405(create_actor, auth_client) -> None:
    """SEC-08(f): SolicitudGastoDecidirView solo acepta POST."""
    solicitante, _ = create_actor(
        "sol_dec_405",
        {"gastos.consultar_todas", "gastos.decidir"},
    )
    gasto = crear_gasto_sintetico(
        concepto="Gasto para 405",
        monto_estimado=Decimal("10000.00"),
        unidad_requirente="",
        solicitante=solicitante,
    )
    client = auth_client(solicitante)
    resp = client.get(reverse("gastos:decidir", kwargs={"pk": gasto.pk}))
    assert resp.status_code == 405


@pytest.mark.django_db
def test_decidir_400_texto_plano_sin_html_reflection(
    create_actor,
    auth_client,
    monkeypatch,
) -> None:
    """SEC-08(b): cuando decidir devuelve HttpResponse 400 crudo usa text/plain; charset=utf-8."""
    import gastos.views_tramite as vistas_tramite
    from gastos.services import InvalidDecisionInputError

    solicitante, _ = create_actor(
        "sol_dec_400",
        {"gastos.consultar_todas", "gastos.decidir"},
    )
    gasto = crear_gasto_sintetico(
        concepto="Gasto 400 texto plano",
        monto_estimado=Decimal("10000.00"),
        unidad_requirente="",
        solicitante=solicitante,
    )
    client = auth_client(solicitante)

    def _fallar_entrada(**kwargs):
        raise InvalidDecisionInputError("<script>alert(1)</script>")

    monkeypatch.setattr(vistas_tramite, "decide_expense", _fallar_entrada)
    monkeypatch.setattr(
        vistas_tramite,
        "visible_expenses",
        lambda actor: vistas_tramite.SolicitudGasto.objects.none(),
    )

    resp = client.post(
        reverse("gastos:decidir", kwargs={"pk": gasto.pk}),
        {"action": "aprobar", "version": "1"},
    )
    assert resp.status_code == 400
    assert resp["Content-Type"] == "text/plain; charset=utf-8"


def test_pago_externo_js_no_usa_innerhtml() -> None:
    """SEC-08(a): pago_externo.js construye DOM de forma segura sin innerHTML."""
    contenido = (REPO_ROOT / "static" / "gastos" / "js" / "pago_externo.js").read_text(
        encoding="utf-8"
    )
    assert "innerHTML" not in contenido


@pytest.mark.django_db(transaction=True)
def test_envio_proveedor_cooldown_60_segundos(
    almacenamiento_temporal,
    create_actor,
    fake_document_provider,
) -> None:
    """SEC-08(e): evita doble envío al mismo (pago, correo) durante 60 segundos."""
    solicitante, _ = create_actor("sol_cd_42", {"gastos.presentar"})
    _, pagador_actor = create_actor("pag_cd_42", {"gastos.registrar_pago"})

    gasto, _, actor_full = _crear_gasto_pagado_para_hardening(
        solicitante, pagador_actor, fake_document_provider
    )
    mail.outbox.clear()

    primero = enviar_comprobantes_al_proveedor(
        actor=actor_full,
        solicitud_id=gasto.pk,
        correo_destino="proveedor@ejemplo.test",
        incluir_comprobante_bancario=True,
    )
    assert primero.estado == EnvioComprobanteProveedor.Estado.ENVIADO
    assert len(mail.outbox) == 1

    # Segundo envío inmediato (incluso variando mayúsculas/minúsculas) bloqueado por cooldown.
    with pytest.raises(EnvioProveedorError, match="menos de un minuto"):
        enviar_comprobantes_al_proveedor(
            actor=actor_full,
            solicitud_id=gasto.pk,
            correo_destino="PROVEEDOR@EJEMPLO.TEST",
            incluir_comprobante_bancario=True,
        )
    assert len(mail.outbox) == 1

    # Otro correo distinto sobre el mismo pago NO está bloqueado.
    otro_correo = enviar_comprobantes_al_proveedor(
        actor=actor_full,
        solicitud_id=gasto.pk,
        correo_destino="administracion@ejemplo.test",
        incluir_comprobante_bancario=True,
    )
    assert otro_correo.estado == EnvioComprobanteProveedor.Estado.ENVIADO
    assert len(mail.outbox) == 2

    # Si transcurren más de 60 segundos, se permite volver a enviar al primer correo.
    EnvioComprobanteProveedor.objects.filter(pk=primero.pk).update(
        enviado_en=timezone.now() - timedelta(seconds=COOLDOWN_ENVIO_SEGUNDOS + 5)
    )
    despues_cooldown = enviar_comprobantes_al_proveedor(
        actor=actor_full,
        solicitud_id=gasto.pk,
        correo_destino="proveedor@ejemplo.test",
        incluir_comprobante_bancario=True,
    )
    assert despues_cooldown.estado == EnvioComprobanteProveedor.Estado.ENVIADO
    assert len(mail.outbox) == 3

    # Un intento FALLIDO reciente no bloquea el reintento inmediato.
    EnvioComprobanteProveedor.objects.create(
        pago=gasto.pago_externo,
        correo_destino="reintento@ejemplo.test",
        estado=EnvioComprobanteProveedor.Estado.FALLIDO,
        enviado_por_id=actor_full.subject_id,
        incluyo_comprobante_bancario=True,
        detalle_error="Error SMTP transitorio",
    )
    reintento_ok = enviar_comprobantes_al_proveedor(
        actor=actor_full,
        solicitud_id=gasto.pk,
        correo_destino="reintento@ejemplo.test",
        incluir_comprobante_bancario=True,
    )
    assert reintento_ok.estado == EnvioComprobanteProveedor.Estado.ENVIADO
    assert len(mail.outbox) == 4

