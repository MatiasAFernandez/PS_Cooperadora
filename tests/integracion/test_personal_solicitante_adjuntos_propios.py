"""Pruebas de adjuntos propios para personal de Cooperadora con perfil Solicitante."""

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from documentos.models import Documento
from facturacion.models import SolicitudFacturacion
from facturacion.workflow import emitir_token
from gastos.models import CentroCosto, SolicitudGasto, TipoFlujoGasto
from gestion.formularios import configuracion, guardar_campo
from identidad.services import actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import activar_identidad_local, asegurar_cuenta_local

PDF_MINIMO = b"%PDF-1.7\nRespaldo sintetico propio\n%%EOF"


def _pdf(nombre: str = "respaldo.pdf") -> SimpleUploadedFile:
    return SimpleUploadedFile(nombre, PDF_MINIMO, content_type="application/pdf")


@pytest.fixture
def personal_con_solicitante(db, settings, tmp_path):
    activar_identidad_local(settings)
    settings.DOCUMENT_STORAGE_ROOT = tmp_path / "privado"
    User = get_user_model()
    personal = User.objects.create_user(
        username="operario_solicitante",
        email="operario.solicitante@example.test",
        password="demo",
    )
    tercero = User.objects.create_user(
        username="tercero_solicitante",
        email="tercero.solicitante@example.test",
        password="demo",
    )
    asegurar_cuenta_local(personal)
    asegurar_cuenta_local(tercero)
    for nombre in (
        "gastos_solicitante",
        "facturacion_solicitante",
        "gastos_operacion",
        "facturacion_operacion",
        "documentos_aporte",
        "documentos_metadatos",
        "documentos_descarga",
    ):
        personal.groups.add(Group.objects.get_or_create(name=nombre)[0])
    tercero.groups.add(Group.objects.get_or_create(name="gastos_solicitante")[0])
    centro, _ = CentroCosto.objects.get_or_create(
        codigo="COOP_TEST", defaults={"nombre": "Cooperadora Test", "activo": True}
    )
    cliente = Client()
    cliente.force_login(personal)
    return personal, tercero, centro, cliente


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("tipo_flujo", "tipo_respaldo", "tipo_esperado"),
    [
        (
            TipoFlujoGasto.COMPRA_DIRECTA,
            Documento.Tipo.PRESUPUESTO_PROFORMA,
            Documento.Tipo.PRESUPUESTO_PROFORMA,
        ),
        (
            TipoFlujoGasto.COMPRA_DIRECTA,
            Documento.Tipo.FACTURA_PROVEEDOR,
            Documento.Tipo.FACTURA_PROVEEDOR,
        ),
        (
            TipoFlujoGasto.REINTEGRO,
            "",
            Documento.Tipo.FACTURA_PROVEEDOR,
        ),
    ],
)
def test_personal_con_perfil_solicitante_presenta_gasto_propio_con_respaldo(
    personal_con_solicitante, tipo_flujo, tipo_respaldo, tipo_esperado
):
    personal, _tercero, centro, cliente = personal_con_solicitante
    payload = {
        "tipo_flujo": tipo_flujo,
        "concepto": f"Gasto propio personal {tipo_flujo} {tipo_esperado}",
        "monto_estimado": "12500.00",
        "centro_costo": str(centro.pk),
        "respaldo_archivo": _pdf("respaldo-propio.pdf"),
    }
    if tipo_respaldo:
        payload["tipo_respaldo"] = tipo_respaldo
    if tipo_flujo == TipoFlujoGasto.REINTEGRO:
        payload.update(
            {
                "titular_nombre": "Operario Solicitante Sintético",
                "identificacion": "20-30111222-3",
                "cbu_alias": "operario.reintegro.sintetico",
                "correo_comprobante": "operario.reintegro@example.test",
            }
        )
    respuesta = cliente.post(reverse("gastos:presentar"), payload)
    assert respuesta.status_code == 302
    gasto = SolicitudGasto.objects.get(solicitante=personal)
    doc = Documento.objects.get(solicitud_gasto=gasto)
    assert doc.tipo == tipo_esperado
    assert doc.procedencia == Documento.Procedencia.INTERNO_COOPERADORA


@pytest.mark.django_db
def test_personal_puede_cargar_presupuesto_en_gasto_propio_y_selector_lo_oculta_en_ajeno(
    personal_con_solicitante,
):
    personal, tercero, _centro, cliente = personal_con_solicitante
    propio = crear_gasto_sintetico(
        concepto="Compra propia de Cooperadora",
        monto_estimado="8000.00",
        unidad_requirente="Cooperadora",
        solicitante=personal,
    )
    ajeno = crear_gasto_sintetico(
        concepto="Compra de tercero",
        monto_estimado="8000.00",
        unidad_requirente="Laboratorio",
        solicitante=tercero,
    )

    # En su propio trámite, puede subir PRESUPUESTO_PROFORMA con INTERNO_COOPERADORA.
    resp_propio = cliente.post(
        reverse("gastos:documentos", kwargs={"pk": propio.pk}),
        {
            "archivo": _pdf("presupuesto-propio.pdf"),
            "tipo": Documento.Tipo.PRESUPUESTO_PROFORMA,
            "procedencia": Documento.Procedencia.INTERNO_COOPERADORA,
            "reemplaza_id": "",
        },
    )
    assert resp_propio.status_code == 302
    assert Documento.objects.filter(
        solicitud_gasto=propio,
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
    ).exists()

    # En el detalle de un trámite ajeno, el selector NO ofrece PRESUPUESTO_PROFORMA.
    detalle_ajeno = cliente.get(reverse("gastos:detalle", kwargs={"pk": ajeno.pk}))
    assert detalle_ajeno.status_code == 200
    tipos_ofrecidos = {
        valor
        for valor, _ in detalle_ajeno.context["detalle_aporte_form"].fields["tipo"].choices
    }
    assert Documento.Tipo.PRESUPUESTO_PROFORMA not in tipos_ofrecidos

    # Forzar POST al formulario de documentos de un gasto ajeno con PRESUPUESTO_PROFORMA da 400.
    resp_ajeno_form = cliente.post(
        reverse("gastos:documentos", kwargs={"pk": ajeno.pk}),
        {
            "archivo": _pdf("ajeno-form.pdf"),
            "tipo": Documento.Tipo.PRESUPUESTO_PROFORMA,
            "procedencia": Documento.Procedencia.INTERNO_COOPERADORA,
            "reemplaza_id": "",
        },
    )
    assert resp_ajeno_form.status_code == 400

    # Y declarar procedencia SOLICITANTE sigue prohibido para el personal (HTTP 403).
    resp_prohibida = cliente.post(
        reverse("documentos:tramite", args=["gastos", ajeno.pk]),
        {
            "archivo": _pdf("ajeno.pdf"),
            "tipo": Documento.Tipo.PRESUPUESTO_PROFORMA,
            "procedencia": Documento.Procedencia.SOLICITANTE,
        },
    )
    assert resp_prohibida.status_code == 403

    # Un solicitante común tampoco puede declarar INTERNO_COOPERADORA (HTTP 403).
    tercero.groups.add(Group.objects.get_or_create(name="documentos_aporte")[0])
    cliente_tercero = Client()
    cliente_tercero.force_login(tercero)
    resp_tercero_prohibida = cliente_tercero.post(
        reverse("documentos:tramite", args=["gastos", ajeno.pk]),
        {
            "archivo": _pdf("tercero-interno.pdf"),
            "tipo": Documento.Tipo.PRESUPUESTO_PROFORMA,
            "procedencia": Documento.Procedencia.INTERNO_COOPERADORA,
        },
    )
    assert resp_tercero_prohibida.status_code == 403


@pytest.mark.django_db(transaction=True)
def test_personal_con_solicitante_presenta_facturacion_con_anexo_y_comprobante(
    personal_con_solicitante,
):
    personal, _tercero, _centro, cliente = personal_con_solicitante
    personal.groups.add(Group.objects.get_or_create(name="gestion_configuracion")[0])
    actor_personal = actor_para_usuario(personal)
    assert actor_personal is not None
    revision, _ = configuracion("FACTURACION")
    clave_anexo = guardar_campo(
        actor_personal,
        "FACTURACION",
        None,
        dict(
            etiqueta="Anexo de prueba",
            ayuda="",
            tipo="documento",
            requerido=False,
            activo=True,
            orden=100,
            opciones="",
            revision=revision,
        ),
    )

    resp_get = cliente.get(reverse("facturacion:presentar"))
    assert resp_get.status_code == 200
    token = emitir_token(actor_personal)

    resp_post = cliente.post(
        reverse("facturacion:presentar"),
        {
            "configuracion_revision": revision + 1,
            "token_presentacion": token,
            "nombre_solicitante": "Operario Cooperadora",
            "cuit_receptor": "30712345671",
            "nombre_receptor": "Entidad Ficticia SA",
            "condicion_iva": "IVA_RESPONSABLE_INSCRIPTO",
            "email_envio_factura": "receptor@example.test",
            "detalle_factura": "Servicio institucional de prueba",
            "importe_factura": "15000.00",
            "producto_servicio": "ANALISIS",
            "centro_costo": "GISTAQ",
            "modalidad_cobro": "BNA_COMUN",
            "presento_comprobante_pago": "True",
            "fecha_operacion_declarada": "2026-12-08",
            "numero_operacion_declarado": "OP-9001",
            "importe_operacion_declarado": "15000.00",
            "archivo_comprobante": _pdf("cobro-inicial.pdf"),
            clave_anexo: _pdf("anexo-propio.pdf"),
        },
    )
    assert resp_post.status_code == 302
    solicitud = SolicitudFacturacion.objects.get()
    anexo = Documento.objects.get(
        tramite_base=solicitud.tramite_base, tipo=Documento.Tipo.ANEXO_SOLICITUD
    )
    assert anexo.procedencia == Documento.Procedencia.INTERNO_COOPERADORA
    cobro = Documento.objects.get(
        tramite_base=solicitud.tramite_base, tipo=Documento.Tipo.COMPROBANTE_COBRO
    )
    assert cobro.procedencia == Documento.Procedencia.EXTERNO_BANCO

    # Declarar procedencia SOLICITANTE sigue prohibido para personal (HTTP 403).
    resp_prohibida = cliente.post(
        reverse("documentos:tramite", args=["facturacion", solicitud.pk]),
        {
            "archivo": _pdf("anexo-sol.pdf"),
            "tipo": Documento.Tipo.ANEXO_SOLICITUD,
            "procedencia": Documento.Procedencia.SOLICITANTE,
        },
    )
    assert resp_prohibida.status_code == 403
