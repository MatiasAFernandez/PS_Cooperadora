"""Pruebas UX/UI de Incremento 3 / Issue #162 en Facturación."""

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from facturacion.models import SolicitudFacturacion
from facturacion.workflow import (
    corregir_solicitud_facturacion,
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from gestion.formularios import esquema_editor
from gestion.models import ConfiguracionFormulario
from tests.facturacion.test_cierre import aceptar, cobro, factura, pdf

pytestmark = pytest.mark.django_db(transaction=True)


def _presentar(escenario, datos, actor="a", **kwargs):
    return presentar_solicitud_facturacion(
        actor=escenario.actores[actor],
        datos=datos,
        token_presentacion=emitir_token(escenario.actores[actor]),
        **kwargs,
    )


def _assert_selector_assets(html):
    assert "css/visor_documentos.css" in html
    assert "css/selector_comprobante.css" in html
    assert "js/visor_documentos.js" in html
    assert "js/selector_comprobante.js" in html
    assert 'id="visor-documento-dialogo"' in html
    assert "data-selector-comprobante" in html
    assert "data-file-drop-custom" in html


def test_formulario_alta_y_correccion_migran_selector_y_conservan_respaldo_sin_js(escenario, datos):
    cliente = Client()
    cliente.force_login(escenario.usuarios["a"])

    resp_alta = cliente.get(reverse("facturacion:presentar"))
    assert resp_alta.status_code == 200
    html_alta = resp_alta.content.decode()
    _assert_selector_assets(html_alta)
    assert 'aria-describedby="id_presento_comprobante_pago_helptext"' in html_alta
    assert 'id="id_presento_comprobante_pago_helptext"' in html_alta
    assert (
        "Si elegís Sí, completá la fecha, el número de operación y el importe abonado" in html_alta
    )
    assert "Cooperadora verificará el pago declarado." in html_alta
    assert "El archivo anterior queda en el historial." not in html_alta
    assert 'id="fac-pago-declarado-archivo-selector"' in html_alta
    assert 'data-formatos="pdf-imagen"' in html_alta
    assert 'id="id_archivo_comprobante"' in html_alta
    assert "data-pago-declarado" in html_alta
    assert "selector-comprobante:change" in html_alta

    # Flujo sin JS: alta con comprobante inicial declarado
    datos_con_pago = {
        **datos,
        "token_presentacion": resp_alta.context["token"],
        "presento_comprobante_pago": "True",
        "modalidad_cobro": "BNA_COMUN",
        "fecha_operacion_declarada": "2026-11-15",
        "numero_operacion_declarado": "OP-162-INIT",
        "importe_operacion_declarado": "100,25",
        "archivo_comprobante": pdf(),
    }
    post_alta = cliente.post(reverse("facturacion:presentar"), datos_con_pago)
    assert post_alta.status_code == 302
    solicitud = SolicitudFacturacion.objects.latest("pk")
    assert solicitud.documento_comprobante_inicial_id is not None

    observar_solicitud_facturacion(
        actor=escenario.actores["o"],
        numero_publico=solicitud.pk,
        motivo="Revisar respaldo inicial",
        version_esperada=solicitud.version_concurrencia,
    )
    solicitud.refresh_from_db()

    url_corregir = reverse("facturacion:corregir", args=[solicitud.pk])
    resp_corregir = cliente.get(url_corregir)
    assert resp_corregir.status_code == 200
    html_corregir = resp_corregir.content.decode()
    _assert_selector_assets(html_corregir)
    for respuesta in (resp_alta, resp_corregir):
        html = respuesta.content.decode()
        assert "gastos/css/combobox_buscable.css" in html
        assert "gastos/js/combobox_buscable.js" in html
        assert html.count('data-combobox="true"') == 4
        for nombre in ("condicion_iva", "producto_servicio", "centro_costo", "modalidad_cobro"):
            campo = respuesta.context["form"][nombre]
            assert str(campo).startswith(f'<select name="{nombre}"')
            assert campo.field.widget.attrs["data-combobox"] == "true"
        assert "data-combobox" not in str(respuesta.context["form"]["presento_comprobante_pago"])
        assert (
            '<label for="id_fecha_operacion_declarada">Fecha de operación declarada</label>'
            in html
        )
        assert (
            '<label for="id_numero_operacion_declarado">Número de operación declarada</label>'
            in html
        )
        assert '<label for="id_importe_operacion_declarado">Importe abonado</label>' in html
        assert '<label for="id_archivo_comprobante">Comprobante de pago declarado</label>' in html
        assert 'popovertarget="ayuda-formulario-facturacion"' not in html
        assert 'popovertarget="id_presento_comprobante_pago_helptext"' not in html
        assert "id_email_envio_factura_helptext" not in html
        assert "id_archivo_comprobante_helptext" not in html
    assert "data-respaldo-inicial" in html_corregir
    assert "data-retiro-respaldo" in html_corregir
    assert 'id="id_retirar_comprobante"' in html_corregir
    assert 'class="btn btn-secondary btn-row"' in html_corregir
    assert (
        "Si lo reemplazás o lo retirás, el archivo anterior queda en el historial." in html_corregir
    )

    # Sin JS: retirar respaldo conservando datos como pago no declarado
    resp_retiro = cliente.post(
        url_corregir,
        {
            **datos,
            "version_esperada": solicitud.version_concurrencia,
            "presento_comprobante_pago": "False",
            "retirar_comprobante": "on",
        },
    )
    assert resp_retiro.status_code == 302
    solicitud.refresh_from_db()
    assert solicitud.documento_comprobante_inicial_id is None


def test_formulario_descarta_ayuda_anterior_y_conserva_una_aclaracion_configurada(escenario):
    _, campos = esquema_editor("FACTURACION")
    textos = {
        "email_envio_factura": "Cooperadora enviará la factura a esta dirección.",
        "archivo_comprobante": "Adjuntá el recibo del banco donde se originó el pago.",
    }
    ConfiguracionFormulario.objects.create(
        circuito="FACTURACION",
        campos=[
            {**campo, "ayuda": textos[campo["clave"]]}
            for campo in campos
            if campo["clave"] in textos
        ],
    )
    cliente = Client()
    cliente.force_login(escenario.usuarios["a"])
    html = cliente.get(reverse("facturacion:presentar")).content.decode()
    assert "id_email_envio_factura_helptext" not in html
    assert 'popovertarget="id_archivo_comprobante_helptext"' in html
    assert 'aria-describedby="id_archivo_comprobante_helptext"' in html
    assert textos["archivo_comprobante"] in html


def test_comprobante_form_migra_selector_pdf_y_preserva_origen_otro_y_conformidad(escenario, datos):
    solicitud = _presentar(escenario, datos)
    operador = escenario.usuarios["o"]
    operador.groups.add(Group.objects.get(name="documentos_revision"))
    cliente = Client()
    cliente.force_login(operador)

    url = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])
    resp_get = cliente.get(url)
    assert resp_get.status_code == 200
    html = resp_get.content.decode()
    _assert_selector_assets(html)
    assert 'id="fac-comprobante-pdf-selector"' in html
    assert 'data-formatos="pdf"' in html
    assert "Seleccionar PDF" in html
    assert "PDF · hasta 5 MB" in html
    assert 'id="id_archivo_pdf"' in html
    assert 'id="id_aceptar_respaldo"' in html
    assert resp_get.context["form"]["aceptar_respaldo"].value() is False
    assert "checked" not in str(resp_get.context["form"]["aceptar_respaldo"])
    assert "selector-comprobante:change" in html

    # Sin JS: Otro origen exige PDF en servidor y conserva el aviso sc-notice
    resp_err = cliente.post(
        url,
        {
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "B",
            "punto_venta": "1",
            "numero": "162",
            "fecha_emision": "2026-11-20",
            "importe": "100.25",
            "procedencia": "EXTERNO_OTRO",
            "origen_aclaracion": "Sistema externo",
        },
    )
    assert resp_err.status_code == 400
    html_err = resp_err.content.decode()
    assert 'class="sc-notice"' in html_err
    assert "Para Otro origen, adjuntá el PDF del comprobante." in html_err

    # Modificar comprobante también carga el selector unificado
    comp = factura(escenario, solicitud)
    resp_mod = cliente.get(
        reverse("facturacion:modificar_comprobante", args=[solicitud.pk, comp.pk])
    )
    assert resp_mod.status_code == 200
    html_mod = resp_mod.content.decode()
    _assert_selector_assets(html_mod)
    assert 'data-formatos="pdf"' in html_mod


def test_comprobante_rechaza_exceso_y_acepta_el_limite_exacto_sin_js(escenario, datos):
    solicitud = _presentar(escenario, datos)
    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    url = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])
    entrada = {
        "tipo": "FACTURA",
        "cuit_emisor": "30712345671",
        "letra": "B",
        "punto_venta": "1",
        "numero": "81",
        "fecha_emision": "2026-11-20",
        "importe": "100.25",
        "procedencia": "EXTERNO_XUBIO",
    }
    pdf_limite = b"%PDF-" + b"x" * (5_000_000 - 5)
    exceso = SimpleUploadedFile("exceso.pdf", pdf_limite + b"x", "application/pdf")
    error = cliente.post(url, dict(entrada, archivo_pdf=exceso))
    assert error.status_code == 400
    assert "El archivo supera el peso permitido de 5 MB." in error.content.decode()
    assert not solicitud.comprobantes.exists()

    al_limite = SimpleUploadedFile("limite.pdf", pdf_limite, "application/pdf")
    assert cliente.post(url, dict(entrada, archivo_pdf=al_limite)).status_code == 302
    assert solicitud.comprobantes.get().documento.tamano == 5_000_000

def test_corregir_cobro_y_actualizar_respaldo_migran_selector_sin_romper_flujo(escenario, datos):
    solicitud = _presentar(escenario, datos)
    operador = escenario.usuarios["o"]
    operador.groups.add(
        Group.objects.get(name="documentos_revision"),
        Group.objects.get(name="facturacion_verificacion_cobros"),
        Group.objects.get(name="facturacion_resolucion"),
    )
    comp = factura(escenario, solicitud)
    aceptar(escenario, comp.documento)
    cob = cobro(escenario, solicitud, importe="100.25", confirmar=True)

    cliente = Client()
    cliente.force_login(operador)

    # 1. Corregir cobro confirmado conserva modificar_cobro.js y aviso de rectificación
    url_corregir_cobro = reverse("facturacion:corregir_cobro", args=[solicitud.pk, cob.pk])
    resp_cob = cliente.get(url_corregir_cobro)
    assert resp_cob.status_code == 200
    html_cob = resp_cob.content.decode()
    _assert_selector_assets(html_cob)
    assert 'id="fac-cobro-correccion-archivo-selector"' in html_cob
    assert 'data-formatos="pdf-imagen"' in html_cob
    assert "facturacion/js/modificar_cobro.js" in html_cob
    assert "data-aviso-rectificacion" in html_cob

    # 2. Actualizar respaldo de comprobante conserva selección de versión existente y errores
    url_respaldo = reverse(
        "facturacion:actualizar_respaldo", args=[solicitud.pk, "comprobante", comp.pk]
    )
    resp_resp = cliente.get(url_respaldo)
    assert resp_resp.status_code == 200
    html_resp = resp_resp.content.decode()
    _assert_selector_assets(html_resp)
    assert 'id="fac-respaldo-archivo-selector"' in html_resp
    assert 'data-formatos="pdf-imagen"' in html_resp
    assert 'id="nuevo" name="nuevo_id"' in html_resp
    assert 'id="archivo"' in html_resp

    # Error de archivo inválido conserva aria-invalid y mensaje de error sin JS
    archivo_malo = SimpleUploadedFile("malo.txt", b"no-pdf", "text/plain")
    resp_bad = cliente.post(
        url_respaldo,
        {
            "revision": resp_resp.context["diagnostico"]["revision"],
            "motivo": "Reemplazo de prueba",
            "archivo": archivo_malo,
        },
    )
    assert resp_bad.status_code == 400
    html_bad = resp_bad.content.decode()
    assert 'aria-invalid="true"' in html_bad
    assert 'id="archivo-error"' in html_bad
    assert 'class="sc-notice"' in html_bad


def test_detalle_facturacion_corrige_typo_versiones_y_agrega_chevron_ui_details(escenario, datos):
    solicitud = _presentar(escenario, datos)
    cliente = Client()
    cliente.force_login(escenario.usuarios["o"])
    url = reverse("facturacion:detalle", args=[solicitud.pk])

    # Con 1 versión: singular «1 versión» y <details class="ui-details fd-version-item">
    html_1 = cliente.get(url).content.decode()
    assert 'popovertarget="ayuda-estado-cobro"' in html_1
    assert html_1.count('id="ayuda-estado-cobro" popover="auto"') == 1
    assert "El saldo resta únicamente los ingresos confirmados." in html_1
    assert 'popovertarget="ayuda-cobros-externos"' in html_1
    for ayuda in ("ayuda-acciones-facturacion", "ayuda-versiones-facturacion"):
        assert f'popovertarget="{ayuda}"' not in html_1
    assert "1 versión" in html_1
    assert "versiónes" not in html_1
    assert '<details class="ui-details fd-version-item">' in html_1
    assert '<summary><span>Presentación inicial — <span class="font-tabular">' in html_1

    # Con múltiples versiones: plural «versiones» (sin tilde)
    observar_solicitud_facturacion(
        actor=escenario.actores["o"],
        numero_publico=solicitud.pk,
        motivo="Aclarar detalle",
        version_esperada=solicitud.version_concurrencia,
    )
    corregir_solicitud_facturacion(
        actor=escenario.actores["a"],
        numero_publico=solicitud.pk,
        datos=datos,
        version_esperada=solicitud.version_concurrencia + 1,
        nota_correccion="Detalle ajustado",
    )
    html_3 = cliente.get(url).content.decode()
    assert "3 versiones" in html_3
    assert "versiónes" not in html_3
