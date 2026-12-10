"""Pruebas del Bloque 2A: tema dinámico, WCAG AA, portada, acceso local y voseo."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from identidad.forms_invitaciones import AceptarInvitacionForm
from identidad.models import CuentaLocal
from identidad.tokens_local import token_recuperacion_local
from tests.soporte_identidad import activar_identidad_local


def _rel_lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    rgb = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(fg: str, bg: str) -> float:
    l1, l2 = _rel_lum(fg), _rel_lum(bg)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


@pytest.mark.parametrize(
    "vista",
    ["portada", "cuentas:login", "cuentas:registro"],
)
def test_tema_publico_incluye_pila_de_tres_iconos_lucide(
    client: Client, settings: Any, vista: str
) -> None:
    """Portada, acceso y registro incluyen los tres íconos dinámicos de tema."""
    activar_identidad_local(settings)

    response = client.get(reverse(vista))

    assert response.status_code == 200
    html = response.content.decode("utf-8")
    assert html.count("data-theme-panel hidden") == 1
    assert 'class="theme-icon-stack"' in html
    for clase in ("theme-icon--light", "theme-icon--dark", "theme-icon--system"):
        assert clase in html
    assert html.count('stroke-width="1.75"') >= 3
    assert "/static/js/tema.js" in html
    assert "/static/css/tema.css" in html


@pytest.mark.django_db
def test_login_local_extiende_base_con_marca_institucional_y_preserva_csrf_y_next(
    client: Client, settings: Any
) -> None:
    """/cuentas/acceso/ usa la tarjeta institucional, selector de tema, CSRF y campo next."""
    activar_identidad_local(settings)
    destino = "/gastos/"

    url = reverse("cuentas:login")
    response = client.get(f"{url}?next={destino}")

    assert response.status_code == 200
    html = response.content.decode("utf-8")
    assert "/static/css/tokens.css" in html
    assert "/static/css/base.css" in html
    assert "/static/identidad/cuentas.css" in html
    clases_div = re.findall(r'<div\b[^>]*?\sclass="([^"]*)"', html)
    assert any("cuentas-container" in clases.split() for clases in clases_div)
    assert 'class="cuentas-card"' in html
    assert 'class="brand-lockup-full"' in html
    assert f'href="{reverse("portada")}" class="app-brand"' in html
    assert "data-theme-panel hidden" in html
    assert "Ingresar a Cooperadora" in html
    assert "novalidate" in html
    assert 'name="csrfmiddlewaretoken"' in html
    assert f'name="next" value="{destino}"' in html
    assert ">Iniciar sesión</button>" in html
    assert f'href="{reverse("cuentas:registro")}">Solicitar cuenta</a>' in html
    assert f'href="{reverse("cuentas:recuperar")}">Olvidé mi contraseña</a>' in html

    # Credenciales inválidas renderizan .form-error-summary accesible
    err_resp = client.post(
        url,
        {
            "username": "usuario.inexistente.2a@example.invalid",
            "password": "clave-invalida-2a",
            "next": destino,
        },
    )
    assert err_resp.status_code == 200
    err_html = err_resp.content.decode("utf-8")
    assert 'class="form-error-summary"' in err_html
    assert "Revisá los datos indicados." in err_html


@pytest.mark.django_db
def test_voseo_en_cambio_clave_reset_e_invitacion(client: Client, settings: Any) -> None:
    """/cuentas/clave/, recuperación e invitación usan voseo argentino sin textos formales."""
    settings.LOCAL_IDENTITY_ENABLED = True
    user_model = get_user_model()
    user = user_model.objects.create_user(
        username="local_voseo_2a",
        email="voseo.2a@example.invalid",
        password="ClaveInicialValida2026!",
    )
    CuentaLocal.objects.create(
        user=user,
        email="voseo.2a@example.invalid",
        nombre_completo="Persona Sintética Voseo",
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=datetime(2026, 11, 20, tzinfo=UTC),
    )

    client.force_login(user)
    resp = client.get(reverse("cuentas:cambiar_clave"))

    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert (
        "Usá al menos 8 caracteres y evitá incluir datos personales, "
        "claves comunes o solo números."
        in html
    )
    assert "Repetí la misma contraseña para confirmarla." in html
    assert "Su contraseña" not in html
    assert "Introduzca" not in html

    # AceptarInvitacionForm también unifica el voseo
    form_inv = AceptarInvitacionForm(user=user)
    assert "solo números" in str(form_inv.fields["new_password1"].help_text)
    assert "Usá al menos 8 caracteres" in str(form_inv.fields["new_password1"].help_text)
    assert "Repetí la misma contraseña" in str(form_inv.fields["new_password2"].help_text)
    assert "Su contraseña" not in str(form_inv.fields["new_password1"].help_text)
    assert "Introduzca" not in str(form_inv.fields["new_password2"].help_text)

    # LocalPasswordResetConfirmView también unifica el voseo
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = token_recuperacion_local.make_token(user)
    anon_client = Client()
    reset_url = reverse("cuentas:reset_confirm", kwargs={"uidb64": uidb64, "token": token})
    resp_reset = anon_client.get(reset_url, follow=True)
    assert resp_reset.status_code == 200
    reset_html = resp_reset.content.decode("utf-8")
    assert "Usá al menos 8 caracteres" in reset_html
    assert "Repetí la misma contraseña para confirmarla." in reset_html
    assert "Su contraseña" not in reset_html
    assert "Introduzca" not in reset_html


def test_fixes_css_wcag_ergonomia_y_higiene_local() -> None:
    """Comprueba UX-07, UX-08, UX-14, P2, select option, .form-error-summary y cero :root."""
    static_root = Path(settings.BASE_DIR) / "static"

    # UX-07: --ink-subtle cumple WCAG AA >= 4.5:1 en claro y oscuro
    tokens_css = (static_root / "css" / "tokens.css").read_text(encoding="utf-8")
    subtle_values = re.findall(r"--ink-subtle:\s*(#[0-9a-fA-F]{6})\s*;", tokens_css)
    assert len(subtle_values) == 4
    light_subtle = subtle_values[0]
    dark_subtle = subtle_values[1]
    assert subtle_values[2] == dark_subtle
    assert subtle_values[3] == light_subtle
    for bg_light in ("#ffffff", "#fbfbfa", "#f7f7f5", "#f2f2ef", "#ecece7"):
        assert _contrast_ratio(light_subtle, bg_light) >= 4.5, (light_subtle, bg_light)
    for bg_dark in ("#0f1115", "#14171d", "#181c24", "#1e232d", "#232936"):
        assert _contrast_ratio(dark_subtle, bg_dark) >= 4.5, (dark_subtle, bg_dark)

    # select option global en tokens.css
    assert "select option," in tokens_css
    assert "select optgroup" in tokens_css

    # UX-08: ayuda_contextual.css usa --brand-link (no --brand-primary)
    ayuda_css = (static_root / "css" / "ayuda_contextual.css").read_text(encoding="utf-8")
    popover_rule = re.search(
        r"\.ayuda-contextual:has\(\.ayuda-contextual-globo:popover-open\)\s*>\s*"
        r"\.ayuda-contextual-boton\s*\{[^}]*\}",
        ayuda_css,
        re.S,
    )
    assert popover_rule is not None
    assert "var(--brand-link)" in popover_rule.group(0)
    assert "var(--brand-primary)" not in popover_rule.group(0)

    # UX-14: gestion.css usa background-color (no shorthand background) en select:disabled
    gestion_css = (static_root / "gestion" / "gestion.css").read_text(encoding="utf-8")
    disabled_rule = re.search(
        r"\.gestion-card\s+input:disabled,\s*\.gestion-card\s+select:disabled\s*\{[^}]*\}",
        gestion_css,
        re.S,
    )
    assert disabled_rule is not None
    assert "background-color: var(--bg-surface-muted);" in disabled_rule.group(0)
    assert not re.search(r"(?<![-\w])background\s*:", disabled_rule.group(0))

    # P2 táctil y .form-error-summary moderno en base.css
    base_css = (static_root / "css" / "base.css").read_text(encoding="utf-8")
    assert "border-left: 3px solid var(--st-danger-dot);" in base_css
    assert "list-style: none;" in base_css
    # DM-1: enlaces dentro de .form-error-summary acotados a :not(.btn):not(.button)
    assert (
        re.search(r"\.form-error-summary\s+a(?![:\w-]*:not\(\.btn\):not\(\.button\))", base_css)
        is None
    )
    assert ".form-error-summary a:not(.btn):not(.button)" in base_css
    assert ".form-error-summary a:not(.btn):not(.button)::before" in base_css
    assert ".form-error-summary a:not(.btn):not(.button):hover" in base_css
    assert ".form-error-summary a:not(.btn):not(.button):focus-visible" in base_css
    assert ".form-error-summary > .btn," in base_css
    assert ".form-error-summary > .button" in base_css
    assert re.search(
        r"\.form-error-summary\s+\.errorlist\s*\{\s*font-size:\s*inherit;\s*\}",
        base_css,
    )
    tactil_block = re.search(
        r"@media\s*\(max-width:\s*959px\),\s*\(pointer:\s*coarse\)\s*\{[^}]*"
        r"\.gestion-extra-field\s+select\s*\{[^}]*\}[^}]*"
        r"\.gestion-extra-field\s*>\s*div\s*>\s*div\s*\{[^}]*\}[^}]*"
        r"\.gestion-respuestas-summary\s*\{[^}]*\}\s*\}",
        base_css,
        re.S,
    )
    assert tactil_block is not None

    # Reglas duplicadas retiradas de gastos
    for rel in (
        "gastos/css/solicitud_form.css",
        "gastos/css/pago_externo.css",
    ):
        gastos_css = (static_root / rel).read_text(encoding="utf-8")
        assert ".form-error-summary" not in gastos_css, rel

    detail_css = (static_root / "gastos" / "css" / "solicitud_detail.css").read_text(
        encoding="utf-8"
    )
    assert ".solicitud-detalle .form-error-summary {" not in detail_css

    # Higiene CSS: cero :root y cero !important en hojas locales tocadas
    hojas_locales = (
        "identidad/portada.css",
        "gestion/gestion.css",
        "css/ayuda_contextual.css",
        "gastos/css/solicitud_form.css",
        "gastos/css/solicitud_detail.css",
        "gastos/css/pago_externo.css",
    )
    for rel in hojas_locales:
        contenido = (static_root / rel).read_text(encoding="utf-8")
        sin_comentarios = re.sub(r"/\*.*?\*/", "", contenido, flags=re.S)
        assert ":root" not in sin_comentarios, rel
        assert "!important" not in sin_comentarios, rel

    # Cero !important en tema.css y base.css
    for rel in ("css/tema.css", "css/base.css"):
        contenido = (static_root / rel).read_text(encoding="utf-8")
        sin_comentarios = re.sub(r"/\*.*?\*/", "", contenido, flags=re.S)
        assert "!important" not in sin_comentarios, rel
