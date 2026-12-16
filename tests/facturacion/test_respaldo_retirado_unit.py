"""Pruebas unitarias sin base de datos para F01 (parseo estricto B3, caché B2 y plantilla)."""

from types import SimpleNamespace

import pytest
from django.template.loader import render_to_string

from facturacion.seguimiento import (
    _id_respaldo_actual,
    _id_respaldo_inicial_retirado,
    documento_retirado_sin_uso,
    respaldo_actual,
    respaldos_retirados_sin_uso,
    respaldos_solo_rectificados,
)


def _snapshot_retiro(doc_id=42, **overrides):
    base = {
        "esquema_version": 1,
        "tipo_evento": "CORRECCION",
        "antes": {
            "documento_comprobante_inicial": {
                "id": doc_id,
                "tipo": "COMPROBANTE_COBRO",
                "serie": "00000000-0000-0000-0000-000000000001",
                "version": 1,
            }
        },
        "despues": {
            "documento_comprobante_inicial": None,
        },
    }
    base.update(overrides)
    return base


class _ProhibidoBD:
    """Falla inmediatamente si el código intenta ejecutar consultas fuera de la caché."""

    def __getattr__(self, nombre):
        raise AssertionError(f"Acceso inesperado a BD vía .{nombre}")


def test_parseo_snapshot_acepta_retiro_explicito_v1():
    assert _id_respaldo_inicial_retirado(_snapshot_retiro(42)) == 42


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        [],
        "texto",
        {},
        _snapshot_retiro(esquema_version=None),
        _snapshot_retiro(esquema_version=2),
        _snapshot_retiro(esquema_version="1"),
        _snapshot_retiro(esquema_version=True),
        _snapshot_retiro(tipo_evento="OBSERVACION"),
        _snapshot_retiro(tipo_evento="PRESENTACION"),
        _snapshot_retiro(tipo_evento=None),
        _snapshot_retiro(antes=None),
        _snapshot_retiro(antes=[]),
        _snapshot_retiro(despues=None),
        _snapshot_retiro(despues="invalido"),
        # Ausencia de clave en despues != retiro explícito (None)
        {
            "esquema_version": 1,
            "tipo_evento": "CORRECCION",
            "antes": {
                "documento_comprobante_inicial": {"id": 42, "tipo": "COMPROBANTE_COBRO"},
            },
            "despues": {},
        },
        # Ausencia de clave en antes
        {
            "esquema_version": 1,
            "tipo_evento": "CORRECCION",
            "antes": {},
            "despues": {"documento_comprobante_inicial": None},
        },
        # Reemplazo (despues no es None)
        _snapshot_retiro(
            despues={
                "documento_comprobante_inicial": {"id": 43, "tipo": "COMPROBANTE_COBRO"},
            }
        ),
        _snapshot_retiro(despues={"documento_comprobante_inicial": False}),
        _snapshot_retiro(despues={"documento_comprobante_inicial": 0}),
        _snapshot_retiro(despues={"documento_comprobante_inicial": ""}),
        # Antes sin documento o no-dict
        _snapshot_retiro(antes={"documento_comprobante_inicial": None}),
        _snapshot_retiro(antes={"documento_comprobante_inicial": 42}),
        # Tipo distinto de COMPROBANTE_COBRO o faltante
        _snapshot_retiro(
            antes={"documento_comprobante_inicial": {"id": 42, "tipo": "FACTURA_EMITIDA_XUBIO"}}
        ),
        _snapshot_retiro(
            antes={"documento_comprobante_inicial": {"id": 42, "tipo": "ANEXO_SOLICITUD"}}
        ),
        _snapshot_retiro(antes={"documento_comprobante_inicial": {"id": 42}}),
        # Identificadores inválidos
        _snapshot_retiro(
            antes={"documento_comprobante_inicial": {"id": None, "tipo": "COMPROBANTE_COBRO"}}
        ),
        _snapshot_retiro(
            antes={"documento_comprobante_inicial": {"id": True, "tipo": "COMPROBANTE_COBRO"}}
        ),
        _snapshot_retiro(
            antes={"documento_comprobante_inicial": {"id": False, "tipo": "COMPROBANTE_COBRO"}}
        ),
        _snapshot_retiro(
            antes={"documento_comprobante_inicial": {"id": 0, "tipo": "COMPROBANTE_COBRO"}}
        ),
        _snapshot_retiro(
            antes={"documento_comprobante_inicial": {"id": -5, "tipo": "COMPROBANTE_COBRO"}}
        ),
        _snapshot_retiro(
            antes={"documento_comprobante_inicial": {"id": "42", "tipo": "COMPROBANTE_COBRO"}}
        ),
        _snapshot_retiro(
            antes={"documento_comprobante_inicial": {"id": 42.0, "tipo": "COMPROBANTE_COBRO"}}
        ),
    ],
)
def test_parseo_snapshot_es_fail_closed_ante_esquemas_incompletos_o_invalidos(snapshot):
    assert _id_respaldo_inicial_retirado(snapshot) is None


def test_respaldo_actual_usa_cache_prefetcheada_sin_consultar_bd():
    doc_v1 = SimpleNamespace(pk=10)
    doc_v2 = SimpleNamespace(pk=20)
    doc_v3 = SimpleNamespace(pk=30)
    # Aunque llegaran desordenadas, toma la de mayor pk.
    cobro = SimpleNamespace(
        documento=doc_v1,
        documento_id=10,
        actualizaciones_respaldo=_ProhibidoBD(),
        _prefetched_objects_cache={
            "actualizaciones_respaldo": [
                SimpleNamespace(pk=2, nuevo=doc_v3, nuevo_id=30),
                SimpleNamespace(pk=1, nuevo=doc_v2, nuevo_id=20),
            ]
        },
    )
    assert respaldo_actual(cobro) is doc_v3
    assert _id_respaldo_actual(cobro) == 30

    cobro_sin_updates = SimpleNamespace(
        documento=doc_v1,
        documento_id=10,
        actualizaciones_respaldo=_ProhibidoBD(),
        _prefetched_objects_cache={"actualizaciones_respaldo": []},
    )
    assert respaldo_actual(cobro_sin_updates) is doc_v1
    assert _id_respaldo_actual(cobro_sin_updates) == 10


def test_respaldos_retirados_sin_uso_usa_prefetch_y_respeta_usos_vigentes_sin_bd():
    eventos = [
        SimpleNamespace(tipo_evento="OBSERVACION", snapshot_datos=_snapshot_retiro(100)),
        SimpleNamespace(tipo_evento="CORRECCION", snapshot_datos=_snapshot_retiro(101)),
        SimpleNamespace(tipo_evento="CORRECCION", snapshot_datos=_snapshot_retiro(102)),
        SimpleNamespace(tipo_evento="CORRECCION", snapshot_datos=_snapshot_retiro(103)),
        SimpleNamespace(tipo_evento="CORRECCION", snapshot_datos=_snapshot_retiro(104)),
        SimpleNamespace(tipo_evento="CORRECCION", snapshot_datos=_snapshot_retiro(105)),
    ]
    cobro_activo = SimpleNamespace(
        sustituido=False,
        resultado="CONFIRMADO",
        documento_id=102,
        actualizaciones_respaldo=_ProhibidoBD(),
        _prefetched_objects_cache={
            "actualizaciones_respaldo": [SimpleNamespace(pk=1, nuevo_id=103)]
        },
    )
    cobro_rectificado = SimpleNamespace(
        sustituido=False,
        resultado="RECTIFICADO",
        documento_id=104,
        actualizaciones_respaldo=_ProhibidoBD(),
        _prefetched_objects_cache={"actualizaciones_respaldo": []},
    )
    cobro_sustituido = SimpleNamespace(
        sustituido=True,
        resultado="PENDIENTE",
        documento_id=105,
        actualizaciones_respaldo=_ProhibidoBD(),
        _prefetched_objects_cache={"actualizaciones_respaldo": []},
    )
    solicitud = SimpleNamespace(
        pk=1,
        tramite_base_id=9,
        documento_comprobante_inicial_id=101,
        eventos=_ProhibidoBD(),
        cobros=_ProhibidoBD(),
        eventos_correccion=eventos,
        _prefetched_objects_cache={
            "cobros": [cobro_activo, cobro_rectificado, cobro_sustituido],
        },
    )

    # 100 era OBSERVACION (ignorado); 101 es el inicial actual; 102 y 103 sostienen cobro_activo;
    # 104 quedó sólo en cobro rectificado y 105 sólo en cobro sustituido -> ambos sin uso vigente.
    assert respaldos_retirados_sin_uso(solicitud) == {104, 105}
    assert respaldos_solo_rectificados([cobro_activo, cobro_rectificado]) == {104}

    doc_retirado = SimpleNamespace(pk=104, tipo="COMPROBANTE_COBRO", tramite_base_id=9)
    doc_otro_tipo = SimpleNamespace(pk=104, tipo="ANEXO_SOLICITUD", tramite_base_id=9)
    doc_otro_tramite = SimpleNamespace(pk=104, tipo="COMPROBANTE_COBRO", tramite_base_id=99)
    assert documento_retirado_sin_uso(solicitud, doc_retirado) is True
    assert documento_retirado_sin_uso(solicitud, doc_otro_tipo) is False
    assert documento_retirado_sin_uso(solicitud, doc_otro_tramite) is False
    assert documento_retirado_sin_uso(solicitud, None) is False


def test_plantilla_revision_muestra_estado_solo_lectura_para_respaldo_retirado():
    documento = SimpleNamespace(
        pk=55,
        nombre_original="comprobante_inicial.png",
        version=1,
        tipo="COMPROBANTE_COBRO",
        get_tipo_display=lambda: "Comprobante de cobro",
        tramite_base=SimpleNamespace(
            circuito="FACTURACION",
            get_circuito_display=lambda: "Facturación",
        ),
    )
    contexto_base = {
        "actor": SimpleNamespace(capabilities=frozenset({"facturacion.consultar_todas"})),
        "documento": documento,
        "actual": None,
        "vigente": True,
        "numero_solicitud": 7,
        "solicitud_url": "/facturacion/7/",
        "bandeja": "",
        "terminal": False,
        "retirado_sin_uso": True,
        "cobros_revision": [],
        "puede_revisar": False,
        "form": SimpleNamespace(errors={}),
        "puede_descargar": True,
        "historial": [],
        "historial_presentacion": [],
        "solicitudes_con_archivo_identico": (),
        "hay_mas_coincidencias": False,
    }

    html_retirado = render_to_string("documentos/revision.html", contexto_base)
    assert "Retirado (evidencia histórica)" in html_retirado
    assert "Sin revisión (retirado)" in html_retirado
    assert (
        "Este respaldo inicial fue retirado por el solicitante y no está vinculado a un cobro "
        "vigente. Se conserva únicamente como evidencia histórica."
    ) in html_retirado
    assert "Este documento todavía no está vinculado a un cobro." not in html_retirado
    assert "Aceptar este comprobante no confirma el cobro." not in html_retirado
    assert "Registrar revisión" not in html_retirado
    assert "Ver archivo de esta versión" in html_retirado
    assert "Descargar esta versión" in html_retirado

    # Si había una revisión previa aceptada, la conserva visible sin formulario de re-revisión.
    actual_aceptado = SimpleNamespace(
        resultado="ACEPTADO",
        motivo="Verificado antes del retiro",
        get_resultado_display=lambda: "Aceptado",
    )
    html_aceptado_retirado = render_to_string(
        "documentos/revision.html",
        {**contexto_base, "actual": actual_aceptado},
    )
    assert "Aceptado" in html_aceptado_retirado
    assert "Verificado antes del retiro" in html_aceptado_retirado
    assert "Registrar nueva revisión" not in html_aceptado_retirado


def test_acciones_inmediatas_reutiliza_colecciones_precargadas_sin_bd(monkeypatch):
    from facturacion.atencion import acciones_inmediatas
    from identidad.services import Actor

    capturado = {}

    class _QueryVacio:
        def filter(self, **kwargs):
            return self

        def exclude(self, **kwargs):
            capturado["excluidos"] = set(kwargs["pk__in"])
            return self

        def prefetch_related(self, *args):
            return []

    monkeypatch.setattr("facturacion.atencion.documentos_visibles", lambda actor: _QueryVacio())
    actor = Actor(
        subject_id=1,
        capabilities=frozenset(
            {
                "facturacion.consultar_todas",
                "documentos.consultar_metadatos",
                "documentos.revisar",
            }
        ),
    )
    solicitud = SimpleNamespace(
        pk=7,
        estado="PRESENTADA",
        presento_comprobante_pago=False,
        documento_comprobante_inicial_id=None,
        tramite_base=SimpleNamespace(solicitante_actor_id="2"),
        comprobantes=_ProhibidoBD(),
        cobros=_ProhibidoBD(),
        eventos=_ProhibidoBD(),
    )
    cobro_rectificado = SimpleNamespace(
        pk=5,
        sustituido=False,
        resultado="RECTIFICADO",
        importe=0,
        documento_id=42,
        actualizaciones_respaldo=_ProhibidoBD(),
        _prefetched_objects_cache={"actualizaciones_respaldo": []},
    )
    eventos = [SimpleNamespace(tipo_evento="CORRECCION", snapshot_datos=_snapshot_retiro(99))]

    acciones = acciones_inmediatas(
        actor,
        solicitud,
        comprobantes=[],
        cobros=[cobro_rectificado],
        eventos=eventos,
    )
    assert acciones == []
    assert capturado["excluidos"] == {42, 99}
