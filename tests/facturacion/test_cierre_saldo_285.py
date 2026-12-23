"""Pruebas de Issue #285: cierre con saldo pendiente y cobros posteriores sin reabrir."""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.urls import reverse

from documentos.models import Documento, RevisionDocumento
from documentos.revision import revisar
from documentos.services import incorporar
from facturacion.atencion import acciones_inmediatas, solicitudes_atencion
from facturacion.cobros import (
    corregir_cobro,
    rectificar_cobro,
    registrar_cobro,
    verificar_cobro,
)
from facturacion.comprobantes import registrar_comprobante
from facturacion.envios import declarar_envio
from facturacion.models import (
    ActualizacionRespaldo,
    CobroExterno,
    ComprobanteExterno,
    EventoFacturacion,
    RectificacionCobro,
    SolicitudFacturacion,
    VerificacionCobro,
    VinculoComprobanteXubio,
)
from facturacion.permissions import filtrar_solicitudes_visibles
from facturacion.seguimiento import (
    actualizar_respaldo,
    diagnostico,
    resolver_tramite,
    respaldo_actual,
)
from facturacion.workflow import (
    ConflictoConcurrenciaError,
    corregir_solicitud_facturacion,
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from identidad.services import actor_para_usuario
from tests.facturacion.test_cierre import aceptar, cobro, factura, operador, resolver

pytestmark = pytest.mark.django_db(transaction=True)


def _pdf(nombre: str = "respaldo_285.pdf", contenido: bytes = b"Pago 285") -> SimpleUploadedFile:
    return SimpleUploadedFile(nombre, b"%PDF-1.7\n" + contenido + b"\n%%EOF", "application/pdf")


def _cliente(user) -> Client:
    c = Client()
    c.force_login(user)
    return c


def _preparar_grupos_operador(escenario):
    for nombre in (
        "documentos_revision",
        "facturacion_verificacion_cobros",
        "facturacion_resolucion",
    ):
        escenario.usuarios["o"].groups.add(Group.objects.get(name=nombre))
    return actor_para_usuario(escenario.usuarios["o"])


def _solicitud_facturada(escenario, datos, *, importe_factura="100.25", con_pdf=True):
    s = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=datos,
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    if con_pdf:
        f = factura(escenario, s, importe=importe_factura, numero=str(2850 + s.pk))
        aceptar(escenario, f.documento)
    else:
        f = registrar_comprobante(
            actor=escenario.actores["o"],
            numero_publico=s.pk,
            datos=dict(
                tipo="FACTURA",
                cuit_emisor="30712345671",
                letra="A",
                punto_venta="1",
                numero=str(2850 + s.pk),
                fecha_emision="2026-10-22",
                importe=importe_factura,
                procedencia="EXTERNO_XUBIO",
            ),
            archivo_pdf=None,
        )
    return s, f


@pytest.mark.parametrize("confirmado_inicial", [None, "40.25"])
def test_cierre_con_saldo_total_y_parcial_ok_y_advertencia_visible(
    escenario, datos, confirmado_inicial
):
    op = _preparar_grupos_operador(escenario)
    s, _ = _solicitud_facturada(escenario, datos, importe_factura="100.25")
    if confirmado_inicial is not None:
        cobro(
            escenario,
            s,
            importe=confirmado_inicial,
            operacion=f"PARCIAL-PRE-{s.pk}",
            confirmar=True,
        )

    esperado_restante = (
        Decimal("100.25")
        if confirmado_inicial is None
        else Decimal("100.25") - Decimal(confirmado_inicial)
    )
    diag = diagnostico(s)
    assert diag["faltas_cierre"] == []
    assert diag["restante"] == esperado_restante
    assert diag["cierre_con_saldo_pendiente"] is True
    assert "Saldo pendiente de cobro" in diag["advertencia_cierre"]

    # En detalle HTTP, la advertencia no bloqueante aparece en resolución y el cierre funciona.
    c_op = _cliente(escenario.usuarios["o"])
    detalle_url = reverse("facturacion:detalle", args=[s.pk])
    html = c_op.get(detalle_url).content.decode()
    assert "Sin pendientes para el cierre normal" in html
    assert diag["advertencia_cierre"] in html
    assert "Confirmar cierre del trámite" in html

    resp = c_op.post(
        reverse("facturacion:resolver", args=[s.pk]),
        {"accion": "cerrar", "revision": diag["revision"]},
    )
    assert resp.status_code == 302
    s.refresh_from_db()
    assert s.estado == "CERRADA"
    assert s.version_concurrencia == 2
    assert s.eventos.filter(tipo_evento="CIERRE").count() == 1
    assert solicitudes_atencion(op, filtrar_solicitudes_visibles(op)) == []


def test_cierre_con_xubio_sin_pdf_y_saldo_pendiente_ok(escenario, datos):
    _preparar_grupos_operador(escenario)
    s, _ = _solicitud_facturada(escenario, datos, importe_factura="100.25", con_pdf=False)
    assert diagnostico(s)["faltas_cierre"] == []
    resolver(escenario, s, "cerrar")
    s.refresh_from_db()
    assert s.estado == "CERRADA"


def test_cierre_bloqueado_con_cobro_pendiente_en_servicio_y_sql(escenario, datos):
    _preparar_grupos_operador(escenario)
    s, _ = _solicitud_facturada(escenario, datos, importe_factura="100.25")
    c_pend = cobro(
        escenario, s, importe="30.00", operacion="PEND-BLOQ-285", confirmar=False
    )
    aceptar(escenario, c_pend.documento)

    diag = diagnostico(s)
    assert "Hay ingresos pendientes de verificación." in diag["faltas_cierre"]
    with pytest.raises(ValidationError, match="pendientes"):
        resolver_tramite(
            actor=operador(escenario),
            numero=s.pk,
            accion="cerrar",
            revision_esperada=diag["revision"],
        )

    # SQL directo también bloquea el cierre con cobro PENDIENTE.
    with pytest.raises(IntegrityError, match="Resolucion con pendientes"), transaction.atomic():
        SolicitudFacturacion.objects.filter(pk=s.pk).update(
            estado="CERRADA", version_concurrencia=2
        )

    s.refresh_from_db()
    assert s.estado == "PRESENTADA"


def test_en_cerrada_titular_informa_cooperadora_opera_y_solicitante_no_verifica(
    escenario, datos
):
    op = _preparar_grupos_operador(escenario)
    s, _ = _solicitud_facturada(escenario, datos, importe_factura="100.25")
    resolver(escenario, s, "cerrar")
    s.refresh_from_db()
    assert s.estado == "CERRADA"
    version_inicial = s.version_concurrencia
    eventos_iniciales = s.eventos.count()

    c_tit = _cliente(escenario.usuarios["a"])
    c_op = _cliente(escenario.usuarios["o"])

    # 1) Titular informa cobro parcial post-cierre vía HTTP.
    url_nuevo = reverse("facturacion:registrar_cobro", args=[s.pk])
    assert c_tit.get(url_nuevo).status_code == 200
    resp_alta = c_tit.post(
        url_nuevo,
        {
            "medio": "BNA_COMUN",
            "numero_operacion": "POST-285-TIT-1",
            "fecha_operacion": "2026-10-23",
            "importe": "40,25",
            "archivo": _pdf("post1.pdf"),
        },
    )
    assert resp_alta.status_code == 302
    c1 = CobroExterno.objects.get(solicitud=s, numero_operacion="POST-285-TIT-1")
    assert c1.resultado == "PENDIENTE"

    # El solicitante NO puede verificar, rectificar ni revisar el documento.
    url_verif_1 = reverse("facturacion:verificar_cobro", args=[s.pk, c1.pk])
    assert c_tit.get(url_verif_1).status_code == 403
    assert c_tit.post(url_verif_1, {"resultado": "CONFIRMADO"}).status_code == 403
    with pytest.raises(PermissionDenied):
        verificar_cobro(
            actor=escenario.actores["a"],
            numero=s.pk,
            cobro_id=c1.pk,
            datos={"resultado": "CONFIRMADO"},
        )
    url_rev_1 = reverse("documentos:revision", args=[c1.documento_id])
    assert c_tit.post(
        url_rev_1, {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": 0}
    ).status_code == 403

    # 2) Cooperadora revisa respaldo en documentos:revision y confirma el ingreso.
    rev_get = c_op.get(url_rev_1)
    assert rev_get.status_code == 200
    assert rev_get.context["puede_revisar"] is True
    assert c_op.post(
        url_rev_1, {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": 0}
    ).status_code == 302
    assert c_op.get(url_verif_1).status_code == 200
    assert c_op.post(
        url_verif_1, {"resultado": "CONFIRMADO", "motivo": "Acreditado post-cierre"}
    ).status_code == 302

    c1.refresh_from_db()
    assert c1.resultado == "CONFIRMADO"
    assert diagnostico(s)["confirmado"] == Decimal("40.25")
    assert diagnostico(s)["restante"] == Decimal("60.00")

    # 3) Cooperadora actualiza respaldo de cobro y corrige/rectifica en CERRADA.
    act = actualizar_respaldo(
        actor=op,
        numero=s.pk,
        clase="cobro",
        objeto_id=c1.pk,
        archivo=_pdf("post1_v2.pdf"),
        motivo="Comprobante más nítido",
        revision_esperada=diagnostico(s)["revision"],
    )
    assert respaldo_actual(c1, refrescar=True).pk == act.nuevo_id
    aceptar(escenario, act.nuevo)

    # 4) Cooperadora registra un segundo cobro post-cierre y lo rechaza; titular lo corrige.
    c2 = registrar_cobro(
        actor=escenario.actores["a"],
        numero=s.pk,
        datos={
            "medio": "NBCH",
            "numero_operacion": "POST-285-RECH",
            "fecha_operacion": "2026-10-24",
            "importe": "60.00",
        },
        archivo=_pdf("post2.pdf"),
    )
    verificar_cobro(
        actor=op,
        numero=s.pk,
        cobro_id=c2.pk,
        datos={"resultado": "RECHAZADO", "motivo": "Número de operación incompleto"},
    )
    assert diagnostico(s)["confirmado"] == Decimal("40.25")
    assert diagnostico(s)["restante"] == Decimal("60.00")

    # Titular corrige su cobro rechazado en CERRADA vía HTTP.
    url_corr_2 = reverse("facturacion:corregir_cobro", args=[s.pk, c2.pk])
    corr_get = c_tit.get(url_corr_2)
    assert corr_get.status_code == 200
    c2_corr = corregir_cobro(
        actor=escenario.actores["a"],
        numero=s.pk,
        cobro_id=c2.pk,
        datos={
            "medio": "NBCH",
            "numero_operacion": "POST-285-OK",
            "fecha_operacion": "2026-10-24",
            "importe": "60.00",
            "motivo": "Número corregido",
        },
        archivo=_pdf("post2_corr.pdf"),
    )
    aceptar(escenario, c2_corr.documento)
    verificar_cobro(
        actor=op,
        numero=s.pk,
        cobro_id=c2_corr.pk,
        datos={"resultado": "CONFIRMADO", "motivo": "Saldo saldado"},
    )
    assert diagnostico(s)["confirmado"] == Decimal("100.25")
    assert diagnostico(s)["restante"] == Decimal("0.00")

    # 5) Cooperadora también puede registrar y confirmar en el acto + rectificar en CERRADA.
    c3 = registrar_cobro(
        actor=op,
        numero=s.pk,
        datos={
            "medio": "MERCADO_PAGO",
            "numero_operacion": "POST-285-OP-CONF",
            "fecha_operacion": "2026-10-25",
            "importe": "10.00",
            "confirmar_al_registrar": True,
        },
        archivo=_pdf("post3.pdf"),
    )
    assert c3.resultado == "CONFIRMADO"
    url_rect_3 = reverse("facturacion:rectificar_cobro", args=[s.pk, c3.pk])
    assert c_tit.post(url_rect_3, {"motivo": "Intento"}).status_code == 403
    assert c_op.post(url_rect_3, {"motivo": "Cobro duplicado"}).status_code == 302
    c3.refresh_from_db()
    assert c3.resultado == "RECTIFICADO"
    assert diagnostico(s)["confirmado"] == Decimal("100.25")

    # Estado CERRADA inalterado, sin tocar version_concurrencia ni EventoFacturacion.
    s.refresh_from_db()
    assert s.estado == "CERRADA"
    assert s.version_concurrencia == version_inicial
    assert s.eventos.count() == eventos_iniciales


def test_en_cerrada_siguen_bloqueados_comprobantes_edicion_envios_xubio_y_resolucion(
    escenario, datos
):
    op = _preparar_grupos_operador(escenario)
    s, f = _solicitud_facturada(escenario, datos, importe_factura="100.25")
    resolver(escenario, s, "cerrar")

    c_op = _cliente(escenario.usuarios["o"])
    c_tit = _cliente(escenario.usuarios["a"])

    # Vistas bloqueadas en CERRADA.
    assert c_op.get(reverse("facturacion:registrar_comprobante", args=[s.pk])).status_code == 403
    assert c_op.get(
        reverse("facturacion:modificar_comprobante", args=[s.pk, f.pk])
    ).status_code == 403
    assert c_op.get(
        reverse("facturacion:actualizar_respaldo", args=[s.pk, "comprobante", f.pk])
    ).status_code == 403
    assert c_op.post(
        reverse("facturacion:observar", args=[s.pk]),
        {"motivo": "Intento", "version_esperada": s.version_concurrencia},
    ).status_code == 403
    assert c_tit.get(reverse("facturacion:corregir", args=[s.pk])).status_code == 403
    rev_fac = c_op.get(reverse("documentos:revision", args=[f.documento_id]))
    assert rev_fac.status_code == 200
    assert rev_fac.context["puede_revisar"] is False
    assert c_op.post(
        reverse("documentos:revision", args=[f.documento_id]),
        {
            "resultado": "OBSERVADO",
            "motivo": "Intento",
            "revision_esperada": f.documento.revisiones.last().pk,
        },
    ).status_code == 403

    # Servicios bloqueados en CERRADA.
    with pytest.raises(PermissionDenied):
        factura(escenario, s, tipo="NOTA_CREDITO", numero="9991", importe="1.00")
    with pytest.raises(PermissionDenied):
        actualizar_respaldo(
            actor=op,
            numero=s.pk,
            clase="comprobante",
            objeto_id=f.pk,
            archivo=_pdf("fac_v2.pdf"),
            motivo="Intento",
            revision_esperada=diagnostico(s)["revision"],
        )
    with pytest.raises(PermissionDenied):
        incorporar(
            actor=op,
            referencia=f"facturacion:{s.pk}",
            archivo=_pdf("anexo.pdf"),
            tipo="ANEXO_SOLICITUD",
            procedencia="INTERNO_COOPERADORA",
        )
    with pytest.raises(PermissionDenied):
        revisar(
            actor=op,
            documento_id=f.documento_id,
            resultado="OBSERVADO",
            motivo="Intento",
            revision_esperada=f.documento.revisiones.last().pk,
        )
    with pytest.raises(PermissionDenied):
        observar_solicitud_facturacion(
            actor=op, numero_publico=s.pk, motivo="Intento", version_esperada=s.version_concurrencia
        )
    with pytest.raises(PermissionDenied):
        corregir_solicitud_facturacion(
            actor=escenario.actores["a"],
            numero_publico=s.pk,
            datos=datos,
            version_esperada=s.version_concurrencia,
        )
    with pytest.raises(PermissionDenied):
        declarar_envio(
            actor=op,
            comprobante=f,
            datos={
                "enviado": True,
                "destinatario": "a@example.invalid",
                "fecha_envio": "2026-10-23",
            },
        )
    with pytest.raises(ConflictoConcurrenciaError):
        resolver(escenario, s, "anular")

    # SQL directo también bloquea edición, comprobantes fiscales, docs no-cobro, Xubio y eventos.
    with pytest.raises(IntegrityError), transaction.atomic():
        SolicitudFacturacion.objects.filter(pk=s.pk).update(detalle_factura="Alterado")
    with pytest.raises(IntegrityError), transaction.atomic():
        EventoFacturacion.objects.create(
            solicitud=s,
            actor_id=op.subject_id,
            tipo_evento="OBSERVACION",
            estado_resultante="OBSERVADA",
            motivo_o_detalle="Intento",
            snapshot_datos={},
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        ComprobanteExterno.objects.filter(pk=f.pk).update(sustituido=True)
    with pytest.raises(IntegrityError), transaction.atomic():
        RevisionDocumento.objects.create(
            documento=f.documento,
            resultado="OBSERVADO",
            motivo="Intento SQL",
            actor_id=op.subject_id,
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        VinculoComprobanteXubio.objects.create(
            comprobante=f,
            empresa_xubio_id="emp-1",
            transaccion_id=999,
            estado_pdf="DESCARGADO",
            actor_id=op.subject_id,
        )


def test_en_anulada_todo_cobro_y_documento_bloqueado_en_vista_servicio_y_sql(escenario, datos):
    op = _preparar_grupos_operador(escenario)
    s = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=datos,
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    # Cobro confirmado previo para probar rectificar/corregir/actualizar/revisar.
    c_prev = cobro(escenario, s, importe="50.00", operacion="PRE-ANUL-285", confirmar=True)
    # Un segundo cobro rechazado para probar verificación/corrección bloqueadas.
    c_rech = cobro(escenario, s, importe="10.00", operacion="PRE-ANUL-RECH", confirmar=False)
    verificar_cobro(
        actor=op,
        numero=s.pk,
        cobro_id=c_rech.pk,
        datos={"resultado": "RECHAZADO", "motivo": "Error"},
    )
    # Pre-incorporamos un documento sucesor antes de anular para probar ActualizacionRespaldo SQL.
    doc_sucesor = incorporar(
        actor=op,
        referencia=f"facturacion:{s.pk}",
        archivo=_pdf("sucesor_pre_anul.pdf"),
        tipo="COMPROBANTE_COBRO",
        procedencia="EXTERNO_BANCO",
        reemplaza_id=c_prev.documento_id,
    )
    resolver(escenario, s, "anular", motivo="Anulación sintética")
    s.refresh_from_db()
    assert s.estado == "ANULADA"

    c_op = _cliente(escenario.usuarios["o"])
    c_tit = _cliente(escenario.usuarios["a"])

    # Vistas: botones ocultos en detalle y 403 en todas las rutas de cobro y revisión.
    detalle_html = c_op.get(reverse("facturacion:detalle", args=[s.pk])).content.decode()
    assert "Informar cobro o anticipo" not in detalle_html
    assert "Rectificar ingreso" not in detalle_html
    assert "Modificar cobro" not in detalle_html

    for cliente_http in (c_op, c_tit):
        assert (
            cliente_http.get(reverse("facturacion:registrar_cobro", args=[s.pk])).status_code == 403
        )
        assert (
            cliente_http.get(
                reverse("facturacion:corregir_cobro", args=[s.pk, c_rech.pk])
            ).status_code
            == 403
        )
    assert (
        c_op.get(reverse("facturacion:verificar_cobro", args=[s.pk, c_rech.pk])).status_code == 403
    )
    assert (
        c_op.get(reverse("facturacion:rectificar_cobro", args=[s.pk, c_prev.pk])).status_code == 403
    )
    assert c_op.post(
        reverse("facturacion:actualizar_respaldo", args=[s.pk, "cobro", c_prev.pk]),
        {"nuevo_id": doc_sucesor.pk, "motivo": "Intento", "revision": diagnostico(s)["revision"]},
    ).status_code == 403
    rev_get = c_op.get(reverse("documentos:revision", args=[doc_sucesor.pk]))
    assert rev_get.status_code == 200 and rev_get.context["puede_revisar"] is False
    assert c_op.post(
        reverse("documentos:revision", args=[doc_sucesor.pk]),
        {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": 0},
    ).status_code == 403

    # Servicios: todos lanzan PermissionDenied.
    with pytest.raises(PermissionDenied):
        registrar_cobro(
            actor=op,
            numero=s.pk,
            datos={
                "medio": "BNA_COMUN",
                "numero_operacion": "ANUL-NEW",
                "fecha_operacion": "2026-10-25",
                "importe": "10.00",
            },
            archivo=_pdf(),
        )
    with pytest.raises(PermissionDenied):
        verificar_cobro(
            actor=op, numero=s.pk, cobro_id=c_rech.pk, datos={"resultado": "CONFIRMADO"}
        )
    with pytest.raises(PermissionDenied):
        rectificar_cobro(actor=op, numero=s.pk, cobro_id=c_prev.pk, motivo="Intento")
    with pytest.raises(PermissionDenied):
        corregir_cobro(
            actor=op,
            numero=s.pk,
            cobro_id=c_rech.pk,
            datos={
                "medio": "BNA_COMUN",
                "numero_operacion": "ANUL-CORR",
                "fecha_operacion": "2026-10-25",
                "importe": "10.00",
                "motivo": "Intento",
            },
            archivo=_pdf(),
        )
    with pytest.raises(PermissionDenied):
        actualizar_respaldo(
            actor=op,
            numero=s.pk,
            clase="cobro",
            objeto_id=c_prev.pk,
            nuevo_id=doc_sucesor.pk,
            motivo="Intento",
            revision_esperada=diagnostico(s)["revision"],
        )
    with pytest.raises(PermissionDenied):
        incorporar(
            actor=op,
            referencia=f"facturacion:{s.pk}",
            archivo=_pdf(),
            tipo="COMPROBANTE_COBRO",
            procedencia="EXTERNO_BANCO",
        )
    with pytest.raises(PermissionDenied):
        revisar(
            actor=op,
            documento_id=doc_sucesor.pk,
            resultado="ACEPTADO",
            motivo="",
            revision_esperada=0,
        )

    # SQL directo: triggers con facturacion_bloquear_anulada rechazan todo con IntegrityError.
    with pytest.raises(IntegrityError, match="Tramite anulado"), transaction.atomic():
        Documento.objects.create(
            tramite_base=s.tramite_base,
            tipo="COMPROBANTE_COBRO",
            procedencia="EXTERNO_BANCO",
            archivo="documentos/ficticio",
            nombre_original="ficticio.pdf",
            formato="application/pdf",
            tamano=10,
            sha256="a" * 64,
            autor_id=op.subject_id,
        )
    with pytest.raises(IntegrityError, match="Tramite anulado"), transaction.atomic():
        RevisionDocumento.objects.create(
            documento=doc_sucesor,
            resultado="ACEPTADO",
            motivo="",
            actor_id=op.subject_id,
        )
    with pytest.raises(IntegrityError, match="Tramite anulado"), transaction.atomic():
        CobroExterno.objects.create(
            solicitud=s,
            medio="BNA_COMUN",
            numero_operacion="SQL-ANUL-1",
            fecha_operacion="2026-10-25",
            importe=Decimal("10.00"),
            documento=doc_sucesor,
            actor_id=op.subject_id,
            procedencia="INTERNO_COOPERADORA",
        )
    with pytest.raises(IntegrityError, match="Tramite anulado"), transaction.atomic():
        CobroExterno.objects.filter(pk=c_rech.pk).update(sustituido=True)
    with pytest.raises(IntegrityError, match="Tramite anulado"), transaction.atomic():
        RectificacionCobro.objects.create(
            verificacion=c_prev.verificacion,
            actor_id=op.subject_id,
            motivo="Intento SQL",
        )
    with pytest.raises(IntegrityError, match="Tramite anulado"), transaction.atomic():
        ActualizacionRespaldo.objects.create(
            cobro=c_prev,
            anterior=c_prev.documento,
            nuevo=doc_sucesor,
            actor_id=op.subject_id,
            motivo="Intento SQL",
        )
    with pytest.raises(IntegrityError, match="Tramite anulado"), transaction.atomic():
        VerificacionCobro.objects.create(
            cobro=c_rech,
            resultado="CONFIRMADO",
            motivo="",
            actor_id=op.subject_id,
        )


def test_atencion_y_bandeja_muestran_pendiente_post_cierre_y_limpian_al_verificar(
    escenario, datos
):
    op = _preparar_grupos_operador(escenario)
    s, _ = _solicitud_facturada(escenario, datos, importe_factura="100.25")
    resolver(escenario, s, "cerrar")
    s.refresh_from_db()
    assert acciones_inmediatas(op, s) == []
    assert acciones_inmediatas(escenario.actores["a"], s) == []
    assert solicitudes_atencion(op, filtrar_solicitudes_visibles(op)) == []

    # Titular informa un cobro posterior -> aparece en atención y bandeja para Cooperadora.
    c_post = cobro(
        escenario, s, importe="55.00", operacion="ATENCION-POST-285", confirmar=False
    )
    acciones_op = acciones_inmediatas(op, s)
    assert len(acciones_op) == 1
    assert "Revisar comprobante de cobro" in acciones_op[0].texto

    tarjetas = solicitudes_atencion(op, filtrar_solicitudes_visibles(op))
    assert [t["solicitud"].pk for t in tarjetas] == [s.pk]
    assert tarjetas[0]["accion"].etiqueta_fila == "Revisar respaldo"

    c_op = _cliente(escenario.usuarios["o"])
    lista_url = reverse("facturacion:lista")
    resp_atencion = c_op.get(lista_url, {"atencion": "1"})
    assert resp_atencion.status_code == 200
    assert resp_atencion.context["total_atencion"] == 1
    html_at = resp_atencion.content.decode()
    assert f'data-resumen="{s.pk}"' in html_at
    assert "Revisar respaldo" in html_at
    assert "Cerrada" in html_at

    # Filtrando por estado=CERRADA + atencion=1 mantiene la solicitud visible.
    resp_filtrada = c_op.get(lista_url, {"atencion": "1", "estado": "CERRADA"})
    assert [x.pk for x in resp_filtrada.context["pagina"]] == [s.pk]

    # En detalle, Cooperadora ve Acciones inmediatas y botones de revisión/verificación.
    detalle_op = c_op.get(reverse("facturacion:detalle", args=[s.pk])).content.decode()
    assert 'id="titulo-acciones"' in detalle_op
    assert "Revisar documento" in detalle_op
    assert "Verificar ingreso" in detalle_op

    # Para el titular, detalle muestra el mensaje de espera mientras está pendiente.
    c_tit = _cliente(escenario.usuarios["a"])
    detalle_tit = c_tit.get(reverse("facturacion:detalle", args=[s.pk])).content.decode()
    assert "Cooperadora está validando tus cobros" in detalle_tit

    # Al aceptar el respaldo documental, la acción sugerida pasa a Verificar ingreso.
    aceptar(escenario, c_post.documento)
    acciones_op = acciones_inmediatas(op, s)
    assert [a.texto for a in acciones_op] == ["Verificar ingreso"]
    tarjetas = solicitudes_atencion(op, filtrar_solicitudes_visibles(op))
    assert tarjetas[0]["accion"].texto == "Verificar ingreso"

    # Al confirmar el ingreso, sale de atención y confirmado/restante se actualizan en CERRADA.
    verificar_cobro(
        actor=op,
        numero=s.pk,
        cobro_id=c_post.pk,
        datos={"resultado": "CONFIRMADO", "motivo": "Cotejado"},
    )
    assert acciones_inmediatas(op, s) == []
    assert solicitudes_atencion(op, filtrar_solicitudes_visibles(op)) == []
    diag = diagnostico(s)
    assert diag["confirmado"] == Decimal("55.00")
    assert diag["restante"] == Decimal("45.25")
    s.refresh_from_db()
    assert s.estado == "CERRADA"


def test_migracion_0033_reversa_a_0032_y_reaplicacion(escenario, datos):
    _preparar_grupos_operador(escenario)
    s_32, _ = _solicitud_facturada(escenario, datos, importe_factura="100.25")
    executor = MigrationExecutor(connection)
    finales = executor.loader.graph.leaf_nodes()
    try:
        # 1) Bajar hasta 0032 (desaplicando 0034 y 0033).
        executor.migrate([("facturacion", "0032_cobro_automatico_declaracion")])
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT proname FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND proname = 'facturacion_bloquear_anulada'
                """
            )
            assert cur.fetchone() is None
            cur.execute("SELECT pg_get_functiondef('facturacion_validar_resolucion'::regproc)")
            def_res = cur.fetchone()[0]
            assert "confirmado<neto" in def_res
            assert "AND NOT sustituido" in def_res
            assert "AND documento_id IS NOT NULL" in def_res

        # En 0032, cerrar con saldo pendiente vuelve a estar bloqueado en SQL.
        with pytest.raises(IntegrityError, match="Resolucion con pendientes"), transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    "UPDATE facturacion_solicitudfacturacion "
                    "SET estado = 'CERRADA', version_concurrencia = 2 WHERE id = %s",
                    [s_32.pk],
                )

        # 2) Volver a aplicar hasta finales (0033 y 0034).
        MigrationExecutor(connection).migrate(finales)
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT proname FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND proname = 'facturacion_bloquear_anulada'
                """
            )
            assert cur.fetchone() == ("facturacion_bloquear_anulada",)

        # En 0033, cerrar s_32 con saldo pendiente y registrar cobro posterior funciona.
        resolver(escenario, s_32, "cerrar")
        s_32.refresh_from_db()
        assert s_32.estado == "CERRADA"
        c_post = cobro(escenario, s_32, importe="100.25", operacion="MIG-0033-POST", confirmar=True)
        assert c_post.resultado == "CONFIRMADO"
        assert diagnostico(s_32)["restante"] == Decimal("0.00")
    finally:
        MigrationExecutor(connection).migrate(finales)


def _lanzar_navegador(p: Any) -> Any:
    exe = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", "").strip()
    if exe:
        return p.chromium.launch(executable_path=exe, headless=True)
    for kwargs in (
        {"headless": True},
        {"channel": "chrome", "headless": True},
        {"channel": "msedge", "headless": True},
    ):
        try:
            return p.chromium.launch(**kwargs)
        except Exception:
            continue
    return p.chromium.launch(headless=True)


def test_browser_285_cierre_con_advertencia_y_cobro_posterior_viewports_teclado_y_sin_js(
    escenario, datos, live_server, tmp_path
):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    _preparar_grupos_operador(escenario)

    s_js, _ = _solicitud_facturada(escenario, datos, importe_factura="100.25")
    s_nojs, _ = _solicitud_facturada(escenario, datos, importe_factura="200.00")

    c_op = _cliente(escenario.usuarios["o"])
    c_tit = _cliente(escenario.usuarios["a"])
    cookie_op = c_op.cookies["sessionid"].value
    cookie_tit = c_tit.cookies["sessionid"].value
    host = live_server.url.split("://")[1].split(":")[0]

    pdf_1 = tmp_path / "cobro_post_js.pdf"
    pdf_1.write_bytes(b"%PDF-1.7\nCobro post JS 285\n%%EOF")
    pdf_2 = tmp_path / "cobro_post_nojs.pdf"
    pdf_2.write_bytes(b"%PDF-1.7\nCobro post sin JS 285\n%%EOF")

    url_det_js = f"{live_server.url}{reverse('facturacion:detalle', args=[s_js.pk])}"
    url_det_nojs = f"{live_server.url}{reverse('facturacion:detalle', args=[s_nojs.pk])}"
    url_lista_atencion = f"{live_server.url}{reverse('facturacion:lista')}?atencion=1"

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1) Escritorio 1280x800 + teclado: advertencia de saldo y cierre sin bloquear.
            ctx_op_d = browser.new_context(viewport={"width": 1280, "height": 800})
            ctx_op_d.add_cookies(
                [{"name": "sessionid", "value": cookie_op, "domain": host, "path": "/"}]
            )
            page = ctx_op_d.new_page()
            page.goto(url_det_js, wait_until="networkidle")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

            aviso = page.locator("#resolucion .message-warning")
            assert aviso.is_visible()
            assert "$ 100,25" in aviso.inner_text()

            # Abrir desplegable de cierre con teclado (focus + Enter) y confirmar cierre.
            summary_cerrar = page.locator("#resolucion details summary").first
            summary_cerrar.focus()
            page.keyboard.press("Enter")
            btn_confirmar = page.locator('#resolucion button[value="cerrar"]')
            assert btn_confirmar.is_visible()
            assert 31 <= btn_confirmar.bounding_box()["height"] <= 40
            btn_confirmar.focus()
            with page.expect_navigation(wait_until="networkidle"):
                page.keyboard.press("Enter")
            assert "Cerrada" in page.locator(".fac-statuses").inner_text()

            # 2) Móvil 390x844 (titular): detalle cerrado con botón >=44px y 0 overflow.
            ctx_tit_m = browser.new_context(viewport={"width": 390, "height": 844})
            ctx_tit_m.add_cookies(
                [{"name": "sessionid", "value": cookie_tit, "domain": host, "path": "/"}]
            )
            page_m = ctx_tit_m.new_page()
            page_m.goto(url_det_js, wait_until="networkidle")
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            btn_cobro_m = page_m.locator('#cobros-externos a:has-text("Informar cobro o anticipo")')
            assert btn_cobro_m.is_visible()
            assert btn_cobro_m.bounding_box()["height"] >= 44

            btn_cobro_m.click()
            page_m.wait_for_load_state("networkidle")
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page_m.select_option("#id_medio", "BNA_COMUN")
            page_m.fill("#id_numero_operacion", "BRW-285-JS")
            page_m.fill("#id_fecha_operacion", "2026-10-23")
            page_m.fill("#id_importe", "60,25")
            page_m.set_input_files("#id_archivo", str(pdf_1))
            page_m.locator('button[type="submit"]:has-text("Registrar cobro")').click()
            page_m.wait_for_load_state("networkidle")
            assert "Cerrada" in page_m.locator(".fac-statuses").inner_text()
            assert "BRW-285-JS" in page_m.locator("#cobros-externos").inner_text()
            ctx_tit_m.close()

            # 3) Escritorio 1280x800 (Cooperadora): bandeja atención muestra cerrada pendiente,
            # revisa respaldo y confirma ingreso manteniendo CERRADA.
            page.goto(url_lista_atencion, wait_until="networkidle")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            fila = page.locator(f'tr[data-resumen="{s_js.pk}"]')
            assert fila.is_visible()
            assert "Cerrada" in fila.inner_text()
            fila.locator('a:has-text("Revisar respaldo")').click()
            page.wait_for_load_state("networkidle")
            page.select_option("#id_resultado", "ACEPTADO")
            page.locator('button[type="submit"]:has-text("Registrar revisión")').click()
            page.wait_for_load_state("networkidle")

            page.goto(url_det_js, wait_until="networkidle")
            page.locator('#cobros-externos a:has-text("Verificar ingreso")').click()
            page.wait_for_load_state("networkidle")
            page.select_option("#id_resultado", "CONFIRMADO")
            page.fill("#id_motivo", "Confirmado en navegador")
            page.locator('button[type="submit"]:has-text("Guardar verificación")').click()
            page.wait_for_load_state("networkidle")
            assert "Cerrada" in page.locator(".fac-statuses").inner_text()
            estado_cobro = page.locator(".fd-balance").inner_text()
            assert "$ 60,25" in estado_cobro
            assert "$ 40,00" in estado_cobro
            ctx_op_d.close()

            # 4) Sin JS: cierre con advertencia de saldo y cobro posterior + revisión.
            ctx_nojs_op = browser.new_context(
                viewport={"width": 1280, "height": 800}, java_script_enabled=False
            )
            ctx_nojs_op.add_cookies(
                [{"name": "sessionid", "value": cookie_op, "domain": host, "path": "/"}]
            )
            page_n = ctx_nojs_op.new_page()
            page_n.goto(url_det_nojs, wait_until="domcontentloaded")
            assert page_n.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert "$ 200,00" in page_n.locator("#resolucion .message-warning").inner_text()
            page_n.locator("#resolucion details summary").first.click()
            page_n.locator('#resolucion button[value="cerrar"]').click()
            page_n.wait_for_load_state("domcontentloaded")
            assert "Cerrada" in page_n.locator(".fac-statuses").inner_text()

            # Cobro posterior sin JS desde Cooperadora y confirmación en dos pasos sin JS.
            page_n.locator('#cobros-externos a:has-text("Informar cobro o anticipo")').click()
            page_n.wait_for_load_state("domcontentloaded")
            page_n.select_option("#id_medio", "NBCH")
            page_n.fill("#id_numero_operacion", "BRW-285-NOJS")
            page_n.fill("#id_fecha_operacion", "2026-10-24")
            page_n.fill("#id_importe", "200,00")
            page_n.set_input_files("#id_archivo", str(pdf_2))
            page_n.locator('button[type="submit"]:has-text("Registrar cobro")').click()
            page_n.wait_for_load_state("domcontentloaded")
            assert "Cerrada" in page_n.locator(".fac-statuses").inner_text()

            page_n.locator('#cobros-externos a:has-text("Revisar documento")').click()
            page_n.wait_for_load_state("domcontentloaded")
            page_n.select_option("#id_resultado", "ACEPTADO")
            page_n.locator('button[type="submit"]:has-text("Registrar revisión")').click()
            page_n.wait_for_load_state("domcontentloaded")

            page_n.goto(url_det_nojs, wait_until="domcontentloaded")
            page_n.locator('#cobros-externos a:has-text("Verificar ingreso")').click()
            page_n.wait_for_load_state("domcontentloaded")
            page_n.select_option("#id_resultado", "CONFIRMADO")
            page_n.locator('button[type="submit"]:has-text("Guardar verificación")').click()
            page_n.wait_for_load_state("domcontentloaded")
            assert "Cerrada" in page_n.locator(".fac-statuses").inner_text()
            balance_nojs = page_n.locator(".fd-balance").inner_text()
            assert "$ 200,00" in balance_nojs
            assert "$ 0,00" in balance_nojs
            ctx_nojs_op.close()
        finally:
            browser.close()
