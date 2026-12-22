"""Pruebas focales de la Issue #283: F06 (ARS es-AR), F05 (detalle/?bandeja=) y F07 (precargas)."""

from __future__ import annotations

import re
from decimal import Decimal
from urllib.parse import urlencode

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from reportlab import rl_config

from comunes.campos import MontoMonetarioField, normalizar_importe_monetario
from facturacion.cobros import corregir_cobro, registrar_cobro
from facturacion.comprobantes import corregir_comprobante, registrar_comprobante
from facturacion.exportacion import generar_pdf
from facturacion.forms import SolicitudFacturacionForm
from facturacion.forms_cobros import CobroForm, CorreccionCobroForm
from facturacion.forms_comprobantes import ComprobanteExternoForm, ModificarComprobanteForm
from facturacion.models import (
    CobroExterno,
    ComprobanteExterno,
    EnvioComprobante,
    SolicitudFacturacion,
)
from facturacion.seguimiento import diagnostico
from facturacion.views import _sanitizar_bandeja, _version_visible
from facturacion.workflow import (
    emitir_token,
    presentar_solicitud_facturacion,
)
from gastos import forms as gastos_forms
from gastos import forms_pagos
from tests.facturacion.test_cierre import aceptar, cobro, factura, pdf

pytestmark = pytest.mark.django_db(transaction=True)


def _presentar(escenario, datos, actor="a", **cambios):
    return presentar_solicitud_facturacion(
        actor=escenario.actores[actor],
        datos=dict(datos, **cambios),
        token_presentacion=emitir_token(escenario.actores[actor]),
    )


def _operador_completo(escenario):
    user = escenario.usuarios["o"]
    user.groups.add(
        Group.objects.get(name="documentos_revision"),
        Group.objects.get(name="facturacion_verificacion_cobros"),
        Group.objects.get(name="facturacion_resolucion"),
    )
    return user


# ---------------------------------------------------------------------------
# F06 — Importes argentinos es-AR compartidos y salidas textuales unificadas
# ---------------------------------------------------------------------------


def test_f06_reexportaciones_gastos_y_atributos_monto_monetario():
    assert forms_pagos.normalizar_importe_monetario is normalizar_importe_monetario
    assert forms_pagos.MontoMonetarioField is MontoMonetarioField
    assert gastos_forms.normalizar_importe_monetario is normalizar_importe_monetario
    assert gastos_forms.MontoMonetarioField is MontoMonetarioField

    campos = (
        SolicitudFacturacionForm.base_fields["importe_factura"],
        CobroForm.base_fields["importe"],
        CorreccionCobroForm.base_fields["importe"],
        ComprobanteExternoForm.base_fields["importe"],
        ModificarComprobanteForm.base_fields["importe"],
    )
    for campo in campos:
        assert isinstance(campo, MontoMonetarioField)
        attrs = campo.widget.attrs
        assert attrs.get("data-importe-monetario") == "true"
        assert attrs.get("inputmode") == "decimal"
        assert attrs.get("autocomplete") == "off"
        assert attrs.get("placeholder") == "0,00"


@pytest.mark.parametrize(
    "entrada",
    ["1.234.567,89", "$ 1.234.567,89", "1234567,89", "1234567.89"],
)
def test_f06_alta_solicitud_http_acepta_formatos_es_ar_y_estandar(escenario, datos, entrada):
    cliente = Client()
    cliente.force_login(escenario.usuarios["a"])
    url = reverse("facturacion:presentar")

    resp_get = cliente.get(url)
    assert resp_get.status_code == 200
    html = resp_get.content.decode()
    assert "js/importe_monetario.js" in html
    assert 'data-importe-monetario="true"' in html

    resp = cliente.post(
        url,
        {
            **datos,
            "token_presentacion": resp_get.context["token"],
            "importe_factura": entrada,
        },
    )
    assert resp.status_code == 302
    solicitud = SolicitudFacturacion.objects.latest("pk")
    assert solicitud.importe_factura == Decimal("1234567.89")


@pytest.mark.parametrize("invalido", ["1.234", "1,234", "1.2.3", "-100", "100,123"])
def test_f06_alta_solicitud_http_rechaza_ambiguos_y_negativos_con_400(escenario, datos, invalido):
    cliente = Client()
    cliente.force_login(escenario.usuarios["a"])
    url = reverse("facturacion:presentar")
    token = cliente.get(url).context["token"]

    resp = cliente.post(
        url,
        {
            **datos,
            "token_presentacion": token,
            "importe_factura": invalido,
        },
    )
    assert resp.status_code == 400
    assert "importe_factura" in resp.context["form"].errors
    assert f'value="{invalido}"' in resp.content.decode()
    assert not SolicitudFacturacion.objects.exists()


@pytest.mark.parametrize("valor_prohibido", [100.25, True, False])
def test_f06_servicios_rechazan_float_y_bool(escenario, datos, valor_prohibido):
    with pytest.raises(ValidationError):
        presentar_solicitud_facturacion(
            actor=escenario.actores["a"],
            datos=dict(datos, importe_factura=valor_prohibido),
            token_presentacion=emitir_token(escenario.actores["a"]),
        )

    solicitud = _presentar(escenario, datos)
    with pytest.raises(ValidationError):
        registrar_comprobante(
            actor=escenario.actores["o"],
            numero_publico=solicitud.pk,
            datos={
                "tipo": "FACTURA",
                "cuit_emisor": "30712345671",
                "letra": "B",
                "punto_venta": "1",
                "numero": "283",
                "fecha_emision": "2026-11-20",
                "importe": valor_prohibido,
                "procedencia": "EXTERNO_XUBIO",
            },
            archivo_pdf=None,
        )

    comp = factura(escenario, solicitud)
    with pytest.raises(ValidationError):
        corregir_comprobante(
            actor=escenario.actores["o"],
            numero=solicitud.pk,
            comprobante_id=comp.pk,
            datos={
                "cuit_emisor": comp.cuit_emisor,
                "letra": comp.letra,
                "punto_venta": str(comp.punto_venta),
                "numero": str(comp.numero),
                "fecha_emision": comp.fecha_emision.isoformat(),
                "importe": valor_prohibido,
                "procedencia": comp.procedencia,
                "motivo": "Prueba float/bool",
                "revision": diagnostico(solicitud)["revision"],
            },
        )

    with pytest.raises(ValidationError):
        registrar_cobro(
            actor=escenario.actores["a"],
            numero=solicitud.pk,
            datos={
                "medio": "BNA_COMUN",
                "numero_operacion": "OP-FLOAT-1",
                "fecha_operacion": "2026-11-20",
                "importe": valor_prohibido,
            },
            archivo=pdf(),
        )

    cob = cobro(escenario, solicitud, confirmar=False)
    with pytest.raises(ValidationError):
        corregir_cobro(
            actor=escenario.actores["a"],
            numero=solicitud.pk,
            cobro_id=cob.pk,
            datos={
                "medio": cob.medio,
                "numero_operacion": cob.numero_operacion,
                "fecha_operacion": cob.fecha_operacion.isoformat(),
                "importe": valor_prohibido,
                "motivo": "Prueba float/bool",
            },
        )


def test_f06_comprobante_y_cobro_http_aceptan_es_ar_y_rechazan_ambiguos(escenario, datos):
    solicitud = _presentar(escenario, datos)
    op = _operador_completo(escenario)
    cliente = Client()
    cliente.force_login(op)

    url_comp = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])
    html_comp = cliente.get(url_comp).content.decode()
    assert "js/importe_monetario.js" in html_comp
    assert 'data-importe-monetario="true"' in html_comp

    base_comp = {
        "tipo": "FACTURA",
        "cuit_emisor": "30712345671",
        "letra": "B",
        "punto_venta": "1",
        "numero": "28301",
        "fecha_emision": "2026-11-20",
        "procedencia": "EXTERNO_XUBIO",
    }
    for invalido in ("1.234", "1,234", "1.2.3", "-50", "100,123"):
        resp_err = cliente.post(url_comp, {**base_comp, "importe": invalido})
        assert resp_err.status_code == 400
        assert "importe" in resp_err.context["form"].errors

    resp_ok = cliente.post(url_comp, {**base_comp, "importe": "$ 1.234.567,89"})
    assert resp_ok.status_code == 302
    comp = ComprobanteExterno.objects.get(solicitud=solicitud)
    assert comp.importe == Decimal("1234567.89")

    url_mod_comp = reverse("facturacion:modificar_comprobante", args=[solicitud.pk, comp.pk])
    resp_mod_comp = cliente.post(
        url_mod_comp,
        {
            "cuit_emisor": comp.cuit_emisor,
            "letra": comp.letra,
            "punto_venta": str(comp.punto_venta),
            "numero": str(comp.numero),
            "fecha_emision": comp.fecha_emision.isoformat(),
            "importe": "2.345.678,90",
            "procedencia": comp.procedencia,
            "motivo": "Ajuste en es-AR",
            "revision": diagnostico(solicitud)["revision"],
        },
    )
    assert resp_mod_comp.status_code == 302
    comp_actual = ComprobanteExterno.objects.get(solicitud=solicitud)
    assert comp_actual.importe == Decimal("2345678.90")

    url_cobro = reverse("facturacion:registrar_cobro", args=[solicitud.pk])
    html_cobro = cliente.get(url_cobro).content.decode()
    assert "js/importe_monetario.js" in html_cobro
    assert 'data-importe-monetario="true"' in html_cobro

    base_cobro = {
        "medio": "BNA_COMUN",
        "numero_operacion": "OP-283-ARS",
        "fecha_operacion": "2026-11-21",
    }
    for invalido in ("1.234", "1,234", "1.2.3", "-1", "10,999"):
        resp_err = cliente.post(url_cobro, {**base_cobro, "importe": invalido, "archivo": pdf()})
        assert resp_err.status_code == 400
        assert "importe" in resp_err.context["form"].errors

    resp_cobro_ok = cliente.post(
        url_cobro, {**base_cobro, "importe": "1.234.567,89", "archivo": pdf()}
    )
    assert resp_cobro_ok.status_code == 302
    cob = CobroExterno.objects.get(solicitud=solicitud)
    assert cob.importe == Decimal("1234567.89")

    url_corregir_cobro = reverse("facturacion:corregir_cobro", args=[solicitud.pk, cob.pk])
    html_corregir_cobro = cliente.get(url_corregir_cobro).content.decode()
    assert "js/importe_monetario.js" in html_corregir_cobro
    assert html_corregir_cobro.index("js/importe_monetario.js") < html_corregir_cobro.index(
        "facturacion/js/modificar_cobro.js"
    )
    resp_corr_cobro = cliente.post(
        url_corregir_cobro,
        {
            "medio": cob.medio,
            "numero_operacion": cob.numero_operacion,
            "fecha_operacion": cob.fecha_operacion.isoformat(),
            "importe": "$ 2.000.000,50",
            "motivo": "Corrección en formato argentino",
            "resultado_esperado": cob.resultado,
            "revision": diagnostico(solicitud)["revision"],
        },
    )
    assert resp_corr_cobro.status_code == 302
    cob_actual = CobroExterno.objects.get(solicitud=solicitud)
    assert cob_actual.importe == Decimal("2000000.50")


def test_f06_cuatro_salidas_textuales_unificadas_con_formato_ars(escenario, datos, monkeypatch):
    solicitud = _presentar(escenario, datos, importe_factura="1234567.89")
    comp = factura(escenario, solicitud, importe="1234567.89")
    cob = cobro(escenario, solicitud, importe="1234567.89", confirmar=False)

    # 1. exportacion.generar_pdf
    monkeypatch.setattr(rl_config, "pageCompression", 0)
    contenido_pdf = generar_pdf(solicitud)
    flujos = re.findall(rb"^stream\r?\n(.*?)^endstream\b", contenido_pdf, re.MULTILINE | re.DOTALL)
    texto_pdf = b"".join(
        b"".join(re.findall(rb"\(((?:\\.|[^\\()])*)\) Tj\b", flujo)) for flujo in flujos
    )
    assert b"$ 1.234.567,89" in texto_pdf
    assert b"1234567,89 ARS" not in texto_pdf

    # 2. ComprobanteExterno.como_historial
    detalle_comp = comp.como_historial().motivo_o_detalle
    assert "Importe: $ 1.234.567,89." in detalle_comp
    assert "1234567.89 ARS" not in detalle_comp

    # 3. CobroExterno.como_historial
    detalle_cob = cob.como_historial().motivo_o_detalle
    assert "Cobro #1. $ 1.234.567,89." in detalle_cob
    assert "1234567.89 ARS" not in detalle_cob

    # 4. views._version_visible
    filas = dict(_version_visible({"importe_factura": "1234567.89"}))
    assert filas["Importe solicitado"] == "$ 1.234.567,89"


# ---------------------------------------------------------------------------
# F05 — Ergonomía del detalle («Observar solicitud») y propagación ?bandeja=
# ---------------------------------------------------------------------------


def test_f05_observar_solicitud_tarjeta_propia_error_y_permisos(escenario, datos):
    solicitud = _presentar(escenario, datos)
    detalle_url = reverse("facturacion:detalle", args=[solicitud.pk])

    op = Client()
    op.force_login(escenario.usuarios["o"])
    html_op = op.get(detalle_url).content.decode()
    assert 'id="observacion-solicitud"' in html_op
    assert 'id="observar-solicitud"' in html_op
    assert 'aria-labelledby="titulo-observar-solicitud"' in html_op
    # Observar solicitud ya no vive adentro de la tarjeta Datos de la solicitud
    bloque_datos = html_op.split('id="observacion-solicitud"', 1)[1].split("</section>", 1)[0]
    assert 'id="observar-solicitud"' not in bloque_datos
    bloque_obs = html_op.split('aria-labelledby="titulo-observar-solicitud"', 1)[1].split(
        "</section>", 1
    )[0]
    assert 'id="observar-solicitud"' in bloque_obs
    assert 'class="btn btn-secondary btn-row"' in bloque_obs

    # Solicitante y lector no ven la tarjeta de observación
    for clave in ("a", "l"):
        cli = Client()
        cli.force_login(escenario.usuarios[clave])
        html_sin_permiso = cli.get(detalle_url).content.decode()
        assert 'id="observar-solicitud"' not in html_sin_permiso

    # Error de validación abre automáticamente el details, activa foco_errores y conserva bandeja
    bandeja = "atencion=1&q=Litoral"
    resp_err = op.post(
        reverse("facturacion:observar", args=[solicitud.pk]),
        {
            "version_esperada": solicitud.version_concurrencia,
            "motivo": "   ",
            "bandeja": bandeja,
        },
    )
    assert resp_err.status_code == 400
    html_err = resp_err.content.decode()
    assert '<details id="observar-solicitud" class="fd-details fd-details-top" open>' in html_err
    assert "data-auto-focus-error" in html_err
    assert "js/foco_errores.js" in html_err
    assert 'name="bandeja" value="atencion=1&amp;q=Litoral"' in html_err


def test_f05_bandeja_propagacion_enlaces_y_posts(escenario, datos, settings):
    settings.XUBIO_ENABLED = True
    solicitud = _presentar(escenario, datos, nombre_receptor="Metalúrgica Litoral S.A.")
    op_user = _operador_completo(escenario)
    op = Client()
    op.force_login(op_user)

    bandeja = "atencion=1&q=Litoral"
    query_encoded = urlencode({"bandeja": bandeja})

    # 1. Lista propaga ?bandeja= en enlace detalle y en accion_bandeja
    resp_lista = op.get(reverse("facturacion:lista"), {"atencion": "1", "q": "Litoral"})
    assert resp_lista.status_code == 200
    html_lista = resp_lista.content.decode()
    detalle_url = reverse("facturacion:detalle", args=[solicitud.pk])
    vincular_url = reverse("facturacion:vincular_xubio", args=[solicitud.pk])
    reg_comp_url = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])
    reg_cob_url = reverse("facturacion:registrar_cobro", args=[solicitud.pk])
    assert f"{detalle_url}?{query_encoded}" in html_lista
    assert f"{vincular_url}?{query_encoded}" in html_lista

    # 2. Detalle propaga ?bandeja= en Volver a solicitudes y enlaces a subformularios
    html_det = op.get(f"{detalle_url}?{query_encoded}").content.decode()
    assert f'href="{reverse("facturacion:lista")}?atencion=1&amp;q=Litoral"' in html_det
    assert f"{reg_comp_url}?{query_encoded}" in html_det
    assert f"{vincular_url}?{query_encoded}" in html_det
    assert f"{reg_cob_url}?{query_encoded}" in html_det

    # 3. POST observar -> redirige a detalle con ?bandeja=
    resp_obs = op.post(
        reverse("facturacion:observar", args=[solicitud.pk]),
        {
            "version_esperada": solicitud.version_concurrencia,
            "motivo": "Aclarar concepto",
            "bandeja": bandeja,
        },
    )
    assert resp_obs.status_code == 302
    assert resp_obs.url == f"{detalle_url}?{query_encoded}"

    # 4. Solicitante ve ?bandeja= en corregir y POST corregir preserva ?bandeja=
    sol = Client()
    sol.force_login(escenario.usuarios["a"])
    corregir_url = reverse("facturacion:corregir", args=[solicitud.pk])
    html_det_sol = sol.get(f"{detalle_url}?{query_encoded}").content.decode()
    assert f"{corregir_url}?{query_encoded}" in html_det_sol
    html_corr = sol.get(f"{corregir_url}?{query_encoded}").content.decode()
    assert f'href="{detalle_url}?{query_encoded}"' in html_corr
    solicitud.refresh_from_db()
    resp_corr = sol.post(
        f"{corregir_url}?{query_encoded}",
        {
            **datos,
            "nombre_receptor": "Metalúrgica Litoral S.A.",
            "version_esperada": solicitud.version_concurrencia,
            "bandeja": bandeja,
        },
    )
    assert resp_corr.status_code == 302
    assert resp_corr.url == f"{detalle_url}?{query_encoded}"

    # 5. Subformularios de comprobante y cobro preservan ?bandeja= en Volver y POST
    reg_comp_url = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])
    html_reg_comp = op.get(f"{reg_comp_url}?{query_encoded}").content.decode()
    assert f'href="{detalle_url}?{query_encoded}"' in html_reg_comp
    resp_comp = op.post(
        reg_comp_url,
        {
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "B",
            "punto_venta": "1",
            "numero": "28310",
            "fecha_emision": "2026-11-20",
            "importe": "100,25",
            "procedencia": "EXTERNO_XUBIO",
            "archivo_pdf": pdf(),
            "bandeja": bandeja,
        },
    )
    assert resp_comp.status_code == 302
    assert resp_comp.url == f"{detalle_url}?{query_encoded}"
    comp = ComprobanteExterno.objects.get(solicitud=solicitud)
    aceptar(escenario, comp.documento)

    # Declarar envío y confirmar recepción preservan ?bandeja=
    resp_env = op.post(
        reverse("facturacion:declarar_envio", args=[solicitud.pk, comp.pk]),
        {
            "destinatario": solicitud.email_envio_factura,
            "fecha_envio": "2026-11-21",
            "bandeja": bandeja,
        },
    )
    assert resp_env.status_code == 302
    assert resp_env.url == f"{detalle_url}?{query_encoded}"
    envio = EnvioComprobante.objects.get(comprobante=comp)
    resp_conf = sol.post(
        reverse("facturacion:confirmar_recepcion", args=[solicitud.pk, envio.pk]),
        {"bandeja": bandeja},
    )
    assert resp_conf.status_code == 302
    assert resp_conf.url == f"{detalle_url}?{query_encoded}"

    # Cobro: registrar -> verificar -> rectificar -> resolver cierre
    reg_cob_url = reverse("facturacion:registrar_cobro", args=[solicitud.pk])
    html_reg_cob = op.get(f"{reg_cob_url}?{query_encoded}").content.decode()
    assert f'href="{detalle_url}?{query_encoded}"' in html_reg_cob
    resp_cob = op.post(
        reg_cob_url,
        {
            "medio": "BNA_COMUN",
            "numero_operacion": "OP-283-BAND",
            "fecha_operacion": "2026-11-21",
            "importe": "100,25",
            "archivo": pdf(),
            "bandeja": bandeja,
        },
    )
    assert resp_cob.status_code == 302
    assert resp_cob.url == f"{detalle_url}?{query_encoded}"
    cob = CobroExterno.objects.get(solicitud=solicitud)
    aceptar(escenario, cob.documento)

    ver_url = reverse("facturacion:verificar_cobro", args=[solicitud.pk, cob.pk])
    html_ver = op.get(f"{ver_url}?{query_encoded}").content.decode()
    assert f'href="{detalle_url}?{query_encoded}"' in html_ver
    resp_ver = op.post(ver_url, {"resultado": "CONFIRMADO", "bandeja": bandeja})
    assert resp_ver.status_code == 302
    assert resp_ver.url == f"{detalle_url}?{query_encoded}"

    rect_url = reverse("facturacion:rectificar_cobro", args=[solicitud.pk, cob.pk])
    html_rect = op.get(f"{rect_url}?{query_encoded}").content.decode()
    assert f'href="{detalle_url}?{query_encoded}#cobro-{cob.pk}"' in html_rect

    # Resolver (cierre) preserva ?bandeja=
    solicitud.refresh_from_db()
    resp_res = op.post(
        reverse("facturacion:resolver", args=[solicitud.pk]),
        {
            "accion": "cerrar",
            "revision": diagnostico(solicitud)["revision"],
            "bandeja": bandeja,
        },
    )
    assert resp_res.status_code == 302
    assert resp_res.url == f"{detalle_url}?{query_encoded}"


@pytest.mark.parametrize(
    "malicioso",
    [
        "https://evil.example/phish",
        "//evil.example/phish",
        "/admin/logout/",
        "javascript:alert(1)",
        "atencion=1\r\nLocation: https://evil.example",
        "redirect=https://evil.example",
    ],
)
def test_f05_bandeja_bloquea_open_redirects_y_claves_externas(escenario, datos, malicioso):
    assert _sanitizar_bandeja(malicioso) == ""

    solicitud = _presentar(escenario, datos)
    op = Client()
    op.force_login(escenario.usuarios["o"])
    detalle_url = reverse("facturacion:detalle", args=[solicitud.pk])

    resp_get = op.get(detalle_url, {"bandeja": malicioso})
    assert resp_get.status_code == 200
    html = resp_get.content.decode()
    assert "evil.example" not in html
    assert f'href="{reverse("facturacion:lista")}"' in html

    resp_post = op.post(
        reverse("facturacion:observar", args=[solicitud.pk]),
        {
            "version_esperada": solicitud.version_concurrencia,
            "motivo": "Control de redirección segura",
            "bandeja": malicioso,
        },
    )
    assert resp_post.status_code == 302
    assert resp_post.url == detalle_url
    assert "evil.example" not in resp_post.url


# ---------------------------------------------------------------------------
# F07 — Precargas y contexto en alta manual de comprobantes externos
# ---------------------------------------------------------------------------


def test_f07_precarga_desde_settings_sin_factura_y_sin_hardcodeo(escenario, datos, settings):
    solicitud = _presentar(escenario, datos)
    op = Client()
    op.force_login(escenario.usuarios["o"])
    url = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])

    settings.XUBIO_CUIT_EMISOR = "30712345671"
    settings.XUBIO_EXPORT_LETRA_DEFAULT = "B"
    settings.XUBIO_EXPORT_PUNTO_VENTA_DEFAULT = "00004"
    resp_cfg = op.get(url)
    assert resp_cfg.status_code == 200
    form_cfg = resp_cfg.context["form"]
    assert form_cfg.initial["cuit_emisor"] == "30712345671"
    assert form_cfg.initial["letra"] == "B"
    assert form_cfg.initial["punto_venta"] == 4
    assert "numero" not in form_cfg.initial

    # Sin settings configurados: nunca hardcodea valores fiscales ni numeración
    settings.XUBIO_CUIT_EMISOR = None
    settings.XUBIO_EXPORT_LETRA_DEFAULT = ""
    settings.XUBIO_EXPORT_PUNTO_VENTA_DEFAULT = ""
    resp_vacio = op.get(url)
    assert resp_vacio.status_code == 200
    form_vacio = resp_vacio.context["form"]
    assert "cuit_emisor" not in form_vacio.initial
    assert "letra" not in form_vacio.initial
    assert "punto_venta" not in form_vacio.initial
    assert "numero" not in form_vacio.initial


def test_f07_precarga_nc_nd_desde_factura_vigente_prioritaria_sobre_settings(
    escenario, datos, settings
):
    solicitud = _presentar(escenario, datos)
    factura(
        escenario,
        solicitud,
        cuit_emisor="30712345671",
        letra="A",
        punto_venta="7",
        numero="55",
    )
    settings.XUBIO_CUIT_EMISOR = "20202020206"
    settings.XUBIO_EXPORT_LETRA_DEFAULT = "C"
    settings.XUBIO_EXPORT_PUNTO_VENTA_DEFAULT = "00001"

    op = Client()
    op.force_login(escenario.usuarios["o"])
    resp = op.get(reverse("facturacion:registrar_comprobante", args=[solicitud.pk]))
    assert resp.status_code == 200
    form = resp.context["form"]
    assert form.initial["cuit_emisor"] == "30712345671"
    assert form.initial["letra"] == "A"
    assert form.initial["punto_venta"] == 7
    assert "numero" not in form.initial
    assert not form.fields["cuit_emisor"].disabled
    assert not form.fields["letra"].disabled
    assert not form.fields["punto_venta"].disabled


def test_f07_tarjeta_contexto_siempre_muestra_receptor_cuit_importe_y_reglas_0023_0024(
    escenario, datos
):
    solicitud = _presentar(
        escenario,
        datos,
        nombre_receptor="Industrias Chaqueñas S.R.L.",
        cuit_receptor="30712345671",
        importe_factura="1234567.89",
    )
    op = Client()
    op.force_login(escenario.usuarios["o"])
    url = reverse("facturacion:registrar_comprobante", args=[solicitud.pk])

    # Incluso sin factura previa, muestra fac-context-card con receptor, CUIT e importe
    html_alta = op.get(url).content.decode()
    assert "fac-context-card" in html_alta
    assert "Industrias Chaqueñas S.R.L." in html_alta
    assert "30-71234567-1" in html_alta
    assert "$ 1.234.567,89" in html_alta

    # Reglas 0023/0024 intactas: Otro sin PDF falla 400; Xubio sin PDF persiste 302
    resp_otro_sin_pdf = op.post(
        url,
        {
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "B",
            "punto_venta": "1",
            "numero": "28320",
            "fecha_emision": "2026-11-20",
            "importe": "1.234.567,89",
            "procedencia": "EXTERNO_OTRO",
            "origen_aclaracion": "AFIP manual",
        },
    )
    assert resp_otro_sin_pdf.status_code == 400
    assert "archivo_pdf" in resp_otro_sin_pdf.context["form"].errors

    resp_xubio_sin_pdf = op.post(
        url,
        {
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "B",
            "punto_venta": "1",
            "numero": "28321",
            "fecha_emision": "2026-11-20",
            "importe": "1.234.567,89",
            "procedencia": "EXTERNO_XUBIO",
        },
    )
    assert resp_xubio_sin_pdf.status_code == 302

    # Con factura previa, la tarjeta de contexto muestra receptor + factura vinculada
    comp = ComprobanteExterno.objects.get(solicitud=solicitud)
    html_nc = op.get(url).content.decode()
    assert "Industrias Chaqueñas S.R.L." in html_nc
    assert "30-71234567-1" in html_nc
    assert "$ 1.234.567,89" in html_nc
    assert comp.identificacion in html_nc

    # En modificación también se ve el contexto completo
    html_mod = op.get(
        reverse("facturacion:modificar_comprobante", args=[solicitud.pk, comp.pk])
    ).content.decode()
    assert "Industrias Chaqueñas S.R.L." in html_mod
    assert "$ 1.234.567,89" in html_mod
    assert comp.identificacion in html_mod

    # Verificar que archivo inválido en Otro siga rechazado
    malo = SimpleUploadedFile("malo.txt", b"no-pdf", "text/plain")
    resp_bad = op.post(
        url,
        {
            "tipo": "NOTA_DEBITO",
            "cuit_emisor": "30712345671",
            "letra": "B",
            "punto_venta": "1",
            "numero": "28322",
            "fecha_emision": "2026-11-20",
            "importe": "50,00",
            "procedencia": "EXTERNO_OTRO",
            "origen_aclaracion": "AFIP manual",
            "archivo_pdf": malo,
        },
    )
    assert resp_bad.status_code == 400
