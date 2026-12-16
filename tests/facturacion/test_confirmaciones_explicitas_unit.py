"""Pruebas unitarias sin BD para 7D-1 (consentimiento explícito unificado en forms y servicios)."""

from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import QueryDict
from django.template.loader import render_to_string

from documentos.models import Documento
from facturacion.consentimiento import consentimiento_explicito
from facturacion.forms_cobros import CobroForm
from facturacion.forms_comprobantes import ComprobanteExternoForm

_VALORES_SIN_CONSENTIMIENTO_STR = ("", "   ", "false", "False", "0", "off", "no", "basura", "2")
_VALORES_CON_CONSENTIMIENTO_STR = ("on", "ON", "true", "True", "1")


def _pdf():
    return SimpleUploadedFile("respaldo.pdf", b"%PDF-1.7\nSintetico\n%%EOF", "application/pdf")


def _qd(pares: dict[str, str]) -> QueryDict:
    qd = QueryDict(mutable=True)
    for clave, valor in pares.items():
        qd[clave] = valor
    return qd


def test_cobro_form_inicia_desmarcado_y_conserva_eleccion_en_errores():
    form_sin_permiso = CobroForm(documentos=Documento.objects.none(), puede_confirmar=False)
    assert "confirmar_al_registrar" not in form_sin_permiso.fields

    form_nuevo = CobroForm(documentos=Documento.objects.none(), puede_confirmar=True)
    assert form_nuevo["confirmar_al_registrar"].value() is False
    assert "checked" not in str(form_nuevo["confirmar_al_registrar"])

    base = {
        "medio": "BNA_COMUN",
        "numero_operacion": "OP-7D1",
        "fecha_operacion": "2026-11-20",
        "importe": "-1",
    }
    form_error_marcado = CobroForm(
        _qd({**base, "confirmar_al_registrar": "on"}),
        documentos=Documento.objects.none(),
        puede_confirmar=True,
    )
    assert not form_error_marcado.is_valid()
    assert form_error_marcado["confirmar_al_registrar"].value() is True
    assert "checked" in str(form_error_marcado["confirmar_al_registrar"])

    for valor in (None, "0", "false", "basura"):
        datos = dict(base)
        if valor is not None:
            datos["confirmar_al_registrar"] = valor
        form_error = CobroForm(
            _qd(datos),
            documentos=Documento.objects.none(),
            puede_confirmar=True,
        )
        assert not form_error.is_valid()
        assert form_error["confirmar_al_registrar"].value() is False
        assert "checked" not in str(form_error["confirmar_al_registrar"])


def test_comprobante_form_inicia_desmarcado_y_conserva_eleccion_en_errores():
    form_sin_permiso = ComprobanteExternoForm(puede_aceptar=False)
    assert "aceptar_respaldo" not in form_sin_permiso.fields

    form_nuevo = ComprobanteExternoForm(puede_aceptar=True)
    assert form_nuevo["aceptar_respaldo"].value() is False
    assert "checked" not in str(form_nuevo["aceptar_respaldo"])

    base = {
        "tipo": "FACTURA",
        "cuit_emisor": "30712345671",
        "letra": "A",
        "punto_venta": "1",
        "numero": "10",
        "fecha_emision": "2026-11-20",
        "importe": "-1",
        "procedencia": "EXTERNO_XUBIO",
    }
    form_error_marcado = ComprobanteExternoForm(
        _qd({**base, "aceptar_respaldo": "on"}),
        puede_aceptar=True,
    )
    assert not form_error_marcado.is_valid()
    assert form_error_marcado["aceptar_respaldo"].value() is True
    assert "checked" in str(form_error_marcado["aceptar_respaldo"])

    for valor in (None, "0", "false", "basura"):
        datos = dict(base)
        if valor is not None:
            datos["aceptar_respaldo"] = valor
        form_error = ComprobanteExternoForm(_qd(datos), puede_aceptar=True)
        assert not form_error.is_valid()
        assert form_error["aceptar_respaldo"].value() is False
        assert "checked" not in str(form_error["aceptar_respaldo"])


@pytest.mark.parametrize(
    ("valor", "esperado"),
    [
        (None, False),
        *((v, False) for v in _VALORES_SIN_CONSENTIMIENTO_STR),
        *((v, True) for v in _VALORES_CON_CONSENTIMIENTO_STR),
    ],
)
def test_querydict_enlazado_unifica_value_cleaned_data_y_servicio_en_cobro_form(valor, esperado):
    pares = {
        "medio": "BNA_COMUN",
        "numero_operacion": "OP-QD-1",
        "fecha_operacion": "2026-11-20",
        "importe": "60.10",
    }
    if valor is not None:
        pares["confirmar_al_registrar"] = valor
    qd = _qd(pares)
    form = CobroForm(
        qd,
        {"archivo": _pdf()},
        documentos=Documento.objects.none(),
        puede_confirmar=True,
    )
    assert form.is_valid(), form.errors
    assert consentimiento_explicito(qd.get("confirmar_al_registrar")) is esperado
    assert CobroForm.base_fields["confirmar_al_registrar"].clean(valor) is esperado
    assert form["confirmar_al_registrar"].value() is esperado
    assert form.cleaned_data["confirmar_al_registrar"] is esperado
    assert ("checked" in str(form["confirmar_al_registrar"])) is esperado


@pytest.mark.parametrize(
    ("valor", "esperado"),
    [
        (None, False),
        *((v, False) for v in _VALORES_SIN_CONSENTIMIENTO_STR),
        *((v, True) for v in _VALORES_CON_CONSENTIMIENTO_STR),
    ],
)
def test_querydict_enlazado_unifica_value_cleaned_data_y_servicio_en_comprobante_form(
    valor, esperado
):
    pares = {
        "tipo": "FACTURA",
        "cuit_emisor": "30712345671",
        "letra": "A",
        "punto_venta": "1",
        "numero": "10",
        "fecha_emision": "2026-11-20",
        "importe": "100.25",
        "procedencia": "EXTERNO_XUBIO",
    }
    if valor is not None:
        pares["aceptar_respaldo"] = valor
    qd = _qd(pares)
    form = ComprobanteExternoForm(qd, {"archivo_pdf": _pdf()}, puede_aceptar=True)
    assert form.is_valid(), form.errors
    assert consentimiento_explicito(qd.get("aceptar_respaldo")) is esperado
    assert ComprobanteExternoForm.base_fields["aceptar_respaldo"].clean(valor) is esperado
    assert form["aceptar_respaldo"].value() is esperado
    assert form.cleaned_data["aceptar_respaldo"] is esperado
    assert ("checked" in str(form["aceptar_respaldo"])) is esperado


@pytest.mark.parametrize("valor", [None, False, 0, 1, 2, "", "false", "0", "off", "no", "basura"])
def test_valores_python_y_arbitrarios_no_se_interpretan_como_consentimiento(valor):
    assert consentimiento_explicito(valor) is False
    assert CobroForm.base_fields["confirmar_al_registrar"].clean(valor) is False
    assert ComprobanteExternoForm.base_fields["aceptar_respaldo"].clean(valor) is False


@pytest.mark.parametrize("valor", [True, "on", "ON", "true", "True", "1"])
def test_valores_explicitos_validos_conservan_consentimiento(valor):
    assert consentimiento_explicito(valor) is True
    assert CobroForm.base_fields["confirmar_al_registrar"].clean(valor) is True
    assert ComprobanteExternoForm.base_fields["aceptar_respaldo"].clean(valor) is True


def test_plantillas_renderizan_casillas_desmarcadas_y_sin_autoseleccion_js():
    actor = SimpleNamespace(capabilities=frozenset({"facturacion.consultar_todas"}))
    solicitud = SimpleNamespace(
        pk=12,
        numero_visible=12,
        correo_solicitante="solicitante@example.invalid",
        documento_comprobante_inicial_id=None,
    )

    form_cobro = CobroForm(documentos=Documento.objects.none(), puede_confirmar=True)
    html_cobro = render_to_string(
        "facturacion/cobro_form.html",
        {
            "actor": actor,
            "solicitud": solicitud,
            "form": form_cobro,
            "tiene_respaldos_existentes": False,
        },
    )
    assert 'id="id_confirmar_al_registrar"' in html_cobro
    assert "checked" not in str(form_cobro["confirmar_al_registrar"])
    assert "Si la marcás, confirma el ingreso en el saldo" in html_cobro
    assert "Sin marcar, el cobro queda pendiente." in html_cobro

    form_comp = ComprobanteExternoForm(puede_aceptar=True)
    html_comp = render_to_string(
        "facturacion/comprobante_form.html",
        {
            "actor": actor,
            "solicitud": solicitud,
            "form": form_comp,
            "factura": None,
        },
    )
    assert 'id="id_aceptar_respaldo"' in html_comp
    assert "checked" not in str(form_comp["aceptar_respaldo"])
    assert "Sin marcar, el PDF queda pendiente de revisión." in html_comp
    # El script inline de comprobante_form sólo habilita/oculta el campo, nunca lo marca.
    assert "aceptar.checked" not in html_comp
