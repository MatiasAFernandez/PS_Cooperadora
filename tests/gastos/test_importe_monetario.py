"""Regresiones del componente monetario compartido y contratos de importes (7A-2 / G16)."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from gastos.forms import (
    CorregirSolicitudGastoForm,
    LimiteMoraGastosForm,
    MontoMonetarioField,
    PagoExternoForm,
    ParametrosATPForm,
    RectificacionPagoForm,
    SolicitudGastoForm,
    normalizar_importe_monetario,
)
from gastos.models import EstadoSolicitud, EventoPagoExterno, PagoExterno, SolicitudGasto
from gastos.services import decide_expense, obtener_base_imponible_atp
from gestion.forms_historicos import MesIPCForm
from tests.soporte_gastos import asegurar_centro_costo_activo

REPO_ROOT = Path(__file__).resolve().parents[2]
IMPORTE_JS = REPO_ROOT / "static" / "js" / "importe_monetario.js"
SOLICITUD_IMPORTE_JS = REPO_ROOT / "static" / "gastos" / "js" / "solicitud_importe.js"
PAGO_EXTERNO_JS = REPO_ROOT / "static" / "gastos" / "js" / "pago_externo.js"
JS_TEST_SUITE = REPO_ROOT / "tests" / "gastos" / "js" / "test_importe_monetario.mjs"


def _node_path() -> str | None:
    return shutil.which("node")


# ---------------------------------------------------------------------------
# 1. Ejecución real del componente JS y paridad exacta con Django (sin BD)
# ---------------------------------------------------------------------------


def test_suite_js_importe_monetario_pasa_con_node() -> None:
    """Ejecuta la suite real de Node sobre static/js/importe_monetario.js y pago_externo.js."""
    node = _node_path()
    if node is None:
        pytest.skip("Node.js no está disponible en este entorno.")

    resultado = subprocess.run(
        [node, "--test", str(JS_TEST_SUITE)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert resultado.returncode == 0, (
        f"Falló la suite JS de importe_monetario:\nSTDOUT:\n{resultado.stdout}\n"
        f"STDERR:\n{resultado.stderr}"
    )


def test_paridad_exacta_salida_js_contra_django_sin_bd() -> None:
    """El importe producido por el JS real coincide exactamente con lo que interpreta Django."""
    node = _node_path()
    if node is None:
        pytest.skip("Node.js no está disponible en este entorno.")

    script_paridad = r"""
const path = require("path");
const api = require(path.resolve(process.argv[1]));

function simularCampo(valorInicial, opciones = {}) {
  const listeners = { capture: new Map(), bubble: new Map() };
  const formListeners = { capture: new Map(), bubble: new Map() };
  const makeDispatch = (map) => (ev) => {
    for (const fn of [...(map.capture.get(ev.type) || [])]) fn(ev);
    for (const fn of [...(map.bubble.get(ev.type) || [])]) fn(ev);
  };
  const form = {
    addEventListener: (t, fn, cap = false) => {
      const b = cap ? formListeners.capture : formListeners.bubble;
      if (!b.has(t)) b.set(t, []);
      b.get(t).push(fn);
    },
    removeEventListener: () => {},
    dispatchEvent: makeDispatch(formListeners),
  };
  const input = {
    value: valorInicial,
    dataset: { importeMonetario: "true" },
    form,
    selectionStart: valorInicial.length,
    selectionEnd: valorInicial.length,
    setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; },
    addEventListener: (t, fn, cap = false) => {
      const b = cap ? listeners.capture : listeners.bubble;
      if (!b.has(t)) b.set(t, []);
      b.get(t).push(fn);
    },
    removeEventListener: () => {},
    dispatchEvent: makeDispatch(listeners),
  };
  const ctrl = api.vincularCampoImporte(input, opciones);
  const ev = (type, extra = {}) => ({
    type, defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
    ...extra,
  });
  return {
    input, form, ctrl,
    type(txt) {
      for (const ch of txt) {
        const s = input.selectionStart, e = input.selectionEnd;
        const bi = ev("beforeinput", { inputType: "insertText", data: ch });
        input.dispatchEvent(bi);
        if (bi.defaultPrevented) continue;
        input.value = input.value.slice(0, s) + ch + input.value.slice(e);
        input.setSelectionRange(s + 1, s + 1);
        input.dispatchEvent(ev("input", { inputType: "insertText", data: ch }));
      }
    },
    backspace() {
      const s = input.selectionStart, e = input.selectionEnd;
      const kd = ev("keydown", { key: "Backspace" });
      input.dispatchEvent(kd);
      if (kd.defaultPrevented) return;
      const bi = ev("beforeinput", { inputType: "deleteContentBackward", data: null });
      input.dispatchEvent(bi);
      if (bi.defaultPrevented) return;
      if (s !== e) {
        input.value = input.value.slice(0, s) + input.value.slice(e);
        input.setSelectionRange(s, s);
      } else if (s > 0) {
        input.value = input.value.slice(0, s - 1) + input.value.slice(s);
        input.setSelectionRange(s - 1, s - 1);
      }
      input.dispatchEvent(ev("input", { inputType: "deleteContentBackward", data: null }));
    },
    paste(txt) {
      const p = ev("paste", { clipboardData: { getData: () => txt } });
      input.dispatchEvent(p);
      if (!p.defaultPrevented) {
        const s = input.selectionStart, e = input.selectionEnd;
        input.value = input.value.slice(0, s) + txt + input.value.slice(e);
        input.setSelectionRange(s + txt.length, s + txt.length);
        input.dispatchEvent(ev("input", { inputType: "insertFromPaste", data: txt }));
      }
    },
    blur() { input.dispatchEvent(ev("blur")); },
    submit() { form.dispatchEvent(ev("submit")); },
  };
}

const salidas = {};

// 1. Caso original: 100000 -> blur -> insertar 0 antes del punto -> blur
const c1 = simularCampo("");
c1.type("100000"); c1.blur();
c1.input.setSelectionRange(3, 3); c1.type("0"); c1.blur();
salidas.caso_original = c1.input.value;

// 2. 100.000,75 -> insertar 0 -> conservar centavos
const c2 = simularCampo("100.000,75");
c2.input.setSelectionRange(3, 3); c2.type("0"); c2.submit();
salidas.conserva_centavos = c2.input.value;

// 3. 1234 tipeado -> Enter sin blur
const c3 = simularCampo("");
c3.type("1234"); c3.submit();
salidas.mil_tipeado_enter = c3.input.value;

// 4. 1.234 pegado -> Enter sin blur (ambiguo, sin tocar)
const c4 = simularCampo("");
c4.paste("1.234"); c4.submit();
salidas.mil_pegado_ambiguo = c4.input.value;

// 5. Pegados válidos estándar y es-AR
for (const [k, raw] of [
  ["paste_entero", "1000000"],
  ["paste_ar_dec", "1000000,50"],
  ["paste_ar_miles", "1.000.000,50"],
  ["paste_en_dec", "1000000.50"],
  ["paste_en_miles", "1,000,000.50"],
  ["paste_prefijo", "$ 1.000.000,50"],
]) {
  const c = simularCampo("");
  c.paste(raw); c.submit();
  salidas[k] = c.input.value;
}

// 6. Pegados inválidos / ambiguos
for (const [k, raw] of [
  ["inv_coma_3", "12,345"],
  ["inv_puntos", "1.2.3"],
  ["inv_neg", "-100"],
  ["inv_max", "10000000000"],
]) {
  const c = simularCampo("");
  c.paste(raw); c.submit();
  salidas[k] = c.input.value;
}

// 7. Cero en campo permitido (retención / base ATP)
const c7 = simularCampo("", { permitirCero: true });
c7.type("0"); c7.submit();
salidas.cero_permitido = c7.input.value;

// 8. B1 y B3: escritura progresiva con punto decimal, formato argentino manual y exceso
for (const [k, raw] of [
  ["b1_punto_1", "1234.56"],
  ["b1_punto_2", "1234567.89"],
  ["b1_punto_3", "1234567890.12"],
  ["b3_ar_1", "1.234,56"],
  ["b3_ar_2", "1.234.567,89"],
  ["b3_en_1", "1,234.56"],
  ["b1_exceso_1", "1234.567"],
  ["b1_exceso_2", "1234567.891"],
  ["b3_exceso_coma", "1234,567"],
  ["b3_exceso_ar_1", "1.234,567"],
  ["b3_exceso_ar_2", "12.345,678"],
  ["b3_exceso_ar_3", "1.234.567,891"],
  ["b3_mixto_1", "1.234.56"],
  ["b3_mixto_2", "1.23,45"],
  ["b1_escrito_1_234", "1.234"],
]) {
  const cBlur = simularCampo("");
  cBlur.type(raw); cBlur.blur();
  salidas[k] = cBlur.input.value;

  const cEnter = simularCampo("");
  cEnter.type(raw); cEnter.submit();
  salidas[k + "_enter"] = cEnter.input.value;
}

// 9. B2: seleccionar exclusivamente el separador '.' y borrarlo conserva 12.345,67
const c9 = simularCampo("12.345,67");
c9.input.setSelectionRange(2, 3);
c9.backspace();
c9.submit();
salidas.b2_borrar_separador = c9.input.value;

console.log(JSON.stringify(salidas));
"""
    proc = subprocess.run(
        [node, "-e", script_paridad, str(IMPORTE_JS)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    salidas = json.loads(proc.stdout)

    campo_positivo = MontoMonetarioField(max_digits=12, decimal_places=2)

    # Todos los válidos enviados por JS deben parsear al Decimal exacto en Django
    esperados_validos = {
        "caso_original": Decimal("1000000.00"),
        "conserva_centavos": Decimal("1000000.75"),
        "mil_tipeado_enter": Decimal("1234.00"),
        "paste_entero": Decimal("1000000.00"),
        "paste_ar_dec": Decimal("1000000.50"),
        "paste_ar_miles": Decimal("1000000.50"),
        "paste_en_dec": Decimal("1000000.50"),
        "paste_en_miles": Decimal("1000000.50"),
        "paste_prefijo": Decimal("1000000.50"),
        "b1_punto_1": Decimal("1234.56"),
        "b1_punto_1_enter": Decimal("1234.56"),
        "b1_punto_2": Decimal("1234567.89"),
        "b1_punto_2_enter": Decimal("1234567.89"),
        "b1_punto_3": Decimal("1234567890.12"),
        "b1_punto_3_enter": Decimal("1234567890.12"),
        "b3_ar_1": Decimal("1234.56"),
        "b3_ar_1_enter": Decimal("1234.56"),
        "b3_ar_2": Decimal("1234567.89"),
        "b3_ar_2_enter": Decimal("1234567.89"),
        "b3_en_1": Decimal("1234.56"),
        "b3_en_1_enter": Decimal("1234.56"),
        "b2_borrar_separador": Decimal("12345.67"),
    }
    for clave, decimal_esperado in esperados_validos.items():
        valor_enviado = salidas[clave]
        assert campo_positivo.clean(valor_enviado) == decimal_esperado, (
            f"Divergencia en {clave}: JS envió {valor_enviado!r}"
        )
        assert Decimal(normalizar_importe_monetario(valor_enviado)) == decimal_esperado

    # Cero permitido en ParametrosATPForm
    form_atp_cero = ParametrosATPForm(data={"base_imponible_atp": salidas["cero_permitido"]})
    assert form_atp_cero.is_valid()
    assert form_atp_cero.cleaned_data["base_imponible_atp"] == Decimal("0.00")

    # Todos los ambiguos/inválidos/exceso deben llegar intactos y ser rechazados por Django
    for clave in (
        "mil_pegado_ambiguo",
        "inv_coma_3",
        "inv_puntos",
        "inv_max",
        "b1_exceso_1",
        "b1_exceso_1_enter",
        "b1_exceso_2",
        "b1_exceso_2_enter",
        "b3_exceso_coma",
        "b3_exceso_coma_enter",
        "b3_exceso_ar_1",
        "b3_exceso_ar_1_enter",
        "b3_exceso_ar_2",
        "b3_exceso_ar_2_enter",
        "b3_exceso_ar_3",
        "b3_exceso_ar_3_enter",
        "b3_mixto_1",
        "b3_mixto_1_enter",
        "b3_mixto_2",
        "b3_mixto_2_enter",
        "b1_escrito_1_234",
        "b1_escrito_1_234_enter",
    ):
        with pytest.raises(ValidationError):
            campo_positivo.clean(salidas[clave])

    # Negativo llega intacto y es rechazado por min_value en ParametrosATPForm
    form_atp_neg = ParametrosATPForm(data={"base_imponible_atp": salidas["inv_neg"]})
    assert not form_atp_neg.is_valid()
    assert "base_imponible_atp" in form_atp_neg.errors


# ---------------------------------------------------------------------------
# 2. Activación explícita, exclusión de no monetarios y seguridad JS (sin BD)
# ---------------------------------------------------------------------------


def test_activacion_explicita_solo_en_campos_monetarios_de_gastos() -> None:
    """Los campos monetarios de Gastos activan el componente; porcentajes/índices/enteros no."""
    # Campos monetarios incluidos
    for campo, permitir_cero in (
        (SolicitudGastoForm.base_fields["monto_estimado"], False),
        (CorregirSolicitudGastoForm.base_fields["monto_estimado"], False),
        (PagoExternoForm.base_fields["monto_bruto"], False),
        (PagoExternoForm.base_fields["monto_retencion_atp"], True),
        (RectificacionPagoForm.base_fields["monto_bruto"], False),
        (RectificacionPagoForm.base_fields["monto_retencion_atp"], True),
        (ParametrosATPForm.base_fields["base_imponible_atp"], True),
    ):
        attrs = campo.widget.attrs
        assert attrs.get("data-importe-monetario") == "true"
        assert attrs.get("inputmode") == "decimal"
        assert attrs.get("autocomplete") == "off"
        if permitir_cero:
            assert attrs.get("data-importe-permitir-cero") == "true"
        else:
            assert attrs.get("data-importe-permitir-cero") != "true"

    # Campos NO monetarios explícitamente excluidos
    assert "data-importe-monetario" not in (
        LimiteMoraGastosForm.base_fields["max_tramites_vencidos"].widget.attrs
    )
    assert "data-importe-monetario" not in (
        MesIPCForm.base_fields["variacion_mensual_pct"].widget.attrs
    )
    assert "data-importe-monetario" not in MesIPCForm.base_fields["indice_nivel"].widget.attrs

    pago_html = (REPO_ROOT / "templates" / "gastos" / "pago_form.html").read_text(encoding="utf-8")
    assert 'id="rp-base"' in pago_html and 'data-importe-monetario="true"' in pago_html
    # rp-rate (porcentaje %) no debe activar el formateador monetario
    for linea in pago_html.splitlines():
        if 'id="rp-rate"' in linea:
            assert "data-importe-monetario" not in linea


def test_scripts_monetarios_sin_innerhtml_y_sin_script_inline_duplicado() -> None:
    """Verifica higiene de seguridad (sin innerHTML) y ausencia de algoritmo duplicado inline."""
    for ruta in (IMPORTE_JS, SOLICITUD_IMPORTE_JS, PAGO_EXTERNO_JS):
        contenido = ruta.read_text(encoding="utf-8")
        assert "innerHTML" not in contenido, f"Se detectó innerHTML en {ruta.name}"
        assert "insertAdjacentHTML" not in contenido

    corregir_html = (
        REPO_ROOT / "templates" / "gastos" / "solicitud_corregir_form.html"
    ).read_text(encoding="utf-8")
    assert "js/importe_monetario.js" in corregir_html
    assert "gastos/js/solicitud_importe.js" in corregir_html
    assert "function esMontoValido" not in corregir_html


@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        ("95.000,00", Decimal("95000.00")),
        ("1.000.000,75", Decimal("1000000.75")),
        ("95000.00", Decimal("95000.00")),
        ("0,00", Decimal("0.00")),
        ("9.999.999.999,99", Decimal("9999999999.99")),
    ],
)
def test_parametros_atp_form_acepta_formatos_monetarios_coherentes(
    entrada: str, esperado: Decimal
) -> None:
    form = ParametrosATPForm(data={"base_imponible_atp": entrada})
    assert form.is_valid(), form.errors
    assert form.cleaned_data["base_imponible_atp"] == esperado


@pytest.mark.parametrize(
    "entrada",
    ["1.234", "1,234", "12,345", "1.2.3", "-100", "100,555", "10.000.000.000,00", "abc"],
)
def test_parametros_atp_form_rechaza_ambiguos_invalidos_y_fuera_de_rango(entrada: str) -> None:
    form = ParametrosATPForm(data={"base_imponible_atp": entrada})
    assert not form.is_valid()
    assert "base_imponible_atp" in form.errors


def test_rectificacion_y_pago_form_preservan_contrato_normalizar_importe_sin_bd() -> None:
    """RectificacionPagoForm y PagoExternoForm normalizan es-AR y dejan ambiguos intactos."""
    form_rect = RectificacionPagoForm(
        data={
            "version_esperada": "1",
            "motivo": "Ajuste por monto correcto",
            "fecha_pago": "2026-12-16",
            "monto_bruto": "1.000.000,75",
            "monto_retencion_atp": "35.000,00",
        }
    )
    assert form_rect.is_valid(), form_rect.errors
    assert form_rect.cleaned_data["monto_bruto"] == "1000000.75"
    assert form_rect.cleaned_data["monto_retencion_atp"] == "35000.00"

    # Un valor ambiguo se preserva sin reinterpretar para que C03 lo rechace
    assert normalizar_importe_monetario("1.234") == "1.234"
    assert normalizar_importe_monetario("1000.000,00") == "1000.000,00"


# ---------------------------------------------------------------------------
# 3. Integración HTTP end-to-end (ejecutada en GitHub Actions con PostgreSQL 17)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_alta_gasto_http_acepta_importe_editado_y_rechaza_ambiguo_conservando_entrada(
    create_actor: Any,
    csrf_auth_client: Any,
) -> None:
    """Con o sin JS, el alta acepta '1.000.000,75' y rechaza '1.234' conservando el valor."""
    user, actor = create_actor(
        "sol_importe_g16", ["gastos.presentar", "gastos.consultar_propias"]
    )
    centro = asegurar_centro_costo_activo()
    client, token = csrf_auth_client(user, actor)
    url = reverse("gastos:presentar")

    resp_get = client.get(url)
    assert resp_get.status_code == 200
    html_get = resp_get.content.decode("utf-8")
    assert "js/importe_monetario.js" in html_get
    assert 'data-importe-monetario="true"' in html_get

    # Envío ambiguo (como si se pegara "1.234" sin JS o sin corregirlo) -> 400 y conserva valor
    resp_err = client.post(
        url,
        {
            "csrfmiddlewaretoken": token,
            "concepto": "Equipamiento laboratorio",
            "monto_estimado": "1.234",
            "tipo_flujo": "COMPRA_DIRECTA",
            "centro_costo": str(centro.pk),
        },
    )
    assert resp_err.status_code == 400
    assert "monto_estimado" in resp_err.context["form"].errors
    assert 'value="1.234"' in resp_err.content.decode("utf-8")
    assert SolicitudGasto.objects.count() == 0

    # Envío válido resultante de editar 100.000,75 -> 1.000.000,75
    resp_ok = client.post(
        url,
        {
            "csrfmiddlewaretoken": token,
            "concepto": "Equipamiento laboratorio",
            "monto_estimado": "1.000.000,75",
            "tipo_flujo": "COMPRA_DIRECTA",
            "centro_costo": str(centro.pk),
        },
    )
    assert resp_ok.status_code == 302
    solicitud = SolicitudGasto.objects.get()
    assert solicitud.monto_estimado == Decimal("1000000.75")


@pytest.mark.django_db
def test_correccion_gasto_http_usa_componente_compartido_y_valida_importes(
    create_actor: Any,
    csrf_auth_client: Any,
    solicitud_factory: Any,
) -> None:
    """La corrección usa importe_monetario.js sin script inline duplicado y valida ARS."""
    titular, actor_titular = create_actor(
        "titular_corr_g16", ["gastos.presentar", "gastos.consultar_propias"]
    )
    _op_user, actor_op = create_actor(
        "operador_corr_g16", ["gastos.decidir", "gastos.consultar_todas"]
    )
    solicitud = solicitud_factory(
        estado=EstadoSolicitud.PRESENTADA, solicitante=titular, monto="100000.00"
    )
    decide_expense(
        actor=actor_op,
        solicitud_id=solicitud.pk,
        action="observar",
        expected_version=solicitud.version,
        motivo="Revisar importe estimado",
    )
    solicitud.refresh_from_db()

    client, token = csrf_auth_client(titular, actor_titular)
    url = reverse("gastos:corregir", kwargs={"pk": solicitud.pk})

    resp_get = client.get(url)
    assert resp_get.status_code == 200
    html_get = resp_get.content.decode("utf-8")
    assert "js/importe_monetario.js" in html_get
    assert "gastos/js/solicitud_importe.js" in html_get
    assert 'data-importe-monetario="true"' in html_get
    assert 'data-importe-inline-error="monto-inline-error"' in html_get
    assert "function esMontoValido" not in html_get
    assert 'value="100.000,00"' in html_get

    resp_err = client.post(
        url,
        {
            "csrfmiddlewaretoken": token,
            "version": str(solicitud.version),
            "concepto": solicitud.concepto,
            "monto_estimado": "1.234",
        },
    )
    assert resp_err.status_code == 400
    assert "monto_estimado" in resp_err.context["form"].errors
    assert 'value="1.234"' in resp_err.content.decode("utf-8")

    resp_ok = client.post(
        url,
        {
            "csrfmiddlewaretoken": token,
            "version": str(solicitud.version),
            "concepto": solicitud.concepto,
            "monto_estimado": "1.000.000,00",
        },
    )
    assert resp_ok.status_code == 302
    solicitud.refresh_from_db()
    assert solicitud.monto_estimado == Decimal("1000000.00")


@pytest.mark.django_db
def test_catalogos_atp_http_muestra_formato_ar_y_acepta_edicion_ar(
    create_actor: Any,
    csrf_auth_client: Any,
) -> None:
    """La sección ATP en catálogos carga importe_monetario.js y guarda importes en formato ARS."""
    user, actor = create_actor("op_atp_g16", ["gastos.decidir", "gastos.consultar_todas"])
    client, token = csrf_auth_client(user, actor)
    url = reverse("gastos:gestion_catalogos")

    resp_get = client.get(url, {"seccion": "atp"})
    assert resp_get.status_code == 200
    html_get = resp_get.content.decode("utf-8")
    assert "js/importe_monetario.js" in html_get
    assert 'data-importe-monetario="true"' in html_get
    assert 'value="90.000,00"' in html_get

    resp_post = client.post(
        url,
        {
            "csrfmiddlewaretoken": token,
            "action": "actualizar_atp",
            "next": f"{url}?seccion=atp",
            "base_imponible_atp": "1.000.000,50",
        },
    )
    assert resp_post.status_code == 302
    assert obtener_base_imponible_atp() == Decimal("1000000.50")


@pytest.mark.django_db
def test_pago_y_rectificacion_http_cargan_componente_monetario_compartido(
    actor_factory: Any,
    monkeypatch: Any,
    auth_client: Any,
    solicitud_factory: Any,
    fake_document_provider: Any,
    capacidad_registrar_pago: Any,
    settings: Any,
) -> None:
    """Las vistas de pago externo y rectificación incluyen importe_monetario.js y atributos."""
    from gastos.contracts import OpcionDocumental

    user, actor = actor_factory(
        (
            "gastos.consultar_todas",
            "gastos.registrar_pago",
            "documentos.ver_metadatos",
            "documentos.consultar_metadatos",
            "documentos.incorporar",
        )
    )
    monkeypatch.setattr("gastos.views_comunes.resolve_actor", lambda request: actor)
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(
        opciones=[
            OpcionDocumental(
                referencia_documental="doc-1",
                tipo_documento="factura",
                etiqueta="Factura sintética",
            )
        ]
    )
    solicitud = solicitud_factory(
        estado=EstadoSolicitud.ACEPTADA,
        solicitante=user,
        monto="100000.00",
    )
    client = auth_client(user, actor)

    resp_pago = client.get(reverse("gastos:pagar", kwargs={"pk": solicitud.pk}))
    assert resp_pago.status_code == 200
    html_pago = resp_pago.content.decode("utf-8")
    assert "js/importe_monetario.js" in html_pago
    assert 'data-importe-monetario="true"' in html_pago

    pago = PagoExterno.objects.create(
        solicitud=solicitud,
        importe=Decimal("100000.00"),
        monto_bruto=Decimal("100000.00"),
        monto_retencion_atp=Decimal("0.00"),
        fecha_pago=date(2026, 12, 16),
        referencia_externa="REF-1",
        referencia_documental="doc-1",
        huella_idempotencia="a" * 64,
    )
    EventoPagoExterno.objects.create(pago=pago, actor=user)
    resp_rect = client.get(reverse("gastos:pago_rectificar", kwargs={"pk": solicitud.pk}))
    assert resp_rect.status_code == 200
    html_rect = resp_rect.content.decode("utf-8")
    assert "js/importe_monetario.js" in html_rect
    assert 'data-importe-monetario="true"' in html_rect
