"""Pruebas focalizadas del Corte 7B-2 (G17): indicadores de solicitudes incompletas."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.contrib.messages import get_messages
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from documentos.models import Documento, RevisionDocumento
from documentos.revision import revisar
from documentos.services import incorporar
from gastos.datos_transferencia import registrar_revision_datos_transferencia
from gastos.models import EstadoSolicitud, PagoExterno, TipoFlujoGasto
from gastos.pendientes_solicitante import (
    ETIQUETA_FALTA_RESPALDO,
    ETIQUETA_FALTAN_DATOS_TRANSFERENCIA,
    evaluar_informacion_pendiente_solicitante,
    mensaje_confirmacion_presentacion,
)
from gastos.services import decide_expense
from identidad.services import actor_para_usuario
from tests.soporte_gastos import asegurar_centro_costo_activo, crear_gasto_sintetico
from tests.soporte_pagos import pdf_comprobante

DATOS_BANCARIOS = {
    "titular_nombre": "Librería Técnica SRL",
    "identificacion": "30-71234567-8",
    "cbu_alias": "libreria.tecnica.utn",
    "correo_comprobante": "pagos@libreria.test",
}


def _con_grupos(user: Any, *grupos: str) -> Any:
    for nombre in grupos:
        grupo, _ = Group.objects.get_or_create(name=nombre)
        user.groups.add(grupo)
    return actor_para_usuario(user)


# ---------------------------------------------------------------------------
# A. Pruebas unitarias sin BD (4 escenarios de completitud + exclusiones)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tiene_respaldo", "tiene_datos", "incompleta", "etiquetas", "nivel_msg", "fragmento_msg"),
    [
        (
            False,
            False,
            True,
            (ETIQUETA_FALTA_RESPALDO, ETIQUETA_FALTAN_DATOS_TRANSFERENCIA),
            "warning",
            "respaldo comercial y datos de transferencia",
        ),
        (
            True,
            False,
            True,
            (ETIQUETA_FALTAN_DATOS_TRANSFERENCIA,),
            "warning",
            "datos de transferencia",
        ),
        (
            False,
            True,
            True,
            (ETIQUETA_FALTA_RESPALDO,),
            "warning",
            "respaldo comercial",
        ),
        (
            True,
            True,
            False,
            (),
            "success",
            "presentada correctamente",
        ),
    ],
    ids=["faltan_ambos", "faltan_datos", "falta_respaldo", "completa"],
)
def test_g17_matriz_completitud_compra_directa_sin_bd(
    tiene_respaldo: bool,
    tiene_datos: bool,
    incompleta: bool,
    etiquetas: tuple[str, ...],
    nivel_msg: str,
    fragmento_msg: str,
) -> None:
    resumen = evaluar_informacion_pendiente_solicitante(
        es_solicitante=True,
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        estado=EstadoSolicitud.PRESENTADA,
        tiene_pago=False,
        tiene_cierre=False,
        tiene_respaldo_comercial=tiene_respaldo,
        tiene_datos_transferencia=tiene_datos,
    )
    assert resumen.incompleta is incompleta
    assert resumen.etiquetas == etiquetas

    nivel, texto = mensaje_confirmacion_presentacion(
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        tiene_respaldo=tiene_respaldo,
        tiene_datos_transferencia=tiene_datos,
    )
    assert nivel == nivel_msg
    assert fragmento_msg in texto


@pytest.mark.parametrize(
    ("kwargs"),
    [
        {"es_solicitante": False},
        {"tipo_flujo": TipoFlujoGasto.REINTEGRO},
        {"estado": EstadoSolicitud.RECHAZADA},
        {"tiene_pago": True},
        {"tiene_cierre": True},
    ],
    ids=["no_solicitante", "reintegro", "rechazada", "pagada", "cerrada"],
)
def test_g17_exclusiones_regla_incompletas_sin_bd(kwargs: dict[str, Any]) -> None:
    base = {
        "es_solicitante": True,
        "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
        "estado": EstadoSolicitud.PRESENTADA,
        "tiene_pago": False,
        "tiene_cierre": False,
        "tiene_respaldo_comercial": False,
        "tiene_datos_transferencia": False,
    }
    base.update(kwargs)
    resumen = evaluar_informacion_pendiente_solicitante(**base)
    assert resumen.incompleta is False
    assert resumen.etiquetas == ()


# ---------------------------------------------------------------------------
# B. Integración HTTP, bandeja, detalle, Inicio y no-N+1 (PostgreSQL 17 CI)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("con_respaldo", "con_datos", "espera_incompleta"),
    [
        (False, False, True),
        (True, False, True),
        (False, True, True),
        (True, True, False),
    ],
    ids=["faltan_ambos", "faltan_datos", "falta_respaldo", "completa"],
)
def test_g17_cuatro_escenarios_alta_bandeja_detalle_e_inicio(
    create_actor: Any,
    auth_client: Any,
    con_respaldo: bool,
    con_datos: bool,
    espera_incompleta: bool,
) -> None:
    user, _ = create_actor(
        f"sol_g17_{int(con_respaldo)}{int(con_datos)}",
        ["gastos.presentar", "gastos.consultar_propias"],
    )
    actor = _con_grupos(user, "documentos_aporte", "documentos_metadatos")
    centro = asegurar_centro_costo_activo()
    client = auth_client(user, actor)

    post_data: dict[str, Any] = {
        "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
        "concepto": "Compra directa G17",
        "monto_estimado": "12000,00",
        "centro_costo": str(centro.pk),
    }
    if con_datos:
        post_data.update(DATOS_BANCARIOS)
    if con_respaldo:
        post_data["respaldo_archivo"] = pdf_comprobante("presupuesto-g17.pdf")
        post_data["tipo_respaldo"] = Documento.Tipo.PRESUPUESTO_PROFORMA

    resp_post = client.post(reverse("gastos:presentar"), post_data, follow=True)
    assert resp_post.status_code == 200
    html_detalle = resp_post.content.decode("utf-8")
    mensajes = [str(m) for m in get_messages(resp_post.wsgi_request)]
    assert len(mensajes) == 1

    if not con_respaldo and not con_datos:
        assert "respaldo comercial y datos de transferencia" in mensajes[0]
    elif not con_respaldo:
        assert "respaldo comercial" in mensajes[0]
        assert "datos de transferencia" not in mensajes[0]
    elif not con_datos:
        assert "datos de transferencia" in mensajes[0]
        assert "respaldo comercial" not in mensajes[0]
    else:
        assert "presentada correctamente" in mensajes[0]

    # Detalle: bloque contextual y accesos directos
    assert ('id="informacion-pendiente"' in html_detalle) is espera_incompleta
    assert (ETIQUETA_FALTA_RESPALDO in html_detalle) is (not con_respaldo)
    assert (ETIQUETA_FALTAN_DATOS_TRANSFERENCIA in html_detalle) is (not con_datos)
    if not con_respaldo:
        assert "Cargar respaldo comercial" in html_detalle
    if not con_datos:
        assert "Agregar datos de transferencia" in html_detalle

    # Bandeja + filtro pendiente=incompleta + conteo sin duplicación
    resp_lista = client.get(reverse("gastos:lista"))
    assert resp_lista.status_code == 200
    html_lista = resp_lista.content.decode("utf-8")
    assert (ETIQUETA_FALTA_RESPALDO in html_lista) is (not con_respaldo)
    assert (ETIQUETA_FALTAN_DATOS_TRANSFERENCIA in html_lista) is (not con_datos)
    assert resp_lista.context["total_atencion"] == (1 if espera_incompleta else 0)

    resp_filtro = client.get(reverse("gastos:lista"), {"atencion": "1", "pendiente": "incompleta"})
    assert resp_filtro.status_code == 200
    assert resp_filtro.context["page_obj"].paginator.count == (1 if espera_incompleta else 0)

    # Inicio: KPI gastos_incompletas cuenta 1 sola vez aun cuando faltan ambos
    resp_inicio = client.get(reverse("cuentas:inicio"))
    assert resp_inicio.status_code == 200
    kpis = {k["clave"]: k for k in resp_inicio.context["kpis_inicio"]}
    assert "gastos_incompletas" in kpis
    assert kpis["gastos_incompletas"]["valor"] == (1 if espera_incompleta else 0)
    assert kpis["gastos_incompletas"]["tono"] == ("warn" if espera_incompleta else "neutral")


@pytest.mark.django_db(transaction=True)
def test_g17_desaparicion_al_completar_diferenciacion_permisos_y_no_n_mas_1(
    create_actor: Any,
    auth_client: Any,
) -> None:
    sol_user, _ = create_actor(
        "sol_g17_flujo", ["gastos.presentar", "gastos.consultar_propias"]
    )
    sol_actor = _con_grupos(sol_user, "documentos_aporte", "documentos_metadatos")
    op_user, _ = create_actor("op_g17_flujo", ["gastos.decidir", "gastos.consultar_todas"])
    op_actor = _con_grupos(op_user, "documentos_revision", "documentos_metadatos")
    ajeno_user, ajeno_actor = create_actor(
        "sol_g17_ajeno", ["gastos.presentar", "gastos.consultar_propias"]
    )
    sin_doc_user, sin_doc_actor = create_actor(
        "sol_g17_sindoc", ["gastos.presentar", "gastos.consultar_propias"]
    )
    centro = asegurar_centro_costo_activo()

    sol = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto="Compra incompleta a completar",
        monto_estimado=Decimal("15000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centro,
        estado=EstadoSolicitud.PRESENTADA,
    )
    client_sol = auth_client(sol_user, sol_actor)

    # 1. Al cargar respaldo pendiente de revisión, desaparece "Falta respaldo comercial"
    #    (no se confunde revisión documental pendiente con respaldo ausente).
    doc = incorporar(
        actor=sol_actor,
        referencia=f"gastos:{sol.pk}",
        archivo=pdf_comprobante("presupuesto.pdf"),
        tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    resp_det = client_sol.get(reverse("gastos:detalle", args=[sol.pk]))
    html_det = resp_det.content.decode("utf-8")
    assert ETIQUETA_FALTA_RESPALDO not in html_det
    assert ETIQUETA_FALTAN_DATOS_TRANSFERENCIA in html_det

    # Incluso si el respaldo es observado, no vuelve a figurar como "Falta respaldo comercial".
    revisar(
        actor=op_actor,
        documento_id=doc.pk,
        resultado=RevisionDocumento.Resultado.OBSERVADO,
        motivo="Ilegible.",
        revision_esperada=0,
    )
    decide_expense(
        actor=op_actor,
        solicitud_id=sol.pk,
        action="observar",
        expected_version=sol.version,
        motivo="Revisar concepto.",
    )
    resp_obs = client_sol.get(reverse("gastos:detalle", args=[sol.pk]))
    html_obs = resp_obs.content.decode("utf-8")
    assert html_obs.index('id="observacion-solicitud"') < html_obs.index(
        'id="informacion-pendiente"'
    )
    assert ETIQUETA_FALTA_RESPALDO not in html_obs
    assert ETIQUETA_FALTAN_DATOS_TRANSFERENCIA in html_obs

    # 2. Al cargar datos de transferencia, desaparecen todos los indicadores de incompleta.
    registrar_revision_datos_transferencia(
        actor=sol_actor,
        solicitud_id=sol.pk,
        datos={**DATOS_BANCARIOS, "centro_costo": centro.nombre},
    )
    resp_completa = client_sol.get(reverse("gastos:detalle", args=[sol.pk]))
    assert 'id="informacion-pendiente"' not in resp_completa.content.decode("utf-8")

    # 3. Compra directa pagada sin factura es deuda documental, NO incompleta.
    sol_pagada = crear_gasto_sintetico(
        solicitante=sol_user,
        concepto="Compra pagada sin factura",
        monto_estimado=Decimal("18000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centro,
        estado=EstadoSolicitud.ACEPTADA,
    )
    PagoExterno.objects.create(
        solicitud=sol_pagada,
        importe=Decimal("18000.00"),
        monto_bruto=Decimal("18000.00"),
        monto_retencion_atp=Decimal("0.00"),
        fecha_pago=date(2026, 11, 1),
        referencia_externa="TRF-G17-1",
    )
    resp_inc = client_sol.get(reverse("gastos:lista"), {"pendiente": "incompleta"})
    assert resp_inc.context["page_obj"].paginator.count == 0

    # 4. Aislamiento: otro solicitante no ve la solicitud ni sus indicadores.
    sol_sin_doc = crear_gasto_sintetico(
        solicitante=sin_doc_user,
        concepto="Compra sin permiso documental",
        monto_estimado=Decimal("9000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centro,
        estado=EstadoSolicitud.PRESENTADA,
    )
    client_ajeno = auth_client(ajeno_user, ajeno_actor)
    assert client_ajeno.get(reverse("gastos:detalle", args=[sol_sin_doc.pk])).status_code == 404

    # 5. Sin documentos.incorporar no se ofrece la acción imposible de cargar respaldo.
    client_sin_doc = auth_client(sin_doc_user, sin_doc_actor)
    html_sin_doc = client_sin_doc.get(
        reverse("gastos:detalle", args=[sol_sin_doc.pk])
    ).content.decode("utf-8")
    assert ETIQUETA_FALTA_RESPALDO in html_sin_doc
    assert "Cargar respaldo comercial" not in html_sin_doc
    assert "Agregar datos de transferencia" in html_sin_doc

    # 6. No N+1 en la bandeja al aumentar solicitudes incompletas.
    with CaptureQueriesContext(connection) as ctx_uno:
        r1 = client_sin_doc.get(reverse("gastos:lista"))
        assert r1.status_code == 200
    for idx in range(4):
        crear_gasto_sintetico(
            solicitante=sin_doc_user,
            concepto=f"Compra extra N+1 #{idx}",
            monto_estimado=Decimal("5000.00"),
            tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
            centro_costo=centro,
            estado=EstadoSolicitud.PRESENTADA,
        )
    with CaptureQueriesContext(connection) as ctx_cinco:
        r5 = client_sin_doc.get(reverse("gastos:lista"))
        assert r5.status_code == 200
        assert r5.context["page_obj"].paginator.count == 5
    assert len(ctx_cinco) == len(ctx_uno)
