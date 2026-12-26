"""Pruebas integrales de Issue #319: filtros solicitante/proveedor y ZIP documental de bandeja."""

from __future__ import annotations

import csv
import io
import os
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.test import Client
from django.urls import reverse

from comunes.services import registrar_cabecera_gasto
from documentos.models import Documento, RevisionDocumento
from documentos.services import almacenamiento
from gastos.models import (
    CentroCosto,
    EstadoSolicitud,
    PagoExterno,
    ProveedorFrecuente,
    RevisionDatosTransferencia,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.rendicion_mensual import (
    generar_zip_rendicion_mensual,
    resumen_rendicion_mensual,
)
from identidad.services import Actor
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import asegurar_cuenta_local

pytestmark = pytest.mark.django_db

PDF_MINIMO = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
TZ_AR = ZoneInfo("America/Argentina/Buenos_Aires")


def _usuario(
    username: str,
    *grupos: str,
    first_name: str = "",
    last_name: str = "",
):
    usuario = get_user_model().objects.create_user(
        username=username,
        email=f"{username}@example.test",
        first_name=first_name,
        last_name=last_name,
    )
    asegurar_cuenta_local(usuario)
    usuario.groups.set([Group.objects.get_or_create(name=g)[0] for g in grupos])
    return usuario


def _guardar_doc(
    *,
    solicitud: SolicitudGasto,
    autor: Any,
    tipo: str,
    procedencia: str,
    nombre: str,
    contenido: bytes = PDF_MINIMO,
    reemplaza: Documento | None = None,
) -> Documento:
    base = registrar_cabecera_gasto(solicitud)
    ruta = almacenamiento().save(f"test_319/{uuid4().hex}.pdf", ContentFile(contenido))
    serie_valor = reemplaza.serie if reemplaza else Documento._meta.get_field("serie").default()
    return Documento.objects.create(
        solicitud_gasto=solicitud,
        tramite_base=base,
        tipo=tipo,
        procedencia=procedencia,
        archivo=ruta,
        nombre_original=nombre,
        formato="application/pdf",
        tamano=len(contenido),
        sha256="c" * 64,
        autor=autor,
        serie=serie_valor,
        version=(reemplaza.version + 1) if reemplaza else 1,
        reemplaza=reemplaza,
    )


def _escenario_319(settings: Any, tmp_path: Any) -> dict[str, Any]:
    settings.DOCUMENT_STORAGE_ROOT = tmp_path

    operario = _usuario(
        "tesorero_319",
        "gastos_operacion",
        "gastos_pago",
        "documentos_metadatos",
        "documentos_descarga",
        first_name="Laura",
        last_name="Tesorería",
    )
    sol_ana = _usuario(
        "ana_solicitante_319",
        "gastos_solicitante",
        "documentos_aporte",
        first_name="Ana",
        last_name="Gómez",
    )
    sol_bruno = _usuario(
        "bruno_solicitante_319",
        "gastos_solicitante",
        "documentos_aporte",
        first_name="Bruno",
        last_name="Silva",
    )
    solo_lectura = _usuario("lectura_319", "gastos_lectura")
    solo_docs = _usuario("docs_319", "documentos_descarga")

    cc_lab = CentroCosto.objects.get_or_create(
        codigo="cc-319-lab", defaults={"nombre": "Lab Ensayos 319"}
    )[0]
    pf_norte = ProveedorFrecuente.objects.create(
        nombre="Ferretería Norte Catálogo S.R.L.",
        identificacion="30-70965354-3",
        cbu_alias="2850590940090418111111",
        correo_comprobante="oculto.norte@example.test",
        activo=True,
    )

    # 1. Pago de Ana con proveedor del catálogo frecuente (nombre anterior en revisión, mismo CUIT)
    sol_pagada_ana = crear_gasto_sintetico(
        solicitante=sol_ana,
        centro_costo=cc_lab,
        concepto="Compra herramientas laboratorio",
        monto_estimado=Decimal("120000.00"),
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    SolicitudGasto.objects.filter(pk=sol_pagada_ana.pk).update(
        fecha_creacion=datetime(2026, 4, 10, 10, 0, tzinfo=TZ_AR)
    )
    sol_pagada_ana.refresh_from_db()
    RevisionDatosTransferencia.objects.create(
        solicitud=sol_pagada_ana,
        numero_revision=1,
        titular_nombre="Proveedor Obsoleto S.A.",
        identificacion="30-11111111-1",
        cbu_alias="2850590940090418000001",
        correo_comprobante="obsoleto@example.test",
        centro_costo="Lab Ensayos 319",
        actor=sol_ana,
    )
    RevisionDatosTransferencia.objects.create(
        solicitud=sol_pagada_ana,
        numero_revision=2,
        titular_nombre="Ferretería Norte Histórica S.R.L.",
        identificacion=pf_norte.identificacion,
        cbu_alias="2850590940090418111111",
        correo_comprobante="oculto.norte@example.test",
        centro_costo="Lab Ensayos 319",
        origen_proveedor_frecuente=True,
        actor=sol_ana,
    )
    doc_fact_ana = _guardar_doc(
        solicitud=sol_pagada_ana,
        autor=sol_ana,
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="factura_norte.pdf",
    )
    doc_banco_ana = _guardar_doc(
        solicitud=sol_pagada_ana,
        autor=operario,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
        nombre="banco_norte.pdf",
    )
    PagoExterno.objects.create(
        solicitud=sol_pagada_ana,
        fecha_pago=date(2026, 10, 12),
        importe=Decimal("120000.00"),
        moneda="ARS",
        referencia_externa="OP-319-1",
        referencia_documental="ref-319-1",
        huella_idempotencia="h-319-1",
        monto_bruto=Decimal("120000.00"),
        monto_retencion_atp=Decimal("0.00"),
        comprobante_bancario=doc_banco_ana,
    )

    # 2. Pago de Bruno con proveedor manual (sin catálogo frecuente)
    sol_pagada_bruno = crear_gasto_sintetico(
        solicitante=sol_bruno,
        centro_costo=cc_lab,
        concepto="Servicio calibración anual",
        monto_estimado=Decimal("85000.00"),
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    SolicitudGasto.objects.filter(pk=sol_pagada_bruno.pk).update(
        fecha_creacion=datetime(2026, 10, 5, 11, 0, tzinfo=TZ_AR)
    )
    sol_pagada_bruno.refresh_from_db()
    RevisionDatosTransferencia.objects.create(
        solicitud=sol_pagada_bruno,
        numero_revision=1,
        titular_nombre="Metrología Chaco S.A.",
        identificacion="30-71555666-9",
        cbu_alias="2850590940090418222222",
        correo_comprobante="secreto.metrologia@example.test",
        centro_costo="Lab Ensayos 319",
        actor=sol_bruno,
    )
    doc_banco_bruno = _guardar_doc(
        solicitud=sol_pagada_bruno,
        autor=operario,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
        nombre="banco_metrologia.pdf",
    )
    PagoExterno.objects.create(
        solicitud=sol_pagada_bruno,
        fecha_pago=date(2026, 10, 20),
        importe=Decimal("85000.00"),
        moneda="ARS",
        referencia_externa="OP-319-2",
        referencia_documental="ref-319-2",
        huella_idempotencia="h-319-2",
        monto_bruto=Decimal("85000.00"),
        monto_retencion_atp=Decimal("0.00"),
        comprobante_bancario=doc_banco_bruno,
    )

    # 3. Solicitud IMPAGA en estado PRESENTADA (con presupuesto vigente + v1 vieja + rechazado)
    sol_impaga_pres = crear_gasto_sintetico(
        solicitante=sol_ana,
        centro_costo=cc_lab,
        concepto="=CMD|' /C calc'!A0 Insumos pendientes",
        monto_estimado=Decimal("42000.00"),
        estado=EstadoSolicitud.PRESENTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    SolicitudGasto.objects.filter(pk=sol_impaga_pres.pk).update(
        fecha_creacion=datetime(2026, 5, 14, 9, 30, tzinfo=TZ_AR)
    )
    sol_impaga_pres.refresh_from_db()
    RevisionDatosTransferencia.objects.create(
        solicitud=sol_impaga_pres,
        numero_revision=1,
        titular_nombre="+Proveedor Impago S.R.L.",
        identificacion="30-71999000-2",
        cbu_alias="2850590940090418333333",
        correo_comprobante="secreto.impago@example.test",
        centro_costo="Lab Ensayos 319",
        actor=sol_ana,
    )
    doc_pres_v1 = _guardar_doc(
        solicitud=sol_impaga_pres,
        autor=sol_ana,
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="proforma_v1.pdf",
    )
    doc_pres_v2 = _guardar_doc(
        solicitud=sol_impaga_pres,
        autor=sol_ana,
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="../trampa\\proforma_vigente.pdf",
        reemplaza=doc_pres_v1,
    )
    RevisionDocumento.objects.create(
        documento=doc_pres_v2,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        actor=operario,
    )
    doc_rechazado = _guardar_doc(
        solicitud=sol_impaga_pres,
        autor=sol_ana,
        tipo=Documento.Tipo.ANEXO_SOLICITUD,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="anexo_rechazado.pdf",
    )
    RevisionDocumento.objects.create(
        documento=doc_rechazado,
        resultado=RevisionDocumento.Resultado.RECHAZADO,
        motivo="Ilegible",
        actor=operario,
    )

    # 4. Solicitud IMPAGA en estado OBSERVADA con 2 documentos con mismo nombre (colisión)
    sol_impaga_obs = crear_gasto_sintetico(
        solicitante=sol_bruno,
        centro_costo=cc_lab,
        concepto="Reactivos observados sin pago",
        monto_estimado=Decimal("19500.00"),
        estado=EstadoSolicitud.OBSERVADA,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )
    SolicitudGasto.objects.filter(pk=sol_impaga_obs.pk).update(
        fecha_creacion=datetime(2026, 6, 3, 15, 0, tzinfo=TZ_AR)
    )
    sol_impaga_obs.refresh_from_db()
    _guardar_doc(
        solicitud=sol_impaga_obs,
        autor=sol_bruno,
        tipo=Documento.Tipo.TICKET_NO_FISCAL,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="respaldo.pdf",
        contenido=b"%PDF-1.4\nuno\n%%EOF\n",
    )
    _guardar_doc(
        solicitud=sol_impaga_obs,
        autor=sol_bruno,
        tipo=Documento.Tipo.TICKET_NO_FISCAL,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="respaldo.pdf",
        contenido=b"%PDF-1.4\ndos\n%%EOF\n",
    )

    # 5. Solicitud IMPAGA sin adjuntos
    sol_sin_adjuntos = crear_gasto_sintetico(
        solicitante=sol_ana,
        centro_costo=cc_lab,
        concepto="Solicitud impaga sin adjuntos",
        monto_estimado=Decimal("10000.00"),
        estado=EstadoSolicitud.POSTERGADA,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )
    SolicitudGasto.objects.filter(pk=sol_sin_adjuntos.pk).update(
        fecha_creacion=datetime(2026, 6, 18, 12, 0, tzinfo=TZ_AR)
    )
    sol_sin_adjuntos.refresh_from_db()

    return {
        "operario": operario,
        "sol_ana": sol_ana,
        "sol_bruno": sol_bruno,
        "solo_lectura": solo_lectura,
        "solo_docs": solo_docs,
        "pf_norte": pf_norte,
        "sol_pagada_ana": sol_pagada_ana,
        "sol_pagada_bruno": sol_pagada_bruno,
        "sol_impaga_pres": sol_impaga_pres,
        "sol_impaga_obs": sol_impaga_obs,
        "sol_sin_adjuntos": sol_sin_adjuntos,
        "doc_fact_ana": doc_fact_ana,
        "doc_pres_v2": doc_pres_v2,
    }


def _actor_completo(usuario: Any) -> Actor:
    return Actor(
        subject_id=usuario.pk,
        capabilities=frozenset(
            {
                "gastos.consultar_todas",
                "documentos.recuperar_contenido",
                "documentos.consultar_metadatos",
            }
        ),
    )


# ---------------------------------------------------------------------------
# 1. Filtros solicitante y proveedor en rendición contable (fecha de pago)
# ---------------------------------------------------------------------------


def test_rendicion_filtros_solicitante_y_proveedor_servicio_y_vista(settings, tmp_path):
    esc = _escenario_319(settings, tmp_path)
    actor = _actor_completo(esc["operario"])

    # Servicio: filtro por solicitante conserva criterio por fecha de pago (excluye impagas de Ana)
    res_ana = resumen_rendicion_mensual(
        actor, anio=2026, mes=10, solicitante_id=esc["sol_ana"].pk
    )
    assert [f["solicitud_id"] for f in res_ana["filas"]] == [esc["sol_pagada_ana"].pk]
    assert res_ana["solicitante_id"] == esc["sol_ana"].pk

    # Servicio: filtro por proveedor manual (texto case-insensitive)
    res_metro = resumen_rendicion_mensual(actor, anio=2026, mes=10, proveedor="metrología chaco")
    assert [f["solicitud_id"] for f in res_metro["filas"]] == [esc["sol_pagada_bruno"].pk]

    # Servicio: filtro por CUIT normalizado sin guiones
    res_cuit_sin_guiones = resumen_rendicion_mensual(
        actor, anio=2026, mes=10, proveedor="30715556669"
    )
    assert [f["solicitud_id"] for f in res_cuit_sin_guiones["filas"]] == [
        esc["sol_pagada_bruno"].pk
    ]

    # Servicio: filtro por nombre vigente del catálogo frecuente (encuentra pago por CUIT común)
    res_catalogo = resumen_rendicion_mensual(
        actor, anio=2026, mes=10, proveedor="Ferretería Norte Catálogo"
    )
    assert [f["solicitud_id"] for f in res_catalogo["filas"]] == [esc["sol_pagada_ana"].pk]

    # Servicio: revisión anterior reemplazada NO coincide
    res_viejo = resumen_rendicion_mensual(actor, anio=2026, mes=10, proveedor="Proveedor Obsoleto")
    assert res_viejo["cantidad_pagos"] == 0

    # SPEC-013: CBU y correo de comprobante nunca coinciden con el filtro proveedor
    res_cbu = resumen_rendicion_mensual(
        actor, anio=2026, mes=10, proveedor="2850590940090418222222"
    )
    assert res_cbu["cantidad_pagos"] == 0
    res_mail = resumen_rendicion_mensual(
        actor, anio=2026, mes=10, proveedor="secreto.metrologia@example.test"
    )
    assert res_mail["cantidad_pagos"] == 0

    # Servicio ZIP con solicitante + proveedor
    zip_io, _ = generar_zip_rendicion_mensual(
        actor,
        anio=2026,
        mes=10,
        solicitante_id=esc["sol_bruno"].pk,
        proveedor="30715556669",
    )
    with ZipFile(zip_io) as zf:
        filas = list(
            csv.DictReader(io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";")
        )
        assert [f["solicitud_id"] for f in filas] == [str(esc["sol_pagada_bruno"].pk)]

    # Vista GET + POST preserva ambos filtros, abre opciones_abiertas y muestra resumen visible
    cliente = Client(enforce_csrf_checks=True)
    cliente.force_login(esc["operario"])
    url_rend = reverse("gastos:rendicion_mensual")

    resp_get = cliente.get(
        url_rend,
        {
            "aplicar_filtros": "1",
            "anio": "2026",
            "mes": "10",
            "solicitante": str(esc["sol_ana"].pk),
            "proveedor": "30709653543",
            "incluir": ["banco", "atp", "factura_proveedor", "otros_respaldos"],
        },
    )
    assert resp_get.status_code == 200
    assert resp_get.context["opciones_abiertas"] is True
    assert [f["solicitud_id"] for f in resp_get.context["resumen"]["filas"]] == [
        esc["sol_pagada_ana"].pk
    ]
    html = resp_get.content.decode("utf-8")
    assert f'<input type="hidden" name="solicitante" value="{esc["sol_ana"].pk}">' in html
    assert '<input type="hidden" name="proveedor" value="30709653543">' in html
    assert "Solicitante: Ana Gómez (ana_solicitante_319)" in html
    assert "Proveedor: 30709653543" in html
    assert "<datalist" not in html

    # POST descarga aplica ambos filtros y entrega únicamente el pago filtrado
    token = cliente.cookies["csrftoken"].value
    resp_post = cliente.post(
        url_rend,
        {
            "aplicar_filtros": "1",
            "anio": "2026",
            "mes": "10",
            "solicitante": str(esc["sol_ana"].pk),
            "proveedor": "30709653543",
            "incluir": ["banco", "atp", "factura_proveedor", "otros_respaldos"],
        },
        HTTP_X_CSRFTOKEN=token,
    )
    assert resp_post.status_code == 200
    assert resp_post["Content-Type"] == "application/zip"
    assert resp_post["X-Content-Type-Options"] == "nosniff"
    with ZipFile(io.BytesIO(b"".join(resp_post.streaming_content))) as zf:
        csv_txt = zf.read("indice.csv").decode("utf-8-sig")
        assert "2850590940090418111111" not in csv_txt
        assert "oculto.norte@example.test" not in csv_txt
        filas_post = list(csv.DictReader(io.StringIO(csv_txt), delimiter=";"))
        assert [f["solicitud_id"] for f in filas_post] == [str(esc["sol_pagada_ana"].pk)]

    # POST sin coincidencias redirige preservando solicitante y proveedor
    resp_vacio = cliente.post(
        url_rend,
        {
            "aplicar_filtros": "1",
            "anio": "2026",
            "mes": "10",
            "solicitante": str(esc["sol_ana"].pk),
            "proveedor": "Proveedor Inexistente",
            "incluir": ["banco"],
        },
        HTTP_X_CSRFTOKEN=token,
    )
    assert resp_vacio.status_code == 302
    assert f"solicitante={esc['sol_ana'].pk}" in resp_vacio["Location"]
    assert "proveedor=Proveedor+Inexistente" in resp_vacio["Location"]


# ---------------------------------------------------------------------------
# 2. ZIP documental desde bandeja /gastos/ (seleccionadas y filtradas, impagas)
# ---------------------------------------------------------------------------


def test_zip_bandeja_seleccionadas_incluye_impagas_carpetas_y_csv_sanitizado(
    settings, tmp_path
):
    esc = _escenario_319(settings, tmp_path)
    cliente = Client(enforce_csrf_checks=True)
    cliente.force_login(esc["operario"])

    resp_lista = cliente.get(reverse("gastos:lista"))
    assert resp_lista.status_code == 200
    html_lista = resp_lista.content.decode("utf-8")
    assert 'id="form-zip-bandeja"' in html_lista
    assert 'form="form-zip-bandeja"' in html_lista
    assert "Descargar ZIP seleccionadas" in html_lista
    assert "Descargar ZIP filtradas" in html_lista

    token = cliente.cookies["csrftoken"].value
    url_zip = reverse("gastos:bandeja_documentos_zip")
    sol_pres = esc["sol_impaga_pres"]
    sol_obs = esc["sol_impaga_obs"]
    sol_vacia = esc["sol_sin_adjuntos"]

    resp = cliente.post(
        url_zip,
        {
            "modo": "seleccionadas",
            "solicitudes": [
                str(sol_pres.pk),
                str(sol_obs.pk),
                str(sol_vacia.pk),
                "99999999",
                "invalido",
                "9" * 40,
            ],
        },
        HTTP_X_CSRFTOKEN=token,
    )
    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/zip"
    assert resp["X-Content-Type-Options"] == "nosniff"
    assert "private" in resp["Cache-Control"] and "no-store" in resp["Cache-Control"]
    assert "gastos_documentos_seleccionadas_" in resp["Content-Disposition"]

    with ZipFile(io.BytesIO(b"".join(resp.streaming_content))) as zf:
        nombres = zf.namelist()
        assert "indice.csv" in nombres
        # 1 doc vigente de sol_pres + 2 docs de sol_obs (sin colisión) + indice.csv
        assert len(nombres) == 4
        assert any(n.startswith(f"solicitud_{sol_pres.pk}/") for n in nombres)
        archivos_obs = [n for n in nombres if n.startswith(f"solicitud_{sol_obs.pk}/")]
        assert len(archivos_obs) == 2
        assert len({n.lower() for n in archivos_obs}) == 2
        assert not any("proforma_v1" in n for n in nombres)
        assert not any("anexo_rechazado" in n for n in nombres)
        assert not any(".." in n or "\\" in n for n in nombres)

        csv_txt = zf.read("indice.csv").decode("utf-8-sig")
        assert "2850590940090418333333" not in csv_txt
        assert "secreto.impago@example.test" not in csv_txt
        filas = list(csv.DictReader(io.StringIO(csv_txt), delimiter=";"))
        assert len(filas) == 4  # 1 de sol_pres + 2 de sol_obs + 1 sin adjuntos de sol_vacia

        fila_pres = next(f for f in filas if f["solicitud_id"] == str(sol_pres.pk))
        assert fila_pres["estado_solicitud"] == "Presentada"
        assert fila_pres["fecha_pago"] == ""
        assert fila_pres["concepto"].startswith("'=CMD")
        assert fila_pres["proveedor"] == "'+Proveedor Impago S.R.L."
        assert fila_pres["estado_revision"] == "Aceptado"
        assert fila_pres["archivo_zip"].startswith(f"solicitud_{sol_pres.pk}/")

        fila_vacia = next(f for f in filas if f["solicitud_id"] == str(sol_vacia.pk))
        assert fila_vacia["estado_solicitud"] == "Postergada"
        assert fila_vacia["archivo_zip"] == ""
        assert "Sin adjuntos" in fila_vacia["observaciones"]


def test_zip_bandeja_filtradas_reutiliza_pipeline_318_y_atencion(settings, tmp_path):
    esc = _escenario_319(settings, tmp_path)
    cliente = Client()
    cliente.force_login(esc["operario"])
    url_zip = reverse("gastos:bandeja_documentos_zip")

    # 1. Filtro de #318 por trimestre (2° trimestre 2026: abril-junio -> sol_pagada_ana,
    #    sol_impaga_pres, sol_impaga_obs, sol_sin_adjuntos; excluye sol_pagada_bruno de octubre)
    r_trim = cliente.post(
        url_zip,
        {
            "modo": "filtradas",
            "periodo": "trimestre",
            "trimestre": "2",
            "anio": "2026",
        },
    )
    assert r_trim.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_trim.streaming_content))) as zf:
        filas = list(
            csv.DictReader(io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";")
        )
        ids_incluidos = {int(f["solicitud_id"]) for f in filas}
        assert ids_incluidos == {
            esc["sol_pagada_ana"].pk,
            esc["sol_impaga_pres"].pk,
            esc["sol_impaga_obs"].pk,
            esc["sol_sin_adjuntos"].pk,
        }
        assert esc["sol_pagada_bruno"].pk not in ids_incluidos

    # 2. Filtro atencion=1 (para gastos_operacion: PRESENTADA y POSTERGADA ajenas ->
    #    sol_impaga_pres + sol_sin_adjuntos)
    r_atencion = cliente.post(
        url_zip,
        {
            "modo": "filtradas",
            "atencion": "1",
        },
    )
    assert r_atencion.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_atencion.streaming_content))) as zf:
        filas = list(
            csv.DictReader(io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";")
        )
        ids_atencion = {int(f["solicitud_id"]) for f in filas}
        assert ids_atencion == {esc["sol_impaga_pres"].pk, esc["sol_sin_adjuntos"].pk}

    # 3. Filtro combinado #318 tipo_fecha=pago + periodo=mes + q
    r_pago_q = cliente.post(
        url_zip,
        {
            "modo": "filtradas",
            "tipo_fecha": "pago",
            "periodo": "mes",
            "mes": "10",
            "anio": "2026",
            "q": "Metrología",
        },
    )
    assert r_pago_q.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_pago_q.streaming_content))) as zf:
        filas = list(
            csv.DictReader(io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";")
        )
        assert {int(f["solicitud_id"]) for f in filas} == {esc["sol_pagada_bruno"].pk}
        assert filas[0]["estado_solicitud"] == "Pagada"


# ---------------------------------------------------------------------------
# 3. Seguridad, permisos, documentos_visibles, límites defensivos y 0 queries extra
# ---------------------------------------------------------------------------


def test_zip_bandeja_permisos_csrf_documentos_visibles_y_limites(
    settings, tmp_path, monkeypatch
):
    from gastos import zip_documental

    esc = _escenario_319(settings, tmp_path)
    url_zip = reverse("gastos:bandeja_documentos_zip")
    url_lista = reverse("gastos:lista")

    # Sin documentos.recuperar_contenido (gastos_lectura): 403 y sin controles en bandeja
    c_lectura = Client()
    c_lectura.force_login(esc["solo_lectura"])
    assert c_lectura.post(url_zip, {"modo": "filtradas"}).status_code == 403
    html_lectura = c_lectura.get(url_lista).content.decode("utf-8")
    assert 'id="form-zip-bandeja"' not in html_lectura
    assert "Descargar ZIP seleccionadas" not in html_lectura

    # Sin gastos.consultar_todas (solo documentos_descarga): 403
    c_docs = Client()
    c_docs.force_login(esc["solo_docs"])
    assert c_docs.post(url_zip, {"modo": "filtradas"}).status_code == 403

    # Sin documentos.consultar_metadatos: descarga funciona pero omite estado_revision en indice.csv
    coop_sin_meta = _usuario("coop_sin_meta_319", "gastos_lectura", "documentos_descarga")
    c_sin_meta = Client()
    c_sin_meta.force_login(coop_sin_meta)
    r_sin_meta = c_sin_meta.post(
        url_zip,
        {"modo": "seleccionadas", "solicitudes": [str(esc["sol_impaga_pres"].pk)]},
    )
    assert r_sin_meta.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_sin_meta.streaming_content))) as zf:
        filas_sm = list(
            csv.DictReader(io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";")
        )
        assert len(filas_sm) == 1
        assert filas_sm[0]["estado_revision"] == ""

    # Operario autorizado: GET -> 405, POST sin CSRF -> 403
    c_op = Client(enforce_csrf_checks=True)
    c_op.force_login(esc["operario"])
    assert c_op.get(url_zip).status_code == 405
    assert c_op.post(url_zip, {"modo": "filtradas"}).status_code == 403
    c_op.get(url_lista)
    token = c_op.cookies["csrftoken"].value

    # Selección vacía -> 302 con warning visible en /gastos/
    r_vacio_sel = c_op.post(
        url_zip, {"modo": "seleccionadas", "q": "Insumos"}, HTTP_X_CSRFTOKEN=token
    )
    assert r_vacio_sel.status_code == 302
    assert "q=Insumos" in r_vacio_sel["Location"]
    r_redir = c_op.get(r_vacio_sel["Location"])
    assert "Seleccioná al menos una solicitud" in r_redir.content.decode("utf-8")

    # Conjunto sin ningún documento descargable -> 302 con warning claro, sin 500
    r_sin_docs = c_op.post(
        url_zip,
        {"modo": "seleccionadas", "solicitudes": [str(esc["sol_sin_adjuntos"].pk)]},
        HTTP_X_CSRFTOKEN=token,
    )
    assert r_sin_docs.status_code == 302
    assert "No hay documentos vigentes disponibles" in c_op.get(
        r_sin_docs["Location"]
    ).content.decode("utf-8")

    # Filtrado estricto por documentos_visibles(actor): excluir doc_fact_ana vía monkeypatch
    orig_visibles = zip_documental.documentos_visibles
    doc_oculto_id = esc["doc_fact_ana"].pk
    monkeypatch.setattr(
        zip_documental,
        "documentos_visibles",
        lambda actor: orig_visibles(actor).exclude(pk=doc_oculto_id),
    )
    r_filtrado_doc = c_op.post(
        url_zip,
        {"modo": "seleccionadas", "solicitudes": [str(esc["sol_pagada_ana"].pk)]},
        HTTP_X_CSRFTOKEN=token,
    )
    assert r_filtrado_doc.status_code == 200
    with ZipFile(io.BytesIO(b"".join(r_filtrado_doc.streaming_content))) as zf:
        nombres = zf.namelist()
        assert not any("factura_norte" in n for n in nombres)
        assert any("banco_norte" in n for n in nombres)
        csv_txt = zf.read("indice.csv").decode("utf-8-sig")
        assert "factura_norte" not in csv_txt
    monkeypatch.setattr(zip_documental, "documentos_visibles", orig_visibles)

    # Límites defensivos: tope de solicitudes, tope de documentos y tope de bytes (sin 500)
    monkeypatch.setattr(zip_documental, "MAX_SOLICITUDES_ZIP_BANDEJA", 1)
    r_lim_sol = c_op.post(url_zip, {"modo": "filtradas"}, HTTP_X_CSRFTOKEN=token)
    assert r_lim_sol.status_code == 302
    assert "límite operativo de 1 solicitudes" in c_op.get(r_lim_sol["Location"]).content.decode(
        "utf-8"
    )
    monkeypatch.setattr(zip_documental, "MAX_SOLICITUDES_ZIP_BANDEJA", 250)

    monkeypatch.setattr(zip_documental, "MAX_DOCUMENTOS_ZIP_BANDEJA", 1)
    r_lim_doc = c_op.post(
        url_zip,
        {"modo": "seleccionadas", "solicitudes": [str(esc["sol_impaga_obs"].pk)]},
        HTTP_X_CSRFTOKEN=token,
    )
    assert r_lim_doc.status_code == 302
    assert "límite operativo de 1 documentos" in c_op.get(r_lim_doc["Location"]).content.decode(
        "utf-8"
    )
    monkeypatch.setattr(zip_documental, "MAX_DOCUMENTOS_ZIP_BANDEJA", 1000)

    monkeypatch.setattr(zip_documental, "MAX_BYTES_ZIP_BANDEJA", 5)
    r_lim_bytes = c_op.post(
        url_zip,
        {"modo": "seleccionadas", "solicitudes": [str(esc["sol_impaga_pres"].pk)]},
        HTTP_X_CSRFTOKEN=token,
    )
    assert r_lim_bytes.status_code == 302
    assert "límite operativo de 100 MiB" in c_op.get(r_lim_bytes["Location"]).content.decode(
        "utf-8"
    )


def test_bandeja_con_permiso_zip_no_agrega_queries(
    settings, tmp_path, django_assert_num_queries
):
    esc = _escenario_319(settings, tmp_path)
    cliente = Client()
    cliente.force_login(esc["operario"])

    # Mismo presupuesto exacto de 7 queries (sin consultas extra por barra ZIP ni checkboxes).
    with django_assert_num_queries(7):
        resp = cliente.get(reverse("gastos:lista"))
    assert resp.status_code == 200
    assert resp.context["puede_descargar_rendicion"] is True


# ---------------------------------------------------------------------------
# 4. Navegador Playwright Chromium simulado (1280x800, 390x844, teclado y sin JS)
# ---------------------------------------------------------------------------


def _lanzar_navegador(playwright: Any) -> Any:
    exe = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", "").strip()
    if exe:
        return playwright.chromium.launch(executable_path=exe, headless=True)
    for kwargs in (
        {"headless": True},
        {"channel": "chrome", "headless": True},
        {"channel": "msedge", "headless": True},
    ):
        try:
            return playwright.chromium.launch(**kwargs)
        except Exception:
            continue
    return playwright.chromium.launch(headless=True)


def _crear_contexto(
    browser: Any,
    live_server: Any,
    session_id: str,
    *,
    width: int,
    height: int,
    color_scheme: str = "light",
    java_script_enabled: bool = True,
) -> Any:
    host = live_server.url.split("://")[1].split(":")[0]
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=color_scheme,
        java_script_enabled=java_script_enabled,
        accept_downloads=True,
    )
    context.add_cookies(
        [{"name": "sessionid", "value": session_id, "domain": host, "path": "/"}]
    )
    return context


@pytest.mark.django_db(transaction=True)
def test_issue319_navegador_escritorio_movil_teclado_y_sin_js(
    live_server, settings, tmp_path
):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    esc = _escenario_319(settings, tmp_path)
    cliente_login = Client()
    cliente_login.force_login(esc["operario"])
    session_id = cliente_login.cookies["sessionid"].value

    url_bandeja = live_server.url + reverse("gastos:lista")
    url_rend = live_server.url + reverse("gastos:rendicion_mensual") + "?anio=2026&mes=10"
    sin_desborde = (
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )

    with sync_playwright() as playwright:
        browser = _lanzar_navegador(playwright)
        try:
            # 1. Escritorio 1280x800 + teclado + estado progresivo JS
            ctx_desk = _crear_contexto(
                browser, live_server, session_id, width=1280, height=800
            )
            try:
                page = ctx_desk.new_page()
                errores: list[Any] = []
                page.on("pageerror", lambda err: errores.append(err))

                resp = page.goto(url_bandeja)
                assert resp and resp.status == 200
                assert page.evaluate(sin_desborde)
                btn_sel = page.get_by_role("button", name="Descargar ZIP seleccionadas")
                btn_fil = page.get_by_role("button", name="Descargar ZIP filtradas")
                assert btn_sel.is_visible()
                assert btn_fil.is_visible()
                # Ningún botón ZIP compite con btn-primary
                assert "btn-primary" not in (btn_sel.get_attribute("class") or "")
                assert "btn-primary" not in (btn_fil.get_attribute("class") or "")

                # Altura compacta escritorio (32-36px)
                box_sel = btn_sel.bounding_box()
                assert box_sel is not None and 31 <= box_sel["height"] <= 38

                # Clic en el label de selección marca la fila sin abrir el panel rápido (<dialog>)
                primera_label = page.locator(".bandeja-check-label").first
                primera_casilla = page.locator("[data-zip-fila]").first
                primera_label.click()
                assert primera_casilla.is_checked()
                assert page.locator("dialog.bandeja-panel[open]").count() == 0
                assert "1 seleccionada" in page.locator("[data-zip-estado]").inner_text()

                # Navegación por teclado (Space) desmarca y vuelve a marcar
                primera_casilla.focus()
                page.keyboard.press("Space")
                assert not primera_casilla.is_checked()
                page.keyboard.press("Space")
                assert primera_casilla.is_checked()

                page.locator("[data-zip-seleccionar-todas]").check()
                assert "5 seleccionadas" in page.locator("[data-zip-estado]").inner_text()

                # Rendición contable 1280x800: abrir filtros y probar solicitante + proveedor
                resp_r = page.goto(url_rend)
                assert resp_r and resp_r.status == 200
                assert page.evaluate(sin_desborde)
                page.get_by_text("Filtros contables y opciones del paquete").click()
                assert page.locator("#id_solicitante_combobox").is_visible()
                assert page.locator("#id_proveedor").is_visible()
                box_sol = page.locator("#id_solicitante_combobox").bounding_box()
                box_prov = page.locator("#id_proveedor").bounding_box()
                assert box_sol is not None and 32 <= box_sol["height"] <= 38
                assert box_prov is not None and 32 <= box_prov["height"] <= 38
                assert page.evaluate(sin_desborde)
                assert errores == []
            finally:
                ctx_desk.close()

            # 2. Móvil 390x844 (claro y oscuro): overflow 0px y objetivos táctiles >= 44px
            for tema in ("light", "dark"):
                ctx_mob = _crear_contexto(
                    browser,
                    live_server,
                    session_id,
                    width=390,
                    height=844,
                    color_scheme=tema,
                )
                try:
                    page = ctx_mob.new_page()
                    errores_mob: list[Any] = []
                    page.on("pageerror", lambda err, lista=errores_mob: lista.append(err))

                    resp = page.goto(url_bandeja)
                    assert resp and resp.status == 200
                    assert page.evaluate(sin_desborde), ("bandeja", tema)

                    for selector in (
                        'button[name="modo"][value="seleccionadas"]',
                        'button[name="modo"][value="filtradas"]',
                        ".bandeja-zip-todo",
                        ".bandeja-check-label",
                    ):
                        box = page.locator(selector).first.bounding_box()
                        assert box is not None and box["height"] >= 44, (selector, tema, box)

                    resp_r = page.goto(url_rend)
                    assert resp_r and resp_r.status == 200
                    page.get_by_text("Filtros contables y opciones del paquete").click()
                    assert page.evaluate(sin_desborde), ("rendicion", tema)
                    for sel_rend in ("#id_solicitante_combobox", "#id_proveedor"):
                        box_r = page.locator(sel_rend).bounding_box()
                        assert box_r is not None and box_r["height"] >= 44, (sel_rend, tema, box_r)
                    assert errores_mob == []
                finally:
                    ctx_mob.close()

            # 3. Sin JS: descarga ZIP seleccionadas y filtradas en /gastos/ + filtros en rendición
            ctx_nojs = _crear_contexto(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                java_script_enabled=False,
            )
            try:
                page = ctx_nojs.new_page()
                page.goto(url_bandeja)
                assert page.evaluate(sin_desborde)
                # El toggle dependiente de JS no se muestra sin JS
                assert not page.locator(".bandeja-zip-todo").is_visible()

                # Seleccionar solicitud impaga y descargar ZIP seleccionadas sin JS
                sol_impaga_id = esc["sol_impaga_pres"].pk
                page.locator(f'input[name="solicitudes"][value="{sol_impaga_id}"]').check()
                with page.expect_download() as dl_sel_info:
                    page.get_by_role("button", name="Descargar ZIP seleccionadas").click()
                dl_sel = dl_sel_info.value
                assert dl_sel.suggested_filename.startswith("gastos_documentos_seleccionadas_")
                ruta_sel = dl_sel.path()
                assert ruta_sel is not None
                with ZipFile(ruta_sel) as zf:
                    assert "indice.csv" in zf.namelist()
                    assert any(
                        n.startswith(f"solicitud_{sol_impaga_id}/") for n in zf.namelist()
                    )

                # Filtrar en bandeja sin JS (?estado=observada) y descargar ZIP filtradas
                page.goto(url_bandeja + "?estado=observada")
                assert page.evaluate(sin_desborde)
                with page.expect_download() as dl_fil_info:
                    page.get_by_role("button", name="Descargar ZIP filtradas").click()
                dl_fil = dl_fil_info.value
                assert dl_fil.suggested_filename.startswith("gastos_documentos_filtradas_")
                ruta_fil = dl_fil.path()
                assert ruta_fil is not None
                with ZipFile(ruta_fil) as zf:
                    filas_fil = list(
                        csv.DictReader(
                            io.StringIO(zf.read("indice.csv").decode("utf-8-sig")), delimiter=";"
                        )
                    )
                    assert {int(f["solicitud_id"]) for f in filas_fil} == {
                        esc["sol_impaga_obs"].pk
                    }

                # Rendición contable sin JS: filtrar por solicitante y proveedor
                page.goto(url_rend)
                page.get_by_text("Filtros contables y opciones del paquete").click()
                page.get_by_label("Solicitante").select_option(str(esc["sol_bruno"].pk))
                page.get_by_label("Proveedor o CUIT").fill("30715556669")
                page.get_by_role("button", name="Consultar período").click()
                assert page.locator("#rendicion-cantidad-pagos").inner_text() == "1"
                assert page.evaluate(sin_desborde)
            finally:
                ctx_nojs.close()
        finally:
            browser.close()
