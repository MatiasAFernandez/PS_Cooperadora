"""Presentación de los nuevos avisos con fuentes sintéticas y sin base de datos."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.urls import reverse
from django.utils import timezone

from avisos.correo import _construir_mensaje
from avisos.eventos_gasto import puede_recibir_aviso_operativo_gasto
from avisos.models import Aviso, TipoAviso
from identidad.services import Actor


@pytest.mark.parametrize(
    ("tipo", "es_reemplazo", "titulo", "accion"),
    [
        (
            TipoAviso.SOLICITUD_GASTO_CORREGIDA, False,
            "Solicitud reenviada a revisión", "Ver solicitud",
        ),
        (
            TipoAviso.RESPALDO_GASTO_INCORPORADO, False,
            "Respaldo comercial incorporado", "Ver documentos",
        ),
        (
            TipoAviso.RESPALDO_GASTO_INCORPORADO, True,
            "Respaldo comercial reemplazado", "Ver documentos",
        ),
    ],
)
def test_correo_operativo_usa_el_mismo_hecho_en_texto_y_html(tipo, es_reemplazo, titulo, accion):
    aviso = Aviso(tipo=tipo, destinatario_id=1, solicitud_id=42, origen_gasto_id=17)
    hecho = SimpleNamespace(
        solicitud_aviso_id=42, fecha_evento=datetime(2026, 12, 10, 15, 24, tzinfo=UTC),
        es_reemplazo=es_reemplazo, nombre_original="nombre-reservado-sintetico.pdf",
    )
    destino = reverse("gastos:detalle", args=[42])
    if tipo == TipoAviso.RESPALDO_GASTO_INCORPORADO:
        destino += "#respaldo-documental"
    assert aviso.get_absolute_url() == destino
    enlace = f"https://cooperadora.example.test{destino}"
    with timezone.override("America/Argentina/Buenos_Aires"):
        mensaje = _construir_mensaje(
            aviso=aviso, solicitud=None, enlace=enlace, evento_gasto=hecho,
            remitente="avisos@example.test", destinatario_email="destinatario@example.test",
        )
    assert mensaje.subject == f"[SysCoop · Cooperadora UTN FRRe] {titulo} · solicitud #42"
    assert mensaje.attachments == []
    html, formato = mensaje.alternatives[0]
    assert formato == "text/html"
    for cuerpo in (mensaje.body, html):
        assert all(texto in cuerpo for texto in (titulo, "#42", "10/12/2026 12:24", enlace, accion))
        assert hecho.nombre_original not in cuerpo
        assert "destinatario@example.test" not in cuerpo


@pytest.mark.parametrize(
    ("capacidades", "reenviar", "respaldo"),
    [
        ({"gastos.decidir"}, True, True),
        ({"documentos.revisar", "documentos.consultar_metadatos"}, False, True),
        ({"documentos.revisar"}, False, False),
        ({"documentos.consultar_metadatos"}, False, False),
    ],
)
def test_perfiles_operativos_por_tipo(capacidades, reenviar, respaldo):
    actor = Actor(subject_id=1, capabilities=frozenset(capacidades))
    for tipo, esperado in (
        (TipoAviso.SOLICITUD_GASTO_CORREGIDA, reenviar),
        (TipoAviso.RESPALDO_GASTO_INCORPORADO, respaldo),
    ):
        assert puede_recibir_aviso_operativo_gasto(tipo, actor) == esperado
