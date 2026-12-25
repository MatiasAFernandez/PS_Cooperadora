"""Pruebas exhaustivas para la política de advertencias visuales y control de deuda (Issue #93).

Cubre:
- GAST-R07: vencimiento ordinario y ampliado, parámetros de demo y umbral de mora.
- Inyección de fecha_referencia en verificar_deuda_documental_solicitante y crear_solicitud_gasto.
- Aislamiento por modalidad: REINTEGRO nunca adeuda factura post-pago;
  COMPRA_DIRECTA con factura inicial no adeuda.
- Escalado determinista:
  - 1 trámite dentro del plazo de gracia (<= 15 días): advertencia preventiva en UI, alta permitida.
  - Límite de 15 días: dentro del plazo de gracia.
  - 16 días: entra en mora (dias > 15), pero 1 o 2 trámites en mora no bloquean (<= 2).
  - 3 trámites en mora (> 2): bloqueo estricto con DeudaDocumentalBloqueoError.
- Ciclo de vida documental:
  - Desbloqueo al incorporar FACTURA_PROVEEDOR válida.
  - Rechazo de factura (RevisionDocumento.RECHAZADO) no cancela la deuda y mantiene el bloqueo.
  - Reemplazo de factura rechazada desbloquea al solicitante.
- Ergonomía visual:
  - Banner preventivo (message-warning) en listado y formulario de alta.
  - Banner de bloqueo crítico (message-error) y deshabilitación de envío en formulario de alta.
  - Rechazo de POST con HTTP 400 cuando el solicitante se encuentra bloqueado.
- Aislamiento entre solicitantes: la deuda de un usuario no afecta a otro.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from documentos.models import Documento, RevisionDocumento
from gastos.models import EstadoSolicitud, PagoExterno, SolicitudGasto, TipoFlujoGasto
from gastos.reports import obtener_pendientes_actuales_gastos
from gastos.services import (
    MAX_TRAMITES_MORA_PERMITIDOS,
    DeudaDocumentalBloqueoError,
    crear_solicitud_gasto,
    obtener_deuda_documental_por_titular,
    verificar_deuda_documental_solicitante,
)
from tests.soporte_gastos import asegurar_centro_costo_activo, crear_gasto_sintetico

User = get_user_model()

pytestmark = pytest.mark.django_db(transaction=True)


# ---------------------------------------------------------------------------
# Helpers para configuración de escenarios sintéticos
# ---------------------------------------------------------------------------


def _crear_compra_directa_pagada(
    solicitante: Any,
    concepto: str,
    fecha_pago: date,
    importe: Decimal = Decimal("50000.00"),
    con_factura_inicial: bool = False,
) -> SolicitudGasto:
    """Crea una SolicitudGasto de COMPRA_DIRECTA aceptada y con PagoExterno registrado."""
    solicitud = crear_gasto_sintetico(
        solicitante=solicitante,
        concepto=concepto,
        monto_estimado=importe,
        estado=EstadoSolicitud.ACEPTADA,
    )
    solicitud.tipo_flujo = TipoFlujoGasto.COMPRA_DIRECTA
    solicitud.save(update_fields=["tipo_flujo"])

    ref_doc = f"doc-ref-{uuid.uuid4().hex[:8]}"
    PagoExterno.objects.create(
        solicitud=solicitud,
        importe=importe,
        moneda="ARS",
        fecha_pago=fecha_pago,
        referencia_externa=f"TRF-{uuid.uuid4().hex[:6].upper()}",
        referencia_documental=ref_doc,
        huella_idempotencia=uuid.uuid4().hex,
        monto_bruto=importe,
        monto_retencion_atp=Decimal("0.00"),
        referencia_atp="",
    )

    if con_factura_inicial:
        _adjuntar_factura(solicitud, solicitante)

    return solicitud


def _adjuntar_factura(
    solicitud: SolicitudGasto,
    autor: Any,
    reemplaza: Documento | None = None,
) -> Documento:
    """Adjunta un Documento de tipo FACTURA_PROVEEDOR a la solicitud."""
    serie = reemplaza.serie if reemplaza else uuid.uuid4()
    version = (reemplaza.version + 1) if reemplaza else 1
    doc = Documento.objects.create(
        solicitud_gasto=solicitud,
        tramite_base=solicitud.tramite_base,
        serie=serie,
        version=version,
        reemplaza=reemplaza,
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
        archivo=f"documentos/factura-{uuid.uuid4().hex}.pdf",
        nombre_original="factura-oficial.pdf",
        formato="pdf",
        tamano=2048,
        sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        autor=autor,
    )
    return doc


# ---------------------------------------------------------------------------
# 1. Parámetros Canónicos y Casos Base
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _plazos_de_demo(settings: Any) -> None:
    settings.GASTOS_RENDICION_DIAS_GRACIA = 15
    settings.GASTOS_RENDICION_ULTIMOS_DIAS_MES = 7
    settings.GASTOS_RENDICION_DIA_MES_SIGUIENTE = 15


def test_solicitante_sin_solicitudes_resumen_vacio(create_actor: Any) -> None:
    """Un solicitante nuevo sin trámites no registra deuda ni bloqueo."""
    user, _ = create_actor("solic_limpio", ["gastos.presentar"])
    resumen = verificar_deuda_documental_solicitante(user)

    assert resumen.total_pendientes == 0
    assert resumen.total_en_mora == 0
    assert not resumen.tiene_deuda
    assert not resumen.tiene_bloqueo
    assert resumen.solicitudes_pendientes == ()
    assert resumen.solicitudes_en_mora == ()


def test_consulta_por_titular_exige_el_permiso_global(
    client: Any, create_actor: Any, auth_client: Any
) -> None:
    url = reverse("gastos:deuda_documental")
    solicitante, _ = create_actor("solic_deuda_propia", ["gastos.presentar"])
    _crear_compra_directa_pagada(
        solicitante, "Gasto que sólo puede ver el titular", date(2026, 10, 1)
    )

    assert client.get(url).status_code == 302
    respuesta = auth_client(solicitante).get(url)
    assert respuesta.status_code == 403
    assert "Gasto que sólo puede ver el titular" not in respuesta.content.decode()


def test_consulta_por_titular_vacia_para_lector_global(
    create_actor: Any, auth_client: Any
) -> None:
    lector, _ = create_actor("lector_deuda_vacia", ["gastos.consultar_todas"])

    respuesta = auth_client(lector).get(reverse("gastos:deuda_documental"))

    assert respuesta.status_code == 200
    assert respuesta.context["total_pendientes"] == 0
    assert "Las rendiciones de compras directas están al día" in respuesta.content.decode()


@pytest.mark.parametrize(
    "dictamen",
    [RevisionDocumento.Resultado.OBSERVADO, RevisionDocumento.Resultado.RECHAZADO],
)
def test_consulta_por_titular_ordena_y_distingue_homonimos(
    create_actor: Any, auth_client: Any, monkeypatch: Any,
    django_assert_num_queries: Any, dictamen: str,
) -> None:
    from django.utils import timezone

    en_plazo, _ = create_actor("solic_deuda_en_plazo", ["gastos.presentar"])
    con_mora, _ = create_actor("solic_deuda_en_mora", ["gastos.presentar"])
    lector, _ = create_actor("lector_deuda_global", ["gastos.consultar_todas"])
    for titular in (en_plazo, con_mora):
        titular.first_name = "Ana"
        titular.last_name = "López"
        titular.save(update_fields=["first_name", "last_name"])

    otra = _crear_compra_directa_pagada(en_plazo, "Repuestos del taller", date(2026, 10, 27))
    corregir = _crear_compra_directa_pagada(con_mora, "Compra por corregir", date(2026, 10, 25))
    vencida = _crear_compra_directa_pagada(con_mora, "Compra vencida", date(2026, 10, 24))
    presentada = _crear_compra_directa_pagada(
        con_mora, "Factura presentada", date(2026, 10, 18), con_factura_inicial=True,
    )
    factura = _adjuntar_factura(corregir, con_mora)
    RevisionDocumento.objects.create(
        documento=factura, resultado=dictamen, motivo="Actualizar datos de factura", actor=lector,
    )
    referencia = date(2026, 11, 15)

    with django_assert_num_queries(1):
        titulares = obtener_deuda_documental_por_titular(fecha_referencia=referencia)

    assert [titular.titular_id for titular in titulares] == [con_mora.pk, en_plazo.pk]
    assert [titular.nombre for titular in titulares] == ["Ana López", "Ana López"]
    primer_grupo, segundo_grupo = titulares
    assert [tramite.solicitud_id for tramite in primer_grupo.tramites] == [vencida.pk, corregir.pk]
    assert [tramite.solicitud_id for tramite in segundo_grupo.tramites] == [otra.pk]
    sin_factura, para_corregir = primer_grupo.tramites
    assert sin_factura.fecha_vencimiento == date(2026, 11, 8)
    assert sin_factura.en_mora and not sin_factura.factura_para_corregir
    assert para_corregir.fecha_vencimiento == referencia
    assert para_corregir.factura_para_corregir and not para_corregir.en_mora

    monkeypatch.setattr(timezone, "localdate", lambda: referencia)
    cliente = auth_client(lector)
    url = reverse("gastos:deuda_documental")
    respuesta = cliente.get(url)
    assert respuesta.status_code == 200
    assert respuesta.context["total_pendientes"] == 3
    assert respuesta.context["total_vencidas"] == 1
    html = respuesta.content.decode()
    assert html.count('class="sd-card sd-details sd-details-flush ui-details"') == 2
    details_cls = 'class="sd-card sd-details sd-details-flush ui-details"'
    assert f'<details id="titular-{con_mora.pk}" {details_cls}>' in html
    assert f'<details id="titular-{en_plazo.pk}" {details_cls}>' in html
    assert "Falta cargar" in html and "Para corregir" in html
    assert presentada.concepto not in html
    for solicitud in (vencida, corregir, otra):
        detalle = reverse("gastos:detalle", args=[solicitud.pk])
        assert f'href="{detalle}" aria-label="Ver trámite #{solicitud.pk}"' in html

    reporte = cliente.get(reverse("gestion:reporte_gastos"), {"corte": "C1"})
    assert reporte.status_code == 200
    assert reporte.context["pendientes_actuales"]["sin_factura"]["cantidad"] == 3
    assert f'href="{url}">Ver por titular</a>' in reporte.content.decode()


def test_reintegro_pagado_no_genera_deuda_documental(create_actor: Any) -> None:
    """Los reintegros pagados quedan saldados y nunca generan deuda documental (GAST-R03)."""
    user, _ = create_actor("docente_reintegro", ["gastos.presentar"])
    solicitud = crear_gasto_sintetico(
        solicitante=user,
        concepto="Reintegro pasajes congreso",
        monto_estimado=Decimal("35000.00"),
        estado=EstadoSolicitud.ACEPTADA,
    )
    solicitud.tipo_flujo = TipoFlujoGasto.REINTEGRO
    solicitud.save(update_fields=["tipo_flujo"])

    # Pago registrado hace 60 días
    PagoExterno.objects.create(
        solicitud=solicitud,
        importe=Decimal("35000.00"),
        moneda="ARS",
        fecha_pago=date(2026, 9, 1),
        referencia_externa="TRF-REINT-99",
        referencia_documental="doc-reintegro-factura",
        huella_idempotencia="r" * 64,
        monto_bruto=Decimal("35000.00"),
        monto_retencion_atp=Decimal("0.00"),
    )

    resumen = verificar_deuda_documental_solicitante(
        user, fecha_referencia=date(2026, 11, 3)
    )
    assert resumen.total_pendientes == 0
    assert not resumen.tiene_deuda
    assert not resumen.tiene_bloqueo


def test_compra_directa_con_factura_inicial_no_genera_deuda(create_actor: Any) -> None:
    """Una compra directa pagada contra factura inicial ya cuenta con comprobante definitivo."""
    user, _ = create_actor("solic_fac_inicial", ["gastos.presentar"])
    _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Herramientas de laboratorio",
        fecha_pago=date(2026, 10, 1),
        con_factura_inicial=True,
    )

    resumen = verificar_deuda_documental_solicitante(
        user, fecha_referencia=date(2026, 11, 3)
    )
    assert resumen.total_pendientes == 0
    assert not resumen.tiene_deuda
    assert not resumen.tiene_bloqueo


# ---------------------------------------------------------------------------
# 2. Plazo de Gracia y Escalado Determinista de Mora
# ---------------------------------------------------------------------------


def test_compra_directa_dentro_plazo_gracia_genera_aviso_sin_bloqueo(create_actor: Any) -> None:
    """1 trámite pagado hace 10 días (< 15): muestra advertencia pero permite nueva solicitud."""
    user, actor = create_actor("solic_gracia", ["gastos.presentar"])
    fecha_pago = date(2026, 10, 20)
    solicitud = _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Insumos de oficina recientes",
        fecha_pago=fecha_pago,
    )

    fecha_eval = date(2026, 10, 30)  # 10 días transcurridos
    resumen = verificar_deuda_documental_solicitante(actor, fecha_referencia=fecha_eval)

    assert resumen.total_pendientes == 1
    assert resumen.total_en_mora == 0
    assert resumen.tiene_deuda is True
    assert resumen.tiene_bloqueo is False

    detalle = resumen.solicitudes_pendientes[0]
    assert detalle.solicitud_id == solicitud.pk
    assert detalle.dias_transcurridos == 10
    assert detalle.en_mora is False

    # El servicio de creación permite crear solicitudes sin lanzar excepción
    nueva = crear_solicitud_gasto(
        actor=actor,
        concepto="Nueva solicitud autorizada",
        monto_estimado=Decimal("12000.00"),
        unidad_requirente="Laboratorio",
        centro_costo=asegurar_centro_costo_activo(),
        fecha_referencia=fecha_eval,
    )
    assert nueva.pk is not None


@pytest.mark.parametrize(
    ("fecha_pago", "vencimiento"),
    [
        (date(2026, 10, 24), date(2026, 11, 8)),
        (date(2026, 10, 25), date(2026, 11, 15)),
        (date(2026, 2, 22), date(2026, 3, 15)),
        (date(2028, 2, 22), date(2028, 3, 8)),
        (date(2028, 2, 23), date(2028, 3, 15)),
        (date(2026, 12, 25), date(2027, 1, 15)),
    ],
)
def test_mora_empieza_despues_del_vencimiento(
    create_actor: Any, fecha_pago: date, vencimiento: date
) -> None:
    user, actor = create_actor("solic_borde_vencimiento", ["gastos.presentar"])
    _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Compra con vencimiento verificable",
        fecha_pago=fecha_pago,
    )

    en_plazo = verificar_deuda_documental_solicitante(actor, fecha_referencia=vencimiento)
    vencida = verificar_deuda_documental_solicitante(
        actor, fecha_referencia=vencimiento + timedelta(days=1)
    )

    assert en_plazo.solicitudes_pendientes[0].fecha_vencimiento == vencimiento
    assert en_plazo.total_en_mora == 0
    assert vencida.total_en_mora == 1
    assert vencida.solicitudes_en_mora[0].fecha_vencimiento == vencimiento


@pytest.mark.parametrize(
    ("dia_pago", "dia_mes_siguiente", "dia_vencimiento"),
    [(29, 28, 18), (30, 28, 28), (30, 5, 19)],
)
def test_parametros_de_gracia_conservan_el_plazo_mas_largo(
    create_actor: Any, settings: Any, dia_pago: int, dia_mes_siguiente: int, dia_vencimiento: int
) -> None:
    settings.GASTOS_RENDICION_DIAS_GRACIA = 20
    settings.GASTOS_RENDICION_ULTIMOS_DIAS_MES = 2
    settings.GASTOS_RENDICION_DIA_MES_SIGUIENTE = dia_mes_siguiente
    user, actor = create_actor("solic_ajuste_plazos", ["gastos.presentar"])
    _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Compra con plazos configurados",
        fecha_pago=date(2026, 10, dia_pago),
    )

    resumen = verificar_deuda_documental_solicitante(actor, fecha_referencia=date(2026, 11, 1))

    assert resumen.solicitudes_pendientes[0].fecha_vencimiento == date(2026, 11, dia_vencimiento)


def test_dia_16_entra_en_mora_pero_1_tramite_no_bloquea(create_actor: Any) -> None:
    """Al día 16 el trámite pasa a mora, pero 1 trámite no supera el umbral de 2."""
    user, actor = create_actor("solic_mora_uno", ["gastos.presentar"])
    fecha_pago = date(2026, 10, 1)
    solicitud = _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Compra vencida por 1 día",
        fecha_pago=fecha_pago,
    )

    fecha_eval = date(2026, 10, 17)  # 16 días
    resumen = verificar_deuda_documental_solicitante(actor, fecha_referencia=fecha_eval)

    assert resumen.total_pendientes == 1
    assert resumen.total_en_mora == 1
    assert resumen.tiene_deuda is True
    assert resumen.tiene_bloqueo is False  # 1 <= 2

    detalle = resumen.solicitudes_en_mora[0]
    assert detalle.solicitud_id == solicitud.pk
    assert detalle.dias_transcurridos == 16
    assert detalle.en_mora is True

    # Creación todavía permitida
    nueva = crear_solicitud_gasto(
        actor=actor,
        concepto="Solicitud con 1 mora permitida",
        monto_estimado=Decimal("5000.00"),
        unidad_requirente="Dpto",
        centro_costo=asegurar_centro_costo_activo(),
        fecha_referencia=fecha_eval,
    )
    assert nueva.pk is not None


def test_dos_tramites_en_mora_no_bloquean_max_permitido(create_actor: Any) -> None:
    """Con 2 trámites vencidos (máximo permitido), no se bloquea la presentación."""
    user, actor = create_actor("solic_dos_mora", ["gastos.presentar"])
    _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Compra vencida #1",
        fecha_pago=date(2026, 10, 1),
    )
    _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Compra vencida #2",
        fecha_pago=date(2026, 10, 5),
    )

    fecha_eval = date(2026, 10, 31)  # 30 y 26 días transcurridos
    resumen = verificar_deuda_documental_solicitante(actor, fecha_referencia=fecha_eval)

    assert resumen.total_pendientes == 2
    assert resumen.total_en_mora == 2
    assert resumen.tiene_bloqueo is False  # 2 <= 2

    nueva = crear_solicitud_gasto(
        actor=actor,
        concepto="Solicitud con 2 moras permitidas",
        monto_estimado=Decimal("8000.00"),
        unidad_requirente="Dpto",
        centro_costo=asegurar_centro_costo_activo(),
        fecha_referencia=fecha_eval,
    )
    assert nueva.pk is not None


def test_tres_tramites_en_mora_bloquean_con_excepcion_especifica(create_actor: Any) -> None:
    """Con 3 trámites vencidos (> 2), crear_solicitud_gasto lanza DeudaDocumentalBloqueoError."""
    user, actor = create_actor("solic_bloqueado", ["gastos.presentar"])
    _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Compra vencida #1",
        fecha_pago=date(2026, 10, 1),
    )
    _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Compra vencida #2",
        fecha_pago=date(2026, 10, 5),
    )
    _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Compra vencida #3",
        fecha_pago=date(2026, 10, 10),
    )

    fecha_eval = date(2026, 10, 31)  # Todas con > 15 días
    resumen = verificar_deuda_documental_solicitante(actor, fecha_referencia=fecha_eval)

    assert resumen.total_pendientes == 3
    assert resumen.total_en_mora == 3
    assert resumen.tiene_bloqueo is True

    with pytest.raises(DeudaDocumentalBloqueoError) as exc_info:
        crear_solicitud_gasto(
            actor=actor,
            concepto="Intento de solicitud bloqueada",
            monto_estimado=Decimal("5000.00"),
            unidad_requirente="Dpto",
            centro_costo=asegurar_centro_costo_activo(),
            fecha_referencia=fecha_eval,
        )

    err = exc_info.value
    assert "El solicitante registra 3 trámites con rendición de factura" in str(err)
    assert len(err.solicitudes_en_mora) == 3


# ---------------------------------------------------------------------------
# 3. Ciclo de Vida Documental: Aporte, Rechazo y Reemplazo de Factura
# ---------------------------------------------------------------------------


def test_desbloqueo_al_incorporar_factura_proveedor(create_actor: Any) -> None:
    """Al incorporar factura para 1 de las 3 compras, la mora baja a 2 y se desbloquea."""
    user, actor = create_actor("solic_regulariza", ["gastos.presentar", "documentos.incorporar"])
    s1 = _crear_compra_directa_pagada(
        solicitante=user, concepto="Vencida A", fecha_pago=date(2026, 10, 1)
    )
    _crear_compra_directa_pagada(
        solicitante=user, concepto="Vencida B", fecha_pago=date(2026, 10, 5)
    )
    _crear_compra_directa_pagada(
        solicitante=user, concepto="Vencida C", fecha_pago=date(2026, 10, 10)
    )

    fecha_eval = date(2026, 10, 31)
    # Inicialmente bloqueado
    assert verificar_deuda_documental_solicitante(
        actor, fecha_referencia=fecha_eval
    ).tiene_bloqueo is True

    # El solicitante adjunta la factura para la primera compra
    _adjuntar_factura(s1, user)

    # Ahora tiene 2 pendientes en mora (2 <= 2): desbloqueado
    resumen = verificar_deuda_documental_solicitante(actor, fecha_referencia=fecha_eval)
    assert resumen.total_en_mora == 2
    assert resumen.tiene_bloqueo is False

    nueva = crear_solicitud_gasto(
        actor=actor,
        concepto="Nueva solicitud tras regularizar 1 factura",
        monto_estimado=Decimal("15000.00"),
        unidad_requirente="Secretaría",
        centro_costo=asegurar_centro_costo_activo(),
        fecha_referencia=fecha_eval,
    )
    assert nueva.pk is not None


def test_factura_rechazada_no_cancela_deuda_y_mantiene_bloqueo(create_actor: Any) -> None:
    """Si la operadora rechaza la factura aportada, el trámite vuelve a computar como adeudado."""
    user, actor = create_actor("solic_rechazo", ["gastos.presentar", "documentos.incorporar"])
    operadora, _ = create_actor("oper_auditora", ["documentos.revisar"])

    s1 = _crear_compra_directa_pagada(
        solicitante=user, concepto="Compra A", fecha_pago=date(2026, 10, 1)
    )
    _crear_compra_directa_pagada(
        solicitante=user, concepto="Compra B", fecha_pago=date(2026, 10, 5)
    )
    _crear_compra_directa_pagada(
        solicitante=user, concepto="Compra C", fecha_pago=date(2026, 10, 10)
    )

    fecha_eval = date(2026, 10, 31)

    # Solicitante adjunta factura para s1
    factura = _adjuntar_factura(s1, user)
    assert verificar_deuda_documental_solicitante(
        actor, fecha_referencia=fecha_eval
    ).tiene_bloqueo is False

    # Operadora rechaza la factura (ej: CUIT incorrecto o borrosa)
    RevisionDocumento.objects.create(
        documento=factura,
        resultado=RevisionDocumento.Resultado.RECHAZADO,
        motivo="Factura con CUIT incorrecto",
        actor=operadora,
    )

    # Al ser rechazada, s1 vuelve a adeudar factura válida: vuelve a 3 en mora y se bloquea
    resumen_post_rechazo = verificar_deuda_documental_solicitante(
        actor, fecha_referencia=fecha_eval
    )
    assert resumen_post_rechazo.total_en_mora == 3
    assert resumen_post_rechazo.tiene_bloqueo is True

    with pytest.raises(DeudaDocumentalBloqueoError):
        crear_solicitud_gasto(
            actor=actor,
            concepto="Intento fallido tras factura rechazada",
            monto_estimado=Decimal("2000.00"),
            unidad_requirente="Dpto",
            centro_costo=asegurar_centro_costo_activo(),
            fecha_referencia=fecha_eval,
        )


@pytest.mark.parametrize(
    "dictamen",
    [RevisionDocumento.Resultado.OBSERVADO, RevisionDocumento.Resultado.RECHAZADO],
)
def test_reemplazo_de_factura_con_dictamen_desbloquea(
    create_actor: Any, dictamen: str
) -> None:
    """Una observación o rechazo reactiva la mora hasta que se aporta un reemplazo."""
    user, actor = create_actor("solic_reemplaza", ["gastos.presentar", "documentos.incorporar"])
    operadora, _ = create_actor("oper_auditora2", ["documentos.revisar"])

    s1 = _crear_compra_directa_pagada(
        solicitante=user, concepto="Compra A", fecha_pago=date(2026, 10, 1)
    )
    _crear_compra_directa_pagada(
        solicitante=user, concepto="Compra B", fecha_pago=date(2026, 10, 5)
    )
    _crear_compra_directa_pagada(
        solicitante=user, concepto="Compra C", fecha_pago=date(2026, 10, 10)
    )

    fecha_eval = date(2026, 10, 31)
    factura_v1 = _adjuntar_factura(s1, user)
    assert verificar_deuda_documental_solicitante(
        actor, fecha_referencia=fecha_eval
    ).tiene_bloqueo is False
    assert obtener_pendientes_actuales_gastos()["sin_factura"]["cantidad"] == 2

    RevisionDocumento.objects.create(
        documento=factura_v1,
        resultado=dictamen,
        motivo="Corregir los datos de la factura",
        actor=operadora,
    )
    assert verificar_deuda_documental_solicitante(
        actor, fecha_referencia=fecha_eval
    ).tiene_bloqueo is True
    pendiente_reporte = obtener_pendientes_actuales_gastos()["sin_factura"]
    assert pendiente_reporte["cantidad"] == 3
    assert pendiente_reporte["monto"] == Decimal("150000.00")

    factura_v2 = _adjuntar_factura(s1, user, reemplaza=factura_v1)
    assert factura_v2.version == 2

    resumen = verificar_deuda_documental_solicitante(actor, fecha_referencia=fecha_eval)
    assert resumen.total_en_mora == 2
    assert resumen.tiene_bloqueo is False

    RevisionDocumento.objects.create(
        documento=factura_v2,
        resultado=RevisionDocumento.Resultado.ACEPTADO,
        motivo="Datos corregidos",
        actor=operadora,
    )
    assert verificar_deuda_documental_solicitante(
        actor, fecha_referencia=fecha_eval
    ).tiene_bloqueo is False
    assert obtener_pendientes_actuales_gastos()["sin_factura"]["cantidad"] == 2


# ---------------------------------------------------------------------------
# 4. Ergonomía Visual en Vistas (Formulario de Alta y Listado)
# ---------------------------------------------------------------------------


def test_vista_alta_muestra_banner_warning_preventivo_dentro_de_gracia(
    create_actor: Any, auth_client: Any, monkeypatch: Any
) -> None:
    """GET /gastos/presentar/ muestra banner amarillo preventivo si adeuda dentro del plazo."""
    user, _ = create_actor("solic_ui_warning", ["gastos.presentar"])
    client = auth_client(user)

    _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Compra en plazo de gracia",
        fecha_pago=date(2026, 10, 25),
    )

    # Fijar fecha del sistema simulada
    from django.utils import timezone
    monkeypatch.setattr(timezone, "localdate", lambda: date(2026, 11, 15))
    asegurar_centro_costo_activo()

    response = client.get(reverse("gastos:presentar"))
    assert response.status_code == 200
    html = response.content.decode()

    assert 'class="ns-banner ns-banner--warning" role="status"' in html
    assert "Aviso preventivo de rendición documental" in html
    assert "Compra en plazo de gracia" in html
    assert "Vence el 15/11/2026" in html
    assert "ns-banner--danger" not in html
    assert 'button type="submit" class="btn btn-primary">Enviar solicitud</button>' in html


def test_vista_alta_muestra_banner_error_critico_y_bloquea_boton(
    create_actor: Any, auth_client: Any, monkeypatch: Any
) -> None:
    """GET /gastos/presentar/ muestra aviso de bloqueo y deshabilita el botón al superar 2 moras."""
    user, _ = create_actor("solic_ui_error", ["gastos.presentar"])
    client = auth_client(user)

    for i in range(3):
        _crear_compra_directa_pagada(
            solicitante=user,
            concepto=f"Compra vencida crítica #{i+1}",
            fecha_pago=date(2026, 10, 25),
        )

    from django.utils import timezone
    monkeypatch.setattr(timezone, "localdate", lambda: date(2026, 11, 16))

    response = client.get(reverse("gastos:presentar"))
    assert response.status_code == 200
    html = response.content.decode()

    assert 'class="ns-banner ns-banner--danger" role="alert"' in html
    assert "Bloqueo de nuevas solicitudes por comprobantes adeudados" in html
    assert "Registrás <strong>3</strong> compras directas" in html
    assert "Venció el 15/11/2026" in html
    assert "disabled" in html
    assert "Presentación bloqueada" in html


def test_vista_alta_post_bloqueado_retorna_400(
    create_actor: Any, auth_client: Any, monkeypatch: Any
) -> None:
    """POST /gastos/presentar/ de un solicitante con 3 moras retorna HTTP 400 y no guarda."""
    user, _ = create_actor("solic_post_block", ["gastos.presentar"])
    client = auth_client(user)

    for i in range(3):
        _crear_compra_directa_pagada(
            solicitante=user,
            concepto=f"Mora acumulada #{i+1}",
            fecha_pago=date(2026, 10, 25),
        )

    from django.utils import timezone
    monkeypatch.setattr(timezone, "localdate", lambda: date(2026, 11, 16))

    centro = asegurar_centro_costo_activo()
    conteo_previo = SolicitudGasto.objects.count()
    response = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Intento prohibido",
            "monto_estimado": "10000.00",
            "unidad_requirente": "Laboratorio",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": str(centro.pk),
        },
    )

    assert response.status_code == 400
    html = response.content.decode()
    assert "Presentación bloqueada" in html
    assert "comprobantes pendientes" in html
    assert SolicitudGasto.objects.count() == conteo_previo


@pytest.mark.parametrize("cantidad_vencidas", [1, 3])
def test_vista_listado_enlaza_a_facturas_pendientes(
    create_actor: Any, auth_client: Any, monkeypatch: Any, cantidad_vencidas: int
) -> None:
    """El aviso lleva a la deuda aun si la búsqueda actual oculta sus filas."""
    from django.utils import timezone

    user, _ = create_actor("solic_list_banner", ["gastos.presentar"])
    client = auth_client(user)
    monkeypatch.setattr(timezone, "localdate", lambda: date(2026, 10, 20))

    vencidas = [
        _crear_compra_directa_pagada(
            solicitante=user,
            concepto=f"Compra de insumos {numero}",
            fecha_pago=date(2026, 10, 1),
        )
        for numero in range(1, cantidad_vencidas + 1)
    ]
    en_gracia = _crear_compra_directa_pagada(
        solicitante=user,
        concepto="Repuestos para mantenimiento",
        fecha_pago=date(2026, 10, 12),
    )
    observada = crear_gasto_sintetico(
        solicitante=user,
        concepto="Material para taller",
        estado=EstadoSolicitud.OBSERVADA,
    )
    lista = reverse("gastos:lista")
    response = client.get(lista, {"q": "taller"})
    assert response.status_code == 200
    assert list(response.context["solicitudes"]) == [observada]
    aviso = response.content.decode().split('aria-labelledby="bandeja-deuda">', 1)[1]
    aviso = aviso.split("</section>", 1)[0]
    hay_bloqueo = cantidad_vencidas > MAX_TRAMITES_MORA_PERMITIDOS
    titulo = (
        "Presentación de nuevas solicitudes bloqueada"
        if hay_bloqueo
        else "Rendición de comprobantes pendiente"
    )
    assert titulo in aviso
    assert aviso.count("<a ") == 1
    assert f'href="{lista}?atencion=1&amp;pendiente=deuda"' in aviso
    assert "Ver facturas pendientes" in aviso
    assert en_gracia.concepto not in aviso
    for solicitud in vencidas:
        assert (solicitud.concepto in aviso) == hay_bloqueo

    filtrada = client.get(lista, {"atencion": "1", "pendiente": "deuda"})
    assert filtrada.status_code == 200
    assert filtrada.context["filtro_form"]["pendiente"].value() == "deuda"
    assert set(filtrada.context["solicitudes"]) == {*vencidas, en_gracia}
    assert filtrada.context["limpiar_filtros_url"] == f"{lista}?atencion=1"
    assert "Venció el 16/10/2026" in filtrada.content.decode()
    assert "Vence el 27/10/2026" in filtrada.content.decode()

    sin_deuda = client.get(lista, {"atencion": "1", "pendiente": "", "q": "taller"})
    assert sin_deuda.status_code == 200
    assert sin_deuda.context["filtro_form"]["q"].value() == "taller"
    assert list(sin_deuda.context["solicitudes"]) == [observada]


def test_aislamiento_deuda_entre_solicitantes(
    create_actor: Any, monkeypatch: Any
) -> None:
    """La deuda documental acumulada por el Solicitante A no bloquea ni afecta al Solicitante B."""
    user_a, actor_a = create_actor("solic_a_deudor", ["gastos.presentar"])
    user_b, actor_b = create_actor("solic_b_limpio", ["gastos.presentar"])

    # Solicitante A acumula 3 moras
    for i in range(3):
        _crear_compra_directa_pagada(
            solicitante=user_a,
            concepto=f"Deuda de A #{i+1}",
            fecha_pago=date(2026, 10, 1),
        )

    fecha_eval = date(2026, 10, 31)

    # Usuario A bloqueado
    assert verificar_deuda_documental_solicitante(
        actor_a, fecha_referencia=fecha_eval
    ).tiene_bloqueo is True

    # Usuario B completamente limpio
    resumen_b = verificar_deuda_documental_solicitante(actor_b, fecha_referencia=fecha_eval)
    assert resumen_b.total_pendientes == 0
    assert resumen_b.tiene_bloqueo is False

    # Usuario B crea solicitud exitosamente
    solicitud_b = crear_solicitud_gasto(
        actor=actor_b,
        concepto="Solicitud independiente de B",
        monto_estimado=Decimal("25000.00"),
        unidad_requirente="Electrónica",
        centro_costo=asegurar_centro_costo_activo(),
        fecha_referencia=fecha_eval,
    )
    assert solicitud_b.pk is not None
    assert solicitud_b.solicitante_id == user_b.pk
