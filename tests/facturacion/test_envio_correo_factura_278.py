"""Pruebas de integración PostgreSQL para envío de factura por correo con PDF (#278)."""

from __future__ import annotations

import smtplib
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from avisos.models import Aviso, TipoAviso
from facturacion.comprobantes import registrar_comprobante
from facturacion.envios import (
    EnvioCorreoDeshabilitadoError,
    EnvioCorreoFacturaError,
    confirmar_recepcion,
    declarar_envio,
    enviar_comprobante_por_correo,
)
from facturacion.integraciones.xubio_emision import XubioClienteEmision
from facturacion.models import (
    ComprobanteExterno,
    ConfirmacionRecepcion,
    EnvioComprobante,
    VinculoComprobanteXubio,
)
from facturacion.permissions import ObjetoNoVisibleError
from facturacion.seguimiento import diagnostico, resolver_tramite
from facturacion.views_emision_individual import EmitirFacturaXubioView
from facturacion.vinculacion_xubio import reintentar_pdf_xubio
from facturacion.workflow import (
    ConflictoConcurrenciaError,
    emitir_token,
    presentar_solicitud_facturacion,
)
from tests.facturacion.test_cierre import cobro, operador, resolver
from tests.facturacion.test_emision_individual_xubio import (
    PDF_BYTES,
    SENTINEL_CLIENT_SECRET,
    SENTINEL_TOKEN,
    SENTINEL_URL_PDF,
    TransporteXubioEmisionStub,
    _activar_settings_emision,
)

pytestmark = pytest.mark.django_db(transaction=True)

PDF_FACTURA_BYTES = b"%PDF-1.7\nFactura sintetica issue 278 para adjuntar por correo\n%%EOF"


@pytest.fixture(autouse=True)
def _correo_locmem(settings):
    settings.AVISOS_EMAIL_ENABLED = True
    settings.DEFAULT_FROM_EMAIL = "cooperadora@example.invalid"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


def _archivo_pdf(
    nombre: str = "factura-a-00001-00000042.pdf",
    contenido: bytes = PDF_FACTURA_BYTES,
):
    return SimpleUploadedFile(nombre, contenido, content_type="application/pdf")


def _presentar(escenario, datos, *, clave_actor: str = "a", **overrides):
    actor = escenario.actores[clave_actor]
    return presentar_solicitud_facturacion(
        actor=actor,
        datos={**datos, **overrides},
        token_presentacion=emitir_token(actor),
    )


def _registrar_factura(
    escenario,
    solicitud,
    *,
    con_pdf: bool = True,
    numero: str = "42",
    nombre_pdf: str = "factura-a-00001-00000042.pdf",
):
    return registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=solicitud.pk,
        archivo_pdf=_archivo_pdf(nombre=nombre_pdf) if con_pdf else None,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "A",
            "punto_venta": "1",
            "numero": numero,
            "fecha_emision": timezone.localdate().isoformat(),
            "importe": "100.25",
            "procedencia": "EXTERNO_XUBIO",
        },
    )


def _cliente(usuario, **kwargs) -> Client:
    cli = Client(**kwargs)
    cli.force_login(usuario)
    return cli


def _correos_con_pdf(mailoutbox):
    return [m for m in mailoutbox if m.attachments]


def test_envio_desde_detalle_con_pdf_real_destinatario_editado_nota_y_badge(
    escenario, datos, mailoutbox
):
    solicitud = _presentar(escenario, datos)
    correo_original = solicitud.email_envio_factura
    comprobante = _registrar_factura(escenario, solicitud, con_pdf=True)
    mailoutbox.clear()

    url_envio = reverse(
        "facturacion:enviar_comprobante_correo", args=[solicitud.pk, comprobante.pk]
    )
    url_detalle = reverse("facturacion:detalle", args=[solicitud.pk])
    cli_op = _cliente(escenario.usuarios["o"])

    # GET no permitido (POST exclusivo)
    assert cli_op.get(url_envio).status_code == 405

    destinatario_editado = "contabilidad.externa@example.invalid"
    nota = "Adjuntamos la factura solicitada para imputación mensual."
    resp = cli_op.post(
        url_envio,
        {"destinatario": f"  {destinatario_editado}  ", "nota_adicional": nota},
        follow=True,
    )
    assert resp.status_code == 200
    assert resp.redirect_chain == [(f"{url_detalle}#comprobante-{comprobante.pk}", 302)]

    # Solicitud no modificada
    solicitud.refresh_from_db()
    assert solicitud.email_envio_factura == correo_original

    # Registro inmutable PLATAFORMA_EMAIL + ENVIADO + documento FK
    envio = EnvioComprobante.objects.get(comprobante=comprobante)
    assert envio.canal == EnvioComprobante.Canal.PLATAFORMA_EMAIL
    assert envio.estado == EnvioComprobante.Estado.ENVIADO
    assert envio.destinatario == destinatario_editado
    assert envio.documento_id == comprobante.documento_id
    assert envio.nota_adicional == nota
    assert envio.detalle_error == ""
    assert envio.actor_id == escenario.usuarios["o"].pk

    # Correo real con adjunto PDF verificable y sin datos internos/secretos
    correos = _correos_con_pdf(mailoutbox)
    assert len(correos) == 1
    correo = correos[0]
    assert correo.to == [destinatario_editado]
    assert correo.from_email == "cooperadora@example.invalid"
    assert comprobante.identificacion in correo.subject
    assert f"#{solicitud.pk}" in correo.subject
    assert nota in correo.body
    assert len(correo.alternatives) == 1
    cuerpo_html = correo.alternatives[0].content
    assert nota in cuerpo_html
    assert comprobante.identificacion in cuerpo_html
    for secreto in (
        SENTINEL_URL_PDF,
        SENTINEL_CLIENT_SECRET,
        SENTINEL_TOKEN,
        "urlPdf",
        "transaccionid",
    ):
        assert secreto not in correo.body
        assert secreto not in cuerpo_html

    assert len(correo.attachments) == 1
    nombre_adj, bytes_adj, mime_adj = correo.attachments[0]
    assert nombre_adj == "factura-a-00001-00000042.pdf"
    assert bytes_adj == PDF_FACTURA_BYTES
    assert mime_adj == "application/pdf"

    # Badge e historial visibles para operador y titular
    html_op = resp.content.decode()
    hoy_fmt = timezone.localdate().strftime("%d/%m/%Y")
    assert f"Enviado por correo: {hoy_fmt}" in html_op
    assert "badge-success" in html_op
    assert "Envío por correo desde la plataforma" in html_op
    assert "Informar otro envío realizado fuera del sistema" in html_op

    # Titular ve el envío de plataforma y puede confirmar recepción
    cli_titular = _cliente(escenario.usuarios["a"])
    html_tit = cli_titular.get(url_detalle).content.decode()
    assert f"Enviado por correo: {hoy_fmt}" in html_tit
    assert "Confirmar que recibí este comprobante" in html_tit
    resp_conf = cli_titular.post(
        reverse("facturacion:confirmar_recepcion", args=[solicitud.pk, envio.pk])
    )
    assert resp_conf.status_code == 302
    assert ConfirmacionRecepcion.objects.filter(envio=envio).exists()


def test_declaracion_manual_intacta_y_coexiste_con_envio_plataforma(
    escenario, datos, mailoutbox
):
    solicitud = _presentar(escenario, datos)
    comprobante = _registrar_factura(escenario, solicitud, con_pdf=True)
    mailoutbox.clear()

    hoy = timezone.localdate().isoformat()
    envio_plat = enviar_comprobante_por_correo(
        actor=escenario.actores["o"],
        numero=solicitud.pk,
        comprobante_id=comprobante.pk,
        destinatario="destino@example.invalid",
    )
    assert envio_plat.canal == EnvioComprobante.Canal.PLATAFORMA_EMAIL

    # Declarar envío manual al mismo destinatario y fecha NO deduplica contra PLATAFORMA_EMAIL
    cli_op = _cliente(escenario.usuarios["o"])
    resp = cli_op.post(
        reverse("facturacion:declarar_envio", args=[solicitud.pk, comprobante.pk]),
        {"destinatario": "destino@example.invalid", "fecha_envio": hoy},
    )
    assert resp.status_code == 302
    envios = list(EnvioComprobante.objects.filter(comprobante=comprobante).order_by("pk"))
    assert len(envios) == 2
    assert [e.canal for e in envios] == [
        EnvioComprobante.Canal.PLATAFORMA_EMAIL,
        EnvioComprobante.Canal.EXTERNO_DECLARADO,
    ]
    assert envios[1].como_historial().tipo_evento == "envio_informado"
    assert envios[1].como_historial().estado_resultante == "ENVIO_INFORMADO"
    assert "Envío informado:" in envios[1].como_historial().motivo_o_detalle

    # Repetir misma declaración manual sigue siendo idempotente contra EXTERNO_DECLARADO
    repetido = declarar_envio(
        actor=escenario.actores["o"],
        comprobante=comprobante,
        datos={"enviado": True, "destinatario": "destino@example.invalid", "fecha_envio": hoy},
    )
    assert repetido.pk == envios[1].pk

    html = cli_op.get(reverse("facturacion:detalle", args=[solicitud.pk])).content.decode()
    assert f"Envío informado: {timezone.localdate():%d/%m/%Y}" in html


def test_fallo_smtp_registra_fallido_oculto_al_titular_reintentable_y_rechaza_confirmacion(
    escenario, datos, mailoutbox
):
    solicitud = _presentar(escenario, datos)
    comprobante = _registrar_factura(escenario, solicitud, con_pdf=True)
    mailoutbox.clear()

    url_envio = reverse(
        "facturacion:enviar_comprobante_correo", args=[solicitud.pk, comprobante.pk]
    )
    url_detalle = reverse("facturacion:detalle", args=[solicitud.pk])
    cli_op = _cliente(escenario.usuarios["o"])
    cli_titular = _cliente(escenario.usuarios["a"])

    with patch(
        "facturacion.envios.EmailMultiAlternatives.send",
        side_effect=smtplib.SMTPServerDisconnected("smtp.interno.priv:587 credenciales=secreto"),
    ):
        resp_fail = cli_op.post(
            url_envio,
            {"destinatario": "receptor@example.invalid", "nota_adicional": "Primer intento"},
            follow=True,
        )

    assert resp_fail.status_code == 200
    assert ComprobanteExterno.objects.filter(solicitud=solicitud).count() == 1
    fallido = EnvioComprobante.objects.get(comprobante=comprobante)
    assert fallido.canal == EnvioComprobante.Canal.PLATAFORMA_EMAIL
    assert fallido.estado == EnvioComprobante.Estado.FALLIDO
    assert "smtp.interno.priv" not in fallido.detalle_error
    assert "credenciales=secreto" not in fallido.detalle_error
    assert fallido.como_historial().tipo_evento == "envio_correo_fallido"
    assert fallido.como_historial().estado_resultante == "ENVIO_FALLIDO"

    # Operador ve aviso de fallo e historial con intento fallido
    html_op = resp_fail.content.decode()
    assert "Último envío por correo fallido" in html_op
    assert "Reintentar envío por correo" in html_op
    assert "Intento fallido de envío por correo" in html_op

    # Titular NUNCA ve intentos fallidos ni detalle SMTP en detalle ni en historial
    resp_tit = cli_titular.get(url_detalle)
    html_tit = resp_tit.content.decode()
    assert "Último envío por correo fallido" not in html_tit
    assert "Intento fallido de envío por correo" not in html_tit
    assert "ENVIO_FALLIDO" not in html_tit
    assert "servidor SMTP" not in html_tit
    assert "Envío no informado" in html_tit
    assert resp_tit.context["comprobantes"][0].ultimo_envio is None
    assert resp_tit.context["comprobantes"][0].ultimo_envio_fallido is None

    # Confirmar recepción sobre un FALLIDO es rechazado (servicio, HTTP y trigger SQL)
    with pytest.raises(ObjetoNoVisibleError):
        confirmar_recepcion(
            actor=escenario.actores["a"], numero=solicitud.pk, envio_id=fallido.pk
        )
    resp_conf_fail = cli_titular.post(
        reverse("facturacion:confirmar_recepcion", args=[solicitud.pk, fallido.pk])
    )
    assert resp_conf_fail.status_code == 404
    with pytest.raises(IntegrityError), transaction.atomic():
        ConfirmacionRecepcion.objects.create(envio=fallido, actor=escenario.usuarios["a"])

    # Check constraint rechaza EXTERNO_DECLARADO + FALLIDO
    with pytest.raises(IntegrityError), transaction.atomic():
        EnvioComprobante.objects.create(
            comprobante=comprobante,
            destinatario="x@example.invalid",
            fecha_envio=timezone.localdate(),
            actor=escenario.usuarios["o"],
            canal=EnvioComprobante.Canal.EXTERNO_DECLARADO,
            estado=EnvioComprobante.Estado.FALLIDO,
        )

    # Reintentar sólo el correo (ahora SMTP anda) -> pasa a ENVIADO sin cooldown de FALLIDO
    resp_ok = cli_op.post(
        url_envio,
        {"destinatario": "receptor@example.invalid"},
        follow=True,
    )
    assert resp_ok.status_code == 200
    assert EnvioComprobante.objects.filter(comprobante=comprobante).count() == 2
    assert len(_correos_con_pdf(mailoutbox)) == 1
    assert resp_ok.context["comprobantes"][0].ultimo_envio.estado == EnvioComprobante.Estado.ENVIADO
    assert resp_ok.context["comprobantes"][0].ultimo_envio_fallido is None
    assert "Último envío por correo fallido" not in resp_ok.content.decode()


def test_cooldown_header_injection_flag_deshabilitado_y_sin_pdf(
    escenario, datos, settings, mailoutbox
):
    solicitud = _presentar(escenario, datos)
    comprobante_con_pdf = _registrar_factura(escenario, solicitud, con_pdf=True)
    mailoutbox.clear()

    # Header injection (\r / \n / \x00) rechazado sin tocar SMTP
    for malo in (
        "victima@example.invalid\r\nBcc: atacante@example.invalid",
        "victima@example.invalid\nSubject: Otro",
        "victima@example.invalid\x00",
        "no-es-un-correo",
    ):
        with pytest.raises(EnvioCorreoFacturaError):
            enviar_comprobante_por_correo(
                actor=escenario.actores["o"],
                numero=solicitud.pk,
                comprobante_id=comprobante_con_pdf.pk,
                destinatario=malo,
            )
    assert not _correos_con_pdf(mailoutbox)
    assert not EnvioComprobante.objects.exists()

    # Nota con \x00 o >500 chars rechazada
    with pytest.raises(EnvioCorreoFacturaError):
        enviar_comprobante_por_correo(
            actor=escenario.actores["o"],
            numero=solicitud.pk,
            comprobante_id=comprobante_con_pdf.pk,
            destinatario="ok@example.invalid",
            nota_adicional="x" * 501,
        )
    with pytest.raises(EnvioCorreoFacturaError):
        enviar_comprobante_por_correo(
            actor=escenario.actores["o"],
            numero=solicitud.pk,
            comprobante_id=comprobante_con_pdf.pk,
            destinatario="ok@example.invalid",
            nota_adicional="hola\x00mundo",
        )

    # Cooldown 60 s contra doble envío (case-insensitive)
    primero = enviar_comprobante_por_correo(
        actor=escenario.actores["o"],
        numero=solicitud.pk,
        comprobante_id=comprobante_con_pdf.pk,
        destinatario="Destino@Example.Invalid",
    )
    assert primero.estado == EnvioComprobante.Estado.ENVIADO
    assert len(_correos_con_pdf(mailoutbox)) == 1

    with pytest.raises(EnvioCorreoFacturaError, match="menos de un minuto"):
        enviar_comprobante_por_correo(
            actor=escenario.actores["o"],
            numero=solicitud.pk,
            comprobante_id=comprobante_con_pdf.pk,
            destinatario="destino@example.invalid",
        )
    assert len(_correos_con_pdf(mailoutbox)) == 1

    # Otro destinatario NO queda bloqueado por el cooldown del primero
    otro = enviar_comprobante_por_correo(
        actor=escenario.actores["o"],
        numero=solicitud.pk,
        comprobante_id=comprobante_con_pdf.pk,
        destinatario="otro.destinatario@example.invalid",
    )
    assert otro.estado == EnvioComprobante.Estado.ENVIADO
    assert len(_correos_con_pdf(mailoutbox)) == 2

    # AVISOS_EMAIL_ENABLED=False -> 503 en HTTP / EnvioCorreoDeshabilitadoError en servicio
    settings.AVISOS_EMAIL_ENABLED = False
    with patch("facturacion.envios.EmailMultiAlternatives.send") as send_mock:
        with pytest.raises(EnvioCorreoDeshabilitadoError):
            enviar_comprobante_por_correo(
                actor=escenario.actores["o"],
                numero=solicitud.pk,
                comprobante_id=comprobante_con_pdf.pk,
                destinatario="nuevo@example.invalid",
            )
        resp_503 = _cliente(escenario.usuarios["o"]).post(
            reverse(
                "facturacion:enviar_comprobante_correo",
                args=[solicitud.pk, comprobante_con_pdf.pk],
            ),
            {"destinatario": "nuevo@example.invalid"},
        )
        assert resp_503.status_code == 503
        send_mock.assert_not_called()

    # Comprobante sin PDF -> error controlado sin tocar SMTP ni crear fila
    settings.AVISOS_EMAIL_ENABLED = True
    sol_sin_pdf = _presentar(escenario, datos)
    comp_sin_pdf = _registrar_factura(escenario, sol_sin_pdf, con_pdf=False, numero="43")
    with patch("facturacion.envios.EmailMultiAlternatives.send") as send_mock:
        with pytest.raises(EnvioCorreoFacturaError, match="PDF"):
            enviar_comprobante_por_correo(
                actor=escenario.actores["o"],
                numero=sol_sin_pdf.pk,
                comprobante_id=comp_sin_pdf.pk,
                destinatario="destino@example.invalid",
            )
        send_mock.assert_not_called()
    assert not EnvioComprobante.objects.filter(comprobante=comp_sin_pdf).exists()


def test_emision_individual_xubio_con_checkbox_envia_pdf_y_avisa_titular(
    escenario, datos, settings, mailoutbox, monkeypatch
):
    cfg = _activar_settings_emision(settings)
    sol = _presentar(escenario, datos)
    correo_original = sol.email_envio_factura
    transporte = TransporteXubioEmisionStub()
    cliente_xubio = XubioClienteEmision(config=cfg, transporte=transporte)
    monkeypatch.setattr(EmitirFacturaXubioView, "obtener_cliente", lambda self: cliente_xubio)

    cli_op = _cliente(escenario.usuarios["o"])
    url_emitir = reverse("facturacion:emitir_xubio", args=[sol.pk])

    # GET: checkbox visible y DESMARCADO por defecto
    resp_get = cli_op.get(url_emitir)
    assert resp_get.status_code == 200
    html_get = resp_get.content.decode()
    assert 'name="enviar_correo_al_emitir"' in html_get
    assert resp_get.context["enviar_correo_al_emitir"] is False
    assert resp_get.context["correo_envio_destinatario"] == correo_original

    mailoutbox.clear()
    dest_editado = "facturas.cliente@example.invalid"
    nota = "Factura emitida desde Xubio."
    resp_post = cli_op.post(
        url_emitir,
        {
            "accion": "emitir",
            "fecha_comprobante": timezone.localdate().isoformat(),
            "letra": "C",
            "punto_venta": "00004",
            "producto_default": "Servicios Cooperadora",
            "modo_iva": "EXENTO_SIN_IVA",
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
            "enviar_correo_al_emitir": "on",
            "correo_envio_destinatario": dest_editado,
            "correo_envio_nota": nota,
        },
        follow=True,
    )
    assert resp_post.status_code == 200
    assert resp_post.redirect_chain == [(reverse("facturacion:detalle", args=[sol.pk]), 302)]

    # Factura emitida + PDF descargado + envío plataforma ENVIADO + aviso titular FACTURA_REGISTRADA
    comp = ComprobanteExterno.objects.get(solicitud=sol)
    assert comp.documento_id is not None
    envio = EnvioComprobante.objects.get(comprobante=comp)
    assert envio.canal == EnvioComprobante.Canal.PLATAFORMA_EMAIL
    assert envio.estado == EnvioComprobante.Estado.ENVIADO
    assert envio.destinatario == dest_editado
    assert envio.nota_adicional == nota
    assert envio.documento_id == comp.documento_id

    sol.refresh_from_db()
    assert sol.email_envio_factura == correo_original

    correos_pdf = _correos_con_pdf(mailoutbox)
    assert len(correos_pdf) == 1
    assert correos_pdf[0].to == [dest_editado]
    assert correos_pdf[0].attachments[0][1] == PDF_BYTES
    assert correos_pdf[0].attachments[0][2] == "application/pdf"
    assert nota in correos_pdf[0].body

    # Aviso interno FACTURA_REGISTRADA generado al titular y descarga PDF disponible
    aviso = Aviso.objects.get(
        destinatario=escenario.usuarios["a"],
        tipo=TipoAviso.FACTURA_REGISTRADA,
        origen_facturacion_id=comp.pk,
    )
    assert aviso.solicitud_id == sol.pk
    resp_dl = _cliente(escenario.usuarios["a"]).get(
        reverse("documentos:archivo", args=[comp.documento_id])
    )
    assert resp_dl.status_code == 200
    assert b"".join(resp_dl.streaming_content) == PDF_BYTES


def test_emision_individual_fallo_smtp_conserva_factura_y_pdf_sin_reemitir(
    escenario, datos, settings, monkeypatch
):
    cfg = _activar_settings_emision(settings)
    sol = _presentar(escenario, datos)
    transporte = TransporteXubioEmisionStub()
    cliente_xubio = XubioClienteEmision(config=cfg, transporte=transporte)
    monkeypatch.setattr(EmitirFacturaXubioView, "obtener_cliente", lambda self: cliente_xubio)

    cli_op = _cliente(escenario.usuarios["o"])
    with patch(
        "facturacion.envios.EmailMultiAlternatives.send",
        side_effect=OSError("Connection refused"),
    ):
        resp = cli_op.post(
            reverse("facturacion:emitir_xubio", args=[sol.pk]),
            {
                "accion": "emitir",
                "fecha_comprobante": timezone.localdate().isoformat(),
                "letra": "C",
                "punto_venta": "00004",
                "producto_default": "Servicios Cooperadora",
                "modo_iva": "EXENTO_SIN_IVA",
                "alicuota_iva": "21",
                "cuenta_contable_clientes": "Deudores por Venta",
                "enviar_correo_al_emitir": "on",
                "correo_envio_destinatario": "cliente@example.invalid",
            },
            follow=True,
        )

    assert resp.status_code == 200
    assert len(transporte.ext_ids_emitidos) == 1
    comp = ComprobanteExterno.objects.get(solicitud=sol)
    assert comp.documento_id is not None
    fallido = EnvioComprobante.objects.get(comprobante=comp)
    assert fallido.estado == EnvioComprobante.Estado.FALLIDO
    html = resp.content.decode()
    assert "reintentar sólo el envío desde el detalle sin volver a emitir" in html
    assert "Último envío por correo fallido" in html


def test_emision_individual_fallo_pdf_con_checkbox_no_envia_correo_ni_reemite_y_reintento_avisa(
    escenario, datos, settings, mailoutbox, monkeypatch
):
    cfg = _activar_settings_emision(settings)
    sol = _presentar(escenario, datos)
    transporte = TransporteXubioEmisionStub(fallar_pdf=True)
    cliente_xubio = XubioClienteEmision(config=cfg, transporte=transporte)
    monkeypatch.setattr(EmitirFacturaXubioView, "obtener_cliente", lambda self: cliente_xubio)

    cli_op = _cliente(escenario.usuarios["o"])
    mailoutbox.clear()
    with patch("facturacion.envios.EmailMultiAlternatives.send") as send_mock:
        resp = cli_op.post(
            reverse("facturacion:emitir_xubio", args=[sol.pk]),
            {
                "accion": "emitir",
                "fecha_comprobante": timezone.localdate().isoformat(),
                "letra": "C",
                "punto_venta": "00004",
                "producto_default": "Servicios Cooperadora",
                "modo_iva": "EXENTO_SIN_IVA",
                "alicuota_iva": "21",
                "cuenta_contable_clientes": "Deudores por Venta",
                "enviar_correo_al_emitir": "on",
                "correo_envio_destinatario": "cliente@example.invalid",
            },
            follow=True,
        )
        send_mock.assert_not_called()

    assert resp.status_code == 200
    assert len(transporte.ext_ids_emitidos) == 1
    comp = ComprobanteExterno.objects.get(solicitud=sol)
    assert comp.documento_id is None
    assert comp.vinculo_xubio.estado_pdf == VinculoComprobanteXubio.EstadoPdf.PENDIENTE_REINTENTO
    assert not EnvioComprobante.objects.exists()
    assert "por lo que no se envió el correo" in resp.content.decode()

    # Al reintentar sólo el PDF, el titular recibe aviso FACTURA_REGISTRADA y puede descargar el PDF
    transporte.fallar_pdf = False
    res_pdf = reintentar_pdf_xubio(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        comprobante_id=comp.pk,
        revision_esperada=diagnostico(sol)["revision"],
        cliente=cliente_xubio,
    )
    assert res_pdf.documento is not None
    assert Aviso.objects.filter(
        destinatario=escenario.usuarios["a"],
        tipo=TipoAviso.FACTURA_REGISTRADA,
        origen_facturacion_id=res_pdf.comprobante.pk,
    ).exists()
    resp_dl = _cliente(escenario.usuarios["a"]).get(
        reverse("documentos:archivo", args=[res_pdf.documento.pk])
    )
    assert resp_dl.status_code == 200
    assert b"".join(resp_dl.streaming_content) == PDF_BYTES


def test_permisos_estados_terminales_aislamiento_y_smtp_fuera_de_transaccion_sql(
    escenario, datos, mailoutbox
):
    solicitud = _presentar(escenario, datos)
    comprobante = _registrar_factura(escenario, solicitud, con_pdf=True)
    url_envio = reverse(
        "facturacion:enviar_comprobante_correo", args=[solicitud.pk, comprobante.pk]
    )
    url_doc = reverse("documentos:archivo", args=[comprobante.documento_id])

    # 1. Solicitante titular -> 403 en envío, 200 en descarga de su PDF
    assert _cliente(escenario.usuarios["a"]).get(url_doc).status_code == 200
    with patch("facturacion.envios.EmailMultiAlternatives.send") as send_mock:
        assert _cliente(escenario.usuarios["a"]).post(
            url_envio, {"destinatario": "x@example.invalid"}
        ).status_code == 403
        # 2. Tercero ajeno -> 404 en envío y 404 en descarga PDF
        assert _cliente(escenario.usuarios["b"]).post(
            url_envio, {"destinatario": "x@example.invalid"}
        ).status_code == 404
        assert _cliente(escenario.usuarios["b"]).get(url_doc).status_code == 404
        # 3. Cuenta operadora sin documentos.recuperar_contenido -> 403
        grupo_descarga = Group.objects.get(name="documentos_descarga")
        escenario.usuarios["o"].groups.remove(grupo_descarga)
        try:
            assert _cliente(escenario.usuarios["o"]).post(
                url_envio, {"destinatario": "x@example.invalid"}
            ).status_code == 403
            assert _cliente(escenario.usuarios["o"]).get(url_doc).status_code == 403
        finally:
            escenario.usuarios["o"].groups.add(grupo_descarga)
        # 4. CSRF obligatorio -> 403 sin token
        cli_csrf = _cliente(escenario.usuarios["o"], enforce_csrf_checks=True)
        assert cli_csrf.post(url_envio, {"destinatario": "x@example.invalid"}).status_code == 403
        send_mock.assert_not_called()

    # 5. Verificación explícita: cero transacción SQL abierta durante mensaje.send()
    estados_tx_durante_smtp: list[bool] = []
    send_real = smtplib.SMTP  # referencia simbólica, parcheamos EmailMultiAlternatives.send

    from django.core.mail import EmailMultiAlternatives

    original_send = EmailMultiAlternatives.send

    def _send_spy(self_msg, *args, **kwargs):
        estados_tx_durante_smtp.append(connection.in_atomic_block)
        return original_send(self_msg, *args, **kwargs)

    assert send_real is not None
    with patch.object(EmailMultiAlternatives, "send", _send_spy):
        envio = enviar_comprobante_por_correo(
            actor=escenario.actores["o"],
            numero=solicitud.pk,
            comprobante_id=comprobante.pk,
            destinatario="audit.tx@example.invalid",
        )
    assert envio.estado == EnvioComprobante.Estado.ENVIADO
    assert estados_tx_durante_smtp == [False]

    # 6. Solicitud CERRADA -> 409 en HTTP / ConflictoConcurrenciaError en servicio
    from documentos.revision import revisar

    actor_revisor = operador(escenario)
    revisar(
        actor=actor_revisor,
        documento_id=comprobante.documento_id,
        resultado="ACEPTADO",
        motivo="Conforme para prueba de cierre",
        revision_esperada=0,
    )
    cobro(escenario, solicitud)
    resolver(escenario, solicitud)
    with patch("facturacion.envios.EmailMultiAlternatives.send") as send_mock:
        with pytest.raises(ConflictoConcurrenciaError):
            enviar_comprobante_por_correo(
                actor=escenario.actores["o"],
                numero=solicitud.pk,
                comprobante_id=comprobante.pk,
                destinatario="cerrada@example.invalid",
            )
        assert _cliente(escenario.usuarios["o"]).post(
            url_envio, {"destinatario": "cerrada@example.invalid"}
        ).status_code == 409
        send_mock.assert_not_called()

    # 7. Solicitud ANULADA -> 409 en HTTP / ConflictoConcurrenciaError en servicio
    sol_anular = _presentar(escenario, datos)
    comp_anular = _registrar_factura(escenario, sol_anular, con_pdf=True, numero="44")
    revisar(
        actor=actor_revisor,
        documento_id=comp_anular.documento_id,
        resultado="ACEPTADO",
        motivo="Conforme para prueba de anulación",
        revision_esperada=0,
    )
    resolver_tramite(
        actor=actor_revisor,
        numero=sol_anular.pk,
        accion="anular",
        revision_esperada=diagnostico(sol_anular)["revision"],
        motivo="Anulada por prueba de regresión",
    )
    with patch("facturacion.envios.EmailMultiAlternatives.send") as send_mock:
        with pytest.raises(ConflictoConcurrenciaError):
            enviar_comprobante_por_correo(
                actor=escenario.actores["o"],
                numero=sol_anular.pk,
                comprobante_id=comp_anular.pk,
                destinatario="anulada@example.invalid",
            )
        assert _cliente(escenario.usuarios["o"]).post(
            reverse("facturacion:enviar_comprobante_correo", args=[sol_anular.pk, comp_anular.pk]),
            {"destinatario": "anulada@example.invalid"},
        ).status_code == 409
        send_mock.assert_not_called()

    # 8. Servicio sin capacidad facturacion.registrar_factura_externa -> PermissionDenied
    with pytest.raises(PermissionDenied):
        enviar_comprobante_por_correo(
            actor=escenario.actores["l"],
            numero=solicitud.pk,
            comprobante_id=comprobante.pk,
            destinatario="lectura@example.invalid",
        )


def test_cooldown_expirado_permite_reenvio_y_no_crea_duplicado_en_ventana(
    escenario, datos, mailoutbox
):
    solicitud = _presentar(escenario, datos)
    comprobante = _registrar_factura(escenario, solicitud, con_pdf=True)
    mailoutbox.clear()

    primero = enviar_comprobante_por_correo(
        actor=escenario.actores["o"],
        numero=solicitud.pk,
        comprobante_id=comprobante.pk,
        destinatario="reenvio@example.invalid",
    )
    assert primero.estado == EnvioComprobante.Estado.ENVIADO

    futuro = timezone.now() + timedelta(seconds=61)
    with patch("facturacion.envios.timezone.now", return_value=futuro):
        segundo = enviar_comprobante_por_correo(
            actor=escenario.actores["o"],
            numero=solicitud.pk,
            comprobante_id=comprobante.pk,
            destinatario="reenvio@example.invalid",
        )
    assert segundo.pk != primero.pk
    assert segundo.estado == EnvioComprobante.Estado.ENVIADO
    assert len(_correos_con_pdf(mailoutbox)) == 2
