"""Regresión integral de F01 (comprobante inicial retirado sin uso vigente) y B1–B3."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.db.models import Prefetch
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from documentos.models import Documento, RevisionDocumento
from documentos.revision import ConflictoRevision, revisar
from documentos.services import incorporar
from facturacion.atencion import acciones_inmediatas, solicitudes_atencion
from facturacion.cobros import (
    corregir_cobro,
    rectificar_cobro,
    registrar_cobro,
    respaldos_cobro,
    resumen_cobros,
    verificar_cobro,
)
from facturacion.comprobantes import corregir_comprobante, resumen_comprobantes
from facturacion.models import (
    CobroExterno,
    ComprobanteExterno,
    EventoFacturacion,
    SolicitudFacturacion,
)
from facturacion.permissions import filtrar_solicitudes_visibles
from facturacion.seguimiento import (
    actualizar_respaldo,
    diagnostico,
    documento_retirado_sin_uso,
    prefetch_actualizaciones_respaldo,
    respaldo_actual,
    respaldos_retirados_sin_uso,
    respaldos_solo_rectificados,
    sucesores_respaldo,
    sucesores_respaldo_cobro,
    sucesores_respaldo_comprobante,
)
from facturacion.workflow import (
    ConflictoConcurrenciaError,
    corregir_solicitud_facturacion,
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from identidad.services import actor_para_usuario
from tests.facturacion.test_cierre import aceptar, factura, pdf, resolver

pytestmark = pytest.mark.django_db(transaction=True)


def png(nombre="respaldo.png"):
    return SimpleUploadedFile(nombre, b"\x89PNG\r\n\x1a\nFICTICIO", "image/png")


def _habilitar_operador_http(e):
    for nombre in (
        "documentos_revision",
        "facturacion_verificacion_cobros",
        "facturacion_resolucion",
    ):
        e.usuarios["o"].groups.add(Group.objects.get(name=nombre))
    return actor_para_usuario(e.usuarios["o"])


def _datos_pago(datos, *, operacion="OP-INICIAL-1", medio="BNA_COMUN"):
    return dict(
        datos,
        presento_comprobante_pago=True,
        modalidad_cobro=medio,
        fecha_operacion_declarada="2026-10-22",
        numero_operacion_declarado=operacion,
    )


def _presentar_con_inicial(e, datos, *, operacion="OP-INICIAL-1", archivo=None):
    return presentar_solicitud_facturacion(
        actor=e.actores["a"],
        datos=_datos_pago(datos, operacion=operacion),
        archivo_comprobante=archivo or png(),
        token_presentacion=emitir_token(e.actores["a"]),
    )


def _observar(e, solicitud, motivo="Revisar declaración"):
    solicitud.refresh_from_db()
    return observar_solicitud_facturacion(
        actor=e.actores["o"],
        numero_publico=solicitud.pk,
        motivo=motivo,
        version_esperada=solicitud.version_concurrencia,
    )


def _retirar_inicial(e, solicitud, datos):
    solicitud.refresh_from_db()
    return corregir_solicitud_facturacion(
        actor=e.actores["a"],
        numero_publico=solicitud.pk,
        datos=dict(datos, presento_comprobante_pago=False, retirar_comprobante=True),
        version_esperada=solicitud.version_concurrencia,
    )


def test_f01_recorrido_http_retiro_excluye_bandeja_detalle_revision_y_preserva_evidencia(
    escenario, datos
):
    e = escenario
    op = _habilitar_operador_http(e)

    # 1) Titular presenta con comprobante inicial declarado (imagen PNG).
    c_titular = Client()
    c_titular.force_login(e.usuarios["a"])
    url_alta = reverse("facturacion:presentar")
    token = c_titular.get(url_alta).context["token"]
    resp_alta = c_titular.post(
        url_alta,
        {
            **_datos_pago(datos),
            "presento_comprobante_pago": "True",
            "token_presentacion": token,
            "archivo_comprobante": png("comprobante_inicial.png"),
        },
    )
    assert resp_alta.status_code == 302
    solicitud = SolicitudFacturacion.objects.get()
    doc1 = solicitud.documento_comprobante_inicial
    assert doc1 is not None

    # Antes del retiro, el operador ve la acción de revisión documental pendiente.
    c_op = Client()
    c_op.force_login(e.usuarios["o"])
    detalle_antes = c_op.get(reverse("facturacion:detalle", args=[solicitud.pk]))
    assert any("Revisar" in a.texto for a in detalle_antes.context["acciones_inmediatas"])
    assert [d.pk for d in detalle_antes.context["pendientes_revision"]] == [doc1.pk]

    # 2) Operador observa la solicitud sin revisar doc1 ni crear cobros.
    resp_obs = c_op.post(
        reverse("facturacion:observar", args=[solicitud.pk]),
        {"motivo": "Aclarar si corresponde comprobante", "version_esperada": 1},
    )
    assert resp_obs.status_code == 302

    # 3) Titular corrige pasando a No y marcando retirar_comprobante.
    resp_corr = c_titular.post(
        reverse("facturacion:corregir", args=[solicitud.pk]),
        {
            **datos,
            "presento_comprobante_pago": "False",
            "retirar_comprobante": "on",
            "version_esperada": 2,
        },
    )
    assert resp_corr.status_code == 302
    solicitud.refresh_from_db()
    assert solicitud.documento_comprobante_inicial_id is None

    # 4) Bandeja (Todas y Requieren atención) y detalle ya no ofrecen revisar doc1.
    resp_lista = c_op.get(reverse("facturacion:lista"))
    assert resp_lista.status_code == 200
    assert resp_lista.context["total_atencion"] == 1
    assert all(
        "Revisar" not in t["accion"].texto
        for t in solicitudes_atencion(op, filtrar_solicitudes_visibles(op))
    )
    assert "Revisar respaldo" not in resp_lista.content.decode()

    resp_atencion = c_op.get(reverse("facturacion:lista") + "?atencion=1")
    assert resp_atencion.status_code == 200
    assert "Revisar respaldo" not in resp_atencion.content.decode()

    resp_det = c_op.get(reverse("facturacion:detalle", args=[solicitud.pk]))
    assert resp_det.status_code == 200
    assert all("Revisar" not in a.texto for a in resp_det.context["acciones_inmediatas"])
    assert list(resp_det.context["pendientes_revision"]) == []
    # Evidencia histórica y archivo en disco preservados y descargables con permisos intactos.
    assert [d.pk for d in resp_det.context["respaldos"]] == [doc1.pk]
    assert Documento.objects.filter(pk=doc1.pk).exists()
    assert (e.raiz / doc1.archivo).exists()

    # Una vez emitida y aceptada la factura (esperando cobro del titular), el retiro no debe
    # sostener artificialmente el trámite en "Requieren atención" (total_atencion == 0).
    f = factura(e, solicitud, numero="6001")
    aceptar(e, f.documento)
    resp_sin_pendientes = c_op.get(reverse("facturacion:lista") + "?atencion=1")
    assert resp_sin_pendientes.status_code == 200
    assert resp_sin_pendientes.context["total_atencion"] == 0
    assert list(resp_sin_pendientes.context["pagina"]) == []

    url_archivo = reverse("documentos:archivo", args=[doc1.pk])
    assert c_op.get(url_archivo).status_code == 200
    assert c_titular.get(url_archivo).status_code == 200
    c_ajeno = Client()
    c_ajeno.force_login(e.usuarios["b"])
    assert c_ajeno.get(url_archivo).status_code == 404
    c_lector = Client()
    c_lector.force_login(e.usuarios["l"])
    assert c_lector.get(url_archivo).status_code == 403


def test_f01_revision_directa_get_solo_lectura_y_post_409_incluso_con_formulario_abierto(
    escenario, datos
):
    e = escenario
    _habilitar_operador_http(e)
    solicitud = _presentar_con_inicial(e, datos)
    doc1 = solicitud.documento_comprobante_inicial
    url_rev = reverse("documentos:revision", args=[doc1.pk])

    c_op = Client()
    c_op.force_login(e.usuarios["o"])
    # Formulario abierto antes del retiro.
    antes = c_op.get(url_rev)
    assert antes.status_code == 200
    assert antes.context["puede_revisar"] is True
    revision_esperada = antes.context["form"].initial["revision_esperada"]

    solicitud = _observar(e, solicitud)
    solicitud = _retirar_inicial(e, solicitud, datos)

    # GET posterior: modo solo lectura con aviso histórico y descarga conservada.
    despues = c_op.get(url_rev)
    html = despues.content.decode()
    assert despues.status_code == 200
    assert despues.context["puede_revisar"] is False
    assert despues.context["retirado_sin_uso"] is True
    assert "Retirado (evidencia histórica)" in html
    assert "Este respaldo inicial fue retirado por el solicitante" in html
    assert "Este documento todavía no está vinculado a un cobro." not in html
    assert "Registrar revisión" not in html
    assert reverse("documentos:archivo", args=[doc1.pk]) in html

    # POST desde formulario abierto antes del retiro (o POST directo) -> 409 sin crear revisión.
    resp_post = c_op.post(
        url_rev,
        {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": revision_esperada},
    )
    assert resp_post.status_code == 409
    assert not RevisionDocumento.objects.filter(documento=doc1).exists()

    # Permisos conservados: sin documentos.revisar -> 403; ajeno -> 404.
    c_titular = Client()
    c_titular.force_login(e.usuarios["a"])
    assert c_titular.post(
        url_rev, {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": 0}
    ).status_code == 403
    c_ajeno = Client()
    c_ajeno.force_login(e.usuarios["b"])
    assert c_ajeno.get(url_rev).status_code == 404
    assert c_ajeno.post(
        url_rev, {"resultado": "ACEPTADO", "motivo": "", "revision_esperada": 0}
    ).status_code == 404


def test_f01_cobros_nuevo_rechaza_retirado_reemplazado_actualizado_y_carrera(escenario, datos):
    e = escenario
    op = _habilitar_operador_http(e)
    solicitud = _presentar_con_inicial(e, datos)
    doc1 = solicitud.documento_comprobante_inicial
    url_cobro = reverse("facturacion:registrar_cobro", args=[solicitud.pk])

    c_op = Client()
    c_op.force_login(e.usuarios["o"])
    # Formulario abierto antes del retiro ofrecía doc1.
    get_antes = c_op.get(url_cobro)
    assert [d.pk for d in get_antes.context["form"].fields["documento"].queryset] == [doc1.pk]

    solicitud = _observar(e, solicitud)
    solicitud = _retirar_inicial(e, solicitud, datos)

    # Tras el retiro, GET no lo ofrece y POST (formulario previo o directo) responde 400.
    get_despues = c_op.get(url_cobro)
    assert list(get_despues.context["form"].fields["documento"].queryset) == []
    resp_post = c_op.post(
        url_cobro,
        {
            "medio": "BNA_COMUN",
            "numero_operacion": "OP-REUSO-1",
            "fecha_operacion": "2026-10-22",
            "importe": "50.00",
            "documento": str(doc1.pk),
        },
    )
    assert resp_post.status_code == 400
    assert not CobroExterno.objects.filter(solicitud=solicitud).exists()

    # respaldos_cobro también excluye versiones reemplazadas y usadas en ActualizacionRespaldo.
    s2 = _presentar_con_inicial(e, datos, operacion="OP-S2")
    v1 = s2.documento_comprobante_inicial
    cobro_s2 = registrar_cobro(
        actor=op,
        numero=s2.pk,
        datos={
            "medio": "BNA_COMUN",
            "numero_operacion": "OP-S2",
            "fecha_operacion": "2026-10-22",
            "importe": "40.00",
            "documento": str(v1.pk),
        },
    )
    act = actualizar_respaldo(
        actor=op,
        numero=s2.pk,
        clase="cobro",
        objeto_id=cobro_s2.pk,
        archivo=pdf(),
        motivo="Nueva versión vinculada al cobro",
        revision_esperada=diagnostico(s2)["revision"],
    )
    # También incorporamos una serie reemplazada sin cobro: v1_libre -> v2_libre.
    v1_libre = incorporar(
        actor=op,
        referencia=f"facturacion:{s2.pk}",
        archivo=pdf(),
        tipo="COMPROBANTE_COBRO",
        procedencia="EXTERNO_BANCO",
    )
    v2_libre = incorporar(
        actor=op,
        referencia=f"facturacion:{s2.pk}",
        archivo=pdf(),
        tipo="COMPROBANTE_COBRO",
        procedencia="EXTERNO_BANCO",
        reemplaza_id=v1_libre.pk,
    )
    disponibles = set(respaldos_cobro(op, s2).values_list("pk", flat=True))
    assert act.nuevo_id not in disponibles
    assert v1.pk not in disponibles
    assert v1_libre.pk not in disponibles
    assert v2_libre.pk in disponibles


def test_b1_serie_compartida_retirado_excluido_de_sucesores_actualizar_y_corregir_cobro(
    escenario, datos
):
    e = escenario
    op = _habilitar_operador_http(e)
    solicitud = _presentar_con_inicial(e, datos, operacion="OP-SERIE-1")
    doc1 = solicitud.documento_comprobante_inicial

    c1 = registrar_cobro(
        actor=op,
        numero=solicitud.pk,
        datos={
            "medio": "BNA_COMUN",
            "numero_operacion": "OP-SERIE-1",
            "fecha_operacion": "2026-10-22",
            "importe": "30.00",
            "documento": str(doc1.pk),
        },
    )
    actualizar_respaldo(
        actor=op,
        numero=solicitud.pk,
        clase="cobro",
        objeto_id=c1.pk,
        archivo=pdf(),
        motivo="Versión 2 del cobro",
        revision_esperada=diagnostico(solicitud)["revision"],
    )
    doc2 = respaldo_actual(c1, refrescar=True)
    assert doc2.version == 2

    # Corrección con nuevo archivo continúa la serie compartida (doc3 v3).
    solicitud = _observar(e, solicitud, "Subir respaldo nuevo")
    solicitud = corregir_solicitud_facturacion(
        actor=e.actores["a"],
        numero_publico=solicitud.pk,
        datos=_datos_pago(datos, operacion="OP-SERIE-1"),
        version_esperada=solicitud.version_concurrencia,
        archivo_comprobante=png("v3_inicial.png"),
    )
    doc3 = solicitud.documento_comprobante_inicial
    assert doc3.serie == doc2.serie and doc3.version == 3

    # Antes del retiro de doc3, doc3 sí aparecía como sucesor elegible; capturamos revisión previa.
    assert [d.pk for d in sucesores_respaldo_cobro(op, doc2, solicitud=solicitud)] == [doc3.pk]
    revision_previa = diagnostico(solicitud)["revision"]

    # Nueva observación y retiro explícito de doc3.
    solicitud = _observar(e, solicitud, "Retirar comprobante inicial v3")
    solicitud = _retirar_inicial(e, solicitud, datos)
    revision_actual = diagnostico(solicitud)["revision"]

    # 1) Helpers de sucesores excluyen doc3 (con y sin argumento solicitud explícito).
    assert list(sucesores_respaldo(op, doc2)) == []
    assert list(sucesores_respaldo_cobro(op, doc2, solicitud=solicitud)) == []

    # 2) ModificarCobroView (GET, POST con formulario previo y POST directo con revisión nueva).
    c_op = Client()
    c_op.force_login(e.usuarios["o"])
    url_mod = reverse("facturacion:corregir_cobro", args=[solicitud.pk, c1.pk])
    resp_get = c_op.get(url_mod)
    assert resp_get.status_code == 200
    assert list(resp_get.context["form"].fields["nuevo_id"].queryset) == []

    payload_mod = {
        "medio": c1.medio,
        "numero_operacion": c1.numero_operacion,
        "fecha_operacion": c1.fecha_operacion.isoformat(),
        "importe": str(c1.importe),
        "motivo": "Intentar vincular v3 retirada",
        "resultado_esperado": c1.resultado,
        "nuevo_id": str(doc3.pk),
    }
    assert c_op.post(url_mod, {**payload_mod, "revision": revision_previa}).status_code == 400
    assert c_op.post(url_mod, {**payload_mod, "revision": revision_actual}).status_code == 400

    # Servicios directos de corregir_cobro: con revisión previa -> 409; sin/nueva revisión -> 400.
    with pytest.raises(ConflictoConcurrenciaError):
        corregir_cobro(
            actor=op,
            numero=solicitud.pk,
            cobro_id=c1.pk,
            datos={**payload_mod, "importe": "35.00"},
            nuevo_id=doc3.pk,
            revision_esperada=revision_previa,
        )
    with pytest.raises(ValidationError):
        corregir_cobro(
            actor=op,
            numero=solicitud.pk,
            cobro_id=c1.pk,
            datos={**payload_mod, "importe": "35.00"},
            nuevo_id=doc3.pk,
            revision_esperada=revision_actual,
        )

    # 3) ActualizarRespaldoView (POST directo a /respaldos/cobro/<id>/) y actualizar_respaldo.
    url_act = reverse("facturacion:actualizar_respaldo", args=[solicitud.pk, "cobro", c1.pk])
    assert (
        c_op.post(
            url_act,
            {
                "nuevo_id": str(doc3.pk),
                "motivo": "Formulario abierto antes del retiro",
                "revision": revision_previa,
            },
        ).status_code
        == 409
    )
    resp_act_directo = c_op.post(
        url_act,
        {
            "nuevo_id": str(doc3.pk),
            "motivo": "POST directo con revisión nueva",
            "revision": revision_actual,
        },
    )
    assert resp_act_directo.status_code == 400
    assert list(resp_act_directo.context["opciones"]) == []

    with pytest.raises(ValidationError):
        actualizar_respaldo(
            actor=op,
            numero=solicitud.pk,
            clase="cobro",
            objeto_id=c1.pk,
            nuevo_id=doc3.pk,
            motivo="Servicio directo con v3 retirada",
            revision_esperada=revision_actual,
        )
    assert respaldo_actual(c1, refrescar=True).pk == doc2.pk

    # 4) Correcciones legítimas sobre c1 siguen funcionando (archivo nuevo y cambio de datos).
    act_valida = actualizar_respaldo(
        actor=op,
        numero=solicitud.pk,
        clase="cobro",
        objeto_id=c1.pk,
        archivo=pdf(),
        motivo="Nuevo archivo válido v4",
        revision_esperada=diagnostico(solicitud)["revision"],
    )
    assert act_valida.nuevo.version == 4
    assert respaldo_actual(c1, refrescar=True).pk == act_valida.nuevo_id

    c2 = corregir_cobro(
        actor=op,
        numero=solicitud.pk,
        cobro_id=c1.pk,
        datos={
            "medio": c1.medio,
            "numero_operacion": c1.numero_operacion,
            "fecha_operacion": c1.fecha_operacion.isoformat(),
            "importe": "45.00",
            "motivo": "Ajuste de importe conservando respaldo vigente v4",
        },
        revision_esperada=diagnostico(solicitud)["revision"],
    )
    assert c2.documento.version == 5
    assert c2.documento.reemplaza_id == act_valida.nuevo_id


def test_b1_comprobante_externo_invariante_estructural_imposible_para_retirado(escenario, datos):
    e = escenario
    op = _habilitar_operador_http(e)
    solicitud = _presentar_con_inicial(e, datos, operacion="OP-COMP-1")
    doc_retirado = solicitud.documento_comprobante_inicial
    solicitud = _observar(e, solicitud)
    solicitud = _retirar_inicial(e, solicitud, datos)
    comp = factura(e, solicitud, numero="7001")

    # Por tipo y serie (trigger facturacion_respaldo + tipo=anterior.tipo), jamás es sucesor.
    assert list(sucesores_respaldo_comprobante(op, comp.documento)) == []
    with pytest.raises(ValidationError):
        actualizar_respaldo(
            actor=op,
            numero=solicitud.pk,
            clase="comprobante",
            objeto_id=comp.pk,
            nuevo_id=doc_retirado.pk,
            motivo="Intento incompatible",
            revision_esperada=diagnostico(solicitud)["revision"],
        )
    with pytest.raises(ValidationError):
        corregir_comprobante(
            actor=op,
            numero=solicitud.pk,
            comprobante_id=comp.pk,
            datos={
                "cuit_emisor": comp.cuit_emisor,
                "letra": comp.letra,
                "punto_venta": str(comp.punto_venta),
                "numero": str(comp.numero + 1),
                "fecha_emision": comp.fecha_emision.isoformat(),
                "importe": str(comp.importe),
                "procedencia": comp.procedencia,
                "origen_aclaracion": "",
                "motivo": "Intentar usar COMPROBANTE_COBRO retirado",
                "revision": diagnostico(solicitud)["revision"],
                "nuevo": str(doc_retirado.pk),
            },
        )


def test_b1_corregir_cobro_rectificado_no_clona_documento_retirado_y_preserva_validos(
    escenario, datos
):
    e = escenario
    op = _habilitar_operador_http(e)

    # 1) Comprobante inicial vinculado a cobro vigente -> retiro -> confirmación -> rectificación.
    solicitud = _presentar_con_inicial(e, datos, operacion="OP-CLON-1")
    doc1 = solicitud.documento_comprobante_inicial
    c1 = registrar_cobro(
        actor=op,
        numero=solicitud.pk,
        datos={
            "medio": "BNA_COMUN",
            "numero_operacion": "OP-CLON-1",
            "fecha_operacion": "2026-10-22",
            "importe": "80.00",
            "documento": str(doc1.pk),
        },
    )
    solicitud = _observar(e, solicitud, "Retirar respaldo inicial")
    solicitud = _retirar_inicial(e, solicitud, datos)
    aceptar(e, doc1)
    verificar_cobro(
        actor=op, numero=solicitud.pk, cobro_id=c1.pk, datos={"resultado": "CONFIRMADO"}
    )
    c1.refresh_from_db()
    revision_antes_rectificar = diagnostico(solicitud)["revision"]

    # 2) Al rectificar el cobro, doc1 queda retirado sin uso vigente.
    rectificar_cobro(
        actor=op, numero=solicitud.pk, cobro_id=c1.pk, motivo="Monto incorrecto en extracto"
    )
    c1.refresh_from_db()
    assert c1.resultado == "RECTIFICADO"
    assert documento_retirado_sin_uso(solicitud, doc1, refrescar=True) is True
    revision_actual = diagnostico(solicitud)["revision"]

    c_op = Client()
    c_op.force_login(e.usuarios["o"])
    url_mod = reverse("facturacion:corregir_cobro", args=[solicitud.pk, c1.pk])
    docs_antes = Documento.objects.filter(tramite_base=solicitud.tramite_base).count()
    cobros_antes = CobroExterno.todos.filter(solicitud=solicitud).count()

    # 3) Formulario obsoleto abierto antes de rectificar -> 409 en HTTP y servicio.
    payload_base = {
        "medio": c1.medio,
        "numero_operacion": c1.numero_operacion,
        "fecha_operacion": c1.fecha_operacion.isoformat(),
        "importe": "95.00",
        "motivo": "Corregir importe del cobro rectificado",
    }
    resp_obsoleto = c_op.post(
        url_mod,
        {
            **payload_base,
            "resultado_esperado": "CONFIRMADO",
            "revision": revision_antes_rectificar,
        },
    )
    assert resp_obsoleto.status_code == 409
    with pytest.raises(ConflictoConcurrenciaError):
        corregir_cobro(
            actor=op,
            numero=solicitud.pk,
            cobro_id=c1.pk,
            datos=payload_base,
            resultado_esperado="CONFIRMADO",
            revision_esperada=revision_antes_rectificar,
        )

    # 4) POST directo y servicio sin archivo ni nuevo_id -> rechaza clonación implícita (400).
    resp_clon = c_op.post(
        url_mod,
        {
            **payload_base,
            "resultado_esperado": "RECTIFICADO",
            "revision": revision_actual,
        },
    )
    assert resp_clon.status_code == 400
    assert "retirado" in resp_clon.content.decode().lower()

    with pytest.raises(ValidationError, match="retirado"):
        corregir_cobro(
            actor=op,
            numero=solicitud.pk,
            cobro_id=c1.pk,
            datos=payload_base,
            resultado_esperado="RECTIFICADO",
            revision_esperada=revision_actual,
        )

    # Ningún fallo deja nuevas versiones, cobros ni sustituciones.
    c1.refresh_from_db()
    assert not c1.sustituido
    assert Documento.objects.filter(tramite_base=solicitud.tramite_base).count() == docs_antes
    assert CobroExterno.todos.filter(solicitud=solicitud).count() == cobros_antes

    # 5) Corrección válida aportando un archivo nuevo -> 302 con versión nueva del archivo subido.
    resp_ok = c_op.post(
        url_mod,
        {
            **payload_base,
            "resultado_esperado": "RECTIFICADO",
            "revision": revision_actual,
            "archivo": pdf(),
        },
    )
    assert resp_ok.status_code == 302
    c1.refresh_from_db()
    assert c1.sustituido
    c2 = CobroExterno.objects.get(solicitud=solicitud)
    assert c2.reemplaza_id == c1.pk
    assert c2.importe == Decimal("95.00")
    assert c2.documento.version == 2
    assert c2.documento.reemplaza_id == doc1.pk
    assert c2.documento.formato == "application/pdf"
    assert documento_retirado_sin_uso(solicitud, c2.documento, refrescar=True) is False

    # 6) Cobro rectificado cuyo documento NUNCA fue retirado -> corrección sin archivo funciona.
    s_val = _presentar_con_inicial(e, datos, operacion="OP-NO-RETIRADO")
    doc_val = s_val.documento_comprobante_inicial
    c_val = registrar_cobro(
        actor=op,
        numero=s_val.pk,
        datos={
            "medio": "BNA_COMUN",
            "numero_operacion": "OP-NO-RETIRADO",
            "fecha_operacion": "2026-10-22",
            "importe": "60.00",
            "documento": str(doc_val.pk),
        },
    )
    aceptar(e, doc_val)
    verificar_cobro(actor=op, numero=s_val.pk, cobro_id=c_val.pk, datos={"resultado": "CONFIRMADO"})
    rectificar_cobro(actor=op, numero=s_val.pk, cobro_id=c_val.pk, motivo="Fecha incorrecta")
    c_val.refresh_from_db()
    resp_val = c_op.post(
        reverse("facturacion:corregir_cobro", args=[s_val.pk, c_val.pk]),
        {
            "medio": c_val.medio,
            "numero_operacion": c_val.numero_operacion,
            "fecha_operacion": "2026-10-23",
            "importe": str(c_val.importe),
            "motivo": "Corregir fecha conservando respaldo nunca retirado",
            "resultado_esperado": "RECTIFICADO",
            "revision": diagnostico(s_val)["revision"],
        },
    )
    assert resp_val.status_code == 302
    c_val_nuevo = CobroExterno.objects.get(solicitud=s_val)
    assert c_val_nuevo.reemplaza_id == c_val.pk
    assert str(c_val_nuevo.fecha_operacion) == "2026-10-23"
    assert c_val_nuevo.documento.version == 2


def test_b2_rendimiento_consultas_constantes_al_escalar_solicitudes_eventos_y_cobros(
    escenario, datos
):
    e = escenario
    op = _habilitar_operador_http(e)

    def crear_solicitud_compleja(indice, *, ciclos_extra, cobros_n, actualizaciones_n):
        sol = _presentar_con_inicial(e, datos, operacion=f"B2-INIT-{indice}")
        sol = _observar(e, sol, "Observar inicial")
        sol = _retirar_inicial(e, sol, datos)
        for paso in range(ciclos_extra):
            sol = _observar(e, sol, f"Obs extra {paso}")
            sol = corregir_solicitud_facturacion(
                actor=e.actores["a"],
                numero_publico=sol.pk,
                datos=dict(datos, observaciones=f"Corrección {paso}"),
                version_esperada=sol.version_concurrencia,
            )
        comp = factura(e, sol, numero=str(8000 + indice))
        actualizar_respaldo(
            actor=op,
            numero=sol.pk,
            clase="comprobante",
            objeto_id=comp.pk,
            archivo=pdf(),
            motivo="Actualización factura",
            revision_esperada=diagnostico(sol)["revision"],
        )
        for idx_c in range(cobros_n):
            c = registrar_cobro(
                actor=op,
                numero=sol.pk,
                archivo=pdf(),
                datos={
                    "medio": "BNA_COMUN",
                    "numero_operacion": f"B2-{indice}-{idx_c}",
                    "fecha_operacion": "2026-10-22",
                    "importe": "10.00",
                },
            )
            for idx_a in range(actualizaciones_n):
                actualizar_respaldo(
                    actor=op,
                    numero=sol.pk,
                    clase="cobro",
                    objeto_id=c.pk,
                    archivo=pdf(),
                    motivo=f"Act cobro {idx_a}",
                    revision_esperada=diagnostico(sol)["revision"],
                )
        return sol

    chicas = [
        crear_solicitud_compleja(i, ciclos_extra=0, cobros_n=1, actualizaciones_n=1)
        for i in range(2)
    ]
    grandes = [
        crear_solicitud_compleja(10 + i, ciclos_extra=3, cobros_n=3, actualizaciones_n=2)
        for i in range(6)
    ]
    pks_chico = [s.pk for s in chicas]
    pks_grande = [s.pk for s in grandes]
    visibles = filtrar_solicitudes_visibles(op)

    def _medir_precarga_y_bucle(pks):
        consulta = visibles.filter(pk__in=pks).prefetch_related(
            Prefetch(
                "comprobantes",
                queryset=ComprobanteExterno.objects.select_related("documento").prefetch_related(
                    prefetch_actualizaciones_respaldo()
                ),
            ),
            Prefetch(
                "cobros",
                queryset=CobroExterno.objects.select_related(
                    "documento", "verificacion__rectificacion"
                ).prefetch_related(prefetch_actualizaciones_respaldo()),
            ),
            Prefetch(
                "eventos",
                queryset=EventoFacturacion.objects.filter(tipo_evento="CORRECCION").only(
                    "id", "solicitud_id", "tipo_evento", "snapshot_datos"
                ),
                to_attr="eventos_correccion",
            ),
        )
        with CaptureQueriesContext(connection) as precarga:
            lote = list(consulta)
        with CaptureQueriesContext(connection) as bucle:
            for sol in lote:
                cobros_sol = list(sol.cobros.all())
                comprobantes_sol = list(sol.comprobantes.all())
                retirados = respaldos_retirados_sin_uso(sol, cobros=cobros_sol)
                assert len(retirados) == 1
                respaldos_solo_rectificados(cobros_sol)
                for c in cobros_sol:
                    assert respaldo_actual(c) is not None
                for comp in comprobantes_sol:
                    assert respaldo_actual(comp) is not None
        return len(precarga), len(bucle)

    precarga_chico, bucle_chico = _medir_precarga_y_bucle(pks_chico)
    precarga_grande, bucle_grande = _medir_precarga_y_bucle(pks_grande)
    # Constante en precarga dentro del lote y cero consultas adicionales dentro del bucle.
    assert precarga_grande == precarga_chico
    assert bucle_chico == 0 and bucle_grande == 0

    # End-to-end en solicitudes_atencion: diferenciamos las consultas propias de F01/precarga
    # (eventos de corrección y actualizaciones de respaldo) de las consultas preexistentes por
    # solicitud de documentos_visibles/revisiones en acciones_inmediatas.
    def _contar_consultas_f01(pks):
        with CaptureQueriesContext(connection) as ctx:
            solicitudes_atencion(op, visibles.filter(pk__in=pks))
        q_eventos = [
            q["sql"]
            for q in ctx.captured_queries
            if '"facturacion_eventofacturacion"' in q["sql"]
            and '"facturacion_solicitudfacturacion"' not in q["sql"]
        ]
        q_actualizaciones = [
            q["sql"]
            for q in ctx.captured_queries
            if '"facturacion_actualizacionrespaldo"' in q["sql"]
        ]
        return len(ctx), len(q_eventos), len(q_actualizaciones)

    total_chico_antes, ev_chico, act_chico = _contar_consultas_f01(pks_chico)
    _, ev_grande, act_grande = _contar_consultas_f01(pks_grande)
    assert ev_chico == ev_grande == 1
    assert act_chico == act_grande

    # Agregar eventos de corrección adicionales no suma ninguna consulta total a la bandeja.
    for sol in chicas:
        for paso in range(4):
            sol = _observar(e, sol, f"Obs adicional {paso}")
            sol = corregir_solicitud_facturacion(
                actor=e.actores["a"],
                numero_publico=sol.pk,
                datos=dict(datos, observaciones=f"Extra {paso}"),
                version_esperada=sol.version_concurrencia,
            )
    total_chico_despues, ev_despues, act_despues = _contar_consultas_f01(pks_chico)
    assert total_chico_despues == total_chico_antes
    assert ev_despues == ev_chico == 1
    assert act_despues == act_chico


def test_b3_detalle_facturacion_no_agrega_consultas_f01_por_cobro_o_evento(escenario, datos):
    e = escenario
    op = _habilitar_operador_http(e)

    def _crear_detalle(prefijo, *, ciclos_extra, cobros_n, actualizaciones_n, numero_factura):
        sol = _presentar_con_inicial(e, datos, operacion=f"{prefijo}-INIT")
        sol = _observar(e, sol, "Observar inicial")
        sol = _retirar_inicial(e, sol, datos)
        for paso in range(ciclos_extra):
            sol = _observar(e, sol, f"Obs {paso}")
            sol = corregir_solicitud_facturacion(
                actor=e.actores["a"],
                numero_publico=sol.pk,
                datos=dict(datos, observaciones=f"Corrección {paso}"),
                version_esperada=sol.version_concurrencia,
            )
        comp = factura(e, sol, numero=str(numero_factura))
        actualizar_respaldo(
            actor=op,
            numero=sol.pk,
            clase="comprobante",
            objeto_id=comp.pk,
            archivo=pdf(),
            motivo="Act comprobante",
            revision_esperada=diagnostico(sol)["revision"],
        )
        for idx_c in range(cobros_n):
            c = registrar_cobro(
                actor=op,
                numero=sol.pk,
                archivo=pdf(),
                datos={
                    "medio": "BNA_COMUN",
                    "numero_operacion": f"{prefijo}-C{idx_c}",
                    "fecha_operacion": "2026-10-22",
                    "importe": "10.00",
                },
            )
            for idx_a in range(actualizaciones_n):
                actualizar_respaldo(
                    actor=op,
                    numero=sol.pk,
                    clase="cobro",
                    objeto_id=c.pk,
                    archivo=pdf(),
                    motivo=f"Act cobro {idx_a}",
                    revision_esperada=diagnostico(sol)["revision"],
                )
        return sol

    s_chica = _crear_detalle(
        "DET-CH", ciclos_extra=0, cobros_n=1, actualizaciones_n=1, numero_factura=8501
    )
    s_grande = _crear_detalle(
        "DET-GR", ciclos_extra=4, cobros_n=4, actualizaciones_n=2, numero_factura=8502
    )

    c_op = Client()
    c_op.force_login(e.usuarios["o"])

    def _medir_detalle(sol):
        with CaptureQueriesContext(connection) as ctx:
            resp = c_op.get(reverse("facturacion:detalle", args=[sol.pk]))
        assert resp.status_code == 200
        q_eventos = [
            q["sql"] for q in ctx.captured_queries if '"facturacion_eventofacturacion"' in q["sql"]
        ]
        q_actualizaciones = [
            q["sql"]
            for q in ctx.captured_queries
            if '"facturacion_actualizacionrespaldo"' in q["sql"]
        ]
        return len(q_eventos), len(q_actualizaciones)

    # En GET /facturacion/<n>/, las consultas sobre eventos y actualizaciones de respaldo
    # permanecen constantes sin crecer por cada cobro o evento (se distinguen de las consultas
    # preexistentes de historial/revisión documental en _contexto_detalle).
    ev_chica, act_chica = _medir_detalle(s_chica)
    ev_grande, act_grande = _medir_detalle(s_grande)
    assert ev_chica == ev_grande == 1
    assert act_chica == act_grande

    # Al invocar acciones_inmediatas reutilizando las colecciones de _contexto_detalle,
    # el cálculo introducido por F01 no consulta eventos, cobros, comprobantes ni actualizaciones.
    eventos_g = list(s_grande.eventos.all())
    comprobantes_g, _ = resumen_comprobantes(s_grande)
    cobros_g, _, _ = resumen_cobros(s_grande)
    with CaptureQueriesContext(connection) as ctx_acciones:
        acciones_inmediatas(
            op,
            s_grande,
            comprobantes=comprobantes_g,
            cobros=cobros_g,
            eventos=eventos_g,
        )
    sqls = [q["sql"] for q in ctx_acciones.captured_queries]
    assert not any('"facturacion_eventofacturacion"' in s for s in sqls)
    assert not any('"facturacion_actualizacionrespaldo"' in s for s in sqls)
    assert not any('"facturacion_cobroexterno"' in s for s in sqls)
    assert not any('"facturacion_comprobanteexterno"' in s for s in sqls)


def test_b3_compatibilidad_historica_snapshots_incompletos_o_invalidos_no_deducen_retiro(
    escenario, datos
):
    e = escenario
    op = _habilitar_operador_http(e)
    solicitud = _presentar_con_inicial(e, datos, operacion="OP-HIST-1")
    doc1 = solicitud.documento_comprobante_inicial
    # Simulamos eventos históricos con esquemas desconocidos, claves ausentes o IDs inválidos.
    snapshots_ambiguos = [
        {},
        {"esquema_version": 2, "tipo_evento": "CORRECCION", "antes": {}, "despues": {}},
        {
            "esquema_version": 1,
            "tipo_evento": "CORRECCION",
            "antes": {
                "documento_comprobante_inicial": {"id": doc1.pk, "tipo": "COMPROBANTE_COBRO"}
            },
            "despues": {},  # clave ausente != None
        },
        {
            "esquema_version": 1,
            "tipo_evento": "CORRECCION",
            "antes": {
                "documento_comprobante_inicial": {
                    "id": str(doc1.pk),
                    "tipo": "COMPROBANTE_COBRO",
                }
            },
            "despues": {"documento_comprobante_inicial": None},
        },
        {
            "esquema_version": 1,
            "tipo_evento": "CORRECCION",
            "antes": {"documento_comprobante_inicial": {"id": True, "tipo": "COMPROBANTE_COBRO"}},
            "despues": {"documento_comprobante_inicial": None},
        },
        {
            "esquema_version": 1,
            "tipo_evento": "CORRECCION",
            "antes": {"documento_comprobante_inicial": {"id": doc1.pk, "tipo": "ANEXO_SOLICITUD"}},
            "despues": {"documento_comprobante_inicial": None},
        },
    ]
    for snap in snapshots_ambiguos:
        EventoFacturacion.objects.create(
            solicitud=solicitud,
            actor=e.usuarios["a"],
            tipo_evento="CORRECCION",
            estado_resultante="PRESENTADA",
            snapshot_datos=snap,
        )

    assert respaldos_retirados_sin_uso(solicitud, refrescar=True) == set()
    assert not documento_retirado_sin_uso(solicitud, doc1, refrescar=True)
    assert any("Revisar" in a.texto for a in acciones_inmediatas(op, solicitud))
    assert doc1.pk in set(respaldos_cobro(op, solicitud).values_list("pk", flat=True))


def test_b3_casos_borde_adicionales_reemplazos_aceptado_compartido_rectificado_y_cierre(
    escenario, datos
):
    e = escenario
    op = _habilitar_operador_http(e)

    # A) Documentos adicionales nunca declarados como inicial + reemplazos sucesivos + cierre.
    s = _presentar_con_inicial(e, datos, operacion="OP-BORDE-A")
    doc1 = s.documento_comprobante_inicial
    anexo = incorporar(
        actor=e.actores["a"],
        referencia=f"facturacion:{s.pk}",
        archivo=pdf(),
        tipo="ANEXO_SOLICITUD",
        procedencia="SOLICITANTE",
    )
    directo = incorporar(
        actor=op,
        referencia=f"facturacion:{s.pk}",
        archivo=pdf(),
        tipo="COMPROBANTE_COBRO",
        procedencia="EXTERNO_BANCO",
    )
    # Reemplazo doc1 -> doc2 (NO es retiro).
    s = _observar(e, s, "Reemplazar inicial")
    s = corregir_solicitud_facturacion(
        actor=e.actores["a"],
        numero_publico=s.pk,
        datos=_datos_pago(datos, operacion="OP-BORDE-A"),
        version_esperada=s.version_concurrencia,
        archivo_comprobante=png("v2.png"),
    )
    doc2 = s.documento_comprobante_inicial
    assert doc2.reemplaza_id == doc1.pk
    assert respaldos_retirados_sin_uso(s, refrescar=True) == set()

    # Aceptamos doc2 y luego el titular retira doc2 sin cobro vigente.
    aceptar(e, doc2)
    s = _observar(e, s, "Retirar v2 aceptado")
    s = _retirar_inicial(e, s, datos)
    assert respaldos_retirados_sin_uso(s, refrescar=True) == {doc2.pk}
    assert anexo.pk not in respaldos_retirados_sin_uso(s, refrescar=True)
    assert directo.pk not in respaldos_retirados_sin_uso(s, refrescar=True)
    assert directo.pk in set(respaldos_cobro(op, s).values_list("pk", flat=True))
    assert doc2.pk not in set(respaldos_cobro(op, s).values_list("pk", flat=True))

    # doc2 previamente aceptado conserva su revisión en solo lectura y rechaza nuevas revisiones.
    c_op = Client()
    c_op.force_login(e.usuarios["o"])
    rev_doc2 = c_op.get(reverse("documentos:revision", args=[doc2.pk]))
    assert rev_doc2.status_code == 200
    assert rev_doc2.context["puede_revisar"] is False
    assert "Aceptado" in rev_doc2.content.decode()
    rev_id = doc2.revisiones.order_by("-pk").first().pk
    with pytest.raises(ConflictoRevision):
        revisar(
            actor=op,
            documento_id=doc2.pk,
            resultado="OBSERVADO",
            motivo="No debe admitir nueva revisión",
            revision_esperada=rev_id,
        )

    # Nueva carga posterior (doc3): sólo doc2 queda retirado; doc3 activo.
    s = _observar(e, s, "Volver a declarar")
    s = corregir_solicitud_facturacion(
        actor=e.actores["a"],
        numero_publico=s.pk,
        datos=_datos_pago(datos, operacion="OP-BORDE-A2"),
        version_esperada=s.version_concurrencia,
        archivo_comprobante=png("v3.png"),
    )
    doc3 = s.documento_comprobante_inicial
    assert respaldos_retirados_sin_uso(s, refrescar=True) == {doc2.pk}
    assert not documento_retirado_sin_uso(s, doc3, refrescar=True)

    # Cierre administrativo con doc2 retirado sin uso: no bloquea el cierre.
    f = factura(e, s, numero="9001")
    aceptar(e, f.documento)
    c_final = registrar_cobro(
        actor=op,
        numero=s.pk,
        datos={
            "medio": "BNA_COMUN",
            "numero_operacion": "OP-BORDE-A2",
            "fecha_operacion": "2026-10-22",
            "importe": "100.25",
            "documento": str(doc3.pk),
        },
    )
    aceptar(e, doc3)
    verificar_cobro(
        actor=op, numero=s.pk, cobro_id=c_final.pk, datos={"resultado": "CONFIRMADO"}
    )
    resolver(e, s)
    s.refresh_from_db()
    assert s.estado == "CERRADA"

    # B) Documento retirado que YA respalda un cobro vigente + posterior rectificación.
    s_comp = _presentar_con_inicial(e, datos, operacion="OP-COMP-VIG")
    doc_comp = s_comp.documento_comprobante_inicial
    cobro_vig = registrar_cobro(
        actor=op,
        numero=s_comp.pk,
        datos={
            "medio": "BNA_COMUN",
            "numero_operacion": "OP-COMP-VIG",
            "fecha_operacion": "2026-10-22",
            "importe": "100.25",
            "documento": str(doc_comp.pk),
        },
    )
    s_comp = _observar(e, s_comp, "Retirar inicial aunque ya existe cobro")
    s_comp = _retirar_inicial(e, s_comp, datos)
    # Mientras cobro_vig esté activo, doc_comp sigue en uso y es revisable.
    assert respaldos_retirados_sin_uso(s_comp, refrescar=True) == set()
    aceptar(e, doc_comp)
    verificar_cobro(
        actor=op, numero=s_comp.pk, cobro_id=cobro_vig.pk, datos={"resultado": "CONFIRMADO"}
    )
    # Al rectificar cobro_vig, ya no hay uso vigente -> pasa a retirado sin uso.
    rectificar_cobro(
        actor=op, numero=s_comp.pk, cobro_id=cobro_vig.pk, motivo="Cobro cargado por error"
    )
    assert respaldos_retirados_sin_uso(s_comp, refrescar=True) == {doc_comp.pk}
    with pytest.raises(ConflictoRevision):
        revisar(
            actor=op,
            documento_id=doc_comp.pk,
            resultado="OBSERVADO",
            motivo="Ya sin uso vigente",
            revision_esperada=doc_comp.revisiones.order_by("-pk").first().pk,
        )

    # C) Cobro rectificado sobre documento NUNCA retirado -> fuera de respaldos_retirados_sin_uso.
    s_rect = _presentar_con_inicial(e, datos, operacion="OP-SOLO-RECT")
    doc_rect = s_rect.documento_comprobante_inicial
    c_rect = registrar_cobro(
        actor=op,
        numero=s_rect.pk,
        datos={
            "medio": "BNA_COMUN",
            "numero_operacion": "OP-SOLO-RECT",
            "fecha_operacion": "2026-10-22",
            "importe": "50.00",
            "documento": str(doc_rect.pk),
        },
    )
    aceptar(e, doc_rect)
    verificar_cobro(
        actor=op, numero=s_rect.pk, cobro_id=c_rect.pk, datos={"resultado": "CONFIRMADO"}
    )
    rectificar_cobro(actor=op, numero=s_rect.pk, cobro_id=c_rect.pk, motivo="Error de banco")
    assert respaldos_retirados_sin_uso(s_rect, refrescar=True) == set()


def test_b3_revalidacion_transaccional_ignora_relaciones_cacheadas_obsoletas(escenario, datos):
    e = escenario
    op = _habilitar_operador_http(e)
    solicitud = _presentar_con_inicial(e, datos, operacion="OP-CACHE-1")
    doc1 = solicitud.documento_comprobante_inicial

    # Precargamos la solicitud ANTES del retiro (caché obsoleta en memoria).
    solicitud_obsoleta = (
        SolicitudFacturacion.objects.select_related("documento_comprobante_inicial", "tramite_base")
        .prefetch_related(
            Prefetch(
                "eventos",
                queryset=EventoFacturacion.objects.filter(tipo_evento="CORRECCION"),
                to_attr="eventos_correccion",
            )
        )
        .get(pk=solicitud.pk)
    )
    assert solicitud_obsoleta.eventos_correccion == []
    assert solicitud_obsoleta.documento_comprobante_inicial_id == doc1.pk

    # Persistimos el retiro en BD sin tocar la instancia obsoleta.
    solicitud = _observar(e, solicitud)
    solicitud = _retirar_inicial(e, solicitud, datos)

    # refrescar=True ignora la caché obsoleta y lee el estado vigente de BD.
    assert respaldos_retirados_sin_uso(solicitud_obsoleta, refrescar=True) == {doc1.pk}
    assert documento_retirado_sin_uso(solicitud_obsoleta, doc1, refrescar=True) is True
    assert list(respaldos_cobro(op, solicitud_obsoleta, refrescar=True)) == []

    # En transacciones concurrentes reales, retiro y revisión/registro se serializan sin fuga.
    s_race = _presentar_con_inicial(e, datos, operacion="OP-RACE-1")
    doc_race = s_race.documento_comprobante_inicial
    s_race = _observar(e, s_race)
    version_obs = s_race.version_concurrencia
    barrera = Barrier(2)

    def tarea_retirar():
        try:
            barrera.wait()
            corregir_solicitud_facturacion(
                actor=e.actores["a"],
                numero_publico=s_race.pk,
                datos=dict(datos, presento_comprobante_pago=False, retirar_comprobante=True),
                version_esperada=version_obs,
            )
            return "retirado"
        finally:
            connections.close_all()

    def tarea_revisar():
        try:
            barrera.wait()
            revisar(
                actor=op,
                documento_id=doc_race.pk,
                resultado="ACEPTADO",
                motivo="",
                revision_esperada=0,
            )
            return "revisado"
        except ConflictoRevision:
            return "conflicto"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_ret = pool.submit(tarea_retirar)
        f_rev = pool.submit(tarea_revisar)
        res_ret, res_rev = f_ret.result(), f_rev.result()

    assert res_ret == "retirado"
    assert res_rev in {"revisado", "conflicto"}
    # Tras terminar ambas transacciones, el documento retirado jamás admite nuevas revisiones.
    ultima_rev_race = (
        doc_race.revisiones.order_by("-pk").values_list("pk", flat=True).first() or 0
    )
    with pytest.raises(ConflictoRevision):
        revisar(
            actor=op,
            documento_id=doc_race.pk,
            resultado="OBSERVADO",
            motivo="Post carrera",
            revision_esperada=ultima_rev_race,
        )

    # Carrera concurrente equivalente entre retiro explícito y registrar_cobro reutilizando doc.
    s_race2 = _presentar_con_inicial(e, datos, operacion="OP-RACE-2")
    doc_race2 = s_race2.documento_comprobante_inicial
    s_race2 = _observar(e, s_race2)
    version_obs2 = s_race2.version_concurrencia
    barrera2 = Barrier(2)

    def tarea_retirar_2():
        try:
            barrera2.wait()
            corregir_solicitud_facturacion(
                actor=e.actores["a"],
                numero_publico=s_race2.pk,
                datos=dict(datos, presento_comprobante_pago=False, retirar_comprobante=True),
                version_esperada=version_obs2,
            )
            return "retirado"
        finally:
            connections.close_all()

    def tarea_cobro_2():
        try:
            barrera2.wait()
            registrar_cobro(
                actor=op,
                numero=s_race2.pk,
                datos={
                    "medio": "BNA_COMUN",
                    "numero_operacion": "OP-RACE-2",
                    "fecha_operacion": "2026-10-22",
                    "importe": "10.00",
                    "documento": str(doc_race2.pk),
                },
            )
            return "cobro"
        except (ValidationError, ConflictoConcurrenciaError):
            return "rechazado"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_ret2 = pool.submit(tarea_retirar_2)
        f_cob2 = pool.submit(tarea_cobro_2)
        res_ret2, res_cob2 = f_ret2.result(), f_cob2.result()

    assert res_ret2 == "retirado"
    assert res_cob2 in {"cobro", "rechazado"}
    if res_cob2 == "rechazado":
        assert not CobroExterno.objects.filter(solicitud=s_race2).exists()
        assert documento_retirado_sin_uso(s_race2, doc_race2, refrescar=True) is True
    else:
        assert CobroExterno.objects.filter(solicitud=s_race2, documento=doc_race2).exists()
        assert documento_retirado_sin_uso(s_race2, doc_race2, refrescar=True) is False
