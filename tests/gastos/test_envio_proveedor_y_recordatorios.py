"""Pruebas de envío manual de comprobantes al proveedor y recordatorios de deuda documental."""

from datetime import date
from decimal import Decimal
from io import StringIO
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.management import call_command
from django.urls import reverse

from documentos.models import Documento, RevisionDocumento
from documentos.services import incorporar
from gastos.envio_proveedor import enviar_comprobantes_al_proveedor
from gastos.models import (
    EnvioComprobanteProveedor,
    EstadoSolicitud,
    RecordatorioDeudaEnviado,
    RevisionDatosTransferencia,
    TipoFlujoGasto,
)
from gastos.payments import registrar_pago_externo
from gastos.recordatorios_deuda import _lock_key_recordatorio, ejecutar_recordatorios_deuda
from gastos.services import evaluar_requisitos_cierre
from identidad.models import CuentaLocal
from identidad.services import Actor
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_pagos import pdf_comprobante

User = get_user_model()


def _crear_gasto_pagado(
    *,
    solicitante: Any,
    pagador_actor: Actor,
    fake_document_provider: Any,
    fecha_pago: str = "2026-11-10",
    monto_bruto: str = "150000.00",
    monto_retencion_atp: str = "5250.00",
    con_constancia_atp: bool = True,
    tipo_flujo: str = TipoFlujoGasto.COMPRA_DIRECTA,
):
    gasto = crear_gasto_sintetico(
        concepto="Equipamiento de laboratorio sintético",
        monto_estimado=Decimal(monto_bruto),
        unidad_requirente="",
        solicitante=solicitante,
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=tipo_flujo,
    )
    RevisionDatosTransferencia.objects.create(
        solicitud=gasto,
        numero_revision=1,
        actor_id=solicitante.pk,
        titular_nombre="Proveedor Sintético S.R.L.",
        identificacion="30-70999111-2",
        cbu_alias="CBU.SECRETO.INTERNO.8888",
        correo_comprobante="pagos@proveedor-sintetico.test",
        centro_costo="Lab Química",
    )
    actor_pago_full = Actor(
        subject_id=pagador_actor.subject_id,
        capabilities=pagador_actor.capabilities
        | {
            "gastos.registrar_pago",
            "gastos.consultar_todas",
            "documentos.incorporar",
            "documentos.consultar_metadatos",
            "documentos.recuperar_contenido",
        },
    )
    pago = registrar_pago_externo(
        actor=actor_pago_full,
        solicitud_id=gasto.pk,
        monto_bruto=monto_bruto,
        monto_retencion_atp=monto_retencion_atp,
        fecha_pago=fecha_pago,
        referencia_externa="TRF-2026-9901",
        referencia_atp="ATP-CERT-42" if con_constancia_atp else "",
        referencia_documental="doc-respaldo-sintetico",
        comprobante_bancario=pdf_comprobante("comprobante_banco.pdf"),
        constancia_atp=pdf_comprobante("constancia_atp.pdf") if con_constancia_atp else None,
        document_provider=fake_document_provider(),
    )
    return gasto, pago, actor_pago_full


@pytest.mark.django_db(transaction=True)
def test_envio_comprobantes_proveedor_exito_adjuntos_autorizacion_y_no_bloquea_cierre(
    create_actor: Any,
    auth_client: Any,
    fake_document_provider: Any,
    settings: Any,
) -> None:
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    sol_user, sol_actor = create_actor(
        "sol_envio_prov", ["gastos.presentar", "gastos.consultar_propias"]
    )
    pag_user, pag_actor = create_actor(
        "pagador_envio_prov", ["gastos.decidir", "gastos.consultar_todas"]
    )
    for gname in ("demo_gastos_pago", "demo_documentos_descarga", "demo_documentos_metadatos"):
        g, _ = Group.objects.get_or_create(name=gname)
        pag_user.groups.add(g)

    gasto, pago, _ = _crear_gasto_pagado(
        solicitante=sol_user,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
    )

    # 1. El solicitante no puede disparar el envío al proveedor
    sol_client = auth_client(sol_user, sol_actor)
    url = reverse("gastos:pago_enviar_proveedor", kwargs={"pk": gasto.pk})
    resp_403 = sol_client.post(
        url,
        {
            "correo_destino": "otro@ejemplo.test",
            "incluir_comprobante_bancario": "on",
        },
    )
    assert resp_403.status_code == 403
    assert EnvioComprobanteProveedor.objects.count() == 0

    # 2. Antes de cualquier envío al proveedor, el cierre SPEC-033 NO exige envío
    sol_aporte_actor = Actor(
        subject_id=sol_user.pk,
        capabilities=frozenset(
            {
                "gastos.presentar",
                "gastos.consultar_propias",
                "documentos.incorporar",
            }
        ),
    )
    factura = incorporar(
        actor=sol_aporte_actor,
        referencia=f"gastos:{gasto.pk}",
        archivo=pdf_comprobante("factura_definitiva.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    for doc in (factura, pago.comprobante_bancario, pago.constancia_atp):
        RevisionDocumento.objects.create(
            documento=doc,
            resultado=RevisionDocumento.Resultado.ACEPTADO,
            actor_id=pag_user.pk,
            motivo="Conforme",
        )
    eval_sin_envio = evaluar_requisitos_cierre(gasto)
    assert eval_sin_envio.puede_cerrar is True

    # 3. El pagador autorizado ve el formulario prellenado y envía ambos adjuntos
    pag_client = auth_client(pag_user, pag_actor)
    resp_detail = pag_client.get(reverse("gastos:detalle", kwargs={"pk": gasto.pk}))
    assert resp_detail.status_code == 200
    assert "pagos@proveedor-sintetico.test" in resp_detail.content.decode("utf-8")

    resp_ok = pag_client.post(
        url,
        {
            "correo_destino": "tesoreria@proveedor-editado.test",
            "incluir_comprobante_bancario": "on",
            "incluir_constancia_atp": "on",
        },
    )
    assert resp_ok.status_code == 302
    assert len(mail.outbox) == 1
    enviado = mail.outbox[0]
    assert enviado.to == ["tesoreria@proveedor-editado.test"]
    assert "[Cooperadora UTN FRRe]" in enviado.subject
    assert "TRF-2026-9901" in enviado.body
    assert "CBU.SECRETO.INTERNO.8888" not in enviado.body
    assert len(enviado.alternatives) == 1
    assert "Asociación Cooperadora" in enviado.alternatives[0][0]
    assert len(enviado.attachments) == 2
    nombres_adj = {att[0] for att in enviado.attachments}
    assert "comprobante_banco.pdf" in nombres_adj
    assert "constancia_atp.pdf" in nombres_adj

    registro = EnvioComprobanteProveedor.objects.get()
    assert registro.estado == EnvioComprobanteProveedor.Estado.ENVIADO
    assert registro.correo_destino == "tesoreria@proveedor-editado.test"
    assert registro.incluyo_comprobante_bancario is True
    assert registro.incluyo_constancia_atp is True


@pytest.mark.django_db(transaction=True)
def test_envio_comprobantes_proveedor_registra_fallo_smtp_sin_romper_cierre(
    create_actor: Any,
    fake_document_provider: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sol_user, _ = create_actor("sol_smtp_fail", ["gastos.presentar"])
    pag_user, pag_actor = create_actor("pag_smtp_fail", ["gastos.decidir"])
    gasto, _, actor_full = _crear_gasto_pagado(
        solicitante=sol_user,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        con_constancia_atp=False,
        monto_retencion_atp="0.00",
    )

    def _fallar_send(*args: Any, **kwargs: Any) -> None:
        raise OSError("SMTP unreachable")

    monkeypatch.setattr("django.core.mail.EmailMultiAlternatives.send", _fallar_send)

    registro = enviar_comprobantes_al_proveedor(
        actor=actor_full,
        solicitud_id=gasto.pk,
        correo_destino="proveedor@fallo.test",
        incluir_comprobante_bancario=True,
        incluir_constancia_atp=False,
    )
    assert registro.estado == EnvioComprobanteProveedor.Estado.FALLIDO
    assert "SMTP" in registro.detalle_error


@pytest.mark.django_db(transaction=True)
def test_comando_enviar_recordatorios_deuda_dry_run_idempotencia_y_hitos(
    create_actor: Any,
    fake_document_provider: Any,
    settings: Any,
) -> None:
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.GASTOS_RENDICION_DIAS_GRACIA = 15
    settings.GASTOS_RENDICION_RECORDATORIO_DIAS = 3

    sol_con_mail, _ = create_actor("sol_rec_mail", ["gastos.presentar"])
    sol_con_mail.email = "docente.rendicion@frre.utn.test"
    sol_con_mail.save(update_fields=["email"])

    sol_sin_mail, _ = create_actor("sol_rec_sin_mail", ["gastos.presentar"])
    sol_sin_mail.email = ""
    sol_sin_mail.save(update_fields=["email"])

    _, pag_actor = create_actor("pag_rec", ["gastos.decidir"])

    # Compra directa pagada 2026-11-01 -> vence 2026-11-16 (15 días de gracia)
    gasto_deuda, _, _ = _crear_gasto_pagado(
        solicitante=sol_con_mail,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        fecha_pago="2026-11-01",
        monto_bruto="25000.00",
        monto_retencion_atp="0.00",
        con_constancia_atp=False,
    )
    # Compra directa sin email de titular -> debe contabilizarse en sin_correo
    _crear_gasto_pagado(
        solicitante=sol_sin_mail,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        fecha_pago="2026-11-01",
        monto_bruto="20000.00",
        monto_retencion_atp="0.00",
        con_constancia_atp=False,
    )
    # Reintegro pagado -> NO genera deuda ni recordatorio
    _crear_gasto_pagado(
        solicitante=sol_con_mail,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        fecha_pago="2026-11-01",
        monto_bruto="12000.00",
        monto_retencion_atp="0.00",
        con_constancia_atp=False,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )

    # 1. Muy temprano (2026-11-10 -> faltan 6 días > 3): 0 candidatos
    out_early = StringIO()
    call_command("enviar_recordatorios_deuda", fecha="2026-11-10", stdout=out_early)
    assert "candidatos=0" in out_early.getvalue()
    assert len(mail.outbox) == 0

    # 2. Dry-run dentro de ventana (2026-11-14 -> faltan 2 días <= 3): no envía ni escribe BD
    out_dry = StringIO()
    call_command("enviar_recordatorios_deuda", "--dry-run", fecha="2026-11-14", stdout=out_dry)
    assert "[SIMULACIÓN]" in out_dry.getvalue()
    assert "enviados=1" in out_dry.getvalue()
    assert "sin_correo=1" in out_dry.getvalue()
    assert len(mail.outbox) == 0
    assert RecordatorioDeudaEnviado.objects.count() == 0

    # 3. Corrida real en ventana (hito 3d): envía 1 correo HTML+TXT y persiste registro
    out_real = StringIO()
    call_command("enviar_recordatorios_deuda", fecha="2026-11-14", stdout=out_real)
    assert "enviados=1" in out_real.getvalue()
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["docente.rendicion@frre.utn.test"]
    assert "[Cooperadora UTN FRRe]" in mail.outbox[0].subject
    assert f"/gastos/{gasto_deuda.pk}/" in mail.outbox[0].body
    assert RecordatorioDeudaEnviado.objects.filter(
        solicitud=gasto_deuda, dias_antes=3
    ).exists()

    # 4. Segunda corrida en el mismo período (2026-11-15 -> falta 1 día): idempotente (0 nuevos)
    out_idem = StringIO()
    call_command("enviar_recordatorios_deuda", fecha="2026-11-15", stdout=out_idem)
    assert "enviados=0" in out_idem.getvalue()
    assert "ya_enviados=1" in out_idem.getvalue()
    assert len(mail.outbox) == 1

    # 5. Día vencido (2026-11-17 -> en mora): envía hito 0 una única vez
    out_mora = StringIO()
    call_command("enviar_recordatorios_deuda", fecha="2026-11-17", stdout=out_mora)
    assert "enviados=1" in out_mora.getvalue()
    assert len(mail.outbox) == 2
    assert "vencida" in mail.outbox[1].subject.lower()
    assert RecordatorioDeudaEnviado.objects.filter(
        solicitud=gasto_deuda, dias_antes=0
    ).exists()

    # 6. Repetir en mora (2026-11-20): idempotente
    out_mora2 = StringIO()
    call_command("enviar_recordatorios_deuda", fecha="2026-11-20", stdout=out_mora2)
    assert "enviados=0" in out_mora2.getvalue()
    assert "ya_enviados=1" in out_mora2.getvalue()
    assert len(mail.outbox) == 2
    assert date(2026, 11, 20) > date(2026, 11, 16)


@pytest.mark.django_db(transaction=True)
def test_envio_comprobantes_proveedor_registra_fallo_si_backend_devuelve_cero(
    create_actor: Any,
    fake_document_provider: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un send() que devuelve 0 no puede contarse como envío exitoso."""
    sol_user, _ = create_actor("sol_send_zero", ["gastos.presentar"])
    _, pag_actor = create_actor("pag_send_zero", ["gastos.decidir"])
    gasto, _, actor_full = _crear_gasto_pagado(
        solicitante=sol_user,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        con_constancia_atp=False,
        monto_retencion_atp="0.00",
    )

    monkeypatch.setattr("django.core.mail.EmailMultiAlternatives.send", lambda *a, **kw: 0)

    registro = enviar_comprobantes_al_proveedor(
        actor=actor_full,
        solicitud_id=gasto.pk,
        correo_destino="proveedor@rechaza.test",
        incluir_comprobante_bancario=True,
        incluir_constancia_atp=False,
    )
    assert registro.estado == EnvioComprobanteProveedor.Estado.FALLIDO
    assert "no aceptó" in registro.detalle_error


@pytest.mark.django_db(transaction=True)
def test_recordatorios_deuda_send_cero_permite_reintento_y_lock_serializa_envio(
    create_actor: Any,
    fake_document_provider: Any,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
) -> None:
    """Si send() devuelve 0 no persiste envío (permite reintentar); con lock tomado no duplica."""
    from django.db import connections

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.DEMO_IDENTITY_ENABLED = True
    settings.GASTOS_RENDICION_DIAS_GRACIA = 15
    settings.GASTOS_RENDICION_RECORDATORIO_DIAS = 3

    sol_user, _ = create_actor("sol_rec_zero_lock", ["gastos.presentar"])
    sol_user.email = "reintento@frre.utn.test"
    sol_user.save(update_fields=["email"])
    _, pag_actor = create_actor("pag_rec_zero_lock", ["gastos.decidir"])

    gasto, _, _ = _crear_gasto_pagado(
        solicitante=sol_user,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        fecha_pago="2026-11-01",
        monto_bruto="19000.00",
        monto_retencion_atp="0.00",
        con_constancia_atp=False,
    )

    # 1. send() devuelve 0 -> falla y NO bloquea reintentos
    with monkeypatch.context() as mp:
        mp.setattr("django.core.mail.EmailMultiAlternatives.send", lambda *a, **kw: 0)
        res_cero = ejecutar_recordatorios_deuda(fecha_referencia=date(2026, 11, 14))
    assert res_cero.enviados == 0
    assert res_cero.fallidos == 1
    assert RecordatorioDeudaEnviado.objects.count() == 0

    # 2. Si otra sesión PostgreSQL retiene el advisory lock del hito, no llama al backend SMTP
    conn_params = connections["default"].get_connection_params()
    import psycopg

    lock_key = _lock_key_recordatorio(gasto.pk, 3)
    with psycopg.connect(**conn_params, autocommit=True) as otra_conn:
        with otra_conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (lock_key,))
            assert cur.fetchone()[0] is True
        try:
            res_bloqueado = ejecutar_recordatorios_deuda(fecha_referencia=date(2026, 11, 14))
            assert res_bloqueado.enviados == 0
            assert res_bloqueado.omitidos_ya_enviados == 1
            assert len(mail.outbox) == 0
            assert RecordatorioDeudaEnviado.objects.count() == 0
        finally:
            with otra_conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))

    # 3. Liberado el lock y con backend operativo, el reintento envía exactamente una vez
    res_ok = ejecutar_recordatorios_deuda(fecha_referencia=date(2026, 11, 14))
    assert res_ok.enviados == 1
    assert res_ok.fallidos == 0
    assert len(mail.outbox) == 1
    assert RecordatorioDeudaEnviado.objects.filter(solicitud=gasto, dias_antes=3).count() == 1


@pytest.mark.django_db(transaction=True)
def test_recordatorios_deuda_respeta_elegibilidad_cuenta_local_sin_fallback_legado(
    create_actor: Any,
    fake_document_provider: Any,
    settings: Any,
) -> None:
    """Cuentas locales rechazadas o sin verificar no reciben recordatorios ni usan User.email."""
    from django.utils import timezone

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = True
    settings.GASTOS_RENDICION_DIAS_GRACIA = 15
    settings.GASTOS_RENDICION_RECORDATORIO_DIAS = 3

    _, pag_actor = create_actor("pag_rec_local", ["gastos.decidir"])

    # 1. Cuenta local RECHAZADA con User.email poblado -> NO debe recibir correo
    u_rech, _ = create_actor("sol_local_rechazada", ["gastos.presentar"])
    u_rech.email = "legado.rechazada@frre.utn.test"
    u_rech.save(update_fields=["email"])
    CuentaLocal.objects.create(
        user=u_rech,
        nombre_completo="Cuenta Rechazada",
        email="local.rechazada@frre.utn.test",
        estado=CuentaLocal.Estado.RECHAZADA,
        email_verificado_en=timezone.now(),
    )
    _crear_gasto_pagado(
        solicitante=u_rech,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        fecha_pago="2026-11-01",
        monto_bruto="10000.00",
        monto_retencion_atp="0.00",
        con_constancia_atp=False,
    )

    # 2. Cuenta local APROBADA pero SIN correo verificado y User.email poblado -> NO debe recibir
    u_sinver, _ = create_actor("sol_local_sinver", ["gastos.presentar"])
    u_sinver.email = "legado.sinver@frre.utn.test"
    u_sinver.save(update_fields=["email"])
    CuentaLocal.objects.create(
        user=u_sinver,
        nombre_completo="Cuenta Sin Verificar",
        email="local.sinver@frre.utn.test",
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=None,
    )
    _crear_gasto_pagado(
        solicitante=u_sinver,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        fecha_pago="2026-11-01",
        monto_bruto="11000.00",
        monto_retencion_atp="0.00",
        con_constancia_atp=False,
    )

    # 3. Cuenta local APROBADA y VERIFICADA -> recibe SOLO en el correo de CuentaLocal
    u_ok, _ = create_actor("sol_local_ok", ["gastos.presentar"])
    u_ok.email = "legado.viejo@frre.utn.test"
    u_ok.save(update_fields=["email"])
    CuentaLocal.objects.create(
        user=u_ok,
        nombre_completo="Cuenta Habilitada",
        email="habilitada.local@frre.utn.test",
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=timezone.now(),
    )
    _crear_gasto_pagado(
        solicitante=u_ok,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        fecha_pago="2026-11-01",
        monto_bruto="12000.00",
        monto_retencion_atp="0.00",
        con_constancia_atp=False,
    )

    resumen = ejecutar_recordatorios_deuda(fecha_referencia=date(2026, 11, 14))
    assert resumen.candidatos == 3
    assert resumen.enviados == 1
    assert resumen.sin_correo == 2
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["habilitada.local@frre.utn.test"]


@pytest.mark.django_db(transaction=True)
def test_recordatorios_deuda_relee_cuenta_dentro_del_bloqueo_si_cambia_durante_lote(
    create_actor: Any,
    fake_document_provider: Any,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
) -> None:
    """Si una cuenta local pasa a RECHAZADA durante el lote, no recibe ni registra recordatorio."""
    from django.core.mail import EmailMultiAlternatives
    from django.utils import timezone

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = False
    settings.GASTOS_RENDICION_DIAS_GRACIA = 15
    settings.GASTOS_RENDICION_RECORDATORIO_DIAS = 3

    _, pag_actor = create_actor("pag_lote_cambio", ["gastos.decidir"])
    ahora = timezone.now()

    u1, _ = create_actor("sol_lote_1", ["gastos.presentar"])
    CuentaLocal.objects.create(
        user=u1,
        nombre_completo="Primera Cuenta",
        email="primera@frre.utn.test",
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=ahora,
    )
    g1, _, _ = _crear_gasto_pagado(
        solicitante=u1,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        fecha_pago="2026-11-01",
        monto_bruto="10000.00",
        monto_retencion_atp="0.00",
        con_constancia_atp=False,
    )

    u2, _ = create_actor("sol_lote_2", ["gastos.presentar"])
    cuenta2 = CuentaLocal.objects.create(
        user=u2,
        nombre_completo="Segunda Cuenta",
        email="segunda@frre.utn.test",
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=ahora,
    )
    g2, _, _ = _crear_gasto_pagado(
        solicitante=u2,
        pagador_actor=pag_actor,
        fake_document_provider=fake_document_provider,
        fecha_pago="2026-11-02",
        monto_bruto="11000.00",
        monto_retencion_atp="0.00",
        con_constancia_atp=False,
    )

    send_original = EmailMultiAlternatives.send

    def _send_y_rechazar_segunda(self: Any, *args: Any, **kwargs: Any) -> int:
        res = send_original(self, *args, **kwargs)
        CuentaLocal.objects.filter(pk=cuenta2.pk).update(estado=CuentaLocal.Estado.RECHAZADA)
        return res

    monkeypatch.setattr(EmailMultiAlternatives, "send", _send_y_rechazar_segunda)

    resumen = ejecutar_recordatorios_deuda(fecha_referencia=date(2026, 11, 14))
    assert resumen.candidatos == 2
    assert resumen.enviados == 1
    assert resumen.sin_correo == 1
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["primera@frre.utn.test"]
    assert RecordatorioDeudaEnviado.objects.filter(solicitud=g1, dias_antes=3).exists()
    assert not RecordatorioDeudaEnviado.objects.filter(solicitud=g2).exists()
