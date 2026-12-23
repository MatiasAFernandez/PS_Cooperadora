"""Registro externo, identidad global, permisos, rollback y concurrencia reales."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from threading import Barrier

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.urls import reverse

from documentos.models import Documento, RevisionDocumento
from documentos.policy import ArchivoInvalido
from documentos.services import incorporar
from facturacion import comprobantes
from facturacion.comprobantes import registrar_comprobante, resumen_comprobantes
from facturacion.models import ComprobanteExterno, EventoFacturacion
from facturacion.permissions import ObjetoNoVisibleError
from facturacion.seguimiento import diagnostico, respaldo_actual
from facturacion.workflow import (
    ConflictoConcurrenciaError,
    emitir_token,
    presentar_solicitud_facturacion,
)
from tests.facturacion.test_cierre import aceptar, cobro, resolver

pytestmark = pytest.mark.django_db(transaction=True)


def pdf():
    return SimpleUploadedFile("externo.pdf", b"%PDF-1.7\nFicticio\n%%EOF", "application/pdf")


@pytest.fixture
def entrada():
    return dict(
        tipo="FACTURA",
        cuit_emisor="30712345671",
        letra="A",
        punto_venta="1",
        numero="1",
        fecha_emision="2026-10-01",
        importe="100.25",
    )


@pytest.fixture
def solicitud(escenario, datos):
    return presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=datos,
        token_presentacion=emitir_token(escenario.actores["a"]),
    )


def registrar(e, solicitud, entrada, **cambios):
    return registrar_comprobante(
        actor=e.actores["o"],
        numero_publico=solicitud.pk,
        datos=dict(entrada, **cambios),
        archivo_pdf=pdf(),
    )


@pytest.mark.parametrize("tipo", ["FACTURA", "NOTA_CREDITO", "NOTA_DEBITO"])
def test_http_acepta_el_pdf_al_registrar(escenario, solicitud, entrada, tipo):
    if tipo != "FACTURA":
        registrar(escenario, solicitud, entrada)
    operador = escenario.usuarios["o"]
    cliente = Client()
    cliente.force_login(operador)
    url = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])
    datos = dict(entrada, tipo=tipo, importe="75.50", aceptar_respaldo="on")
    form = cliente.get(url).context["form"]
    assert form["importe"].value() == solicitud.importe_factura
    assert "aceptar_respaldo" not in form.fields
    assert cliente.post(url, dict(datos, archivo_pdf=pdf())).status_code == 403
    assert not solicitud.comprobantes.filter(tipo=tipo).exists()
    assert not RevisionDocumento.objects.exists()
    operador.groups.add(Group.objects.get(name="documentos_revision"))
    form_habilitado = cliente.get(url).context["form"]
    assert form_habilitado["aceptar_respaldo"].value() is False
    assert "checked" not in str(form_habilitado["aceptar_respaldo"])
    respuesta = cliente.post(url, dict(datos, archivo_pdf=pdf()), follow=True)
    assert respuesta.redirect_chain == [(reverse("facturacion:detalle", args=[solicitud.pk]), 302)]
    assert "Revisión documental:" in respuesta.content.decode()
    assert "Ver revisión" in respuesta.content.decode()
    assert b">Aceptado<" in respuesta.content
    comprobante = solicitud.comprobantes.get(tipo=tipo)
    assert comprobante.importe == Decimal("75.50")
    revision = comprobante.documento.revisiones.get()
    assert revision.resultado == "ACEPTADO" and revision.actor_id == operador.pk


def test_http_comprobante_sin_conformidad_expresa_deja_pendiente_y_conserva_eleccion_en_error(
    escenario, solicitud, entrada
):
    operador = escenario.usuarios["o"]
    operador.groups.add(Group.objects.get(name="documentos_revision"))
    cliente = Client()
    cliente.force_login(operador)
    url = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])

    # Formulario nuevo aparece desmarcado.
    form_inicial = cliente.get(url).context["form"]
    assert form_inicial["aceptar_respaldo"].value() is False
    assert "checked" not in str(form_inicial["aceptar_respaldo"])

    # Error de validación conserva elección marcada explícitamente.
    resp_marcada = cliente.post(
        url,
        dict(entrada, importe="-1", aceptar_respaldo="on", archivo_pdf=pdf()),
    )
    assert resp_marcada.status_code == 400
    assert resp_marcada.context["form"]["aceptar_respaldo"].value() is True
    assert "checked" in str(resp_marcada.context["form"]["aceptar_respaldo"])

    # Error de validación conserva elección desmarcada.
    resp_desmarcada = cliente.post(
        url,
        dict(entrada, importe="-1", archivo_pdf=pdf()),
    )
    assert resp_desmarcada.status_code == 400
    assert resp_desmarcada.context["form"]["aceptar_respaldo"].value() is False
    assert "checked" not in str(resp_desmarcada.context["form"]["aceptar_respaldo"])
    assert not ComprobanteExterno.objects.exists()
    assert not Documento.objects.exists()
    assert not RevisionDocumento.objects.exists()

    # Alta válida con PDF sin marcar aceptar_respaldo deja el documento pendiente de revisión.
    resp_ok = cliente.post(url, dict(entrada, archivo_pdf=pdf()))
    assert resp_ok.status_code == 302
    comprobante = solicitud.comprobantes.get(tipo="FACTURA")
    assert comprobante.documento is not None
    assert not RevisionDocumento.objects.filter(documento=comprobante.documento).exists()
    detalle = cliente.get(reverse("facturacion:detalle", args=[solicitud.pk]))
    assert comprobante.documento_id in [d.pk for d in detalle.context["pendientes_revision"]]

    # Valores como "0" o texto arbitrario no aceptan el PDF ni quedan marcados tras un error.
    for numero_nota, valor in (("2", "0"), ("3", "basura")):
        datos_nota = dict(
            entrada,
            tipo="NOTA_CREDITO",
            numero=numero_nota,
            importe="10.00",
            aceptar_respaldo=valor,
        )
        resp_err_nota = cliente.post(url, dict(datos_nota, importe="-1", archivo_pdf=pdf()))
        assert resp_err_nota.status_code == 400
        assert resp_err_nota.context["form"]["aceptar_respaldo"].value() is False
        assert "checked" not in str(resp_err_nota.context["form"]["aceptar_respaldo"])

        resp_nota = cliente.post(url, dict(datos_nota, archivo_pdf=pdf()))
        assert resp_nota.status_code == 302
        nota = solicitud.comprobantes.get(tipo="NOTA_CREDITO", numero=int(numero_nota))
        assert not RevisionDocumento.objects.filter(documento=nota.documento).exists()
    assert not RevisionDocumento.objects.exists()


@pytest.mark.parametrize(
    ("nombre", "contenido", "mime"),
    [
        ("comprobante.txt", b"Texto", "text/plain"),
        ("comprobante.png", b"\x89PNG\r\n\x1a\n", "image/png"),
    ],
)
def test_http_tipo_de_comprobante_invalido_se_indica_junto_al_archivo(
    escenario, solicitud, entrada, nombre, contenido, mime
):
    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    url = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])
    archivo = SimpleUploadedFile(nombre, contenido, mime)
    respuesta = cliente.post(url, dict(entrada, archivo_pdf=archivo))
    assert respuesta.status_code == 400
    mensaje = "Tipo de archivo no soportado. Adjuntá un archivo en formato PDF (.pdf)."
    form = respuesta.context["form"]
    assert form["archivo_pdf"].errors == [mensaje]
    assert form["fecha_emision"].value() == entrada["fecha_emision"]
    assert not form.non_field_errors()
    html = respuesta.content.decode()
    assert html.index('id="id_archivo_pdf"') < html.index(mensaje)
    assert not solicitud.comprobantes.exists()


def test_fallo_de_conformidad_revierte_comprobante_y_pdf(
    escenario, solicitud, entrada, monkeypatch
):
    actor = replace(
        escenario.actores["o"],
        capabilities=escenario.actores["o"].capabilities | {"documentos.revisar"},
    )
    revisar = comprobantes.revisar

    def fallar(**kwargs):
        revisar(**kwargs)
        raise ValidationError("Fallo sintético después de revisar")

    monkeypatch.setattr(comprobantes, "revisar", fallar)
    with pytest.raises(ValidationError, match="Fallo sintético"):
        registrar_comprobante(
            actor=actor, numero_publico=solicitud.pk,
            datos=dict(entrada, aceptar_respaldo=True), archivo_pdf=pdf(),
        )
    assert not ComprobanteExterno.objects.exists() and not Documento.objects.exists()
    assert not RevisionDocumento.objects.exists()
    assert not any(p.is_file() for p in escenario.raiz.rglob("*"))


def test_factura_notas_neto_historial_y_estado(escenario, solicitud, entrada):
    factura = registrar(escenario, solicitud, entrada)
    credito = registrar(escenario, solicitud, entrada, tipo="NOTA_CREDITO", importe="10.10")
    debito = registrar(escenario, solicitud, entrada, tipo="NOTA_DEBITO", importe="1.05")
    registrar(escenario, solicitud, entrada, tipo="NOTA_CREDITO", numero="2", importe="1.00")
    assert credito.factura_origen_id == debito.factura_origen_id == factura.pk
    assert resumen_comprobantes(solicitud)[1] == Decimal("90.20")
    assert factura.actor_id == escenario.usuarios["o"].pk
    assert factura.fecha_registro.tzinfo is not None
    assert factura.procedencia == factura.documento.procedencia == "EXTERNO_XUBIO"
    assert factura.documento.tramite_base_id == solicitud.tramite_base_id
    assert not factura.documento.revisiones.exists()
    solicitud.refresh_from_db()
    assert solicitud.estado == "PRESENTADA" and solicitud.version_concurrencia == 1
    assert solicitud.eventos.count() == 1  # Comprobantes son hechos propios, no cobros.
    c = Client()
    c.force_login(escenario.usuarios["a"])
    detalle = c.get(reverse("facturacion:detalle", args=[solicitud.pk]))
    assert len(detalle.context["historial"]) == 5
    assert b"90,20" in detalle.content and b"Nota de" in detalle.content
    assert "Revisar documento" not in detalle.content.decode()
    operador = escenario.usuarios["o"]
    operador.groups.add(Group.objects.get(name="documentos_revision"))
    c.force_login(operador)
    detalle = c.get(reverse("facturacion:detalle", args=[solicitud.pk]))
    assert detalle.content.decode().count("Revisar documento") == 4


def test_http_corrige_factura_y_nota_preservando_historial_y_cobro(
    escenario, solicitud, entrada
):
    factura = registrar(escenario, solicitud, entrada)
    nota = registrar(escenario, solicitud, entrada, tipo="NOTA_CREDITO", importe="10.00")
    aceptar(escenario, factura.documento)
    aceptar(escenario, nota.documento)
    ingreso = cobro(escenario, solicitud)
    cliente = Client()
    url = reverse("facturacion:modificar_comprobante", args=[solicitud.pk, factura.pk])
    cliente.force_login(escenario.usuarios["a"])
    assert cliente.get(url).status_code == 403
    cliente.force_login(escenario.usuarios["o"])
    pagina = cliente.get(url)
    assert pagina.status_code == 200 and "Modificar comprobante externo" in pagina.content.decode()
    datos = dict(entrada, motivo="Importe y número mal transcritos")
    datos["revision"] = pagina.context["form"].initial["revision"]
    assert cliente.post(url, dict(datos, letra="B")).status_code == 400
    with pytest.raises(IntegrityError), transaction.atomic():
        ComprobanteExterno.objects.filter(pk=factura.pk).update(sustituido=True)
    respuesta = cliente.post(url, dict(datos, importe="120.25", numero="9", archivo_pdf=pdf()))
    assert respuesta.status_code == 302
    nueva_factura = solicitud.comprobantes.get(tipo="FACTURA")
    assert nueva_factura.reemplaza_id == factura.pk
    assert ComprobanteExterno.todos.get(pk=factura.pk).importe == Decimal("100.25")
    assert not nueva_factura.documento.revisiones.exists()
    assert cliente.get(url).status_code == 404
    estado = diagnostico(solicitud)
    assert estado["neto"] == Decimal("110.25")
    assert estado["confirmado"] == ingreso.importe
    assert estado["restante"] == Decimal("10.00")
    assert estado["cierre_con_saldo_pendiente"] is True
    assert any("Factura A 00001-00000009" in m for m in estado["faltas_cierre"])
    detalle = cliente.get(reverse("facturacion:detalle", args=[solicitud.pk]))
    assert "Vinculada a Factura A 00001-00000009" in detalle.content.decode()
    assert "Comprobante externo corregido" in detalle.content.decode()
    url_nota = reverse("facturacion:modificar_comprobante", args=[solicitud.pk, nota.pk])
    assert cliente.post(
        url_nota, dict(datos, importe="25.00", revision=estado["revision"])
    ).status_code == 302
    nueva_nota = solicitud.comprobantes.get(tipo="NOTA_CREDITO")
    assert nueva_nota.factura_origen_id == nueva_factura.pk
    assert nueva_nota.reemplaza_id == nota.pk and nueva_nota.tipo == nota.tipo
    aceptar(escenario, nueva_factura.documento)
    aceptar(escenario, nueva_nota.documento)
    assert diagnostico(solicitud)["neto"] == Decimal("95.25")
    assert not diagnostico(solicitud)["faltas_cierre"]
    resolver(escenario, solicitud)


@pytest.mark.parametrize("version_existente", [False, True])
def test_http_modifica_solo_pdf_con_permiso_documental(
    escenario, solicitud, entrada, version_existente
):
    factura = registrar(escenario, solicitud, entrada)
    sucesor = None
    if version_existente:
        sucesor = incorporar(
            actor=escenario.actores["o"],
            referencia=f"facturacion:{solicitud.pk}",
            archivo=pdf(),
            tipo=factura.documento.tipo,
            procedencia=factura.procedencia,
            reemplaza_id=factura.documento_id,
        )
    operador = escenario.usuarios["o"]
    operador.groups.add(
        Group.objects.get(name="facturacion_resolucion"),
        Group.objects.get(name="facturacion_lectura"),
    )
    operador.groups.remove(Group.objects.get(name="facturacion_operacion"))
    cliente = Client()
    cliente.force_login(operador)
    url = reverse("facturacion:modificar_comprobante", args=[solicitud.pk, factura.pk])
    form = cliente.get(url).context["form"]
    assert form.fields["importe"].disabled
    datos = dict(revision=form.initial["revision"], motivo="PDF legible")
    assert cliente.post(url, dict(datos, importe="70.00", archivo_pdf=pdf())).status_code == 403
    if sucesor:
        assert form.fields["nuevo"].queryset.get() == sucesor
        assert cliente.post(url, dict(datos, nuevo=sucesor.pk)).status_code == 302
        assert respaldo_actual(factura) == sucesor
    else:
        assert cliente.post(url, dict(datos, archivo_pdf=pdf())).status_code == 302
    assert ComprobanteExterno.todos.get().pk == factura.pk
    assert respaldo_actual(factura).version == 2
    assert not respaldo_actual(factura).revisiones.exists()
    assert diagnostico(solicitud)["neto"] == factura.importe


@pytest.mark.parametrize(
    "campo,valor",
    [
        ("importe", "0"),
        ("importe", "1.001"),
        ("importe", "NaN"),
        ("importe", 1.5),
        ("importe", True),
        ("importe", "10000000000.00"),
        ("cuit_emisor", "30712345679"),
        ("letra", "a"),
        ("punto_venta", "0"),
        ("numero", "0"),
        ("tipo", "DESCONOCIDO"),
        ("fecha_emision", "inválida"),
    ],
)
def test_datos_invalidos_sin_registro_ni_pdf(escenario, solicitud, entrada, campo, valor):
    with pytest.raises(ValidationError):
        registrar(escenario, solicitud, entrada, **{campo: valor})
    assert not ComprobanteExterno.objects.exists() and not Documento.objects.exists()


def test_otro_origen_pdf_obligatorio_y_solo_pdf(escenario, solicitud, entrada):
    for archivo in (None, SimpleUploadedFile("x.png", b"\x89PNG\r\n\x1a\nX", "image/png")):
        with pytest.raises((ValidationError, ArchivoInvalido)):
            registrar_comprobante(
                actor=escenario.actores["o"],
                numero_publico=solicitud.pk,
                datos=dict(entrada, procedencia="EXTERNO_OTRO", origen_aclaracion="Ficticio"),
                archivo_pdf=archivo,
            )
    assert not Documento.objects.exists() and not ComprobanteExterno.objects.exists()


def test_una_factura_y_nota_solo_con_origen_valido(escenario, solicitud, entrada):
    with pytest.raises(ValidationError):
        registrar(escenario, solicitud, entrada, tipo="NOTA_CREDITO")
    registrar(escenario, solicitud, entrada)
    with pytest.raises(ConflictoConcurrenciaError):
        registrar(escenario, solicitud, entrada, numero="2")
    with pytest.raises(ValidationError):
        registrar(escenario, solicitud, entrada, tipo="NOTA_DEBITO", letra="B")
    assert ComprobanteExterno.objects.count() == Documento.objects.count() == 1


def test_duplicado_global_y_ceros_iniciales(escenario, solicitud, datos, entrada):
    registrar(escenario, solicitud, entrada)
    otra = presentar_solicitud_facturacion(
        actor=escenario.actores["b"],
        datos=datos,
        token_presentacion=emitir_token(escenario.actores["b"]),
    )
    with pytest.raises(ConflictoConcurrenciaError):
        registrar(escenario, otra, entrada, punto_venta="00001", numero="00000001")
    assert ComprobanteExterno.objects.count() == Documento.objects.count() == 1


def test_permisos_independientes_y_objeto(escenario, solicitud, entrada):
    for clave in ("a", "l"):
        with pytest.raises(PermissionDenied):
            registrar_comprobante(
                actor=escenario.actores[clave],
                numero_publico=solicitud.pk,
                datos=entrada,
                archivo_pdf=pdf(),
            )
    with pytest.raises(ObjetoNoVisibleError):
        registrar_comprobante(
            actor=escenario.actores["b"],
            numero_publico=solicitud.pk,
            datos=entrada,
            archivo_pdf=pdf(),
        )
    with pytest.raises(PermissionDenied):
        registrar_comprobante(
            actor=replace(
                escenario.actores["o"], capabilities=frozenset({"facturacion.consultar_todas"})
            ),
            numero_publico=solicitud.pk,
            datos=entrada,
            archivo_pdf=pdf(),
        )
    assert not ComprobanteExterno.objects.exists()


@pytest.mark.parametrize("duplicado_global", [False, True])
def test_http_csrf_detalle_y_descarga_ajena(escenario, solicitud, entrada, datos, duplicado_global):
    url = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])
    c = Client(enforce_csrf_checks=True)
    c.force_login(escenario.usuarios["o"])
    assert c.get(url).status_code == 200
    assert c.post(url, dict(entrada, archivo_pdf=pdf())).status_code == 403
    contenido = dict(entrada, archivo_pdf=pdf(), csrfmiddlewaretoken=c.cookies["csrftoken"].value)
    assert c.post(url, contenido).status_code == 302
    destino = url
    if duplicado_global:
        otra = presentar_solicitud_facturacion(
            actor=escenario.actores["b"],
            datos=datos,
            token_presentacion=emitir_token(escenario.actores["b"]),
        )
        destino = reverse("facturacion:registrar_comprobante", args=[otra.pk])
    respuesta = c.post(destino, dict(contenido, archivo_pdf=pdf()))
    assert respuesta.status_code == 409
    assert respuesta.templates[0].name == "facturacion/comprobante_form.html"
    form = respuesta.context["form"]
    for campo, valor in entrada.items():
        assert form[campo].value() == valor
        assert str(form[campo]) in respuesta.content.decode()
    mensaje = (
        "Ese comprobante externo ya está registrado."
        if duplicado_global
        else "Esta solicitud ya tiene una factura."
    )
    assert mensaje in form.non_field_errors()
    assert mensaje in respuesta.content.decode()
    assert "volvé a seleccionarlo" in respuesta.content.decode()
    assert 'type="file"' in respuesta.content.decode()
    assert ComprobanteExterno.objects.count() == Documento.objects.count() == 1
    registro = ComprobanteExterno.objects.get()
    archivo = reverse("documentos:archivo", args=[registro.documento_id])
    for usuario, estado in (("a", 200), ("b", 404), ("l", 403)):
        otro = Client()
        otro.force_login(escenario.usuarios[usuario])
        respuesta = otro.get(archivo)
        assert respuesta.status_code == estado
        respuesta.close()
    ajeno = Client()
    ajeno.force_login(escenario.usuarios["b"])
    assert ajeno.get(url).status_code == 404
    assert ajeno.get(reverse("facturacion:detalle", args=[solicitud.pk])).status_code == 404


def test_fallo_despues_de_escribir_revierte_registro_y_bytes(
    escenario, solicitud, entrada, monkeypatch
):
    crear = ComprobanteExterno.objects.create

    def falla(**kwargs):
        crear(**kwargs)
        raise RuntimeError("Fallo sintético")

    monkeypatch.setattr(ComprobanteExterno.objects, "create", falla)
    with pytest.raises(RuntimeError):
        registrar(escenario, solicitud, entrada)
    assert not ComprobanteExterno.objects.exists() and not Documento.objects.exists()
    assert not list((escenario.raiz / "documentos").iterdir())
    assert EventoFacturacion.objects.count() == 1


def test_sql_protege_inmutabilidad_e_importe_no_finito(escenario, solicitud, entrada):
    registro = registrar(escenario, solicitud, entrada)
    for sql in (
        "UPDATE facturacion_comprobanteexterno SET numero=2 WHERE id=%s",
        "DELETE FROM facturacion_comprobanteexterno WHERE id=%s",
    ):
        with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, [registro.pk])
    documento = incorporar(
        actor=escenario.actores["o"],
        referencia=f"facturacion:{solicitud.pk}",
        archivo=pdf(),
        tipo="NOTA_DEBITO_XUBIO",
        procedencia="EXTERNO_XUBIO",
    )
    with (
        pytest.raises(IntegrityError) as error,
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "INSERT INTO facturacion_comprobanteexterno "
            "(solicitud_id,tipo,cuit_emisor,letra,punto_venta,numero,fecha_emision,importe,"
            "procedencia,factura_origen_id,documento_id,actor_id,fecha_registro,"
            "sustituido,motivo_correccion) "
            "VALUES (%s,'NOTA_DEBITO',%s,'A',1,2,%s,%s,'EXTERNO_XUBIO',%s,%s,%s,NOW(),false,'')",
            [
                solicitud.pk,
                registro.cuit_emisor,
                registro.fecha_emision,
                Decimal("NaN"),
                registro.pk,
                documento.pk,
                escenario.usuarios["o"].pk,
            ],
        )
    assert error.value.__cause__.diag.constraint_name == "ck_comprobante_importe"
    assert ComprobanteExterno.objects.count() == 1


@pytest.mark.parametrize("cruce", ["documento", "factura_origen"])
def test_sql_rechaza_vinculos_ajenos(escenario, solicitud, datos, entrada, cruce):
    factura = registrar(escenario, solicitud, entrada)
    otra = presentar_solicitud_facturacion(
        actor=escenario.actores["b"],
        datos=datos,
        token_presentacion=emitir_token(escenario.actores["b"]),
    )
    factura_ajena = registrar(escenario, otra, entrada, numero="2")
    documento = incorporar(
        actor=escenario.actores["o"],
        referencia=f"facturacion:{otra.pk if cruce == 'documento' else solicitud.pk}",
        archivo=pdf(),
        tipo="NOTA_CREDITO_XUBIO",
        procedencia="EXTERNO_XUBIO",
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        ComprobanteExterno.objects.create(
            solicitud=solicitud,
            tipo="NOTA_CREDITO",
            cuit_emisor=factura.cuit_emisor,
            letra="A",
            punto_venta=1,
            numero=3,
            fecha_emision=factura.fecha_emision,
            importe="1.00",
            documento=documento,
            actor=escenario.usuarios["o"],
            factura_origen=factura_ajena if cruce == "factura_origen" else factura,
        )
    assert ComprobanteExterno.objects.count() == 2


def test_reversa_con_comprobantes_preserva_historial(escenario, solicitud, entrada):
    registro = registrar(escenario, solicitud, entrada)
    finales = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        with pytest.raises(DatabaseError, match="Hay comprobantes"):
            MigrationExecutor(connection).migrate([("facturacion", "0006_comprobantes_externos")])
    finally:
        # Una reversa multipaso puede haber deshecho migraciones posteriores antes del rechazo.
        MigrationExecutor(connection).migrate(finales)
    assert ComprobanteExterno.objects.get().pk == registro.pk
    with pytest.raises(IntegrityError), transaction.atomic():
        ComprobanteExterno.objects.filter(pk=registro.pk).update(numero=2)


def test_upgrade_y_reversa_vacia_preservan_solicitud_y_pdf(escenario, solicitud):
    documento = incorporar(
        actor=escenario.actores["o"],
        referencia=f"facturacion:{solicitud.pk}",
        archivo=pdf(),
        tipo="FACTURA_EMITIDA_XUBIO",
        procedencia="EXTERNO_XUBIO",
    )
    contenido = (escenario.raiz / documento.archivo).read_bytes()
    executor = MigrationExecutor(connection)
    finales = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([("facturacion", "0005_integridad_respaldo")])
        assert "facturacion_comprobanteexterno" not in connection.introspection.table_names()
        MigrationExecutor(connection).migrate(finales)
        solicitud.refresh_from_db()
        documento.refresh_from_db()
        assert solicitud.estado == "PRESENTADA" and solicitud.eventos.count() == 1
        assert (escenario.raiz / documento.archivo).read_bytes() == contenido
        assert not ComprobanteExterno.objects.exists()
    finally:
        MigrationExecutor(connection).migrate(finales)


def test_carrera_identidad_global_compensa_archivo_perdedor(
    escenario, solicitud, datos, entrada, monkeypatch
):
    otra = presentar_solicitud_facturacion(
        actor=escenario.actores["b"],
        datos=datos,
        token_presentacion=emitir_token(escenario.actores["b"]),
    )
    barrera = Barrier(2)
    original = comprobantes.incorporar

    def sincronizar(**kwargs):
        barrera.wait(timeout=10)
        return original(**kwargs)

    monkeypatch.setattr(comprobantes, "incorporar", sincronizar)

    def worker(solicitud_actual):
        try:
            registrar(escenario, solicitud_actual, entrada)
            return "ok"
        except ConflictoConcurrenciaError:
            return "conflicto"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(worker, [solicitud, otra])) == ["conflicto", "ok"]
    assert ComprobanteExterno.objects.count() == Documento.objects.count() == 1
    assert len(list((escenario.raiz / "documentos").iterdir())) == 1
