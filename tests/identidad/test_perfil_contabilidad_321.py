"""Pruebas integrales de Issue #321: Perfil Contabilidad de solo lectura global y descargas."""

from __future__ import annotations

import csv
import io
import os
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from comunes.services import registrar_cabecera_gasto
from documentos.models import Documento, RevisionDocumento
from documentos.services import almacenamiento
from facturacion.cobros import registrar_cobro
from facturacion.comprobantes import registrar_comprobante
from facturacion.models import (
    ComprobanteExterno,
    EnvioComprobante,
    EventoPublicoFacturacion,
    SolicitudFacturacion,
)
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from gastos.models import (
    CentroCosto,
    EstadoSolicitud,
    PagoExterno,
    RevisionDatosTransferencia,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.models_historicos import (
    IndiceIPCMensual,
    LoteImportacionHistorica,
    RegistroGastoHistorico,
)
from identidad.models import CambioPerfilesCuentaLocal, CuentaLocal
from identidad.perfiles_usuarios import (
    PERFILES_CATALOGO,
    PERFILES_POR_CLAVE,
    cambiar_perfiles_cuenta,
    generar_referencia_perfiles,
)
from identidad.services import (
    GROUP_CAPABILITIES,
    KNOWN_CAPABILITIES,
    actor_para_usuario,
)
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import activar_identidad_local

pytestmark = pytest.mark.django_db(transaction=True)

TZ_AR = ZoneInfo("America/Argentina/Buenos_Aires")
CLAVE_SINTETICA = "ClaveSintetica321!"
PDF_MINIMO = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
CBU_SECRETO_SINTETICO = "2850590940090418135201"
CORREO_BANCO_SINTETICO = "tesoreria.secreta.321@example.invalid"
SIN_DESBORDE = "document.documentElement.scrollWidth <= document.documentElement.clientWidth"

CAPACIDADES_CONTABILIDAD_ESPERADAS = frozenset(
    {
        "gastos.consultar_todas",
        "gastos.consultar_adjuntos",
        "facturacion.consultar_todas",
        "documentos.consultar_metadatos",
        "documentos.ver_metadatos",
        "documentos.recuperar_contenido",
        "documentos.descargar",
    }
)


def _pdf_upload(nombre: str = "respaldo_321.pdf", cuerpo: bytes = PDF_MINIMO) -> SimpleUploadedFile:
    return SimpleUploadedFile(nombre, cuerpo, "application/pdf")


def _extraer_referencia(html: str) -> str:
    match = re.search(r'name="referencia"\s+value="([^"]*)"', html)
    assert match is not None, "No se encontró el campo oculto referencia en el HTML."
    return match.group(1)


def _crear_cuenta(
    username: str,
    nombre: str,
    *,
    area: str = "",
    grupos: tuple[str, ...] = (),
    estado: str = CuentaLocal.Estado.APROBADA,
) -> CuentaLocal:
    email = f"{username}@example.invalid"
    user = get_user_model().objects.create_user(
        username=username,
        email=email,
        password=CLAVE_SINTETICA,
        first_name=nombre.split()[0] if nombre else username,
        last_name=" ".join(nombre.split()[1:]) if len(nombre.split()) > 1 else "",
        is_active=True,
    )
    for nombre_grupo in grupos:
        grupo, _ = Group.objects.get_or_create(name=nombre_grupo)
        user.groups.add(grupo)
    return CuentaLocal.objects.create(
        user=user,
        email=email,
        nombre_completo=nombre,
        area_habitual=area,
        estado=estado,
        email_verificado_en=timezone.now(),
        decidida_en=timezone.now(),
    )


def _guardar_doc_gasto(
    *,
    solicitud: SolicitudGasto,
    autor: Any,
    tipo: str,
    procedencia: str,
    nombre: str,
    contenido: bytes = PDF_MINIMO,
) -> Documento:
    base = registrar_cabecera_gasto(solicitud)
    ruta = almacenamiento().save(f"test_321/{uuid4().hex}.pdf", ContentFile(contenido))
    return Documento.objects.create(
        solicitud_gasto=solicitud,
        tramite_base=base,
        tipo=tipo,
        procedencia=procedencia,
        archivo=ruta,
        nombre_original=nombre,
        formato="application/pdf",
        tamano=len(contenido),
        sha256="a" * 64,
        autor=autor,
        version=1,
    )


def _leer_zip(response: Any) -> tuple[set[str], dict[str, bytes], list[dict[str, str]]]:
    crudo = b"".join(response.streaming_content) if response.streaming else response.content
    with ZipFile(io.BytesIO(crudo)) as zf:
        nombres = set(zf.namelist())
        archivos = {n: zf.read(n) for n in nombres}
    assert "indice.csv" in archivos
    filas = list(
        csv.DictReader(io.StringIO(archivos["indice.csv"].decode("utf-8-sig")), delimiter=";")
    )
    return nombres, archivos, filas


def _escenario_completo_321(settings: Any, tmp_path: Any) -> dict[str, Any]:
    """Construye un escenario sintético con Gastos, Facturación, Documentos e Históricos."""
    activar_identidad_local(settings)
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "privado_321"

    admin = _crear_cuenta(
        "admin_321",
        "Admin Local 321",
        area="Administración",
        grupos=("local_administracion",),
    )
    contabilidad = _crear_cuenta(
        "contabilidad_321",
        "Cra. Lucía Contable",
        area="Contabilidad",
        grupos=("contabilidad",),
    )
    solicitante = _crear_cuenta(
        "solicitante_321",
        "Ing. Martín Solicitante",
        area="Laboratorio",
        grupos=("local_solicitante",),
    )
    operador = _crear_cuenta(
        "operador_321",
        "Cdor. Sergio Operación",
        area="Tesorería",
        grupos=(
            "gastos_operacion",
            "gastos_pago",
            "gastos_cierre",
            "facturacion_operacion",
            "facturacion_verificacion_cobros",
            "facturacion_resolucion",
            "documentos_aporte",
            "documentos_revision",
            "documentos_metadatos",
            "documentos_descarga",
        ),
    )

    centro = CentroCosto.objects.create(
        codigo="CC-321-LAB",
        nombre="Laboratorio Sintético 321",
        activo=True,
    )

    # 1. Gasto pagado con comprobante bancario, constancia ATP, factura proveedor y datos SPEC-013
    gasto_pagado = crear_gasto_sintetico(
        solicitante=solicitante.user,
        centro_costo=centro,
        concepto="Compra equipos sintéticos 321",
        monto_estimado=Decimal("150000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        estado=EstadoSolicitud.ACEPTADA,
    )
    RevisionDatosTransferencia.objects.create(
        solicitud=gasto_pagado,
        numero_revision=1,
        actor=solicitante.user,
        titular_nombre="Proveedor Sintético Norte S.R.L.",
        identificacion="30-71555666-9",
        cbu_alias=CBU_SECRETO_SINTETICO,
        correo_comprobante=CORREO_BANCO_SINTETICO,
        centro_costo=centro.nombre,
    )
    doc_factura_prov = _guardar_doc_gasto(
        solicitud=gasto_pagado,
        autor=solicitante.user,
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="factura_proveedor_321.pdf",
        contenido=b"%PDF-1.4\nFACTURA-PROVEEDOR-321\n%%EOF\n",
    )
    doc_banco = _guardar_doc_gasto(
        solicitud=gasto_pagado,
        autor=operador.user,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
        nombre="comprobante_bancario_321.pdf",
        contenido=b"%PDF-1.4\nBANCO-321\n%%EOF\n",
    )
    doc_atp = _guardar_doc_gasto(
        solicitud=gasto_pagado,
        autor=operador.user,
        tipo=Documento.Tipo.CONSTANCIA_RETENCION_ATP,
        procedencia=Documento.Procedencia.EXTERNO_ATP,
        nombre="constancia_atp_321.pdf",
        contenido=b"%PDF-1.4\nATP-321\n%%EOF\n",
    )
    PagoExterno.objects.create(
        solicitud=gasto_pagado,
        importe=Decimal("145000.00"),
        monto_bruto=Decimal("150000.00"),
        monto_retencion_atp=Decimal("5000.00"),
        fecha_pago=date(2026, 10, 15),
        referencia_externa="OP-BNA-321",
        referencia_atp="ATP-321-001",
        referencia_documental=f"doc:{doc_factura_prov.pk}",
        huella_idempotencia="1" * 64,
        comprobante_bancario=doc_banco,
        constancia_atp=doc_atp,
    )

    # 2. Gasto impago presentado con presupuesto proforma (para ZIP bandeja #319)
    gasto_impago = crear_gasto_sintetico(
        solicitante=solicitante.user,
        centro_costo=centro,
        concepto="Insumos impagos sintéticos 321",
        monto_estimado=Decimal("42500.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        estado=EstadoSolicitud.PRESENTADA,
    )
    doc_presupuesto = _guardar_doc_gasto(
        solicitud=gasto_impago,
        autor=solicitante.user,
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="presupuesto_321.pdf",
        contenido=b"%PDF-1.4\nPRESUPUESTO-321\n%%EOF\n",
    )

    # 3. Gasto con deuda documental (pagado sin factura definitiva)
    gasto_deuda = crear_gasto_sintetico(
        solicitante=solicitante.user,
        centro_costo=centro,
        concepto="Compra con deuda documental 321",
        monto_estimado=Decimal("30000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        estado=EstadoSolicitud.ACEPTADA,
    )
    doc_pres_deuda = _guardar_doc_gasto(
        solicitud=gasto_deuda,
        autor=solicitante.user,
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.SOLICITANTE,
        nombre="presupuesto_deuda_321.pdf",
    )
    doc_banco_deuda = _guardar_doc_gasto(
        solicitud=gasto_deuda,
        autor=operador.user,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        procedencia=Documento.Procedencia.EXTERNO_BANCO,
        nombre="banco_deuda_321.pdf",
    )
    PagoExterno.objects.create(
        solicitud=gasto_deuda,
        importe=Decimal("30000.00"),
        monto_bruto=Decimal("30000.00"),
        monto_retencion_atp=Decimal("0.00"),
        fecha_pago=date(2026, 10, 10),
        referencia_externa="OP-DEUDA-321",
        referencia_documental=f"doc:{doc_pres_deuda.pk}",
        huella_idempotencia="2" * 64,
        comprobante_bancario=doc_banco_deuda,
    )

    # 4. Facturación con factura Xubio, nota de débito y comprobante de cobro
    actor_sol = actor_para_usuario(solicitante.user)
    actor_op = actor_para_usuario(operador.user)
    assert actor_sol is not None and actor_op is not None

    datos_fac = {
        "presento_comprobante_pago": False,
        "nombre_solicitante": "Ing. Martín Solicitante",
        "cuit_receptor": "30712345671",
        "nombre_receptor": "Empresa Receptora Sintética S.A.",
        "condicion_iva": "IVA_RESPONSABLE_INSCRIPTO",
        "email_envio_factura": "receptor.321@example.invalid",
        "detalle_factura": "Ensayo de laboratorio sintético #321",
        "importe_factura": "85000.00",
        "producto_servicio": "ANALISIS",
        "centro_costo": "GISTAQ",
        "modalidad_cobro": "CUENTA_CORRIENTE",
        "observaciones": "Observación sintética 321",
    }
    with patch(
        "facturacion.workflow.timezone.now",
        return_value=datetime(2026, 10, 12, 11, 0, tzinfo=TZ_AR),
    ):
        sol_fac = presentar_solicitud_facturacion(
            actor=actor_sol,
            datos=datos_fac,
            token_presentacion=emitir_token(actor_sol),
        )

    comprobante_fac = registrar_comprobante(
        actor=actor_op,
        numero_publico=sol_fac.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "C",
            "punto_venta": "1",
            "numero": "32101",
            "fecha_emision": "2026-10-13",
            "importe": "85000.00",
        },
        archivo_pdf=_pdf_upload(
            "factura_xubio_321.pdf", b"%PDF-1.4\nFACTURA-XUBIO-321\n%%EOF\n"
        ),
    )
    nota_fac = registrar_comprobante(
        actor=actor_op,
        numero_publico=sol_fac.pk,
        datos={
            "tipo": "NOTA_DEBITO",
            "cuit_emisor": "30712345671",
            "letra": "C",
            "punto_venta": "1",
            "numero": "32102",
            "fecha_emision": "2026-10-14",
            "importe": "5000.00",
        },
        archivo_pdf=_pdf_upload("nota_debito_321.pdf", b"%PDF-1.4\nNOTA-DEBITO-321\n%%EOF\n"),
    )
    cobro_fac = registrar_cobro(
        actor=actor_sol,
        numero=sol_fac.pk,
        datos={
            "medio": "BNA_COMUN",
            "numero_operacion": "COB-321-001",
            "fecha_operacion": "2026-10-16",
            "importe": "85000.00",
        },
        archivo=_pdf_upload("comprobante_cobro_321.pdf", b"%PDF-1.4\nCOBRO-321\n%%EOF\n"),
    )

    # Evento público de facturación para probar denegación de reenvío de enlace
    evento_pub = EventoPublicoFacturacion.objects.create(
        nombre="Jornada Sintética 321",
        slug="jornada-sintetica-321",
        centro_costo_defecto="GISTAQ",
        producto_servicio_defecto="ANALISIS",
        creado_por=operador.user,
    )

    # 5. Datos históricos + IPC para probar /gestion/reportes/historicos/
    lote_hist = LoteImportacionHistorica.objects.create(
        circuito="GASTO",
        nombre_archivo="historico_sintetico_321.csv",
        sha256_archivo="b" * 64,
        estado=LoteImportacionHistorica.Estado.ACTIVO,
        fecha_minima=date(2025, 3, 10),
        fecha_maxima=date(2025, 3, 10),
        filas_leidas=1,
        filas_importadas=1,
        filas_duplicadas=0,
        filas_error=0,
        importado_por=operador.user,
    )
    RegistroGastoHistorico.objects.create(
        lote=lote_hist,
        huella_fila="h" * 64,
        fecha=date(2025, 3, 10),
        anio=2025,
        mes=3,
        importe_nominal=Decimal("90000.00"),
        centro_costo=centro,
        centro_costo_origen=centro.nombre,
        concepto_resumen="Movimiento histórico sintético 321",
        correo_solicitante="hist.321@example.invalid",
    )
    IndiceIPCMensual.objects.create(
        anio=2025,
        mes=3,
        indice_nivel=Decimal("100.0000"),
        fuente="Sintético 321",
        actualizado_por=operador.user,
    )

    return {
        "admin": admin,
        "contabilidad": contabilidad,
        "solicitante": solicitante,
        "operador": operador,
        "centro": centro,
        "gasto_pagado": gasto_pagado,
        "gasto_impago": gasto_impago,
        "gasto_deuda": gasto_deuda,
        "doc_factura_prov": doc_factura_prov,
        "doc_presupuesto": doc_presupuesto,
        "doc_banco": doc_banco,
        "doc_atp": doc_atp,
        "sol_fac": sol_fac,
        "comprobante_fac": comprobante_fac,
        "nota_fac": nota_fac,
        "cobro_fac": cobro_fac,
        "evento_pub": evento_pub,
    }


# ---------------------------------------------------------------------------
# 1. Catálogo, capacidades exactas y asignación/retiro con auditoría
# ---------------------------------------------------------------------------


def test_catalogo_y_capacidades_exactas_de_contabilidad(settings):
    activar_identidad_local(settings)
    assert "contabilidad" in GROUP_CAPABILITIES
    assert GROUP_CAPABILITIES["contabilidad"] == CAPACIDADES_CONTABILIDAD_ESPERADAS
    assert len(GROUP_CAPABILITIES["contabilidad"]) == 7

    assert len(PERFILES_CATALOGO) == 17
    perfil = PERFILES_POR_CLAVE["contabilidad"]
    assert perfil.clave == "contabilidad"
    assert perfil.nombre == "Contabilidad"
    assert perfil.grupo == "contabilidad"
    assert "solo lectura" in perfil.descripcion.lower()

    # Verificar que ninguna capacidad de escritura/operación/administración está presente
    capacidades_prohibidas = KNOWN_CAPABILITIES - CAPACIDADES_CONTABILIDAD_ESPERADAS
    assert GROUP_CAPABILITIES["contabilidad"].isdisjoint(capacidades_prohibidas)

    cuenta = _crear_cuenta("solo_contable_321", "Cra. Ana Contable", grupos=("contabilidad",))
    actor = actor_para_usuario(cuenta.user)
    assert actor is not None
    assert actor.capabilities == CAPACIDADES_CONTABILIDAD_ESPERADAS


def test_asignacion_y_retiro_contabilidad_servicio_y_http_con_auditoria(settings):
    activar_identidad_local(settings)
    admin = _crear_cuenta(
        "admin_asig_321",
        "Admin Asignación",
        area="Administración",
        grupos=("local_administracion",),
    )
    objetivo = _crear_cuenta(
        "usuario_contable_321",
        "Cr. Diego Estudio",
        area="Contabilidad",
        grupos=(),
    )

    # Confirmar 0 migraciones necesarias: eliminar el grupo antes de asignarlo (get_or_create)
    Group.objects.filter(name="contabilidad").delete()
    assert not Group.objects.filter(name="contabilidad").exists()

    # 1. Asignación vía servicio cambiar_perfiles_cuenta
    actor_admin = actor_para_usuario(admin.user)
    assert actor_admin is not None
    ref_alta = generar_referencia_perfiles(objetivo)
    cuenta_alta, ev_alta = cambiar_perfiles_cuenta(
        actor_admin,
        objetivo.pk,
        ["contabilidad"],
        "Alta de estudio contable para control mensual.",
        ref_alta,
    )
    assert ev_alta is not None
    assert ev_alta.perfiles_anteriores == []
    assert ev_alta.perfiles_nuevos == ["contabilidad"]
    assert Group.objects.filter(name="contabilidad").exists()
    assert list(cuenta_alta.user.groups.values_list("name", flat=True)) == ["contabilidad"]

    actor_contable = actor_para_usuario(cuenta_alta.user)
    assert actor_contable is not None
    assert actor_contable.capabilities == CAPACIDADES_CONTABILIDAD_ESPERADAS

    # 2. Retiro vía servicio cambiar_perfiles_cuenta
    ref_baja = generar_referencia_perfiles(cuenta_alta)
    cuenta_baja, ev_baja = cambiar_perfiles_cuenta(
        actor_admin,
        objetivo.pk,
        [],
        "Fin de auditoría contable.",
        ref_baja,
    )
    assert ev_baja is not None
    assert ev_baja.perfiles_anteriores == ["contabilidad"]
    assert ev_baja.perfiles_nuevos == []
    assert list(cuenta_baja.user.groups.values_list("name", flat=True)) == []

    # 3. Asignación y retiro vía HTTP cuentas:usuario_perfiles
    cli_admin = Client()
    cli_admin.force_login(admin.user)
    url_perfiles = reverse("cuentas:usuario_perfiles", args=[objetivo.pk])

    get_resp = cli_admin.get(url_perfiles)
    assert get_resp.status_code == 200
    html_perfiles = get_resp.content.decode()
    assert 'value="contabilidad"' in html_perfiles
    assert "Contabilidad" in html_perfiles
    assert PERFILES_POR_CLAVE["contabilidad"].descripcion in html_perfiles

    ref_http_alta = _extraer_referencia(html_perfiles)
    post_alta = cli_admin.post(
        url_perfiles,
        {
            "perfiles": ["contabilidad"],
            "motivo": "Asignación HTTP Contabilidad #321.",
            "referencia": ref_http_alta,
        },
    )
    assert post_alta.status_code == 302
    assert list(objetivo.user.groups.values_list("name", flat=True)) == ["contabilidad"]

    # Efecto inmediato en la sesión del usuario objetivo
    cli_obj = Client()
    cli_obj.force_login(objetivo.user)
    assert cli_obj.get(reverse("gastos:lista")).status_code == 200
    assert cli_obj.get(reverse("facturacion:lista")).status_code == 200
    assert cli_obj.get(reverse("gestion:reporte_gastos")).status_code == 200
    assert cli_obj.get(reverse("gestion:reporte_facturacion")).status_code == 200

    # Retiro vía HTTP revoca inmediatamente en la siguiente petición
    ref_http_baja = _extraer_referencia(cli_admin.get(url_perfiles).content.decode())
    post_baja = cli_admin.post(
        url_perfiles,
        {
            "perfiles": [],
            "motivo": "Retiro HTTP Contabilidad #321.",
            "referencia": ref_http_baja,
        },
    )
    assert post_baja.status_code == 302
    assert cli_obj.get(reverse("gestion:reporte_gastos")).status_code == 403
    assert cli_obj.get(reverse("gastos:rendicion_mensual")).status_code == 403
    assert cli_obj.get(reverse("facturacion:lista")).status_code == 403
    assert cli_obj.get(reverse("gestion:reporte_facturacion")).status_code == 403

    eventos = list(CambioPerfilesCuentaLocal.objects.filter(cuenta=objetivo).order_by("pk"))
    assert len(eventos) == 4
    assert [e.perfiles_nuevos for e in eventos] == [["contabilidad"], [], ["contabilidad"], []]


# ---------------------------------------------------------------------------
# 2. Matriz completa de accesos, UI solo lectura y descargas 200
# ---------------------------------------------------------------------------


def test_matriz_accesos_200_sidebar_inicio_y_descargas_validas(settings, tmp_path):
    esc = _escenario_completo_321(settings, tmp_path)
    cli = Client()
    cli.force_login(esc["contabilidad"].user)

    # A. Inicio, Mi cuenta, Cambiar contraseña y Avisos
    resp_inicio = cli.get(reverse("cuentas:inicio"))
    assert resp_inicio.status_code == 200
    html_inicio = resp_inicio.content.decode()
    assert resp_inicio.context["perfil_eyebrow"] == "Cooperadora · Contabilidad"
    assert all(k["tono"] == "neutral" for k in resp_inicio.context["kpis_inicio"])
    assert "Por revisar" not in html_inicio
    assert "Por pagar" not in html_inicio
    assert "Por emitir" not in html_inicio

    # Sidebar: Trámites -> Consultar gastos / Consultar facturación, Gestión -> Reportes;
    # sin Usuarios, Permisos ni Configuración
    assert '<span class="app-nl">Consultar gastos</span>' in html_inicio
    assert '<span class="app-nl">Consultar facturación</span>' in html_inicio
    assert '<span class="app-nl">Reportes</span>' in html_inicio
    assert '<span class="app-nl">Solicitud de gasto</span>' not in html_inicio
    assert '<span class="app-nl">Solicitud de facturación</span>' not in html_inicio
    assert '<span class="app-nl">Usuarios</span>' not in html_inicio
    assert '<span class="app-nl">Permisos</span>' not in html_inicio
    assert '<span class="app-nl">Configuración</span>' not in html_inicio
    assert reverse("cuentas:usuarios") not in html_inicio
    assert reverse("gestion:permisos") not in html_inicio
    assert reverse("gestion:configuracion", args=["GASTO"]) not in html_inicio

    # Sin área habitual el encabezado usa "Cooperadora · Consulta"
    sin_area = _crear_cuenta("contable_sin_area_321", "Contable Sin Área", grupos=("contabilidad",))
    cli_sin_area = Client()
    cli_sin_area.force_login(sin_area.user)
    resp_sa = cli_sin_area.get(reverse("cuentas:inicio"))
    assert resp_sa.status_code == 200
    assert resp_sa.context["perfil_eyebrow"] == "Cooperadora · Consulta"

    assert cli.get(reverse("cuentas:estado")).status_code == 200
    assert cli.get(reverse("cuentas:cambiar_clave")).status_code == 200
    assert cli.get(reverse("avisos:lista")).status_code == 200
    resp_rec = cli.get(reverse("avisos:recientes"))
    assert resp_rec.status_code == 200 and resp_rec.json()["ok"] is True
    resp_cnt = cli.get(reverse("avisos:contador"))
    assert resp_cnt.status_code == 200 and "no_leidos" in resp_cnt.json()

    # B. Gastos: bandeja + filtros #318 + detalle + deuda + reportes + rendición + ZIPs
    resp_gl = cli.get(
        reverse("gastos:lista"),
        {"q": "Compra equipos", "tipo_fecha": "pago", "fecha_desde": "2026-10-01",
         "fecha_hasta": "2026-10-31"},
    )
    assert resp_gl.status_code == 200
    assert resp_gl.context["ofrece_atencion"] is False
    assert resp_gl.context["total_atencion"] == 0
    html_gl = resp_gl.content.decode()
    assert "Nueva solicitud" not in html_gl
    assert "bandeja-tab-con-pendientes" not in html_gl
    assert '<span class="bandeja-tab-count">0</span>' in html_gl
    assert "Rendición contable (ZIP)" in html_gl
    assert 'id="form-zip-bandeja"' in html_gl
    assert CBU_SECRETO_SINTETICO not in html_gl
    assert CORREO_BANCO_SINTETICO not in html_gl
    resp_gl_atn = cli.get(reverse("gastos:lista"), {"atencion": "1"})
    assert resp_gl_atn.status_code == 200
    assert list(resp_gl_atn.context["solicitudes"]) == []

    for gasto in (esc["gasto_pagado"], esc["gasto_impago"]):
        resp_gd = cli.get(reverse("gastos:detalle", args=[gasto.pk]))
        assert resp_gd.status_code == 200
        html_gd = resp_gd.content.decode()
        # Sin botones/formularios de escritura ni reversión/pago/cierre/recordatorio/revisión
        assert reverse("gastos:decidir", args=[gasto.pk]) not in html_gd
        assert reverse("gastos:pagar", args=[gasto.pk]) not in html_gd
        assert reverse("gastos:pago_rectificar", args=[gasto.pk]) not in html_gd
        assert reverse("gastos:pago_atp", args=[gasto.pk]) not in html_gd
        assert reverse("gastos:pago_enviar_proveedor", args=[gasto.pk]) not in html_gd
        assert reverse("gastos:cerrar", args=[gasto.pk]) not in html_gd
        assert reverse("gastos:corregir", args=[gasto.pk]) not in html_gd
        assert reverse("gastos:documentos", args=[gasto.pk]) not in html_gd
        assert reverse("gastos:recordatorio_manual", args=[gasto.pk]) not in html_gd
        assert "+ Cargar respaldo comercial" not in html_gd
        assert "Registrar decisión" not in html_gd
        assert "Revertir decisión" not in html_gd
        assert "Enviar recordatorio al solicitante" not in html_gd
        assert ">Revisar<" not in html_gd
        assert "Ver revisión" in html_gd
        assert "Descargar documentos (ZIP)" in html_gd
        # Privacidad bancaria SPEC-013
        assert CBU_SECRETO_SINTETICO not in html_gd
        assert CORREO_BANCO_SINTETICO not in html_gd

    resp_deuda = cli.get(reverse("gastos:deuda_documental"))
    assert resp_deuda.status_code == 200
    assert reverse("gastos:excepciones_urgencia") not in resp_deuda.content.decode()

    for ruta_rep in ("gastos:reporte_cuatrimestral", "gestion:reporte_gastos"):
        resp_rep = cli.get(reverse(ruta_rep), {"anio": "2026", "corte": "MES", "mes": "10"})
        assert resp_rep.status_code == 200
        assert reverse("gastos:rendicion_mensual") in resp_rep.content.decode()

    # Rendición mensual GET + POST ZIP con filtros #319 y verificación SPEC-013
    url_rend = reverse("gastos:rendicion_mensual")
    resp_rend_get = cli.get(
        url_rend,
        {
            "anio": "2026",
            "mes": "10",
            "solicitante": str(esc["solicitante"].user.pk),
            "proveedor": "30715556669",
        },
    )
    assert resp_rend_get.status_code == 200
    html_rend = resp_rend_get.content.decode()
    assert CBU_SECRETO_SINTETICO not in html_rend
    assert CORREO_BANCO_SINTETICO not in html_rend

    resp_rend_zip = cli.post(
        url_rend,
        {
            "modo_periodo": "mes",
            "anio": "2026",
            "mes": "10",
            "alcance": "pagados",
            "organizacion": "fecha",
            "solicitante": str(esc["solicitante"].user.pk),
            "proveedor": "30715556669",
            "incluir": ["banco", "atp", "factura_proveedor", "otros_respaldos"],
        },
    )
    assert resp_rend_zip.status_code == 200
    assert resp_rend_zip["Content-Type"] == "application/zip"
    nombres_rend, archivos_rend, _ = _leer_zip(resp_rend_zip)
    assert "resumen_rendicion.xlsx" in nombres_rend
    assert any("comprobante_bancario_321" in n for n in nombres_rend)
    assert any("constancia_atp_321" in n for n in nombres_rend)
    assert any("factura_proveedor_321" in n for n in nombres_rend)
    # SPEC-013: ni CSV ni XLSX contienen CBU/alias ni correo de comprobante
    assert CBU_SECRETO_SINTETICO not in archivos_rend["indice.csv"].decode("utf-8-sig")
    assert CORREO_BANCO_SINTETICO not in archivos_rend["indice.csv"].decode("utf-8-sig")
    wb = load_workbook(io.BytesIO(archivos_rend["resumen_rendicion.xlsx"]), read_only=True)
    texto_xlsx = " ".join(
        str(celda)
        for hoja in wb.worksheets
        for fila in hoja.iter_rows(values_only=True)
        for celda in fila
        if celda is not None
    )
    wb.close()
    assert CBU_SECRETO_SINTETICO not in texto_xlsx
    assert CORREO_BANCO_SINTETICO not in texto_xlsx

    # ZIP individual de solicitud de gasto
    resp_doc_zip = cli.post(reverse("gastos:documentos_zip", args=[esc["gasto_pagado"].pk]))
    assert resp_doc_zip.status_code == 200
    assert resp_doc_zip["Content-Type"] == "application/zip"
    nombres_ind, _, _ = _leer_zip(resp_doc_zip)
    assert any("factura_proveedor_321" in n for n in nombres_ind)

    # ZIP bandeja gastos #319: seleccionadas (incluyendo impaga) + filtradas
    url_g_zip = reverse("gastos:bandeja_documentos_zip")
    resp_gz_sel = cli.post(
        url_g_zip,
        {
            "modo": "seleccionadas",
            "solicitudes": [str(esc["gasto_pagado"].pk), str(esc["gasto_impago"].pk)],
        },
    )
    assert resp_gz_sel.status_code == 200
    nombres_gz_sel, _, filas_gz_sel = _leer_zip(resp_gz_sel)
    assert any(n.startswith(f"solicitud_{esc['gasto_impago'].pk}/") for n in nombres_gz_sel)
    assert any(n.startswith(f"solicitud_{esc['gasto_pagado'].pk}/") for n in nombres_gz_sel)
    assert {int(f["solicitud_id"]) for f in filas_gz_sel} == {
        esc["gasto_pagado"].pk,
        esc["gasto_impago"].pk,
    }

    resp_gz_fil = cli.post(url_g_zip, {"modo": "filtradas", "estado": "presentada"})
    assert resp_gz_fil.status_code == 200
    _, _, filas_gz_fil = _leer_zip(resp_gz_fil)
    assert {int(f["solicitud_id"]) for f in filas_gz_fil} == {esc["gasto_impago"].pk}

    # C. Facturación: bandeja + filtros #318/#320 + detalle + PDF + ZIP bandeja + reporte + #241
    resp_fl = cli.get(
        reverse("facturacion:lista"),
        {"centro_costo": "GISTAQ", "solicitante": "Martín", "receptor": "30-71234567-1"},
    )
    assert resp_fl.status_code == 200
    assert resp_fl.context["ofrece_atencion"] is False
    assert resp_fl.context["total_atencion"] == 0
    html_fl = resp_fl.content.decode()
    assert "bandeja-tab-con-pendientes" not in html_fl
    assert '<span class="bandeja-tab-count">0</span>' in html_fl
    assert "Nueva solicitud" not in html_fl
    assert "Xubio y lotes" not in html_fl
    assert "Eventos" not in html_fl
    assert "Importar planilla" not in html_fl
    assert 'id="form-zip-facturacion"' in html_fl
    assert "Descargar documentación (ZIP)" in html_fl
    resp_fl_atn = cli.get(reverse("facturacion:lista"), {"atencion": "1"})
    assert resp_fl_atn.status_code == 200
    assert 'data-resumen="' not in resp_fl_atn.content.decode()

    sol_fac = esc["sol_fac"]
    comp = esc["comprobante_fac"]
    cob = esc["cobro_fac"]
    resp_fd = cli.get(reverse("facturacion:detalle", args=[sol_fac.pk]))
    assert resp_fd.status_code == 200
    html_fd = resp_fd.content.decode()
    assert reverse("facturacion:exportar_pdf", args=[sol_fac.pk]) in html_fd
    assert "Ver revisión" in html_fd
    # Sin acciones de escritura/operación en detalle de facturación
    for ruta_prohibida in (
        reverse("facturacion:observar", args=[sol_fac.pk]),
        reverse("facturacion:registrar_comprobante", args=[sol_fac.pk]),
        reverse("facturacion:modificar_comprobante", args=[sol_fac.pk, comp.pk]),
        reverse("facturacion:registrar_cobro", args=[sol_fac.pk]),
        reverse("facturacion:verificar_cobro", args=[sol_fac.pk, cob.pk]),
        reverse("facturacion:rectificar_cobro", args=[sol_fac.pk, cob.pk]),
        reverse("facturacion:corregir_cobro", args=[sol_fac.pk, cob.pk]),
        reverse("facturacion:resolver", args=[sol_fac.pk]),
        reverse("facturacion:declarar_envio", args=[sol_fac.pk, comp.pk]),
        reverse("facturacion:enviar_comprobante_correo", args=[sol_fac.pk, comp.pk]),
        reverse("facturacion:emitir_xubio", args=[sol_fac.pk]),
        reverse("facturacion:vincular_xubio", args=[sol_fac.pk]),
        reverse("facturacion:reenviar_enlace_seguimiento", args=[sol_fac.pk]),
    ):
        assert ruta_prohibida not in html_fd
    assert "Revisar documento" not in html_fd
    assert "Abrir revisión" not in html_fd

    # Exportar PDF de solicitud de facturación
    resp_pdf = cli.get(reverse("facturacion:exportar_pdf", args=[sol_fac.pk]))
    assert resp_pdf.status_code == 200
    assert resp_pdf["Content-Type"] == "application/pdf"
    assert resp_pdf.content.startswith(b"%PDF-")

    # ZIP bandeja facturación #320 con las 4 categorías (seleccionadas y filtradas)
    url_f_zip = reverse("facturacion:descarga_zip_bandeja")
    cats_4 = ["facturas", "notas", "comprobantes_pago", "pdf_resumen"]
    resp_fz_sel = cli.post(
        url_f_zip,
        {"modo": "seleccionadas", "solicitudes": [str(sol_fac.pk)], "categorias": cats_4},
    )
    assert resp_fz_sel.status_code == 200
    assert resp_fz_sel["Content-Type"] == "application/zip"
    nombres_fz, archivos_fz, filas_fz = _leer_zip(resp_fz_sel)
    assert f"solicitud_{sol_fac.pk}/resumen_solicitud_{sol_fac.pk}.pdf" in nombres_fz
    assert {f["categoria"] for f in filas_fz} == set(cats_4)
    assert archivos_fz[f"solicitud_{sol_fac.pk}/resumen_solicitud_{sol_fac.pk}.pdf"].startswith(
        b"%PDF-"
    )

    resp_fz_fil = cli.post(
        url_f_zip,
        {"modo": "filtradas", "centro_costo": "GISTAQ", "categorias": cats_4},
    )
    assert resp_fz_fil.status_code == 200
    _, _, filas_fz_fil = _leer_zip(resp_fz_fil)
    assert {f["solicitud"] for f in filas_fz_fil} == {str(sol_fac.pk)}

    # Reporte de facturación + Descarga documental #241 (GET + POST ZIP)
    resp_rf = cli.get(reverse("gestion:reporte_facturacion"), {"anio": "2026"})
    assert resp_rf.status_code == 200
    assert reverse("gestion:descarga_documental_facturacion") in resp_rf.content.decode()

    url_df = reverse("gestion:descarga_documental_facturacion")
    resp_df_get = cli.get(url_df, {"desde": "2026-10-01", "hasta": "2026-10-31"})
    assert resp_df_get.status_code == 200
    assert 'title="Reportes" aria-current="page"' in resp_df_get.content.decode()

    resp_df_post = cli.post(url_df, {"desde": "2026-10-01", "hasta": "2026-10-31"})
    assert resp_df_post.status_code == 200
    assert resp_df_post["Content-Type"] == "application/zip"
    nombres_df, _, _ = _leer_zip(resp_df_post)
    assert any(n.startswith(f"solicitud_{sol_fac.pk}/") for n in nombres_df)

    # D. Históricos: acceso 200 sin enlaces de gestión/importación ni edición IPC
    resp_hist = cli.get(reverse("gestion:reporte_historico"))
    assert resp_hist.status_code == 200
    html_hist = resp_hist.content.decode()
    assert reverse("gestion:configuracion_historicos") not in html_hist
    assert "Gestionar históricos e IPC" not in html_hist
    assert "Cargar índices IPC" not in html_hist
    assert "Gestionar índices del IPC" not in html_hist
    assert "Completar índices IPC" not in html_hist
    assert "Importar gastos históricos" not in html_hist

    # E. Documentos: listado trámite, detalle metadatos, descarga archivo (6 tipos), revisión RO
    resp_dt_g = cli.get(
        reverse("documentos:tramite", args=["gastos", esc["gasto_pagado"].pk])
    )
    assert resp_dt_g.status_code == 200
    assert len(resp_dt_g.json()["documentos"]) >= 3

    resp_dt_f = cli.get(reverse("documentos:tramite", args=["facturacion", sol_fac.pk]))
    assert resp_dt_f.status_code == 200
    assert len(resp_dt_f.json()["documentos"]) >= 3

    documentos_6_tipos = [
        (esc["doc_factura_prov"], b"FACTURA-PROVEEDOR-321"),
        (esc["doc_presupuesto"], b"PRESUPUESTO-321"),
        (esc["doc_banco"], b"BANCO-321"),
        (esc["doc_atp"], b"ATP-321"),
        (comp.documento, b"FACTURA-XUBIO-321"),
        (cob.documento, b"COBRO-321"),
    ]
    for doc, firma in documentos_6_tipos:
        r_det = cli.get(reverse("documentos:detalle", args=[doc.pk]))
        assert r_det.status_code == 200
        assert r_det.json()["id"] == doc.pk

        r_arch = cli.get(reverse("documentos:archivo", args=[doc.pk]))
        assert r_arch.status_code == 200
        contenido_bin = b"".join(r_arch.streaming_content) if r_arch.streaming else r_arch.content
        assert firma in contenido_bin

        r_rev = cli.get(reverse("documentos:revision", args=[doc.pk]))
        assert r_rev.status_code == 200
        html_rev = r_rev.content.decode()
        assert "Registrar revisión" not in html_rev
        assert 'name="resultado"' not in html_rev
        assert reverse("documentos:archivo", args=[doc.pk]) in html_rev


# ---------------------------------------------------------------------------
# 3. Matriz completa de denegaciones 403 y SPEC-013
# ---------------------------------------------------------------------------


def test_matriz_denegaciones_403_escritura_operacion_config_admin_y_spec013(settings, tmp_path):
    esc = _escenario_completo_321(settings, tmp_path)
    settings.XUBIO_ENABLED = True
    settings.XUBIO_EMISION_ENABLED = True
    settings.AVISOS_EMAIL_ENABLED = True

    cli = Client()
    cli.force_login(esc["contabilidad"].user)

    g_pag = esc["gasto_pagado"]
    g_imp = esc["gasto_impago"]
    sol_fac = esc["sol_fac"]
    comp = esc["comprobante_fac"]
    cob = esc["cobro_fac"]

    # 1. Privacidad bancaria SPEC-013
    url_transf = reverse("gastos:datos-transferencia", args=[g_pag.pk])
    assert cli.get(url_transf).status_code == 403
    assert cli.post(url_transf, {"titular_nombre": "Intento"}).status_code == 403

    # 2. Gastos escritura / operación / catálogos / excepciones
    assert cli.get(reverse("gastos:presentar")).status_code == 403
    assert cli.post(reverse("gastos:presentar"), {"concepto": "Bloqueado"}).status_code == 403
    assert (
        cli.post(
            reverse("gastos:decidir", args=[g_imp.pk]),
            {"action": "aceptar", "version": str(g_imp.version), "motivo": "Intento"},
        ).status_code
        == 403
    )
    assert cli.get(reverse("gastos:pagar", args=[g_imp.pk])).status_code == 403
    assert cli.post(reverse("gastos:pagar", args=[g_imp.pk]), {}).status_code == 403
    assert cli.get(reverse("gastos:pago_rectificar", args=[g_pag.pk])).status_code == 403
    assert cli.post(reverse("gastos:pago_rectificar", args=[g_pag.pk]), {}).status_code == 403
    assert cli.get(reverse("gastos:pago_atp", args=[g_pag.pk])).status_code == 403
    assert cli.post(reverse("gastos:pago_atp", args=[g_pag.pk]), {}).status_code == 403
    assert cli.post(reverse("gastos:pago_enviar_proveedor", args=[g_pag.pk]), {}).status_code == 403
    assert cli.get(reverse("gastos:cerrar", args=[g_pag.pk])).status_code == 403
    assert cli.post(reverse("gastos:cerrar", args=[g_pag.pk]), {}).status_code == 403
    assert cli.get(reverse("gastos:corregir", args=[g_imp.pk])).status_code == 403
    assert cli.post(reverse("gastos:corregir", args=[g_imp.pk]), {}).status_code == 403
    assert cli.get(reverse("gastos:documentos", args=[g_imp.pk])).status_code == 403
    assert (
        cli.post(
            reverse("gastos:documentos", args=[g_imp.pk]),
            {"archivo": _pdf_upload("bloqueado.pdf")},
        ).status_code
        == 403
    )
    assert (
        cli.post(reverse("gastos:recordatorio_manual", args=[g_imp.pk]), {}).status_code == 403
    )
    assert cli.get(reverse("gastos:excepciones_urgencia")).status_code == 403
    assert cli.get(reverse("gastos:gestion_catalogos")).status_code == 403
    assert (
        cli.post(
            reverse("gastos:gestion_catalogos"),
            {"action": "crear_centro", "nombre": "No permitido"},
        ).status_code
        == 403
    )
    assert (
        cli.post(
            reverse("gastos:proveedores_frecuentes_gestion"),
            {"action": "crear_proveedor"},
        ).status_code
        == 403
    )

    # 3. Facturación escritura / operación / Xubio / eventos / importación
    assert cli.get(reverse("facturacion:presentar")).status_code == 403
    assert cli.post(reverse("facturacion:presentar"), {}).status_code == 403
    assert (
        cli.post(
            reverse("facturacion:observar", args=[sol_fac.pk]),
            {"motivo": "Intento", "version_esperada": str(sol_fac.version_concurrencia)},
        ).status_code
        == 403
    )
    assert (
        cli.get(reverse("facturacion:registrar_comprobante", args=[sol_fac.pk])).status_code == 403
    )
    assert (
        cli.post(reverse("facturacion:registrar_comprobante", args=[sol_fac.pk]), {}).status_code
        == 403
    )
    assert cli.get(reverse("facturacion:registrar_cobro", args=[sol_fac.pk])).status_code == 403
    assert (
        cli.post(reverse("facturacion:registrar_cobro", args=[sol_fac.pk]), {}).status_code == 403
    )
    assert (
        cli.get(reverse("facturacion:verificar_cobro", args=[sol_fac.pk, cob.pk])).status_code
        == 403
    )
    assert (
        cli.post(reverse("facturacion:verificar_cobro", args=[sol_fac.pk, cob.pk]), {}).status_code
        == 403
    )
    assert (
        cli.get(reverse("facturacion:rectificar_cobro", args=[sol_fac.pk, cob.pk])).status_code
        == 403
    )
    assert (
        cli.post(
            reverse("facturacion:rectificar_cobro", args=[sol_fac.pk, cob.pk]),
            {"motivo": "Intento"},
        ).status_code
        == 403
    )
    assert (
        cli.post(
            reverse("facturacion:resolver", args=[sol_fac.pk]), {"accion": "cerrar"}
        ).status_code
        == 403
    )
    assert (
        cli.post(
            reverse("facturacion:resolver", args=[sol_fac.pk]),
            {"accion": "anular", "motivo": "Intento"},
        ).status_code
        == 403
    )
    url_act_resp = reverse(
        "facturacion:actualizar_respaldo", args=[sol_fac.pk, "comprobante", comp.pk]
    )
    assert cli.get(url_act_resp).status_code == 403
    assert cli.post(url_act_resp, {}).status_code == 403

    url_dec_env = reverse("facturacion:declarar_envio", args=[sol_fac.pk, comp.pk])
    assert cli.post(url_dec_env, {}).status_code == 403
    assert (
        cli.post(
            url_dec_env,
            {"destinatario": "destino@example.invalid", "fecha_envio": "2026-10-15"},
        ).status_code
        == 403
    )
    assert (
        cli.post(
            reverse("facturacion:enviar_comprobante_correo", args=[sol_fac.pk, comp.pk]),
            {"destinatario": "destino@example.invalid"},
        ).status_code
        == 403
    )
    assert cli.get(reverse("facturacion:importar")).status_code == 403
    assert cli.post(reverse("facturacion:importar"), {}).status_code == 403
    assert cli.get(reverse("facturacion:eventos_lista")).status_code == 403
    assert cli.get(reverse("facturacion:eventos_crear")).status_code == 403
    assert cli.post(reverse("facturacion:eventos_crear"), {}).status_code == 403
    assert cli.get(reverse("facturacion:xubio_lotes")).status_code == 403
    assert cli.post(reverse("facturacion:xubio_lotes"), {}).status_code == 403
    assert cli.get(reverse("facturacion:emitir_xubio", args=[sol_fac.pk])).status_code == 403
    assert cli.post(reverse("facturacion:emitir_xubio", args=[sol_fac.pk]), {}).status_code == 403
    assert cli.get(reverse("facturacion:vincular_xubio", args=[sol_fac.pk])).status_code == 403
    assert cli.post(reverse("facturacion:vincular_xubio", args=[sol_fac.pk]), {}).status_code == 403
    assert (
        cli.post(
            reverse("facturacion:reenviar_enlace_seguimiento", args=[sol_fac.pk]), {}
        ).status_code
        == 403
    )

    # 4. Documentos escritura (incorporar y revisar)
    assert (
        cli.post(
            reverse("documentos:tramite", args=["gastos", g_imp.pk]),
            {
                "archivo": _pdf_upload("bloqueado_doc.pdf"),
                "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
                "procedencia": Documento.Procedencia.INTERNO_COOPERADORA,
            },
        ).status_code
        == 403
    )
    assert (
        cli.post(
            reverse("documentos:tramite", args=["facturacion", sol_fac.pk]),
            {
                "archivo": _pdf_upload("bloqueado_fac.pdf"),
                "tipo": Documento.Tipo.ANEXO_SOLICITUD,
                "procedencia": Documento.Procedencia.INTERNO_COOPERADORA,
            },
        ).status_code
        == 403
    )
    assert (
        cli.post(
            reverse("documentos:revision", args=[esc["doc_factura_prov"].pk]),
            {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": "0"},
        ).status_code
        == 403
    )
    assert (
        cli.post(
            reverse("documentos:revision", args=[comp.documento.pk]),
            {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": "0"},
        ).status_code
        == 403
    )

    # 5. Gestión y Administración
    assert cli.get(reverse("gestion:configuracion", args=["GASTO"])).status_code == 403
    assert cli.post(reverse("gestion:configuracion", args=["GASTO"]), {}).status_code == 403
    assert cli.get(reverse("gestion:configuracion", args=["FACTURACION"])).status_code == 403
    assert cli.get(reverse("gestion:configuracion_historicos")).status_code == 403
    assert cli.post(reverse("gestion:configuracion_historicos"), {}).status_code == 403
    assert cli.get(reverse("gestion:configuracion_historicos_facturacion")).status_code == 403
    assert cli.post(reverse("gestion:configuracion_historicos_facturacion"), {}).status_code == 403
    assert cli.get(reverse("gestion:permisos")).status_code == 403
    assert (
        cli.get(reverse("gestion:permisos_solicitante", args=[esc["solicitante"].pk])).status_code
        == 403
    )
    assert (
        cli.post(
            reverse("gestion:permisos_solicitante", args=[esc["solicitante"].pk]), {}
        ).status_code
        == 403
    )
    assert cli.get(reverse("cuentas:usuarios")).status_code == 403
    assert cli.get(reverse("cuentas:altas")).status_code == 403
    assert cli.post(reverse("cuentas:altas"), {}).status_code == 403
    assert (
        cli.get(reverse("cuentas:usuario_perfiles", args=[esc["solicitante"].pk])).status_code
        == 403
    )
    assert (
        cli.post(
            reverse("cuentas:usuario_perfiles", args=[esc["solicitante"].pk]), {}
        ).status_code
        == 403
    )

    # Ninguna mutación ocurrió en BD tras todos los intentos 403
    assert RevisionDocumento.objects.count() == 0
    assert EnvioComprobante.objects.count() == 0
    assert ComprobanteExterno.objects.filter(solicitud=sol_fac).count() == 2
    assert SolicitudFacturacion.objects.filter(pk=sol_fac.pk, estado="PRESENTADA").exists()


# ---------------------------------------------------------------------------
# 4. Prueba E2E en navegador Chromium (Playwright): 1280x800, 390x844, teclado y sin JS
# ---------------------------------------------------------------------------


def _lanzar_chromium(pw: Any) -> Any:
    exe = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", "").strip()
    if exe:
        return pw.chromium.launch(executable_path=exe, headless=True)
    for kwargs in (
        {"headless": True},
        {"channel": "chrome", "headless": True},
        {"channel": "msedge", "headless": True},
    ):
        try:
            return pw.chromium.launch(**kwargs)
        except Exception:
            continue
    return pw.chromium.launch(headless=True)


def _cookie_sesion(user: Any, live_server_url: str) -> dict[str, Any]:
    cliente = Client()
    cliente.force_login(user)
    sesion = django_settings.SESSION_COOKIE_NAME
    return {"name": sesion, "value": cliente.cookies[sesion].value, "url": live_server_url}


def test_e2e_perfil_contabilidad_321_escritorio_movil_teclado_y_sin_js(
    live_server: Any,
    settings: Any,
    tmp_path: Any,
) -> None:
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    esc = _escenario_completo_321(settings, tmp_path)
    cuenta_nueva = _crear_cuenta(
        "estudio_e2e_321",
        "Cra. Elena Auditoría",
        area="Contabilidad",
        grupos=(),
    )

    cookie_admin = _cookie_sesion(esc["admin"].user, live_server.url)
    cookie_contable = _cookie_sesion(cuenta_nueva.user, live_server.url)

    url_perfiles = live_server.url + reverse("cuentas:usuario_perfiles", args=[cuenta_nueva.pk])
    url_usuario_det = live_server.url + reverse("cuentas:usuario_detalle", args=[cuenta_nueva.pk])
    url_inicio = live_server.url + reverse("cuentas:inicio")
    url_gastos = live_server.url + reverse("gastos:lista")
    url_gasto_det = live_server.url + reverse("gastos:detalle", args=[esc["gasto_pagado"].pk])
    url_fac = live_server.url + reverse("facturacion:lista")
    url_fac_det = live_server.url + reverse("facturacion:detalle", args=[esc["sol_fac"].pk])
    url_hist = live_server.url + reverse("gestion:reporte_historico")

    with sync_playwright() as pw:
        browser = _lanzar_chromium(pw)
        try:
            # 1. Admin asigna Contabilidad desde la ficha de perfiles en 1280x800 (teclado + clic)
            ctx_admin = browser.new_context(viewport={"width": 1280, "height": 800})
            try:
                ctx_admin.add_cookies([cookie_admin])
                p_adm = ctx_admin.new_page()
                assert p_adm.goto(url_perfiles).status == 200
                assert p_adm.evaluate(SIN_DESBORDE)
                chk = p_adm.locator("#id_perfiles_contabilidad")
                chk.focus()
                assert chk.evaluate("el => el === document.activeElement")
                p_adm.keyboard.press("Space")
                assert chk.is_checked()
                p_adm.locator("#id_motivo").fill("Asignación E2E Contabilidad #321.")
                p_adm.get_by_role("button", name="Guardar perfiles").click()
                p_adm.wait_for_url(url_usuario_det)
                assert "Contabilidad" in p_adm.content()
            finally:
                ctx_admin.close()

            # 2. Usuario Contabilidad en escritorio 1280x800 (claro y oscuro + teclado + ergonomía)
            for esquema in ("light", "dark"):
                ctx_desk = browser.new_context(
                    viewport={"width": 1280, "height": 800},
                    color_scheme=esquema,
                )
                try:
                    ctx_desk.add_cookies([cookie_contable])
                    page = ctx_desk.new_page()
                    errores: list[Any] = []
                    page.on("pageerror", lambda err, lista=errores: lista.append(err))

                    # Inicio y sidebar
                    assert page.goto(url_inicio).status == 200
                    assert page.evaluate(SIN_DESBORDE), ("inicio", esquema)
                    nav_text = page.locator("#app-nav").inner_text()
                    assert "Consultar gastos" in nav_text
                    assert "Consultar facturación" in nav_text
                    assert "Reportes" in nav_text
                    assert "Usuarios" not in nav_text
                    assert "Permisos" not in nav_text
                    assert "Configuración" not in nav_text

                    # Navegación por teclado en sidebar hacia Consultar gastos
                    link_gastos = page.locator("#app-nav a", has_text="Consultar gastos")
                    link_gastos.focus()
                    assert link_gastos.evaluate("el => el === document.activeElement")
                    page.keyboard.press("Enter")
                    page.wait_for_url("**/gastos/")
                    assert page.evaluate(SIN_DESBORDE), ("gastos", esquema)
                    assert page.locator(".bandeja-header .btn-primary").count() == 0
                    assert page.locator(".bandeja-tab-con-pendientes").count() == 0
                    assert page.locator(".bandeja-tab-count").inner_text().strip() == "0"
                    box_g_zip = page.get_by_role(
                        "button", name="Descargar ZIP seleccionadas"
                    ).bounding_box()
                    assert box_g_zip is not None and 31 <= box_g_zip["height"] <= 38

                    # Detalle de gasto (sin escritura ni CBU/alias)
                    assert page.goto(url_gasto_det).status == 200
                    assert page.evaluate(SIN_DESBORDE), ("gasto_det", esquema)
                    det_g_html = page.content()
                    assert CBU_SECRETO_SINTETICO not in det_g_html
                    assert CORREO_BANCO_SINTETICO not in det_g_html
                    assert "Registrar decisión" not in det_g_html
                    assert "Registrar pago externo" not in det_g_html
                    assert "Descargar documentos (ZIP)" in det_g_html

                    # Bandeja de facturación + teclado en panel ZIP
                    assert page.goto(url_fac).status == 200
                    assert page.evaluate(SIN_DESBORDE), ("facturacion", esquema)
                    assert page.locator(".bandeja-header .btn-primary").count() == 0
                    assert page.locator(".bandeja-tab-con-pendientes").count() == 0
                    assert page.locator(".bandeja-tab-count").inner_text().strip() == "0"
                    assert page.get_by_text("Xubio y lotes").count() == 0
                    assert page.get_by_text("Importar planilla").count() == 0

                    sum_zip = page.locator(".fac-zip-summary")
                    sum_zip.focus()
                    assert sum_zip.evaluate("el => el === document.activeElement")
                    page.keyboard.press("Enter")
                    assert page.locator('input[name="categorias"]').count() == 4
                    box_f_sum = sum_zip.bounding_box()
                    box_f_btn = page.locator(
                        'button[name="modo"][value="seleccionadas"]'
                    ).bounding_box()
                    assert box_f_sum is not None and 32 <= box_f_sum["height"] <= 36
                    assert box_f_btn is not None and 32 <= box_f_btn["height"] <= 36

                    # Detalle de facturación (sin acciones de escritura, con Exportar PDF)
                    assert page.goto(url_fac_det).status == 200
                    assert page.evaluate(SIN_DESBORDE), ("fac_det", esquema)
                    det_f_html = page.content()
                    assert "Exportar PDF" in det_f_html
                    assert "Observar solicitud" not in det_f_html
                    assert "Registrar manualmente" not in det_f_html
                    assert "Informar cobro" not in det_f_html
                    assert "Verificar ingreso" not in det_f_html
                    assert "Cerrar trámite" not in det_f_html
                    assert "Anular trámite" not in det_f_html

                    # Históricos (sin enlaces de gestión/importación ni edición IPC)
                    assert page.goto(url_hist).status == 200
                    assert page.evaluate(SIN_DESBORDE), ("historicos", esquema)
                    hist_html = page.content()
                    assert "Gestionar históricos e IPC" not in hist_html
                    assert "Cargar índices IPC" not in hist_html
                    assert errores == []
                finally:
                    ctx_desk.close()

            # 3. Móvil 390x844 táctil (claro y oscuro): overflow 0px y objetivos >= 44px
            for esquema in ("light", "dark"):
                ctx_mob = browser.new_context(
                    viewport={"width": 390, "height": 844},
                    has_touch=True,
                    color_scheme=esquema,
                )
                try:
                    ctx_mob.add_cookies([cookie_contable])
                    page = ctx_mob.new_page()
                    errores_mob: list[Any] = []
                    page.on("pageerror", lambda err, lista=errores_mob: lista.append(err))

                    for url_m, etiqueta in (
                        (url_inicio, "inicio_mob"),
                        (url_gastos, "gastos_mob"),
                        (url_gasto_det, "gasto_det_mob"),
                        (url_fac, "fac_mob"),
                        (url_fac_det, "fac_det_mob"),
                        (url_hist, "hist_mob"),
                    ):
                        assert page.goto(url_m).status == 200
                        assert page.evaluate(SIN_DESBORDE), (etiqueta, esquema)
                        if etiqueta == "gastos_mob":
                            for sel in (
                                'button[name="modo"][value="seleccionadas"]',
                                'button[name="modo"][value="filtradas"]',
                                ".bandeja-check-label",
                            ):
                                box = page.locator(sel).first.bounding_box()
                                assert box is not None and box["height"] >= 44, (
                                    sel,
                                    esquema,
                                    box,
                                )
                        elif etiqueta == "fac_mob":
                            page.locator(".fac-zip-summary").click()
                            assert page.evaluate(SIN_DESBORDE), ("fac_mob_open", esquema)
                            for sel in (
                                ".fac-zip-summary",
                                ".fac-zip-opcion",
                                'button[name="modo"][value="seleccionadas"]',
                                ".fac-sel-col .fac-sel-label",
                            ):
                                box = page.locator(sel).first.bounding_box()
                                assert box is not None and box["height"] >= 44, (
                                    sel,
                                    esquema,
                                    box,
                                )
                    assert errores_mob == []
                finally:
                    ctx_mob.close()

            # 4. Sin JS (java_script_enabled=False): descarga ZIP bandeja en Gastos y Facturación
            ctx_nojs = browser.new_context(
                viewport={"width": 1280, "height": 800},
                java_script_enabled=False,
                accept_downloads=True,
            )
            try:
                ctx_nojs.add_cookies([cookie_contable])
                page = ctx_nojs.new_page()

                # Gastos sin JS: seleccionar solicitud impaga y descargar ZIP seleccionadas
                assert page.goto(url_gastos).status == 200
                assert page.evaluate(SIN_DESBORDE)
                impaga_id = esc["gasto_impago"].pk
                page.locator(f'input[name="solicitudes"][value="{impaga_id}"]').check()
                with page.expect_download() as dl_g_info:
                    page.get_by_role("button", name="Descargar ZIP seleccionadas").click()
                dl_g = dl_g_info.value
                assert dl_g.suggested_filename.endswith(".zip")
                with ZipFile(dl_g.path()) as zf_g:
                    nombres_g = set(zf_g.namelist())
                    assert "indice.csv" in nombres_g
                    assert any(n.startswith(f"solicitud_{impaga_id}/") for n in nombres_g)

                # Facturación sin JS: marcar solicitud y descargar ZIP con 4 categorías
                assert page.goto(url_fac).status == 200
                assert page.evaluate(SIN_DESBORDE)
                fac_id = esc["sol_fac"].pk
                page.locator(f'input[name="solicitudes"][value="{fac_id}"]').check()
                page.locator(".fac-zip-summary").click()
                with page.expect_download() as dl_f_info:
                    page.locator('button[name="modo"][value="seleccionadas"]').click()
                dl_f = dl_f_info.value
                assert dl_f.suggested_filename.endswith(".zip")
                with ZipFile(dl_f.path()) as zf_f:
                    nombres_f = set(zf_f.namelist())
                    assert "indice.csv" in nombres_f
                    assert f"solicitud_{fac_id}/resumen_solicitud_{fac_id}.pdf" in nombres_f
                    assert any("factura_emitida_xubio_" in n for n in nombres_f)
            finally:
                ctx_nojs.close()
        finally:
            browser.close()
