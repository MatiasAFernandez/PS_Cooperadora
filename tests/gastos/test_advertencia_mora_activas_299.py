"""Pruebas integrales de Issue #299: advertencia de mora y confirmación en solicitudes activas."""

from __future__ import annotations

import os
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from documentos.models import Documento, RevisionDocumento
from documentos.revision import revisar
from documentos.services import incorporar
from gastos.contracts import OpcionDocumental
from gastos.deuda_documental import DeudaDocumentalBloqueoError
from gastos.excepciones_deuda import otorgar_excepcion_deuda
from gastos.models import (
    CierreGasto,
    ConfiguracionMoraGastos,
    DecisionGasto,
    EstadoSolicitud,
    EventoPagoExterno,
    PagoExterno,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.payments import (
    PaymentInvalidInputError,
    rectificar_pago_externo,
    registrar_pago_externo,
)
from gastos.services import (
    InvalidDecisionInputError,
    cerrar_solicitud_gasto,
    contar_rendiciones_vencidas_solicitante,
    crear_solicitud_gasto,
    decide_expense,
    evaluar_requisitos_cierre,
)
from gastos.views_detalle import _solicitud_detail_context
from gastos.views_pagos import SolicitudGastoPagoView
from identidad.models import (
    AlcanceBloqueoPresentacion,
    CambioBloqueoPresentacion,
    TipoCambioPermiso,
)
from identidad.services import Actor, actor_para_usuario
from tests.soporte_gastos import asegurar_centro_costo_activo, crear_gasto_sintetico
from tests.soporte_identidad import activar_identidad_local, asegurar_cuenta_local
from tests.soporte_pagos import pdf_comprobante

User = get_user_model()


def _con_grupos(user: Any, *grupos: str) -> Actor:
    for nombre in grupos:
        user.groups.add(Group.objects.get_or_create(name=nombre)[0])
    actor = actor_para_usuario(user)
    assert actor is not None
    return actor


def _crear_usuario_con_grupos(
    username: str,
    *grupos: str,
    first_name: str = "Persona",
    last_name: str = "Sintética",
    email: str | None = None,
) -> tuple[Any, Actor]:
    user = User.objects.create_user(
        username=username,
        email=email or f"{username}@ejemplo.invalid",
        password=f"ClaveSintetica!{uuid.uuid4().hex[:8]}",
        first_name=first_name,
        last_name=last_name,
    )
    asegurar_cuenta_local(user)
    actor = _con_grupos(user, *grupos)
    return user, actor


def _registrar_compra_directa_pagada(
    *,
    solicitante: Any,
    pagador_actor: Actor,
    fake_document_provider: Any,
    concepto: str,
    fecha_pago: Any,
    monto_bruto: str = "35000.00",
    confirmar_con_mora: bool = True,
) -> tuple[SolicitudGasto, PagoExterno]:
    solicitud = crear_gasto_sintetico(
        concepto=concepto,
        monto_estimado=Decimal(monto_bruto),
        unidad_requirente="",
        solicitante=solicitante,
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    pago = registrar_pago_externo(
        actor=pagador_actor,
        solicitud_id=solicitud.pk,
        monto_bruto=monto_bruto,
        monto_retencion_atp="0.00",
        fecha_pago=fecha_pago,
        referencia_externa=f"TRF-{uuid.uuid4().hex[:8].upper()}",
        referencia_documental=f"doc-respaldo-{uuid.uuid4().hex[:8]}",
        comprobante_bancario=pdf_comprobante(f"comp_{uuid.uuid4().hex[:6]}.pdf"),
        document_provider=fake_document_provider(),
        confirmar_con_mora=confirmar_con_mora,
    )
    return solicitud, pago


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


def _crear_contexto(
    browser: Any,
    live_server: Any,
    session_id: str,
    *,
    width: int,
    height: int,
    color_scheme: str = "light",
    java_script_enabled: bool = True,
) -> Any:
    host = live_server.url.split("://")[1].split(":")[0]
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=color_scheme,
        java_script_enabled=java_script_enabled,
    )
    context.route("https://fonts.googleapis.com/**", lambda route: route.abort())
    context.route("https://fonts.gstatic.com/**", lambda route: route.abort())
    context.add_cookies(
        [{"name": "sessionid", "value": session_id, "domain": host, "path": "/"}]
    )
    return context


# ---------------------------------------------------------------------------
# 1. Advertencia en detalle, enlace condicionado y ?titular= en deuda documental
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_advertencia_detalle_por_estado_rol_permiso_y_enlace_titular(
    fake_document_provider: Any,
) -> None:
    """Cubre visibilidad en solicitudes activas/inactivas, enlace condicionado y ?titular=."""
    hoy = timezone.localdate()
    solicitante, _ = _crear_usuario_con_grupos(
        "sol_299_ui",
        "gastos_solicitante",
        first_name="Clara",
        last_name="Solicitante",
    )
    otro_sol, _ = _crear_usuario_con_grupos(
        "sol_299_otro",
        "gastos_solicitante",
        first_name="Diego",
        last_name="EnPlazo",
    )
    op_user, op_actor = _crear_usuario_con_grupos(
        "op_299_ui",
        "gastos_operacion",
        "gastos_pago",
        "documentos_aporte",
        "documentos_metadatos",
        "documentos_revision",
        "gastos_cierre",
    )

    # 2 compras directas vencidas del solicitante y 1 compra en plazo de otro solicitante
    sol_vencida_1, _ = _registrar_compra_directa_pagada(
        solicitante=solicitante,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Compra vencida 1",
        fecha_pago=(hoy - timedelta(days=45)).isoformat(),
    )
    _registrar_compra_directa_pagada(
        solicitante=solicitante,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Compra vencida 2",
        fecha_pago=(hoy - timedelta(days=30)).isoformat(),
    )
    _registrar_compra_directa_pagada(
        solicitante=otro_sol,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Compra en plazo",
        fecha_pago=(hoy - timedelta(days=1)).isoformat(),
    )

    client_op = Client()
    client_op.force_login(op_user)
    client_sol = Client()
    client_sol.force_login(solicitante)

    url_deuda = reverse("gastos:deuda_documental")
    enlace_esperado = (
        f"{url_deuda}?titular={solicitante.pk}#titular-{solicitante.pk}"
    )

    # Activas: PRESENTADA, POSTERGADA, ACEPTADA sin pago -> banner con "2" y enlace
    for estado in (
        EstadoSolicitud.PRESENTADA,
        EstadoSolicitud.POSTERGADA,
        EstadoSolicitud.ACEPTADA,
    ):
        solicitud = crear_gasto_sintetico(
            concepto=f"Activa {estado}",
            monto_estimado=Decimal("12000.00"),
            solicitante=solicitante,
            estado=estado,
            tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        )
        resp = client_op.get(reverse("gastos:detalle", kwargs={"pk": solicitud.pk}))
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert resp.context["mora_solicitante_vencidas"] == 2
        assert 'id="advertencia-mora-solicitante"' in html
        assert "2" in html
        assert "rendiciones vencidas" in html
        assert enlace_esperado in html
        if estado in (EstadoSolicitud.PRESENTADA, EstadoSolicitud.POSTERGADA):
            assert 'id="id_confirmar_con_mora"' in html
            assert 'checked' not in html.split('id="id_confirmar_con_mora"')[1].split(">")[0]
        else:
            assert 'id="id_confirmar_con_mora"' not in html

    # La propia compra directa vencida excluye su propio pk (ve sólo la otra vencida = 1)
    resp_propia_vencida = client_op.get(
        reverse("gastos:detalle", kwargs={"pk": sol_vencida_1.pk})
    )
    assert resp_propia_vencida.status_code == 200
    assert resp_propia_vencida.context["mora_solicitante_vencidas"] == 1
    assert "rendición vencida" in resp_propia_vencida.content.decode("utf-8")

    # Solicitante propio NO ve el bloque operativo de advertencia
    sol_presentada = crear_gasto_sintetico(
        concepto="Vista solicitante",
        monto_estimado=Decimal("10000.00"),
        solicitante=solicitante,
        estado=EstadoSolicitud.PRESENTADA,
    )
    resp_sol = client_sol.get(reverse("gastos:detalle", kwargs={"pk": sol_presentada.pk}))
    assert resp_sol.status_code == 200
    assert resp_sol.context["mora_solicitante_vencidas"] == 0
    assert 'id="advertencia-mora-solicitante"' not in resp_sol.content.decode("utf-8")

    # Sin gastos.consultar_todas: advertencia visible pero SIN enlace ni URL
    actor_sin_consulta = Actor(
        subject_id=op_user.pk,
        capabilities=frozenset({"gastos.decidir", "gastos.registrar_pago"}),
    )
    ctx_sin_consulta = _solicitud_detail_context(actor_sin_consulta, sol_presentada)
    assert ctx_sin_consulta["mora_solicitante_vencidas"] == 2
    assert ctx_sin_consulta["puede_consultar_deuda_documental"] is False
    from django.template.loader import render_to_string

    html_sin_consulta = render_to_string("gastos/solicitud_detail.html", ctx_sin_consulta)
    assert 'id="advertencia-mora-solicitante"' in html_sin_consulta
    assert url_deuda not in html_sin_consulta
    assert "Consultar rendiciones vencidas" not in html_sin_consulta

    # Solicitante con sólo rendiciones en plazo (0 vencidas) -> sin banner
    sol_en_plazo = crear_gasto_sintetico(
        concepto="Activa en plazo",
        monto_estimado=Decimal("8000.00"),
        solicitante=otro_sol,
        estado=EstadoSolicitud.PRESENTADA,
    )
    resp_plazo = client_op.get(reverse("gastos:detalle", kwargs={"pk": sol_en_plazo.pk}))
    assert resp_plazo.status_code == 200
    assert resp_plazo.context["mora_solicitante_vencidas"] == 0
    assert 'id="advertencia-mora-solicitante"' not in resp_plazo.content.decode("utf-8")

    # RECHAZADA -> sin banner
    sol_rechazada = crear_gasto_sintetico(
        concepto="Rechazada",
        monto_estimado=Decimal("9000.00"),
        solicitante=solicitante,
        estado=EstadoSolicitud.RECHAZADA,
    )
    resp_rech = client_op.get(reverse("gastos:detalle", kwargs={"pk": sol_rechazada.pk}))
    assert resp_rech.status_code == 200
    assert resp_rech.context["mora_solicitante_vencidas"] == 0
    assert 'id="advertencia-mora-solicitante"' not in resp_rech.content.decode("utf-8")

    # CERRADA -> sin banner
    sol_cerrada, pago_cerr = _registrar_compra_directa_pagada(
        solicitante=solicitante,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Cerrada",
        fecha_pago=(hoy - timedelta(days=2)).isoformat(),
    )
    factura = incorporar(
        actor=op_actor,
        referencia=f"gastos:{sol_cerrada.pk}",
        archivo=pdf_comprobante("factura_cerrada.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
    )
    revisar(
        actor=op_actor,
        documento_id=factura.pk,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
        revision_esperada=0,
    )
    revisar(
        actor=op_actor,
        documento_id=pago_cerr.comprobante_bancario_id,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
        revision_esperada=0,
    )
    ev = evaluar_requisitos_cierre(sol_cerrada)
    cerrar_solicitud_gasto(
        actor=op_actor,
        solicitud_id=sol_cerrada.pk,
        expected_version=sol_cerrada.version,
        huella_cierre=ev.huella_cierre,
    )
    resp_cerr = client_op.get(reverse("gastos:detalle", kwargs={"pk": sol_cerrada.pk}))
    assert resp_cerr.status_code == 200
    assert resp_cerr.context["mora_solicitante_vencidas"] == 0
    assert 'id="advertencia-mora-solicitante"' not in resp_cerr.content.decode("utf-8")

    # Apertura directa en deuda_documental.html con ?titular=<id> e ignorando inválidos
    resp_deuda = client_op.get(f"{url_deuda}?titular={solicitante.pk}")
    assert resp_deuda.status_code == 200
    assert resp_deuda.context["titular_abierto_id"] == solicitante.pk
    html_deuda = resp_deuda.content.decode("utf-8")
    assert f'id="titular-{solicitante.pk}"' in html_deuda
    assert f'<details id="titular-{solicitante.pk}"' in html_deuda
    frag_sol = html_deuda.split(f'id="titular-{solicitante.pk}"')[1].split(">")[0]
    assert " open" in frag_sol
    frag_otro = html_deuda.split(f'id="titular-{otro_sol.pk}"')[1].split(">")[0]
    assert " open" not in frag_otro

    for invalido in ("0", "-1", "abc", "١٢", "9" * 40):
        resp_inv = client_op.get(f"{url_deuda}?titular={invalido}")
        assert resp_inv.status_code == 200
        assert resp_inv.context["titular_abierto_id"] is None


# ---------------------------------------------------------------------------
# 2. Validación en servidor de decisiones (decide_expense + POST /decidir/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_decision_servidor_bloquea_aceptar_sin_confirmacion_y_permite_otras_acciones(
    fake_document_provider: Any,
) -> None:
    """Cubre aceptar (400/TOCTOU/302) y no bloqueo en observar/postergar/rechazar/revertir."""
    hoy = timezone.localdate()
    solicitante, _ = _crear_usuario_con_grupos("sol_299_dec", "gastos_solicitante")
    op_user, op_actor = _crear_usuario_con_grupos(
        "op_299_dec",
        "gastos_operacion",
        "gastos_pago",
        "documentos_aporte",
        "documentos_metadatos",
    )

    # 1 rendición vencida
    _registrar_compra_directa_pagada(
        solicitante=solicitante,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Compra vencida previa",
        fecha_pago=(hoy - timedelta(days=40)).isoformat(),
    )

    # Servicio: aceptar sin confirmar -> error sin mutar estado ni crear DecisionGasto
    sol_svc = crear_gasto_sintetico(
        concepto="Decisión servicio",
        monto_estimado=Decimal("15000.00"),
        solicitante=solicitante,
        estado=EstadoSolicitud.PRESENTADA,
    )
    with pytest.raises(InvalidDecisionInputError) as exc_info:
        decide_expense(
            actor=op_actor,
            solicitud_id=sol_svc.pk,
            action="aceptar",
            expected_version=sol_svc.version,
            motivo="Urgente cátedra",
        )
    assert "1 rendición vencida" in str(exc_info.value)
    assert "confirmación explícita" in str(exc_info.value).lower()
    sol_svc.refresh_from_db()
    assert sol_svc.estado == EstadoSolicitud.PRESENTADA
    assert sol_svc.version == 0
    assert DecisionGasto.objects.filter(solicitud=sol_svc).count() == 0

    # Servicio: aceptar con confirmar_con_mora=True avanza
    actualizada = decide_expense(
        actor=op_actor,
        solicitud_id=sol_svc.pk,
        action="aceptar",
        expected_version=sol_svc.version,
        motivo="Aprobado con conocimiento",
        confirmar_con_mora=True,
    )
    assert actualizada.estado == EstadoSolicitud.ACEPTADA
    assert actualizada.version == 1

    # Servicio: revertir NO requiere confirmar_con_mora aun con mora vigente
    revertida = decide_expense(
        actor=op_actor,
        solicitud_id=sol_svc.pk,
        action="revertir",
        expected_version=actualizada.version,
        motivo="Vuelve a revisión",
    )
    assert revertida.estado == EstadoSolicitud.PRESENTADA

    # HTTP POST /decidir/: aceptar sin tildar -> 400 (motivo, aria-invalid, desmarcada)
    client_op = Client()
    client_op.force_login(op_user)
    url_decidir = reverse("gastos:decidir", kwargs={"pk": revertida.pk})

    resp_400 = client_op.post(
        url_decidir,
        {
            "action": "aceptar",
            "version": str(revertida.version),
            "motivo": "Motivo preservado 299",
        },
    )
    assert resp_400.status_code == 400
    html_400 = resp_400.content.decode("utf-8")
    assert "Motivo preservado 299" in html_400
    assert 'id="advertencia-mora-solicitante"' in html_400
    assert 'id="id_confirmar_con_mora"' in html_400
    assert 'aria-invalid="true"' in html_400
    assert 'aria-describedby="id_confirmar_con_mora_error"' in html_400
    assert 'id="id_confirmar_con_mora_error"' in html_400
    assert 'role="alert"' in html_400
    input_mora_tag = html_400.split('id="id_confirmar_con_mora"')[1].split(">")[0]
    assert "checked" not in input_mora_tag

    revertida.refresh_from_db()
    assert revertida.estado == EstadoSolicitud.PRESENTADA
    assert revertida.version == 2

    # HTTP POST /decidir/: aceptar CON confirmar_con_mora=1 -> 302 y acepta
    resp_302 = client_op.post(
        url_decidir,
        {
            "action": "aceptar",
            "version": str(revertida.version),
            "motivo": "Motivo preservado 299",
            "confirmar_con_mora": "1",
        },
    )
    assert resp_302.status_code == 302
    revertida.refresh_from_db()
    assert revertida.estado == EstadoSolicitud.ACEPTADA

    # HTTP POST /decidir/: postergar, observar y rechazar NUNCA se bloquean sin confirmar_con_mora
    for accion, estado_esperado in (
        ("postergar", EstadoSolicitud.POSTERGADA),
        ("observar", EstadoSolicitud.OBSERVADA),
        ("rechazar", EstadoSolicitud.RECHAZADA),
    ):
        sol_otra = crear_gasto_sintetico(
            concepto=f"Acción {accion}",
            monto_estimado=Decimal("5000.00"),
            solicitante=solicitante,
            estado=EstadoSolicitud.PRESENTADA,
        )
        resp = client_op.post(
            reverse("gastos:decidir", kwargs={"pk": sol_otra.pk}),
            {
                "action": accion,
                "version": str(sol_otra.version),
                "motivo": f"Motivo de {accion}",
            },
        )
        assert resp.status_code == 302
        sol_otra.refresh_from_db()
        assert sol_otra.estado == estado_esperado

    # TOCTOU: GET con 0 vencidas -> vence antes de POST -> 400 con banner y casilla
    sol_toctou_user, _ = _crear_usuario_con_grupos("sol_299_toctou", "gastos_solicitante")
    sol_toctou_previa, pago_toctou = _registrar_compra_directa_pagada(
        solicitante=sol_toctou_user,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Previo por vencer",
        fecha_pago=hoy.isoformat(),
    )
    sol_toctou_nueva = crear_gasto_sintetico(
        concepto="Solicitud TOCTOU",
        monto_estimado=Decimal("11000.00"),
        solicitante=sol_toctou_user,
        estado=EstadoSolicitud.PRESENTADA,
    )
    resp_get_limpio = client_op.get(
        reverse("gastos:detalle", kwargs={"pk": sol_toctou_nueva.pk})
    )
    assert resp_get_limpio.status_code == 200
    assert 'id="advertencia-mora-solicitante"' not in resp_get_limpio.content.decode("utf-8")

    # Simula vencimiento entre GET y POST
    PagoExterno.objects.filter(pk=pago_toctou.pk).update(
        fecha_pago=hoy - timedelta(days=35),
        fecha_vencimiento_rendicion=hoy - timedelta(days=1),
    )
    resp_toctou = client_op.post(
        reverse("gastos:decidir", kwargs={"pk": sol_toctou_nueva.pk}),
        {
            "action": "aceptar",
            "version": str(sol_toctou_nueva.version),
            "motivo": "Aceptar en ventana TOCTOU",
        },
    )
    assert resp_toctou.status_code == 400
    html_toctou = resp_toctou.content.decode("utf-8")
    assert 'id="advertencia-mora-solicitante"' in html_toctou
    assert 'id="id_confirmar_con_mora"' in html_toctou
    assert "Aceptar en ventana TOCTOU" in html_toctou
    sol_toctou_nueva.refresh_from_db()
    assert sol_toctou_nueva.estado == EstadoSolicitud.PRESENTADA


# ---------------------------------------------------------------------------
# 3. Validación en servidor de pagos, idempotencia, rectificación y cierre
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_pago_servidor_confirmacion_idempotencia_rectificacion_y_cierre(
    fake_document_provider: Any,
    settings: Any,
    tmp_path: Path,
) -> None:
    """Cubre /pagar/ GET/POST 400/302, archivos, idempotencia, rectificación y cierre."""
    hoy = timezone.localdate()
    solicitante, _ = _crear_usuario_con_grupos("sol_299_pago", "gastos_solicitante")
    op_user, op_actor = _crear_usuario_con_grupos(
        "op_299_pago",
        "gastos_operacion",
        "gastos_pago",
        "documentos_aporte",
        "documentos_metadatos",
        "documentos_revision",
        "gastos_cierre",
    )

    _registrar_compra_directa_pagada(
        solicitante=solicitante,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Compra previa vencida",
        fecha_pago=(hoy - timedelta(days=40)).isoformat(),
    )

    solicitud = crear_gasto_sintetico(
        concepto="Solicitud a pagar con mora",
        monto_estimado=Decimal("25000.00"),
        solicitante=solicitante,
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    opcion = OpcionDocumental(
        referencia_documental=f"doc-pago-{solicitud.pk}",
        tipo_documento="factura",
        etiqueta="Factura B 0001-00000999 (Vigente)",
    )
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[opcion])

    # Sin gastos.consultar_todas en _contexto_pago -> sin enlace ni URL de deuda documental
    actor_sin_consulta = Actor(
        subject_id=op_user.pk,
        capabilities=frozenset({"gastos.registrar_pago"}),
    )
    from gastos.forms import PagoExternoForm

    ctx_sin = SolicitudGastoPagoView._contexto_pago(
        actor_sin_consulta,
        solicitud,
        PagoExternoForm(opciones_documentales=[opcion]),
        [opcion],
    )
    assert ctx_sin["mora_solicitante_vencidas"] == 1
    assert ctx_sin["puede_consultar_deuda_documental"] is False

    client_op = Client()
    client_op.force_login(op_user)
    url_pagar = reverse("gastos:pagar", kwargs={"pk": solicitud.pk})
    url_deuda = reverse("gastos:deuda_documental")

    # GET /pagar/: banner visible con cantidad y enlace condicionado
    resp_get = client_op.get(url_pagar)
    assert resp_get.status_code == 200
    html_get = resp_get.content.decode("utf-8")
    assert 'id="rp-banner-mora-solicitante"' in html_get
    assert f"{url_deuda}?titular={solicitante.pk}#titular-{solicitante.pk}" in html_get
    assert 'id="id_confirmar_con_mora"' in html_get

    # POST /pagar/ SIN confirmar_con_mora -> 400, sin pago ni archivos ni documentos
    storage_root = Path(settings.DOCUMENT_STORAGE_ROOT)
    archivos_antes = (
        list(storage_root.rglob("*")) if storage_root.exists() else []
    )
    docs_antes = Documento.objects.filter(solicitud_gasto=solicitud).count()

    resp_400 = client_op.post(
        url_pagar,
        {
            "fecha_pago": hoy.isoformat(),
            "monto_bruto": "25000,00",
            "monto_retencion_atp": "0,00",
            "referencia_externa": "OP-299-TEST",
            "referencia_documental": opcion.referencia_documental,
            "comprobante_bancario": pdf_comprobante("banco_299_rechazado.pdf"),
        },
    )
    assert resp_400.status_code == 400
    html_400 = resp_400.content.decode("utf-8")
    assert hoy.isoformat() in html_400
    assert "25000,00" in html_400
    assert opcion.referencia_documental in html_400
    assert 'id="rp-errores"' in html_400
    assert "1 rendición vencida" in html_400
    assert 'id="id_confirmar_con_mora_error"' in html_400
    assert 'aria-invalid="true"' in html_400
    assert 'role="alert"' in html_400
    input_pago_mora = html_400.split('id="id_confirmar_con_mora"')[1].split(">")[0]
    assert "checked" not in input_pago_mora

    assert not PagoExterno.objects.filter(solicitud=solicitud).exists()
    assert not EventoPagoExterno.objects.filter(pago__solicitud=solicitud).exists()
    assert Documento.objects.filter(solicitud_gasto=solicitud).count() == docs_antes
    archivos_despues = (
        list(storage_root.rglob("*")) if storage_root.exists() else []
    )
    assert len(archivos_despues) == len(archivos_antes)

    # Servicio directo sin confirmar_con_mora -> PaymentInvalidInputError
    with pytest.raises(PaymentInvalidInputError) as exc_pago:
        registrar_pago_externo(
            actor=op_actor,
            solicitud_id=solicitud.pk,
            monto_bruto="25000.00",
            monto_retencion_atp="0.00",
            fecha_pago=hoy.isoformat(),
            referencia_externa="OP-299-TEST",
            referencia_documental=opcion.referencia_documental,
            comprobante_bancario=pdf_comprobante("banco_299_svc.pdf"),
            document_provider=fake_document_provider(opciones=[opcion]),
        )
    assert "1 rendición vencida" in str(exc_pago.value)

    # POST /pagar/ CON confirmar_con_mora=1 -> 302 y persiste el pago
    resp_302 = client_op.post(
        url_pagar,
        {
            "fecha_pago": hoy.isoformat(),
            "monto_bruto": "25000,00",
            "monto_retencion_atp": "0,00",
            "referencia_externa": "OP-299-TEST",
            "referencia_documental": opcion.referencia_documental,
            "comprobante_bancario": pdf_comprobante("banco_299_ok.pdf"),
            "confirmar_con_mora": "1",
        },
    )
    assert resp_302.status_code == 302
    pago = PagoExterno.objects.get(solicitud=solicitud)
    assert pago.importe == Decimal("25000.00")

    # Reenvío idempotente SIN confirmar_con_mora -> 302 sin bloquearse ni duplicar
    resp_idemp = client_op.post(
        url_pagar,
        {
            "fecha_pago": hoy.isoformat(),
            "monto_bruto": "25000.00",
            "monto_retencion_atp": "0.00",
            "referencia_externa": "OP-299-TEST",
            "referencia_documental": opcion.referencia_documental,
        },
    )
    assert resp_idemp.status_code == 302
    assert PagoExterno.objects.filter(solicitud=solicitud).count() == 1

    # Rectificación y cierre sin regresión aun con la mora previa vigente
    pago_rect = rectificar_pago_externo(
        actor=op_actor,
        solicitud_id=solicitud.pk,
        version_esperada=pago.version,
        motivo="Ajuste de referencia bancaria",
        fecha_pago=hoy.isoformat(),
        monto_bruto="25000.00",
        monto_retencion_atp="0.00",
        referencia_externa="OP-299-RECT",
    )
    assert pago_rect.version == 2

    factura = incorporar(
        actor=op_actor,
        referencia=f"gastos:{solicitud.pk}",
        archivo=pdf_comprobante("factura_299_cierre.pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.INTERNO_COOPERADORA,
    )
    revisar(
        actor=op_actor,
        documento_id=factura.pk,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
        revision_esperada=0,
    )
    revisar(
        actor=op_actor,
        documento_id=pago_rect.comprobante_bancario_id,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="",
        revision_esperada=0,
    )
    ev = evaluar_requisitos_cierre(solicitud)
    cierre = cerrar_solicitud_gasto(
        actor=op_actor,
        solicitud_id=solicitud.pk,
        expected_version=solicitud.version,
        huella_cierre=ev.huella_cierre,
    )
    assert isinstance(cierre, CierreGasto)


# ---------------------------------------------------------------------------
# 4. Bloqueo vigente de nuevas solicitudes e independencia del umbral
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_bloqueo_nuevas_solicitudes_y_excepciones_intactos(
    fake_document_provider: Any,
    settings: Any,
) -> None:
    """Advertencia activa desde 1 vencida; bloqueo de alta respeta límite y excepciones."""
    settings.GASTOS_EXCEPCIONES_DEUDA_ENABLED = True
    hoy = timezone.localdate()
    centro = asegurar_centro_costo_activo()
    ConfiguracionMoraGastos.objects.update_or_create(
        pk=1, defaults={"max_tramites_vencidos": 2}
    )

    sol_user, sol_actor = _crear_usuario_con_grupos("sol_299_bloq", "gastos_solicitante")
    op_user, op_actor = _crear_usuario_con_grupos(
        "op_299_bloq",
        "gastos_operacion",
        "gastos_pago",
        "gastos_excepciones",
        "documentos_aporte",
        "documentos_metadatos",
    )

    # 1 vencida (<= max_tramites_vencidos=2): alta permitida, advertencia activa (>=1)
    _registrar_compra_directa_pagada(
        solicitante=sol_user,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Vencida 1",
        fecha_pago=(hoy - timedelta(days=40)).isoformat(),
    )
    nueva_ok = crear_solicitud_gasto(
        actor=sol_actor,
        concepto="Permitida bajo umbral",
        monto_estimado=Decimal("7000.00"),
        centro_costo=centro,
    )
    assert nueva_ok.pk is not None
    assert contar_rendiciones_vencidas_solicitante(sol_user.pk) == 1
    with pytest.raises(InvalidDecisionInputError):
        decide_expense(
            actor=op_actor,
            solicitud_id=nueva_ok.pk,
            action="aceptar",
            expected_version=nueva_ok.version,
            motivo="",
        )

    # 3 vencidas (> max_tramites_vencidos=2): crear nueva solicitud BLOQUEADO
    for idx in (2, 3):
        _registrar_compra_directa_pagada(
            solicitante=sol_user,
            pagador_actor=op_actor,
            fake_document_provider=fake_document_provider,
            concepto=f"Vencida {idx}",
            fecha_pago=(hoy - timedelta(days=40)).isoformat(),
        )
    with pytest.raises(DeudaDocumentalBloqueoError):
        crear_solicitud_gasto(
            actor=sol_actor,
            concepto="Bloqueada sobre umbral",
            monto_estimado=Decimal("7000.00"),
            centro_costo=centro,
        )

    # Excepción por urgencia sigue habilitando nueva solicitud (y cupo temporal)
    otorgar_excepcion_deuda(
        actor=op_actor,
        titular_id=sol_user.pk,
        motivo="Urgencia académica sintética",
        vence_en=timezone.now() + timedelta(days=2),
    )
    habilitada_exc = crear_solicitud_gasto(
        actor=sol_actor,
        concepto="Habilitada por excepción",
        monto_estimado=Decimal("7000.00"),
        centro_costo=centro,
    )
    assert habilitada_exc.pk is not None

    # Cupo temporal independiente también intacto
    sol_cupo_user, sol_cupo_actor = _crear_usuario_con_grupos(
        "sol_299_cupo", "gastos_solicitante"
    )
    for idx in (1, 2, 3):
        _registrar_compra_directa_pagada(
            solicitante=sol_cupo_user,
            pagador_actor=op_actor,
            fake_document_provider=fake_document_provider,
            concepto=f"Cupo vencida {idx}",
            fecha_pago=(hoy - timedelta(days=45)).isoformat(),
        )
    CambioBloqueoPresentacion.objects.create(
        titular=sol_cupo_user,
        autor=op_user,
        alcance=AlcanceBloqueoPresentacion.GASTOS,
        tipo=TipoCambioPermiso.CUPO,
        cupo=1,
        motivo="Cupo excepcional sintético",
    )
    con_cupo = crear_solicitud_gasto(
        actor=sol_cupo_actor,
        concepto="Habilitada por cupo",
        monto_estimado=Decimal("6000.00"),
        centro_costo=centro,
    )
    assert con_cupo.pk is not None


# ---------------------------------------------------------------------------
# 5. Presupuesto de consultas y fallback perezoso en pagos legados
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_presupuesto_consultas_y_fallback_legado(
    fake_document_provider: Any,
) -> None:
    """1 sola query cuando existen snapshots de #298; fallback perezoso si falta snapshot."""
    hoy = timezone.localdate()
    solicitante, _ = _crear_usuario_con_grupos("sol_299_q", "gastos_solicitante")
    _, op_actor = _crear_usuario_con_grupos(
        "op_299_q",
        "gastos_operacion",
        "gastos_pago",
        "documentos_aporte",
        "documentos_metadatos",
    )

    sol_1, pago_1 = _registrar_compra_directa_pagada(
        solicitante=solicitante,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Snapshot vencida",
        fecha_pago=(hoy - timedelta(days=40)).isoformat(),
    )
    _registrar_compra_directa_pagada(
        solicitante=solicitante,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Snapshot en plazo",
        fecha_pago=(hoy - timedelta(days=1)).isoformat(),
    )

    with CaptureQueriesContext(connection) as ctx:
        total = contar_rendiciones_vencidas_solicitante(solicitante.pk)
    assert total == 1
    assert len(ctx.captured_queries) == 1

    with CaptureQueriesContext(connection) as ctx_none:
        assert contar_rendiciones_vencidas_solicitante(None) == 0
    assert len(ctx_none.captured_queries) == 0

    # Fallback perezoso si algún pago legado no tiene snapshot de vencimiento
    sol_legado = crear_gasto_sintetico(
        concepto="Legado sin snapshot",
        monto_estimado=Decimal("12000.00"),
        solicitante=solicitante,
        estado=EstadoSolicitud.ACEPTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    PagoExterno.objects.create(
        solicitud=sol_legado,
        importe=Decimal("12000.00"),
        monto_bruto=Decimal("12000.00"),
        monto_retencion_atp=Decimal("0.00"),
        moneda="ARS",
        fecha_pago=hoy - timedelta(days=45),
        referencia_externa="LEGADO-299",
        referencia_documental="doc-legado-299",
        huella_idempotencia=uuid.uuid4().hex,
    )
    assert contar_rendiciones_vencidas_solicitante(solicitante.pk) == 2
    assert (
        contar_rendiciones_vencidas_solicitante(
            solicitante.pk, excluir_solicitud_id=sol_legado.pk
        )
        == 1
    )
    assert (
        contar_rendiciones_vencidas_solicitante(
            solicitante.pk, excluir_solicitud_id=sol_1.pk
        )
        == 1
    )


# ---------------------------------------------------------------------------
# 6. Test E2E en navegador Chromium headless (desktop, móvil, teclado y sin JS)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_e2e_browser_advertencia_mora_detalle_deuda_y_pago_desktop_movil_teclado_y_sin_js(
    live_server: Any,
    settings: Any,
    tmp_path: Path,
    fake_document_provider: Any,
) -> None:
    """Recorre detalle, deuda_documental?titular= y /pagar/ (desktop, móvil, teclado, sin JS)."""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    activar_identidad_local(settings)
    hoy = timezone.localdate()

    solicitante, _ = _crear_usuario_con_grupos(
        "sol_299_e2e",
        "gastos_solicitante",
        first_name="Marta",
        last_name="Docente",
    )
    op_user, op_actor = _crear_usuario_con_grupos(
        "op_299_e2e",
        "gastos_operacion",
        "gastos_pago",
        "documentos_aporte",
        "documentos_metadatos",
        first_name="Lucía",
        last_name="Operadora",
    )

    # Rendición vencida previa del solicitante
    _registrar_compra_directa_pagada(
        solicitante=solicitante,
        pagador_actor=op_actor,
        fake_document_provider=fake_document_provider,
        concepto="Compra vencida E2E",
        fecha_pago=(hoy - timedelta(days=45)).isoformat(),
    )

    # Dos solicitudes activas: una para flujo con JS/teclado y otra para flujo sin JS
    sol_js = crear_gasto_sintetico(
        concepto="Solicitud E2E con JS",
        monto_estimado=Decimal("18000.00"),
        solicitante=solicitante,
        estado=EstadoSolicitud.PRESENTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )
    sol_nojs = crear_gasto_sintetico(
        concepto="Solicitud E2E sin JS",
        monto_estimado=Decimal("22000.00"),
        solicitante=solicitante,
        estado=EstadoSolicitud.PRESENTADA,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
    )

    opcion_js = OpcionDocumental(
        referencia_documental=f"doc-e2e-js-{sol_js.pk}",
        tipo_documento="factura",
        etiqueta="Factura B 0001-00001111 (Vigente)",
    )
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(
        opciones=[opcion_js]
    )

    pdf_path = tmp_path / "comprobante_e2e_299.pdf"
    pdf_path.write_bytes(pdf_comprobante("comprobante_e2e_299.pdf").read())

    client = Client()
    client.force_login(op_user)
    session_id = client.cookies["sessionid"].value

    url_det_js = f"{live_server.url}{reverse('gastos:detalle', kwargs={'pk': sol_js.pk})}"
    url_pagar_js = f"{live_server.url}{reverse('gastos:pagar', kwargs={'pk': sol_js.pk})}"
    url_det_nojs = f"{live_server.url}{reverse('gastos:detalle', kwargs={'pk': sol_nojs.pk})}"
    url_pagar_nojs = f"{live_server.url}{reverse('gastos:pagar', kwargs={'pk': sol_nojs.pk})}"

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1) Escritorio 1280×800 y Móvil 390×844 en claro/oscuro sobre detalle + teclado
            for width, height in ((1280, 800), (390, 844)):
                for esquema in ("light", "dark"):
                    ctx = _crear_contexto(
                        browser,
                        live_server,
                        session_id,
                        width=width,
                        height=height,
                        color_scheme=esquema,
                    )
                    page = ctx.new_page()
                    errores: list[Any] = []
                    page.on("pageerror", lambda err, bag=errores: bag.append(err))

                    resp = page.goto(url_det_js, wait_until="domcontentloaded")
                    assert resp is not None and resp.status == 200
                    assert page.locator("#advertencia-mora-solicitante").is_visible()
                    assert page.locator("#id_confirmar_con_mora").is_visible()
                    assert not page.locator("#id_confirmar_con_mora").is_checked()

                    overflow = page.evaluate(
                        "() => document.documentElement.scrollWidth"
                        " > document.documentElement.clientWidth"
                    )
                    assert overflow is False, (width, esquema)

                    if width == 390:
                        alturas = page.evaluate(
                            """() => {
                                const els = [
                                    document.querySelector(
                                        '#advertencia-mora-solicitante a.btn'
                                    ),
                                    document.querySelector(
                                        '#decision-solicitud label.sd-confirm-mora-label'
                                    ),
                                    document.querySelector(
                                        '#decision-solicitud button[value="aceptar"]'
                                    ),
                                ];
                                return els.map(el => el.getBoundingClientRect().height);
                            }"""
                        )
                        assert all(h >= 44.0 for h in alturas), (esquema, alturas)

                    assert errores == [], (width, esquema, errores)
                    ctx.close()

            # 2) Interacción por teclado (Tab/Espacio/Enter) en detalle + enlace ?titular= + /pagar/
            ctx_kbd = _crear_contexto(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                color_scheme="light",
            )
            page_kbd = ctx_kbd.new_page()
            page_kbd.goto(url_det_js, wait_until="domcontentloaded")

            # Seguir enlace directo a rendiciones vencidas del titular
            with page_kbd.expect_navigation(wait_until="domcontentloaded"):
                page_kbd.locator("#advertencia-mora-solicitante a.btn").click()
            assert f"titular={solicitante.pk}" in page_kbd.url
            det_titular = page_kbd.locator(f"#titular-{solicitante.pk}")
            assert det_titular.is_visible()
            assert det_titular.get_attribute("open") is not None

            # Volver al detalle, aceptar por teclado: Tab -> casilla -> Espacio -> Enter
            page_kbd.goto(url_det_js, wait_until="domcontentloaded")
            page_kbd.locator("#id_motivo").focus()
            page_kbd.keyboard.type("Aceptado por teclado 299")
            page_kbd.keyboard.press("Tab")
            assert page_kbd.evaluate("() => document.activeElement.id") == "id_confirmar_con_mora"
            page_kbd.keyboard.press("Space")
            assert page_kbd.locator("#id_confirmar_con_mora").is_checked()
            page_kbd.keyboard.press("Tab")
            with page_kbd.expect_navigation(wait_until="domcontentloaded"):
                page_kbd.keyboard.press("Enter")
            assert "Aceptada" in page_kbd.locator(".sd-header-main .sd-chips").inner_text()

            # Verificar /pagar/ en 390×844 claro/oscuro (overflow 0 y controles >= 44 px)
            for esquema in ("light", "dark"):
                ctx_pmob = _crear_contexto(
                    browser,
                    live_server,
                    session_id,
                    width=390,
                    height=844,
                    color_scheme=esquema,
                )
                page_pmob = ctx_pmob.new_page()
                resp_pmob = page_pmob.goto(url_pagar_js, wait_until="domcontentloaded")
                assert resp_pmob is not None and resp_pmob.status == 200
                assert page_pmob.locator("#rp-banner-mora-solicitante").is_visible()
                assert page_pmob.locator("#id_confirmar_con_mora").is_visible()
                overflow_p = page_pmob.evaluate(
                    "() => document.documentElement.scrollWidth"
                    " > document.documentElement.clientWidth"
                )
                assert overflow_p is False, esquema
                alturas_p = page_pmob.evaluate(
                    """() => {
                        const els = [
                            document.querySelector('#rp-banner-mora-solicitante a.btn'),
                            document.querySelector('label.rp-confirm-mora-label'),
                            document.querySelector('#pago-externo-form button[type="submit"]'),
                        ];
                        return els.map(el => el.getBoundingClientRect().height);
                    }"""
                )
                assert all(h >= 44.0 for h in alturas_p), (esquema, alturas_p)
                ctx_pmob.close()

            # /pagar/ con JS habilitado: 400 sin tildar -> tildar y re-adjuntar -> 302
            page_kbd.goto(url_pagar_js, wait_until="domcontentloaded")
            page_kbd.locator("#id_comprobante_bancario").set_input_files(str(pdf_path))
            with page_kbd.expect_response(
                lambda r: r.url.endswith(f"/{sol_js.pk}/pagar/")
                and r.request.method == "POST"
            ) as resp_p400_info:
                page_kbd.locator("#pago-externo-form button[type='submit']").click()
            assert resp_p400_info.value.status == 400
            page_kbd.wait_for_load_state("domcontentloaded")
            assert page_kbd.locator("#rp-errores").is_visible()
            chk_pago_js = page_kbd.locator("#id_confirmar_con_mora")
            assert chk_pago_js.get_attribute("aria-invalid") == "true"
            assert not chk_pago_js.is_checked()

            page_kbd.locator("#id_comprobante_bancario").set_input_files(str(pdf_path))
            chk_pago_js.check()
            with page_kbd.expect_navigation(wait_until="domcontentloaded"):
                page_kbd.locator("#pago-externo-form button[type='submit']").click()
            assert "Pagada" in page_kbd.locator(".sd-header-main .sd-chips").inner_text()
            ctx_kbd.close()

            # 3) Sin JS: detalle (400 -> aceptar), ?titular= y /pagar/ (400 -> pagar)
            ctx_nojs = _crear_contexto(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                java_script_enabled=False,
            )
            page_nojs = ctx_nojs.new_page()
            page_nojs.goto(url_det_nojs, wait_until="domcontentloaded")

            # Enlace a deuda documental sin JS abre <details open>
            with page_nojs.expect_navigation(wait_until="domcontentloaded"):
                page_nojs.locator("#advertencia-mora-solicitante a.btn").click()
            assert page_nojs.locator(f"#titular-{solicitante.pk}").get_attribute("open") is not None

            # Detalle sin JS: aceptar sin tildar -> 400 con motivo preservado y aria-invalid
            page_nojs.goto(url_det_nojs, wait_until="domcontentloaded")
            page_nojs.locator("#id_motivo").fill("Motivo sin JS 299")
            with page_nojs.expect_response(
                lambda r: r.url.endswith(f"/{sol_nojs.pk}/decidir/")
                and r.request.method == "POST"
            ) as resp_d400:
                page_nojs.locator("#decision-solicitud button[value='aceptar']").click()
            assert resp_d400.value.status == 400
            page_nojs.wait_for_load_state("domcontentloaded")
            assert page_nojs.locator("#id_motivo").input_value() == "Motivo sin JS 299"
            chk_dec_nojs = page_nojs.locator("#id_confirmar_con_mora")
            assert chk_dec_nojs.get_attribute("aria-invalid") == "true"
            assert page_nojs.locator("#id_confirmar_con_mora_error").is_visible()
            assert not chk_dec_nojs.is_checked()

            # Tildar y aceptar sin JS -> 302
            chk_dec_nojs.check()
            with page_nojs.expect_navigation(wait_until="domcontentloaded"):
                page_nojs.locator("#decision-solicitud button[value='aceptar']").click()
            assert "Aceptada" in page_nojs.locator(".sd-header-main .sd-chips").inner_text()

            # /pagar/ sin JS: 400 sin tildar -> tildar -> registrar pago
            page_nojs.goto(url_pagar_nojs, wait_until="domcontentloaded")
            assert page_nojs.locator("#rp-banner-mora-solicitante").is_visible()
            page_nojs.locator("#id_comprobante_bancario").set_input_files(str(pdf_path))
            with page_nojs.expect_response(
                lambda r: r.url.endswith(f"/{sol_nojs.pk}/pagar/")
                and r.request.method == "POST"
            ) as resp_pn400:
                page_nojs.locator("#pago-externo-form button[type='submit']").click()
            assert resp_pn400.value.status == 400
            page_nojs.wait_for_load_state("domcontentloaded")
            assert page_nojs.locator("#rp-errores").is_visible()
            chk_pago_nojs = page_nojs.locator("#id_confirmar_con_mora")
            assert chk_pago_nojs.get_attribute("aria-invalid") == "true"
            assert not chk_pago_nojs.is_checked()

            page_nojs.locator("#id_comprobante_bancario").set_input_files(str(pdf_path))
            page_nojs.locator("#id_confirmar_con_mora").check()
            with page_nojs.expect_navigation(wait_until="domcontentloaded"):
                page_nojs.locator("#pago-externo-form button[type='submit']").click()
            assert "Pagada" in page_nojs.locator(".sd-header-main .sd-chips").inner_text()
            ctx_nojs.close()
        finally:
            browser.close()

    sol_js.refresh_from_db()
    sol_nojs.refresh_from_db()
    assert sol_js.estado == EstadoSolicitud.ACEPTADA
    assert sol_nojs.estado == EstadoSolicitud.ACEPTADA
    assert PagoExterno.objects.filter(solicitud=sol_js).exists()
    assert PagoExterno.objects.filter(solicitud=sol_nojs).exists()
