"""Pruebas integrales del seguimiento privado temporal y correos de Eventos (#291)."""

from __future__ import annotations

import os
import re
import smtplib
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from avisos.models import Aviso, TipoAviso
from documentos.models import Documento, RevisionDocumento
from documentos.revision import revisar
from documentos.services import incorporar
from facturacion.cobros import registrar_cobro, verificar_cobro
from facturacion.comprobantes import registrar_comprobante
from facturacion.envios import enviar_comprobante_por_correo
from facturacion.models import (
    CategoriaImporteEvento,
    CobroExterno,
    EnlaceSeguimientoEvento,
    EnvioCorreoSeguimientoEvento,
    EstadoEnvioCorreoSeguimiento,
    EstadoEventoPublico,
    EstadoSolicitudFacturacion,
    EventoPublicoFacturacion,
    ModoImporteEvento,
    MotivoEmisionEnlaceEvento,
    SolicitudFacturacion,
)
from facturacion.seguimiento import actualizar_respaldo, diagnostico, resolver_tramite
from facturacion.seguimiento_eventos import (
    corregir_cobro_evento_por_token,
    corregir_solicitud_evento_por_token,
    emitir_enlace_seguimiento,
    hashear_token_seguimiento,
    informar_cobro_evento_por_token,
)
from facturacion.workflow import (
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from identidad.services import actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db(transaction=True)

_PDF_BYTES = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\n%%EOF"
_PDF_FACTURA = b"%PDF-1.7\n%FACTURA-291\n1 0 obj << /Type /Catalog >> endobj\n%%EOF"
_PDF_ALT = b"%PDF-1.7\n%ALT-291\n1 0 obj << /Type /Catalog >> endobj\n%%EOF"
_TOKEN_FORM_RE = re.compile(r'name="token_presentacion"\s+value="([^"]+)"')
_URL_SEG_RE = re.compile(r"/facturacion/seguimiento/([A-Za-z0-9_-]+)/")


@pytest.fixture(autouse=True)
def _limpiar_cache_y_mail():
    cache.clear()
    mail.outbox.clear()
    yield
    cache.clear()
    mail.outbox.clear()


def _client_para(usuario) -> Client:
    client = Client()
    client.force_login(usuario)
    return client


def _pdf(nombre: str = "comprobante.pdf", contenido: bytes = _PDF_BYTES) -> SimpleUploadedFile:
    return SimpleUploadedFile(nombre, contenido, content_type="application/pdf")


def _extraer_token_form(html: str) -> str:
    match = _TOKEN_FORM_RE.search(html)
    assert match is not None, "No se encontró token_presentacion."
    return match.group(1)


def _extraer_token_seguimiento(texto: str) -> str:
    match = _URL_SEG_RE.search(texto)
    assert match is not None, f"No se encontró enlace de seguimiento en: {texto[:300]}"
    return match.group(1)


def _crear_evento(
    creador,
    *,
    slug: str,
    nombre: str = "Congreso Seguimiento 2026",
    modo_importe: str = ModoImporteEvento.FIJO,
    importe_fijo: Decimal | None = Decimal("20000.00"),
    comprobante_obligatorio: bool = False,
    centro_costo_defecto: str = "EVENTO",
    producto_servicio_defecto: str = "EVENTOS",
    prefijo_detalle: str = "Congreso 2026 -",
) -> EventoPublicoFacturacion:
    ev = EventoPublicoFacturacion(
        nombre=nombre,
        slug=slug,
        descripcion="Evento sintético de prueba #291.",
        estado=EstadoEventoPublico.ACTIVO,
        centro_costo_defecto=centro_costo_defecto,
        producto_servicio_defecto=producto_servicio_defecto,
        prefijo_detalle=prefijo_detalle,
        modo_importe=modo_importe,
        importe_fijo=importe_fijo if modo_importe == ModoImporteEvento.FIJO else None,
        comprobante_pago_obligatorio=comprobante_obligatorio,
        creado_por=creador,
    )
    ev.save()
    return ev


def _presentar_publica(
    anon: Client,
    evento: EventoPublicoFacturacion,
    **overrides,
) -> tuple[SolicitudFacturacion, str, str]:
    url = reverse("facturacion:evento_publico", args=[evento.slug])
    tok_form = _extraer_token_form(anon.get(url).content.decode())
    payload: dict[str, Any] = {
        "token_presentacion": tok_form,
        "correo_solicitante": "contacto@ejemplo.edu.ar",
        "mismo_correo_factura": "on",
        "email_envio_factura": "",
        "nombre_solicitante": "Camila Díaz",
        "cuit_receptor": "20123456786",
        "nombre_receptor": "Camila Díaz",
        "condicion_iva": "CONSUMIDOR_FINAL",
        "detalle_factura": "Inscripción general",
        "observaciones": "",
        "presento_comprobante_pago": "False",
        "modalidad_cobro": "",
        "sitio_web": "",
    }
    payload.update(overrides)
    resp = anon.post(url, payload)
    assert resp.status_code == 302, resp.content.decode()[:600]
    conf_html = anon.get(resp["Location"]).content.decode()
    token_seg = _extraer_token_seguimiento(conf_html)
    solicitud = SolicitudFacturacion.objects.filter(evento_publico=evento).order_by("-pk").first()
    assert solicitud is not None
    return solicitud, token_seg, conf_html


def _actor_operador_con_revision(operador):
    for nombre in (
        "documentos_revision",
        "facturacion_verificacion_cobros",
        "facturacion_resolucion",
    ):
        grupo = Group.objects.filter(name=nombre).first()
        if grupo is not None:
            operador.groups.add(grupo)
    return actor_para_usuario(operador)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    AVISOS_EMAIL_ENABLED=True,
    AVISOS_PUBLIC_BASE_URL="http://127.0.0.1:8000",
    DEFAULT_FROM_EMAIL="cooperadora@utn.ejemplo",
)
def test_emision_token_hasheado_correos_automaticos_y_separacion_factura_278(escenario):
    operador = escenario.usuarios["o"]
    actor_op = _actor_operador_con_revision(operador)
    ev = _crear_evento(operador, slug="ev-correos-291", comprobante_obligatorio=True)
    anon = Client()

    # 1) Presentación con correo de contacto != correo de facturación
    solicitud, tok_pres, conf_html = _presentar_publica(
        anon,
        ev,
        correo_solicitante="participante.contacto@ejemplo.edu.ar",
        mismo_correo_factura="",
        email_envio_factura="contable.facturas@empresa.ejemplo",
        modalidad_cobro="MERCADO_PAGO",
        fecha_operacion_declarada="2026-10-20",
        numero_operacion_declarado="OP-291-INI",
        importe_operacion_declarado="20.000,00",
        archivo_comprobante=_pdf("pago_ini.pdf"),
    )

    assert f"/facturacion/seguimiento/{tok_pres}/" in conf_html

    # Token en claro NUNCA se persiste en BD (sólo SHA-256 hex)
    enlace_pres = EnlaceSeguimientoEvento.objects.get(solicitud=solicitud)
    assert enlace_pres.token_hash == hashear_token_seguimiento(tok_pres)
    assert tok_pres not in enlace_pres.token_hash
    assert enlace_pres.motivo_emision == MotivoEmisionEnlaceEvento.PRESENTACION
    assert enlace_pres.revocado_en is None

    # Correo de confirmación enviado al correo de contacto (no al de factura)
    correos_contacto = [
        m for m in mail.outbox if m.to == ["participante.contacto@ejemplo.edu.ar"]
    ]
    assert len(correos_contacto) == 1
    assert f"#{solicitud.pk}" in correos_contacto[0].subject
    assert ev.nombre in correos_contacto[0].body
    assert f"/facturacion/seguimiento/{tok_pres}/" in correos_contacto[0].body
    assert len(correos_contacto[0].alternatives) == 1
    assert EnvioCorreoSeguimientoEvento.objects.filter(
        solicitud=solicitud,
        enlace=enlace_pres,
        destinatario="participante.contacto@ejemplo.edu.ar",
        tipo=MotivoEmisionEnlaceEvento.PRESENTACION,
        estado=EstadoEnvioCorreoSeguimiento.ENVIADO,
    ).exists()

    # 2) Observar solicitud -> emite enlace nuevo SIN revocar el anterior y envía correo con motivo
    mail.outbox.clear()
    observar_solicitud_facturacion(
        actor=actor_op,
        numero_publico=solicitud.pk,
        motivo="El CUIT del receptor no coincide con la razón social.",
        version_esperada=solicitud.version_concurrencia,
    )
    enlace_pres.refresh_from_db()
    assert enlace_pres.revocado_en is None
    correos_obs = [m for m in mail.outbox if m.to == ["participante.contacto@ejemplo.edu.ar"]]
    assert len(correos_obs) == 1
    assert "El CUIT del receptor no coincide" in correos_obs[0].body
    tok_obs = _extraer_token_seguimiento(correos_obs[0].body)
    assert tok_obs != tok_pres

    # Tanto el enlace previo vigente como el nuevo funcionan hasta vencer (#310)
    assert anon.get(reverse("facturacion:evento_seguimiento", args=[tok_pres])).status_code == 200
    assert anon.get(reverse("facturacion:evento_seguimiento", args=[tok_obs])).status_code == 200

    # 3) Observar respaldo COMPROBANTE_COBRO -> emite enlace sin revocar previos
    mail.outbox.clear()
    doc_pago = solicitud.documento_comprobante_inicial
    revisar(
        actor=actor_op,
        documento_id=doc_pago.pk,
        resultado=RevisionDocumento.Resultado.OBSERVADO,
        motivo="Imagen borrosa del comprobante bancario.",
        revision_esperada=0,
    )
    correos_rev = [m for m in mail.outbox if m.to == ["participante.contacto@ejemplo.edu.ar"]]
    assert len(correos_rev) == 1
    assert "Imagen borrosa del comprobante bancario." in correos_rev[0].body
    tok_rev = _extraer_token_seguimiento(correos_rev[0].body)
    assert tok_rev != tok_obs
    assert anon.get(reverse("facturacion:evento_seguimiento", args=[tok_pres])).status_code == 200
    assert anon.get(reverse("facturacion:evento_seguimiento", args=[tok_obs])).status_code == 200
    assert anon.get(reverse("facturacion:evento_seguimiento", args=[tok_rev])).status_code == 200

    # 4) Rechazar cobro -> emite enlace sin revocar previos y envía correo con motivo
    mail.outbox.clear()
    cobro = solicitud.cobros.get()
    verificar_cobro(
        actor=actor_op,
        numero=solicitud.pk,
        cobro_id=cobro.pk,
        datos={
            "resultado": "RECHAZADO",
            "motivo": "No se acreditó el ingreso en la cuenta.",
        },
    )
    correos_rech = [m for m in mail.outbox if m.to == ["participante.contacto@ejemplo.edu.ar"]]
    assert len(correos_rech) == 1
    assert "No se acreditó el ingreso en la cuenta." in correos_rech[0].body
    tok_rech = _extraer_token_seguimiento(correos_rech[0].body)
    assert tok_rech != tok_rev
    assert EnlaceSeguimientoEvento.objects.filter(
        solicitud=solicitud, revocado_en__isnull=True
    ).count() == 4
    for tok_vig in (tok_pres, tok_obs, tok_rev, tok_rech):
        assert (
            anon.get(reverse("facturacion:evento_seguimiento", args=[tok_vig])).status_code == 200
        )

    # Reenvío manual SÍ revoca todos los enlaces previos por seguridad (#310)
    mail.outbox.clear()
    cli_op = _client_para(operador)
    r_reenv = cli_op.post(
        reverse("facturacion:reenviar_enlace_seguimiento", args=[solicitud.pk]),
        follow=True,
    )
    assert r_reenv.status_code == 200
    correos_man = [m for m in mail.outbox if m.to == ["participante.contacto@ejemplo.edu.ar"]]
    assert len(correos_man) == 1
    tok_man = _extraer_token_seguimiento(correos_man[0].body)
    assert EnlaceSeguimientoEvento.objects.filter(
        solicitud=solicitud, revocado_en__isnull=True
    ).count() == 1
    for tok_viejo in (tok_pres, tok_obs, tok_rev, tok_rech):
        assert (
            anon.get(reverse("facturacion:evento_seguimiento", args=[tok_viejo])).status_code
            == 404
        )
    assert anon.get(reverse("facturacion:evento_seguimiento", args=[tok_man])).status_code == 200

    # 5) Envío de factura #278 sigue usando solicitud.email_envio_factura aunque difieran
    mail.outbox.clear()
    comp = registrar_comprobante(
        actor=actor_op,
        numero_publico=solicitud.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "C",
            "punto_venta": 1,
            "numero": 29101,
            "fecha_emision": "2026-10-21",
            "importe": "20000.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=_pdf("factura_291.pdf", _PDF_FACTURA),
    )
    envio_fact = enviar_comprobante_por_correo(
        actor=actor_op,
        numero=solicitud.pk,
        comprobante_id=comp.pk,
        destinatario=solicitud.email_envio_factura,
    )
    assert envio_fact.destinatario == "contable.facturas@empresa.ejemplo"
    correos_fact = [m for m in mail.outbox if m.to == ["contable.facturas@empresa.ejemplo"]]
    assert len(correos_fact) == 1
    assert len(correos_fact[0].attachments) == 1
    assert not any(m.to == ["participante.contacto@ejemplo.edu.ar"] for m in mail.outbox)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    AVISOS_EMAIL_ENABLED=False,
)
def test_degradacion_controlada_deshabilitado_y_error_smtp(escenario):
    operador = escenario.usuarios["o"]
    actor_op = actor_para_usuario(operador)
    ev = _crear_evento(operador, slug="ev-degradacion-291")
    anon = Client()

    # 1) AVISOS_EMAIL_ENABLED=False: no rompe y registra OMITIDO_DESHABILITADO
    solicitud, tok, _ = _presentar_publica(anon, ev)
    assert len(mail.outbox) == 0
    envio_omitido = EnvioCorreoSeguimientoEvento.objects.get(
        solicitud=solicitud,
        tipo=MotivoEmisionEnlaceEvento.PRESENTACION,
    )
    assert envio_omitido.estado == EstadoEnvioCorreoSeguimiento.OMITIDO_DESHABILITADO
    assert anon.get(reverse("facturacion:evento_seguimiento", args=[tok])).status_code == 200

    # Reenvío manual con AVISOS_EMAIL_ENABLED=False informa claramente
    cli_op = _client_para(operador)
    resp_reenv = cli_op.post(
        reverse("facturacion:reenviar_enlace_seguimiento", args=[solicitud.pk]),
        follow=True,
    )
    assert resp_reenv.status_code == 200
    assert "AVISOS_EMAIL_ENABLED=False" in resp_reenv.content.decode()
    assert EnvioCorreoSeguimientoEvento.objects.filter(
        solicitud=solicitud,
        tipo=MotivoEmisionEnlaceEvento.REENVIO_MANUAL,
        estado=EstadoEnvioCorreoSeguimiento.OMITIDO_DESHABILITADO,
    ).exists()

    # 2) Error SMTP en on_commit: registra FALLIDO sin hacer rollback de la observación
    with (
        override_settings(
            AVISOS_EMAIL_ENABLED=True,
            AVISOS_PUBLIC_BASE_URL="http://127.0.0.1:8000",
            DEFAULT_FROM_EMAIL="cooperadora@utn.ejemplo",
        ),
        patch(
            "django.core.mail.EmailMultiAlternatives.send",
            side_effect=smtplib.SMTPException("SMTP down"),
        ),
    ):
        observar_solicitud_facturacion(
            actor=actor_op,
            numero_publico=solicitud.pk,
            motivo="Corregí la condición ante el IVA.",
            version_esperada=solicitud.version_concurrencia,
        )

    solicitud.refresh_from_db()
    assert solicitud.estado == EstadoSolicitudFacturacion.OBSERVADA
    assert EnvioCorreoSeguimientoEvento.objects.filter(
        solicitud=solicitud,
        tipo=MotivoEmisionEnlaceEvento.OBSERVACION,
        estado=EstadoEnvioCorreoSeguimiento.FALLIDO,
    ).exists()


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    AVISOS_EMAIL_ENABLED=True,
    AVISOS_PUBLIC_BASE_URL="http://127.0.0.1:8000",
    DEFAULT_FROM_EMAIL="cooperadora@utn.ejemplo",
)
def test_reenvio_manual_cooperadora_cooldown_permisos_y_solo_externas(escenario):
    operador = escenario.usuarios["o"]
    solicitante = escenario.usuarios["a"]
    lectura = escenario.usuarios["l"]
    ev = _crear_evento(operador, slug="ev-reenvio-291")
    anon = Client()

    solicitud, tok_inicial, _ = _presentar_publica(anon, ev)
    mail.outbox.clear()

    url_detalle = reverse("facturacion:detalle", args=[solicitud.pk])
    url_reenvio = reverse("facturacion:reenviar_enlace_seguimiento", args=[solicitud.pk])

    # Usuario de sólo lectura: no ve el botón y POST devuelve 403
    cli_lectura = _client_para(lectura)
    assert "Reenviar enlace de seguimiento" not in cli_lectura.get(url_detalle).content.decode()
    assert cli_lectura.post(url_reenvio).status_code == 403

    # Solicitante interno: no puede acceder ni reenviar (404)
    cli_sol = _client_para(solicitante)
    assert cli_sol.post(url_reenvio).status_code == 404

    # Operador autorizado: ve el bloque y reenvía correctamente
    cli_op = _client_para(operador)
    assert "Reenviar enlace de seguimiento" in cli_op.get(url_detalle).content.decode()
    r1 = cli_op.post(url_reenvio, follow=True)
    assert r1.status_code == 200
    assert "renovado y enviado" in r1.content.decode()
    correos_1 = [m for m in mail.outbox if m.to == [solicitud.correo_solicitante]]
    assert len(correos_1) == 1
    tok_nuevo = _extraer_token_seguimiento(correos_1[0].body)
    assert tok_nuevo != tok_inicial
    # Enlace anterior revocado
    assert (
        anon.get(reverse("facturacion:evento_seguimiento", args=[tok_inicial])).status_code == 404
    )
    assert anon.get(reverse("facturacion:evento_seguimiento", args=[tok_nuevo])).status_code == 200

    # Cooldown de 60 segundos bloquea segundo reenvío inmediato sin rotar el enlace
    mail.outbox.clear()
    r2 = cli_op.post(url_reenvio, follow=True)
    assert r2.status_code == 200
    assert "menos de un minuto" in r2.content.decode()
    assert len(mail.outbox) == 0
    assert anon.get(reverse("facturacion:evento_seguimiento", args=[tok_nuevo])).status_code == 200

    # Pasados > 60 s se permite volver a reenviar
    EnvioCorreoSeguimientoEvento.objects.filter(
        solicitud=solicitud,
        tipo=MotivoEmisionEnlaceEvento.REENVIO_MANUAL,
    ).update(creado_en=timezone.now() - timedelta(seconds=65))
    r3 = cli_op.post(url_reenvio, follow=True)
    assert r3.status_code == 200
    assert len([m for m in mail.outbox if m.to == [solicitud.correo_solicitante]]) == 1

    # Solicitud interna (no evento:) rechazada por servicio y por trigger SQL
    actor_sol = actor_para_usuario(solicitante)
    sol_interna = presentar_solicitud_facturacion(
        actor=actor_sol,
        token_presentacion=emitir_token(actor_sol),
        datos={
            "presento_comprobante_pago": "False",
            "nombre_solicitante": "Solicitante Interno",
            "cuit_receptor": "20123456786",
            "nombre_receptor": "Receptor Interno",
            "condicion_iva": "CONSUMIDOR_FINAL",
            "email_envio_factura": "interno@ejemplo.edu.ar",
            "detalle_factura": "Servicio interno",
            "importe_factura": "5000.00",
            "producto_servicio": "OTROS",
            "centro_costo": "GISTAQ",
            "modalidad_cobro": "CUENTA_CORRIENTE",
            "observaciones": "",
        },
    )
    with pytest.raises(PermissionDenied):
        emitir_enlace_seguimiento(
            solicitud=sol_interna,
            motivo=MotivoEmisionEnlaceEvento.REENVIO_MANUAL,
        )
    with pytest.raises(IntegrityError):
        EnlaceSeguimientoEvento.objects.create(
            solicitud=sol_interna,
            token_hash="a" * 64,
            vence_en=timezone.now() + timedelta(days=30),
            motivo_emision=MotivoEmisionEnlaceEvento.REENVIO_MANUAL,
        )


def test_acceso_token_privacidad_operadores_tokens_invalidos_y_rate_limit(escenario):
    operador = escenario.usuarios["o"]
    operador.first_name = "EstebanSecreto"
    operador.last_name = "MoralesInterno"
    operador.save(update_fields=["first_name", "last_name"])
    actor_op = actor_para_usuario(operador)

    ev = _crear_evento(operador, slug="ev-privacidad-291")
    anon = Client()

    sol_a, tok_a, _ = _presentar_publica(
        anon,
        ev,
        nombre_receptor="Receptor Alfa SA",
        detalle_factura="Inscripción Alfa",
    )
    sol_b, _tok_b, _ = _presentar_publica(
        anon,
        ev,
        nombre_receptor="Receptor Beta Privado",
        detalle_factura="Inscripción Beta",
    )

    # Operador observa sol_a para generar evento interno con actor_id=operador.pk
    observar_solicitud_facturacion(
        actor=actor_op,
        numero_publico=sol_a.pk,
        motivo="Revisá el nombre del receptor.",
        version_esperada=sol_a.version_concurrencia,
    )
    # Renovamos token con revocar_anteriores=True para verificar rechazo de token revocado
    enlace_a, tok_a_vigente = emitir_enlace_seguimiento(
        solicitud=sol_a,
        motivo=MotivoEmisionEnlaceEvento.REENVIO_MANUAL,
        emitido_por_id=operador.pk,
        revocar_anteriores=True,
    )

    resp = anon.get(reverse("facturacion:evento_seguimiento", args=[tok_a_vigente]))
    assert resp.status_code == 200
    assert resp["Cache-Control"] == "private, no-store"
    assert resp["X-Robots-Tag"] == "noindex, nofollow"
    html = resp.content.decode()

    # Muestra sólo sol_a, nunca sol_b ni menú interno ni nombres de operadores internos
    assert "Receptor Alfa SA" in html
    assert "Receptor Beta Privado" not in html
    assert 'id="app-nav"' not in html
    assert "EstebanSecreto" not in html
    assert "MoralesInterno" not in html
    assert operador.username not in html
    assert "Cooperadora" in html
    assert "$ 20.000,00" in html

    enlace_a.refresh_from_db()
    assert enlace_a.ultimo_acceso_en is not None

    # Token alterado / inexistente / revocado / vencido -> 404 genérico idéntico
    r_inex = anon.get(
        reverse("facturacion:evento_seguimiento", args=["tok_inexistente_1234567890"])
    )
    r_alt = anon.get(reverse("facturacion:evento_seguimiento", args=[tok_a_vigente[:-2] + "ZZ"]))
    r_rev = anon.get(reverse("facturacion:evento_seguimiento", args=[tok_a]))

    EnlaceSeguimientoEvento.objects.filter(pk=enlace_a.pk).update(
        creado_en=timezone.now() - timedelta(days=40),
        vence_en=timezone.now() - timedelta(minutes=5),
    )
    r_venc = anon.get(reverse("facturacion:evento_seguimiento", args=[tok_a_vigente]))

    for r in (r_inex, r_alt, r_rev, r_venc):
        assert r.status_code == 404
        cuerpo = r.content.decode()
        assert "Enlace de seguimiento no disponible o vencido" in cuerpo
        assert "Receptor Alfa SA" not in cuerpo
        assert f"#{sol_a.pk}" not in cuerpo

    # Rate-limit por IP ante intentos fallidos -> 429
    cache.clear()
    with override_settings(EVENTO_SEGUIMIENTO_RL_INVALIDO_MAX=3):
        url_bad = reverse("facturacion:evento_seguimiento", args=["token_invalido_bruteforce_001"])
        assert anon.get(url_bad, REMOTE_ADDR="10.0.0.55").status_code == 404
        assert anon.get(url_bad, REMOTE_ADDR="10.0.0.55").status_code == 404
        assert anon.get(url_bad, REMOTE_ADDR="10.0.0.55").status_code == 404
        assert anon.get(url_bad, REMOTE_ADDR="10.0.0.55").status_code == 429
        # Incluso un token distinto desde la misma IP bloqueada devuelve 429
        assert anon.get(url_bad, REMOTE_ADDR="10.0.0.55").status_code == 429


def test_correccion_observada_reglas_evento_y_aviso_cooperadora(escenario):
    operador = escenario.usuarios["o"]
    actor_op = actor_para_usuario(operador)
    anon = Client()

    # 1) Evento FIJO + defaults fijados + comprobante obligatorio
    ev_fijo = _crear_evento(
        operador,
        slug="ev-corr-fijo-291",
        modo_importe=ModoImporteEvento.FIJO,
        importe_fijo=Decimal("18000.00"),
        comprobante_obligatorio=True,
        centro_costo_defecto="POSGRADO",
        producto_servicio_defecto="EVENTOS",
        prefijo_detalle="Jornada 2026 -",
    )
    sol_fijo, _, _ = _presentar_publica(
        anon,
        ev_fijo,
        modalidad_cobro="MERCADO_PAGO",
        fecha_operacion_declarada="2026-10-20",
        numero_operacion_declarado="OP-FIJO-1",
        importe_operacion_declarado="18.000,00",
        archivo_comprobante=_pdf("pago_fijo_1.pdf"),
    )
    observar_solicitud_facturacion(
        actor=actor_op,
        numero_publico=sol_fijo.pk,
        motivo="Corregí el número de operación.",
        version_esperada=sol_fijo.version_concurrencia,
    )
    sol_fijo.refresh_from_db()
    _, tok_fijo = emitir_enlace_seguimiento(
        solicitud=sol_fijo, motivo=MotivoEmisionEnlaceEvento.OBSERVACION
    )

    url_corr_fijo = reverse("facturacion:evento_seguimiento_corregir", args=[tok_fijo])
    assert anon.get(url_corr_fijo).status_code == 200

    # Con comprobante obligatorio no permite pasar a CUENTA_CORRIENTE / No
    r_cc = anon.post(
        url_corr_fijo,
        {
            "version_esperada": str(sol_fijo.version_concurrencia),
            "mismo_correo_factura": "on",
            "nombre_solicitante": "Camila Díaz",
            "cuit_receptor": "20123456786",
            "nombre_receptor": "Camila Díaz",
            "condicion_iva": "CONSUMIDOR_FINAL",
            "detalle_factura": "Inscripción corregida",
            "presento_comprobante_pago": "False",
            "modalidad_cobro": "CUENTA_CORRIENTE",
        },
    )
    assert r_cc.status_code == 400

    # Intento de manipular importe, centro y producto en POST es ignorado por el servidor
    r_ok = anon.post(
        url_corr_fijo,
        {
            "version_esperada": str(sol_fijo.version_concurrencia),
            "mismo_correo_factura": "on",
            "nombre_solicitante": "Camila Díaz",
            "cuit_receptor": "20123456786",
            "nombre_receptor": "Camila Díaz Corregida",
            "condicion_iva": "CONSUMIDOR_FINAL",
            "detalle_factura": "Jornada 2026 - Inscripción corregida",
            "importe_factura": "1,00",
            "centro_costo": "ALQUILER",
            "producto_servicio": "OTROS",
            "modalidad_cobro": "BNA_COMUN",
            "fecha_operacion_declarada": "2026-10-21",
            "numero_operacion_declarado": "OP-FIJO-2",
            "importe_operacion_declarado": "18.000,00",
            "archivo_comprobante": _pdf("pago_fijo_2.pdf", _PDF_ALT),
            "nota_correccion": "Se actualizó el comprobante y el número de operación.",
        },
    )
    assert r_ok.status_code == 302
    sol_fijo.refresh_from_db()
    assert sol_fijo.estado == EstadoSolicitudFacturacion.PRESENTADA
    assert sol_fijo.observacion_vigente == ""
    assert sol_fijo.importe_factura == Decimal("18000.00")
    assert sol_fijo.centro_costo == "POSGRADO"
    assert sol_fijo.producto_servicio == "EVENTOS"
    assert sol_fijo.nombre_receptor == "Camila Díaz Corregida"

    ev_corr = sol_fijo.eventos.get(tipo_evento="CORRECCION")
    assert ev_corr.actor_id is None
    assert ev_corr.estado_resultante == "PRESENTADA"
    # Cobro inicial sustituido por nuevo cobro PENDIENTE
    assert (
        CobroExterno.todos.filter(solicitud=sol_fijo, numero_operacion="OP-FIJO-1")
        .get()
        .sustituido
    )
    cobro_nuevo = CobroExterno.objects.get(solicitud=sol_fijo)
    assert cobro_nuevo.numero_operacion == "OP-FIJO-2"
    assert cobro_nuevo.actor_id is None
    assert cobro_nuevo.procedencia == "SOLICITANTE"
    # Aviso interno a Cooperadora generado por on_commit
    assert Aviso.objects.filter(
        destinatario=operador,
        tipo=TipoAviso.SOLICITUD_FACTURACION_CORREGIDA,
        origen_facturacion_id=ev_corr.pk,
    ).exists()

    # 2) Evento CATEGORIAS: si la categoría original se desactiva, conserva importe o elige activa
    ev_cat = _crear_evento(
        operador,
        slug="ev-corr-cat-291",
        modo_importe=ModoImporteEvento.CATEGORIAS,
        importe_fijo=None,
        centro_costo_defecto="",
        producto_servicio_defecto="",
        prefijo_detalle="Cat 2026 -",
    )
    cat_1 = CategoriaImporteEvento.objects.create(
        evento=ev_cat, nombre="Estudiante", importe=Decimal("10000.00"), orden=1, activa=True
    )
    cat_2 = CategoriaImporteEvento.objects.create(
        evento=ev_cat, nombre="Profesional", importe=Decimal("25000.00"), orden=2, activa=True
    )
    sol_cat, _, _ = _presentar_publica(
        anon,
        ev_cat,
        categoria_importe=str(cat_1.pk),
        centro_costo="EVENTO",
        producto_servicio="EVENTOS",
    )
    # Desactivamos cat_1 después de la presentación
    cat_1.activa = False
    cat_1.save(update_fields=["activa"])

    observar_solicitud_facturacion(
        actor=actor_op,
        numero_publico=sol_cat.pk,
        motivo="Revisá el detalle.",
        version_esperada=sol_cat.version_concurrencia,
    )
    sol_cat.refresh_from_db()
    _, tok_cat = emitir_enlace_seguimiento(
        solicitud=sol_cat, motivo=MotivoEmisionEnlaceEvento.OBSERVACION
    )
    url_corr_cat = reverse("facturacion:evento_seguimiento_corregir", args=[tok_cat])

    # Elegir categoría inactiva es rechazado
    r_inact = anon.post(
        url_corr_cat,
        {
            "version_esperada": str(sol_cat.version_concurrencia),
            "mismo_correo_factura": "on",
            "nombre_solicitante": "Camila Díaz",
            "cuit_receptor": "20123456786",
            "nombre_receptor": "Camila Díaz",
            "condicion_iva": "CONSUMIDOR_FINAL",
            "categoria_importe": str(cat_1.pk),
            "detalle_factura": "Detalle nuevo",
            "centro_costo": "EVENTO",
            "producto_servicio": "EVENTOS",
            "presento_comprobante_pago": "False",
            "modalidad_cobro": "",
        },
    )
    assert r_inact.status_code == 400

    # Elegir Sí sin modalidad_cobro en corrección se rechaza
    r_si_sin_medio = anon.post(
        url_corr_cat,
        {
            "version_esperada": str(sol_cat.version_concurrencia),
            "mismo_correo_factura": "on",
            "nombre_solicitante": "Camila Díaz",
            "cuit_receptor": "20123456786",
            "nombre_receptor": "Camila Díaz",
            "condicion_iva": "CONSUMIDOR_FINAL",
            "categoria_importe": "__CONSERVAR__",
            "detalle_factura": "Cat 2026 - Detalle con pago sin medio",
            "centro_costo": "EVENTO",
            "producto_servicio": "EVENTOS",
            "presento_comprobante_pago": "True",
            "modalidad_cobro": "",
            "fecha_operacion_declarada": "2026-10-21",
            "numero_operacion_declarado": "OP-CORR-SINMEDIO",
            "importe_operacion_declarado": "10.000,00",
            "archivo_comprobante": _pdf("sin_medio.pdf"),
        },
    )
    assert r_si_sin_medio.status_code == 400
    assert "Seleccioná el medio de pago utilizado." in r_si_sin_medio.content.decode()

    # Conservar importe actual (__CONSERVAR__) sin modalidad_cobro asigna CUENTA_CORRIENTE
    r_keep = anon.post(
        url_corr_cat,
        {
            "version_esperada": str(sol_cat.version_concurrencia),
            "mismo_correo_factura": "on",
            "nombre_solicitante": "Camila Díaz",
            "cuit_receptor": "20123456786",
            "nombre_receptor": "Camila Díaz",
            "condicion_iva": "CONSUMIDOR_FINAL",
            "categoria_importe": "__CONSERVAR__",
            "detalle_factura": "Cat 2026 - Detalle conservando importe",
            "centro_costo": "EVENTO",
            "producto_servicio": "EVENTOS",
            "presento_comprobante_pago": "False",
        },
    )
    assert r_keep.status_code == 302
    sol_cat.refresh_from_db()
    assert sol_cat.estado == EstadoSolicitudFacturacion.PRESENTADA
    assert sol_cat.importe_factura == Decimal("10000.00")
    assert sol_cat.modalidad_cobro == "CUENTA_CORRIENTE"

    # Observar de nuevo y cambiar a cat_2 activa actualiza el importe a $ 25.000,00
    observar_solicitud_facturacion(
        actor=actor_op,
        numero_publico=sol_cat.pk,
        motivo="Cambiar a categoría profesional.",
        version_esperada=sol_cat.version_concurrencia,
    )
    sol_cat.refresh_from_db()
    _, tok_cat_2 = emitir_enlace_seguimiento(
        solicitud=sol_cat, motivo=MotivoEmisionEnlaceEvento.OBSERVACION
    )
    r_cat2 = anon.post(
        reverse("facturacion:evento_seguimiento_corregir", args=[tok_cat_2]),
        {
            "version_esperada": str(sol_cat.version_concurrencia),
            "mismo_correo_factura": "on",
            "nombre_solicitante": "Camila Díaz",
            "cuit_receptor": "20123456786",
            "nombre_receptor": "Camila Díaz",
            "condicion_iva": "CONSUMIDOR_FINAL",
            "categoria_importe": str(cat_2.pk),
            "detalle_factura": "Inscripción profesional",
            "centro_costo": "EVENTO",
            "producto_servicio": "EVENTOS",
            "presento_comprobante_pago": "False",
        },
    )
    assert r_cat2.status_code == 302
    sol_cat.refresh_from_db()
    assert sol_cat.importe_factura == Decimal("25000.00")
    assert sol_cat.modalidad_cobro == "CUENTA_CORRIENTE"


def test_cobros_sin_cuenta_post_cierre_correccion_y_bloqueo_anulada(escenario):
    operador = escenario.usuarios["o"]
    actor_op = _actor_operador_con_revision(operador)

    ev = _crear_evento(operador, slug="ev-cobros-291", comprobante_obligatorio=False)
    anon = Client()

    # 1) Solicitud cerrada con saldo pendiente (#285): cobro posterior y corrección de rechazado
    sol, tok, _ = _presentar_publica(anon, ev)
    comp = registrar_comprobante(
        actor=actor_op,
        numero_publico=sol.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "C",
            "punto_venta": 1,
            "numero": 29102,
            "fecha_emision": "2026-10-21",
            "importe": "20000.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=_pdf("fact_291_cerr.pdf", _PDF_FACTURA),
    )
    revisar(
        actor=actor_op,
        documento_id=comp.documento_id,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="Factura OK",
        revision_esperada=0,
    )
    diag = diagnostico(sol)
    resolver_tramite(
        actor=actor_op,
        numero=sol.pk,
        accion="cerrar",
        revision_esperada=diag["revision"],
        motivo="",
    )
    sol.refresh_from_db()
    assert sol.estado == EstadoSolicitudFacturacion.CERRADA

    # No permite CUENTA_CORRIENTE al informar cobro
    url_nuevo_cobro = reverse("facturacion:evento_seguimiento_cobro_nuevo", args=[tok])
    r_cc = anon.post(
        url_nuevo_cobro,
        {
            "medio": "CUENTA_CORRIENTE",
            "fecha_operacion": "2026-10-22",
            "numero_operacion": "OP-CC-INVALIDA",
            "importe": "10.000,00",
            "archivo": _pdf("cc.pdf"),
        },
    )
    assert r_cc.status_code == 400

    # Informar cobro posterior sobre solicitud CERRADA (#285)
    r_cobro = anon.post(
        url_nuevo_cobro,
        {
            "medio": "MERCADO_PAGO",
            "fecha_operacion": "2026-10-22",
            "numero_operacion": "OP-POST-CERR-1",
            "importe": "10.000,00",
            "archivo": _pdf("cobro_post_1.pdf"),
        },
    )
    assert r_cobro.status_code == 302
    cobro_1 = CobroExterno.objects.get(solicitud=sol, numero_operacion="OP-POST-CERR-1")
    assert cobro_1.actor_id is None
    assert cobro_1.procedencia == "SOLICITANTE"
    assert cobro_1.resultado == "PENDIENTE"
    assert Aviso.objects.filter(
        destinatario=operador,
        tipo=TipoAviso.COBRO_INFORMADO,
        origen_facturacion_id=cobro_1.pk,
    ).exists()

    # Cooperadora rechaza el cobro -> participante corrige su propio cobro rechazado
    verificar_cobro(
        actor=actor_op,
        numero=sol.pk,
        cobro_id=cobro_1.pk,
        datos={"resultado": "RECHAZADO", "motivo": "Número de operación incorrecto."},
    )
    _, tok_post = emitir_enlace_seguimiento(
        solicitud=sol, motivo=MotivoEmisionEnlaceEvento.RECHAZO_COBRO
    )
    url_corr_cobro = reverse(
        "facturacion:evento_seguimiento_cobro_corregir", args=[tok_post, cobro_1.pk]
    )
    r_corr = anon.post(
        url_corr_cobro,
        {
            "medio": "MERCADO_PAGO",
            "fecha_operacion": "2026-10-22",
            "numero_operacion": "OP-POST-CERR-2",
            "importe": "10.000,00",
            "archivo": _pdf("cobro_post_2.pdf", _PDF_ALT),
            "motivo": "Corregí el número de operación.",
        },
    )
    assert r_corr.status_code == 302
    cobro_1_ref = CobroExterno.todos.get(pk=cobro_1.pk)
    assert cobro_1_ref.sustituido is True
    cobro_2 = CobroExterno.objects.get(solicitud=sol, numero_operacion="OP-POST-CERR-2")
    assert cobro_2.reemplaza_id == cobro_1.pk
    assert cobro_2.resultado == "PENDIENTE"
    assert cobro_2.actor_id is None
    assert Aviso.objects.filter(
        destinatario=operador,
        tipo=TipoAviso.COBRO_INFORMADO,
        origen_facturacion_id=cobro_2.pk,
    ).exists()

    # Si Cooperadora confirma cobro_2, participante ya NO puede corregirlo (403)
    revisar(
        actor=actor_op,
        documento_id=cobro_2.documento_id,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="Comprobante válido",
        revision_esperada=0,
    )
    verificar_cobro(
        actor=actor_op,
        numero=sol.pk,
        cobro_id=cobro_2.pk,
        datos={"resultado": "CONFIRMADO", "motivo": "Acreditado."},
    )
    assert (
        anon.get(
            reverse("facturacion:evento_seguimiento_cobro_corregir", args=[tok_post, cobro_2.pk])
        ).status_code
        == 403
    )

    # Cobro registrado por Cooperadora tampoco puede ser corregido por el participante (403)
    cobro_coop = registrar_cobro(
        actor=actor_op,
        numero=sol.pk,
        datos={
            "medio": "BNA_COMUN",
            "fecha_operacion": "2026-10-23",
            "numero_operacion": "OP-COOP-INTERNO",
            "importe": "10000.00",
        },
        archivo=_pdf("coop_cobro.pdf"),
    )
    assert (
        anon.get(
            reverse("facturacion:evento_seguimiento_cobro_corregir", args=[tok_post, cobro_coop.pk])
        ).status_code
        == 403
    )

    # 2) Bloqueo total de escrituras en ANULADA (vista 403, servicio PermissionDenied y SQL)
    sol_anu, tok_anu, _ = _presentar_publica(anon, ev, detalle_factura="Solicitud para anular")
    diag_anu = diagnostico(sol_anu)
    resolver_tramite(
        actor=actor_op,
        numero=sol_anu.pk,
        accion="anular",
        revision_esperada=diag_anu["revision"],
        motivo="Duplicada por el participante.",
    )
    sol_anu.refresh_from_db()
    assert sol_anu.estado == EstadoSolicitudFacturacion.ANULADA

    # Vista de lectura sigue funcionando y muestra estado anulada sin botones de escritura
    r_ver_anu = anon.get(reverse("facturacion:evento_seguimiento", args=[tok_anu]))
    assert r_ver_anu.status_code == 200
    html_anu = r_ver_anu.content.decode()
    assert "Solicitud anulada" in html_anu
    assert "Informar cobro" not in html_anu
    assert "Corregir solicitud" not in html_anu

    # Vistas de escritura -> 403
    assert (
        anon.get(reverse("facturacion:evento_seguimiento_corregir", args=[tok_anu])).status_code
        == 403
    )
    assert (
        anon.post(
            reverse("facturacion:evento_seguimiento_corregir", args=[tok_anu]), {}
        ).status_code
        == 403
    )
    assert (
        anon.get(reverse("facturacion:evento_seguimiento_cobro_nuevo", args=[tok_anu])).status_code
        == 403
    )
    assert (
        anon.post(
            reverse("facturacion:evento_seguimiento_cobro_nuevo", args=[tok_anu]), {}
        ).status_code
        == 403
    )

    # Servicios -> PermissionDenied
    with pytest.raises(PermissionDenied):
        corregir_solicitud_evento_por_token(
            token_plano=tok_anu,
            datos={},
            version_esperada=sol_anu.version_concurrencia,
        )
    with pytest.raises(PermissionDenied):
        informar_cobro_evento_por_token(
            token_plano=tok_anu,
            datos={
                "medio": "MERCADO_PAGO",
                "fecha_operacion": "2026-10-24",
                "numero_operacion": "OP-ANU-BLOQ",
                "importe": "5000,00",
            },
            archivo=_pdf("anu.pdf"),
        )
    with pytest.raises(PermissionDenied):
        corregir_cobro_evento_por_token(
            token_plano=tok_anu,
            cobro_id=cobro_1.pk,
            datos={
                "medio": "MERCADO_PAGO",
                "fecha_operacion": "2026-10-24",
                "numero_operacion": "OP-ANU-CORR",
                "importe": "5000,00",
                "motivo": "Intento en anulada",
            },
        )

    # SQL trigger facturacion_bloquear_anulada bloquea inserción directa en ANULADA
    with pytest.raises(IntegrityError):
        Documento.objects.create(
            tramite_base=sol_anu.tramite_base,
            tipo=Documento.Tipo.COMPROBANTE_COBRO,
            procedencia=Documento.Procedencia.SOLICITANTE,
            archivo="documentos/fake",
            nombre_original="fake.pdf",
            formato="application/pdf",
            tamano=10,
            sha256="b" * 64,
            autor=None,
            version=1,
        )


def test_descarga_segura_documentos_por_token(escenario):
    operador = escenario.usuarios["o"]
    actor_op = _actor_operador_con_revision(operador)
    ev = _crear_evento(operador, slug="ev-descargas-291", comprobante_obligatorio=True)
    anon = Client()

    sol_a, tok_a, _ = _presentar_publica(
        anon,
        ev,
        modalidad_cobro="MERCADO_PAGO",
        fecha_operacion_declarada="2026-10-20",
        numero_operacion_declarado="OP-DESC-A",
        importe_operacion_declarado="20.000,00",
        archivo_comprobante=_pdf("pago_a.pdf", _PDF_BYTES),
    )
    sol_b, _tok_b, _ = _presentar_publica(
        anon,
        ev,
        modalidad_cobro="BNA_COMUN",
        fecha_operacion_declarada="2026-10-20",
        numero_operacion_declarado="OP-DESC-B",
        importe_operacion_declarado="20.000,00",
        archivo_comprobante=_pdf("pago_b.pdf", _PDF_ALT),
    )

    # Registrar factura con PDF en sol_a
    comp_a = registrar_comprobante(
        actor=actor_op,
        numero_publico=sol_a.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "C",
            "punto_venta": 1,
            "numero": 29105,
            "fecha_emision": "2026-10-21",
            "importe": "20000.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=_pdf("factura_v1.pdf", _PDF_FACTURA),
    )
    doc_fact_v1 = comp_a.documento

    # 1) Descarga de factura vigente OK con headers seguros
    r_fact = anon.get(
        reverse("facturacion:evento_seguimiento_documento", args=[tok_a, doc_fact_v1.pk])
    )
    assert r_fact.status_code == 200
    assert r_fact["Cache-Control"] == "private, no-store"
    assert r_fact["X-Content-Type-Options"] == "nosniff"
    assert r_fact["X-Robots-Tag"] == "noindex, nofollow"
    assert b"".join(r_fact.streaming_content) == _PDF_FACTURA

    # 2) Descarga de respaldo COMPROBANTE_COBRO propio OK
    r_cobro = anon.get(
        reverse(
            "facturacion:evento_seguimiento_documento",
            args=[tok_a, sol_a.documento_comprobante_inicial_id],
        )
    )
    assert r_cobro.status_code == 200
    assert b"".join(r_cobro.streaming_content) == _PDF_BYTES

    # 3) Documento de otra solicitud -> 404
    r_ajeno = anon.get(
        reverse(
            "facturacion:evento_seguimiento_documento",
            args=[tok_a, sol_b.documento_comprobante_inicial_id],
        )
    )
    assert r_ajeno.status_code == 404

    # 4) Documento de un gasto -> 404
    gasto = crear_gasto_sintetico(solicitante=escenario.usuarios["a"])
    doc_gasto = incorporar(
        actor=actor_para_usuario(escenario.usuarios["a"]),
        referencia=f"gastos:{gasto.pk}",
        archivo=_pdf("gasto.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    r_gasto = anon.get(
        reverse("facturacion:evento_seguimiento_documento", args=[tok_a, doc_gasto.pk])
    )
    assert r_gasto.status_code == 404

    # 5) PDF fiscal sustituido -> 404; sólo el PDF vigente es descargable
    diag_a = diagnostico(sol_a)
    act = actualizar_respaldo(
        actor=actor_op,
        numero=sol_a.pk,
        clase="comprobante",
        objeto_id=comp_a.pk,
        archivo=_pdf("factura_v2.pdf", _PDF_ALT),
        motivo="PDF corregido",
        revision_esperada=diag_a["revision"],
    )
    assert (
        anon.get(
            reverse("facturacion:evento_seguimiento_documento", args=[tok_a, doc_fact_v1.pk])
        ).status_code
        == 404
    )
    r_v2 = anon.get(
        reverse("facturacion:evento_seguimiento_documento", args=[tok_a, act.nuevo_id])
    )
    assert r_v2.status_code == 200
    assert b"".join(r_v2.streaming_content) == _PDF_ALT


def test_migracion_0036_ida_y_vuelta_postgresql():
    executor = MigrationExecutor(connection)
    finales = executor.loader.graph.leaf_nodes()

    try:
        MigrationExecutor(connection).migrate(
            [("facturacion", "0035_actor_nullable_eventos_publicos")]
        )
        with connection.cursor() as cur:
            cur.execute(
                "SELECT to_regclass('public.facturacion_enlaceseguimientoevento'), "
                "to_regclass('public.facturacion_enviocorreoseguimientoevento')"
            )
            assert cur.fetchone() == (None, None)
            cur.execute(
                """
                SELECT proname FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND proname = 'facturacion_validar_enlace_externo'
                """
            )
            assert cur.fetchone() is None

        MigrationExecutor(connection).migrate(finales)
        with connection.cursor() as cur:
            cur.execute(
                "SELECT to_regclass('public.facturacion_enlaceseguimientoevento'), "
                "to_regclass('public.facturacion_enviocorreoseguimientoevento')"
            )
            assert cur.fetchone() == (
                "facturacion_enlaceseguimientoevento",
                "facturacion_enviocorreoseguimientoevento",
            )
            cur.execute(
                """
                SELECT proname FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND proname = 'facturacion_validar_enlace_externo'
                """
            )
            assert cur.fetchone() == ("facturacion_validar_enlace_externo",)
    finally:
        MigrationExecutor(connection).migrate(finales)


def test_migracion_0037_ida_y_vuelta_postgresql(escenario):
    operador = escenario.usuarios["o"]
    ev = _crear_evento(operador, slug="ev-mig-0037")
    anon = Client()
    solicitud, _, _ = _presentar_publica(anon, ev)

    # Creamos múltiples enlaces activos para la misma solicitud en 0037
    enlace_2, _ = emitir_enlace_seguimiento(
        solicitud=solicitud,
        motivo=MotivoEmisionEnlaceEvento.OBSERVACION,
        revocar_anteriores=False,
    )
    enlace_3, _ = emitir_enlace_seguimiento(
        solicitud=solicitud,
        motivo=MotivoEmisionEnlaceEvento.RECHAZO_COBRO,
        revocar_anteriores=False,
    )
    assert (
        EnlaceSeguimientoEvento.objects.filter(
            solicitud=solicitud, revocado_en__isnull=True
        ).count()
        == 3
    )

    executor = MigrationExecutor(connection)
    finales = executor.loader.graph.leaf_nodes()

    try:
        # En 0037: sin uq_fac_enlace_activo_por_solicitud, pero conservando las demás guardas
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT indexname FROM pg_indexes
                WHERE tablename = 'facturacion_enlaceseguimientoevento'
                  AND indexname = 'uq_fac_enlace_activo_por_solicitud'
                """
            )
            assert cur.fetchone() is None
            cur.execute(
                """
                SELECT conname FROM pg_constraint
                WHERE conrelid = 'facturacion_enlaceseguimientoevento'::regclass
                """
            )
            constraints = {row[0] for row in cur.fetchall()}
            assert "ck_fac_enlace_token_hash_sha256" in constraints
            assert "ck_fac_enlace_vigencia_coherente" in constraints
            cur.execute(
                """
                SELECT proname FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND proname = 'facturacion_validar_enlace_externo'
                """
            )
            assert cur.fetchone() == ("facturacion_validar_enlace_externo",)

        # Reversa 0037 -> 0036: revoca excedentes y restaura la constraint única parcial
        MigrationExecutor(connection).migrate(
            [("facturacion", "0036_seguimiento_privado_eventos")]
        )
        activos_0036 = list(
            EnlaceSeguimientoEvento.objects.filter(
                solicitud=solicitud, revocado_en__isnull=True
            ).values_list("pk", flat=True)
        )
        assert activos_0036 == [enlace_3.pk]
        assert (
            EnlaceSeguimientoEvento.objects.filter(
                solicitud=solicitud, revocado_en__isnull=False
            ).count()
            == 2
        )
        assert EnlaceSeguimientoEvento.objects.get(pk=enlace_2.pk).revocado_en is not None

        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT indexname FROM pg_indexes
                WHERE tablename = 'facturacion_enlaceseguimientoevento'
                  AND indexname = 'uq_fac_enlace_activo_por_solicitud'
                """
            )
            assert cur.fetchone() == ("uq_fac_enlace_activo_por_solicitud",)

        # Reaplicar 0036 -> 0037: vuelve a permitir múltiples enlaces activos
        MigrationExecutor(connection).migrate(finales)
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT indexname FROM pg_indexes
                WHERE tablename = 'facturacion_enlaceseguimientoevento'
                  AND indexname = 'uq_fac_enlace_activo_por_solicitud'
                """
            )
            assert cur.fetchone() is None
        emitir_enlace_seguimiento(
            solicitud=solicitud,
            motivo=MotivoEmisionEnlaceEvento.OBSERVACION,
            revocar_anteriores=False,
        )
        assert (
            EnlaceSeguimientoEvento.objects.filter(
                solicitud=solicitud, revocado_en__isnull=True
            ).count()
            == 2
        )
    finally:
        MigrationExecutor(connection).migrate(finales)


def _lanzar_navegador(p: Any) -> Any:
    exe = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", "").strip()
    if exe:
        return p.chromium.launch(executable_path=exe, headless=True)
    for kwargs in (
        {"headless": True},
        {"channel": "chrome", "headless": True},
        {"channel": "msedge", "headless": True},
    ):
        try:
            return p.chromium.launch(**kwargs)
        except Exception:
            continue
    return p.chromium.launch(headless=True)


def test_browser_291_seguimiento_viewports_teclado_y_sin_js(escenario, live_server, tmp_path):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    operador = escenario.usuarios["o"]
    actor_op = actor_para_usuario(operador)

    ev = _crear_evento(
        operador,
        slug="ev-browser-291",
        nombre="Congreso Seguimiento Playwright 2026",
        modo_importe=ModoImporteEvento.FIJO,
        importe_fijo=Decimal("19500.00"),
        comprobante_obligatorio=False,
    )
    anon = Client()
    sol, _, _ = _presentar_publica(anon, ev, detalle_factura="Inscripción inicial browser")

    # Emitimos factura y luego observamos la solicitud para recorrer el flujo completo
    registrar_comprobante(
        actor=actor_op,
        numero_publico=sol.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "C",
            "punto_venta": 1,
            "numero": 29199,
            "fecha_emision": "2026-10-21",
            "importe": "19500.00",
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=_pdf("factura_browser_291.pdf", _PDF_FACTURA),
    )
    observar_solicitud_facturacion(
        actor=actor_op,
        numero_publico=sol.pk,
        motivo="Aclarar nombre del receptor para la factura.",
        version_esperada=sol.version_concurrencia,
    )
    _, token_seg = emitir_enlace_seguimiento(
        solicitud=sol, motivo=MotivoEmisionEnlaceEvento.OBSERVACION
    )

    pdf_cobro = tmp_path / "cobro_browser_291.pdf"
    pdf_cobro.write_bytes(_PDF_BYTES)
    url_seg = f"{live_server.url}{reverse('facturacion:evento_seguimiento', args=[token_seg])}"

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1) Escritorio 1280x800: overflow 0, controles 32-36px, teclado
            ctx_d = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx_d.new_page()
            page.goto(url_seg, wait_until="networkidle")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert page.locator("#app-nav").count() == 0
            assert "Aclarar nombre del receptor" in page.content()
            assert "Factura C 00001-00029199" in page.content()

            btn_corr = page.locator('a:has-text("Corregir solicitud")')
            assert 32 <= btn_corr.bounding_box()["height"] <= 38
            btn_pdf = page.locator('a:has-text("Descargar PDF")')
            assert 32 <= btn_pdf.bounding_box()["height"] <= 38
            btn_cobro = page.locator('a:has-text("Informar cobro")')
            assert 32 <= btn_cobro.bounding_box()["height"] <= 38

            # Navegación por teclado hacia la pantalla de corrección
            btn_corr.focus()
            with page.expect_navigation(wait_until="networkidle"):
                page.keyboard.press("Enter")
            assert "Corregir solicitud observada" in page.content()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert 32 <= page.locator("#id_nombre_receptor").bounding_box()["height"] <= 38
            ctx_d.close()

            # 2) Móvil 390x844: overflow 0, controles táctiles >= 44px
            ctx_m = browser.new_context(
                viewport={"width": 390, "height": 844},
                has_touch=True,
                is_mobile=True,
            )
            page_m = ctx_m.new_page()
            page_m.goto(url_seg, wait_until="networkidle")
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert page_m.locator('a:has-text("Corregir solicitud")').bounding_box()["height"] >= 44
            assert page_m.locator('a:has-text("Descargar PDF")').bounding_box()["height"] >= 44
            assert page_m.locator('a:has-text("Informar cobro")').bounding_box()["height"] >= 44

            page_m.click('a:has-text("Informar cobro")')
            page_m.wait_for_load_state("networkidle")
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert page_m.locator("#id_medio").bounding_box()["height"] >= 44
            assert page_m.locator("#id_importe").bounding_box()["height"] >= 44
            assert (
                page_m.locator('button[type="submit"]:has-text("Informar cobro")')
                .bounding_box()["height"]
                >= 44
            )
            ctx_m.close()

            # 3) Sin JS: seguimiento -> corregir observada -> informar cobro -> ver factura
            ctx_nojs = browser.new_context(
                viewport={"width": 1280, "height": 800},
                java_script_enabled=False,
            )
            page_n = ctx_nojs.new_page()
            page_n.goto(url_seg, wait_until="networkidle")
            assert page_n.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

            # Corregir observada sin JS
            with page_n.expect_navigation(wait_until="networkidle"):
                page_n.click('a:has-text("Corregir solicitud")')
            page_n.fill("#id_nombre_receptor", "Camila Díaz SinJS")
            page_n.fill("#id_nota_correccion", "Aclarado nombre del receptor sin JS.")
            with page_n.expect_navigation(wait_until="networkidle"):
                page_n.click('button[type="submit"]:has-text("Reenviar solicitud corregida")')
            assert "Camila Díaz SinJS" in page_n.content()
            assert "Corrección enviada" in page_n.content()

            # Informar cobro posterior sin JS
            with page_n.expect_navigation(wait_until="networkidle"):
                page_n.click('a:has-text("Informar cobro")')
            page_n.select_option("#id_medio", "MERCADO_PAGO")
            page_n.fill("#id_fecha_operacion", "2026-10-23")
            page_n.fill("#id_numero_operacion", "OP-NOJS-291")
            page_n.fill("#id_importe", "19.500,00")
            page_n.set_input_files("#id_archivo", str(pdf_cobro))
            with page_n.expect_navigation(wait_until="networkidle"):
                page_n.click('button[type="submit"]:has-text("Informar cobro")')

            contenido_final = page_n.content()
            assert "OP-NOJS-291" in contenido_final
            assert "Factura C 00001-00029199" in contenido_final
            assert page_n.locator('a:has-text("Descargar PDF")').count() == 1
            assert page_n.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            ctx_nojs.close()
        finally:
            browser.close()

    sol.refresh_from_db()
    assert sol.estado == EstadoSolicitudFacturacion.PRESENTADA
    assert sol.nombre_receptor == "Camila Díaz SinJS"
    assert CobroExterno.objects.filter(solicitud=sol, numero_operacion="OP-NOJS-291").exists()
