"""Carga y reemplazo de respaldo desde la interfaz de gastos."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from pytest_django.asserts import assertContains, assertNotContains

from documentos.models import Documento, RevisionDocumento
from documentos.revision import revisar
from documentos.services import incorporar
from gastos.models import CentroCosto, EstadoSolicitud, EventoPagoExterno, PagoExterno
from gastos.services import decide_expense
from tests.soporte_gastos import crear_gasto_sintetico


def _pdf(nombre: str = "respaldo.pdf") -> SimpleUploadedFile:
    return SimpleUploadedFile(
        nombre,
        b"%PDF-1.7\nContenido de prueba ficticio\n%%EOF",
        "application/pdf",
    )


def _cliente(usuario) -> Client:
    cliente = Client()
    cliente.force_login(usuario)
    return cliente


def _subir(cliente, gasto_id: int, *, nombre: str = "respaldo.pdf", **campos):
    return cliente.post(
        reverse("gastos:documentos", kwargs={"pk": gasto_id}),
        {
            "archivo": _pdf(nombre),
            "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
            "procedencia": Documento.Procedencia.SOLICITANTE,
            "reemplaza_id": "",
            **campos,
        },
    )


def _observar(actor, gasto):
    decide_expense(
        actor=actor,
        solicitud_id=gasto.pk,
        action="observar",
        expected_version=gasto.version,
        motivo="Aportá un respaldo legible.",
    )
    gasto.refresh_from_db()
    return gasto.decisiones.get()


@pytest.mark.django_db
@pytest.mark.parametrize("reemplazar", [False, True], ids=["aporte", "reemplazo"])
def test_respaldo_y_reenvio_explicito_de_una_observada(escenario_comun, reemplazar):
    e = escenario_comun
    centro = CentroCosto.objects.create(codigo="laboratorio-demo", nombre="Laboratorio demo")
    gasto = crear_gasto_sintetico(
        solicitante=e.a, centro_costo=centro, monto_estimado=Decimal("1234.56")
    )
    cliente = _cliente(e.a)
    url_detalle = reverse("gastos:detalle", args=[gasto.pk])
    url_corregir = reverse("gastos:corregir", args=[gasto.pk])
    reemplaza_id = None
    if reemplazar:
        assert _subir(cliente, gasto.pk, nombre="original.pdf").status_code == 302
        anterior = gasto.documentos.get()
        reemplaza_id = anterior.pk
        revisar(
            actor=replace(
                e.actor_staff,
                capabilities=e.actor_staff.capabilities | {"documentos.revisar"},
            ),
            documento_id=anterior.pk,
            resultado=RevisionDocumento.Resultado.OBSERVADO,
            motivo="Imagen incompleta.",
            revision_esperada=0,
        )

    observacion = _observar(e.actor_staff, gasto)
    version_observada = gasto.version
    datos_originales = (gasto.concepto, gasto.monto_estimado, gasto.centro_costo_id)
    assertNotContains(cliente.get(url_detalle), "Reenviar a revisión")

    aporte = _subir(
        cliente,
        gasto.pk,
        nombre="respaldo-corregido.pdf",
        reemplaza_id=str(reemplaza_id) if reemplaza_id else "",
        origen_aporte="detalle",
        bandeja="atencion=1",
    )
    assert aporte.status_code == 302
    assert aporte.url == f"{url_detalle}?bandeja=atencion%3D1#respaldo-documental"
    respaldo = gasto.documentos.get(sucesor__isnull=True)
    assert respaldo.reemplaza_id == reemplaza_id
    assert respaldo.fecha_incorporacion > observacion.fecha
    assert not respaldo.revisiones.exists()
    gasto.refresh_from_db()
    assert (gasto.estado, gasto.version) == (EstadoSolicitud.OBSERVADA, version_observada)
    assert not gasto.subsanaciones.exists()

    cliente_csrf = Client(enforce_csrf_checks=True)
    cliente_csrf.force_login(e.a)
    detalle = cliente_csrf.get(aporte.url)
    assertContains(detalle, "Reenviar a revisión", count=1)
    assertContains(detalle, "Corregir solicitud")
    assertContains(detalle, "Cambios registrados tras la observación")
    assertContains(
        detalle,
        "Respaldo comercial reemplazado" if reemplazar else "Respaldo comercial incorporado",
    )
    assertContains(detalle, f'action="{url_corregir}#observacion-solicitud"')
    datos_post = {
        "accion": "reenviar_desde_detalle",
        "version": str(version_observada),
        "bandeja": "atencion=1",
        "concepto": "Otro concepto sintético",
        "monto_estimado": "1,00",
        "centro_costo": "",
    }
    assert cliente_csrf.post(url_corregir, datos_post).status_code == 403
    datos_post["csrfmiddlewaretoken"] = cliente_csrf.cookies["csrftoken"].value
    obsoleto = cliente_csrf.post(
        url_corregir, {**datos_post, "version": str(version_observada - 1)}
    )
    assertContains(obsoleto, "La solicitud cambió", status_code=409)
    assert cliente_csrf.post(url_corregir, {**datos_post, "version": "inválida"}).status_code == 400
    assert not gasto.subsanaciones.exists()

    reenvio = cliente_csrf.post(url_corregir, datos_post)
    assert reenvio.status_code == 302
    assert reenvio.url == f"{url_detalle}?bandeja=atencion%3D1#top"
    duplicado = cliente_csrf.post(url_corregir, datos_post)
    assertContains(duplicado, "ya no admite subsanación", status_code=409)
    assertContains(duplicado, 'id="observacion-solicitud"', status_code=409)
    gasto.refresh_from_db()
    assert (gasto.estado, gasto.version) == (EstadoSolicitud.PRESENTADA, version_observada + 1)
    assert (gasto.concepto, gasto.monto_estimado, gasto.centro_costo_id) == datos_originales
    assert gasto.tramite_base.centro_costo_codigo == centro.codigo
    evento = gasto.subsanaciones.get()
    assert evento.decision_observacion_id == observacion.pk
    assert evento.autor_id == e.a.pk
    assert (evento.concepto_anterior, evento.monto_anterior, evento.centro_costo_anterior_id) == (
        datos_originales
    )
    assert (evento.concepto_nuevo, evento.monto_nuevo, evento.centro_costo_nuevo_id) == (
        datos_originales
    )
    final = cliente_csrf.get(reenvio.url)
    assertContains(final, "Subsanación de solicitud", count=1)
    assertNotContains(final, "Reenviar a revisión")
    assertContains(final, f'href="{reverse("gastos:lista")}?atencion=1"')


@pytest.mark.django_db
def test_reenvio_por_respaldo_exige_evidencia_del_tramite_y_permiso(escenario_comun):
    e = escenario_comun
    gasto = crear_gasto_sintetico(solicitante=e.a)
    titular = _cliente(e.a)
    url_corregir = reverse("gastos:corregir", args=[gasto.pk])
    url_detalle = reverse("gastos:detalle", args=[gasto.pk])
    assert _subir(titular, gasto.pk, nombre="anterior.pdf").status_code == 302
    _observar(e.actor_staff, gasto)
    version_observada = gasto.version

    otro_gasto = crear_gasto_sintetico(solicitante=e.a)
    assert _subir(titular, otro_gasto.pk, nombre="otro-tramite.pdf").status_code == 302
    datos_post = {"accion": "reenviar_por_respaldo", "version": str(version_observada)}
    assertNotContains(titular.get(url_detalle), "Reenviar a revisión")
    sin_evidencia = titular.post(url_corregir, datos_post)
    assertContains(
        sin_evidencia,
        "Actualizá los datos de transferencia o cargá o reemplazá un respaldo comercial",
        status_code=409,
    )
    assert _cliente(e.b).post(url_corregir, datos_post).status_code == 404
    assert _cliente(e.staff).post(url_corregir, datos_post).status_code == 403

    assert _subir(titular, gasto.pk, nombre="posterior.pdf").status_code == 302
    e.a.groups.remove(Group.objects.get(name="gastos_solicitante"))
    e.a.groups.add(Group.objects.get_or_create(name="gastos_lectura")[0])
    assertNotContains(titular.get(url_detalle), "Reenviar a revisión")
    assert titular.post(url_corregir, datos_post).status_code == 403
    gasto.refresh_from_db()
    assert (gasto.estado, gasto.version) == (EstadoSolicitud.OBSERVADA, version_observada)
    assert not gasto.subsanaciones.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "estado",
    [
        EstadoSolicitud.PRESENTADA,
        EstadoSolicitud.POSTERGADA,
        EstadoSolicitud.RECHAZADA,
        EstadoSolicitud.ACEPTADA,
    ],
)
def test_aporte_respeta_el_cierre_de_solicitudes_rechazadas(
    escenario_comun, estado
):
    e = escenario_comun
    gasto = crear_gasto_sintetico(
        concepto="Gasto sintético visible",
        monto_estimado="400.00",
        unidad_requirente="Unidad ficticia",
        solicitante=e.a,
        estado=estado,
    )

    respuesta = _subir(_cliente(e.a), gasto.pk, nombre=f"respaldo-{estado}.pdf")

    assert respuesta.status_code == 302
    documentos = Documento.objects.filter(solicitud_gasto=gasto)
    if estado == EstadoSolicitud.RECHAZADA:
        assert respuesta.url == reverse("gastos:detalle", args=[gasto.pk]) + "#respaldo-documental"
        assert not documentos.exists()
    else:
        assert documentos.count() == 1


@pytest.mark.django_db(transaction=True)
def test_carga_revision_pago_y_reemplazo_preservan_hechos(
    escenario_comun, transactional_db, settings
):
    e = escenario_comun
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = "documentos.c01.ProveedorDocumentalGastos"
    gasto_id = e.gasto.pk
    url_detalle = reverse("gastos:detalle", kwargs={"pk": gasto_id})

    cliente_solicitante = _cliente(e.a)
    respuesta_carga = _subir(cliente_solicitante, gasto_id, nombre="respaldo-v1.pdf")
    assert respuesta_carga.status_code == 302
    assert respuesta_carga.url == url_detalle
    anterior = Documento.objects.get(solicitud_gasto=e.gasto)
    assert anterior.version == 1
    assert anterior.tipo == Documento.Tipo.FACTURA_PROVEEDOR
    assert RevisionDocumento.objects.filter(documento=anterior).count() == 0
    assert (e.raiz / anterior.archivo).is_file()

    revisor = replace(
        e.actor_staff,
        capabilities=e.actor_staff.capabilities | {"documentos.revisar"},
    )
    revisar(
        actor=revisor,
        documento_id=anterior.pk,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
        revision_esperada=0,
    )

    cliente_staff = _cliente(e.staff)
    referencia_pago = str(anterior.referencia_version)
    respuesta_pago = cliente_staff.post(
        reverse("gastos:pagar", kwargs={"pk": gasto_id}),
        {
            "monto_bruto": "1200.00",
            "monto_retencion_atp": "0.00",
            "fecha_pago": "2026-10-21",
            "referencia_externa": "SINTETICA-ISSUE50-001",
            "referencia_documental": referencia_pago,
            "comprobante_bancario": _pdf("comprobante-pago.pdf"),
        },
    )
    assert respuesta_pago.status_code == 302
    pago = PagoExterno.objects.get(solicitud=e.gasto)
    assert pago.fecha_pago == date(2026, 10, 21)
    assert pago.referencia_documental == referencia_pago
    assert EventoPagoExterno.objects.filter(pago=pago).count() == 1

    respuesta_reemplazo = _subir(
        cliente_staff,
        gasto_id,
        nombre="respaldo-v2.pdf",
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
        reemplaza_id=str(anterior.pk),
    )
    assert respuesta_reemplazo.status_code == 302
    anterior.refresh_from_db()
    nueva = Documento.objects.get(reemplaza=anterior)
    assert nueva.version == 2
    assert nueva.tipo == anterior.tipo
    assert RevisionDocumento.objects.filter(documento=anterior).count() == 1
    assert RevisionDocumento.objects.filter(documento=nueva).count() == 0
    pago.refresh_from_db()
    assert pago.referencia_documental == referencia_pago
    assert EventoPagoExterno.objects.filter(pago=pago).count() == 1

    detalle = cliente_staff.get(url_detalle)
    assert detalle.status_code == 200
    assert detalle.context["respaldo_categoria"] is None
    assert [v.documento_id for v in detalle.context["versiones_documentales"]] == [
        anterior.pk,
        nueva.pk,
    ]
    contenido = detalle.content.decode()
    assert "respaldo-v1.pdf" in contenido and "Reemplazada" in contenido
    assert "respaldo-v2.pdf" in contenido and detalle.context["versiones_documentales"][-1].vigente
    assert "Pendiente de revisión" in contenido
    assert detalle.context["versiones_documentales"][0].revision_actual.resultado == "ACEPTADO"
    assert referencia_pago not in contenido
    assert str(nueva.referencia_version) not in contenido
    assert nueva.sha256 not in contenido and nueva.archivo not in contenido


@pytest.mark.django_db
def test_sin_metadatos_puede_aportar_pero_no_reemplazar_por_id(
    escenario_comun,
):
    e = escenario_comun
    e.a.groups.remove(Group.objects.get(name="documentos_metadatos"))
    cliente = _cliente(e.a)
    url = reverse("gastos:documentos", kwargs={"pk": e.gasto.pk})

    redir = cliente.get(url)
    assert redir.status_code == 302
    assert redir.url == (
        f"{reverse('gastos:detalle', kwargs={'pk': e.gasto.pk})}?abrir=respaldo#cargar-respaldo"
    )
    formulario = cliente.get(url, follow=True)
    assert formulario.status_code == 200
    assert 'type="file"' in formulario.content.decode()
    assert not formulario.context["detalle_aporte_versiones"]
    assert "respaldo-viejo.pdf" not in formulario.content.decode()

    incorporado = _subir(cliente, e.gasto.pk, nombre="respaldo-viejo.pdf")
    assert incorporado.status_code == 302
    documento = Documento.objects.get(solicitud_gasto=e.gasto)

    intento = _subir(
        cliente,
        e.gasto.pk,
        nombre="respaldo-2.pdf",
        reemplaza_id=str(documento.pk),
    )
    assert intento.status_code == 400
    assert "Seleccioná una versión vigente" in intento.content.decode()
    assert Documento.objects.filter(solicitud_gasto=e.gasto).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("actor_subida", "usuario_consulta", "tipo", "procedencia", "nombre"),
    [
        (
            "actor_a",
            "staff",
            Documento.Tipo.PRESUPUESTO_PROFORMA,
            Documento.Procedencia.SOLICITANTE,
            "presupuesto-sintetico.pdf",
        ),
        (
            "actor_staff",
            "a",
            Documento.Tipo.COMPROBANTE_PAGO,
            Documento.Procedencia.EXTERNO_BANCO,
            "comprobante-sintetico.pdf",
        ),
    ],
)
def test_selector_no_ofrece_tipos_que_el_actor_no_puede_incorporar(
    escenario_comun, actor_subida, usuario_consulta, tipo, procedencia, nombre
):
    e = escenario_comun
    documento = incorporar(
        actor=getattr(e, actor_subida),
        referencia=f"gastos:{e.gasto.pk}",
        archivo=_pdf(nombre),
        tipo=tipo,
        procedencia=procedencia,
    )
    usuario = getattr(e, usuario_consulta)
    cliente = _cliente(usuario)

    detalle = cliente.get(reverse("gastos:detalle", kwargs={"pk": e.gasto.pk}))
    url_documentos = reverse("gastos:documentos", kwargs={"pk": e.gasto.pk})
    redir_doc = cliente.get(url_documentos)
    formulario = cliente.get(url_documentos, follow=True)

    assert detalle.status_code == 200
    assert nombre in detalle.content.decode()
    assert redir_doc.status_code == 302
    assert redir_doc.url == (
        f"{reverse('gastos:detalle', kwargs={'pk': e.gasto.pk})}?abrir=respaldo#cargar-respaldo"
    )
    assert formulario.status_code == 200
    valores_reemplazables = {
        valor
        for valor, _etiqueta in formulario.context["detalle_aporte_form"]
        .fields["reemplaza_id"]
        .choices
    }
    assert str(documento.pk) not in valores_reemplazables
    assert not any(
        nombre in etiqueta
        for _valor, etiqueta in formulario.context["detalle_aporte_form"]
        .fields["reemplaza_id"]
        .choices
    )


@pytest.mark.django_db
@pytest.mark.parametrize("vista", ["gastos:detalle", "gastos:documentos"])
def test_selector_marca_tipo_y_conserva_reemplazo_preseleccionado(escenario_comun, vista):
    e = escenario_comun
    factura = incorporar(
        actor=e.actor_a,
        referencia=f"gastos:{e.gasto.pk}",
        archivo=_pdf("factura-sintetica.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    revisor = replace(
        e.actor_staff,
        capabilities=e.actor_staff.capabilities | {"documentos.revisar"},
    )
    revisar(
        actor=revisor,
        documento_id=factura.pk,
        resultado=RevisionDocumento.Resultado.OBSERVADO,
        motivo="Imagen incompleta",
        revision_esperada=0,
    )
    if vista == "gastos:documentos":
        redir = _cliente(e.a).get(
            reverse(vista, args=[e.gasto.pk]), {"reemplaza": str(factura.pk)}
        )
        assert redir.status_code == 302
        assert redir.url == (
            f"{reverse('gastos:detalle', args=[e.gasto.pk])}"
            f"?abrir=respaldo&reemplaza={factura.pk}#cargar-respaldo"
        )
        respuesta = _cliente(e.a).get(
            reverse(vista, args=[e.gasto.pk]), {"reemplaza": str(factura.pk)}, follow=True
        )
    else:
        respuesta = _cliente(e.a).get(
            reverse(vista, args=[e.gasto.pk]), {"reemplaza": str(factura.pk)}
        )

    assertContains(
        respuesta,
        f'<option value="{factura.pk}" data-tipo-documento="{factura.tipo}" selected>'
        "factura-sintetica.pdf · v1 · Factura de proveedor</option>",
        html=True,
    )
    assertContains(
        respuesta,
        f'<option value="{factura.tipo}" selected>Factura de proveedor</option>',
        html=True,
    )


@pytest.mark.django_db
def test_rechaza_id_invalido_ajeno_y_tipo_distinto_sin_escrituras(escenario_comun):
    e = escenario_comun
    cliente = _cliente(e.a)
    gasto_objetivo = e.gasto
    anterior = incorporar(
        actor=e.actor_a,
        referencia=f"gastos:{gasto_objetivo.pk}",
        archivo=_pdf("objetivo.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    gasto_ajeno = crear_gasto_sintetico(
        concepto="Gasto sintético ajeno",
        monto_estimado="500.00",
        unidad_requirente="Unidad ficticia",
        solicitante=e.b,
        estado="aceptada",
    )
    ajeno = incorporar(
        actor=e.actor_b,
        referencia=f"gastos:{gasto_ajeno.pk}",
        archivo=_pdf("ajeno.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    cantidad_inicial = Documento.objects.count()

    for reemplaza_id, tipo in (
        ("id-invalido", Documento.Tipo.FACTURA_PROVEEDOR),
        (str(ajeno.pk), Documento.Tipo.FACTURA_PROVEEDOR),
        (str(anterior.pk), Documento.Tipo.TICKET_NO_FISCAL),
    ):
        respuesta = cliente.post(
            reverse("gastos:documentos", kwargs={"pk": gasto_objetivo.pk}),
            {
                "archivo": _pdf("intento.pdf"),
                "tipo": tipo,
                "procedencia": Documento.Procedencia.SOLICITANTE,
                "reemplaza_id": reemplaza_id,
            },
        )
        assert respuesta.status_code == 400
        assert Documento.objects.count() == cantidad_inicial


@pytest.mark.django_db
def test_archivo_ausente_o_invalido_no_crea_documento(escenario_comun):
    e = escenario_comun
    cliente = _cliente(e.a)
    url = reverse("gastos:documentos", kwargs={"pk": e.gasto.pk})
    campos = {
        "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
        "procedencia": Documento.Procedencia.SOLICITANTE,
        "reemplaza_id": "",
    }

    ausente = cliente.post(url, campos)
    assert ausente.status_code == 400
    invalido = cliente.post(
        url,
        {
            **campos,
            "archivo": SimpleUploadedFile("invalido.pdf", b"no es un PDF", "application/pdf"),
        },
    )
    assert invalido.status_code == 400
    assert Documento.objects.filter(solicitud_gasto=e.gasto).count() == 0
    assert not e.raiz.exists() or not any(e.raiz.rglob("*"))


@pytest.mark.django_db
def test_fallo_de_storage_devuelve_503_y_no_crea_documento(
    escenario_comun, monkeypatch
):
    e = escenario_comun

    def fallo_storage(self, nombre, contenido):
        raise OSError("fallo sintético de almacenamiento")

    monkeypatch.setattr(FileSystemStorage, "save", fallo_storage)
    respuesta = _subir(_cliente(e.a), e.gasto.pk)

    assert respuesta.status_code == 503
    assert "el documento no quedó incorporado" in respuesta.content.decode()
    assert Documento.objects.filter(solicitud_gasto=e.gasto).count() == 0
    assert not e.raiz.exists() or not any(e.raiz.rglob("*"))


@pytest.mark.django_db
def test_post_de_carga_exige_csrf(escenario_comun):
    e = escenario_comun
    cliente = Client(enforce_csrf_checks=True)
    cliente.force_login(e.a)
    respuesta = cliente.post(
        reverse("gastos:documentos", kwargs={"pk": e.gasto.pk}),
        {
            "archivo": _pdf(),
            "tipo": Documento.Tipo.FACTURA_PROVEEDOR,
            "procedencia": Documento.Procedencia.SOLICITANTE,
        },
    )

    assert respuesta.status_code == 403
    assert Documento.objects.filter(solicitud_gasto=e.gasto).count() == 0
