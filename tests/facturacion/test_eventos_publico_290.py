"""Pruebas integrales del formulario público temporal para Eventos / Congresos (#290)."""

from __future__ import annotations

import os
import re
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from avisos.eventos_facturacion import hechos_facturacion, hechos_facturacion_visibles
from avisos.models import Aviso, TipoAviso
from avisos.services import generar_aviso_facturacion
from documentos.models import Documento
from documentos.services import DocumentoNoVisible, incorporar, incorporar_externo_evento
from facturacion.cobros import verificar_cobro
from facturacion.comprobantes import registrar_comprobante
from facturacion.models import (
    CategoriaImporteEvento,
    CobroExterno,
    EstadoEventoPublico,
    EstadoSolicitudFacturacion,
    EventoFacturacion,
    EventoPublicoFacturacion,
    ModoImporteEvento,
    SolicitudFacturacion,
)
from facturacion.seguimiento import diagnostico, resolver_tramite
from facturacion.workflow import (
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from identidad.services import actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db(transaction=True)

_PDF_BYTES = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\n%%EOF"
_TOKEN_RE = re.compile(r'name="token_presentacion"\s+value="([^"]+)"')


@pytest.fixture(autouse=True)
def _limpiar_cache_rl():
    cache.clear()
    yield
    cache.clear()


def _client_para(usuario) -> Client:
    client = Client()
    client.force_login(usuario)
    return client


def _pdf(nombre: str = "comprobante_pago.pdf", contenido: bytes = _PDF_BYTES) -> SimpleUploadedFile:
    return SimpleUploadedFile(nombre, contenido, content_type="application/pdf")


def _extraer_token(html: str) -> str:
    match = _TOKEN_RE.search(html)
    assert match is not None, "No se encontró token_presentacion en el formulario."
    return match.group(1)


def _crear_evento(
    creador,
    *,
    slug: str,
    nombre: str = "Congreso UTN FRRe 2026",
    estado: str = EstadoEventoPublico.ACTIVO,
    modo_importe: str = ModoImporteEvento.FIJO,
    importe_fijo: Decimal | None = Decimal("15000.00"),
    comprobante_obligatorio: bool = False,
    centro_costo_defecto: str = "EVENTO",
    producto_servicio_defecto: str = "EVENTOS",
    prefijo_detalle: str = "Congreso 2026 -",
    fecha_inicio=None,
    fecha_fin=None,
    codigo_acceso: str = "",
) -> EventoPublicoFacturacion:
    evento = EventoPublicoFacturacion(
        nombre=nombre,
        slug=slug,
        descripcion="Evento académico sintético de prueba.",
        estado=estado,
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
        centro_costo_defecto=centro_costo_defecto,
        producto_servicio_defecto=producto_servicio_defecto,
        prefijo_detalle=prefijo_detalle,
        modo_importe=modo_importe,
        importe_fijo=importe_fijo if modo_importe == ModoImporteEvento.FIJO else None,
        comprobante_pago_obligatorio=comprobante_obligatorio,
        creado_por=creador,
    )
    if codigo_acceso:
        evento.establecer_codigo_acceso(codigo_acceso)
    evento.save()
    return evento


def _payload_publico(token: str, **overrides) -> dict[str, Any]:
    base: dict[str, Any] = {
        "token_presentacion": token,
        "correo_solicitante": "participante@ejemplo.edu.ar",
        "mismo_correo_factura": "on",
        "email_envio_factura": "",
        "nombre_solicitante": "Lucía Gómez",
        "cuit_receptor": "20123456786",
        "nombre_receptor": "Lucía Gómez",
        "condicion_iva": "CONSUMIDOR_FINAL",
        "detalle_factura": "Inscripción general",
        "observaciones": "Sin notas extra",
        "presento_comprobante_pago": "False",
        "modalidad_cobro": "",
        "sitio_web": "",
    }
    base.update(overrides)
    return base


def test_presentacion_anonima_modos_fijo_categorias_libre_y_antimanipulacion(escenario):
    creador = escenario.usuarios["o"]
    anon = Client()

    # 1) MODO FIJO: fija importe, centro de costo y producto; aplica prefijo; ignora POST manipulado
    ev_fijo = _crear_evento(
        creador,
        slug="jornada-fijo",
        modo_importe=ModoImporteEvento.FIJO,
        importe_fijo=Decimal("22500.50"),
        centro_costo_defecto="POSGRADO",
        producto_servicio_defecto="EVENTOS",
        prefijo_detalle="Jornada UTN -",
    )
    url_fijo = reverse("facturacion:evento_publico", args=[ev_fijo.slug])
    resp_get = anon.get(url_fijo)
    assert resp_get.status_code == 200
    html_get = resp_get.content.decode()
    assert "$ 22.500,50" in html_get
    # Plantilla pública limpia: sin menú interno ni enlaces privados
    assert 'id="app-nav"' not in html_get
    assert "/cuentas/login" not in html_get
    token_fijo = _extraer_token(html_get)

    resp_post = anon.post(
        url_fijo,
        _payload_publico(
            token_fijo,
            # Intento de manipular importe, centro de costo y producto en POST
            importe_factura="1,00",
            centro_costo="ALQUILER",
            producto_servicio="OTROS",
            mismo_correo_factura="",
            email_envio_factura="facturas@organizacion.org",
            cuit_receptor="20-12345678-6",
        ),
    )
    assert resp_post.status_code == 302
    assert resp_post["Location"] == f"{url_fijo}?confirmado=1"

    sol_fijo = SolicitudFacturacion.objects.get(evento_publico=ev_fijo)
    assert sol_fijo.estado == EstadoSolicitudFacturacion.PRESENTADA
    assert sol_fijo.importe_factura == Decimal("22500.50")
    assert sol_fijo.centro_costo == "POSGRADO"
    assert sol_fijo.producto_servicio == "EVENTOS"
    assert sol_fijo.correo_solicitante == "participante@ejemplo.edu.ar"
    assert sol_fijo.email_envio_factura == "facturas@organizacion.org"
    assert sol_fijo.cuit_receptor == "20123456786"
    assert sol_fijo.detalle_factura == "Jornada UTN - Inscripción general"
    assert sol_fijo.tramite_base.solicitante_actor_id.startswith("evento:")
    ev_hist = sol_fijo.eventos.get(tipo_evento="PRESENTACION")
    assert ev_hist.actor_id is None

    # Pantalla de confirmación muestra número público y resumen
    resp_conf = anon.get(resp_post["Location"])
    assert resp_conf.status_code == 200
    html_conf = resp_conf.content.decode()
    assert f"#{sol_fijo.pk}" in html_conf
    assert "$ 22.500,50" in html_conf
    assert "facturas@organizacion.org" in html_conf

    # Reutilizar el mismo token de idempotencia no crea duplicado (409)
    resp_dup = anon.post(url_fijo, _payload_publico(token_fijo))
    assert resp_dup.status_code == 409
    assert SolicitudFacturacion.objects.filter(evento_publico=ev_fijo).count() == 1

    # 2) MODO CATEGORIAS: rechaza inactiva o de otro evento; ignora importe_factura manipulado
    ev_cat = _crear_evento(
        creador,
        slug="congreso-cat",
        modo_importe=ModoImporteEvento.CATEGORIAS,
        importe_fijo=None,
        centro_costo_defecto="",
        producto_servicio_defecto="",
        prefijo_detalle="Congreso Cat -",
    )
    cat_activa = CategoriaImporteEvento.objects.create(
        evento=ev_cat, nombre="Estudiante", importe=Decimal("12000.00"), orden=1, activa=True
    )
    cat_inactiva = CategoriaImporteEvento.objects.create(
        evento=ev_cat, nombre="Becado viejo", importe=Decimal("1000.00"), orden=2, activa=False
    )
    ev_otro = _crear_evento(
        creador, slug="otro-cat", modo_importe=ModoImporteEvento.CATEGORIAS, importe_fijo=None
    )
    cat_otro = CategoriaImporteEvento.objects.create(
        evento=ev_otro, nombre="Ajena", importe=Decimal("500.00"), orden=1, activa=True
    )

    url_cat = reverse("facturacion:evento_publico", args=[ev_cat.slug])
    tok_cat = _extraer_token(anon.get(url_cat).content.decode())

    # Categoría inactiva rechazada
    r_inact = anon.post(
        url_cat,
        _payload_publico(
            tok_cat,
            categoria_importe=str(cat_inactiva.pk),
            centro_costo="EVENTO",
            producto_servicio="EVENTOS",
        ),
    )
    assert r_inact.status_code == 400
    assert SolicitudFacturacion.objects.filter(evento_publico=ev_cat).count() == 0

    # Categoría de otro evento rechazada
    r_otro = anon.post(
        url_cat,
        _payload_publico(
            tok_cat,
            categoria_importe=str(cat_otro.pk),
            centro_costo="EVENTO",
            producto_servicio="EVENTOS",
        ),
    )
    assert r_otro.status_code == 400

    # Categoría activa OK; importe_factura manipulado ignorado
    r_ok_cat = anon.post(
        url_cat,
        _payload_publico(
            tok_cat,
            categoria_importe=str(cat_activa.pk),
            importe_factura="99,00",
            centro_costo="CAPACITACION",
            producto_servicio="EVENTOS",
        ),
    )
    assert r_ok_cat.status_code == 302
    sol_cat = SolicitudFacturacion.objects.get(evento_publico=ev_cat)
    assert sol_cat.importe_factura == Decimal("12000.00")
    assert sol_cat.centro_costo == "CAPACITACION"
    assert sol_cat.producto_servicio == "EVENTOS"
    assert sol_cat.correo_solicitante == sol_cat.email_envio_factura
    assert "Estudiante" in sol_cat.detalle_factura
    assert sol_cat.detalle_factura.startswith("Congreso Cat -")

    # 3) MODO LIBRE con formato es-AR
    ev_libre = _crear_evento(
        creador,
        slug="seminario-libre",
        modo_importe=ModoImporteEvento.LIBRE,
        importe_fijo=None,
        prefijo_detalle="",
    )
    url_libre = reverse("facturacion:evento_publico", args=[ev_libre.slug])
    tok_libre = _extraer_token(anon.get(url_libre).content.decode())
    r_libre = anon.post(
        url_libre,
        _payload_publico(tok_libre, importe_factura="18.750,25"),
    )
    assert r_libre.status_code == 302
    sol_libre = SolicitudFacturacion.objects.get(evento_publico=ev_libre)
    assert sol_libre.importe_factura == Decimal("18750.25")
    assert sol_libre.detalle_factura == "Inscripción general"


def test_comprobante_obligatorio_vs_opcional_crea_cobro_pendiente_y_rechaza_ctacte(escenario):
    creador = escenario.usuarios["o"]
    anon = Client()

    ev_oblig = _crear_evento(
        creador,
        slug="evento-comp-oblig",
        modo_importe=ModoImporteEvento.FIJO,
        importe_fijo=Decimal("10000.00"),
        comprobante_obligatorio=True,
    )
    url_oblig = reverse("facturacion:evento_publico", args=[ev_oblig.slug])
    tok = _extraer_token(anon.get(url_oblig).content.decode())

    # Intentar enviar sin comprobante o con CUENTA_CORRIENTE se rechaza
    r_ctacte = anon.post(
        url_oblig,
        _payload_publico(
            tok,
            presento_comprobante_pago="False",
            modalidad_cobro="CUENTA_CORRIENTE",
            fecha_operacion_declarada="2026-10-20",
            numero_operacion_declarado="OP-EV-001",
            importe_operacion_declarado="10.000,00",
            archivo_comprobante=_pdf(),
        ),
    )
    assert r_ctacte.status_code == 400
    assert SolicitudFacturacion.objects.filter(evento_publico=ev_oblig).count() == 0

    # Archivo inválido (ej. texto plano disfrazado) rechazado por documentos/policy.py
    r_bad_file = anon.post(
        url_oblig,
        _payload_publico(
            tok,
            modalidad_cobro="BNA_COMUN",
            fecha_operacion_declarada="2026-10-20",
            numero_operacion_declarado="OP-EV-001",
            importe_operacion_declarado="10.000,00",
            archivo_comprobante=SimpleUploadedFile(
                "trucho.exe", b"MZ-not-valid", "application/octet-stream"
            ),
        ),
    )
    assert r_bad_file.status_code == 400
    assert Documento.objects.count() == 0

    # Envío válido con comprobante obligatorio: solicitud + Documento(None) + Cobro PENDIENTE
    r_ok = anon.post(
        url_oblig,
        _payload_publico(
            tok,
            modalidad_cobro="MERCADO_PAGO",
            fecha_operacion_declarada="2026-10-20",
            numero_operacion_declarado="OP-EV-001",
            importe_operacion_declarado="10.500,00",
            archivo_comprobante=_pdf("pago_mp.pdf"),
        ),
    )
    assert r_ok.status_code == 302
    sol = SolicitudFacturacion.objects.get(evento_publico=ev_oblig)
    assert sol.presento_comprobante_pago is True
    assert sol.importe_operacion_declarado == Decimal("10500.00")
    doc = sol.documento_comprobante_inicial
    assert doc is not None
    assert doc.autor_id is None
    assert doc.procedencia == Documento.Procedencia.SOLICITANTE
    assert doc.tipo == Documento.Tipo.COMPROBANTE_COBRO
    cobro = CobroExterno.objects.get(solicitud=sol)
    assert cobro.actor_id is None
    assert cobro.procedencia == "SOLICITANTE"
    assert cobro.documento_id == doc.pk
    assert cobro.importe == Decimal("10500.00")
    assert cobro.resultado == "PENDIENTE"

    # Colisión uq_cobro_operacion_global devuelve error claro y no deja archivo ni solicitud
    tok2 = _extraer_token(anon.get(url_oblig).content.decode())
    docs_antes = Documento.objects.count()
    r_dup_op = anon.post(
        url_oblig,
        _payload_publico(
            tok2,
            modalidad_cobro="MERCADO_PAGO",
            fecha_operacion_declarada="2026-10-21",
            numero_operacion_declarado="OP-EV-001",
            importe_operacion_declarado="10.000,00",
            archivo_comprobante=_pdf("duplicado.pdf"),
        ),
    )
    assert r_dup_op.status_code == 400
    assert "ya está registrada" in r_dup_op.content.decode()
    assert Documento.objects.count() == docs_antes

    # Evento con comprobante opcional: No sin modalidad_cobro asigna CUENTA_CORRIENTE;
    # Sí exige modalidad_cobro efectivo (rechaza vacío y CUENTA_CORRIENTE)
    ev_opt = _crear_evento(
        creador,
        slug="evento-comp-opt",
        modo_importe=ModoImporteEvento.FIJO,
        importe_fijo=Decimal("8000.00"),
        comprobante_obligatorio=False,
    )
    url_opt = reverse("facturacion:evento_publico", args=[ev_opt.slug])
    html_opt_get = anon.get(url_opt).content.decode()
    assert "Nombre y apellido del solicitante" in html_opt_get
    assert 'value="CUENTA_CORRIENTE"' not in html_opt_get
    tok_opt = _extraer_token(html_opt_get)

    r_opt_si_vacio = anon.post(
        url_opt,
        _payload_publico(
            tok_opt,
            presento_comprobante_pago="True",
            modalidad_cobro="",
            fecha_operacion_declarada="2026-10-21",
            numero_operacion_declarado="OP-OPT-0",
            importe_operacion_declarado="8.000,00",
            archivo_comprobante=_pdf("opt_vacio.pdf"),
        ),
    )
    assert r_opt_si_vacio.status_code == 400
    assert "Seleccioná el medio de pago utilizado." in r_opt_si_vacio.content.decode()

    r_opt_cc = anon.post(
        url_opt,
        _payload_publico(
            tok_opt,
            presento_comprobante_pago="True",
            modalidad_cobro="CUENTA_CORRIENTE",
            fecha_operacion_declarada="2026-10-21",
            numero_operacion_declarado="OP-OPT-1",
            importe_operacion_declarado="8.000,00",
            archivo_comprobante=_pdf("opt.pdf"),
        ),
    )
    assert r_opt_cc.status_code == 400

    # No realizó el pago y no envía modalidad_cobro -> CUENTA_CORRIENTE automático + copy #310
    payload_no = _payload_publico(tok_opt, presento_comprobante_pago="False")
    payload_no.pop("modalidad_cobro", None)
    r_opt_no = anon.post(url_opt, payload_no)
    assert r_opt_no.status_code == 302
    sol_opt_no = SolicitudFacturacion.objects.get(evento_publico=ev_opt)
    assert sol_opt_no.presento_comprobante_pago is False
    assert sol_opt_no.modalidad_cobro == "CUENTA_CORRIENTE"
    html_conf_no = anon.get(r_opt_no["Location"]).content.decode()
    assert "<dt>Solicitante</dt>" in html_conf_no
    assert "<dt>Participante</dt>" not in html_conf_no
    assert "Guardá este comprobante de envío para tu referencia." not in html_conf_no
    assert "Guardá este número de solicitud y el enlace privado de seguimiento" in html_conf_no

    tok_opt_2 = _extraer_token(anon.get(url_opt).content.decode())
    r_opt_si = anon.post(
        url_opt,
        _payload_publico(
            tok_opt_2,
            presento_comprobante_pago="True",
            modalidad_cobro="NBCH",
            fecha_operacion_declarada="2026-10-21",
            numero_operacion_declarado="OP-OPT-1",
            importe_operacion_declarado="8.000,00",
            archivo_comprobante=_pdf("opt.pdf"),
        ),
    )
    assert r_opt_si.status_code == 302
    sol_opt = SolicitudFacturacion.objects.exclude(pk=sol_opt_no.pk).get(evento_publico=ev_opt)
    assert CobroExterno.objects.get(solicitud=sol_opt).resultado == "PENDIENTE"


def test_evento_borrador_cerrado_fuera_de_vigencia_o_inexistente_bloqueado(escenario):
    creador = escenario.usuarios["o"]
    hoy = timezone.localdate()
    anon = Client()

    ev_borrador = _crear_evento(creador, slug="ev-borrador", estado=EstadoEventoPublico.BORRADOR)
    ev_cerrado = _crear_evento(creador, slug="ev-cerrado", estado=EstadoEventoPublico.CERRADO)
    ev_futuro = _crear_evento(
        creador,
        slug="ev-futuro",
        estado=EstadoEventoPublico.ACTIVO,
        fecha_inicio=hoy + timedelta(days=2),
        fecha_fin=hoy + timedelta(days=5),
    )
    ev_vencido = _crear_evento(
        creador,
        slug="ev-vencido",
        estado=EstadoEventoPublico.ACTIVO,
        fecha_inicio=hoy - timedelta(days=5),
        fecha_fin=hoy - timedelta(days=1),
    )

    for slug in (
        ev_borrador.slug,
        ev_cerrado.slug,
        ev_futuro.slug,
        ev_vencido.slug,
        "slug-inexistente-xyz",
    ):
        url = reverse("facturacion:evento_publico", args=[slug])
        r_get = anon.get(url)
        assert r_get.status_code == 404
        html = r_get.content.decode()
        assert "Evento no disponible" in html
        assert "/cuentas/login" not in html
        assert 'id="app-nav"' not in html
        r_post = anon.post(url, {"correo_solicitante": "x@ejemplo.com"})
        assert r_post.status_code == 404

    assert SolicitudFacturacion.objects.count() == 0


def test_codigo_acceso_correcto_incorrecto_rotado_honeypot_y_rate_limit(escenario):
    creador = escenario.usuarios["o"]
    ev = _crear_evento(
        creador,
        slug="evento-con-clave",
        codigo_acceso="CLAVE-UTN-2026",
    )
    url = reverse("facturacion:evento_publico", args=[ev.slug])
    anon = Client()

    # Muestra paso de código, no el formulario
    html_gate = anon.get(url).content.decode()
    assert 'name="codigo_acceso"' in html_gate
    assert 'name="token_presentacion"' not in html_gate

    # Honeypot en código rechazado
    r_hp = anon.post(
        url, {"paso": "codigo", "codigo_acceso": "CLAVE-UTN-2026", "sitio_web": "http://spam.test"}
    )
    assert r_hp.status_code == 400
    assert 'name="codigo_acceso"' in anon.get(url).content.decode()

    # Código incorrecto rechazado
    r_bad = anon.post(url, {"paso": "codigo", "codigo_acceso": "INCORRECTA"})
    assert r_bad.status_code == 400
    assert "no es correcto" in r_bad.content.decode()

    # Código correcto autoriza sesión
    r_ok = anon.post(url, {"paso": "codigo", "codigo_acceso": "CLAVE-UTN-2026"})
    assert r_ok.status_code == 302
    html_form = anon.get(url).content.decode()
    assert 'name="token_presentacion"' in html_form

    # Honeypot en formulario rechazado sin crear solicitud
    tok = _extraer_token(html_form)
    r_hp_form = anon.post(url, _payload_publico(tok, sitio_web="bot-filled"))
    assert r_hp_form.status_code == 400
    assert SolicitudFacturacion.objects.count() == 0

    # Rotar código en servidor invalida inmediatamente la sesión anterior
    ev.establecer_codigo_acceso("NUEVA-CLAVE-2026")
    ev.save(update_fields=["codigo_acceso_hash"])
    html_post_rotacion = anon.get(url).content.decode()
    assert 'name="codigo_acceso"' in html_post_rotacion
    assert 'name="token_presentacion"' not in html_post_rotacion

    # Rate-limit sobre intentos de código y envíos POST
    cache.clear()
    with override_settings(EVENTO_PUBLICO_RL_CODIGO_MAX=2, EVENTO_PUBLICO_RL_ENVIO_MAX=2):
        c_rl = Client()
        assert c_rl.post(url, {"paso": "codigo", "codigo_acceso": "MAL1"}).status_code == 400
        assert c_rl.post(url, {"paso": "codigo", "codigo_acceso": "MAL2"}).status_code == 400
        r_429_cod = c_rl.post(url, {"paso": "codigo", "codigo_acceso": "NUEVA-CLAVE-2026"})
        assert r_429_cod.status_code == 429

        ev_rl = _crear_evento(creador, slug="evento-rl-envio")
        url_rl = reverse("facturacion:evento_publico", args=[ev_rl.slug])
        t1 = _extraer_token(c_rl.get(url_rl).content.decode())
        assert c_rl.post(url_rl, _payload_publico(t1)).status_code == 302
        t2 = _extraer_token(c_rl.get(url_rl).content.decode())
        assert c_rl.post(url_rl, _payload_publico(t2)).status_code == 302
        t3 = _extraer_token(c_rl.get(url_rl).content.decode())
        assert c_rl.post(url_rl, _payload_publico(t3)).status_code == 429


def test_aislamiento_y_ciclo_operativo_cooperadora_con_avisos(escenario):
    creador = escenario.usuarios["o"]
    for nombre_grupo in (
        "documentos_revision",
        "facturacion_verificacion_cobros",
        "facturacion_resolucion",
    ):
        creador.groups.add(Group.objects.get_or_create(name=nombre_grupo)[0])
    escenario.actores["o"] = actor_para_usuario(creador)
    ev = _crear_evento(
        creador,
        slug="congreso-operativo",
        importe_fijo=Decimal("25000.00"),
        comprobante_obligatorio=True,
    )
    url_pub = reverse("facturacion:evento_publico", args=[ev.slug])

    # Incluso visitando la URL pública con un usuario logueado, no muestra menú interno ni sesión
    sol_client = _client_para(escenario.usuarios["a"])
    html_pub_logueado = sol_client.get(url_pub).content.decode()
    assert 'id="app-nav"' not in html_pub_logueado
    assert "Cerrar sesión" not in html_pub_logueado

    # Presentación anónima con comprobante
    anon = Client()
    tok = _extraer_token(anon.get(url_pub).content.decode())
    r_sub = anon.post(
        url_pub,
        _payload_publico(
            tok,
            modalidad_cobro="BNA_COMUN",
            fecha_operacion_declarada="2026-10-22",
            numero_operacion_declarado="OP-COOP-290",
            importe_operacion_declarado="25.000,00",
            archivo_comprobante=_pdf("bna_290.pdf"),
        ),
    )
    assert r_sub.status_code == 302
    sol = SolicitudFacturacion.objects.get(evento_publico=ev)
    doc = sol.documento_comprobante_inicial
    cobro = CobroExterno.objects.get(solicitud=sol)

    # Otro cliente anónimo no ve la confirmación al pedir ?confirmado=1
    otro_anon = Client()
    r_otro_conf = otro_anon.get(f"{url_pub}?confirmado=1")
    assert r_otro_conf.status_code == 200
    assert f"#{sol.pk}" not in r_otro_conf.content.decode()
    assert "Lucía Gómez" not in r_otro_conf.content.decode()

    # Solicitante autenticado sin consultar_todas: 404 en detalle/archivo y ausente en bandeja
    assert sol_client.get(reverse("facturacion:detalle", args=[sol.pk])).status_code == 404
    assert sol_client.get(reverse("documentos:archivo", args=[doc.pk])).status_code == 404
    html_bandeja_sol = sol_client.get(reverse("facturacion:lista")).content.decode()
    assert "Lucía Gómez" not in html_bandeja_sol

    # incorporar() sigue cerrado a anónimos
    with pytest.raises((PermissionDenied, DocumentoNoVisible)):
        incorporar(
            actor=None,
            referencia=f"facturacion:{sol.pk}",
            archivo=_pdf("anon_ilegal.pdf"),
            tipo="COMPROBANTE_COBRO",
            procedencia="SOLICITANTE",
        )

    # Cooperadora recibió aviso interno y los hechos de cobro son visibles para avisos
    aviso_coop = Aviso.objects.filter(
        destinatario=escenario.usuarios["o"],
        tipo=TipoAviso.NUEVA_SOLICITUD_FACTURACION,
        solicitud_id=sol.pk,
    ).first()
    assert aviso_coop is not None
    assert hechos_facturacion(TipoAviso.COBRO_INFORMADO).filter(pk=cobro.pk).exists()
    assert hechos_facturacion_visibles(
        TipoAviso.COBRO_INFORMADO, escenario.actores["o"]
    ).filter(pk=cobro.pk).exists()
    assert generar_aviso_facturacion(TipoAviso.COBRO_INFORMADO, cobro.pk) >= 1

    # Cooperadora ve la solicitud filtrable por evento y muestra "Participante externo" sin fallos
    op = _client_para(escenario.usuarios["o"])
    html_bandeja_op = op.get(
        f"{reverse('facturacion:lista')}?origen=evento&evento={ev.pk}"
    ).content.decode()
    assert "Lucía Gómez" in html_bandeja_op
    assert ev.nombre in html_bandeja_op

    html_det = op.get(reverse("facturacion:detalle", args=[sol.pk])).content.decode()
    assert "Participante externo" in html_det
    assert "actor #None" not in html_det
    assert "actor #" not in html_det
    assert op.get(reverse("facturacion:exportar_pdf", args=[sol.pk])).status_code == 200

    # Revisión documental del respaldo con autor=None funciona sin fallos
    rev_url = reverse("documentos:revision", args=[doc.pk])
    assert op.get(rev_url).status_code == 200
    r_rev = op.post(rev_url, {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": "0"})
    assert r_rev.status_code == 302

    # Cooperadora puede observar (sin fallar por solicitante_actor_id no numérico)
    observar_solicitud_facturacion(
        actor=escenario.actores["o"],
        numero_publico=sol.pk,
        motivo="Verificamos dato fiscal.",
        version_esperada=sol.version_concurrencia,
    )
    sol.refresh_from_db()
    assert sol.estado == EstadoSolicitudFacturacion.OBSERVADA

    # Probamos facturar/verificar/cerrar en una segunda solicitud del evento
    tok2 = _extraer_token(anon.get(url_pub).content.decode())
    assert anon.post(
        url_pub,
        _payload_publico(
            tok2,
            modalidad_cobro="BNA_COMUN",
            fecha_operacion_declarada="2026-10-22",
            numero_operacion_declarado="OP-COOP-291",
            importe_operacion_declarado="25.000,00",
            archivo_comprobante=_pdf("bna_291.pdf"),
        ),
    ).status_code == 302
    sol2 = SolicitudFacturacion.objects.exclude(pk=sol.pk).get(evento_publico=ev)
    doc2 = sol2.documento_comprobante_inicial
    cobro2 = CobroExterno.objects.get(solicitud=sol2)

    assert op.post(
        reverse("documentos:revision", args=[doc2.pk]),
        {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": "0"},
    ).status_code == 302
    verificar_cobro(
        actor=escenario.actores["o"],
        numero=sol2.pk,
        cobro_id=cobro2.pk,
        datos={"resultado": "CONFIRMADO", "motivo": "Acreditado en extracto."},
    )
    comp = registrar_comprobante(
        actor=escenario.actores["o"],
        numero_publico=sol2.pk,
        datos={
            "tipo": "FACTURA",
            "cuit_emisor": "30712345671",
            "letra": "C",
            "punto_venta": 1,
            "numero": 2901,
            "fecha_emision": "2026-10-23",
            "importe": Decimal("25000.00"),
            "procedencia": "EXTERNO_XUBIO",
        },
        archivo_pdf=_pdf("factura_2901.pdf"),
    )
    assert op.post(
        reverse("documentos:revision", args=[comp.documento_id]),
        {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": "0"},
    ).status_code == 302

    rev_hash = diagnostico(sol2)["revision"]
    resolver_tramite(
        actor=escenario.actores["o"],
        numero=sol2.pk,
        accion="cerrar",
        revision_esperada=rev_hash,
    )
    sol2.refresh_from_db()
    assert sol2.estado == EstadoSolicitudFacturacion.CERRADA


def test_guardas_sql_y_migraciones_0014_0035_ida_y_vuelta_en_postgresql(escenario, datos):
    # Solicitud de facturación con cuenta (solicitante_actor_id numérico)
    sol_cuenta = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=datos,
        token_presentacion=emitir_token(escenario.actores["a"]),
    )

    # 1) SQL rechaza Documento con autor_id=NULL en trámite de facturación con cuenta
    with pytest.raises(IntegrityError, match="Autor nulo"), transaction.atomic():
        Documento.objects.create(
            solicitud_gasto=None,
            tramite_base=sol_cuenta.tramite_base,
            tipo=Documento.Tipo.COMPROBANTE_COBRO,
            procedencia=Documento.Procedencia.SOLICITANTE,
            archivo="documentos/test-sql-cuenta-null",
            nombre_original="f.pdf",
            formato="application/pdf",
            tamano=10,
            sha256="a" * 64,
            autor=None,
        )

    # 2) SQL rechaza EventoFacturacion con actor_id=NULL en trámite con cuenta
    with pytest.raises(IntegrityError, match="Actor nulo"), transaction.atomic():
        EventoFacturacion.objects.create(
            solicitud=sol_cuenta,
            actor=None,
            tipo_evento="PRESENTACION",
            estado_resultante=EstadoSolicitudFacturacion.PRESENTADA,
        )

    # 3) SQL rechaza CobroExterno con actor_id=NULL en trámite con cuenta
    doc_cuenta = incorporar(
        actor=escenario.actores["a"],
        referencia=f"facturacion:{sol_cuenta.pk}",
        archivo=_pdf("doc_cuenta.pdf"),
        tipo="COMPROBANTE_COBRO",
        procedencia="SOLICITANTE",
    )
    with pytest.raises(IntegrityError, match="Actor nulo"), transaction.atomic():
        CobroExterno.objects.create(
            solicitud=sol_cuenta,
            medio="BNA_COMUN",
            numero_operacion="SQL-NULL-CUENTA",
            fecha_operacion=timezone.localdate(),
            importe=Decimal("100.00"),
            documento=doc_cuenta,
            actor=None,
            procedencia="SOLICITANTE",
        )

    # 4) SQL rechaza Documento con autor_id=NULL en circuito GASTO
    gasto = crear_gasto_sintetico(
        solicitante=escenario.usuarios["a"],
        concepto="Compra sintética",
        monto_estimado=Decimal("500.00"),
    )
    base_gasto = gasto.tramite_base
    with pytest.raises(IntegrityError, match="Autor nulo"), transaction.atomic():
        Documento.objects.create(
            solicitud_gasto=gasto,
            tramite_base=base_gasto,
            tipo=Documento.Tipo.ANEXO_SOLICITUD,
            procedencia=Documento.Procedencia.SOLICITANTE,
            archivo="documentos/test-sql-gasto-null",
            nombre_original="g.pdf",
            formato="application/pdf",
            tamano=10,
            sha256="b" * 64,
            autor=None,
        )

    # 5) En evento, SQL rechaza NULL indebidos y permite corrección de cobro externo
    ev = _crear_evento(
        escenario.usuarios["o"],
        slug="ev-sql-test",
        comprobante_obligatorio=True,
    )
    anon = Client()
    url_ev = reverse("facturacion:evento_publico", args=[ev.slug])
    tok = _extraer_token(anon.get(url_ev).content.decode())
    assert anon.post(
        url_ev,
        _payload_publico(
            tok,
            modalidad_cobro="BNA_COMUN",
            fecha_operacion_declarada="2026-10-22",
            numero_operacion_declarado="SQL-EV-1",
            importe_operacion_declarado="15.000,00",
            archivo_comprobante=_pdf("ev_sql.pdf"),
        ),
    ).status_code == 302
    sol_ev = SolicitudFacturacion.objects.get(evento_publico=ev)
    cobro_ev = CobroExterno.objects.get(solicitud=sol_ev)

    # EventoFacturacion OBSERVACION con actor=None rechazado incluso en evento
    with pytest.raises(IntegrityError, match="Actor nulo"), transaction.atomic():
        EventoFacturacion.objects.create(
            solicitud=sol_ev,
            actor=None,
            tipo_evento="OBSERVACION",
            estado_resultante=EstadoSolicitudFacturacion.OBSERVADA,
        )

    # Documento EXTERNO_BANCO o FACTURA_EMITIDA_XUBIO con autor=None rechazado incluso en evento
    with pytest.raises(IntegrityError, match="Autor nulo"), transaction.atomic():
        Documento.objects.create(
            solicitud_gasto=None,
            tramite_base=sol_ev.tramite_base,
            tipo=Documento.Tipo.COMPROBANTE_COBRO,
            procedencia=Documento.Procedencia.EXTERNO_BANCO,
            archivo="documentos/test-sql-ev-banco-null",
            nombre_original="banco.pdf",
            formato="application/pdf",
            tamano=10,
            sha256="c" * 64,
            autor=None,
        )

    # Corrección de cobro externo con actor=None y solicitante evento:% permitida en SQL
    with transaction.atomic():
        CobroExterno.objects.filter(pk=cobro_ev.pk).update(sustituido=True)
        doc_reemplazo = incorporar_externo_evento(
            tramite_base=sol_ev.tramite_base,
            archivo=_pdf("ev_sql_v2.pdf"),
            tipo=Documento.Tipo.COMPROBANTE_COBRO,
            reemplaza_id=cobro_ev.documento_id,
        )
        cobro_corr = CobroExterno.objects.create(
            solicitud=sol_ev,
            medio="BNA_COMUN",
            numero_operacion="SQL-EV-1-CORR",
            fecha_operacion=timezone.localdate(),
            importe=Decimal("15000.00"),
            documento=doc_reemplazo,
            actor=None,
            procedencia="SOLICITANTE",
            reemplaza=cobro_ev,
            motivo_correccion="Corrección de número de operación por participante externo.",
        )
        assert cobro_corr.actor_id is None
        assert cobro_corr.reemplaza_id == cobro_ev.pk

    # 6) Migraciones documentos/0014 y facturacion/0035 ida y vuelta en PostgreSQL
    # Primero verificamos que con filas NULL presentes, revertir falla de forma segura
    executor = MigrationExecutor(connection)
    finales = executor.loader.graph.leaf_nodes()
    with pytest.raises(Exception, match="actor nulo"):
        MigrationExecutor(connection).migrate(
            [("facturacion", "0034_eventos_publicos_facturacion")]
        )

    # Limpiamos filas sintéticas con actor/autor NULL para probar reversa completa y reaplicación
    with connection.cursor() as cur:
        cur.execute("ALTER TABLE facturacion_cobroexterno DISABLE TRIGGER ALL")
        cur.execute("ALTER TABLE facturacion_eventofacturacion DISABLE TRIGGER ALL")
        cur.execute("ALTER TABLE documentos_documento DISABLE TRIGGER ALL")
        cur.execute("ALTER TABLE facturacion_solicitudfacturacion DISABLE TRIGGER ALL")
        try:
            cur.execute("DELETE FROM facturacion_cobroexterno WHERE actor_id IS NULL")
            cur.execute("DELETE FROM facturacion_eventofacturacion WHERE actor_id IS NULL")
            cur.execute(
                "UPDATE facturacion_solicitudfacturacion "
                "SET presento_comprobante_pago = FALSE, "
                "documento_comprobante_inicial_id = NULL "
                "WHERE id = %s",
                [sol_ev.pk],
            )
            cur.execute("DELETE FROM documentos_documento WHERE autor_id IS NULL")
        finally:
            cur.execute("ALTER TABLE facturacion_solicitudfacturacion ENABLE TRIGGER ALL")
            cur.execute("ALTER TABLE documentos_documento ENABLE TRIGGER ALL")
            cur.execute("ALTER TABLE facturacion_eventofacturacion ENABLE TRIGGER ALL")
            cur.execute("ALTER TABLE facturacion_cobroexterno ENABLE TRIGGER ALL")

    try:
        MigrationExecutor(connection).migrate(
            [("facturacion", "0034_eventos_publicos_facturacion")]
        )
        MigrationExecutor(connection).migrate([("documentos", "0013_indice_documento_sha256")])

        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT is_nullable FROM information_schema.columns
                WHERE table_name = 'documentos_documento' AND column_name = 'autor_id'
                """
            )
            assert cur.fetchone() == ("NO",)
            cur.execute(
                """
                SELECT is_nullable FROM information_schema.columns
                WHERE table_name = 'facturacion_eventofacturacion' AND column_name = 'actor_id'
                """
            )
            assert cur.fetchone() == ("NO",)
            cur.execute(
                """
                SELECT is_nullable FROM information_schema.columns
                WHERE table_name = 'facturacion_cobroexterno' AND column_name = 'actor_id'
                """
            )
            assert cur.fetchone() == ("NO",)
            cur.execute(
                """
                SELECT proname FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND proname = 'facturacion_validar_evento_actor'
                """
            )
            assert cur.fetchone() is None

        # Reaplicar hasta finales (documentos/0014 + facturacion/0035)
        MigrationExecutor(connection).migrate(finales)
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT is_nullable FROM information_schema.columns
                WHERE table_name = 'documentos_documento' AND column_name = 'autor_id'
                """
            )
            assert cur.fetchone() == ("YES",)
            cur.execute(
                """
                SELECT is_nullable FROM information_schema.columns
                WHERE table_name = 'facturacion_cobroexterno' AND column_name = 'actor_id'
                """
            )
            assert cur.fetchone() == ("YES",)
            cur.execute(
                """
                SELECT proname FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND proname = 'facturacion_validar_evento_actor'
                """
            )
            assert cur.fetchone() == ("facturacion_validar_evento_actor",)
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


def test_browser_290_publico_viewports_teclado_y_sin_js(escenario, live_server, tmp_path):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    ev = _crear_evento(
        escenario.usuarios["o"],
        slug="congreso-browser-290",
        nombre="Congreso Playwright 2026",
        modo_importe=ModoImporteEvento.FIJO,
        importe_fijo=Decimal("18500.00"),
        comprobante_obligatorio=True,
        codigo_acceso="CLAVE-BRW-290",
    )
    pdf_js = tmp_path / "comp_js_290.pdf"
    pdf_js.write_bytes(_PDF_BYTES)
    pdf_nojs = tmp_path / "comp_nojs_290.pdf"
    pdf_nojs.write_bytes(_PDF_BYTES)

    url_pub = f"{live_server.url}{reverse('facturacion:evento_publico', args=[ev.slug])}"

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1) Escritorio 1280x800 + teclado (código -> alta con comprobante -> confirmación)
            ctx_d = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx_d.new_page()
            page.goto(url_pub, wait_until="networkidle")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert page.locator("#app-nav").count() == 0

            btn_cont = page.locator('button[type="submit"]:has-text("Continuar al formulario")')
            box_btn = btn_cont.bounding_box()
            assert 32 <= box_btn["height"] <= 38

            # Ingreso de código por teclado (focus + type + Enter)
            input_cod = page.locator("#id_codigo_acceso")
            box_cod = input_cod.bounding_box()
            assert 32 <= box_cod["height"] <= 38
            input_cod.focus()
            page.keyboard.type("CLAVE-BRW-290")
            with page.expect_navigation(wait_until="networkidle"):
                page.keyboard.press("Enter")

            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert "$ 18.500,00" in page.content()
            box_mail = page.locator("#id_correo_solicitante").bounding_box()
            assert 32 <= box_mail["height"] <= 38

            page.fill("#id_correo_solicitante", "desktop290@ejemplo.edu.ar")
            page.fill("#id_nombre_solicitante", "Martín Pérez")
            page.fill("#id_cuit_receptor", "20123456786")
            page.fill("#id_nombre_receptor", "Martín Pérez")
            page.select_option("#id_condicion_iva", "CONSUMIDOR_FINAL")
            page.fill("#id_detalle_factura", "Inscripción escritorio")
            page.select_option("#id_modalidad_cobro", "MERCADO_PAGO")
            page.fill("#id_fecha_operacion_declarada", "2026-10-24")
            page.fill("#id_numero_operacion_declarado", "BRW-290-JS")
            page.set_input_files("#id_archivo_comprobante", str(pdf_js))

            btn_enviar = page.locator('button[type="submit"]:has-text("Enviar solicitud")')
            assert 32 <= btn_enviar.bounding_box()["height"] <= 38
            btn_enviar.focus()
            with page.expect_navigation(wait_until="networkidle"):
                page.keyboard.press("Enter")

            assert "Recibimos tu solicitud de facturación" in page.content()
            assert "BRW-290-JS" in page.content()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            ctx_d.close()

            # 2) Móvil 390x844 (overflow 0, controles táctiles >= 44px)
            ctx_m = browser.new_context(
                viewport={"width": 390, "height": 844},
                has_touch=True,
                is_mobile=True,
            )
            page_m = ctx_m.new_page()
            page_m.goto(url_pub, wait_until="networkidle")
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert page_m.locator("#id_codigo_acceso").bounding_box()["height"] >= 44
            assert (
                page_m.locator('button[type="submit"]:has-text("Continuar al formulario")')
                .bounding_box()["height"]
                >= 44
            )
            page_m.fill("#id_codigo_acceso", "CLAVE-BRW-290")
            with page_m.expect_navigation(wait_until="networkidle"):
                page_m.click('button[type="submit"]:has-text("Continuar al formulario")')
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert page_m.locator("#id_correo_solicitante").bounding_box()["height"] >= 44
            assert page_m.locator("#id_condicion_iva").bounding_box()["height"] >= 44
            assert (
                page_m.locator('button[type="submit"]:has-text("Enviar solicitud")')
                .bounding_box()["height"]
                >= 44
            )
            ctx_m.close()

            # 3) Sin JavaScript (acceso con código -> alta pública con comprobante -> confirmación)
            ctx_nojs = browser.new_context(
                viewport={"width": 1280, "height": 800},
                java_script_enabled=False,
            )
            page_n = ctx_nojs.new_page()
            page_n.goto(url_pub, wait_until="networkidle")
            assert page_n.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page_n.fill("#id_codigo_acceso", "CLAVE-BRW-290")
            with page_n.expect_navigation(wait_until="networkidle"):
                page_n.click('button[type="submit"]:has-text("Continuar al formulario")')

            assert page_n.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page_n.fill("#id_correo_solicitante", "nojs290@ejemplo.edu.ar")
            page_n.fill("#id_nombre_solicitante", "Sofía Morales")
            page_n.fill("#id_cuit_receptor", "20123456786")
            page_n.fill("#id_nombre_receptor", "Sofía Morales")
            page_n.select_option("#id_condicion_iva", "CONSUMIDOR_FINAL")
            page_n.fill("#id_detalle_factura", "Inscripción sin JS")
            page_n.select_option("#id_modalidad_cobro", "BNA_COMUN")
            page_n.fill("#id_fecha_operacion_declarada", "2026-10-24")
            page_n.fill("#id_numero_operacion_declarado", "BRW-290-NOJS")
            page_n.fill("#id_importe_operacion_declarado", "18.500,00")
            page_n.set_input_files("#id_archivo_comprobante", str(pdf_nojs))
            with page_n.expect_navigation(wait_until="networkidle"):
                page_n.click('button[type="submit"]:has-text("Enviar solicitud")')

            assert "Recibimos tu solicitud de facturación" in page_n.content()
            assert "BRW-290-NOJS" in page_n.content()
            assert page_n.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            ctx_nojs.close()
        finally:
            browser.close()

    assert SolicitudFacturacion.objects.filter(
        evento_publico=ev, numero_operacion_declarado="BRW-290-JS"
    ).exists()
    assert SolicitudFacturacion.objects.filter(
        evento_publico=ev, numero_operacion_declarado="BRW-290-NOJS"
    ).exists()


def test_browser_310_pago_opcional_teclado_sin_js_y_url_absoluta_abm(escenario, live_server):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    operador = escenario.usuarios["o"]
    ev = _crear_evento(
        operador,
        slug="congreso-browser-310",
        nombre="Congreso Hotfix 310",
        modo_importe=ModoImporteEvento.FIJO,
        importe_fijo=Decimal("15000.00"),
        comprobante_obligatorio=False,
    )
    url_pub = f"{live_server.url}{reverse('facturacion:evento_publico', args=[ev.slug])}"
    url_abm_lista = f"{live_server.url}{reverse('facturacion:eventos_lista')}"
    url_abm_editar = f"{live_server.url}{reverse('facturacion:eventos_editar', args=[ev.pk])}"

    # Preparamos cookie de sesión del operador para inspeccionar ABM en el navegador
    cli_op = _client_para(operador)
    cookie_sesion = cli_op.cookies["sessionid"].value

    with (
        override_settings(AVISOS_PUBLIC_BASE_URL="https://cooperadora.ejemplo.edu.ar"),
        sync_playwright() as p,
    ):
        url_abs_esperada = (
            "https://cooperadora.ejemplo.edu.ar/facturacion/eventos/congreso-browser-310/"
        )
        browser = _lanzar_navegador(p)
        try:
            # 1) Escritorio 1280x800 + teclado: ocultar modalidad_cobro al elegir No + ABM URL
            ctx_d = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx_d.new_page()
            page.goto(url_pub, wait_until="networkidle")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert "Nombre y apellido del solicitante" in page.content()

            # Con pago opcional, al inicio modalidad_cobro está oculto y deshabilitado
            assert page.locator("#id_modalidad_cobro").is_hidden()
            assert page.locator("#id_modalidad_cobro").is_disabled()

            # Elegir Sí muestra y habilita modalidad_cobro; elegir No lo oculta y deshabilita
            page.select_option("#id_presento_comprobante_pago", "True")
            assert page.locator("#id_modalidad_cobro").is_visible()
            assert page.locator("#id_modalidad_cobro").is_enabled()

            page.select_option("#id_presento_comprobante_pago", "False")
            assert page.locator("#id_modalidad_cobro").is_hidden()
            assert page.locator("#id_modalidad_cobro").is_disabled()

            page.fill("#id_correo_solicitante", "desk310@ejemplo.edu.ar")
            page.fill("#id_nombre_solicitante", "Valeria Sosa")
            page.fill("#id_cuit_receptor", "20123456786")
            page.fill("#id_nombre_receptor", "Valeria Sosa")
            page.select_option("#id_condicion_iva", "CONSUMIDOR_FINAL")
            page.fill("#id_detalle_factura", "Inscripción sin pago previo JS")

            btn_enviar = page.locator('button[type="submit"]:has-text("Enviar solicitud")')
            btn_enviar.focus()
            with page.expect_navigation(wait_until="networkidle"):
                page.keyboard.press("Enter")

            html_conf = page.content()
            assert "Recibimos tu solicitud de facturación" in html_conf
            assert "<dt>Solicitante</dt>" in html_conf
            assert "Guardá este número de solicitud y el enlace privado de seguimiento" in html_conf
            assert "Guardá este comprobante de envío para tu referencia." not in html_conf
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

            # Verificar URL absoluta en ABM (listado y edición) en 1280x800
            ctx_d.add_cookies(
                [{"name": "sessionid", "value": cookie_sesion, "url": live_server.url}]
            )
            page.goto(url_abm_lista, wait_until="networkidle")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert url_abs_esperada in page.content()
            assert (
                page.locator(f'button.btn-copy[data-copy="{url_abs_esperada}"]').count() >= 1
            )
            page.goto(url_abm_editar, wait_until="networkidle")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert url_abs_esperada in page.content()
            assert (
                page.locator(f'button.btn-copy[data-copy="{url_abs_esperada}"]').count() == 1
            )
            ctx_d.close()

            # 2) Móvil 390x844: overflow 0 y controles táctiles >= 44 px (público + ABM)
            ctx_m = browser.new_context(
                viewport={"width": 390, "height": 844},
                has_touch=True,
                is_mobile=True,
            )
            ctx_m.add_cookies(
                [{"name": "sessionid", "value": cookie_sesion, "url": live_server.url}]
            )
            page_m = ctx_m.new_page()
            page_m.goto(url_pub, wait_until="networkidle")
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert page_m.locator("#id_presento_comprobante_pago").bounding_box()["height"] >= 44
            assert (
                page_m.locator('button[type="submit"]:has-text("Enviar solicitud")')
                .bounding_box()["height"]
                >= 44
            )
            page_m.goto(url_abm_lista, wait_until="networkidle")
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert url_abs_esperada in page_m.content()
            assert (
                page_m.locator(f'button.btn-copy[data-copy="{url_abs_esperada}"]')
                .first.bounding_box()["height"]
                >= 44
            )
            page_m.goto(url_abm_editar, wait_until="networkidle")
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert (
                page_m.locator(f'button.btn-copy[data-copy="{url_abs_esperada}"]')
                .bounding_box()["height"]
                >= 44
            )
            ctx_m.close()

            # 3) Sin JavaScript: elegir No sin tocar medio de pago, enviar alta y confirmar
            ctx_nojs = browser.new_context(
                viewport={"width": 1280, "height": 800},
                java_script_enabled=False,
            )
            page_n = ctx_nojs.new_page()
            page_n.goto(url_pub, wait_until="networkidle")
            assert page_n.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page_n.fill("#id_correo_solicitante", "nojs310@ejemplo.edu.ar")
            page_n.fill("#id_nombre_solicitante", "Nicolás Romero")
            page_n.fill("#id_cuit_receptor", "20123456786")
            page_n.fill("#id_nombre_receptor", "Nicolás Romero")
            page_n.select_option("#id_condicion_iva", "CONSUMIDOR_FINAL")
            page_n.fill("#id_detalle_factura", "Inscripción sin JS ni pago")
            page_n.select_option("#id_presento_comprobante_pago", "False")
            # No tocamos #id_modalidad_cobro (permanece en "Seleccioná…")
            with page_n.expect_navigation(wait_until="networkidle"):
                page_n.click('button[type="submit"]:has-text("Enviar solicitud")')

            html_nojs_conf = page_n.content()
            assert "Recibimos tu solicitud de facturación" in html_nojs_conf
            assert "Nicolás Romero" in html_nojs_conf
            assert "<dt>Solicitante</dt>" in html_nojs_conf
            assert page_n.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            ctx_nojs.close()
        finally:
            browser.close()

    sol_js = SolicitudFacturacion.objects.get(
        evento_publico=ev, correo_solicitante="desk310@ejemplo.edu.ar"
    )
    assert sol_js.presento_comprobante_pago is False
    assert sol_js.modalidad_cobro == "CUENTA_CORRIENTE"

    sol_nojs = SolicitudFacturacion.objects.get(
        evento_publico=ev, correo_solicitante="nojs310@ejemplo.edu.ar"
    )
    assert sol_nojs.presento_comprobante_pago is False
    assert sol_nojs.modalidad_cobro == "CUENTA_CORRIENTE"
