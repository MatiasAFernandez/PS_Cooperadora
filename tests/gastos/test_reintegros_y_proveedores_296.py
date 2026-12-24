"""Pruebas integrales Issue #296 (M2 · 5.3 Reintegros + 5.5 / G04 Catálogo sólo compra directa)."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from documentos.models import Documento
from documentos.services import incorporar
from gastos.contracts import DocumentoVerificado, OpcionDocumental
from gastos.datos_transferencia import (
    CAMPOS_BANCARIOS_TRANSFERENCIA,
    DatosTransferenciaInvalidInputError,
    puede_ver_bancarios_revision,
    registrar_revision_datos_transferencia,
)
from gastos.models import (
    EstadoSolicitud,
    PagoExterno,
    ProveedorFrecuente,
    RevisionDatosTransferencia,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.payments import (
    PaymentInvalidExpenseStateError,
    registrar_pago_externo,
)
from gastos.services import (
    InvalidSubsanacionInputError,
    corregir_solicitud_gasto,
    crear_solicitud_gasto,
    decide_expense,
    evaluar_evidencia_reenvio_observada,
)
from identidad.services import Actor, actor_para_usuario
from tests.gastos.conftest import FakeDocumentVerificationPort
from tests.soporte_gastos import asegurar_centro_costo_activo, crear_gasto_sintetico
from tests.soporte_pagos import pdf_comprobante

DATOS_BENEFICIARIO_DISTINTO = {
    "titular_nombre": "María Beneficiaria Sintética",
    "identificacion": "27-30999888-4",
    "cbu_alias": "maria.beneficiaria.296",
    "correo_comprobante": "beneficiaria.296@ejemplo.test",
}


def _con_grupos(user: Any, *grupos: str) -> Actor:
    for nombre in grupos:
        user.groups.add(Group.objects.get_or_create(name=nombre)[0])
    actor = actor_para_usuario(user)
    assert actor is not None
    return actor


def _archivos_en_disco(raiz: Path) -> list[Path]:
    if not raiz.exists():
        return []
    return [p for p in raiz.rglob("*") if p.is_file()]


# ---------------------------------------------------------------------------
# 5.3 — Reintegros completos y beneficiario distinto en alta
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_reintegro_alta_exige_transferencia_completa_en_http_y_servicio(
    create_actor: Any,
    auth_client: Any,
    settings: Any,
) -> None:
    """Reintegro sin transferencia (o parcial) falla con 400/ValidationError sin crear nada."""
    user, _ = create_actor(
        "sol_296_reint_req", ["gastos.presentar", "gastos.consultar_propias"]
    )
    actor = _con_grupos(user, "documentos_aporte")
    centro = asegurar_centro_costo_activo()
    client = auth_client(user, actor)
    url = reverse("gastos:presentar")

    # 1. HTTP POST sin datos de transferencia (aun con factura válida) -> 400 + bloque abierto
    resp_vacio = client.post(
        url,
        {
            "concepto": "Reintegro sin datos bancarios",
            "monto_estimado": "14500,00",
            "tipo_flujo": TipoFlujoGasto.REINTEGRO,
            "centro_costo": str(centro.pk),
            "respaldo_archivo": pdf_comprobante("factura-reintegro-296.pdf"),
        },
    )
    assert resp_vacio.status_code == 400
    for campo in CAMPOS_BANCARIOS_TRANSFERENCIA:
        assert campo in resp_vacio.context["datos_form"].errors
    html_vacio = resp_vacio.content.decode("utf-8")
    assert 'id="ns-transfer-details"' in html_vacio
    assert "(Obligatorios)" in html_vacio
    assert "Reintegro sin datos bancarios" in html_vacio
    assert SolicitudGasto.objects.count() == 0
    assert Documento.objects.count() == 0
    assert _archivos_en_disco(Path(settings.DOCUMENT_STORAGE_ROOT)) == []

    # 2. HTTP POST con datos parciales -> 400 señalando el campo faltante
    parcial = {
        k: v for k, v in DATOS_BENEFICIARIO_DISTINTO.items() if k != "cbu_alias"
    }
    resp_parcial = client.post(
        url,
        {
            "concepto": "Reintegro con transferencia parcial",
            "monto_estimado": "14500,00",
            "tipo_flujo": TipoFlujoGasto.REINTEGRO,
            "centro_costo": str(centro.pk),
            "respaldo_archivo": pdf_comprobante("factura-parcial-296.pdf"),
            **parcial,
        },
    )
    assert resp_parcial.status_code == 400
    assert "cbu_alias" in resp_parcial.context["datos_form"].errors
    assert SolicitudGasto.objects.count() == 0

    # 3. Servicio directo sin transferencia -> ValidationError por campo
    with pytest.raises(ValidationError) as exc_vacio:
        crear_solicitud_gasto(
            actor=actor,
            concepto="Reintegro servicio sin transferencia",
            monto_estimado=Decimal("14500.00"),
            tipo_flujo=TipoFlujoGasto.REINTEGRO,
            centro_costo=centro,
            respaldo_archivo=pdf_comprobante("factura-srv-296.pdf"),
        )
    for campo in CAMPOS_BANCARIOS_TRANSFERENCIA:
        assert campo in exc_vacio.value.message_dict

    # 4. Servicio directo con transferencia parcial -> ValidationError
    with pytest.raises(ValidationError) as exc_parcial:
        crear_solicitud_gasto(
            actor=actor,
            concepto="Reintegro servicio parcial",
            monto_estimado=Decimal("14500.00"),
            tipo_flujo=TipoFlujoGasto.REINTEGRO,
            centro_costo=centro,
            datos_transferencia=parcial,
            respaldo_archivo=pdf_comprobante("factura-srv-parcial-296.pdf"),
        )
    assert "cbu_alias" in exc_parcial.value.message_dict
    assert SolicitudGasto.objects.count() == 0
    assert _archivos_en_disco(Path(settings.DOCUMENT_STORAGE_ROOT)) == []


@pytest.mark.django_db(transaction=True)
def test_reintegro_completo_con_beneficiario_distinto_conserva_titularidad_en_solicitante(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """Reintegro con factura + transferencia de beneficiario distinto conserva solicitante."""
    user, _ = create_actor(
        "sol_296_benef", ["gastos.presentar", "gastos.consultar_propias"]
    )
    user.first_name = "Carlos"
    user.last_name = "Solicitante"
    user.save(update_fields=["first_name", "last_name"])
    actor = _con_grupos(user, "documentos_aporte")
    centro = asegurar_centro_costo_activo()
    client = auth_client(user, actor)

    resp = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Reintegro pasajes con beneficiario distinto",
            "monto_estimado": "28400,50",
            "tipo_flujo": TipoFlujoGasto.REINTEGRO,
            "centro_costo": str(centro.pk),
            "respaldo_archivo": pdf_comprobante("factura-benef-296.pdf"),
            **DATOS_BENEFICIARIO_DISTINTO,
        },
    )
    assert resp.status_code == 302
    solicitud = SolicitudGasto.objects.get(
        concepto="Reintegro pasajes con beneficiario distinto"
    )
    assert solicitud.tipo_flujo == TipoFlujoGasto.REINTEGRO
    assert solicitud.solicitante_id == user.pk
    assert solicitud.tramite_base.solicitante_actor_id == str(user.pk)

    rev = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=1)
    assert rev.titular_nombre == DATOS_BENEFICIARIO_DISTINTO["titular_nombre"]
    assert rev.identificacion == DATOS_BENEFICIARIO_DISTINTO["identificacion"]
    assert rev.cbu_alias == DATOS_BENEFICIARIO_DISTINTO["cbu_alias"]
    assert rev.correo_comprobante == DATOS_BENEFICIARIO_DISTINTO["correo_comprobante"]
    assert rev.centro_costo == centro.nombre
    assert rev.origen_proveedor_frecuente is False
    assert Documento.objects.filter(
        solicitud_gasto=solicitud, tipo=Documento.Tipo.FACTURA_PROVEEDOR
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_reintegro_rechaza_proveedor_frecuente_y_compra_directa_admite_incompleta(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """Reintegro rechaza proveedor frecuente en alta, detalle y vista dedicada; CD es opcional."""
    user, _ = create_actor(
        "sol_296_prov_rej", ["gastos.presentar", "gastos.consultar_propias"]
    )
    actor = _con_grupos(user, "documentos_aporte")
    centro = asegurar_centro_costo_activo()
    prov = ProveedorFrecuente.objects.create(
        nombre="Proveedor Frecuente Catálogo 296 S.R.L.",
        identificacion="30-71296296-1",
        cbu_alias="catalogo.296.alias",
        correo_comprobante="pagos296@proveedor.test",
        activo=True,
    )
    client = auth_client(user, actor)
    url_alta = reverse("gastos:presentar")

    # 1. Alta HTTP de REINTEGRO con proveedor_frecuente -> 400
    resp_alta = client.post(
        url_alta,
        {
            "concepto": "Reintegro intentando catálogo",
            "monto_estimado": "10000,00",
            "tipo_flujo": TipoFlujoGasto.REINTEGRO,
            "centro_costo": str(centro.pk),
            "proveedor_frecuente": str(prov.pk),
            "respaldo_archivo": pdf_comprobante("factura-prov-reint-296.pdf"),
        },
    )
    assert resp_alta.status_code == 400
    assert "proveedor_frecuente" in resp_alta.context["form"].errors
    assert SolicitudGasto.objects.count() == 0

    # 2. Servicio crear_solicitud_gasto con REINTEGRO y catálogo -> ValidationError
    with pytest.raises(ValidationError) as exc_srv:
        crear_solicitud_gasto(
            actor=actor,
            concepto="Reintegro servicio con catálogo",
            monto_estimado=Decimal("10000.00"),
            tipo_flujo=TipoFlujoGasto.REINTEGRO,
            centro_costo=centro,
            datos_transferencia={
                **DATOS_BENEFICIARIO_DISTINTO,
                "centro_costo": centro.nombre,
            },
            origen_proveedor_frecuente=True,
            respaldo_archivo=pdf_comprobante("factura-srv-prov-296.pdf"),
        )
    assert "proveedor_frecuente" in exc_srv.value.message_dict

    # 3. Detalle y vista dedicada de un REINTEGRO: no muestran selector ni JSON y rechazan POST
    reintegro = crear_solicitud_gasto(
        actor=actor,
        concepto="Reintegro completo para probar detalle",
        monto_estimado=Decimal("15000.00"),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=centro,
        datos_transferencia={
            **DATOS_BENEFICIARIO_DISTINTO,
            "centro_costo": centro.nombre,
        },
        respaldo_archivo=pdf_comprobante("factura-det-reint-296.pdf"),
    )
    resp_det = client.get(reverse("gastos:detalle", kwargs={"pk": reintegro.pk}))
    assert resp_det.status_code == 200
    html_det = resp_det.content.decode("utf-8")
    assert resp_det.context["tiene_proveedores_frecuentes"] is False
    assert resp_det.context["proveedores_frecuentes_datos"] == {}
    assert 'name="proveedor_frecuente"' not in html_det
    assert prov.cbu_alias not in html_det
    assert prov.correo_comprobante not in html_det

    resp_trf_post = client.post(
        reverse("gastos:datos-transferencia", kwargs={"pk": reintegro.pk}),
        {"proveedor_frecuente": str(prov.pk)},
    )
    assert resp_trf_post.status_code == 400
    assert "compras directas" in resp_trf_post.content.decode("utf-8").lower()
    assert RevisionDatosTransferencia.objects.filter(solicitud=reintegro).count() == 1

    with pytest.raises(DatosTransferenciaInvalidInputError):
        registrar_revision_datos_transferencia(
            actor=actor,
            solicitud_id=reintegro.pk,
            datos={**DATOS_BENEFICIARIO_DISTINTO, "centro_costo": centro.nombre},
            origen_proveedor_frecuente=True,
        )

    # 4. COMPRA_DIRECTA sigue admitiendo alta sin transferencia ni respaldo
    resp_cd = client.post(
        url_alta,
        {
            "concepto": "Compra directa sin transferencia ni respaldo",
            "monto_estimado": "8000,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": str(centro.pk),
        },
    )
    assert resp_cd.status_code == 302
    compra = SolicitudGasto.objects.get(
        concepto="Compra directa sin transferencia ni respaldo"
    )
    assert not RevisionDatosTransferencia.objects.filter(solicitud=compra).exists()
    assert not Documento.objects.filter(solicitud_gasto=compra).exists()


# ---------------------------------------------------------------------------
# 5.3 — Reintegro previo (staging) sin transferencia: observación y pago
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_reintegro_previo_sin_transferencia_bloquea_reenvio_y_pago_hasta_completarla(
    create_actor: Any,
    auth_client: Any,
    settings: Any,
) -> None:
    """Reintegro previo sin transferencia conserva estado, bloquea reenvío y pago hasta cargarla."""
    sol_user, _ = create_actor(
        "sol_296_legacy", ["gastos.presentar", "gastos.consultar_propias"]
    )
    sol_actor = _con_grupos(sol_user, "documentos_aporte", "documentos_metadatos")

    op_user, _ = create_actor(
        "op_296_legacy",
        ["gastos.decidir", "gastos.consultar_todas", "gastos.registrar_pago"],
    )
    op_actor = _con_grupos(
        op_user,
        "gastos_pago",
        "documentos_aporte",
        "documentos_metadatos",
    )
    centro = asegurar_centro_costo_activo()

    # Simulamos un reintegro viejo de staging creado directo en BD sin RevisionDatosTransferencia
    reintegro = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto="Reintegro legado staging sin transferencia",
        monto_estimado=Decimal("19500.00"),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=centro,
        estado=EstadoSolicitud.PRESENTADA,
    )
    factura = incorporar(
        actor=sol_actor,
        referencia=f"gastos:{reintegro.pk}",
        archivo=pdf_comprobante("factura-legado-296.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )

    # A. Observada -> bloquea reenvío (tanto por formulario como desde detalle)
    decide_expense(
        actor=op_actor,
        solicitud_id=reintegro.pk,
        action="observar",
        expected_version=reintegro.version,
        motivo="Revisar concepto y completar transferencia.",
    )
    reintegro.refresh_from_db()
    assert reintegro.estado == EstadoSolicitud.OBSERVADA

    # Incluso con una nueva factura posterior a la observación, falta transferencia -> bloqueado
    incorporar(
        actor=sol_actor,
        referencia=f"gastos:{reintegro.pk}",
        archivo=pdf_comprobante("factura-legado-v2-296.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    assert factura.pk is not None
    evidencia = evaluar_evidencia_reenvio_observada(sol_actor, reintegro)
    assert evidencia.bloqueada_por_transferencia_reintegro is True
    assert evidencia.puede_reenviar is False

    sol_client = auth_client(sol_user, sol_actor)
    resp_det_obs = sol_client.get(reverse("gastos:detalle", kwargs={"pk": reintegro.pk}))
    assert resp_det_obs.status_code == 200
    assert resp_det_obs.context["bloqueo_transferencia_reintegro_observada"] is True
    assert "Datos de transferencia requeridos para reenviar" in resp_det_obs.content.decode("utf-8")

    resp_corregir_get = sol_client.get(
        reverse("gastos:corregir", kwargs={"pk": reintegro.pk})
    )
    assert resp_corregir_get.status_code == 200
    assert resp_corregir_get.context["falta_transferencia_reintegro"] is True
    assert "Datos de transferencia requeridos para reenviar" in resp_corregir_get.content.decode(
        "utf-8"
    )

    resp_reenvio_det = sol_client.post(
        reverse("gastos:corregir", kwargs={"pk": reintegro.pk}),
        {"accion": "reenviar_desde_detalle", "version": str(reintegro.version)},
    )
    assert resp_reenvio_det.status_code == 400
    assert "datos de transferencia" in resp_reenvio_det.content.decode("utf-8").lower()

    resp_corregir_post = sol_client.post(
        reverse("gastos:corregir", kwargs={"pk": reintegro.pk}),
        {
            "version": str(reintegro.version),
            "concepto": "Reintegro legado corregido sin transferencia",
            "monto_estimado": "19500,00",
            "centro_costo": str(centro.pk),
        },
    )
    assert resp_corregir_post.status_code == 400
    assert "datos de transferencia" in resp_corregir_post.content.decode("utf-8").lower()

    with pytest.raises(InvalidSubsanacionInputError, match="datos de transferencia"):
        corregir_solicitud_gasto(
            actor=sol_actor,
            solicitud_id=reintegro.pk,
            expected_version=reintegro.version,
            concepto="Intento servicio sin transferencia",
            monto_estimado=Decimal("19500.00"),
            centro_costo=centro.pk,
        )
    reintegro.refresh_from_db()
    assert reintegro.estado == EstadoSolicitud.OBSERVADA

    # B. Reintegro legado ya ACEPTADO sin transferencia -> bloquea registro de pago
    reintegro_aceptado = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto="Reintegro legado aceptado sin transferencia",
        monto_estimado=Decimal("22000.00"),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=centro,
        estado=EstadoSolicitud.ACEPTADA,
    )
    opciones = [
        OpcionDocumental(
            referencia_documental="ref-fac-legado-296",
            tipo_documento="factura",
            etiqueta="Factura A-0001-00000296",
        )
    ]
    provider = FakeDocumentVerificationPort(
        opciones=opciones,
        resultado=DocumentoVerificado(
            solicitud_id=reintegro_aceptado.pk,
            referencia_documental="ref-fac-legado-296",
            tipo_documento="factura",
        ),
    )
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = provider

    op_client = auth_client(op_user, op_actor)
    url_pagar = reverse("gastos:pagar", kwargs={"pk": reintegro_aceptado.pk})

    resp_pagar_get = op_client.get(url_pagar)
    assert resp_pagar_get.status_code == 200
    assert resp_pagar_get.context["falta_transferencia_reintegro"] is True
    assert resp_pagar_get.context["formulario_habilitado"] is False
    html_pagar = resp_pagar_get.content.decode("utf-8")
    assert "Faltan datos de transferencia en este reintegro" in html_pagar
    assert 'id="rp-aviso-transferencia-faltante"' in html_pagar

    resp_pagar_post = op_client.post(
        url_pagar,
        {
            "fecha_pago": "2026-12-20",
            "monto_bruto": "22000,00",
            "monto_retencion_atp": "0,00",
            "referencia_documental": "ref-fac-legado-296",
            "referencia_externa": "TRF-296-BLQ",
            "comprobante_bancario": pdf_comprobante("banco-blq-296.pdf"),
        },
    )
    assert resp_pagar_post.status_code == 409
    assert "datos de transferencia" in resp_pagar_post.content.decode("utf-8").lower()
    assert not PagoExterno.objects.filter(solicitud=reintegro_aceptado).exists()

    with pytest.raises(PaymentInvalidExpenseStateError, match="datos de transferencia"):
        registrar_pago_externo(
            actor=op_actor,
            solicitud_id=reintegro_aceptado.pk,
            monto_bruto=Decimal("22000.00"),
            monto_retencion_atp=Decimal("0.00"),
            fecha_pago=date(2026, 12, 20),
            referencia_externa="TRF-296-BLQ-SRV",
            referencia_documental="ref-fac-legado-296",
            comprobante_bancario=pdf_comprobante("banco-blq-srv-296.pdf"),
            document_provider=provider,
        )
    reintegro_aceptado.refresh_from_db()
    assert reintegro_aceptado.estado == EstadoSolicitud.ACEPTADA
    assert not PagoExterno.objects.filter(solicitud=reintegro_aceptado).exists()

    # C. Tras cargar los datos de transferencia en ambos, se destraban reenvío y pago
    registrar_revision_datos_transferencia(
        actor=sol_actor,
        solicitud_id=reintegro.pk,
        datos={**DATOS_BENEFICIARIO_DISTINTO, "centro_costo": centro.nombre},
    )
    evidencia_ok = evaluar_evidencia_reenvio_observada(sol_actor, reintegro)
    assert evidencia_ok.bloqueada_por_transferencia_reintegro is False
    assert evidencia_ok.puede_reenviar is True
    resp_reenvio_ok = sol_client.post(
        reverse("gastos:corregir", kwargs={"pk": reintegro.pk}),
        {"accion": "reenviar_desde_detalle", "version": str(reintegro.version)},
    )
    assert resp_reenvio_ok.status_code == 302
    reintegro.refresh_from_db()
    assert reintegro.estado == EstadoSolicitud.PRESENTADA

    registrar_revision_datos_transferencia(
        actor=sol_actor,
        solicitud_id=reintegro_aceptado.pk,
        datos={**DATOS_BENEFICIARIO_DISTINTO, "centro_costo": centro.nombre},
    )
    pago_ok = registrar_pago_externo(
        actor=op_actor,
        solicitud_id=reintegro_aceptado.pk,
        monto_bruto=Decimal("22000.00"),
        monto_retencion_atp=Decimal("0.00"),
        fecha_pago=date(2026, 12, 20),
        referencia_externa="TRF-296-OK",
        referencia_documental="ref-fac-legado-296",
        comprobante_bancario=pdf_comprobante("banco-ok-296.pdf"),
        document_provider=provider,
    )
    assert pago_ok.pk is not None


# ---------------------------------------------------------------------------
# 5.5 / G04 — Verificación de proveedor frecuente en compra directa y acotación
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_compra_directa_proveedor_frecuente_verificacion_g04_y_acotacion_de_permisos(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """G04: titular verifica destino en compra directa sin ampliar visibilidad ni ABM."""
    titular, titular_actor = create_actor(
        "titular_296_g04", ["gastos.presentar", "gastos.consultar_propias"]
    )
    ajeno, ajeno_actor = create_actor(
        "ajeno_296_g04", ["gastos.presentar", "gastos.consultar_propias"]
    )
    lector, lector_actor = create_actor("lector_296_g04", ["gastos.consultar_todas"])
    evaluador, eval_actor = create_actor(
        "eval_296_g04", ["gastos.decidir", "gastos.consultar_todas"]
    )
    tesorero, _ = create_actor(
        "tes_296_g04", ["gastos.consultar_todas"]
    )
    tes_actor = _con_grupos(tesorero, "gastos_pago")
    centro = asegurar_centro_costo_activo()

    prov = ProveedorFrecuente.objects.create(
        nombre="Insumos Laboratorio NEA S.R.L.",
        identificacion="30-71555666-8",
        cbu_alias="insumos.nea.banco.296",
        correo_comprobante="tesoreria.nea296@proveedor.test",
        activo=True,
    )
    prov_inactivo = ProveedorFrecuente.objects.create(
        nombre="Proveedor Inactivo 296",
        identificacion="30-71000000-0",
        cbu_alias="inactivo.296.oculto",
        correo_comprobante="inactivo296@proveedor.test",
        activo=False,
    )

    titular_client = auth_client(titular, titular_actor)

    # 1. En /gastos/nueva/, el solicitante recibe los 4 datos del proveedor activo (no del inactivo)
    resp_alta_get = titular_client.get(reverse("gastos:presentar"))
    assert resp_alta_get.status_code == 200
    html_alta = resp_alta_get.content.decode("utf-8")
    assert prov.nombre in html_alta
    assert prov.identificacion in html_alta
    assert prov.cbu_alias in html_alta
    assert prov.correo_comprobante in html_alta
    assert prov_inactivo.nombre not in html_alta
    assert prov_inactivo.cbu_alias not in html_alta

    # 2. Alta de compra directa con proveedor frecuente y verificación en detalle propio
    resp_alta_post = titular_client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Insumos con proveedor frecuente G04",
            "monto_estimado": "34500,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": str(centro.pk),
            "proveedor_frecuente": str(prov.pk),
        },
    )
    assert resp_alta_post.status_code == 302
    solicitud = SolicitudGasto.objects.get(
        concepto="Insumos con proveedor frecuente G04"
    )
    rev1 = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=1)
    assert rev1.origen_proveedor_frecuente is True
    assert puede_ver_bancarios_revision(titular_actor, rev1) is True
    assert puede_ver_bancarios_revision(tes_actor, rev1) is True
    assert puede_ver_bancarios_revision(lector_actor, rev1) is False
    assert puede_ver_bancarios_revision(eval_actor, rev1) is False
    assert puede_ver_bancarios_revision(ajeno_actor, rev1) is False

    detalle_url = reverse("gastos:detalle", kwargs={"pk": solicitud.pk})
    resp_titular = titular_client.get(detalle_url)
    assert resp_titular.status_code == 200
    html_titular = resp_titular.content.decode("utf-8")
    assert prov.nombre in html_titular
    assert prov.identificacion in html_titular
    assert prov.cbu_alias in html_titular
    assert prov.correo_comprobante in html_titular
    assert "Resguardado en el catálogo de Cooperadora" not in html_titular

    # 3. Historial general (#295) sigue estrictamente neutro sin datos sensibles
    dto_hist = rev1.como_historial()
    texto_hist = f"{dto_hist.tipo_evento} {dto_hist.motivo_o_detalle}"
    for sensible in (
        prov.nombre,
        prov.identificacion,
        prov.cbu_alias,
        prov.correo_comprobante,
        "frecuente",
    ):
        assert sensible.lower() not in texto_hist.lower()

    # 4. Trámite ajeno -> 404 estricto en detalle y en /datos-transferencia/
    ajeno_client = auth_client(ajeno, ajeno_actor)
    assert ajeno_client.get(detalle_url).status_code == 404
    assert (
        ajeno_client.get(
            reverse("gastos:datos-transferencia", kwargs={"pk": solicitud.pk})
        ).status_code
        == 404
    )

    # 5. Lector global y evaluador sin gastos.registrar_pago no ven NINGÚN dato bancario
    for usr, act in ((lector, lector_actor), (evaluador, eval_actor)):
        resp_otro = auth_client(usr, act).get(detalle_url)
        assert resp_otro.status_code == 200
        assert resp_otro.context["datos_transferencia"] is None
        assert resp_otro.context["datos_transferencia_autorizado"] is False
        html_otro = resp_otro.content.decode("utf-8")
        for sensible in (
            prov.nombre,
            prov.identificacion,
            prov.cbu_alias,
            prov.correo_comprobante,
        ):
            assert sensible not in html_otro

    # 6. Solicitante sin acceso al ABM administrativo del catálogo
    assert (
        titular_client.get(
            f"{reverse('gastos:gestion_catalogos')}?seccion=proveedores"
        ).status_code
        == 403
    )
    assert (
        titular_client.post(
            reverse("gastos:proveedores_frecuentes_gestion"),
            {"action": "crear_proveedor", "nombre": "Intento Solicitante"},
        ).status_code
        == 403
    )
    assert (
        titular_client.post(
            reverse("gastos:proveedor_frecuente_toggle", kwargs={"pk": prov.pk}),
            {"activo": "0"},
        ).status_code
        == 403
    )

    # 7. Editar o desactivar el proveedor en catálogo NO altera la revisión histórica
    prov.nombre = "Insumos Laboratorio NEA Renombrado S.A."
    prov.cbu_alias = "nuevo.cbu.editado.296"
    prov.correo_comprobante = "nuevo@proveedor.test"
    prov.activo = False
    prov.save()
    rev1.refresh_from_db()
    assert rev1.titular_nombre == "Insumos Laboratorio NEA S.R.L."
    assert rev1.cbu_alias == "insumos.nea.banco.296"
    assert rev1.correo_comprobante == "tesoreria.nea296@proveedor.test"


# ---------------------------------------------------------------------------
# E2E Playwright/Chromium (escritorio 1280x800, móvil 390x844, teclado, sin JS)
# ---------------------------------------------------------------------------


def _cookie_sesion(user: Any) -> str:
    cliente = Client()
    cliente.force_login(user)
    return cliente.cookies[django_settings.SESSION_COOKIE_NAME].value


def _lanzar_chromium(playwright: Any) -> Any:
    try:
        return playwright.chromium.launch(headless=True)
    except Exception:
        return playwright.chromium.launch(headless=True, channel="msedge")


def _contexto_autenticado(
    browser: Any,
    live_server: Any,
    session_id: str,
    *,
    width: int,
    height: int,
    java_script_enabled: bool = True,
) -> Any:
    ctx = browser.new_context(
        viewport={"width": width, "height": height},
        java_script_enabled=java_script_enabled,
    )
    ctx.add_cookies(
        [
            {
                "name": django_settings.SESSION_COOKIE_NAME,
                "value": session_id,
                "url": live_server.url,
            }
        ]
    )
    return ctx


@pytest.mark.django_db(transaction=True)
def test_e2e_browser_296_escritorio_movil_teclado_y_sin_js(
    live_server: Any,
    create_actor: Any,
    settings: Any,
    tmp_path: Path,
) -> None:
    """Verifica UI de #296 en 1280x800, 390x844, teclado (Tab/Enter) y sin JS."""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
    settings.DOCUMENT_STORAGE_ROOT = str(tmp_path / "storage_296_e2e")

    sol, _ = create_actor(
        "sol_296_browser", ["gastos.presentar", "gastos.consultar_propias"]
    )
    sol.first_name = "Lucía"
    sol.last_name = "Solicitante"
    sol.save(update_fields=["first_name", "last_name"])
    _con_grupos(sol, "documentos_aporte")

    centro = asegurar_centro_costo_activo(
        codigo="cc-browser-296", nombre="Laboratorio Electrónica 296"
    )
    prov = ProveedorFrecuente.objects.create(
        nombre="Electrónica Litoral S.R.L.",
        identificacion="30-71888296-4",
        cbu_alias="electronica.litoral.296",
        correo_comprobante="pagos@electronica296.test",
        activo=True,
    )
    session_id = _cookie_sesion(sol)
    url_presentar = f"{live_server.url}{reverse('gastos:presentar')}"

    pdf_path = tmp_path / "factura-296-e2e.pdf"
    pdf_path.write_bytes(pdf_comprobante("factura-296-e2e.pdf").read())

    with sync_playwright() as p:
        browser = _lanzar_chromium(p)
        try:
            # 1. Escritorio 1280x800 + teclado (Tab/Enter)
            ctx_desk = _contexto_autenticado(
                browser, live_server, session_id, width=1280, height=800
            )
            page = ctx_desk.new_page()
            errores_desk: list[Any] = []
            page.on("pageerror", lambda err: errores_desk.append(err))
            page.goto(url_presentar)
            page.wait_for_load_state("domcontentloaded")

            assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
            assert page.locator("#id_tipo_flujo").input_value() == TipoFlujoGasto.COMPRA_DIRECTA

            # Abrir bloque de transferencia con teclado (focus + Enter en summary)
            summary_trf = page.locator("#ns-transfer-details > summary")
            summary_trf.focus()
            summary_trf.press("Enter")
            assert page.locator("#ns-transfer-details").get_attribute("open") is not None

            # Seleccionar proveedor frecuente usando teclado en combobox
            prov_input = page.locator("#id_proveedor_frecuente_combobox")
            prov_input.focus()
            prov_input.fill("3071888296")
            prov_input.press("Enter")

            panel = page.locator("#ns-transfer-details [data-prov-panel]")
            panel.wait_for(state="visible")
            texto_panel = panel.inner_text()
            assert prov.nombre in texto_panel
            assert prov.identificacion in texto_panel
            assert prov.cbu_alias in texto_panel
            assert prov.correo_comprobante in texto_panel
            assert not page.locator("#ns-transfer-details [data-transfer-manual]").is_visible()
            assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

            # Cambiar a Reintegro: catálogo se oculta y limpia; transferencia obligatoria con ayuda
            page.locator("#id_tipo_flujo").select_option(TipoFlujoGasto.REINTEGRO)
            assert page.locator("#ns-transfer-details").get_attribute("open") is not None
            assert "(Obligatorios)" in summary_trf.inner_text()
            contexto_trf = page.locator("[data-transfer-contexto]").inner_text().lower()
            assert "beneficiario distinto" in contexto_trf
            assert not page.locator("[data-prov-section]").is_visible()
            assert page.locator("#id_proveedor_frecuente").input_value() == ""
            assert not panel.is_visible()
            assert page.locator("#ns-transfer-details [data-transfer-manual]").is_visible()
            assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

            # Volver a Compra directa: restaura opcionalidad y vuelve a mostrar catálogo
            page.locator("#id_tipo_flujo").select_option(TipoFlujoGasto.COMPRA_DIRECTA)
            assert "(Opcional al solicitar)" in summary_trf.inner_text()
            assert page.locator("[data-prov-section]").is_visible()
            assert errores_desk == []
            ctx_desk.close()

            # 2. Móvil 390x844 (overflow 0 + controles táctiles >= 44px)
            ctx_mob = _contexto_autenticado(
                browser, live_server, session_id, width=390, height=844
            )
            page_mob = ctx_mob.new_page()
            errores_mob: list[Any] = []
            page_mob.on("pageerror", lambda err: errores_mob.append(err))
            page_mob.goto(url_presentar)
            page_mob.wait_for_load_state("domcontentloaded")

            assert page_mob.evaluate(
                "() => document.documentElement.scrollWidth <= window.innerWidth"
            )
            altura_modalidad = page_mob.locator("#id_tipo_flujo").bounding_box()["height"]
            assert altura_modalidad >= 44

            page_mob.locator("#ns-transfer-details > summary").click()
            page_mob.locator("#id_proveedor_frecuente_combobox").fill("Electrónica Litoral")
            page_mob.locator("#id_proveedor_frecuente_combobox").press("Enter")
            panel_mob = page_mob.locator("#ns-transfer-details [data-prov-panel]")
            panel_mob.wait_for(state="visible")
            assert prov.cbu_alias in panel_mob.inner_text()
            assert page_mob.evaluate(
                "() => document.documentElement.scrollWidth <= window.innerWidth"
            )

            page_mob.locator("#id_tipo_flujo").select_option(TipoFlujoGasto.REINTEGRO)
            assert not page_mob.locator("[data-prov-section]").is_visible()
            assert page_mob.locator("#ns-transfer-details [data-transfer-manual]").is_visible()
            assert page_mob.evaluate(
                "() => document.documentElement.scrollWidth <= window.innerWidth"
            )
            assert errores_mob == []
            ctx_mob.close()

            # 3. Flujo sin JS (java_script_enabled=False)
            ctx_nojs = _contexto_autenticado(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                java_script_enabled=False,
            )
            page_nojs = ctx_nojs.new_page()

            # 3a. Reintegro sin transferencia -> HTTP 400 con errores claros y bloque abierto
            page_nojs.goto(url_presentar)
            page_nojs.locator("#id_concepto").fill("Reintegro sin JS incompleto")
            page_nojs.locator("#id_monto_estimado").fill("12500,00")
            page_nojs.locator("#id_tipo_flujo").select_option(TipoFlujoGasto.REINTEGRO)
            page_nojs.locator("#id_centro_costo").select_option(str(centro.pk))
            page_nojs.locator("#ns-respaldo-details > summary").click()
            page_nojs.locator("#id_respaldo_archivo").set_input_files(str(pdf_path))
            with page_nojs.expect_response(lambda r: "/gastos/presentar/" in r.url) as resp_info:
                page_nojs.get_by_role("button", name="Enviar solicitud").click()
            assert resp_info.value.status == 400
            assert page_nojs.locator("#ns-transfer-details").get_attribute("open") is not None
            assert "Este dato es obligatorio en un reintegro." in page_nojs.content()

            # 3b. Reintegro completo con beneficiario distinto -> alta OK y conserva solicitante
            page_nojs.locator("#id_respaldo_archivo").set_input_files(str(pdf_path))
            page_nojs.locator("#id_titular_nombre").fill(
                DATOS_BENEFICIARIO_DISTINTO["titular_nombre"]
            )
            page_nojs.locator("#id_identificacion").fill(
                DATOS_BENEFICIARIO_DISTINTO["identificacion"]
            )
            page_nojs.locator("#id_cbu_alias").fill(DATOS_BENEFICIARIO_DISTINTO["cbu_alias"])
            page_nojs.locator("#id_correo_comprobante").fill(
                DATOS_BENEFICIARIO_DISTINTO["correo_comprobante"]
            )
            page_nojs.get_by_role("button", name="Enviar solicitud").click()
            html_det_reint = page_nojs.content()
            assert "/gastos/" in page_nojs.url
            assert "Lucía Solicitante" in html_det_reint
            assert DATOS_BENEFICIARIO_DISTINTO["titular_nombre"] in html_det_reint
            assert DATOS_BENEFICIARIO_DISTINTO["cbu_alias"] in html_det_reint
            assert 'name="proveedor_frecuente"' not in html_det_reint

            # 3c. Compra directa con proveedor frecuente sin JS -> alta OK y titular ve datos
            page_nojs.goto(url_presentar)
            page_nojs.locator("#id_concepto").fill("Compra directa sin JS con proveedor")
            page_nojs.locator("#id_monto_estimado").fill("21000,00")
            page_nojs.locator("#id_tipo_flujo").select_option(TipoFlujoGasto.COMPRA_DIRECTA)
            page_nojs.locator("#id_centro_costo").select_option(str(centro.pk))
            page_nojs.locator("#ns-transfer-details > summary").click()
            page_nojs.locator("#id_proveedor_frecuente").select_option(str(prov.pk))
            page_nojs.get_by_role("button", name="Enviar solicitud").click()
            html_det_cd = page_nojs.content()
            assert prov.nombre in html_det_cd
            assert prov.identificacion in html_det_cd
            assert prov.cbu_alias in html_det_cd
            assert prov.correo_comprobante in html_det_cd
            ctx_nojs.close()
        finally:
            browser.close()
