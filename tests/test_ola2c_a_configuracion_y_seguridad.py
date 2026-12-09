"""Pruebas integrales del Sub-paso 2C-A: SEC-01/02/03/06/08, DB-06, Mora Gastos y Hub Config."""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from documentos.models import Documento, RevisionDocumento
from documentos.policy import ArchivoInvalido
from documentos.revision import revisar
from documentos.services import incorporar
from facturacion.models import CambioLimiteMoraFacturacion, ConfiguracionMoraFacturacion
from facturacion.mora import limite_mora_facturacion
from gastos.forms import SolicitudGastoForm
from gastos.models import (
    CambioLimiteMoraGastos,
    CentroCosto,
    ConfiguracionMoraGastos,
    EstadoSolicitud,
    PagoExterno,
    ProveedorFrecuente,
    TipoFlujoGasto,
)
from gastos.services import (
    limite_mora_gastos,
    obtener_base_imponible_atp,
    verificar_deuda_documental_solicitante,
)
from gestion.formularios import guardar_campo, guardar_respuesta
from gestion.models import ConfiguracionFormulario
from identidad.models import CuentaLocal
from identidad.services import Actor, actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db

PDF_MINIMO = b"%PDF-1.7\nContenido sintetico Ola 2C-A\n%%EOF"


class _IdCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for attr, val in attrs:
            if attr == "id" and val:
                self.ids.append(val)


def _pdf(nombre: str = "respaldo-2ca.pdf") -> SimpleUploadedFile:
    return SimpleUploadedFile(nombre, PDF_MINIMO, "application/pdf")


def _cliente(user: Any, *, enforce_csrf_checks: bool = False) -> Client:
    client = Client(enforce_csrf_checks=enforce_csrf_checks)
    client.force_login(user)
    return client


def _crear_solicitante(tipo: str, username: str) -> tuple[Any, Actor]:
    user_model = get_user_model()
    user = user_model.objects.create_user(
        username=username,
        email=f"{username}@example.invalid",
        password="ClaveSintetica2CA!",
    )
    if tipo == "local":
        user.groups.add(Group.objects.get_or_create(name="local_solicitante")[0])
        CuentaLocal.objects.create(
            user=user,
            email=f"{username}@example.invalid",
            nombre_completo=f"Solicitante {username}",
            estado=CuentaLocal.Estado.APROBADA,
            email_verificado_en=datetime(2026, 11, 20, tzinfo=UTC),
        )
    else:
        for grp in (
            "demo_solicitante",
            "demo_documentos_aporte",
            "demo_documentos_metadatos",
            "demo_documentos_descarga",
        ):
            user.groups.add(Group.objects.get_or_create(name=grp)[0])
    actor = actor_para_usuario(user)
    assert actor is not None
    return user, actor


def _crear_staff(username: str, *grupos: str) -> tuple[Any, Actor]:
    user = get_user_model().objects.create_user(
        username=username,
        email=f"{username}@example.invalid",
        password="ClaveSinteticaStaff2CA!",
    )
    for grp in grupos:
        user.groups.add(Group.objects.get_or_create(name=grp)[0])
    actor = actor_para_usuario(user)
    assert actor is not None
    return user, actor


def _crear_compra_vencida(solicitante: Any, indice: int) -> None:
    fecha_pago = timezone.localdate() - timedelta(days=45)
    solicitud = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto=f"Compra directa vencida 2C-A #{indice}",
        monto_estimado=Decimal("25000.00"),
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    PagoExterno.objects.create(
        solicitud=solicitud,
        importe=Decimal("25000.00"),
        moneda="ARS",
        fecha_pago=fecha_pago,
        referencia_externa=f"TRF-2CA-{indice}",
        referencia_documental=f"doc-2ca-{indice}",
        huella_idempotencia=f"huella-2ca-{solicitante.pk}-{indice}",
        monto_bruto=Decimal("25000.00"),
        monto_retencion_atp=Decimal("0.00"),
        referencia_atp="",
    )


# ---------------------------------------------------------------------------
# 1. SEC-01: Solicitante no reemplaza ACEPTADO, PENDIENTE ni INTERNO_COOPERADORA
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("perfil_sol", ["local", "demo"])
def test_sec01_solicitante_no_reemplaza_aceptado_ni_cooperadora_pero_si_observado_o_rechazado(
    settings: Any, tmp_path: Path, perfil_sol: str
) -> None:
    """Bloquea reemplazo de ACEPTADO/INTERNO_COOPERADORA en vista, API y servicio."""
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.DEMO_IDENTITY_ENABLED = True
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / f"privado_{perfil_sol}"

    sol_user, sol_actor = _crear_solicitante(perfil_sol, f"sol_sec01_{perfil_sol}")
    _, staff_actor = _crear_staff(
        f"staff_sec01_{perfil_sol}",
        "demo_operadora",
        "demo_documentos_aporte",
        "demo_documentos_metadatos",
        "demo_documentos_revision",
    )
    gasto = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto=f"Gasto SEC-01 {perfil_sol}",
        estado=EstadoSolicitud.ACEPTADA,
    )

    # 1. Documento propio ACEPTADO
    doc_aceptado = incorporar(
        actor=sol_actor,
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf("aceptado.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    revisar(
        actor=staff_actor,
        documento_id=doc_aceptado.pk,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
        revision_esperada=0,
    )

    # 2. Documento cargado por Cooperadora (incluso OBSERVADO)
    doc_coop = incorporar(
        actor=staff_actor,
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf("cooperadora.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
    )
    revisar(
        actor=staff_actor,
        documento_id=doc_coop.pk,
        resultado=RevisionDocumento.Resultado.OBSERVADO,
        motivo="Observado interno",
        revision_esperada=0,
    )

    # 3. Documento propio PENDIENTE (sin revisión)
    doc_pendiente = incorporar(
        actor=sol_actor,
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf("pendiente.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )

    # 4. Documentos propios OBSERVADO y RECHAZADO (sí reemplazables)
    doc_obs = incorporar(
        actor=sol_actor,
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf("observado.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    revisar(
        actor=staff_actor,
        documento_id=doc_obs.pk,
        resultado=RevisionDocumento.Resultado.OBSERVADO,
        motivo="Archivo borroso",
        revision_esperada=0,
    )
    doc_rech = incorporar(
        actor=sol_actor,
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf("rechazado.pdf"),
        tipo=Documento.Tipo.TICKET_NO_FISCAL,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    revisar(
        actor=staff_actor,
        documento_id=doc_rech.pk,
        resultado=RevisionDocumento.Resultado.RECHAZADO,
        motivo="Ilegible",
        revision_esperada=0,
    )

    sol_client = _cliente(sol_user)
    url_gasto_doc = reverse("gastos:documentos", kwargs={"pk": gasto.pk})
    url_api_doc = reverse("documentos:tramite", kwargs={"modulo": "gastos", "tramite_id": gasto.pk})
    url_detalle = reverse("gastos:detalle", kwargs={"pk": gasto.pk})

    # El selector del detalle sólo ofrece doc_obs y doc_rech
    resp_det = sol_client.get(url_detalle)
    assert resp_det.status_code == 200
    reemplazables_ids = {v.documento_id for v in resp_det.context["detalle_aporte_versiones"]}
    assert reemplazables_ids == {doc_obs.pk, doc_rech.pk}

    # Intentar reemplazar ACEPTADO, INTERNO_COOPERADORA o PENDIENTE falla por las 3 vías
    for prohibido in (doc_aceptado, doc_coop, doc_pendiente):
        # a) Vista de Gastos -> 400
        r_gasto = sol_client.post(
            url_gasto_doc,
            {
                "archivo": _pdf("intento-gasto.pdf"),
                "tipo": prohibido.tipo,
                "procedencia": Documento.Procedencia.SOLICITANTE,
                "reemplaza_id": str(prohibido.pk),
            },
        )
        assert r_gasto.status_code == 400

        # b) POST directo a /documentos/gastos/<id>/ -> 403
        r_api = sol_client.post(
            url_api_doc,
            {
                "archivo": _pdf("intento-api.pdf"),
                "tipo": prohibido.tipo,
                "procedencia": Documento.Procedencia.SOLICITANTE,
                "reemplaza_id": str(prohibido.pk),
            },
        )
        assert r_api.status_code == 403

        # c) Servicio incorporar() directo -> PermissionDenied
        with pytest.raises(PermissionDenied):
            incorporar(
                actor=sol_actor,
                referencia=f"gastos:{gasto.pk}",
                archivo=_pdf("intento-srv.pdf"),
                tipo=prohibido.tipo,
                procedencia=Documento.Procedencia.SOLICITANTE,
                reemplaza_id=prohibido.pk,
            )
        assert not Documento.objects.filter(reemplaza=prohibido).exists()

    # SÍ puede reemplazar su propio documento OBSERVADO vía vista de Gastos
    r_ok_obs = sol_client.post(
        url_gasto_doc,
        {
            "archivo": _pdf("observado-v2.pdf"),
            "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
            "procedencia": Documento.Procedencia.SOLICITANTE,
            "reemplaza_id": str(doc_obs.pk),
        },
    )
    assert r_ok_obs.status_code == 302
    assert Documento.objects.filter(reemplaza=doc_obs, version=2).exists()

    # SÍ puede reemplazar su propio documento RECHAZADO vía servicio / API
    r_ok_rech = sol_client.post(
        url_api_doc,
        {
            "archivo": _pdf("rechazado-v2.pdf"),
            "tipo": Documento.Tipo.TICKET_NO_FISCAL,
            "procedencia": Documento.Procedencia.SOLICITANTE,
            "reemplaza_id": str(doc_rech.pk),
        },
    )
    assert r_ok_rech.status_code == 201
    assert Documento.objects.filter(reemplaza=doc_rech, version=2).exists()


# ---------------------------------------------------------------------------
# 2. SEC-02: Bypass directo en /documentos/gastos/<id>/ y estados terminales
# ---------------------------------------------------------------------------


def test_sec02_pago_atp_exigen_registrar_pago_rechazada_bloquea_y_reintegro_bloquea_proforma(
    settings: Any, tmp_path: Path
) -> None:
    """SEC-02: COMPROBANTE_PAGO/ATP requieren registrar_pago; RECHAZADA y REINTEGRO bloquean."""
    settings.DEMO_IDENTITY_ENABLED = True
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "privado_sec02"

    sol_user, sol_actor = _crear_solicitante("demo", "sol_sec02")
    op_user, op_actor = _crear_staff(
        "op_sin_pago_sec02",
        "demo_operadora",
        "demo_documentos_aporte",
        "demo_documentos_metadatos",
    )
    tes_user, tes_actor = _crear_staff(
        "tes_con_pago_sec02",
        "demo_operadora",
        "demo_gastos_pago",
        "demo_documentos_aporte",
        "demo_documentos_metadatos",
    )

    gasto_ok = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto="Compra directa SEC-02",
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    gasto_rech = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto="Rechazada SEC-02",
        estado=EstadoSolicitud.RECHAZADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    gasto_reint = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto="Reintegro SEC-02",
        estado=EstadoSolicitud.PRESENTADA,
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
    )

    op_client = _cliente(op_user)
    tes_client = _cliente(tes_user)
    sol_client = _cliente(sol_user)

    url_ok = reverse("documentos:tramite", kwargs={"modulo": "gastos", "tramite_id": gasto_ok.pk})
    url_rech = reverse(
        "documentos:tramite", kwargs={"modulo": "gastos", "tramite_id": gasto_rech.pk}
    )
    url_reint = reverse(
        "documentos:tramite", kwargs={"modulo": "gastos", "tramite_id": gasto_reint.pk}
    )

    # a) Operadora SIN gastos.registrar_pago → 403 / PermissionDenied en PAGO y ATP
    for tipo, proc in (
        (Documento.Tipo.COMPROBANTE_PAGO, Documento.Procedencia.EXTERNO_BANCO),
        (Documento.Tipo.CONSTANCIA_RETENCION_ATP, Documento.Procedencia.EXTERNO_ATP),
    ):
        resp_op = op_client.post(url_ok, {"archivo": _pdf(), "tipo": tipo, "procedencia": proc})
        assert resp_op.status_code == 403
        with pytest.raises(PermissionDenied):
            incorporar(
                actor=op_actor,
                referencia=f"gastos:{gasto_ok.pk}",
                archivo=_pdf(),
                tipo=tipo,
                procedencia=proc,
            )
        # Tesorero CON gastos.registrar_pago SÍ puede
        resp_tes = tes_client.post(url_ok, {"archivo": _pdf(), "tipo": tipo, "procedencia": proc})
        assert resp_tes.status_code == 201

    # b) Gasto RECHAZADA rechaza cualquier incorporación (tanto solicitante como staff)
    assert (
        sol_client.post(
            url_rech,
            {
                "archivo": _pdf(),
                "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
                "procedencia": Documento.Procedencia.SOLICITANTE,
            },
        ).status_code
        == 403
    )
    with pytest.raises(PermissionDenied, match="terminal"):
        incorporar(
            actor=tes_actor,
            referencia=f"gastos:{gasto_rech.pk}",
            archivo=_pdf(),
            tipo=Documento.Tipo.FACTURA_PROVEEDOR,
            procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
        )
    assert not Documento.objects.filter(solicitud_gasto=gasto_rech).exists()

    # c) Gasto REINTEGRO rechaza PRESUPUESTO_PROFORMA (HTTP 400 / ArchivoInvalido)
    resp_reint = sol_client.post(
        url_reint,
        {
            "archivo": _pdf(),
            "tipo": Documento.Tipo.PRESUPUESTO_PROFORMA,
            "procedencia": Documento.Procedencia.SOLICITANTE,
        },
    )
    assert resp_reint.status_code == 400
    with pytest.raises(ArchivoInvalido):
        incorporar(
            actor=sol_actor,
            referencia=f"gastos:{gasto_reint.pk}",
            archivo=_pdf(),
            tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
            procedencia=Documento.Procedencia.SOLICITANTE,
        )
    assert not Documento.objects.filter(solicitud_gasto=gasto_reint).exists()

    # COMPRA_DIRECTA sigue admitiendo PRESUPUESTO_PROFORMA
    assert (
        sol_client.post(
            url_ok,
            {
                "archivo": _pdf(),
                "tipo": Documento.Tipo.PRESUPUESTO_PROFORMA,
                "procedencia": Documento.Procedencia.SOLICITANTE,
            },
        ).status_code
        == 201
    )


# ---------------------------------------------------------------------------
# 3. DB-06 y SEC-08 (c): Sin FOR UPDATE en guardar_respuesta y validación clave
# ---------------------------------------------------------------------------


def test_db06_guardar_respuesta_sin_lock_for_update_y_detecta_cambio_revision(
    settings: Any,
) -> None:
    """guardar_respuesta no adquiere FOR UPDATE ni crea fila innecesaria; sí valida revisión."""
    settings.DEMO_IDENTITY_ENABLED = True
    ConfiguracionFormulario.objects.filter(circuito="GASTO").delete()
    sol_user, sol_actor = _crear_solicitante("demo", "sol_db06")
    gasto = crear_gasto_sintetico(solicitante=sol_user)
    form = SolicitudGastoForm(
        {
            "concepto": "Compra DB-06",
            "monto_estimado": "100.00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "configuracion_revision": 0,
        }
    )
    assert form.is_valid()

    with CaptureQueriesContext(connection) as ctx:
        guardar_respuesta(actor=sol_actor, tramite=gasto.tramite_base, form=form)

    sqls = [q["sql"].upper() for q in ctx.captured_queries]
    assert not any("FOR UPDATE" in sql for sql in sqls), sqls
    assert not ConfiguracionFormulario.objects.filter(circuito="GASTO").exists()

    # Si cambia la revisión mientras el formulario estaba abierto, rechaza con ValidationError
    ConfiguracionFormulario.objects.create(circuito="GASTO", revision=2, campos=[])
    with CaptureQueriesContext(connection) as ctx_rev:
        with pytest.raises(ValidationError, match="cambió durante el envío"):
            guardar_respuesta(actor=sol_actor, tramite=gasto.tramite_base, form=form)
    sqls_rev = [q["sql"].upper() for q in ctx_rev.captured_queries]
    assert not any("FOR UPDATE" in sql for sql in sqls_rev), sqls_rev


def test_sec08_guardar_campo_valida_regex_estricta_de_clave_extra(settings: Any) -> None:
    """Claves extra_* malformadas o excesivas se rechazan con ValidationError."""
    settings.DEMO_IDENTITY_ENABLED = True
    _, admin_actor = _crear_staff("admin_sec08", "demo_administracion")
    datos = {
        "etiqueta": "Campo prueba",
        "ayuda": "",
        "tipo": "texto",
        "requerido": False,
        "activo": True,
        "orden": 10,
        "opciones": "",
        "revision": 0,
    }
    for clave_invalida in ("extra_<script>", "extra_MAYUS", "extra_", "extra_" + "a" * 45):
        with pytest.raises(ValidationError):
            guardar_campo(admin_actor, "GASTO", clave_invalida, datos)


# ---------------------------------------------------------------------------
# 4. FN-01 / SEC-03 / SEC-06 / Hub Configuración / Mora Gastos y Facturación
# ---------------------------------------------------------------------------


def test_fn01_sec03_sec06_actor_solo_gestion_configurar_opera_hub_sin_proveedores(
    settings: Any,
) -> None:
    """Actor con SOLO gestion.configurar administra centros, ATP y moras, pero NO proveedores."""
    settings.DEMO_IDENTITY_ENABLED = True
    cfg_user, cfg_actor = _crear_staff("solo_cfg_2ca", "demo_administracion")
    assert cfg_actor.capabilities == frozenset({"gestion.configurar"})

    prov = ProveedorFrecuente.objects.create(
        nombre="Proveedor Privado 2C-A",
        identificacion="30-70999111-2",
        cbu_alias="CBU.SECRETO.2CA.999",
        correo_comprobante="tesoreria@privado2ca.test",
        activo=True,
    )
    client = _cliente(cfg_user)
    url_hub = reverse("gestion:configuracion", args=["GASTO"])
    url_hub_fac = reverse("gestion:configuracion", args=["FACTURACION"])
    url_cat = reverse("gastos:gestion_catalogos")

    # 1. GET Centros (default) + SEC-06 Cache-Control + sin link Proveedores frecuentes
    resp_centros = client.get(url_hub)
    assert resp_centros.status_code == 200
    cc = resp_centros.headers.get("Cache-Control", "").lower()
    assert "no-store" in cc and "no-cache" in cc
    html_centros = resp_centros.content.decode("utf-8")
    assert "Proveedores frecuentes" not in html_centros
    assert prov.cbu_alias not in html_centros

    # 2. Acceso directo a ?seccion=proveedores (en GASTO y FACTURACION) -> 403
    assert client.get(url_hub, {"seccion": "proveedores"}).status_code == 403
    assert client.get(url_hub_fac, {"seccion": "proveedores"}).status_code == 403
    assert (
        client.post(
            reverse("gastos:proveedores_frecuentes_gestion"),
            {"action": "crear_proveedor", "nombre": "Intento"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            reverse("gastos:proveedor_frecuente_toggle", kwargs={"pk": prov.pk}),
            {"activo": "0"},
        ).status_code
        == 403
    )

    # 3. Crear, editar y toggle Centro de costo con SOLO gestion.configurar -> 302 (cero 403)
    url_next_centros = f"{url_hub}?seccion=centros"
    r_crear = client.post(
        url_cat,
        {
            "action": "crear_centro",
            "next": url_next_centros,
            "nombre": "Centro Solo Config 2C-A",
            "activo": "on",
        },
    )
    assert r_crear.status_code == 302
    assert r_crear.url == url_next_centros
    centro = CentroCosto.objects.get(nombre="Centro Solo Config 2C-A")

    r_editar = client.post(
        url_cat,
        {
            "action": "editar_centro",
            "next": url_next_centros,
            "centro_id": str(centro.pk),
            "nombre": "Centro Renombrado 2C-A",
        },
    )
    assert r_editar.status_code == 302
    assert r_editar.url == url_next_centros
    centro.refresh_from_db()
    assert centro.nombre == "Centro Renombrado 2C-A"

    r_toggle = client.post(
        reverse("gastos:centro_costo_toggle", kwargs={"pk": centro.pk}),
        {"next": url_next_centros, "activo": "0"},
    )
    assert r_toggle.status_code == 302
    assert r_toggle.url == url_next_centros
    centro.refresh_from_db()
    assert centro.activo is False

    # 4. Guardar Base imponible ATP + Mora Gastos + Mora Facturación desde ?seccion=parametros
    url_next_params = f"{url_hub}?seccion=parametros"
    r_atp = client.post(
        url_cat,
        {
            "action": "actualizar_atp",
            "next": url_next_params,
            "base_imponible_atp": "145000.50",
        },
    )
    assert r_atp.status_code == 302
    assert r_atp.url == url_next_params
    assert obtener_base_imponible_atp() == Decimal("145000.50")

    r_mora_g = client.post(
        url_hub,
        {"action": "actualizar_mora_gastos", "max_tramites_vencidos": "0"},
    )
    assert r_mora_g.status_code == 302
    assert r_mora_g.url == f"{url_next_params}#bloqueo-mora-gastos"
    assert limite_mora_gastos() == 0
    assert ConfiguracionMoraGastos.objects.get(pk=1).max_tramites_vencidos == 0

    r_mora_f = client.post(
        url_hub,
        {"action": "actualizar_mora_facturacion", "limite_solicitudes": "1"},
    )
    assert r_mora_f.status_code == 302
    assert r_mora_f.url == f"{url_next_params}#bloqueo-mora-facturacion"
    assert limite_mora_facturacion() == 1
    assert ConfiguracionMoraFacturacion.objects.get(pk=1).limite_solicitudes == 1

    # Verificar pluralización limpia en historial (0 trámites, 1 solicitud; nunca "1 solicitudes")
    resp_params = client.get(url_hub, {"seccion": "parametros"})
    assert resp_params.status_code == 200
    assert "no-store" in resp_params.headers.get("Cache-Control", "").lower()
    html_params = resp_params.content.decode("utf-8")
    assert "De 2 a 0 trámites" in html_params
    assert "De 3 a 1 solicitud<" in html_params
    assert "1 solicitudes" not in html_params
    assert list(CambioLimiteMoraGastos.objects.values_list("anterior", "nuevo")) == [(2, 0)]
    assert list(CambioLimiteMoraFacturacion.objects.values_list("anterior", "nuevo")) == [(3, 1)]

    # Efecto real de Mora Gastos = 0 sobre un solicitante con 1 compra vencida
    sol_user, sol_actor = _crear_solicitante("demo", "sol_mora_hub_2ca")
    _crear_compra_vencida(sol_user, 1)
    resumen = verificar_deuda_documental_solicitante(sol_actor)
    assert resumen.tiene_bloqueo is True
    assert resumen.max_mora_permitida == 0

    # Validación 400 con Cache-Control no-store en mora inválida
    r_inv_g = client.post(
        url_hub, {"action": "actualizar_mora_gastos", "max_tramites_vencidos": "-2"}
    )
    assert r_inv_g.status_code == 400
    assert "no-store" in r_inv_g.headers.get("Cache-Control", "").lower()

    r_inv_f = client.post(
        url_hub, {"action": "actualizar_mora_facturacion", "limite_solicitudes": "0"}
    )
    assert r_inv_f.status_code == 400
    assert "no-store" in r_inv_f.headers.get("Cache-Control", "").lower()


def test_hub_4_secciones_compatibilidad_campo_editor_y_css_higienico(settings: Any) -> None:
    """Valida 4 secciones (con tesorería), ?seccion=catalogos, campo.html y CSS limpio."""
    settings.DEMO_IDENTITY_ENABLED = True
    tes_user, _ = _crear_staff("tes_hub_2ca", "demo_administracion", "demo_gastos_pago")
    CentroCosto.objects.create(codigo="lab-hub", nombre="Lab Hub 2C-A", activo=True)
    ProveedorFrecuente.objects.create(
        nombre="Ferretería Hub 2C-A",
        identificacion="30-70965354-3",
        cbu_alias="alias.hub.2ca",
        correo_comprobante="pagos@hub2ca.test",
        activo=True,
    )
    client = _cliente(tes_user)
    url_gasto = reverse("gestion:configuracion", args=["GASTO"])
    url_fac = reverse("gestion:configuracion", args=["FACTURACION"])

    # 1. Compatibilidad ?seccion=catalogos -> cae limpio en centros
    resp_legado = client.get(url_gasto, {"seccion": "catalogos"})
    assert resp_legado.status_code == 200
    assert resp_legado.context["seccion"] == "centros"
    assert "Lab Hub 2C-A" in resp_legado.content.decode("utf-8")

    # 2. Proveedores visibles para tesorería con Cache-Control: no-store
    resp_prov = client.get(url_gasto, {"seccion": "proveedores"})
    assert resp_prov.status_code == 200
    assert "no-store" in resp_prov.headers.get("Cache-Control", "").lower()
    html_prov = resp_prov.content.decode("utf-8")
    assert "Ferretería Hub 2C-A" in html_prov
    assert "alias.hub.2ca" in html_prov

    # 3. Facturación sin ?seccion= abre Formularios de Facturación
    resp_fac = client.get(url_fac)
    assert resp_fac.status_code == 200
    assert resp_fac.context["seccion"] == "formularios"
    html_fac = resp_fac.content.decode("utf-8")
    assert "Formulario de facturación" in html_fac
    assert "Todavía no hay campos adicionales configurados para Facturación." in html_fac
    assert '<details class="ui-details gestion-base-details">' in html_fac

    # 4. Cero IDs HTML duplicados en Parámetros (ATP + Mora Gastos + Mora Facturación)
    resp_params = client.get(url_gasto, {"seccion": "parametros"})
    collector = _IdCollector()
    collector.feed(resp_params.content.decode("utf-8"))
    duplicados = {k: v for k, v in Counter(collector.ids).items() if v > 1}
    assert duplicados == {}, f"IDs duplicados en parámetros: {duplicados}"

    # 5. campo_nuevo: sin tabs redundantes, sin script inline, 400 y alta -> ?seccion=formularios
    url_nuevo = reverse("gestion:campo_nuevo", args=["GASTO"])
    resp_nuevo = client.get(url_nuevo)
    assert resp_nuevo.status_code == 200
    assert "no-store" in resp_nuevo.headers.get("Cache-Control", "").lower()
    html_nuevo = resp_nuevo.content.decode("utf-8")
    assert "Volver a Formularios" in html_nuevo
    assert f'href="{url_gasto}?seccion=formularios"' in html_nuevo
    assert 'class="gestion-tabs"' not in html_nuevo
    assert "campo_editor.js" in html_nuevo
    assert "(() =>" not in html_nuevo

    # Error 400 con .form-error-summary
    resp_err = client.post(
        url_nuevo,
        {
            "etiqueta": "",
            "ayuda": "",
            "tipo": "seleccion",
            "orden": "10",
            "opciones": "",
            "revision": "0",
        },
    )
    assert resp_err.status_code == 400
    assert "form-error-summary" in resp_err.content.decode("utf-8")
    assert "no-store" in resp_err.headers.get("Cache-Control", "").lower()

    # Alta válida -> 302 a ?seccion=formularios y aparece en Campos adicionales
    resp_ok = client.post(
        url_nuevo,
        {
            "etiqueta": "Código de proyecto interno",
            "ayuda": "Ingresá el código si corresponde.",
            "tipo": "texto",
            "requerido": "on",
            "activo": "on",
            "orden": "5",
            "opciones": "",
            "revision": "0",
        },
    )
    assert resp_ok.status_code == 302
    assert resp_ok.url == f"{url_gasto}?seccion=formularios"

    resp_form = client.get(resp_ok.url)
    html_form = resp_form.content.decode("utf-8")
    assert "Código de proyecto interno" in html_form
    assert "Texto breve" in html_form
    assert "Versión 1" in html_form
    assert len(resp_form.context["campos_adicionales"]) == 1

    # Editar campo base protegido conserva contrato POST sin inputs grises confusos
    url_base = reverse("gestion:campo", args=["GASTO", "concepto"])
    resp_base_get = client.get(url_base)
    assert resp_base_get.status_code == 200
    assert "Propiedades protegidas por el circuito" in resp_base_get.content.decode("utf-8")
    resp_base_post = client.post(
        url_base,
        {
            "etiqueta": "Concepto del gasto",
            "ayuda": "Describí brevemente el motivo.",
            "revision": "1",
        },
    )
    assert resp_base_post.status_code == 302
    assert resp_base_post.url == f"{url_gasto}?seccion=formularios"

    # 6. Higiene CSS de static/gestion/gestion.css
    css_raw = (Path(settings.BASE_DIR) / "static" / "gestion" / "gestion.css").read_text(
        encoding="utf-8"
    )
    css_clean = re.sub(r"/\*.*?\*/", "", css_raw, flags=re.S)
    assert ":root" not in css_clean
    assert "!important" not in css_clean
    assert "--ref-" not in css_clean
    assert "dashed" not in css_clean
    assert re.search(r"#[0-9a-fA-F]{3,8}\b", css_clean) is None
    assert ".gestion-param-historial .usuarios-table-foot" in css_clean
    assert ".gestion-param-historial .usuarios-paginacion-acciones" in css_clean


# ---------------------------------------------------------------------------
# 6. Regresiones de revisión 2C-A (reemplaza_id, 400 catálogos, SSR editor)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "valor_invalido",
    [
        "\u00b2",
        "1" * 4301,
        "9" * 25,
        "9223372036854775808",
        "0",
        "-5",
    ],
)
def test_documentos_tramite_reemplaza_id_invalido_o_overflow_devuelve_400_no_store(
    settings: Any,
    tmp_path: Path,
    valor_invalido: str,
) -> None:
    """reemplaza_id no-ASCII, >4300 dígitos u overflow BigInt responde 400 con no-store."""
    settings.DEMO_IDENTITY_ENABLED = True
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "storage"
    sol_user, _ = _crear_solicitante("demo", "sol_reemplaza_lim")
    gasto = crear_gasto_sintetico(solicitante=sol_user, estado=EstadoSolicitud.ACEPTADA)
    client = _cliente(sol_user)
    url = reverse("documentos:tramite", args=["gastos", gasto.pk])

    resp = client.post(
        url,
        {
            "archivo": _pdf("respaldo.pdf"),
            "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
            "procedencia": Documento.Procedencia.SOLICITANTE,
            "reemplaza_id": valor_invalido,
        },
    )
    assert resp.status_code == 400
    assert resp.headers.get("Cache-Control") == "private, no-store"

    # También sin archivo mantiene Cache-Control: private, no-store
    resp_sin_archivo = client.post(url, {"tipo": Documento.Tipo.FACTURA_PROVEEDOR})
    assert resp_sin_archivo.status_code == 400
    assert resp_sin_archivo.headers.get("Cache-Control") == "private, no-store"


def test_proveedor_400_desde_catalogos_muestra_solo_proveedores_y_hub_fija_seccion(
    settings: Any,
) -> None:
    """Un POST inválido vuelve a la sección del formulario y conserva sus errores."""
    settings.DEMO_IDENTITY_ENABLED = True
    tes_user, _ = _crear_staff("tes_err_cat_2ca", "demo_gastos_pago", "demo_administracion")
    CentroCosto.objects.create(codigo="lab-persist", nombre="Laboratorio Persistente", activo=True)
    prov = ProveedorFrecuente.objects.create(
        nombre="Proveedor Base 2CA",
        identificacion="30-70965354-3",
        cbu_alias="prov.base.2ca",
        correo_comprobante="base@prov2ca.test",
        activo=True,
    )
    client = _cliente(tes_user)
    url_catalogos = reverse("gastos:gestion_catalogos")
    url_prov = reverse("gastos:proveedores_frecuentes_gestion")
    url_hub = reverse("gestion:configuracion", args=["GASTO"])

    # 1. Crear proveedor inválido desde /gastos/administracion/catalogos/
    resp_crear = client.post(
        url_prov,
        {
            "action": "crear_proveedor",
            "next": url_catalogos,
            "nombre": "",
            "identificacion": "",
            "cbu_alias": "",
            "correo_comprobante": "no-es-correo",
        },
    )

    # 2. Editar proveedor inválido desde /gastos/administracion/catalogos/
    resp_editar = client.post(
        url_prov,
        {
            "action": "editar_proveedor",
            "next": url_catalogos,
            "proveedor_id": str(prov.pk),
            "nombre": "",
            "identificacion": "",
            "cbu_alias": "",
            "correo_comprobante": "correo-malo",
        },
    )
    for resp in (resp_crear, resp_editar):
        assert resp.status_code == 400
        assert "no-store" in resp.headers.get("Cache-Control", "").lower()
        assert resp.context["seccion"] == "proveedores"
        assert resp.context["catalogos_next_url"] == f"{url_catalogos}?seccion=proveedores"
        html = resp.content.decode("utf-8")
        assert 'data-catalog-section="proveedores"' in html
        assert 'data-modal-auto-open="1"' in html
        assert "Laboratorio Persistente" not in html
        assert 'name="base_imponible_atp"' not in html

    # 3. POST inválido en Hub con next manipulado a otra sección mantiene la sección del formulario
    resp_hub_err = client.post(
        url_catalogos,
        {
            "action": "crear_centro",
            "next": f"{url_hub}?seccion=formularios",
            "nombre": "",
        },
    )
    assert resp_hub_err.status_code == 400
    assert resp_hub_err.context["seccion"] == "centros"
    assert "catalog-field-error" in resp_hub_err.content.decode("utf-8")


def test_campo_editor_ssr_oculta_opciones_base_preserva_requerido_y_select_centros(
    settings: Any,
) -> None:
    """Verifica data-campo-requerido, ocultamiento SSR de opciones base y preview de centros."""
    settings.DEMO_IDENTITY_ENABLED = True
    admin_user, _ = _crear_staff("admin_ssr_editor_2ca", "demo_administracion")
    client = _cliente(admin_user)

    resp_concepto = client.get(reverse("gestion:campo", args=["GASTO", "concepto"]))
    assert resp_concepto.status_code == 200
    html_concepto = resp_concepto.content.decode("utf-8")
    assert 'data-campo-requerido="true"' in html_concepto
    assert "data-campo-opciones-group hidden" in html_concepto

    resp_centro = client.get(reverse("gestion:campo", args=["GASTO", "centro_costo"]))
    assert resp_centro.status_code == 200
    html_centro = resp_centro.content.decode("utf-8")
    assert 'data-catalogo-centros="true"' in html_centro
    assert "gestion-preview-select" in html_centro

    resp_obs_fac = client.get(reverse("gestion:campo", args=["FACTURACION", "observaciones"]))
    assert resp_obs_fac.status_code == 200
    html_obs_fac = resp_obs_fac.content.decode("utf-8")
    assert 'data-campo-requerido="false"' in html_obs_fac
    assert "data-campo-opciones-group hidden" in html_obs_fac
    assert "(Opcional)" in html_obs_fac
