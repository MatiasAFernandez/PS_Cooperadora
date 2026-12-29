"""Verificación integral de la identidad de marca SysCoop (Issue #335 · Ola 1)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core import mail
from django.template.loader import render_to_string
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from reportlab import rl_config

import cooperadora.urls  # noqa: F401
from avisos.correo import _construir_mensaje
from facturacion.exportacion import generar_pdf
from facturacion.models import (
    EstadoEventoPublico,
    EventoPublicoFacturacion,
    ModoImporteEvento,
)
from gastos.models import EstadoSolicitud, SolicitudGasto
from identidad.cuentas import enviar_verificacion
from identidad.models import CuentaLocal

_ARIA_MARCA = (
    "SysCoop — Asociación Cooperadora, Universidad Tecnológica Nacional, "
    "Facultad Regional Resistencia"
)


def _sin_nombre_repo(contenido: str) -> None:
    assert "PS Cooperadora" not in contenido
    assert "PS_Cooperadora" not in contenido


def test_portada_y_metadatos_syscoop(client: Client, settings) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True

    response = client.get(reverse("portada"))

    assert response.status_code == 200
    html = response.content.decode("utf-8")
    assert "<title>SysCoop · Asociación Cooperadora UTN FRRe</title>" in html
    assert '<meta name="application-name" content="SysCoop">' in html
    assert '<meta name="theme-color" content="#263251">' in html
    assert '<meta name="description" content="SysCoop —' in html
    assert '<meta property="og:site_name" content="SysCoop · Cooperadora UTN FRRe">' in html
    assert '<meta property="og:type" content="website">' in html
    assert '<meta property="og:title" content="SysCoop · Asociación Cooperadora UTN FRRe">' in html
    assert '<meta property="og:description" content="Gestión integral de compras,' in html
    assert '<span class="portada-marca-nombre">SysCoop</span>' in html
    assert '<span class="portada-marca-inst">Asociación Cooperadora · UTN FRRe</span>' in html
    assert '<h1 id="portada-titulo">SysCoop</h1>' in html
    assert "<strong>SysCoop · Asociación Cooperadora · UTN FRRe</strong>" in html
    assert "img/favicon.svg" in html
    assert "utn-logo" in html
    _sin_nombre_repo(html)


def test_login_lockup_vertical_y_topbar_publica(client: Client, settings) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True

    response = client.get(reverse("cuentas:login"))

    assert response.status_code == 200
    html = response.content.decode("utf-8")
    assert f'aria-label="{_ARIA_MARCA}"' in html
    assert '<span class="brand-title">SysCoop</span>' in html
    assert '<span class="brand-sub">Cooperadora · UTN FRRe</span>' in html
    assert '<span class="brand-lockup-title">SysCoop</span>' in html
    assert '<span class="brand-lockup-inst">Asociación Cooperadora</span>' in html
    assert "— SysCoop</title>" in html
    _sin_nombre_repo(html)


@pytest.mark.django_db
def test_inicio_autenticado_muestra_identidad_syscoop(client: Client, settings) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True
    user = get_user_model().objects.create_user(
        username="sol_marca_syscoop",
        email="sol.marca@example.invalid",
    )
    CuentaLocal.objects.create(
        user=user,
        nombre_completo="Docente Marca",
        email=user.email,
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=timezone.now(),
    )
    client.force_login(user)

    response = client.get(reverse("cuentas:inicio"))

    assert response.status_code == 200
    html = response.content.decode("utf-8")
    assert "<title>Inicio — SysCoop</title>" in html
    assert '<meta name="application-name" content="SysCoop">' in html
    assert f'aria-label="{_ARIA_MARCA}"' in html
    assert '<span class="brand-title">SysCoop</span>' in html
    assert '<span class="brand-sub">Cooperadora · UTN FRRe</span>' in html
    assert 'id="app-brand-link"' in html
    _sin_nombre_repo(html)


@pytest.mark.django_db
def test_evento_publico_muestra_identidad_syscoop(client: Client) -> None:
    hoy = timezone.localdate()
    creador = get_user_model().objects.create_user(
        username="op_evento_marca",
        email="op.evento@example.invalid",
    )
    evento = EventoPublicoFacturacion.objects.create(
        slug="congreso-marca-syscoop",
        nombre="Congreso Sintético de Ingeniería",
        descripcion="Evento sintético de prueba de identidad.",
        estado=EstadoEventoPublico.ACTIVO,
        fecha_inicio=hoy - timedelta(days=1),
        fecha_fin=hoy + timedelta(days=10),
        modo_importe=ModoImporteEvento.FIJO,
        importe_fijo=Decimal("15000.00"),
        creado_por=creador,
    )

    response = client.get(reverse("facturacion:evento_publico", kwargs={"slug": evento.slug}))

    assert response.status_code == 200
    html = response.content.decode("utf-8")
    assert "— SysCoop</title>" in html
    assert f'aria-label="{_ARIA_MARCA}"' in html
    assert '<span class="brand-title">SysCoop</span>' in html
    assert '<span class="brand-sub">Cooperadora · UTN FRRe</span>' in html
    assert (
        "SysCoop · Asociación Cooperadora · Universidad Tecnológica Nacional · "
        "Facultad Regional Resistencia"
    ) in html
    _sin_nombre_repo(html)


def test_pagina_500_muestra_identidad_syscoop_y_lockup_utn() -> None:
    html = render_to_string("500.html", {})

    assert "<title>Error del servidor — SysCoop</title>" in html
    assert f'aria-label="{_ARIA_MARCA}"' in html
    assert '<span class="brand-title">SysCoop</span>' in html
    assert '<span class="brand-sub">Cooperadora · UTN FRRe</span>' in html
    assert '<span class="brand-lockup-title">SysCoop</span>' in html
    assert '<span class="brand-lockup-inst">Asociación Cooperadora</span>' in html
    assert '<span class="brand-lockup-inst">Universidad Tecnológica Nacional</span>' in html
    assert '<span class="brand-lockup-inst">Facultad Regional Resistencia</span>' in html
    _sin_nombre_repo(html)


def test_django_admin_brand_y_css_tokens_syscoop() -> None:
    assert admin.site.site_header == "SysCoop · Administración técnica"
    assert admin.site.site_title == "SysCoop Admin"
    assert admin.site.index_title == "Panel técnico de SysCoop"

    tokens_css = (Path(settings.BASE_DIR) / "static" / "css" / "tokens.css").read_text(
        encoding="utf-8"
    )
    bloque_sub = re.search(r"\.brand-sub\s*\{[^}]+\}", tokens_css)
    assert bloque_sub is not None
    assert "overflow: hidden;" in bloque_sub.group(0)
    assert "text-overflow: ellipsis;" in bloque_sub.group(0)


def test_pdf_facturacion_incluye_syscoop_en_titulo_y_pie(monkeypatch) -> None:
    solicitud = SimpleNamespace(
        pk=451,
        numero_solicitante=12,
        correo_solicitante="participante@example.invalid",
        cuit_receptor="20123456789",
        nombre_receptor="Entidad Sintética SRL",
        condicion_iva_receptor="CONSUMIDOR_FINAL",
        domicilio_receptor="French 414, Resistencia",
        email_envio_factura="facturas@example.invalid",
        importe_factura=Decimal("25000.00"),
        detalle_factura="Inscripción sintética a jornada técnica",
        presento_comprobante_pago=False,
        fecha_operacion_declarada=None,
        numero_operacion_declarado="",
        importe_operacion_declarado=None,
        version_concurrencia=1,
        estado_seguimiento="Presentada",
        fecha_presentacion=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
    )

    monkeypatch.setattr(rl_config, "pageCompression", 0)
    pdf = generar_pdf(solicitud, numero_visible=12)

    assert pdf.startswith(b"%PDF-")
    assert b"SysCoop" in pdf
    assert b"PS_Cooperadora" not in pdf
    assert b"PS Cooperadora" not in pdf
    assert (
        rb"SysCoop \267 Solicitud 12 \267 No es comprobante fiscal \267 P\341gina 1" in pdf
    )


@pytest.mark.django_db
def test_correos_syscoop_sin_nombre_repositorio(settings) -> None:
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    user = get_user_model().objects.create_user(
        username="correo_marca_syscoop",
        email="correo.marca@example.invalid",
    )
    cuenta = CuentaLocal.objects.create(
        user=user,
        nombre_completo="Ana Marca",
        email=user.email,
        estado=CuentaLocal.Estado.PENDIENTE,
    )

    mail.outbox.clear()
    assert enviar_verificacion(cuenta, base_url="https://syscoop.example.invalid")
    assert len(mail.outbox) == 1
    enviado = mail.outbox[0]
    assert enviado.subject.startswith("[SysCoop · Cooperadora UTN FRRe]")
    html_verif = enviado.alternatives[0][0]
    for contenido in (enviado.body, html_verif):
        assert "SysCoop" in contenido
        assert "Asociación Cooperadora" in contenido
        assert "Notificación automática de SysCoop (Asociación Cooperadora UTN FRRe)." in contenido
        _sin_nombre_repo(contenido)

    solicitud = SolicitudGasto(
        pk=88,
        concepto="Insumo sintético",
        monto_estimado=Decimal("10000.00"),
        unidad_requirente="Área sintética",
        estado=EstadoSolicitud.PRESENTADA,
        fecha_creacion=datetime(2026, 12, 10, 15, 0, tzinfo=UTC),
    )
    mensaje_aviso = _construir_mensaje(
        solicitud=solicitud,
        enlace="https://syscoop.example.invalid/gastos/88/",
        remitente="avisos@example.invalid",
        destinatario_email="operario@example.invalid",
    )
    assert mensaje_aviso.subject == "[SysCoop · Cooperadora UTN FRRe] Nueva solicitud de gasto #88"
    html_aviso = mensaje_aviso.alternatives[0][0]
    assert "<title>Nueva solicitud de gasto #88 — SysCoop</title>" in html_aviso
    for contenido in (mensaje_aviso.body, html_aviso):
        assert "SysCoop" in contenido
        assert "Asociación Cooperadora" in contenido
        assert "Notificación automática de SysCoop (Asociación Cooperadora UTN FRRe)." in contenido
        _sin_nombre_repo(contenido)
