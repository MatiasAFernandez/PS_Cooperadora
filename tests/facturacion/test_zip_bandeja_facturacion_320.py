"""Pruebas integrales de Issue #320 (M5 · 7.6): ZIP documental de Facturación desde bandeja."""

import csv
import io
from datetime import datetime
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit
from zipfile import ZipFile

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from documentos.services import almacenamiento, incorporar
from facturacion import zip_bandeja
from facturacion.cobros import rectificar_cobro, registrar_cobro, verificar_cobro
from facturacion.comprobantes import corregir_comprobante
from facturacion.models import (
    CobroExterno,
    EventoPublicoFacturacion,
    SolicitudFacturacion,
)
from facturacion.seguimiento import actualizar_respaldo, diagnostico
from facturacion.services import crear_solicitud_tecnica
from facturacion.views import _sanitizar_bandeja
from facturacion.workflow import (
    corregir_solicitud_facturacion,
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from gestion.models import ConfiguracionFormulario
from tests.facturacion.test_cierre import aceptar, cobro, factura, operador, pdf

pytestmark = pytest.mark.django_db(transaction=True)

SIN_DESBORDE = "document.documentElement.scrollWidth <= document.documentElement.clientWidth"


def _png(nombre="comprobante_sintetico.png"):
    return SimpleUploadedFile(nombre, b"\x89PNG\r\n\x1a\nSINTETICO320", "image/png")


def _presentar(
    escenario,
    datos,
    *,
    actor_key="a",
    fecha_iso="2026-04-15T12:00:00-03:00",
    archivo_comprobante=None,
    **cambios,
):
    actor = escenario.actores[actor_key]
    payload = dict(datos, **cambios)
    with patch(
        "facturacion.workflow.timezone.now",
        return_value=datetime.fromisoformat(fecha_iso),
    ):
        return presentar_solicitud_facturacion(
            actor=actor,
            datos=payload,
            token_presentacion=emitir_token(actor),
            archivo_comprobante=archivo_comprobante,
        )


def _leer_zip(respuesta):
    crudo = b"".join(respuesta.streaming_content) if respuesta.streaming else respuesta.content
    with ZipFile(io.BytesIO(crudo)) as paquete:
        nombres = set(paquete.namelist())
        archivos = {nombre: paquete.read(nombre) for nombre in nombres}
    indice_csv = archivos["indice.csv"].decode("utf-8-sig")
    filas = list(csv.DictReader(io.StringIO(indice_csv), delimiter=";"))
    return nombres, archivos, filas


def _post_zip(cliente, payload, *, csrf=False):
    url = reverse("facturacion:descarga_zip_bandeja")
    datos_post = dict(payload)
    if csrf:
        cliente.get(reverse("facturacion:lista"))
        datos_post["csrfmiddlewaretoken"] = cliente.cookies[settings.CSRF_COOKIE_NAME].value
    return cliente.post(url, datos_post)


# ---------------------------------------------------------------------------
# 1. Filtros 7.6 en /facturacion/ y en ZIP modo="filtradas"
# ---------------------------------------------------------------------------


def test_filtros_76_bandeja_preservacion_y_zip_filtradas(escenario, datos):
    # Opción configurada personalizada en ConfiguracionFormulario para centro_costo
    ConfiguracionFormulario.objects.update_or_create(
        circuito="FACTURACION",
        defaults={
            "revision": 1,
            "campos": [
                {
                    "clave": "centro_costo",
                    "etiqueta": "Centro de costo",
                    "ayuda": "",
                    "tipo": "base",
                    "requerido": True,
                    "activo": True,
                    "orden": 9,
                    "opciones": [
                        ["GISTAQ", "GISTAQ"],
                        ["LAB_FISICA", "Lab Fisica"],
                        ["CC_CUSTOM_320", "Centro Configurado 320"],
                    ],
                }
            ],
        },
    )

    evento = EventoPublicoFacturacion.objects.create(
        nombre="Congreso Sintético 320",
        slug="congreso-sintetico-320",
        estado=EventoPublicoFacturacion.Estado.ACTIVO,
        creado_por=escenario.usuarios["o"],
    )

    s1 = _presentar(
        escenario,
        datos,
        actor_key="a",
        fecha_iso="2026-03-10T11:00:00-03:00",
        nombre_solicitante="Ana Belén Sintética",
        nombre_receptor="Metalúrgica Norte S.A.",
        cuit_receptor="30712345671",
        centro_costo="CC_CUSTOM_320",
        configuracion_revision=1,
    )
    SolicitudFacturacion.objects.filter(pk=s1.pk).update(evento_publico=evento)
    s1.refresh_from_db()

    s2 = _presentar(
        escenario,
        datos,
        actor_key="b",
        fecha_iso="2026-08-20T15:00:00-03:00",
        nombre_solicitante="Carlos Demo",
        nombre_receptor="Editorial Litoral S.R.L.",
        cuit_receptor="20201234566",
        centro_costo="LAB_FISICA",
        configuracion_revision=1,
    )

    f1 = factura(escenario, s1, numero=32001, fecha_emision="2026-03-15")
    f2 = factura(escenario, s2, numero=32002, fecha_emision="2026-08-22")

    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    url_lista = reverse("facturacion:lista")

    # 1) Filtro por centro_costo (opción configurada), solicitante (nombre y correo),
    # receptor (nombre y CUIT con guiones), evento y período (#318)
    casos = [
        {"centro_costo": "CC_CUSTOM_320"},
        {"solicitante": "Ana Belén"},
        {"solicitante": "solicitante.a@example.invalid"},
        {"receptor": "Metalúrgica Norte"},
        {"receptor": "30-71234567-1"},
        {"receptor": "30712345671"},
        {"evento": str(evento.pk)},
        {"periodo": "trimestre", "trimestre": "1", "anio": "2026"},
        {"periodo": "mes", "mes": "3", "anio": "2026", "tipo_fecha": "emision"},
    ]
    for params in casos:
        resp = cliente.get(url_lista, params)
        assert resp.status_code == 200, params
        assert [s.pk for s in resp.context["pagina"]] == [s1.pk], params

    # 2) Filtro por segundo registro (LAB_FISICA / solicitante.b / CUIT con guiones)
    resp_s2 = cliente.get(
        url_lista,
        {
            "centro_costo": "LAB_FISICA",
            "solicitante": "solicitante.b",
            "receptor": "20-20123456-6",
            "periodo": "semestre",
            "semestre": "2",
            "anio": "2026",
        },
    )
    assert resp_s2.status_code == 200
    assert [s.pk for s in resp_s2.context["pagina"]] == [s2.pk]
    assert resp_s2.context["tiene_filtros_activos"] is True
    assert resp_s2.context["filtro_form"].filtros_avanzados_activos == 3

    # 3) Preservación en tabs, paginación (filtros_query), consulta_bandeja y _sanitizar_bandeja
    tab_qs = dict(parse_qsl(urlsplit(resp_s2.context["url_tab_atencion"]).query))
    assert tab_qs["centro_costo"] == "LAB_FISICA"
    assert tab_qs["solicitante"] == "solicitante.b"
    assert tab_qs["receptor"] == "20-20123456-6"
    assert tab_qs["periodo"] == "semestre"
    pag_qs = dict(parse_qsl(resp_s2.context["filtros_query"]))
    assert pag_qs["centro_costo"] == "LAB_FISICA"
    assert pag_qs["solicitante"] == "solicitante.b"
    assert pag_qs["receptor"] == "20-20123456-6"
    bandeja_qs = dict(parse_qsl(resp_s2.context["consulta_bandeja"]))
    assert bandeja_qs["centro_costo"] == "LAB_FISICA"
    assert bandeja_qs["solicitante"] == "solicitante.b"
    assert bandeja_qs["receptor"] == "20-20123456-6"
    assert (
        _sanitizar_bandeja("centro_costo=GISTAQ&solicitante=Ana&receptor=30-71234567-1&bad=1")
        == "centro_costo=GISTAQ&solicitante=Ana&receptor=30-71234567-1"
    )

    # 4) ZIP modo="filtradas" aplica exactamente el mismo pipeline (incluyendo CUIT con guiones)
    resp_zip = _post_zip(
        cliente,
        {
            "modo": "filtradas",
            "categorias": ["facturas", "pdf_resumen"],
            "centro_costo": "CC_CUSTOM_320",
            "solicitante": "Ana Belén",
            "receptor": "30-71234567-1",
            "evento": str(evento.pk),
            "periodo": "trimestre",
            "trimestre": "1",
            "anio": "2026",
        },
    )
    assert resp_zip.status_code == 200
    assert resp_zip["Content-Type"] == "application/zip"
    nombres, archivos, filas = _leer_zip(resp_zip)
    assert nombres == {
        "indice.csv",
        f"solicitud_{s1.pk}/factura_emitida_xubio_{f1.documento_id}_v1.pdf",
        f"solicitud_{s1.pk}/resumen_solicitud_{s1.pk}.pdf",
    }
    assert f"solicitud_{s2.pk}/factura_emitida_xubio_{f2.documento_id}_v1.pdf" not in nombres
    assert {fila["solicitud"] for fila in filas} == {str(s1.pk)}
    assert {fila["evento"] for fila in filas} == {"Congreso Sintético 320"}
    assert {fila["centro_costo"] for fila in filas} == {"CC_CUSTOM_320"}

    # 5) ZIP modo="filtradas" respeta atencion=1
    # Habilitar revisiones para operador y aceptar f1 (s1 queda esperando cobro del titular,
    # sin atención para operador), mientras f2 sigue pendiente de revisión para operador.
    escenario.usuarios["o"].groups.add(Group.objects.get(name="documentos_revision"))
    aceptar(escenario, f1.documento)
    resp_zip_atn = _post_zip(
        cliente,
        {
            "modo": "filtradas",
            "atencion": "1",
            "categorias": ["facturas"],
        },
    )
    assert resp_zip_atn.status_code == 200
    nombres_atn, _, filas_atn = _leer_zip(resp_zip_atn)
    assert nombres_atn == {
        "indice.csv",
        f"solicitud_{s2.pk}/factura_emitida_xubio_{f2.documento_id}_v1.pdf",
    }
    assert {fila["solicitud"] for fila in filas_atn} == {str(s2.pk)}


# ---------------------------------------------------------------------------
# 2. Modo "seleccionadas", 4 categorías, F01, sin duplicados y CSV formula injection
# ---------------------------------------------------------------------------


def test_zip_seleccionadas_categorias_f01_sin_duplicados_y_csv_sanitizado(escenario, datos):
    op = operador(escenario)

    # Solicitud 1: con comprobante inicial declarado (genera cobro auto-creado compartiendo doc)
    # + factura actualizada (v1 -> v2) + nota de crédito + nota de débito + 2° cobro rectificado
    # + nombre con prefijos peligrosos para CSV formula injection.
    s1 = _presentar(
        escenario,
        datos,
        presento_comprobante_pago=True,
        modalidad_cobro="BNA_COMUN",
        fecha_operacion_declarada="2026-04-10",
        numero_operacion_declarado="OP-320-INIT",
        importe_operacion_declarado="50.00",
        archivo_comprobante=_png("inicial_320.png"),
        nombre_solicitante="=CMD|' /C calc'!A0",
        nombre_receptor="+HYPERLINK(\"https://sintetico.invalid\")",
    )
    doc_inicial_compartido = s1.documento_comprobante_inicial
    assert doc_inicial_compartido is not None
    cobro_inicial = CobroExterno.objects.get(solicitud=s1)
    assert cobro_inicial.documento_id == doc_inicial_compartido.pk

    # Factura inicial -> corregida (sustituida) -> respaldo actualizado a v2 (sólo v2 debe salir)
    f_vieja = factura(escenario, s1, numero=32101, importe="100.25")
    f_vigente = corregir_comprobante(
        actor=op,
        numero=s1.pk,
        comprobante_id=f_vieja.pk,
        datos={
            "cuit_emisor": f_vieja.cuit_emisor,
            "letra": f_vieja.letra,
            "punto_venta": str(f_vieja.punto_venta),
            "numero": "32102",
            "fecha_emision": "2026-04-16",
            "importe": "120.00",
            "procedencia": f_vieja.procedencia,
            "origen_aclaracion": "",
            "motivo": "Corrección sintética 320",
            "revision": diagnostico(s1)["revision"],
        },
        archivo_pdf=pdf(),
    )
    act_factura = actualizar_respaldo(
        actor=op,
        numero=s1.pk,
        clase="comprobante",
        objeto_id=f_vigente.pk,
        archivo=pdf(),
        motivo="PDF legible v2",
        revision_esperada=diagnostico(s1)["revision"],
    )
    nc = factura(escenario, s1, tipo="NOTA_CREDITO", numero=32103, importe="10.00")
    nd = factura(escenario, s1, tipo="NOTA_DEBITO", numero=32104, importe="5.00")

    # Segundo cobro confirmado y luego RECTIFICADO (debe excluirse de comprobantes_pago)
    cobro_rect = registrar_cobro(
        actor=op,
        numero=s1.pk,
        archivo=pdf(),
        datos={
            "medio": "NBCH",
            "numero_operacion": "OP-320-RECT",
            "fecha_operacion": "2026-04-17",
            "importe": "20.00",
        },
    )
    aceptar(escenario, cobro_rect.documento)
    verificar_cobro(
        actor=op, numero=s1.pk, cobro_id=cobro_rect.pk, datos={"resultado": "CONFIRMADO"}
    )
    rectificar_cobro(
        actor=op, numero=s1.pk, cobro_id=cobro_rect.pk, motivo="Cobro duplicado sintético"
    )

    # Anexo de solicitud (no corresponde a ninguna de las 4 categorías de #320)
    anexo_s1 = incorporar(
        actor=escenario.actores["a"],
        referencia=f"facturacion:{s1.pk}",
        archivo=pdf(),
        tipo="ANEXO_SOLICITUD",
        procedencia="SOLICITANTE",
    )

    # Solicitud 2: comprobante inicial retirado sin uso (F01) + prefijos -, @, \t, \r
    s2 = _presentar(
        escenario,
        datos,
        presento_comprobante_pago=True,
        modalidad_cobro="BNA_COMUN",
        fecha_operacion_declarada="2026-04-11",
        numero_operacion_declarado="OP-320-F01",
        importe_operacion_declarado="30.00",
        archivo_comprobante=_png("retirado_f01.png"),
        nombre_solicitante="-2+3",
        nombre_receptor="@SUM(1,1)",
    )
    doc_f01 = s2.documento_comprobante_inicial
    s2 = observar_solicitud_facturacion(
        actor=op,
        numero_publico=s2.pk,
        motivo="Retirar respaldo inicial",
        version_esperada=s2.version_concurrencia,
    )
    s2 = corregir_solicitud_facturacion(
        actor=escenario.actores["a"],
        numero_publico=s2.pk,
        datos=dict(
            datos,
            presento_comprobante_pago=False,
            retirar_comprobante=True,
            nombre_solicitante="-2+3",
            nombre_receptor="@SUM(1,1)",
        ),
        version_esperada=s2.version_concurrencia,
    )
    assert s2.documento_comprobante_inicial_id is None

    # Solicitud 3: comprobante inicial vigente SIN cobro (presento_comprobante_pago=False + archivo)
    # y valores con \t y \r directos en BD para probar sanitización de todos los prefijos.
    s3 = _presentar(
        escenario,
        datos,
        presento_comprobante_pago=False,
        archivo_comprobante=_png("solo_inicial_sin_cobro.png"),
    )
    doc_s3_inicial = s3.documento_comprobante_inicial
    SolicitudFacturacion.objects.filter(pk=s3.pk).update(
        nombre_solicitante="\t=1+1",
        nombre_receptor="\r=2+2",
    )

    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])

    # A) Sólo facturas
    r_fac = _post_zip(
        cliente,
        {
            "modo": "seleccionadas",
            "solicitudes": [str(s1.pk), str(s2.pk)],
            "categorias": ["facturas"],
        },
    )
    assert r_fac.status_code == 200
    nombres_fac, archivos_fac, filas_fac = _leer_zip(r_fac)
    doc_fac_v2 = act_factura.nuevo
    ruta_fac = f"solicitud_{s1.pk}/factura_emitida_xubio_{doc_fac_v2.pk}_v{doc_fac_v2.version}.pdf"
    assert nombres_fac == {"indice.csv", ruta_fac}
    assert archivos_fac[ruta_fac].startswith(b"%PDF-")
    assert len(filas_fac) == 1
    assert filas_fac[0]["categoria"] == "facturas"
    assert filas_fac[0]["solicitante"] == "'=CMD|' /C calc'!A0"
    assert filas_fac[0]["receptor"] == "'+HYPERLINK(\"https://sintetico.invalid\")"

    # B) Sólo notas
    r_not = _post_zip(
        cliente,
        {"modo": "seleccionadas", "solicitudes": [str(s1.pk)], "categorias": ["notas"]},
    )
    assert r_not.status_code == 200
    nombres_not, _, filas_not = _leer_zip(r_not)
    assert nombres_not == {
        "indice.csv",
        f"solicitud_{s1.pk}/nota_credito_xubio_{nc.documento_id}_v1.pdf",
        f"solicitud_{s1.pk}/nota_debito_xubio_{nd.documento_id}_v1.pdf",
    }
    assert {f["categoria"] for f in filas_not} == {"notas"}

    # C) Sólo comprobantes_pago (s1 + s2 + s3):
    # - s1: doc_inicial_compartido aparece EXACTAMENTE 1 vez (sin duplicar con cobro auto-creado),
    #   cobro_rect EXCLUIDO.
    # - s2: doc_f01 EXCLUIDO (retirado sin uso F01).
    # - s3: doc_s3_inicial INCLUIDO.
    r_pag = _post_zip(
        cliente,
        {
            "modo": "seleccionadas",
            "solicitudes": [str(s1.pk), str(s2.pk), str(s3.pk)],
            "categorias": ["comprobantes_pago"],
        },
    )
    assert r_pag.status_code == 200
    nombres_pag, archivos_pag, filas_pag = _leer_zip(r_pag)
    ruta_s1_pago = f"solicitud_{s1.pk}/comprobante_cobro_{doc_inicial_compartido.pk}_v1.png"
    ruta_s3_pago = f"solicitud_{s3.pk}/comprobante_cobro_{doc_s3_inicial.pk}_v1.png"
    assert nombres_pag == {"indice.csv", ruta_s1_pago, ruta_s3_pago}
    assert len(filas_pag) == 2
    assert f"comprobante_cobro_{doc_f01.pk}" not in " ".join(nombres_pag)
    assert f"comprobante_cobro_{cobro_rect.documento_id}" not in " ".join(nombres_pag)
    fila_s3 = next(f for f in filas_pag if f["solicitud"] == str(s3.pk))
    assert fila_s3["solicitante"] == "'\t=1+1"
    assert fila_s3["receptor"] == "'\r=2+2"

    # D) Sólo pdf_resumen (incluye s2 aun sin documentos almacenados)
    r_pdf = _post_zip(
        cliente,
        {
            "modo": "seleccionadas",
            "solicitudes": [str(s1.pk), str(s2.pk)],
            "categorias": ["pdf_resumen"],
        },
    )
    assert r_pdf.status_code == 200
    nombres_pdf, archivos_pdf, filas_pdf = _leer_zip(r_pdf)
    ruta_pdf_1 = f"solicitud_{s1.pk}/resumen_solicitud_{s1.pk}.pdf"
    ruta_pdf_2 = f"solicitud_{s2.pk}/resumen_solicitud_{s2.pk}.pdf"
    assert nombres_pdf == {"indice.csv", ruta_pdf_1, ruta_pdf_2}
    assert archivos_pdf[ruta_pdf_1].startswith(b"%PDF-")
    assert archivos_pdf[ruta_pdf_2].startswith(b"%PDF-")
    fila_s2 = next(f for f in filas_pdf if f["solicitud"] == str(s2.pk))
    assert fila_s2["solicitante"] == "'-2+3"
    assert fila_s2["receptor"] == "'@SUM(1,1)"

    # E) Todas las categorías (anexo_s1, f_vieja, f_vigente v1, doc_f01, cobro_rect NO salen)
    r_all = _post_zip(
        cliente,
        {
            "modo": "seleccionadas",
            "solicitudes": [str(s1.pk), str(s2.pk)],
            "categorias": ["facturas", "notas", "comprobantes_pago", "pdf_resumen"],
        },
    )
    assert r_all.status_code == 200
    nombres_all, _, filas_all = _leer_zip(r_all)
    assert nombres_all == {
        "indice.csv",
        ruta_fac,
        f"solicitud_{s1.pk}/nota_credito_xubio_{nc.documento_id}_v1.pdf",
        f"solicitud_{s1.pk}/nota_debito_xubio_{nd.documento_id}_v1.pdf",
        ruta_s1_pago,
        ruta_pdf_1,
        ruta_pdf_2,
    }
    assert f"anexo_solicitud_{anexo_s1.pk}" not in " ".join(nombres_all)
    assert len(filas_all) == 6

    # Verificar también sanitización directa de prefijos con espacio inicial
    assert zip_bandeja.sanitizar_celda_csv("  =SUM(A1:A2)") == "'  =SUM(A1:A2)"


# ---------------------------------------------------------------------------
# 3. Seguridad, permisos, CSRF, documentos_visibles, validaciones y topes defensivos
# ---------------------------------------------------------------------------


def test_seguridad_permisos_csrf_documentos_visibles_y_limites(escenario, datos, monkeypatch):
    s1 = _presentar(escenario, datos)
    f1 = factura(escenario, s1, numero=32201)
    s2 = _presentar(escenario, datos)
    f2 = factura(escenario, s2, numero=32202)
    borrador = crear_solicitud_tecnica(actor=escenario.actores["a"])

    url_zip = reverse("facturacion:descarga_zip_bandeja")
    url_lista = reverse("facturacion:lista")

    # 1) Anónimo -> 302 login
    anon = Client()
    assert anon.post(url_zip, {"modo": "filtradas", "categorias": ["facturas"]}).status_code == 302

    # 2) Solicitante (sin facturacion.consultar_todas) y Lector (sin documentos.recuperar_contenido)
    for perfil in ("a", "l"):
        cli = Client()
        cli.force_login(escenario.usuarios[perfil])
        assert (
            cli.post(url_zip, {"modo": "filtradas", "categorias": ["facturas"]}).status_code == 403
        )
        assert cli.get(url_zip).status_code == 403
        html_lista = cli.get(url_lista).content.decode()
        assert 'id="form-zip-facturacion"' not in html_lista
        assert 'form="form-zip-facturacion"' not in html_lista

    # 3) Operador con CSRF estricto: sin token -> 403; GET -> 405; con token -> 200 + headers
    op_csrf = Client(enforce_csrf_checks=True)
    op_csrf.force_login(escenario.usuarios["o"])
    assert op_csrf.get(url_zip).status_code == 405
    assert (
        op_csrf.post(
            url_zip,
            {
                "modo": "seleccionadas",
                "solicitudes": [str(s1.pk)],
                "categorias": ["facturas"],
            },
        ).status_code
        == 403
    )
    resp_ok = _post_zip(
        op_csrf,
        {"modo": "seleccionadas", "solicitudes": [str(s1.pk)], "categorias": ["facturas"]},
        csrf=True,
    )
    assert resp_ok.status_code == 200
    assert resp_ok["Content-Type"] == "application/zip"
    assert "attachment;" in resp_ok["Content-Disposition"]
    assert "private" in resp_ok["Cache-Control"] and "no-store" in resp_ok["Cache-Control"]
    assert resp_ok["X-Content-Type-Options"] == "nosniff"
    b"".join(resp_ok.streaming_content)

    # 4) Exclusión estricta mediante documentos_visibles(actor)
    op_cli = Client()
    op_cli.force_login(escenario.usuarios["o"])
    original_visibles = zip_bandeja.documentos_visibles
    with monkeypatch.context() as mp:
        mp.setattr(
            zip_bandeja,
            "documentos_visibles",
            lambda actor: original_visibles(actor).exclude(pk=f1.documento_id),
        )
        resp_filtrado = _post_zip(
            op_cli,
            {
                "modo": "seleccionadas",
                "solicitudes": [str(s1.pk), str(s2.pk)],
                "categorias": ["facturas"],
            },
        )
        assert resp_filtrado.status_code == 200
        nombres_vis, _, _ = _leer_zip(resp_filtrado)
        assert nombres_vis == {
            "indice.csv",
            f"solicitud_{s2.pk}/factura_emitida_xubio_{f2.documento_id}_v1.pdf",
        }
        assert f"factura_emitida_xubio_{f1.documento_id}" not in " ".join(nombres_vis)

    # 5) IDs inválidos / borrador técnico / categorías vacías o inválidas / resultado vacío -> 400
    casos_400 = [
        {"modo": "seleccionadas", "solicitudes": [str(s1.pk)], "categorias": []},
        {"modo": "seleccionadas", "solicitudes": [str(s1.pk)], "categorias": ["invalida"]},
        {"modo": "invalido", "solicitudes": [str(s1.pk)], "categorias": ["facturas"]},
        {"modo": "seleccionadas", "solicitudes": [], "categorias": ["facturas"]},
        {
            "modo": "seleccionadas",
            "solicitudes": ["abc", "-5", "99999999999999999999"],
            "categorias": ["facturas"],
        },
        {"modo": "seleccionadas", "solicitudes": [str(borrador.pk)], "categorias": ["pdf_resumen"]},
        {"modo": "seleccionadas", "solicitudes": [str(s1.pk)], "categorias": ["notas"]},
        {
            "modo": "filtradas",
            "categorias": ["facturas"],
            "periodo": "rango",
            "fecha_desde": "2026-06-10",
            "fecha_hasta": "2026-06-01",
        },
    ]
    for payload in casos_400:
        resp = _post_zip(op_cli, payload)
        assert resp.status_code == 400, payload
        assert not resp.streaming
        assert resp["Content-Type"].startswith("text/html")
        assert 'role="alert"' in resp.content.decode()

    # 6) Topes defensivos (MAX_SOLICITUDES, MAX_DOCUMENTOS, MAX_BYTES) y storage corrupto/faltante
    with monkeypatch.context() as mp:
        mp.setattr(zip_bandeja, "MAX_SOLICITUDES", 1)
        resp = _post_zip(
            op_cli,
            {"modo": "filtradas", "categorias": ["facturas"]},
        )
        assert resp.status_code == 400
        assert "máximo" in resp.content.decode().lower()

    with monkeypatch.context() as mp:
        mp.setattr(zip_bandeja, "MAX_DOCUMENTOS", 1)
        resp = _post_zip(
            op_cli,
            {
                "modo": "seleccionadas",
                "solicitudes": [str(s1.pk), str(s2.pk)],
                "categorias": ["facturas"],
            },
        )
        assert resp.status_code == 400
        assert "supera" in resp.content.decode().lower()

    with monkeypatch.context() as mp:
        mp.setattr(zip_bandeja, "MAX_BYTES", 1)
        resp = _post_zip(
            op_cli,
            {"modo": "seleccionadas", "solicitudes": [str(s1.pk)], "categorias": ["facturas"]},
        )
        assert resp.status_code == 400
        assert "100 MiB" in resp.content.decode()
        resp_pdf_lim = _post_zip(
            op_cli,
            {"modo": "seleccionadas", "solicitudes": [str(s1.pk)], "categorias": ["pdf_resumen"]},
        )
        assert resp_pdf_lim.status_code == 400
        assert "100 MiB" in resp_pdf_lim.content.decode()

    # Discrepancia de tamaño real en storage privado vs metadato inmutable en BD
    (escenario.raiz / f2.documento.archivo).write_bytes(b"%PDF-1.7\n")
    resp_tam = _post_zip(
        op_cli,
        {"modo": "seleccionadas", "solicitudes": [str(s2.pk)], "categorias": ["facturas"]},
    )
    assert resp_tam.status_code == 400
    assert "tamaño inesperado" in resp_tam.content.decode()

    # Archivo faltante en storage privado -> 400 sin 500 ni ZIP corrupto
    almacenamiento().delete(f1.documento.archivo)
    resp_io = _post_zip(
        op_cli,
        {"modo": "seleccionadas", "solicitudes": [str(s1.pk)], "categorias": ["facturas"]},
    )
    assert resp_io.status_code == 400
    assert "No se pudo leer toda la documentación" in resp_io.content.decode()


# ---------------------------------------------------------------------------
# 4. Regresión de #241 y botón «Exportar PDF» en detalle
# ---------------------------------------------------------------------------


def test_regresion_241_y_exportar_pdf_en_detalle_intactos(escenario, datos):
    s = _presentar(escenario, datos, fecha_iso="2026-05-10T12:00:00-03:00")
    comp = factura(escenario, s, numero=32301)
    ingreso = cobro(escenario, s, confirmar=False)

    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])

    # 1) Endpoint #241 intacto
    url_241 = reverse("gestion:descarga_documental_facturacion")
    assert cliente.get(url_241).status_code == 200
    resp_241 = cliente.post(url_241, {"desde": "2026-05-01", "hasta": "2026-05-31"})
    assert resp_241.status_code == 200
    assert resp_241["Content-Type"] == "application/zip"
    nombres_241, _, _ = _leer_zip(resp_241)
    assert nombres_241 == {
        "indice.csv",
        f"solicitud_{s.pk}/factura_emitida_xubio_{comp.documento_id}_v1.pdf",
        f"solicitud_{s.pk}/comprobante_cobro_{ingreso.documento_id}_v1.pdf",
    }

    # 2) Detalle conserva botón «Exportar PDF» y descarga PDF válida
    url_det = reverse("facturacion:detalle", args=[s.pk])
    url_pdf = reverse("facturacion:exportar_pdf", args=[s.pk])
    html_det = cliente.get(url_det).content.decode()
    assert "Exportar PDF" in html_det
    assert url_pdf in html_det
    resp_pdf = cliente.get(url_pdf)
    assert resp_pdf.status_code == 200
    assert resp_pdf["Content-Type"] == "application/pdf"
    assert resp_pdf.content.startswith(b"%PDF-")


# ---------------------------------------------------------------------------
# 5. Navegador Playwright Chromium (1280×800, 390×844, teclado y sin JS)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ancho", "alto", "js_enabled"),
    [
        (1280, 800, True),
        (390, 844, True),
        (1280, 800, False),
        (390, 844, False),
    ],
)
def test_navegador_chromium_zip_bandeja_facturacion(
    live_server,
    settings,
    escenario,
    datos,
    ancho,
    alto,
    js_enabled,
):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    s1 = _presentar(
        escenario,
        datos,
        fecha_iso="2026-04-12T11:00:00-03:00",
        nombre_solicitante="Lucía Navegador",
        nombre_receptor="Cooperativa Alfa S.A.",
        cuit_receptor="30712345671",
        centro_costo="GISTAQ",
    )
    s2 = _presentar(
        escenario,
        datos,
        actor_key="b",
        fecha_iso="2026-04-14T11:00:00-03:00",
        nombre_solicitante="Marcos Navegador",
        nombre_receptor="Servicios Beta S.R.L.",
        cuit_receptor="20201234566",
        centro_costo="LAB_FISICA",
    )
    f1 = factura(escenario, s1, numero=32401)
    factura(escenario, s2, numero=32402)

    # Otorgar también facturacion_solicitante al operador para verificar cabecera completa
    # con exactamente 1 .btn-primary («Nueva solicitud») junto al panel ZIP.
    escenario.usuarios["o"].groups.add(Group.objects.get(name="facturacion_solicitante"))

    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    cli_sol = Client()
    cli_sol.force_login(escenario.usuarios["a"])
    sesion = settings.SESSION_COOKIE_NAME
    cookie = {"name": sesion, "value": cliente.cookies[sesion].value, "url": live_server.url}
    cookie_sol = {"name": sesion, "value": cli_sol.cookies[sesion].value, "url": live_server.url}

    def _lanzar_chromium(pw):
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

    with sync_playwright() as playwright:
        navegador = _lanzar_chromium(playwright)
        contexto = navegador.new_context(
            viewport={"width": ancho, "height": alto},
            has_touch=ancho == 390,
            java_script_enabled=js_enabled,
            accept_downloads=True,
        )
        contexto.add_cookies([cookie])
        pagina = contexto.new_page()

        assert pagina.goto(live_server.url + reverse("facturacion:lista")).status == 200
        assert pagina.evaluate(SIN_DESBORDE)

        # Un solo btn-primary en cabecera («Nueva solicitud»)
        assert pagina.locator(".bandeja-header .btn-primary").count() == 1
        assert pagina.locator(".fac-zip-panel .btn-primary").count() == 0

        # Abrir Filtros avanzados por teclado (Enter) y verificar 3 nuevos controles
        summary_av = pagina.locator(".bandeja-avanzados-summary")
        summary_av.focus()
        assert summary_av.evaluate("el => el === document.activeElement")
        pagina.keyboard.press("Enter")
        assert pagina.locator("#id_centro_costo").is_visible()
        assert pagina.locator("#id_solicitante").is_visible()
        assert pagina.locator("#id_receptor").is_visible()
        assert pagina.evaluate(SIN_DESBORDE)

        # Abrir panel ZIP por teclado (Enter) y verificar 4 categorías + alturas ergonómicas
        summary_zip = pagina.locator(".fac-zip-summary")
        summary_zip.focus()
        assert summary_zip.evaluate("el => el === document.activeElement")
        pagina.keyboard.press("Enter")
        assert pagina.locator('input[name="categorias"]').count() == 4
        assert pagina.evaluate(SIN_DESBORDE)

        h_summary = summary_zip.bounding_box()["height"]
        h_opcion = pagina.locator(".fac-zip-opcion").first.bounding_box()["height"]
        btn_sel = pagina.locator('button[name="modo"][value="seleccionadas"]')
        h_btn = btn_sel.bounding_box()["height"]
        h_sel_label = pagina.locator(".fac-sel-col .fac-sel-label").first.bounding_box()["height"]
        if ancho == 390:
            assert h_summary >= 44
            assert h_opcion >= 44
            assert h_btn >= 44
            assert h_sel_label >= 44
        else:
            assert 32 <= h_summary <= 36
            assert 32 <= h_opcion <= 36
            assert 32 <= h_btn <= 36
            assert 32 <= h_sel_label <= 36

        # Marcar fila s1 por teclado / clic (sin abrir el drawer en modo JS)
        check_s1 = pagina.locator(f'input[name="solicitudes"][value="{s1.pk}"]')
        check_s1.focus()
        assert check_s1.evaluate("el => el === document.activeElement")
        pagina.keyboard.press("Space")
        assert check_s1.is_checked()
        if js_enabled:
            assert not pagina.locator("#resumen-facturacion").evaluate("el => el.open")
            assert "1 seleccionada" in pagina.locator("[data-zip-contador]").inner_text()
            if ancho == 1280:
                sel_todos = pagina.locator("[data-zip-sel-todos]")
                assert sel_todos.is_visible()
                sel_todos.check()
                assert "2 seleccionadas" in pagina.locator("[data-zip-contador]").inner_text()
                pagina.locator(f'input[name="solicitudes"][value="{s2.pk}"]').uncheck()
                assert "1 seleccionada" in pagina.locator("[data-zip-contador]").inner_text()

        # Desmarcar 'notas' y descargar ZIP seleccionadas (funciona 100% sin JS también)
        pagina.locator('input[name="categorias"][value="notas"]').uncheck()
        with pagina.expect_download() as descarga_sel_info:
            pagina.locator('button[name="modo"][value="seleccionadas"]').click()
        descarga_sel = descarga_sel_info.value
        assert descarga_sel.suggested_filename.endswith(".zip")
        ruta_sel = descarga_sel.path()
        ruta_f1_esperada = f"solicitud_{s1.pk}/factura_emitida_xubio_{f1.documento_id}_v1.pdf"
        with ZipFile(ruta_sel) as zf:
            nombres_sel = set(zf.namelist())
            assert ruta_f1_esperada in nombres_sel
            assert f"solicitud_{s1.pk}/resumen_solicitud_{s1.pk}.pdf" in nombres_sel
            assert "indice.csv" in nombres_sel
            assert not any(n.startswith(f"solicitud_{s2.pk}/") for n in nombres_sel)

        # Filtrar por centro_costo=GISTAQ + receptor CUIT con guiones y descargar ZIP filtradas
        pagina.locator("#id_centro_costo").select_option("GISTAQ")
        pagina.locator("#id_receptor").fill("30-71234567-1")
        pagina.locator(".bandeja-btn-filtrar").click()
        pagina.wait_for_url("**/*centro_costo=GISTAQ*")
        assert pagina.evaluate(SIN_DESBORDE)

        pagina.locator(".fac-zip-summary").click()
        with pagina.expect_download() as descarga_flt_info:
            pagina.locator('button[name="modo"][value="filtradas"]').click()
        descarga_flt = descarga_flt_info.value
        with ZipFile(descarga_flt.path()) as zf:
            nombres_flt = set(zf.namelist())
            assert ruta_f1_esperada in nombres_flt
            assert not any(n.startswith(f"solicitud_{s2.pk}/") for n in nombres_flt)

        # Verificar que un solicitante sin permiso no ve checkboxes ni panel ZIP
        contexto_sol = navegador.new_context(
            viewport={"width": ancho, "height": alto},
            has_touch=ancho == 390,
            java_script_enabled=js_enabled,
        )
        contexto_sol.add_cookies([cookie_sol])
        pag_sol = contexto_sol.new_page()
        assert pag_sol.goto(live_server.url + reverse("facturacion:lista")).status == 200
        assert pag_sol.locator("#form-zip-facturacion").count() == 0
        assert pag_sol.locator('input[name="solicitudes"]').count() == 0
        assert pag_sol.evaluate(SIN_DESBORDE)

        contexto_sol.close()
        contexto.close()
        navegador.close()
