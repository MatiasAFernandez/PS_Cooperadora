"""Verificación de correos HTML institucionales UTN FRRe en Cuentas Locales."""

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from identidad.cuentas import enviar_verificacion
from identidad.invitaciones import crear_cuenta_invitada, enviar_invitacion
from identidad.models import CuentaLocal
from identidad.services import actor_para_usuario


@pytest.mark.django_db
def test_correos_cuentas_locales_incluyen_html_utn_sin_nombre_repo(settings):
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.LOCAL_PUBLIC_BASE_URL = "https://cooperadora.example.invalid"

    user_model = get_user_model()
    now = timezone.now()
    g_admin, _ = Group.objects.get_or_create(name="local_administracion")
    admin_user = user_model.objects.create_user(
        username="admin_mail_test", email="admin.mail@example.invalid"
    )
    admin_user.groups.add(g_admin)
    CuentaLocal.objects.create(
        user=admin_user,
        email=admin_user.email,
        nombre_completo="Admin Correo",
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=now,
    )

    # 1. Verificación de correo
    user_verif = user_model.objects.create_user(
        username="sol_verif_test", email="sol.verif@example.invalid"
    )
    cuenta_verif = CuentaLocal.objects.create(
        user=user_verif,
        email=user_verif.email,
        nombre_completo="Lucía Verificación",
        estado=CuentaLocal.Estado.PENDIENTE,
    )
    mail.outbox.clear()
    assert enviar_verificacion(cuenta_verif, base_url="https://cooperadora.example.invalid")
    assert len(mail.outbox) == 1
    msg_verif = mail.outbox[0]
    assert msg_verif.subject == (
        "[SysCoop · Cooperadora UTN FRRe] Verificación de correo electrónico"
    )
    assert "PS_Cooperadora" not in msg_verif.body
    assert "PS Cooperadora" not in msg_verif.body
    assert len(msg_verif.alternatives) == 1
    html_verif, mime_verif = msg_verif.alternatives[0]
    assert mime_verif == "text/html"
    assert "#263251" in html_verif
    assert "Asociación Cooperadora" in html_verif
    assert "Facultad Regional Resistencia" in html_verif
    assert "PS_Cooperadora" not in html_verif

    # 2. Invitación administrativa
    mail.outbox.clear()
    cuenta_inv = crear_cuenta_invitada(
        actor=actor_para_usuario(admin_user),
        nombre="Carlos Invitado",
        email="carlos.inv@example.invalid",
    )
    assert enviar_invitacion(cuenta_inv, base_url="https://cooperadora.example.invalid")
    assert len(mail.outbox) == 1
    msg_inv = mail.outbox[0]
    assert msg_inv.subject == "[SysCoop · Cooperadora UTN FRRe] Invitación para activar tu cuenta"
    assert len(msg_inv.alternatives) == 1
    html_inv, mime_inv = msg_inv.alternatives[0]
    assert mime_inv == "text/html"
    assert "#263251" in html_inv
    assert "Asociación Cooperadora" in html_inv
    assert "PS_Cooperadora" not in html_inv

    # 3. Restablecimiento de contraseña
    user_reset = user_model.objects.create_user(
        username="sol_reset_test", email="sol.reset@example.invalid", password="ClaveInicial!2026"
    )
    CuentaLocal.objects.create(
        user=user_reset,
        email=user_reset.email,
        nombre_completo="Sofía Reset",
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=now,
    )
    mail.outbox.clear()
    resp = Client().post(reverse("cuentas:recuperar"), {"email": user_reset.email})
    assert resp.status_code == 302
    assert len(mail.outbox) == 1
    msg_reset = mail.outbox[0]
    assert msg_reset.subject == "[SysCoop · Cooperadora UTN FRRe] Restablecer contraseña"
    assert "PS Cooperadora" not in msg_reset.body
    assert len(msg_reset.alternatives) == 1
    html_reset, mime_reset = msg_reset.alternatives[0]
    assert mime_reset == "text/html"
    assert "#263251" in html_reset
    assert "Asociación Cooperadora" in html_reset
    assert "PS Cooperadora" not in html_reset
