"""Regresiones integrales del Corte 7B: G01 (+ D2), G02 y G03 en Gastos."""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from avisos.models import Aviso
from comunes.models import TramiteBase
from documentos.c01 import ProveedorDocumentalGastos
from documentos.models import Documento, RevisionDocumento
from documentos.policy import ArchivoInvalido
from documentos.revision import revisar
from documentos.services import incorporar
from gastos.cierre import cerrar_solicitud_gasto, evaluar_requisitos_cierre
from gastos.forms import (
    CorregirSolicitudGastoForm,
    OptionalCentroCostoChoiceField,
    RespaldoSolicitudForm,
    SolicitudGastoForm,
)
from gastos.models import (
    CentroCosto,
    EstadoSolicitud,
    PagoExterno,
    RevisionDatosTransferencia,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.payments import registrar_pago_externo
from gastos.proyeccion_documental import evaluar_respaldo_vigente_reintegro
from gastos.queries import compras_directas_con_deuda_documental
from gastos.rendicion_mensual import generar_zip_rendicion_mensual
from gastos.reports import obtener_reporte_cuatrimestral_gastos
from gastos.services import (
    InvalidSubsanacionInputError,
    corregir_solicitud_gasto,
    crear_solicitud_gasto,
    decide_expense,
)
from gestion.formularios import (
    NO_EDITABLES,
    campos_base,
    esquema_editor,
    guardar_campo,
    protegido,
)
from gestion.models import ConfiguracionFormulario
from identidad.services import Actor, actor_para_usuario
from tests.soporte_gastos import asegurar_centro_costo_activo, crear_gasto_sintetico
from tests.soporte_pagos import pdf_comprobante

REPO_ROOT = Path(__file__).resolve().parents[2]
JS_RESPALDO_TEST_SUITE = REPO_ROOT / "tests" / "gastos" / "js" / "test_solicitud_respaldo.mjs"

DATOS_BANCARIOS = {
    "titular_nombre": "Proveedor Sintético S.R.L.",
    "identificacion": "30-70912345-6",
    "cbu_alias": "proveedor.7b.sintetico",
    "correo_comprobante": "pagos@proveedor-7b.test",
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
# A. Pruebas unitarias sin base de datos (ejecutables en entorno local)
# ---------------------------------------------------------------------------


def test_suite_js_solicitud_respaldo_pasa_con_node() -> None:
    """Ejecuta la suite real de Node sobre static/gastos/js/solicitud_respaldo.js."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js no está disponible en este entorno.")
    resultado = subprocess.run(
        [node, "--test", str(JS_RESPALDO_TEST_SUITE)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert resultado.returncode == 0, (
        f"Falló la suite JS de solicitud_respaldo:\nSTDOUT:\n{resultado.stdout}\n"
        f"STDERR:\n{resultado.stderr}"
    )


@pytest.mark.parametrize(
    (
        "tipo_flujo",
        "puede_adjuntar",
        "con_archivo",
        "tipo_respaldo",
        "valido",
        "campo_err",
        "tipo_efectivo",
    ),
    [
        # Compra directa sin archivo: válida y nunca produce clasificación ficticia
        (TipoFlujoGasto.COMPRA_DIRECTA, True, False, "", True, None, None),
        (
            TipoFlujoGasto.COMPRA_DIRECTA,
            True,
            False,
            Documento.Tipo.FACTURA_PROVEEDOR,
            True,
            None,
            None,
        ),
        (
            TipoFlujoGasto.COMPRA_DIRECTA,
            True,
            False,
            Documento.Tipo.PRESUPUESTO_PROFORMA,
            True,
            None,
            None,
        ),
        (TipoFlujoGasto.COMPRA_DIRECTA, False, False, "", True, None, None),
        # Compra directa con archivo: exige tipo válido explícito
        (TipoFlujoGasto.COMPRA_DIRECTA, True, True, "", False, "tipo_respaldo", None),
        (
            TipoFlujoGasto.COMPRA_DIRECTA,
            True,
            True,
            Documento.Tipo.PRESUPUESTO_PROFORMA,
            True,
            None,
            Documento.Tipo.PRESUPUESTO_PROFORMA,
        ),
        (
            TipoFlujoGasto.COMPRA_DIRECTA,
            True,
            True,
            Documento.Tipo.FACTURA_PROVEEDOR,
            True,
            None,
            Documento.Tipo.FACTURA_PROVEEDOR,
        ),
        (
            TipoFlujoGasto.COMPRA_DIRECTA,
            True,
            True,
            Documento.Tipo.TICKET_NO_FISCAL,
            False,
            "tipo_respaldo",
            None,
        ),
        (TipoFlujoGasto.COMPRA_DIRECTA, True, True, "INVENTADO", False, "tipo_respaldo", None),
        (
            TipoFlujoGasto.COMPRA_DIRECTA,
            False,
            True,
            Documento.Tipo.FACTURA_PROVEEDOR,
            False,
            "__all__",
            None,
        ),
        # Reintegro: archivo obligatorio y únicamente FACTURA_PROVEEDOR
        (TipoFlujoGasto.REINTEGRO, True, False, "", False, "respaldo_archivo", None),
        (
            TipoFlujoGasto.REINTEGRO,
            True,
            True,
            "",
            True,
            None,
            Documento.Tipo.FACTURA_PROVEEDOR,
        ),
        (
            TipoFlujoGasto.REINTEGRO,
            True,
            True,
            Documento.Tipo.FACTURA_PROVEEDOR,
            True,
            None,
            Documento.Tipo.FACTURA_PROVEEDOR,
        ),
        (
            TipoFlujoGasto.REINTEGRO,
            True,
            True,
            Documento.Tipo.PRESUPUESTO_PROFORMA,
            False,
            "tipo_respaldo",
            None,
        ),
        (
            TipoFlujoGasto.REINTEGRO,
            True,
            True,
            Documento.Tipo.TICKET_NO_FISCAL,
            False,
            "tipo_respaldo",
            None,
        ),
        (TipoFlujoGasto.REINTEGRO, False, False, "", False, "__all__", None),
        (TipoFlujoGasto.REINTEGRO, False, True, "", False, "__all__", None),
    ],
)
def test_respaldo_solicitud_form_matriz_sin_bd(
    tipo_flujo: str,
    puede_adjuntar: bool,
    con_archivo: bool,
    tipo_respaldo: str,
    valido: bool,
    campo_err: str | None,
    tipo_efectivo: str | None,
) -> None:
    """Valida toda la matriz (modalidad, permiso, archivo, tipo_respaldo) sin BD."""
    archivos = {"respaldo_archivo": pdf_comprobante("respaldo-matriz.pdf")} if con_archivo else {}
    form = RespaldoSolicitudForm(
        data={"tipo_respaldo": tipo_respaldo},
        files=archivos,
        tipo_flujo=tipo_flujo,
        puede_adjuntar=puede_adjuntar,
        cargar_configuracion=False,
    )
    assert form.is_valid() is valido
    if valido:
        assert form.cleaned_data["tipo_respaldo_efectivo"] == tipo_efectivo
    else:
        assert campo_err in form.errors


def test_solicitud_gasto_form_contrato_centro_costo_sin_bd() -> None:
    """Verifica obligatoriedad y placeholder de centro_costo en alta sin consultar BD."""
    campo_cc = SolicitudGastoForm.base_fields["centro_costo"]
    assert campo_cc.required is True
    assert campo_cc.empty_label == "Seleccioná un centro de costo…"
    assert isinstance(campo_cc, OptionalCentroCostoChoiceField)
    assert campo_cc.error_messages["required"] == "Seleccioná un centro de costo activo."

    opcional = OptionalCentroCostoChoiceField(
        queryset=CentroCosto.objects.none(),
        required=False,
    )
    assert opcional.required is False


def test_gestion_formularios_protege_gastos_sin_alterar_facturacion_sin_bd() -> None:
    """Protege centro_costo y respaldo_archivo en GASTO sin tocar FACTURACION."""
    assert "tipo_respaldo" in NO_EDITABLES
    base_gasto = campos_base("GASTO")
    assert "centro_costo" in base_gasto
    assert "respaldo_archivo" in base_gasto
    assert "tipo_respaldo" not in base_gasto

    assert protegido("GASTO", "centro_costo") is True
    assert protegido("GASTO", "respaldo_archivo") is True
    assert protegido("FACTURACION", "centro_costo") is False
    assert protegido("FACTURACION", "observaciones") is False


# ---------------------------------------------------------------------------
# B. G01 + D2 — Centro de costo obligatorio, catálogo vacío y subsanaciones
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_g01_alta_http_y_servicio_validan_centro_activo_y_catalogo_vacio(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """Valida catálogo vacío, centro ausente/inexistente/inactivo, instancia obsoleta y race."""
    user, actor = create_actor("sol_g01", ["gastos.presentar", "gastos.consultar_propias"])
    client = auth_client(user, actor)
    url = reverse("gastos:presentar")

    # 1. Catálogo vacío: GET informa y deshabilita envío; POST rechaza preservando datos.
    resp_vacio_get = client.get(url)
    assert resp_vacio_get.status_code == 200
    assert resp_vacio_get.context["tiene_centros_activos"] is False
    html_vacio = resp_vacio_get.content.decode("utf-8")
    assert 'id="ns-sin-centros-banner"' in html_vacio
    assert "No hay centros de costo activos configurados" in html_vacio
    assert "disabled" in html_vacio

    resp_vacio_post = client.post(
        url,
        {
            "concepto": "Insumo con catálogo vacío",
            "monto_estimado": "15000,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": "",
        },
    )
    assert resp_vacio_post.status_code == 400
    assert "centro_costo" in resp_vacio_post.context["form"].errors
    assert "Cooperadora" in resp_vacio_post.content.decode("utf-8")
    assert "Insumo con catálogo vacío" in resp_vacio_post.content.decode("utf-8")
    assert SolicitudGasto.objects.count() == 0
    assert TramiteBase.objects.count() == 0

    with pytest.raises(ValidationError) as exc_vacio:
        crear_solicitud_gasto(
            actor=actor,
            concepto="Servicio con catálogo vacío",
            monto_estimado=Decimal("1000.00"),
            centro_costo=None,
        )
    assert "centro_costo" in exc_vacio.value.message_dict
    assert "Cooperadora" in exc_vacio.value.message_dict["centro_costo"][0]

    # 2. Catálogo con un centro activo y otro inactivo.
    cc_activo = CentroCosto.objects.create(
        codigo="CC-ACT", nombre="Laboratorio Activo", activo=True
    )
    cc_inactivo = CentroCosto.objects.create(
        codigo="CC-INA", nombre="Laboratorio Inactivo", activo=False
    )

    resp_get_ok = client.get(url)
    assert resp_get_ok.status_code == 200
    html_ok = resp_get_ok.content.decode("utf-8")
    assert "Seleccioná un centro de costo…" in html_ok
    assert "Sin centro de costo" not in html_ok

    for invalido_http in ("", "999999", str(cc_inactivo.pk), "abc", "-1", "999999999999999999999"):
        resp_inv = client.post(
            url,
            {
                "concepto": "Alta inválida",
                "monto_estimado": "5000,00",
                "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
                "centro_costo": invalido_http,
            },
        )
        assert resp_inv.status_code == 400
        assert "centro_costo" in resp_inv.context["form"].errors

    no_guardado = CentroCosto(codigo="NO-DB", nombre="No guardado", activo=True)
    for invalido_srv in (
        None,
        "",
        True,
        False,
        0,
        -5,
        999999,
        cc_inactivo,
        cc_inactivo.pk,
        no_guardado,
    ):
        with pytest.raises(ValidationError) as exc_srv:
            crear_solicitud_gasto(
                actor=actor,
                concepto="Servicio inválido",
                monto_estimado=Decimal("5000.00"),
                centro_costo=invalido_srv,
            )
        assert "centro_costo" in exc_srv.value.message_dict
    assert SolicitudGasto.objects.count() == 0

    # 3. Instancia previamente activa desactivada en BD (race GET→POST y servicio).
    cc_baja = CentroCosto.objects.create(
        codigo="CC-BAJA", nombre="Centro a desactivar", activo=True
    )
    instancia_obsoleta = CentroCosto.objects.get(pk=cc_baja.pk)
    assert instancia_obsoleta.activo is True
    CentroCosto.objects.filter(pk=cc_baja.pk).update(activo=False)

    with pytest.raises(ValidationError) as exc_stale:
        crear_solicitud_gasto(
            actor=actor,
            concepto="Instancia obsoleta en memoria",
            monto_estimado=Decimal("5000.00"),
            centro_costo=instancia_obsoleta,
        )
    assert "centro_costo" in exc_stale.value.message_dict

    resp_race = client.post(
        url,
        {
            "concepto": "Desactivado entre GET y POST",
            "monto_estimado": "5000,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": str(cc_baja.pk),
        },
    )
    assert resp_race.status_code == 400
    assert "centro_costo" in resp_race.context["form"].errors
    assert SolicitudGasto.objects.count() == 0

    # 4. Servicio con PK y con instancia activa sincronizan TramiteBase.
    s1 = crear_solicitud_gasto(
        actor=actor,
        concepto="Alta por PK",
        monto_estimado=Decimal("1000.00"),
        centro_costo=cc_activo.pk,
    )
    s2 = crear_solicitud_gasto(
        actor=actor,
        concepto="Alta por instancia",
        monto_estimado=Decimal("2000.00"),
        centro_costo=cc_activo,
    )
    assert s1.centro_costo_id == cc_activo.pk
    assert s1.tramite_base.centro_costo_codigo == cc_activo.codigo
    assert s2.centro_costo_id == cc_activo.pk
    assert s2.tramite_base.centro_costo_codigo == cc_activo.codigo


@pytest.mark.django_db(transaction=True)
def test_g01_configuracion_formulario_antigua_y_nueva_no_debilitan_gastos(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """Ni configs antiguas ni nuevas pueden ocultar/opcionalizar centro o respaldo en Gastos."""
    admin_user, _ = create_actor("cfg_admin_7b", ["gastos.consultar_todas"])
    admin_actor = _con_grupos(admin_user, "gestion_configuracion")
    sol_user, sol_actor = create_actor(
        "cfg_sol_7b", ["gastos.presentar", "gastos.consultar_propias"]
    )
    _con_grupos(sol_user, "documentos_aporte")
    centro = asegurar_centro_costo_activo()

    ConfiguracionFormulario.objects.create(
        circuito="GASTO",
        revision=1,
        campos=[
            {
                "clave": "centro_costo",
                "etiqueta": "Centro imputado (personalizado)",
                "ayuda": "Elegí el laboratorio responsable.",
                "requerido": False,
                "activo": False,
                "tipo": "base",
                "opciones": [],
                "orden": 3,
            },
            {
                "clave": "respaldo_archivo",
                "etiqueta": "Respaldo comercial (personalizado)",
                "ayuda": "Adjuntá comprobante legible.",
                "requerido": False,
                "activo": False,
                "tipo": "base",
                "opciones": [],
                "orden": 8,
            },
        ],
    )

    _, esquema = esquema_editor("GASTO")
    por_clave = {c["clave"]: c for c in esquema}
    assert por_clave["centro_costo"]["protegido"] is True
    assert por_clave["centro_costo"]["activo"] is True
    assert por_clave["centro_costo"]["requerido"] is True
    assert por_clave["centro_costo"]["etiqueta"] == "Centro imputado (personalizado)"
    assert por_clave["respaldo_archivo"]["protegido"] is True
    assert por_clave["respaldo_archivo"]["activo"] is True
    assert "tipo_respaldo" not in por_clave

    form_gasto = SolicitudGastoForm()
    assert form_gasto.fields["centro_costo"].required is True
    assert form_gasto.fields["centro_costo"].disabled is False
    assert not form_gasto["centro_costo"].is_hidden

    form_respaldo = RespaldoSolicitudForm(
        tipo_flujo=TipoFlujoGasto.REINTEGRO, puede_adjuntar=True
    )
    assert not form_respaldo["respaldo_archivo"].is_hidden

    guardar_campo(
        admin_actor,
        "GASTO",
        "centro_costo",
        {
            "etiqueta": "Centro imputado v2",
            "ayuda": "Texto actualizado.",
            "tipo": "base",
            "requerido": False,
            "activo": False,
            "orden": 3,
            "opciones": "",
            "revision": 1,
        },
    )
    _, esquema_post = esquema_editor("GASTO")
    cc_cfg = next(c for c in esquema_post if c["clave"] == "centro_costo")
    assert cc_cfg["activo"] is True
    assert cc_cfg["requerido"] is True
    assert cc_cfg["etiqueta"] == "Centro imputado v2"

    client = auth_client(sol_user, sol_actor)
    resp = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Compra con config legacy",
            "monto_estimado": "1000,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": "",
            "configuracion_revision": "2",
        },
    )
    assert resp.status_code == 400
    assert "centro_costo" in resp.context["form"].errors

    # Facturación mantiene la configurabilidad previa de centro_costo.
    guardar_campo(
        admin_actor,
        "FACTURACION",
        "centro_costo",
        {
            "etiqueta": "Centro Facturación",
            "ayuda": "",
            "tipo": "base",
            "requerido": False,
            "activo": True,
            "orden": 6,
            "opciones": "GISTAQ | GISTAQ",
            "revision": 0,
        },
    )
    _, esquema_fac = esquema_editor("FACTURACION")
    fac_cc = next(c for c in esquema_fac if c["clave"] == "centro_costo")
    assert fac_cc["protegido"] is False
    assert fac_cc["requerido"] is False
    assert centro.pk > 0


@pytest.mark.django_db(transaction=True)
def test_d2_subsanacion_y_legado_centro_costo(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """Cubre las reglas D2 para solicitudes preexistentes, observadas y centros inactivos."""
    sol_user, _ = create_actor("sol_d2_7b", ["gastos.presentar", "gastos.consultar_propias"])
    sol_actor = _con_grupos(sol_user, "documentos_aporte", "documentos_metadatos")
    _, op_actor = create_actor("op_d2_7b", ["gastos.decidir", "gastos.consultar_todas"])
    client = auth_client(sol_user, sol_actor)

    # 1. Legado sin centro con catálogo vacío: consultable, reportable y subsanable.
    legado = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto="Legado sin centro",
        monto_estimado=Decimal("3000.00"),
        centro_costo=None,
        estado=EstadoSolicitud.PRESENTADA,
    )
    assert client.get(reverse("gastos:detalle", args=[legado.pk])).status_code == 200
    reporte = obtener_reporte_cuatrimestral_gastos(
        anio=legado.fecha_creacion.year, corte="anual"
    )
    assert reporte is not None

    decide_expense(
        actor=op_actor,
        solicitud_id=legado.pk,
        action="observar",
        expected_version=legado.version,
        motivo="Aclarar concepto sin centros activos.",
    )
    legado.refresh_from_db()
    form_sin_cat = CorregirSolicitudGastoForm(solicitud=legado)
    assert form_sin_cat.fields["centro_costo"].required is False
    assert form_sin_cat.hay_centros_activos is False

    resp_legado_ok = client.post(
        reverse("gastos:corregir", args=[legado.pk]),
        {
            "version": str(legado.version),
            "concepto": "Legado corregido sin catálogo",
            "monto_estimado": "3200,00",
            "centro_costo": "",
        },
    )
    assert resp_legado_ok.status_code == 302
    legado.refresh_from_db()
    assert legado.centro_costo is None
    assert legado.estado == EstadoSolicitud.PRESENTADA

    # 2. Con catálogo activo, una nueva observación sobre legado exige elegir centro activo.
    cc_activo = CentroCosto.objects.create(
        codigo="D2-ACT", nombre="Centro D2 Activo", activo=True
    )
    cc_otro_inactivo = CentroCosto.objects.create(
        codigo="D2-INA", nombre="Centro D2 Inactivo", activo=False
    )
    decide_expense(
        actor=op_actor,
        solicitud_id=legado.pk,
        action="observar",
        expected_version=legado.version,
        motivo="Ahora existe catálogo activo.",
    )
    legado.refresh_from_db()

    # Acciones no integrales (bancarios y reenvío por respaldo) no quedan bloqueadas por D2.
    resp_trf = client.post(
        reverse("gastos:datos-transferencia", args=[legado.pk]),
        {**DATOS_BANCARIOS, "centro_costo": ""},
    )
    assert resp_trf.status_code == 302

    form_con_cat = CorregirSolicitudGastoForm(solicitud=legado)
    assert form_con_cat.fields["centro_costo"].required is True
    assert form_con_cat.hay_centros_activos is True

    resp_sin_cc = client.post(
        reverse("gastos:corregir", args=[legado.pk]),
        {
            "version": str(legado.version),
            "concepto": "Legado sin elegir centro",
            "monto_estimado": "3200,00",
            "centro_costo": "",
        },
    )
    assert resp_sin_cc.status_code == 400
    assert "centro_costo" in resp_sin_cc.context["form"].errors

    with pytest.raises(InvalidSubsanacionInputError):
        corregir_solicitud_gasto(
            actor=sol_actor,
            solicitud_id=legado.pk,
            expected_version=legado.version,
            concepto="Legado servicio sin centro",
            monto_estimado=Decimal("3200.00"),
            centro_costo=None,
        )

    incorporar(
        actor=sol_actor,
        referencia=f"gastos:{legado.pk}",
        archivo=pdf_comprobante("presupuesto-legado.pdf"),
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    resp_reenvio_resp = client.post(
        reverse("gastos:corregir", args=[legado.pk]),
        {"accion": "reenviar_por_respaldo", "version": str(legado.version)},
    )
    assert resp_reenvio_resp.status_code == 302
    legado.refresh_from_db()
    assert legado.centro_costo is None
    assert legado.estado == EstadoSolicitud.PRESENTADA

    # 3. Solicitud con centro: no puede perderlo a None; si se desactiva, puede conservarlo.
    cc_propio = CentroCosto.objects.create(codigo="D2-PROP", nombre="Centro Propio", activo=True)
    con_cc = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto="Solicitud con centro",
        monto_estimado=Decimal("4000.00"),
        centro_costo=cc_propio,
        estado=EstadoSolicitud.PRESENTADA,
    )
    cc_propio.activo = False
    cc_propio.save(update_fields=["activo"])

    decide_expense(
        actor=op_actor,
        solicitud_id=con_cc.pk,
        action="observar",
        expected_version=con_cc.version,
        motivo="Revisar concepto con centro ya desactivado.",
    )
    con_cc.refresh_from_db()
    form_inactivo = CorregirSolicitudGastoForm(solicitud=con_cc)
    assert form_inactivo.fields["centro_costo"].required is True
    assert form_inactivo.centro_costo_actual_inactivo is True

    with pytest.raises(InvalidSubsanacionInputError):
        corregir_solicitud_gasto(
            actor=sol_actor,
            solicitud_id=con_cc.pk,
            expected_version=con_cc.version,
            concepto="Intento quitar centro",
            monto_estimado=Decimal("4000.00"),
            centro_costo=None,
        )
    otro_obsoleto = CentroCosto(
        pk=cc_otro_inactivo.pk, codigo="D2-INA", nombre="Otro", activo=True
    )
    with pytest.raises(InvalidSubsanacionInputError):
        corregir_solicitud_gasto(
            actor=sol_actor,
            solicitud_id=con_cc.pk,
            expected_version=con_cc.version,
            concepto="Intento otro inactivo",
            monto_estimado=Decimal("4000.00"),
            centro_costo=otro_obsoleto,
        )
    corregida = corregir_solicitud_gasto(
        actor=sol_actor,
        solicitud_id=con_cc.pk,
        expected_version=con_cc.version,
        concepto="Solicitud conservando centro desactivado",
        monto_estimado=Decimal("4100.00"),
        centro_costo=cc_propio.pk,
    )
    assert corregida.centro_costo_id == cc_propio.pk
    assert cc_activo.pk > 0


# ---------------------------------------------------------------------------
# C. G02 — Factura obligatoria en Reintegros, atomicidad y 6 estados en subsanación
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_g02_reintegro_exige_factura_valida_y_permiso_documental(
    create_actor: Any,
    auth_client: Any,
    settings: Any,
) -> None:
    """Valida archivo obligatorio, tipo factura, archivo inválido y permiso documental."""
    centro = asegurar_centro_costo_activo()
    url = reverse("gastos:presentar")

    # 1. Sin documentos.incorporar: 403 en REINTEGRO preservando datos; COMPRA_DIRECTA OK.
    sin_doc_user, sin_doc_actor = create_actor(
        "sol_sin_doc_7b", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client_sin_doc = auth_client(sin_doc_user, sin_doc_actor)
    resp_get_sin_doc = client_sin_doc.get(url)
    assert resp_get_sin_doc.status_code == 200
    assert 'id="ns-reintegro-sin-permiso"' in resp_get_sin_doc.content.decode("utf-8")

    resp_reint_403 = client_sin_doc.post(
        url,
        {
            "concepto": "Reintegro sin permiso documental",
            "monto_estimado": "7500,00",
            "tipo_flujo": TipoFlujoGasto.REINTEGRO,
            "centro_costo": str(centro.pk),
        },
    )
    assert resp_reint_403.status_code == 403
    assert "Reintegro sin permiso documental" in resp_reint_403.content.decode("utf-8")
    assert SolicitudGasto.objects.count() == 0

    with pytest.raises(PermissionDenied):
        crear_solicitud_gasto(
            actor=sin_doc_actor,
            concepto="Reintegro servicio sin permiso",
            monto_estimado=Decimal("7500.00"),
            tipo_flujo=TipoFlujoGasto.REINTEGRO,
            centro_costo=centro,
            respaldo_archivo=pdf_comprobante("sin-permiso.pdf"),
        )
    assert SolicitudGasto.objects.count() == 0

    resp_cd_ok = client_sin_doc.post(
        url,
        {
            "concepto": "Compra directa sin permiso documental",
            "monto_estimado": "7500,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": str(centro.pk),
        },
    )
    assert resp_cd_ok.status_code == 302

    # 2. Con documentos.incorporar: validaciones estrictas en REINTEGRO.
    sol_user, _ = create_actor("sol_reint_7b", ["gastos.presentar", "gastos.consultar_propias"])
    sol_actor = _con_grupos(sol_user, "documentos_aporte")
    client = auth_client(sol_user, sol_actor)

    resp_sin_archivo = client.post(
        url,
        {
            "concepto": "Reintegro sin factura",
            "monto_estimado": "12000,00",
            "tipo_flujo": TipoFlujoGasto.REINTEGRO,
            "centro_costo": str(centro.pk),
        },
    )
    assert resp_sin_archivo.status_code == 400
    assert "respaldo_archivo" in resp_sin_archivo.context["respaldo_form"].errors
    html_sin_archivo = resp_sin_archivo.content.decode("utf-8")
    assert "Reintegro sin factura" in html_sin_archivo
    # Sin JS, tras error en reintegro el selector de tipo sigue visible para Compra directa.
    assert 'name="tipo_respaldo"' in html_sin_archivo
    assert "data-respaldo-tipo-grupo hidden" not in html_sin_archivo

    with pytest.raises(ValidationError) as exc_sin:
        crear_solicitud_gasto(
            actor=sol_actor,
            concepto="Reintegro servicio sin factura",
            monto_estimado=Decimal("12000.00"),
            tipo_flujo=TipoFlujoGasto.REINTEGRO,
            centro_costo=centro,
        )
    assert "respaldo_archivo" in exc_sin.value.message_dict

    archivo_invalido = SimpleUploadedFile(
        "malicioso.exe", b"MZ\x90\x00not-a-pdf", "application/octet-stream"
    )
    resp_arch_inv = client.post(
        url,
        {
            "concepto": "Reintegro archivo inválido",
            "monto_estimado": "12000,00",
            "tipo_flujo": TipoFlujoGasto.REINTEGRO,
            "centro_costo": str(centro.pk),
            "respaldo_archivo": archivo_invalido,
        },
    )
    assert resp_arch_inv.status_code == 400
    assert "respaldo_archivo" in resp_arch_inv.context["respaldo_form"].errors

    with pytest.raises(ArchivoInvalido):
        crear_solicitud_gasto(
            actor=sol_actor,
            concepto="Reintegro servicio archivo inválido",
            monto_estimado=Decimal("12000.00"),
            tipo_flujo=TipoFlujoGasto.REINTEGRO,
            centro_costo=centro,
            respaldo_archivo=SimpleUploadedFile("malo.pdf", b"no-pdf", "application/pdf"),
        )

    for tipo_mal in (
        Documento.Tipo.PRESUPUESTO_PROFORMA,
        Documento.Tipo.TICKET_NO_FISCAL,
        "OTRO",
    ):
        resp_tipo_mal = client.post(
            url,
            {
                "concepto": "Reintegro con tipo incompatible",
                "monto_estimado": "12000,00",
                "tipo_flujo": TipoFlujoGasto.REINTEGRO,
                "centro_costo": str(centro.pk),
                "tipo_respaldo": tipo_mal,
                "respaldo_archivo": pdf_comprobante("presupuesto-en-reintegro.pdf"),
            },
        )
        assert resp_tipo_mal.status_code == 400
        assert "tipo_respaldo" in resp_tipo_mal.context["respaldo_form"].errors

        with pytest.raises(ValidationError) as exc_tipo:
            crear_solicitud_gasto(
                actor=sol_actor,
                concepto="Reintegro servicio tipo malo",
                monto_estimado=Decimal("12000.00"),
                tipo_flujo=TipoFlujoGasto.REINTEGRO,
                centro_costo=centro,
                tipo_respaldo=tipo_mal,
                respaldo_archivo=pdf_comprobante("presupuesto-srv.pdf"),
            )
        assert "tipo_respaldo" in exc_tipo.value.message_dict

    assert not SolicitudGasto.objects.filter(solicitante=sol_user).exists()
    assert not Documento.objects.exists()
    assert _archivos_en_disco(Path(settings.DOCUMENT_STORAGE_ROOT)) == []

    # 3. Reintegro válido sin enviar tipo_respaldo -> 302 + FACTURA_PROVEEDOR sin revisión.
    resp_ok = client.post(
        url,
        {
            "concepto": "Reintegro válido con factura",
            "monto_estimado": "18500,50",
            "tipo_flujo": TipoFlujoGasto.REINTEGRO,
            "centro_costo": str(centro.pk),
            "respaldo_archivo": pdf_comprobante("factura-reintegro-ok.pdf"),
            **DATOS_BANCARIOS,
        },
    )
    assert resp_ok.status_code == 302
    sol = SolicitudGasto.objects.get(solicitante=sol_user)
    assert sol.tipo_flujo == TipoFlujoGasto.REINTEGRO
    doc = Documento.objects.get(solicitud_gasto=sol)
    assert doc.tipo == Documento.Tipo.FACTURA_PROVEEDOR
    assert not doc.revisiones.exists()


@pytest.mark.django_db(transaction=True)
def test_g02_atomicidad_rollback_sin_huerfanos_en_fallo_almacenamiento_y_respuesta(
    create_actor: Any,
    auth_client: Any,
    settings: Any,
    monkeypatch: Any,
) -> None:
    """Ante fallo de almacenamiento o posterior, no quedan filas, avisos ni archivos huérfanos."""
    sol_user, _ = create_actor("sol_atom_7b", ["gastos.presentar", "gastos.consultar_propias"])
    sol_actor = _con_grupos(sol_user, "documentos_aporte")
    centro = asegurar_centro_costo_activo()
    client = auth_client(sol_user, sol_actor)
    raiz = Path(settings.DOCUMENT_STORAGE_ROOT)
    url = reverse("gastos:presentar")

    def fallo_incorporar(*args: Any, **kwargs: Any) -> Any:
        raise OSError("Disco lleno sintético")

    with monkeypatch.context() as mp:
        mp.setattr("gastos.services.incorporar", fallo_incorporar)
        resp_503 = client.post(
            url,
            {
                "concepto": "Reintegro con fallo storage",
                "monto_estimado": "9000,00",
                "tipo_flujo": TipoFlujoGasto.REINTEGRO,
                "centro_costo": str(centro.pk),
                "respaldo_archivo": pdf_comprobante("fallo-disco.pdf"),
                **DATOS_BANCARIOS,
            },
        )
    assert resp_503.status_code == 503
    assert SolicitudGasto.objects.count() == 0
    assert TramiteBase.objects.count() == 0
    assert RevisionDatosTransferencia.objects.count() == 0
    assert Documento.objects.count() == 0
    assert Aviso.objects.count() == 0
    assert _archivos_en_disco(raiz) == []

    def fallo_guardar_respuesta(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("Fallo sintético posterior a incorporar")

    with monkeypatch.context() as mp:
        mp.setattr("gestion.formularios.guardar_respuesta", fallo_guardar_respuesta)
        with pytest.raises(RuntimeError, match="Fallo sintético posterior a incorporar"):
            crear_solicitud_gasto(
                actor=sol_actor,
                concepto="Reintegro con fallo posterior",
                monto_estimado=Decimal("9000.00"),
                tipo_flujo=TipoFlujoGasto.REINTEGRO,
                centro_costo=centro,
                datos_transferencia={**DATOS_BANCARIOS, "centro_costo": centro.nombre},
                respaldo_archivo=pdf_comprobante("debe-compensarse.pdf"),
            )

    assert SolicitudGasto.objects.count() == 0
    assert TramiteBase.objects.count() == 0
    assert RevisionDatosTransferencia.objects.count() == 0
    assert Documento.objects.count() == 0
    assert Aviso.objects.count() == 0
    assert _archivos_en_disco(raiz) == []


@pytest.mark.django_db(transaction=True)
def test_g02_subsanacion_reintegro_observado_distingue_los_6_estados_documentales(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """Distingue ausente, pendiente_revision, aceptada, observada, rechazada y reemplazada."""
    sol_user, _ = create_actor(
        "sol_obs_reint_7b", ["gastos.presentar", "gastos.consultar_propias"]
    )
    sol_actor = _con_grupos(sol_user, "documentos_aporte", "documentos_metadatos")
    op_user, _ = create_actor("op_obs_reint_7b", ["gastos.decidir", "gastos.consultar_todas"])
    op_actor = _con_grupos(
        op_user, "documentos_aporte", "documentos_revision", "documentos_metadatos"
    )
    centro = asegurar_centro_costo_activo()
    client = auth_client(sol_user, sol_actor)

    sol = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto="Reintegro legado observado",
        monto_estimado=Decimal("6000.00"),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=centro,
        estado=EstadoSolicitud.PRESENTADA,
    )
    RevisionDatosTransferencia.objects.create(
        solicitud=sol,
        numero_revision=1,
        actor=sol_user,
        centro_costo=centro.nombre,
        **DATOS_BANCARIOS,
    )
    decide_expense(
        actor=op_actor,
        solicitud_id=sol.pk,
        action="observar",
        expected_version=sol.version,
        motivo="Adjuntar factura válida.",
    )
    sol.refresh_from_db()
    assert evaluar_respaldo_vigente_reintegro(sol).estado == "ausente"
    assert evaluar_respaldo_vigente_reintegro(sol).valido_para_subsanar is False

    # Un TICKET_NO_FISCAL no satisface la factura ni habilita reenviar_por_respaldo.
    incorporar(
        actor=sol_actor,
        referencia=f"gastos:{sol.pk}",
        archivo=pdf_comprobante("ticket-no-fiscal.pdf"),
        tipo=Documento.Tipo.TICKET_NO_FISCAL,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    assert evaluar_respaldo_vigente_reintegro(sol).estado == "ausente"
    resp_reenvio_ticket = client.post(
        reverse("gastos:corregir", args=[sol.pk]),
        {"accion": "reenviar_por_respaldo", "version": str(sol.version)},
    )
    assert resp_reenvio_ticket.status_code == 400

    with pytest.raises(InvalidSubsanacionInputError):
        corregir_solicitud_gasto(
            actor=sol_actor,
            solicitud_id=sol.pk,
            expected_version=sol.version,
            concepto="Sin factura aún",
            monto_estimado=Decimal("6100.00"),
            centro_costo=centro.pk,
        )

    # pendiente_revision -> permite subsanar otros datos sin volver a subir ni rechazarla.
    fac_v1 = incorporar(
        actor=sol_actor,
        referencia=f"gastos:{sol.pk}",
        archivo=pdf_comprobante("factura-v1.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    est_pend = evaluar_respaldo_vigente_reintegro(sol)
    assert est_pend.estado == "pendiente_revision"
    assert est_pend.valido_para_subsanar is True

    resp_ok_pend = client.post(
        reverse("gastos:corregir", args=[sol.pk]),
        {
            "version": str(sol.version),
            "concepto": "Reintegro corregido con factura pendiente",
            "monto_estimado": "6200,00",
            "centro_costo": str(centro.pk),
        },
    )
    assert resp_ok_pend.status_code == 302
    sol.refresh_from_db()
    assert sol.estado == EstadoSolicitud.PRESENTADA
    assert not fac_v1.revisiones.exists()

    # observada -> bloquea subsanación hasta reemplazar la factura.
    revisar(
        actor=op_actor,
        documento_id=fac_v1.pk,
        resultado=RevisionDocumento.Resultado.OBSERVADO,
        motivo="Factura borrosa.",
        revision_esperada=0,
    )
    decide_expense(
        actor=op_actor,
        solicitud_id=sol.pk,
        action="observar",
        expected_version=sol.version,
        motivo="Reemplazar factura borrosa.",
    )
    sol.refresh_from_db()
    assert evaluar_respaldo_vigente_reintegro(sol).estado == "observada"
    with pytest.raises(InvalidSubsanacionInputError):
        corregir_solicitud_gasto(
            actor=sol_actor,
            solicitud_id=sol.pk,
            expected_version=sol.version,
            concepto="Intento con factura observada",
            monto_estimado=Decimal("6200.00"),
            centro_costo=centro.pk,
        )

    # aceptada -> permite subsanar sin volver a subir la factura.
    fac_v2 = incorporar(
        actor=sol_actor,
        referencia=f"gastos:{sol.pk}",
        archivo=pdf_comprobante("factura-v2.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
        reemplaza_id=fac_v1.pk,
    )
    revisar(
        actor=op_actor,
        documento_id=fac_v2.pk,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
        revision_esperada=0,
    )
    assert evaluar_respaldo_vigente_reintegro(sol).estado == "aceptada"
    corregir_solicitud_gasto(
        actor=sol_actor,
        solicitud_id=sol.pk,
        expected_version=sol.version,
        concepto="Ajuste de concepto con factura aceptada",
        monto_estimado=Decimal("6300.00"),
        centro_costo=centro.pk,
    )
    sol.refresh_from_db()
    assert sol.estado == EstadoSolicitud.PRESENTADA

    # rechazada -> versión anterior aceptada reemplazada NUNCA vuelve a contar como vigente.
    # SEC-01: un solicitante no puede reemplazar un documento aceptado; lo hace un operador.
    fac_v3 = incorporar(
        actor=op_actor,
        referencia=f"gastos:{sol.pk}",
        archivo=pdf_comprobante("factura-v3-mala.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
        reemplaza_id=fac_v2.pk,
    )
    revisar(
        actor=op_actor,
        documento_id=fac_v3.pk,
        resultado=RevisionDocumento.Resultado.RECHAZADO,
        motivo="CUIT incorrecto.",
        revision_esperada=0,
    )
    decide_expense(
        actor=op_actor,
        solicitud_id=sol.pk,
        action="observar",
        expected_version=sol.version,
        motivo="Factura rechazada.",
    )
    sol.refresh_from_db()
    est_rech = evaluar_respaldo_vigente_reintegro(sol)
    assert est_rech.estado == "rechazada"
    assert est_rech.valido_para_subsanar is False
    assert est_rech.documento_id == fac_v3.pk
    with pytest.raises(InvalidSubsanacionInputError):
        corregir_solicitud_gasto(
            actor=sol_actor,
            solicitud_id=sol.pk,
            expected_version=sol.version,
            concepto="No debe reutilizar fac_v2 reemplazada",
            monto_estimado=Decimal("6300.00"),
            centro_costo=centro.pk,
        )

    # fac_v3 fue incorporada por operación; el reemplazo coherente lo realiza el operador.
    incorporar(
        actor=op_actor,
        referencia=f"gastos:{sol.pk}",
        archivo=pdf_comprobante("factura-v4-ok.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
        reemplaza_id=fac_v3.pk,
    )
    resp_reenvio_ok = client.post(
        reverse("gastos:corregir", args=[sol.pk]),
        {"accion": "reenviar_por_respaldo", "version": str(sol.version)},
    )
    assert resp_reenvio_ok.status_code == 302
    sol.refresh_from_db()
    assert sol.estado == EstadoSolicitud.PRESENTADA


# ---------------------------------------------------------------------------
# D. G03 — Tipo de respaldo en Compra directa y efectos posteriores reales
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_g03_compra_directa_tipificacion_explicita_y_sin_documentos_ficticios(
    create_actor: Any,
    auth_client: Any,
    settings: Any,
) -> None:
    """Admite sin archivo, presupuesto o factura; rechaza archivo sin tipo o manipulado."""
    sol_user, _ = create_actor("sol_g03_7b", ["gastos.presentar", "gastos.consultar_propias"])
    sol_actor = _con_grupos(sol_user, "documentos_aporte")
    centro = asegurar_centro_costo_activo()
    client = auth_client(sol_user, sol_actor)
    url = reverse("gastos:presentar")

    resp_sin_tipo = client.post(
        url,
        {
            "concepto": "Compra con archivo sin tipo",
            "monto_estimado": "10000,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": str(centro.pk),
            "tipo_respaldo": "",
            "respaldo_archivo": pdf_comprobante("sin-tipo.pdf"),
        },
    )
    assert resp_sin_tipo.status_code == 400
    assert "tipo_respaldo" in resp_sin_tipo.context["respaldo_form"].errors
    assert SolicitudGasto.objects.count() == 0
    assert _archivos_en_disco(Path(settings.DOCUMENT_STORAGE_ROOT)) == []

    for tipo_inv in (Documento.Tipo.TICKET_NO_FISCAL, Documento.Tipo.COMPROBANTE_PAGO, "FALSO"):
        resp_inv = client.post(
            url,
            {
                "concepto": "Compra con tipo manipulado",
                "monto_estimado": "10000,00",
                "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
                "centro_costo": str(centro.pk),
                "tipo_respaldo": tipo_inv,
                "respaldo_archivo": pdf_comprobante("manipulado.pdf"),
            },
        )
        assert resp_inv.status_code == 400
        assert "tipo_respaldo" in resp_inv.context["respaldo_form"].errors
    assert SolicitudGasto.objects.count() == 0

    resp_sin_arch = client.post(
        url,
        {
            "concepto": "Compra sin archivo con tipo seleccionado",
            "monto_estimado": "10000,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": str(centro.pk),
            "tipo_respaldo": Documento.Tipo.FACTURA_PROVEEDOR,
        },
    )
    assert resp_sin_arch.status_code == 302
    sol_sin = SolicitudGasto.objects.get(concepto="Compra sin archivo con tipo seleccionado")
    assert not Documento.objects.filter(solicitud_gasto=sol_sin).exists()

    resp_pres = client.post(
        url,
        {
            "concepto": "Compra con presupuesto explícito",
            "monto_estimado": "15000,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": str(centro.pk),
            "tipo_respaldo": Documento.Tipo.PRESUPUESTO_PROFORMA,
            "respaldo_archivo": pdf_comprobante("presupuesto-cd.pdf"),
        },
    )
    assert resp_pres.status_code == 302
    sol_pres = SolicitudGasto.objects.get(concepto="Compra con presupuesto explícito")
    assert Documento.objects.get(solicitud_gasto=sol_pres).tipo == (
        Documento.Tipo.PRESUPUESTO_PROFORMA
    )

    resp_fac = client.post(
        url,
        {
            "concepto": "Compra con factura al presentar",
            "monto_estimado": "22000,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": str(centro.pk),
            "tipo_respaldo": Documento.Tipo.FACTURA_PROVEEDOR,
            "respaldo_archivo": pdf_comprobante("factura-cd.pdf"),
        },
    )
    assert resp_fac.status_code == 302
    sol_fac = SolicitudGasto.objects.get(concepto="Compra con factura al presentar")
    doc_fac = Documento.objects.get(solicitud_gasto=sol_fac)
    assert doc_fac.tipo == Documento.Tipo.FACTURA_PROVEEDOR
    assert not PagoExterno.objects.filter(solicitud=sol_fac).exists()
    assert not doc_fac.revisiones.exists()


@pytest.mark.django_db(transaction=True)
def test_g03_efectos_posteriores_factura_vs_presupuesto_en_compra_directa(
    create_actor: Any,
    settings: Any,
) -> None:
    """Verifica revisión, pago C01, deuda documental, cierre y ZIP para factura vs presupuesto."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = "documentos.c01.ProveedorDocumentalGastos"
    centro = asegurar_centro_costo_activo()

    sol_user, _ = create_actor("sol_e2e_g03", ["gastos.presentar", "gastos.consultar_propias"])
    sol_actor = _con_grupos(sol_user, "documentos_aporte", "documentos_metadatos")

    op_user, _ = create_actor("op_e2e_g03", ["gastos.decidir", "gastos.consultar_todas"])
    op_actor = _con_grupos(
        op_user,
        "gastos_pago",
        "gastos_cierre",
        "documentos_aporte",
        "documentos_revision",
        "documentos_metadatos",
        "documentos_descarga",
    )

    sol_fac = crear_solicitud_gasto(
        actor=sol_actor,
        concepto="Compra directa con factura previa al pago",
        monto_estimado=Decimal("30000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centro,
        respaldo_archivo=pdf_comprobante("factura-inicial-cd.pdf"),
        tipo_respaldo=Documento.Tipo.FACTURA_PROVEEDOR,
    )
    doc_fac = Documento.objects.get(solicitud_gasto=sol_fac)
    assert doc_fac.tipo == Documento.Tipo.FACTURA_PROVEEDOR
    assert not PagoExterno.objects.filter(solicitud=sol_fac).exists()

    decide_expense(
        actor=op_actor,
        solicitud_id=sol_fac.pk,
        action="aceptar",
        expected_version=sol_fac.version,
        motivo="",
    )
    sol_fac.refresh_from_db()

    proveedor = ProveedorDocumentalGastos()
    opciones = proveedor.listar_opciones_para_pago(actor=op_actor, gasto=sol_fac)
    assert any(
        op.referencia_documental == str(doc_fac.referencia_version)
        and op.tipo_documento == "factura"
        for op in opciones
    )

    fecha_pago = date(2026, 6, 15)
    registrar_pago_externo(
        actor=op_actor,
        solicitud_id=sol_fac.pk,
        fecha_pago=fecha_pago,
        referencia_documental=str(doc_fac.referencia_version),
        monto_bruto=Decimal("30000.00"),
        referencia_externa="TRF-G03-FAC",
        comprobante_bancario=pdf_comprobante("banco-fac.pdf"),
        document_provider=proveedor,
    )
    assert not compras_directas_con_deuda_documental().filter(pk=sol_fac.pk).exists()
    assert evaluar_requisitos_cierre(sol_fac).puede_cerrar is False

    revisar(
        actor=op_actor,
        documento_id=doc_fac.pk,
        resultado=RevisionDocumento.Resultado.OBSERVADO,
        motivo="Falta CAE legible.",
        revision_esperada=0,
    )
    assert compras_directas_con_deuda_documental().filter(pk=sol_fac.pk).exists()
    assert evaluar_requisitos_cierre(sol_fac).puede_cerrar is False

    doc_fac_v2 = incorporar(
        actor=sol_actor,
        referencia=f"gastos:{sol_fac.pk}",
        archivo=pdf_comprobante("factura-cd-v2.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
        reemplaza_id=doc_fac.pk,
    )
    assert not compras_directas_con_deuda_documental().filter(pk=sol_fac.pk).exists()

    revisar(
        actor=op_actor,
        documento_id=doc_fac_v2.pk,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
        revision_esperada=0,
    )
    doc_comp_pago = Documento.objects.get(
        solicitud_gasto=sol_fac,
        tipo=Documento.Tipo.COMPROBANTE_PAGO,
        sucesor__isnull=True,
    )
    revisar(
        actor=op_actor,
        documento_id=doc_comp_pago.pk,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
        revision_esperada=0,
    )
    eval_ok = evaluar_requisitos_cierre(sol_fac)
    assert eval_ok.puede_cerrar is True
    sol_fac.refresh_from_db()
    cierre = cerrar_solicitud_gasto(
        actor=op_actor,
        solicitud_id=sol_fac.pk,
        expected_version=sol_fac.version,
        huella_cierre=eval_ok.huella_cierre,
    )
    assert cierre.pk is not None

    # El ZIP incluye específicamente la factura vigente v2 y excluye la v1 reemplazada.
    archivo_zip, _nombre_zip = generar_zip_rendicion_mensual(op_actor, anio=2026, mes=6)
    try:
        with zipfile.ZipFile(archivo_zip, "r") as zf:
            nombres = zf.namelist()
        assert "indice.csv" in nombres
        assert any("factura_proveedor_v2_factura-cd-v2.pdf" in n for n in nombres)
        assert not any("factura-inicial-cd.pdf" in n for n in nombres)
    finally:
        archivo_zip.close()

    # Compra directa con PRESUPUESTO_PROFORMA mantiene deuda de factura definitiva tras pagar.
    sol_pres = crear_solicitud_gasto(
        actor=sol_actor,
        concepto="Compra directa con presupuesto previo al pago",
        monto_estimado=Decimal("18000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centro,
        respaldo_archivo=pdf_comprobante("presupuesto-inicial-cd.pdf"),
        tipo_respaldo=Documento.Tipo.PRESUPUESTO_PROFORMA,
    )
    doc_pres = Documento.objects.get(solicitud_gasto=sol_pres)
    assert doc_pres.tipo == Documento.Tipo.PRESUPUESTO_PROFORMA
    decide_expense(
        actor=op_actor,
        solicitud_id=sol_pres.pk,
        action="aceptar",
        expected_version=sol_pres.version,
        motivo="",
    )
    sol_pres.refresh_from_db()
    registrar_pago_externo(
        actor=op_actor,
        solicitud_id=sol_pres.pk,
        fecha_pago=fecha_pago,
        referencia_documental=str(doc_pres.referencia_version),
        monto_bruto=Decimal("18000.00"),
        referencia_externa="TRF-G03-PRES",
        comprobante_bancario=pdf_comprobante("banco-pres.pdf"),
        document_provider=proveedor,
    )
    assert compras_directas_con_deuda_documental().filter(pk=sol_pres.pk).exists()
