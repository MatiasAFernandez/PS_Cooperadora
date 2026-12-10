"""Pruebas de pulido UX/UI de detalle de gasto y formularios de pago (Issue #159)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from documentos.models import Documento
from documentos.revision import revisar
from documentos.services import incorporar
from gastos.datos_transferencia import registrar_revision_datos_transferencia
from gastos.models import (
    CierreGasto,
    EstadoSolicitud,
    EventoPagoExterno,
    PagoExterno,
    PagoExternoCambio,
)
from identidad.services import Actor
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db


def _pdf_sintetico(nombre: str = "respaldo-159.pdf") -> SimpleUploadedFile:
    return SimpleUploadedFile(
        nombre,
        b"%PDF-1.7\nDocumento sintetico Issue 159\n%%EOF",
        "application/pdf",
    )


def _grupos(usuario: Any, *nombres: str) -> None:
    for nombre in nombres:
        usuario.groups.add(Group.objects.get_or_create(name=nombre)[0])


def _datos_transferencia_sinteticos(titular: str = "Proveedor Sintético SRL") -> dict[str, str]:
    return {
        "titular_nombre": titular,
        "identificacion": "30712345678",
        "cbu_alias": "PROVEEDOR.DEMO.UTN",
        "correo_comprobante": "pagos@proveedor.test",
        "centro_costo": "Laboratorio General",
    }


def _preparar_gasto_completo(
    *,
    solicitante: Any,
    operador: Any,
    concepto: str,
    huella: str,
    cerrar: bool = False,
    con_cambio_pago: bool = True,
) -> dict[str, Any]:
    gasto = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto=concepto,
        estado=EstadoSolicitud.ACEPTADA,
    )
    actor_sol = Actor(
        subject_id=solicitante.pk,
        capabilities=frozenset(
            {
                "gastos.presentar",
                "gastos.consultar_propias",
                "documentos.incorporar",
            }
        ),
    )
    actor_op = Actor(
        subject_id=operador.pk,
        capabilities=frozenset(
            {
                "gastos.consultar_todas",
                "gastos.registrar_pago",
                "documentos.incorporar",
                "documentos.consultar_metadatos",
                "documentos.ver_metadatos",
                "documentos.revisar",
            }
        ),
    )
    registrar_revision_datos_transferencia(
        actor=actor_sol,
        solicitud_id=gasto.pk,
        datos=_datos_transferencia_sinteticos("Cuenta Inicial SRL"),
    )
    registrar_revision_datos_transferencia(
        actor=actor_sol,
        solicitud_id=gasto.pk,
        datos=_datos_transferencia_sinteticos("Cuenta Actualizada SRL"),
    )

    doc_f = incorporar(
        actor=actor_op,
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf_sintetico(f"factura-{huella}.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
    )
    rev_f = revisar(
        actor=actor_op,
        documento_id=doc_f.pk,
        resultado="ACEPTADO",
        motivo="",
        revision_esperada=0,
    )
    doc_p = incorporar(
        actor=actor_op,
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf_sintetico(f"banco-{huella}.pdf"),
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
    )
    rev_p = revisar(
        actor=actor_op,
        documento_id=doc_p.pk,
        resultado="ACEPTADO",
        motivo="",
        revision_esperada=0,
    )
    pago = PagoExterno.objects.create(
        solicitud=gasto,
        monto_bruto=Decimal("120000.00"),
        monto_retencion_atp=Decimal("4200.00"),
        importe=Decimal("115800.00"),
        referencia_documental=str(doc_f.referencia_version),
        comprobante_bancario=doc_p,
        fecha_pago=date(2026, 11, 20),
        huella_idempotencia=huella,
    )
    EventoPagoExterno.objects.create(pago=pago, actor=operador)
    if con_cambio_pago:
        PagoExternoCambio.objects.create(
            pago=pago,
            numero_version=2,
            tipo=PagoExternoCambio.Tipo.RECTIFICACION,
            actor=operador,
            motivo="Ajuste sintético de referencia bancaria",
            datos_antes={
                "fecha_pago": "2026-11-20",
                "monto_bruto": "120000.00",
                "monto_retencion_atp": "4200.00",
                "importe": "115800.00",
                "referencia_externa": "REF-1",
                "referencia_atp": "",
            },
            datos_despues={
                "fecha_pago": "2026-11-20",
                "monto_bruto": "120000.00",
                "monto_retencion_atp": "4200.00",
                "importe": "115800.00",
                "referencia_externa": "REF-2",
                "referencia_atp": "",
            },
        )
    cierre = None
    if cerrar:
        doc_atp = incorporar(
            actor=actor_op,
            referencia=f"gastos:{gasto.pk}",
            archivo=_pdf_sintetico(f"atp-{huella}.pdf"),
            tipo=Documento.Tipo.CONSTANCIA_RETENCION_ATP,
            procedencia=Documento.Procedencia.EXTERNO_ATP,
        )
        rev_atp = revisar(
            actor=actor_op,
            documento_id=doc_atp.pk,
            resultado="ACEPTADO",
            motivo="",
            revision_esperada=0,
        )
        pago.constancia_atp = doc_atp
        pago.save(update_fields=["constancia_atp"])
        cierre = CierreGasto.objects.create(
            solicitud=gasto,
            actor=operador,
            observacion="Cierre verificado en test 159",
            pago_version=pago.version,
            documento_fiscal=doc_f,
            revision_fiscal=rev_f,
            documento_comprobante_pago=doc_p,
            revision_comprobante_pago=rev_p,
            documento_constancia_atp=doc_atp,
            revision_constancia_atp=rev_atp,
        )
    return {
        "gasto": gasto,
        "pago": pago,
        "doc_f": doc_f,
        "doc_p": doc_p,
        "cierre": cierre,
    }


def test_formularios_pago_usan_selector_compartido_card_y_error_summary(
    create_actor: Any,
    settings: Any,
) -> None:
    """Los tres formularios de pago migran a selector_comprobante, .card y .form-error-summary."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = "documentos.c01.ProveedorDocumentalGastos"
    solicitante, _ = create_actor("sol_pay_159", ["gastos.presentar"])
    operador, _ = create_actor("op_pay_159", ["gastos.decidir"])
    operador.first_name = "Clara"
    operador.last_name = "Tesorera"
    operador.save(update_fields=["first_name", "last_name"])
    _grupos(
        operador,
        "gastos_pago",
        "documentos_aporte",
        "documentos_metadatos",
        "documentos_descarga",
    )

    # 1. Alta de pago: comprobante y ATP con selector compartido y calculadora intacta
    gasto_alta = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto="Alta de pago 159",
        estado=EstadoSolicitud.ACEPTADA,
    )
    client = Client()
    client.force_login(operador)
    resp_alta = client.get(reverse("gastos:pagar", kwargs={"pk": gasto_alta.pk}))
    assert resp_alta.status_code == 200
    html_alta = resp_alta.content.decode("utf-8")
    assert 'id="rp-banco-selector"' in html_alta
    assert 'id="rp-atp-selector"' in html_alta
    assert 'data-formatos="pdf-imagen"' in html_alta
    assert 'data-formatos="pdf"' in html_alta
    assert 'class="form-error-summary rp-error-summary"' in html_alta
    assert 'class="card rp-section"' in html_alta
    assert 'id="rp-porcentaje"' in html_alta
    assert "rp-dropzone" not in html_alta
    assert "rp-file-card" not in html_alta
    assert 'type="file"' in html_alta

    # 2. Incorporar constancia ATP: selector compartido + visor modal
    caso_pago = _preparar_gasto_completo(
        solicitante=solicitante,
        operador=operador,
        concepto="Pago con ATP pendiente 159",
        huella="huella-159-atp-pend",
        cerrar=False,
    )
    resp_atp = client.get(reverse("gastos:pago_atp", kwargs={"pk": caso_pago["gasto"].pk}))
    assert resp_atp.status_code == 200
    html_atp = resp_atp.content.decode("utf-8")
    assert 'id="rp-atp-selector"' in html_atp
    assert 'data-formatos="pdf"' in html_atp
    assert 'id="visor-documento-dialogo"' in html_atp
    assert "selector_comprobante.css" in html_atp
    assert "visor_documentos.css" in html_atp
    assert "visor_documentos.js" in html_atp
    assert "selector_comprobante.js" in html_atp
    assert 'class="form-error-summary rp-error-summary"' in html_atp
    assert 'class="card rp-section"' in html_atp
    assert "rp-dropzone" not in html_atp
    assert "rp-file-card" not in html_atp

    # 3. Rectificación: selector compartido opcional, visor incondicional y actor visible
    resp_rect = client.get(
        reverse("gastos:pago_rectificar", kwargs={"pk": caso_pago["gasto"].pk})
    )
    assert resp_rect.status_code == 200
    html_rect = resp_rect.content.decode("utf-8")
    assert 'id="rp-banco-selector"' in html_rect
    assert 'data-formatos="pdf-imagen"' in html_rect
    assert 'id="visor-documento-dialogo"' in html_rect
    assert "selector_comprobante.css" in html_rect
    assert "selector_comprobante.js" in html_rect
    assert 'class="form-error-summary rp-error-summary"' in html_rect
    assert 'class="card rp-section"' in html_rect
    assert "rp-dropzone" not in html_rect
    assert "rp-file-card" not in html_rect
    assert "Clara Tesorera" in html_rect
    assert "Usuario #" not in html_rect

    # Incluso en un pago histórico sin comprobante previo, el visor modal sigue presente
    caso_pago["pago"].comprobante_bancario = None
    caso_pago["pago"].save(update_fields=["comprobante_bancario"])
    resp_rect_legado = client.get(
        reverse("gastos:pago_rectificar", kwargs={"pk": caso_pago["gasto"].pk})
    )
    assert resp_rect_legado.status_code == 200
    html_legado = resp_rect_legado.content.decode("utf-8")
    assert 'id="visor-documento-dialogo"' in html_legado
    assert "visor_documentos.js" in html_legado
    assert "selector_comprobante.js" in html_legado


def test_detalle_gasto_respaldo_comercial_foco_kv_list_y_filas_unificadas(
    create_actor: Any,
    settings: Any,
) -> None:
    """Detalle usa Respaldo comercial, tabindex=-1, kv-list en pago y Ver revisión unificado."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = "documentos.c01.ProveedorDocumentalGastos"
    solicitante, _ = create_actor("sol_det_159", ["gastos.presentar"])
    operador, _ = create_actor("op_det_159", ["gastos.decidir"])
    operador.first_name = "Martín"
    operador.last_name = "Operador"
    operador.save(update_fields=["first_name", "last_name"])
    _grupos(
        operador,
        "gastos_pago",
        "documentos_aporte",
        "documentos_metadatos",
        "documentos_descarga",
    )

    caso_abierto = _preparar_gasto_completo(
        solicitante=solicitante,
        operador=operador,
        concepto="Compra abierta 159",
        huella="huella-159-abierta",
        cerrar=False,
    )
    client = Client()
    client.force_login(operador)
    resp_abierto = client.get(
        reverse("gastos:detalle", kwargs={"pk": caso_abierto["gasto"].pk})
    )
    assert resp_abierto.status_code == 200
    html_abierto = resp_abierto.content.decode("utf-8")
    assert 'id="respaldo-documental" class="sd-card" tabindex="-1"' in html_abierto
    assert (
        '<h2 id="respaldo-documental-heading" class="sd-h2">Respaldo comercial</h2>'
        in html_abierto
    )
    assert (
        "Presupuesto, factura o ticket comercial del gasto. El comprobante bancario "
        "y la constancia ATP se registran en Pago externo."
    ) in html_abierto
    assert "+ Cargar respaldo comercial</summary>" in html_abierto
    assert '<dl class="kv-list sd-kv sd-pago-kv">' in html_abierto
    assert "sd-table" not in html_abierto
    assert "Usuario #" not in html_abierto
    assert "Martín Operador" in html_abierto

    # Caso cerrado: Cierre administrativo usa filas .sd-row + botón .btn.btn-secondary.btn-row
    caso_cerrado = _preparar_gasto_completo(
        solicitante=solicitante,
        operador=operador,
        concepto="Compra cerrada 159",
        huella="huella-159-cerrada",
        cerrar=True,
    )
    resp_cerrado = client.get(
        reverse("gastos:detalle", kwargs={"pk": caso_cerrado["gasto"].pk})
    )
    assert resp_cerrado.status_code == 200
    html_cerrado = resp_cerrado.content.decode("utf-8")
    assert "· <a " not in html_cerrado
    assert 'class="btn btn-secondary btn-row"' in html_cerrado
    assert "Ver revisión" in html_cerrado
    assert "Usuario #" not in html_cerrado
    assert "Martín Operador" in html_cerrado


def test_privacidad_actores_por_rol_sin_fugar_identidad_interna_al_solicitante(
    create_actor: Any,
    settings: Any,
) -> None:
    """D-5: el solicitante ve Titular/Cooperadora y nunca nombres de internos ni Usuario #."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = "documentos.c01.ProveedorDocumentalGastos"
    solicitante, _ = create_actor("sol_priv_159", ["gastos.presentar"])
    solicitante.first_name = "Sofía"
    solicitante.last_name = "Requirente"
    solicitante.save(update_fields=["first_name", "last_name"])

    operador, _ = create_actor("op_interno_secreto_159", ["gastos.decidir"])
    operador.first_name = "Esteban"
    operador.last_name = "InternoConfidencial"
    operador.save(update_fields=["first_name", "last_name"])
    _grupos(
        operador,
        "gastos_pago",
        "documentos_aporte",
        "documentos_metadatos",
    )

    caso = _preparar_gasto_completo(
        solicitante=solicitante,
        operador=operador,
        concepto="Privacidad actores 159",
        huella="huella-159-privacidad",
        cerrar=True,
    )

    # Solicitante en detalle de gasto cerrado
    client_sol = Client()
    client_sol.force_login(solicitante)
    resp_sol = client_sol.get(reverse("gastos:detalle", kwargs={"pk": caso["gasto"].pk}))
    assert resp_sol.status_code == 200
    html_sol = resp_sol.content.decode("utf-8")
    assert "Usuario #" not in html_sol
    assert "Esteban" not in html_sol
    assert "InternoConfidencial" not in html_sol
    assert "op_interno_secreto_159" not in html_sol
    assert "Cooperadora" in html_sol
    assert "Titular" in html_sol

    # Solicitante en /datos-transferencia/ (gasto sin pago, con 2 revisiones)
    gasto_sin_pago = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto="Transferencia historial 159",
        estado=EstadoSolicitud.PRESENTADA,
    )
    actor_sol = Actor(
        subject_id=solicitante.pk,
        capabilities=frozenset({"gastos.presentar", "gastos.consultar_propias"}),
    )
    registrar_revision_datos_transferencia(
        actor=actor_sol,
        solicitud_id=gasto_sin_pago.pk,
        datos=_datos_transferencia_sinteticos("Cuenta 1"),
    )
    registrar_revision_datos_transferencia(
        actor=actor_sol,
        solicitud_id=gasto_sin_pago.pk,
        datos=_datos_transferencia_sinteticos("Cuenta 2"),
    )
    url_tr = reverse("gastos:datos-transferencia", kwargs={"pk": gasto_sin_pago.pk})
    resp_tr_redir = client_sol.get(url_tr)
    assert resp_tr_redir.status_code == 302
    assert resp_tr_redir.url == (
        f"{reverse('gastos:detalle', kwargs={'pk': gasto_sin_pago.pk})}"
        "?abrir=transferencia#datos-transferencia"
    )
    resp_tr = client_sol.get(url_tr, follow=True)
    assert resp_tr.status_code == 200
    html_tr = resp_tr.content.decode("utf-8")
    assert "Usuario #" not in html_tr
    assert "<strong>Revisión 1</strong> — Titular —" in html_tr

    # Operador interno ve nombres reales en el mismo detalle
    client_op = Client()
    client_op.force_login(operador)
    resp_op = client_op.get(reverse("gastos:detalle", kwargs={"pk": caso["gasto"].pk}))
    assert resp_op.status_code == 200
    html_op = resp_op.content.decode("utf-8")
    assert "Usuario #" not in html_op
    assert "Esteban InternoConfidencial" in html_op
    assert "Sofía Requirente" in html_op


def test_preservacion_parametro_bandeja_al_subir_y_reemplazar_respaldo(
    create_actor: Any,
    settings: Any,
    tmp_path: Any,
) -> None:
    """?bandeja= se preserva al cargar o reemplazar respaldos (inline y dedicado, éxito y error)."""
    settings.DOCUMENTOS_STORAGE_ROOT = str(tmp_path)
    solicitante, _ = create_actor("sol_bandeja_159", ["gastos.presentar"])
    _grupos(solicitante, "documentos_aporte")

    gasto = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto="Preservación bandeja 159",
        estado=EstadoSolicitud.PRESENTADA,
    )
    bandeja = "atencion=1&estado=presentada"
    bandeja_html = "atencion=1&amp;estado=presentada"
    bandeja_qs = urlencode({"bandeja": bandeja})

    client = Client()
    client.force_login(solicitante)

    # 1. GET detalle con ?bandeja=
    url_detalle_con_bandeja = (
        f"{reverse('gastos:detalle', kwargs={'pk': gasto.pk})}?{bandeja_qs}"
    )
    resp_det = client.get(url_detalle_con_bandeja)
    assert resp_det.status_code == 200
    html_det = resp_det.content.decode("utf-8")
    assert f'href="{reverse("gastos:lista")}?{bandeja_html}"' in html_det
    assert f'name="bandeja" value="{bandeja_html}"' in html_det
    url_doc = reverse("gastos:documentos", kwargs={"pk": gasto.pk})
    assert f'action="{url_doc}?{bandeja_qs}#cargar-respaldo"' in html_det
    assert "%26amp%3B" not in html_det

    # 2. POST inline con error 400 conserva ?bandeja= en el retorno al listado
    resp_err = client.post(
        f"{url_doc}?{bandeja_qs}",
        {
            "origen_aporte": "detalle",
            "bandeja": bandeja,
            "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
            "procedencia": Documento.Procedencia.SOLICITANTE,
            "reemplaza_id": "",
        },
    )
    assert resp_err.status_code == 400
    html_err = resp_err.content.decode("utf-8")
    assert f'href="{reverse("gastos:lista")}?{bandeja_html}"' in html_err
    assert f'name="bandeja" value="{bandeja_html}"' in html_err

    # 3. POST inline exitoso redirige al detalle conservando ?bandeja= y #respaldo-documental
    resp_ok_inline = client.post(
        f"{url_doc}?{bandeja_qs}",
        {
            "origen_aporte": "detalle",
            "bandeja": bandeja,
            "archivo": _pdf_sintetico("respaldo-inline.pdf"),
            "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
            "procedencia": Documento.Procedencia.SOLICITANTE,
            "reemplaza_id": "",
        },
    )
    assert resp_ok_inline.status_code == 302
    assert resp_ok_inline.url == f"{url_detalle_con_bandeja}#respaldo-documental"

    # 4. Al observarse el respaldo, el enlace «Reemplazar» del titular conserva ?bandeja=
    doc_inicial = Documento.objects.get(solicitud_gasto=gasto)
    operador_rev, _ = create_actor("op_rev_bandeja_159", ["gastos.decidir"])
    actor_rev = Actor(
        subject_id=operador_rev.pk,
        capabilities=frozenset(
            {
                "gastos.consultar_todas",
                "documentos.consultar_metadatos",
                "documentos.revisar",
            }
        ),
    )
    revisar(
        actor=actor_rev,
        documento_id=doc_inicial.pk,
        resultado="OBSERVADO",
        motivo="Comprobante incompleto",
        revision_esperada=0,
    )
    resp_det_obs = client.get(url_detalle_con_bandeja)
    assert resp_det_obs.status_code == 200
    html_det_obs = resp_det_obs.content.decode("utf-8")
    assert (
        f'href="{reverse("gastos:detalle", kwargs={"pk": gasto.pk})}'
        f'?reemplaza={doc_inicial.pk}&amp;{bandeja_qs}#cargar-respaldo"'
    ) in html_det_obs

    # 5. GET /documentos/?bandeja= redirige al detalle conservando ?bandeja= y abre respaldo
    resp_doc_redir = client.get(f"{url_doc}?{bandeja_qs}")
    assert resp_doc_redir.status_code == 302
    assert resp_doc_redir.url == (
        f"{reverse('gastos:detalle', kwargs={'pk': gasto.pk})}"
        f"?abrir=respaldo&{bandeja_qs}#cargar-respaldo"
    )
    resp_doc_get = client.get(f"{url_doc}?{bandeja_qs}", follow=True)
    assert resp_doc_get.status_code == 200
    html_doc_get = resp_doc_get.content.decode("utf-8")
    assert f'href="{reverse("gastos:lista")}?{bandeja_html}"' in html_doc_get
    assert f'name="bandeja" value="{bandeja_html}"' in html_doc_get
    resp_cancelar = client.get(f"{url_doc}?cancelar=1&{bandeja_qs}")
    assert resp_cancelar.status_code == 302
    assert resp_cancelar.url == f"{url_detalle_con_bandeja}#cargar-respaldo-titulo"

    # 6. POST desde /documentos/ reemplaza y vuelve al detalle conservando ?bandeja=
    resp_ok_dedicado = client.post(
        f"{url_doc}?{bandeja_qs}",
        {
            "bandeja": bandeja,
            "archivo": _pdf_sintetico("respaldo-v2.pdf"),
            "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
            "procedencia": Documento.Procedencia.SOLICITANTE,
            "reemplaza_id": str(doc_inicial.pk),
        },
    )
    assert resp_ok_dedicado.status_code == 302
    assert resp_ok_dedicado.url == url_detalle_con_bandeja
