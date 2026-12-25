"""Suite integral Issue #300: panel emergente G11 y recordatorio manual G12."""

from __future__ import annotations

import os
import re
import smtplib
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from avisos.correo import enviar_correos_solicitud
from avisos.models import Aviso, IntencionCorreo, TipoAviso
from comunes.models import Circuito, TramiteBase
from documentos.models import Documento, RevisionDocumento
from facturacion import urls as facturacion_urls
from facturacion.models import (
    CondicionIVA,
    EstadoSolicitudFacturacion,
    ModalidadCobro,
    ProductoServicio,
    SolicitudFacturacion,
)
from gastos.models import (
    CierreGasto,
    EstadoCorreoRecordatorioManual,
    EstadoSolicitud,
    MotivoRecordatorioManualGasto,
    PagoExterno,
    RecordatorioManualGasto,
    RevisionDatosTransferencia,
    SolicitudGasto,
)
from gastos.recordatorio_manual import (
    RecordatorioManualCooldownError,
    RecordatorioManualNoElegibleError,
    enviar_recordatorio_manual_gasto,
)
from gastos.services import ExpensePermissionDeniedError, decide_expense
from identidad.services import actor_para_usuario
from tests.avisos.test_http import AJAX, _crear_solicitud, _crear_usuario
from tests.soporte_identidad import activar_identidad_local

pytestmark = pytest.mark.django_db(transaction=True)


def _cliente(usuario: Any) -> Client:
    c = Client()
    c.force_login(usuario)
    return c


def _crear_documento_respaldo(
    gasto: SolicitudGasto,
    autor: Any,
    *,
    tipo: str = Documento.Tipo.PRESUPUESTO_PROFORMA,
    nombre: str = "respaldo_300.pdf",
) -> Documento:
    return Documento.objects.create(
        tramite_base=gasto.tramite_base,
        solicitud_gasto=gasto,
        tipo=tipo,
        procedencia=Documento.Procedencia.SOLICITANTE,
        autor=autor,
        nombre_original=nombre,
        formato="application/pdf",
        tamano=1024,
        sha256="a" * 64,
        archivo=f"documentos/{gasto.pk}_{nombre}",
    )


def _crear_transferencia(gasto: SolicitudGasto, actor: Any) -> RevisionDatosTransferencia:
    return RevisionDatosTransferencia.objects.create(
        solicitud=gasto,
        numero_revision=1,
        titular_nombre="Proveedor Sintético 300 SRL",
        identificacion="30-71244009-5",
        cbu_alias="alias.sintetico.300",
        correo_comprobante="banco.secreto.300@sintetico.test",
        centro_costo="Centro 300",
        actor=actor,
    )


def _crear_pago_externo(gasto: SolicitudGasto, autor: Any) -> PagoExterno:
    comp = _crear_documento_respaldo(
        gasto,
        autor,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        nombre="banco_300.pdf",
    )
    return PagoExterno.objects.create(
        solicitud=gasto,
        importe=Decimal("98765.43"),
        monto_bruto=Decimal("98765.43"),
        monto_retencion_atp=Decimal("0.00"),
        moneda="ARS",
        fecha_pago=date(2026, 11, 10),
        referencia_documental=f"doc:{comp.pk}",
        comprobante_bancario=comp,
        huella_idempotencia=f"huella-300-{gasto.pk}",
    )


def _lanzar_chromium(p: Any, pw_error: type[Exception]) -> Any:
    ejecutable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", "").strip()
    if ejecutable:
        return p.chromium.launch(executable_path=ejecutable, headless=True)
    try:
        return p.chromium.launch(headless=True)
    except pw_error:
        for canal in ("chrome", "msedge"):
            try:
                return p.chromium.launch(channel=canal, headless=True)
            except pw_error:
                continue
        raise


# ---------------------------------------------------------------------------
# PARTE 1 — G11: Endpoint /avisos/recientes/ y CSS limpio
# ---------------------------------------------------------------------------


def test_g11_panel_css_sin_root_ni_important_ni_legacy():
    ruta = Path(settings.BASE_DIR) / "static" / "avisos" / "panel.css"
    contenido = re.sub(r"/\*.*?\*/", "", ruta.read_text(encoding="utf-8"), flags=re.S)
    assert ":root" not in contenido
    assert "!important" not in contenido
    assert "--ref-" not in contenido


def test_g11_recientes_autorizacion_orden_tope_aislamiento_y_lectura(settings):
    activar_identidad_local(settings)
    url_recientes = reverse("avisos:recientes")

    # 401 sin sesión
    resp_anon = Client().get(url_recientes)
    assert resp_anon.status_code == 401
    assert resp_anon.json()["ok"] is False

    # 403 sin capacidad de avisos
    admin = _crear_usuario("admin_300_g11", grupos=["local_administracion"])
    resp_403 = _cliente(admin).get(url_recientes)
    assert resp_403.status_code == 403
    assert resp_403.json()["ok"] is False

    # 200 con orden -creada_en, -pk, tope 8 y aislamiento estricto
    op = _crear_usuario("op_300_g11", grupos=["gastos_operacion"])
    otro = _crear_usuario("otro_300_g11", grupos=["gastos_operacion"])
    sol = _crear_usuario("sol_300_g11", grupos=["gastos_solicitante"])
    base_time = timezone.now() - timedelta(hours=2)

    creados = []
    for idx in range(1, 11):
        gasto = _crear_solicitud(sol, 3000 + idx)
        aviso = Aviso.objects.create(
            destinatario=op,
            tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
            solicitud_id=gasto.pk,
        )
        Aviso.objects.filter(pk=aviso.pk).update(creada_en=base_time + timedelta(minutes=idx))
        creados.append(aviso)

    gasto_ajeno = _crear_solicitud(sol, 3099)
    Aviso.objects.create(
        destinatario=otro,
        tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
        solicitud_id=gasto_ajeno.pk,
    )

    c_op = _cliente(op)
    resp = c_op.get(url_recientes)
    assert resp.status_code == 200
    assert "no-store" in resp.headers.get("Cache-Control", "")
    data = resp.json()
    assert data["ok"] is True
    assert data["no_leidos"] == 10
    assert data["total"] == 10
    assert data["lista_url"] == reverse("avisos:lista")
    assert data["lista_no_leidos_url"] == f"{reverse('avisos:lista')}?estado=no_leidos"
    assert data["leer_todos_url"] == reverse("avisos:leer_todos")
    assert len(data["items"]) == 8

    # Más recientes primero (3010..3003), sin fuga del aviso ajeno (3099)
    ids_esperados = [a.pk for a in reversed(creados[2:])]
    assert [it["id"] for it in data["items"]] == ids_esperados
    for item in data["items"]:
        assert "3099" not in item["titulo"]
        assert set(item.keys()) == {
            "id",
            "titulo",
            "detalle",
            "fecha_iso",
            "fecha_texto",
            "leido",
            "url",
            "leer_url",
            "cta_texto",
        }
        assert item["leido"] is False
        assert item["cta_texto"] == "Ver solicitud"

    # Marcar leído individual actualiza contador
    primero = data["items"][0]
    resp_leer = c_op.post(primero["leer_url"], **AJAX)
    assert resp_leer.status_code == 200
    assert resp_leer.json()["no_leidos"] == 9

    resp_tras_uno = c_op.get(url_recientes).json()
    assert resp_tras_uno["no_leidos"] == 9
    assert resp_tras_uno["items"][0]["leido"] is True

    # Marcar todos como leídos lleva contador a 0
    resp_todos = c_op.post(data["leer_todos_url"], **AJAX)
    assert resp_todos.status_code == 200
    assert resp_todos.json()["no_leidos"] == 0
    resp_final = c_op.get(url_recientes).json()
    assert resp_final["no_leidos"] == 0
    assert all(it["leido"] is True for it in resp_final["items"])


def test_g11_recientes_incluye_recordatorio_manual_gasto(settings):
    activar_identidad_local(settings)
    settings.AVISOS_EMAIL_ENABLED = False
    sol = _crear_usuario("sol_300_rec_g11", grupos=["gastos_solicitante"])
    op = _crear_usuario("op_300_rec_g11", grupos=["gastos_operacion"])
    gasto = _crear_solicitud(sol, 3101)

    rec = enviar_recordatorio_manual_gasto(
        actor_para_usuario(op),
        gasto.pk,
        motivo_pendiente=MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA,
        nota_opcional="Cargá el CBU antes del viernes.",
    )

    resp = _cliente(sol).get(reverse("avisos:recientes"))
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["no_leidos"] == 1
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    assert "datos de transferencia" in item["titulo"].lower()
    assert f"#{gasto.pk}" in item["titulo"]
    assert "Cargá el CBU antes del viernes." in item["detalle"]
    assert item["url"] == f"{reverse('gastos:detalle', args=[gasto.pk])}#datos-transferencia"
    assert item["cta_texto"] == "Ver solicitud"
    assert Aviso.objects.get(pk=item["id"]).origen_gasto_id == rec.pk


# ---------------------------------------------------------------------------
# PARTE 2 — G12: Los 4 pendientes reales, permisos, cooldown, correo y SQL
# ---------------------------------------------------------------------------


def test_g12_cuatro_pendientes_reales_y_anclas(settings):
    activar_identidad_local(settings)
    settings.AVISOS_EMAIL_ENABLED = False
    sol = _crear_usuario("sol_300_4mot", grupos=["gastos_solicitante"])
    op = _crear_usuario("op_300_4mot", grupos=["gastos_operacion", "documentos_revision"])
    actor_op = actor_para_usuario(op)

    # 1. solicitud_observada -> #observacion-solicitud
    g1 = _crear_solicitud(sol, 3201)
    _crear_transferencia(g1, sol)
    decide_expense(
        actor=actor_op,
        solicitud_id=g1.pk,
        action="observar",
        expected_version=g1.version,
        motivo="Corregir concepto sintético.",
    )
    r1 = enviar_recordatorio_manual_gasto(
        actor_op, g1.pk, motivo_pendiente=MotivoRecordatorioManualGasto.SOLICITUD_OBSERVADA
    )
    a1 = Aviso.objects.get(tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO, origen_gasto_id=r1.pk)
    assert a1.get_absolute_url().endswith("#observacion-solicitud")

    # 2. datos_transferencia -> #datos-transferencia
    g2 = _crear_solicitud(sol, 3202)
    r2 = enviar_recordatorio_manual_gasto(
        actor_op, g2.pk, motivo_pendiente=MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA
    )
    a2 = Aviso.objects.get(tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO, origen_gasto_id=r2.pk)
    assert a2.get_absolute_url().endswith("#datos-transferencia")

    # 3. factura_definitiva -> #respaldo-documental
    g3 = _crear_solicitud(sol, 3203)
    g3.estado = EstadoSolicitud.ACEPTADA
    g3.save(update_fields=["estado"])
    _crear_transferencia(g3, sol)
    _crear_pago_externo(g3, op)
    r3 = enviar_recordatorio_manual_gasto(
        actor_op, g3.pk, motivo_pendiente=MotivoRecordatorioManualGasto.FACTURA_DEFINITIVA
    )
    a3 = Aviso.objects.get(tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO, origen_gasto_id=r3.pk)
    assert a3.get_absolute_url().endswith("#respaldo-documental")

    # 4. documentacion_rechazada -> #respaldo-documental
    g4 = _crear_solicitud(sol, 3204)
    _crear_transferencia(g4, sol)
    doc = _crear_documento_respaldo(g4, sol, tipo=Documento.Tipo.PRESUPUESTO_PROFORMA)
    RevisionDocumento.objects.create(
        documento=doc,
        actor=op,
        resultado=RevisionDocumento.Resultado.RECHAZADO,
        motivo="Archivo ilegible sintético.",
    )
    r4 = enviar_recordatorio_manual_gasto(
        actor_op, g4.pk, motivo_pendiente=MotivoRecordatorioManualGasto.DOCUMENTACION_RECHAZADA
    )
    a4 = Aviso.objects.get(tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO, origen_gasto_id=r4.pk)
    assert a4.get_absolute_url().endswith("#respaldo-documental")


def test_g12_rechazo_409_sin_pendiente_en_cerrada_y_en_rechazada(settings):
    activar_identidad_local(settings)
    settings.AVISOS_EMAIL_ENABLED = False
    sol = _crear_usuario("sol_300_409", grupos=["gastos_solicitante"])
    op = _crear_usuario("op_300_409", grupos=["gastos_operacion"])
    c_op = _cliente(op)

    # Sin pendientes reales (presentada con datos de transferencia y sin docs rechazados)
    g_al_dia = _crear_solicitud(sol, 3301)
    _crear_transferencia(g_al_dia, sol)
    resp_det = c_op.get(reverse("gastos:detalle", args=[g_al_dia.pk]))
    assert resp_det.status_code == 200
    assert 'id="recordatorio-manual-gasto"' not in resp_det.content.decode()

    resp_409 = c_op.post(
        reverse("gastos:recordatorio_manual", args=[g_al_dia.pk]),
        {"motivo_pendiente": MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA},
    )
    assert resp_409.status_code == 409

    # Rechazada -> 409 y bloque oculto
    g_rech = _crear_solicitud(sol, 3302)
    g_rech.estado = EstadoSolicitud.RECHAZADA
    g_rech.save(update_fields=["estado"])
    assert 'id="recordatorio-manual-gasto"' not in c_op.get(
        reverse("gastos:detalle", args=[g_rech.pk])
    ).content.decode()
    assert c_op.post(reverse("gastos:recordatorio_manual", args=[g_rech.pk])).status_code == 409

    # Cerrada -> 409 y bloque oculto
    g_cerr = _crear_solicitud(sol, 3303)
    g_cerr.estado = EstadoSolicitud.ACEPTADA
    g_cerr.save(update_fields=["estado"])
    pago = _crear_pago_externo(g_cerr, op)
    factura = _crear_documento_respaldo(g_cerr, sol, tipo=Documento.Tipo.FACTURA_PROVEEDOR)
    rev_f = RevisionDocumento.objects.create(
        documento=factura, actor=op, resultado=RevisionDocumento.Resultado.ACEPTADO, motivo=""
    )
    rev_b = RevisionDocumento.objects.create(
        documento=pago.comprobante_bancario,
        actor=op,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
    )
    CierreGasto.objects.create(
        solicitud=g_cerr,
        actor=op,
        pago_version=pago.version,
        documento_fiscal=factura,
        revision_fiscal=rev_f,
        documento_comprobante_pago=pago.comprobante_bancario,
        revision_comprobante_pago=rev_b,
    )
    assert 'id="recordatorio-manual-gasto"' not in c_op.get(
        reverse("gastos:detalle", args=[g_cerr.pk])
    ).content.decode()
    assert c_op.post(reverse("gastos:recordatorio_manual", args=[g_cerr.pk])).status_code == 409

    # Motivo elegido que NO está vigente aunque otro sí lo esté -> 409
    g_otro = _crear_solicitud(sol, 3304)  # sólo le faltan datos_transferencia
    with pytest.raises(RecordatorioManualNoElegibleError):
        enviar_recordatorio_manual_gasto(
            actor_para_usuario(op),
            g_otro.pk,
            motivo_pendiente=MotivoRecordatorioManualGasto.SOLICITUD_OBSERVADA,
        )

    assert not RecordatorioManualGasto.objects.exists()
    assert not Aviso.objects.filter(tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO).exists()


def test_g12_permisos_403_anti_auto_recordatorio_y_constraints_sql(settings):
    activar_identidad_local(settings)
    settings.AVISOS_EMAIL_ENABLED = False
    sol = _crear_usuario("sol_300_403", grupos=["gastos_solicitante"])
    lector = _crear_usuario("lec_300_403", grupos=["gastos_lectura"])
    op_titular = _crear_usuario("optit_300_403", grupos=["gastos_operacion", "gastos_solicitante"])
    op_otro = _crear_usuario("opotro_300_403", grupos=["gastos_operacion"])

    gasto_sol = _crear_solicitud(sol, 3401)
    gasto_propio_op = _crear_solicitud(op_titular, 3402)

    # Solicitante -> 403 y bloque oculto
    c_sol = _cliente(sol)
    assert 'id="recordatorio-manual-gasto"' not in c_sol.get(
        reverse("gastos:detalle", args=[gasto_sol.pk])
    ).content.decode()
    assert c_sol.post(reverse("gastos:recordatorio_manual", args=[gasto_sol.pk])).status_code == 403

    # Lector puro (sin capacidad operativa) -> 403 y bloque oculto
    c_lec = _cliente(lector)
    assert 'id="recordatorio-manual-gasto"' not in c_lec.get(
        reverse("gastos:detalle", args=[gasto_sol.pk])
    ).content.decode()
    assert c_lec.post(reverse("gastos:recordatorio_manual", args=[gasto_sol.pk])).status_code == 403

    # Auto-recordatorio prohibido en servicio, HTTP y CheckConstraint SQL
    c_optit = _cliente(op_titular)
    assert 'id="recordatorio-manual-gasto"' not in c_optit.get(
        reverse("gastos:detalle", args=[gasto_propio_op.pk])
    ).content.decode()
    assert (
        c_optit.post(reverse("gastos:recordatorio_manual", args=[gasto_propio_op.pk])).status_code
        == 403
    )
    with pytest.raises(ExpensePermissionDeniedError):
        enviar_recordatorio_manual_gasto(actor_para_usuario(op_titular), gasto_propio_op.pk)

    # CheckConstraints SQL en RecordatorioManualGasto
    with pytest.raises(IntegrityError), transaction.atomic():
        RecordatorioManualGasto.objects.create(
            solicitud=gasto_propio_op,
            autor=op_titular,
            destinatario=op_titular,
            motivo_pendiente=MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA,
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        RecordatorioManualGasto.objects.create(
            solicitud=gasto_sol,
            autor=op_otro,
            destinatario=sol,
            motivo_pendiente="motivo_invalido_sql",
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        RecordatorioManualGasto.objects.create(
            solicitud=gasto_sol,
            autor=op_otro,
            destinatario=sol,
            motivo_pendiente=MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA,
            estado_correo="estado_invalido_sql",
        )

    # CheckConstraints SQL en Aviso para RECORDATORIO_MANUAL_GASTO
    with pytest.raises(IntegrityError), transaction.atomic():
        Aviso.objects.create(
            destinatario=sol,
            tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO,
            solicitud_id=gasto_sol.pk,
            origen_gasto_id=None,
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        Aviso.objects.create(
            destinatario=sol,
            tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO,
            solicitud_id=gasto_sol.pk,
            origen_gasto_id=99,
            decision_id=12,
        )


def test_g12_cooldown_409_y_rehabilitacion_al_vencer(settings):
    activar_identidad_local(settings)
    settings.AVISOS_EMAIL_ENABLED = False
    settings.GASTOS_RECORDATORIO_MANUAL_COOLDOWN_HORAS = 12
    sol = _crear_usuario("sol_300_cool", grupos=["gastos_solicitante"])
    op = _crear_usuario("op_300_cool", grupos=["gastos_operacion"])
    gasto = _crear_solicitud(sol, 3501)
    c_op = _cliente(op)

    resp1 = c_op.post(
        reverse("gastos:recordatorio_manual", args=[gasto.pk]) + "?bandeja=pendientes",
        {"motivo_pendiente": MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA},
    )
    assert resp1.status_code == 302
    assert "bandeja=pendientes" in resp1["Location"]
    assert "#recordatorio-manual-gasto" in resp1["Location"]

    # En detalle muestra aviso de cooldown y botón deshabilitado
    html_cool = c_op.get(reverse("gastos:detalle", args=[gasto.pk])).content.decode()
    assert "Último recordatorio enviado el" in html_cool
    assert "disabled" in html_cool

    # Segundo POST dentro del cooldown -> 409
    resp2 = c_op.post(
        reverse("gastos:recordatorio_manual", args=[gasto.pk]),
        {"motivo_pendiente": MotivoRecordatorioManualGasto.DATOS_TRANSFERENCIA},
    )
    assert resp2.status_code == 409
    assert RecordatorioManualGasto.objects.filter(solicitud=gasto).count() == 1

    with pytest.raises(RecordatorioManualCooldownError):
        enviar_recordatorio_manual_gasto(actor_para_usuario(op), gasto.pk)

    # Al vencer cooldown se vuelve a habilitar
    rec1 = RecordatorioManualGasto.objects.get(solicitud=gasto)
    RecordatorioManualGasto.objects.filter(pk=rec1.pk).update(
        creado_en=timezone.now() - timedelta(hours=13)
    )
    rec2 = enviar_recordatorio_manual_gasto(actor_para_usuario(op), gasto.pk)
    assert rec2.pk != rec1.pk
    assert RecordatorioManualGasto.objects.filter(solicitud=gasto).count() == 2
    assert Aviso.objects.filter(
        tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO, solicitud_id=gasto.pk
    ).count() == 2


def test_g12_canales_correo_deshabilitado_sin_correo_fallo_smtp_y_exito(settings, mailoutbox):
    activar_identidad_local(settings)
    settings.AVISOS_PUBLIC_BASE_URL = "http://127.0.0.1:8000"
    settings.DEFAULT_FROM_EMAIL = "avisos@sintetico.test"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

    op = _crear_usuario("op_300_mail", grupos=["gastos_operacion"])
    actor_op = actor_para_usuario(op)

    # 1. AVISOS_EMAIL_ENABLED=False -> deshabilitado
    sol1 = _crear_usuario("sol_300_mail1", grupos=["gastos_solicitante"])
    g1 = _crear_solicitud(sol1, 3601)
    with override_settings(AVISOS_EMAIL_ENABLED=False):
        r1 = enviar_recordatorio_manual_gasto(actor_op, g1.pk)
    assert r1.estado_correo == EstadoCorreoRecordatorioManual.DESHABILITADO
    assert len(mailoutbox) == 0
    assert Aviso.objects.filter(
        tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO, origen_gasto_id=r1.pk
    ).exists()

    # 2. AVISOS_EMAIL_ENABLED=True pero solicitante sin correo -> sin_correo
    sol2 = _crear_usuario("sol_300_mail2", grupos=["gastos_solicitante"])
    sol2.email = ""
    sol2.save(update_fields=["email"])
    sol2.cuenta_local.email = ""
    sol2.cuenta_local.save(update_fields=["email"])
    g2 = _crear_solicitud(sol2, 3602)
    with override_settings(AVISOS_EMAIL_ENABLED=True):
        r2 = enviar_recordatorio_manual_gasto(actor_op, g2.pk)
    assert r2.estado_correo == EstadoCorreoRecordatorioManual.SIN_CORREO
    assert len(mailoutbox) == 0
    assert Aviso.objects.filter(
        tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO, origen_gasto_id=r2.pk
    ).exists()

    # 3. Fallo SMTP simulado -> fallido, NO 500 y aviso interno preservado
    sol3 = _crear_usuario("sol_300_mail3", grupos=["gastos_solicitante"])
    g3 = _crear_solicitud(sol3, 3603)
    c_op = _cliente(op)
    with (
        override_settings(AVISOS_EMAIL_ENABLED=True),
        patch.object(
            EmailMultiAlternatives,
            "send",
            side_effect=smtplib.SMTPException("Error SMTP sintético"),
        ),
    ):
        resp_smtp = c_op.post(
            reverse("gastos:recordatorio_manual", args=[g3.pk]),
            {"nota_opcional": "Revisar cuanto antes."},
            follow=True,
        )
    assert resp_smtp.status_code == 200
    r3 = RecordatorioManualGasto.objects.get(solicitud=g3)
    assert r3.estado_correo == EstadoCorreoRecordatorioManual.FALLIDO
    assert Aviso.objects.filter(
        tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO, origen_gasto_id=r3.pk
    ).exists()
    assert "no se pudo entregar el correo electrónico" in resp_smtp.content.decode()

    # 4. Envío exitoso con locmem y sin duplicación vía IntencionCorreo
    sol4 = _crear_usuario("sol_300_mail4", grupos=["gastos_solicitante"])
    g4 = _crear_solicitud(sol4, 3604)
    with override_settings(AVISOS_EMAIL_ENABLED=True):
        r4 = enviar_recordatorio_manual_gasto(
            actor_op,
            g4.pk,
            nota_opcional="Por favor cargá el CBU del proveedor.",
        )
    assert r4.estado_correo == EstadoCorreoRecordatorioManual.ENVIADO
    assert len(mailoutbox) == 1
    correo = mailoutbox[0]
    assert correo.to == [sol4.email]
    assert f"#{g4.pk}" in correo.subject
    assert "Datos de transferencia pendientes" in correo.subject
    assert "Por favor cargá el CBU del proveedor." in correo.body
    assert f"http://127.0.0.1:8000/gastos/{g4.pk}/#datos-transferencia" in correo.body
    assert correo.alternatives and correo.alternatives[0].mimetype == "text/html"
    assert not IntencionCorreo.objects.filter(
        aviso__tipo=TipoAviso.RECORDATORIO_MANUAL_GASTO
    ).exists()
    with override_settings(AVISOS_EMAIL_ENABLED=True):
        assert enviar_correos_solicitud(g4.pk) == []
    assert len(mailoutbox) == 1


def test_g12_trazabilidad_historial_sin_fuga_y_exclusion_facturacion(settings):
    activar_identidad_local(settings)
    settings.AVISOS_EMAIL_ENABLED = True
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.DEFAULT_FROM_EMAIL = "avisos@sintetico.test"

    sol = _crear_usuario("sol_300_hist", grupos=["gastos_solicitante", "facturacion_solicitante"])
    op = _crear_usuario("op_300_hist", grupos=["gastos_operacion", "facturacion_operacion"])
    gasto = _crear_solicitud(sol, 3701)

    enviar_recordatorio_manual_gasto(
        actor_para_usuario(op),
        gasto.pk,
        nota_opcional="Recordatorio sintético para cronología.",
    )

    # En detalle para Cooperadora y para Solicitante aparece el evento sin filtrar correo
    for usuario in (op, sol):
        html = _cliente(usuario).get(reverse("gastos:detalle", args=[gasto.pk])).content.decode()
        assert "Recordatorio manual enviado" in html
        assert "Recordatorio sintético para cronología." in html
        # El bloque de historial no debe incluir el correo del solicitante
        bloque_hist = html.split("Historial de decisiones, pagos y documentos", 1)[1].split(
            "</details>", 1
        )[0]
        assert sol.email not in bloque_hist
        assert "alias.sintetico" not in bloque_hist

    # Exclusión explícita de Facturación / reclamos de cobro
    rutas_fact = [str(p.pattern) for p in facturacion_urls.urlpatterns]
    assert not any("recordatorio" in r for r in rutas_fact)
    base_fac = TramiteBase.objects.create(
        circuito=Circuito.FACTURACION,
        numero_publico=3799,
        solicitante_actor_id=str(sol.pk),
    )
    sol_fac = SolicitudFacturacion.objects.create(
        pk=3799,
        tramite_base=base_fac,
        estado=EstadoSolicitudFacturacion.PRESENTADA,
        fecha_presentacion=timezone.now(),
        presento_comprobante_pago=False,
        correo_solicitante=sol.email,
        nombre_solicitante="Solicitante Sintético",
        cuit_receptor="30712440095",
        nombre_receptor="Cliente Sintético SRL",
        condicion_iva=CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        email_envio_factura="cliente3799@sintetico.test",
        detalle_factura="Servicio facturado sintético",
        importe_factura=Decimal("50000.00"),
        producto_servicio=ProductoServicio.CONSULTORIA_Y_SERVICIOS,
        modalidad_cobro=ModalidadCobro.CUENTA_CORRIENTE,
    )
    html_fac = _cliente(op).get(
        reverse("facturacion:detalle", kwargs={"numero": sol_fac.tramite_base.numero_publico})
    ).content.decode()
    assert "recordatorio-manual" not in html_fac
    assert "Enviar recordatorio al solicitante" not in html_fac


# ---------------------------------------------------------------------------
# E2E Playwright Chromium headless (importación diferida dentro del test)
# ---------------------------------------------------------------------------


def test_e2e_g11_panel_emergente_escritorio_y_movil_claro_oscuro(live_server, settings):
    pw = pytest.importorskip("playwright.sync_api")
    activar_identidad_local(settings)
    op = _crear_usuario("op_e2e_300_g11", grupos=["gastos_operacion"])
    sol = _crear_usuario("sol_e2e_300_g11", grupos=["gastos_solicitante"])
    avisos = [
        Aviso.objects.create(
            destinatario=op,
            tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
            solicitud_id=_crear_solicitud(sol, numero).pk,
        )
        for numero in (3801, 3802, 3803)
    ]
    c = _cliente(op)
    sesion = c.cookies["sessionid"].value
    url_gastos = f"{live_server.url}{reverse('gastos:lista')}"
    url_avisos = f"{live_server.url}{reverse('avisos:lista')}"

    with pw.sync_playwright() as p:
        browser = _lanzar_chromium(p, pw.Error)
        try:
            # 1. Escritorio 1280x800 (claro)
            ctx_desk = browser.new_context(
                viewport={"width": 1280, "height": 800},
                color_scheme="light",
            )
            ctx_desk.add_cookies([{"name": "sessionid", "value": sesion, "url": live_server.url}])
            page = ctx_desk.new_page()
            page.goto(url_gastos)

            trigger_sidebar = page.locator("#app-nav [data-avisos-panel-trigger]")
            badge_sidebar = page.locator("#app-nav [data-avisos-contador]")
            dialogo = page.locator("#avisos-panel-dialog")

            pw.expect(badge_sidebar).to_have_text("3")
            trigger_sidebar.click()
            pw.expect(dialogo).to_be_visible()
            pw.expect(page).to_have_url(url_gastos)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

            items = dialogo.locator(".avisos-panel-item")
            pw.expect(items).to_have_count(3)

            # Marcar 1 aviso como leído en el panel sincroniza el badge del sidebar
            items.first.get_by_role("button", name="Marcar como leído").click()
            pw.expect(badge_sidebar).to_have_text("2")
            pw.expect(items.first.locator(".status-pill.status-neutral")).to_have_text("Leído")

            # Verificar enlace al historial completo
            pw.expect(dialogo.get_by_role("link", name="Ver historial completo")).to_have_attribute(
                "href", reverse("avisos:lista")
            )

            # Escape cierra y devuelve foco al disparador
            page.keyboard.press("Escape")
            pw.expect(dialogo).to_be_hidden()
            pw.expect(trigger_sidebar).to_be_focused()

            # Volver a abrir y click en enlace al trámite marca leído y navega
            trigger_sidebar.click()
            pw.expect(dialogo).to_be_visible()
            segundo_item = dialogo.locator(".avisos-panel-item--no-leido").first
            url_esperada = segundo_item.locator("[data-avisos-panel-abrir]").get_attribute("href")
            segundo_item.locator("[data-avisos-panel-abrir]").click()
            pw.expect(page).to_have_url(f"{live_server.url}{url_esperada}")
            ctx_desk.close()

            # 2. Móvil 390x844 (oscuro, táctil >= 44px, topbar trigger y marcar todos)
            ctx_mob = browser.new_context(
                viewport={"width": 390, "height": 844},
                color_scheme="dark",
                has_touch=True,
            )
            ctx_mob.add_cookies([{"name": "sessionid", "value": sesion, "url": live_server.url}])
            pm = ctx_mob.new_page()
            pm.goto(url_gastos)
            assert pm.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

            trigger_topbar = pm.locator(".app-topbar [data-avisos-panel-trigger]")
            badge_topbar = pm.locator(".app-topbar [data-avisos-contador]")
            dialogo_m = pm.locator("#avisos-panel-dialog")

            pw.expect(trigger_topbar).to_be_visible()
            pw.expect(badge_topbar).to_have_text("1")
            box_trigger = trigger_topbar.bounding_box()
            assert box_trigger is not None
            assert box_trigger["width"] >= 44 and box_trigger["height"] >= 44

            trigger_topbar.tap()
            pw.expect(dialogo_m).to_be_visible()
            assert pm.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

            btn_cerrar_m = dialogo_m.locator("[data-avisos-panel-cerrar]")
            box_cerrar = btn_cerrar_m.bounding_box()
            assert box_cerrar is not None
            assert box_cerrar["width"] >= 44 and box_cerrar["height"] >= 44

            btn_todos = dialogo_m.get_by_role("button", name="Marcar todos como leídos")
            box_todos = btn_todos.bounding_box()
            assert box_todos is not None and box_todos["height"] >= 44
            btn_todos.click()

            pw.expect(badge_topbar).to_be_hidden()
            pw.expect(pm.locator("#app-nav [data-avisos-contador]")).to_be_hidden()

            pm.keyboard.press("Escape")
            pw.expect(dialogo_m).to_be_hidden()
            pw.expect(trigger_topbar).to_be_focused()

            # Verificar enlace a /avisos/ desde el panel
            trigger_topbar.click()
            pw.expect(dialogo_m).to_be_visible()
            dialogo_m.get_by_role("link", name="Ver historial completo").click()
            pw.expect(pm).to_have_url(url_avisos)
            ctx_mob.close()
        finally:
            browser.close()

    for a in avisos:
        a.refresh_from_db()
        assert a.leida_en is not None


def test_e2e_sin_js_avisos_y_recordatorio_manual_g12(live_server, settings):
    pw = pytest.importorskip("playwright.sync_api")
    activar_identidad_local(settings)
    settings.AVISOS_EMAIL_ENABLED = False

    sol = _crear_usuario("sol_e2e_300_nojs", grupos=["gastos_solicitante"])
    op = _crear_usuario("op_e2e_300_nojs", grupos=["gastos_operacion"])
    gasto = _crear_solicitud(sol, 3901)

    sesion_op = _cliente(op).cookies["sessionid"].value
    sesion_sol = _cliente(sol).cookies["sessionid"].value
    url_gastos = f"{live_server.url}{reverse('gastos:lista')}"
    url_detalle = f"{live_server.url}{reverse('gastos:detalle', args=[gasto.pk])}"
    url_avisos = f"{live_server.url}{reverse('avisos:lista')}"

    with pw.sync_playwright() as p:
        browser = _lanzar_chromium(p, pw.Error)
        try:
            # 1. Sin JS como Cooperadora: enlace Avisos navega a /avisos/ y G12 envía PRG
            ctx_op = browser.new_context(
                viewport={"width": 1280, "height": 800},
                java_script_enabled=False,
                color_scheme="light",
            )
            ctx_op.add_cookies([{"name": "sessionid", "value": sesion_op, "url": live_server.url}])
            page_op = ctx_op.new_page()
            page_op.goto(url_gastos)
            page_op.locator("#app-nav [data-avisos-panel-trigger]").click()
            pw.expect(page_op).to_have_url(url_avisos)

            # Navegar al detalle del gasto y enviar recordatorio manual sin JS
            page_op.goto(url_detalle)
            bloque = page_op.locator("#recordatorio-manual-gasto")
            pw.expect(bloque).to_be_visible()
            bloque.locator("summary").click()
            bloque.locator("textarea[name='nota_opcional']").fill("Completá los datos bancarios.")
            bloque.get_by_role("button", name="Enviar recordatorio al solicitante").click()

            pw.expect(page_op).to_have_url(f"{url_detalle}#recordatorio-manual-gasto")
            pw.expect(page_op.locator(".message-success")).to_contain_text(
                "Recordatorio enviado al solicitante"
            )
            # Botón deshabilitado por cooldown y trazabilidad en historial
            bloque_post = page_op.locator("#recordatorio-manual-gasto")
            bloque_post.locator("summary").click()
            pw.expect(
                bloque_post.get_by_role("button", name="Enviar recordatorio al solicitante")
            ).to_be_disabled()
            page_op.locator("#historial-heading").click()
            pw.expect(page_op.locator(".history-event")).to_contain_text(
                "Recordatorio manual enviado"
            )
            ctx_op.close()

            # 2. Sin JS como Solicitante: recibe el aviso en /avisos/ con ancla #datos-transferencia
            ctx_sol = browser.new_context(
                viewport={"width": 390, "height": 844},
                java_script_enabled=False,
                color_scheme="dark",
            )
            ctx_sol.add_cookies(
                [{"name": "sessionid", "value": sesion_sol, "url": live_server.url}]
            )
            page_sol = ctx_sol.new_page()
            page_sol.goto(url_avisos)
            assert page_sol.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            pw.expect(page_sol.locator(".avisos-fila")).to_have_count(1)
            pw.expect(page_sol.locator(".avisos-fila")).to_contain_text(
                "datos de transferencia pendientes"
            )
            enlace = page_sol.locator(".avisos-fila a.btn-secondary")
            pw.expect(enlace).to_have_attribute(
                "href", f"{reverse('gastos:detalle', args=[gasto.pk])}#datos-transferencia"
            )
            ctx_sol.close()
        finally:
            browser.close()
