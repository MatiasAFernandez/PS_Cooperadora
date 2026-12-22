"""Pruebas de Issue #284: cobro pendiente automático al declarar pago (FAC-02 / F04)."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.urls import reverse

from avisos.models import Aviso, TipoAviso
from comunes.models import TramiteBase
from documentos.models import Documento
from facturacion.cobros import registrar_cobro, resumen_cobros, verificar_cobro
from facturacion.exportacion import generar_pdf
from facturacion.models import (
    CobroExterno,
    SolicitudFacturacion,
    VerificacionCobro,
)
from facturacion.seguimiento import (
    diagnostico,
    documento_retirado_sin_uso,
    respaldos_retirados_sin_uso,
)
from facturacion.workflow import (
    corregir_solicitud_facturacion,
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from identidad.services import actor_para_usuario
from tests.facturacion.test_cierre import aceptar, factura, resolver

pytestmark = pytest.mark.django_db(transaction=True)


def _pdf(nombre: str = "comprobante.pdf", contenido: bytes = b"Pago 284") -> SimpleUploadedFile:
    return SimpleUploadedFile(nombre, b"%PDF-1.7\n" + contenido + b"\n%%EOF", "application/pdf")


def _png(nombre: str = "comprobante.png") -> SimpleUploadedFile:
    return SimpleUploadedFile(nombre, b"\x89PNG\r\n\x1a\nFICTICIO284", "image/png")


def _cliente(user) -> Client:
    c = Client()
    c.force_login(user)
    return c


def _operador_completo(escenario):
    for nombre in (
        "documentos_revision",
        "facturacion_verificacion_cobros",
        "facturacion_resolucion",
    ):
        escenario.usuarios["o"].groups.add(Group.objects.get(name=nombre))
    return actor_para_usuario(escenario.usuarios["o"])


def _datos_con_pago(
    datos,
    *,
    medio: str = "BNA_COMUN",
    operacion: str = "OP-284-1",
    fecha: str = "2026-12-20",
    importe: str = "100.25",
):
    return {
        **datos,
        "presento_comprobante_pago": True,
        "modalidad_cobro": medio,
        "fecha_operacion_declarada": fecha,
        "numero_operacion_declarado": operacion,
        "importe_operacion_declarado": importe,
    }


def test_presentacion_con_si_crea_cobro_pendiente_vincula_revision_y_acepta_parcial(
    escenario, datos
):
    op = _operador_completo(escenario)
    solicitud = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=_datos_con_pago(
            datos,
            medio="MERCADO_PAGO",
            operacion="  MP-284-PARCIAL  ",
            fecha="2026-12-18",
            importe="40,50",
        ),
        archivo_comprobante=_pdf(),
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    cobros = list(CobroExterno.objects.filter(solicitud=solicitud))
    assert len(cobros) == 1
    cobro = cobros[0]
    assert cobro.resultado == "PENDIENTE"
    assert not VerificacionCobro.objects.filter(cobro=cobro).exists()
    assert cobro.medio == "MERCADO_PAGO"
    assert cobro.numero_operacion == "MP-284-PARCIAL"
    assert cobro.fecha_operacion == date(2026, 12, 18)
    assert cobro.importe == Decimal("40.50")
    assert cobro.importe != solicitud.importe_factura
    assert cobro.documento_id == solicitud.documento_comprobante_inicial_id
    assert cobro.actor_id == escenario.actores["a"].subject_id
    assert cobro.procedencia == "SOLICITANTE"

    # Nunca confirma automáticamente ni suma a confirmado.
    diag = diagnostico(solicitud)
    assert diag["confirmado"] == Decimal("0.00")
    assert diag["pendiente"] == Decimal("40.50")

    # No duplica aviso COBRO_INFORMADO en el alta inicial (sale NUEVA_SOLICITUD_FACTURACION).
    assert Aviso.objects.filter(tipo=TipoAviso.NUEVA_SOLICITUD_FACTURACION).exists()
    assert not Aviso.objects.filter(tipo=TipoAviso.COBRO_INFORMADO).exists()

    # En documentos:revision ya figura vinculado al cobro.
    c_op = _cliente(escenario.usuarios["o"])
    resp_rev = c_op.get(
        reverse("documentos:revision", args=[solicitud.documento_comprobante_inicial_id])
    )
    assert resp_rev.status_code == 200
    html_rev = resp_rev.content.decode()
    assert "Este documento todavía no está vinculado a un cobro." not in html_rev
    assert "MP-284-PARCIAL" in html_rev
    assert "$ 40,50" in html_rev

    # Detalle y PDF muestran el importe abonado en formato ARS.
    resp_det = c_op.get(reverse("facturacion:detalle", args=[solicitud.pk]))
    assert resp_det.status_code == 200
    html_det = resp_det.content.decode()
    assert "$ 40,50" in html_det
    assert "MP-284-PARCIAL" in html_det
    pdf_bytes = generar_pdf(solicitud)
    assert pdf_bytes.startswith(b"%PDF-")

    # Alta por operador interno con facturacion.presentar registra INTERNO_COOPERADORA.
    escenario.usuarios["o"].groups.add(Group.objects.get(name="facturacion_solicitante"))
    op = actor_para_usuario(escenario.usuarios["o"])
    s_interno = presentar_solicitud_facturacion(
        actor=op,
        datos=_datos_con_pago(datos, operacion="OP-284-INTERNO", importe="100.25"),
        archivo_comprobante=_pdf(),
        token_presentacion=emitir_token(op),
    )
    c_interno = CobroExterno.objects.get(solicitud=s_interno)
    assert c_interno.procedencia == "INTERNO_COOPERADORA"
    assert c_interno.resultado == "PENDIENTE"


def test_presentacion_con_no_no_crea_cobro_ni_exige_importe_abonado(escenario, datos):
    solicitud = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos={**datos, "presento_comprobante_pago": False},
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    assert solicitud.importe_operacion_declarado is None
    assert CobroExterno.todos.filter(solicitud=solicitud).count() == 0


def test_validaciones_cuenta_corriente_float_bool_y_espacios(escenario, datos):
    c_tit = _cliente(escenario.usuarios["a"])
    url = reverse("facturacion:presentar")
    token = c_tit.get(url).context["token"]

    # HTTP: presento_comprobante_pago=True + CUENTA_CORRIENTE -> 400 con error en modalidad_cobro.
    resp = c_tit.post(
        url,
        {
            **_datos_con_pago(datos, medio="CUENTA_CORRIENTE"),
            "presento_comprobante_pago": "True",
            "token_presentacion": token,
            "archivo_comprobante": _pdf(),
        },
    )
    assert resp.status_code == 400
    assert "modalidad_cobro" in resp.context["form"].errors
    assert not SolicitudFacturacion.objects.exists()
    assert not CobroExterno.todos.exists()

    # Servicio: float o bool en importe_operacion_declarado -> ValidationError.
    for invalido in (10.5, True, False):
        with pytest.raises(ValidationError) as exc_info:
            presentar_solicitud_facturacion(
                actor=escenario.actores["a"],
                datos=_datos_con_pago(datos, importe=invalido),
                archivo_comprobante=_pdf(),
                token_presentacion=emitir_token(escenario.actores["a"]),
            )
        assert "importe_operacion_declarado" in exc_info.value.message_dict

    # Servicio: numero_operacion_declarado con sólo espacios -> ValidationError.
    with pytest.raises(ValidationError) as exc_info:
        presentar_solicitud_facturacion(
            actor=escenario.actores["a"],
            datos=_datos_con_pago(datos, operacion="   \t\u00a0 "),
            archivo_comprobante=_pdf(),
            token_presentacion=emitir_token(escenario.actores["a"]),
        )
    assert "numero_operacion_declarado" in exc_info.value.message_dict


def test_solo_cooperadora_puede_verificar_cobro_automatico_solicitante_403(escenario, datos):
    op = _operador_completo(escenario)
    solicitud = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=_datos_con_pago(datos, operacion="OP-284-PERM"),
        archivo_comprobante=_pdf(),
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    cobro = CobroExterno.objects.get(solicitud=solicitud)
    aceptar(escenario, solicitud.documento_comprobante_inicial)

    # Solicitante recibe 403 en GET/POST HTTP y PermissionDenied en servicio.
    c_tit = _cliente(escenario.usuarios["a"])
    url_verif = reverse("facturacion:verificar_cobro", args=[solicitud.pk, cobro.pk])
    assert c_tit.get(url_verif).status_code == 403
    assert c_tit.post(url_verif, {"resultado": "CONFIRMADO", "motivo": ""}).status_code == 403
    with pytest.raises(PermissionDenied):
        verificar_cobro(
            actor=escenario.actores["a"],
            numero=solicitud.pk,
            cobro_id=cobro.pk,
            datos={"resultado": "CONFIRMADO", "motivo": ""},
        )

    # Cooperadora con permisos puede confirmar.
    c_op = _cliente(escenario.usuarios["o"])
    resp_ok = c_op.post(url_verif, {"resultado": "CONFIRMADO", "motivo": "Cotejado en extracto"})
    assert resp_ok.status_code == 302
    cobro.refresh_from_db()
    assert cobro.resultado == "CONFIRMADO"
    assert diagnostico(solicitud)["confirmado"] == Decimal("100.25")
    assert op.subject_id == cobro.verificacion.actor_id


def test_verificar_cobro_view_usa_documentos_recuperar_contenido(escenario, datos):
    _operador_completo(escenario)
    solicitud = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=_datos_con_pago(datos, operacion="OP-284-DESC"),
        archivo_comprobante=_pdf(),
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    cobro = CobroExterno.objects.get(solicitud=solicitud)
    url_verif = reverse("facturacion:verificar_cobro", args=[solicitud.pk, cobro.pk])

    c_op = _cliente(escenario.usuarios["o"])
    resp_con = c_op.get(url_verif)
    assert resp_con.status_code == 200
    assert resp_con.context["puede_descargar"] is True
    assert reverse("documentos:archivo", args=[cobro.documento_id]) in resp_con.content.decode()

    # Al quitar el grupo documentos_descarga (documentos.recuperar_contenido), oculta descarga.
    escenario.usuarios["o"].groups.remove(Group.objects.get(name="documentos_descarga"))
    resp_sin = c_op.get(url_verif)
    assert resp_sin.status_code == 200
    assert resp_sin.context["puede_descargar"] is False
    assert reverse("documentos:archivo", args=[cobro.documento_id]) not in resp_sin.content.decode()


def test_observacion_y_correccion_sin_cambios_con_cambios_y_desde_no_a_si(escenario, datos):
    op = _operador_completo(escenario)

    # Caso (a): alta con No -> observación -> corrección a Sí crea 1 CobroExterno PENDIENTE.
    s_no = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos={**datos, "presento_comprobante_pago": False},
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    assert CobroExterno.todos.filter(solicitud=s_no).count() == 0
    observar_solicitud_facturacion(
        actor=op, numero_publico=s_no.pk, motivo="Faltaba declarar pago", version_esperada=1
    )
    s_no = corregir_solicitud_facturacion(
        actor=escenario.actores["a"],
        numero_publico=s_no.pk,
        datos=_datos_con_pago(datos, operacion="OP-284-A", importe="55.00"),
        version_esperada=2,
        archivo_comprobante=_pdf("pago_a.pdf"),
    )
    c_a = CobroExterno.objects.get(solicitud=s_no)
    assert c_a.resultado == "PENDIENTE"
    assert c_a.importe == Decimal("55.00")
    assert c_a.documento_id == s_no.documento_comprobante_inicial_id

    # Caso (b1): corrección sin cambios en datos/archivo del pago -> 0 duplicados, 0 sustituciones.
    observar_solicitud_facturacion(
        actor=op, numero_publico=s_no.pk, motivo="Corregir detalle", version_esperada=3
    )
    s_no = corregir_solicitud_facturacion(
        actor=escenario.actores["a"],
        numero_publico=s_no.pk,
        datos=_datos_con_pago(
            {**datos, "detalle_factura": "Detalle ajustado"},
            operacion="OP-284-A",
            importe="55.00",
        ),
        version_esperada=4,
    )
    assert CobroExterno.todos.filter(solicitud=s_no).count() == 1
    c_a.refresh_from_db()
    assert not c_a.sustituido and not c_a.retirado

    # Caso (b2): cambio de monto sin subir archivo -> copia respaldo en la serie y sustituye cobro.
    doc_v1 = s_no.documento_comprobante_inicial
    observar_solicitud_facturacion(
        actor=op, numero_publico=s_no.pk, motivo="Corregir importe abonado", version_esperada=5
    )
    s_no = corregir_solicitud_facturacion(
        actor=escenario.actores["a"],
        numero_publico=s_no.pk,
        datos=_datos_con_pago(datos, operacion="OP-284-A-CORR", importe="75.00"),
        version_esperada=6,
        nota_correccion="Ajuste de monto real transferido",
    )
    c_a.refresh_from_db()
    assert c_a.sustituido is True and c_a.retirado is False
    c_b = CobroExterno.objects.get(solicitud=s_no)
    assert c_b.reemplaza_id == c_a.pk
    assert c_b.importe == Decimal("75.00")
    assert c_b.numero_operacion == "OP-284-A-CORR"
    assert c_b.motivo_correccion == "Ajuste de monto real transferido"
    assert c_b.documento_id == s_no.documento_comprobante_inicial_id
    assert c_b.documento.version == 2
    assert c_b.documento.reemplaza_id == doc_v1.pk

    # Caso (b3): cobro RECHAZADO + corrección con nuevo archivo -> sustituye por nuevo PENDIENTE.
    verificar_cobro(
        actor=op,
        numero=s_no.pk,
        cobro_id=c_b.pk,
        datos={"resultado": "RECHAZADO", "motivo": "Comprobante borroso"},
    )
    observar_solicitud_facturacion(
        actor=op, numero_publico=s_no.pk, motivo="Subir comprobante legible", version_esperada=7
    )
    s_no = corregir_solicitud_facturacion(
        actor=escenario.actores["a"],
        numero_publico=s_no.pk,
        datos=_datos_con_pago(datos, operacion="OP-284-A-CORR", importe="75.00"),
        version_esperada=8,
        archivo_comprobante=_png("legible.png"),
    )
    c_b.refresh_from_db()
    assert c_b.sustituido is True
    c_c = CobroExterno.objects.get(solicitud=s_no)
    assert c_c.reemplaza_id == c_b.pk
    assert c_c.resultado == "PENDIENTE"
    assert c_c.documento.version == 3
    assert c_c.documento_id == s_no.documento_comprobante_inicial_id


def test_correccion_retiro_comprobante_inicial_f01_libera_operacion_y_permite_anular_o_cerrar(
    escenario, datos
):
    op = _operador_completo(escenario)
    solicitud = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=_datos_con_pago(datos, operacion="OP-284-RETIRAR", importe="100.25"),
        archivo_comprobante=_pdf(),
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    doc1 = solicitud.documento_comprobante_inicial
    cobro1 = CobroExterno.objects.get(solicitud=solicitud)
    observar_solicitud_facturacion(
        actor=op, numero_publico=solicitud.pk, motivo="Aclarar pago", version_esperada=1
    )

    # Si cambia a No sin retirar_comprobante -> ValidationError.
    with pytest.raises(ValidationError) as exc_info:
        corregir_solicitud_facturacion(
            actor=escenario.actores["a"],
            numero_publico=solicitud.pk,
            datos={**datos, "presento_comprobante_pago": False, "retirar_comprobante": False},
            version_esperada=2,
        )
    assert "retirar_comprobante" in exc_info.value.message_dict

    # Con retirar_comprobante=True -> limpia campos, retira cobro, F01 intacto y libera operación.
    solicitud = corregir_solicitud_facturacion(
        actor=escenario.actores["a"],
        numero_publico=solicitud.pk,
        datos={**datos, "presento_comprobante_pago": False, "retirar_comprobante": True},
        version_esperada=2,
    )
    assert solicitud.presento_comprobante_pago is False
    assert solicitud.documento_comprobante_inicial_id is None
    assert solicitud.fecha_operacion_declarada is None
    assert solicitud.numero_operacion_declarado == ""
    assert solicitud.importe_operacion_declarado is None

    cobro1.refresh_from_db()
    assert cobro1.sustituido is True
    assert cobro1.retirado is True
    assert cobro1.resultado == "RETIRADO"

    # resumen_cobros no suma el cobro retirado y refleja retiro en historial.
    activos, totales, eventos = resumen_cobros(solicitud)
    assert activos == []
    assert totales == {
        "PENDIENTE": Decimal("0.00"),
        "CONFIRMADO": Decimal("0.00"),
        "RECHAZADO": Decimal("0.00"),
    }
    assert any(
        ev.estado_resultante == "RETIRADO" and "Retirado" in ev.motivo_o_detalle for ev in eventos
    )

    # F01 intacto: doc1 excluido de revisión pendiente.
    assert respaldos_retirados_sin_uso(solicitud, refrescar=True) == {doc1.pk}
    assert documento_retirado_sin_uso(solicitud, doc1, refrescar=True) is True

    # uq_cobro_operacion_global queda liberada para reutilizarse en otra solicitud.
    s_otra = presentar_solicitud_facturacion(
        actor=escenario.actores["b"],
        datos=_datos_con_pago(datos, operacion="OP-284-RETIRAR", importe="100.25"),
        archivo_comprobante=_pdf("otra.pdf"),
        token_presentacion=emitir_token(escenario.actores["b"]),
    )
    assert CobroExterno.objects.filter(
        solicitud=s_otra, numero_operacion="OP-284-RETIRAR"
    ).exists()

    # El cobro retirado no bloquea anulación de la solicitud original.
    resolver(escenario, solicitud, "anular")
    solicitud.refresh_from_db()
    assert solicitud.estado == "ANULADA"


def test_correccion_bloquea_modificar_o_retirar_cobro_ya_verificado(escenario, datos):
    op = _operador_completo(escenario)

    # 1) Cobro CONFIRMADO bloquea cambio de monto/archivo y retiro.
    s_conf = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=_datos_con_pago(datos, operacion="OP-284-CONF", importe="100.25"),
        archivo_comprobante=_pdf(),
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    c_conf = CobroExterno.objects.get(solicitud=s_conf)
    aceptar(escenario, s_conf.documento_comprobante_inicial)
    verificar_cobro(
        actor=op, numero=s_conf.pk, cobro_id=c_conf.pk, datos={"resultado": "CONFIRMADO"}
    )
    observar_solicitud_facturacion(
        actor=op, numero_publico=s_conf.pk, motivo="Revisar razón social", version_esperada=1
    )

    with pytest.raises(ValidationError, match="confirmado"):
        corregir_solicitud_facturacion(
            actor=escenario.actores["a"],
            numero_publico=s_conf.pk,
            datos=_datos_con_pago(datos, operacion="OP-284-CONF", importe="50.00"),
            version_esperada=2,
        )
    with pytest.raises(ValidationError, match="verificado"):
        corregir_solicitud_facturacion(
            actor=escenario.actores["a"],
            numero_publico=s_conf.pk,
            datos={**datos, "presento_comprobante_pago": False, "retirar_comprobante": True},
            version_esperada=2,
        )
    # Pero corregir un campo ajeno al pago sin tocar el cobro confirmado sí se permite.
    s_conf = corregir_solicitud_facturacion(
        actor=escenario.actores["a"],
        numero_publico=s_conf.pk,
        datos=_datos_con_pago(
            {**datos, "nombre_receptor": "Receptor Corregido"},
            operacion="OP-284-CONF",
            importe="100.25",
        ),
        version_esperada=2,
    )
    assert s_conf.nombre_receptor == "Receptor Corregido"
    assert CobroExterno.objects.get(solicitud=s_conf).pk == c_conf.pk

    # 2) Cobro RECHAZADO bloquea retiro (ya fue verificado).
    s_rech = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=_datos_con_pago(datos, operacion="OP-284-RECH", importe="100.25"),
        archivo_comprobante=_pdf(),
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    c_rech = CobroExterno.objects.get(solicitud=s_rech)
    verificar_cobro(
        actor=op,
        numero=s_rech.pk,
        cobro_id=c_rech.pk,
        datos={"resultado": "RECHAZADO", "motivo": "No acredita en extracto"},
    )
    observar_solicitud_facturacion(
        actor=op, numero_publico=s_rech.pk, motivo="Aclarar", version_esperada=1
    )
    with pytest.raises(ValidationError, match="verificado"):
        corregir_solicitud_facturacion(
            actor=escenario.actores["a"],
            numero_publico=s_rech.pk,
            datos={**datos, "presento_comprobante_pago": False, "retirar_comprobante": True},
            version_esperada=2,
        )


def test_colision_operacion_global_en_alta_y_correccion_sin_huerfanos(
    escenario, datos, monkeypatch
):
    op = _operador_completo(escenario)
    s1 = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=_datos_con_pago(datos, operacion="OP-284-DUP", importe="100.25"),
        archivo_comprobante=_pdf("uno.pdf"),
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    tramites_antes = TramiteBase.objects.count()
    docs_antes = Documento.objects.count()
    archivos_antes = list(escenario.raiz.rglob("*"))

    # 1) Colisión en prevalidación al presentar.
    with pytest.raises(ValidationError) as exc_info:
        presentar_solicitud_facturacion(
            actor=escenario.actores["b"],
            datos=_datos_con_pago(datos, operacion="OP-284-DUP", importe="80.00"),
            archivo_comprobante=_pdf("dos.pdf"),
            token_presentacion=emitir_token(escenario.actores["b"]),
        )
    assert "numero_operacion_declarado" in exc_info.value.message_dict
    assert TramiteBase.objects.count() == tramites_antes
    assert Documento.objects.count() == docs_antes
    assert list(escenario.raiz.rglob("*")) == archivos_antes

    # 2) Carrera simulada saltando prevalidación -> IntegrityError 23505 traducido + rollback total.
    monkeypatch.setattr(
        "facturacion.workflow._exigir_operacion_cobro_disponible", lambda *a, **kw: None
    )
    with pytest.raises(ValidationError) as exc_race:
        presentar_solicitud_facturacion(
            actor=escenario.actores["b"],
            datos=_datos_con_pago(datos, operacion="OP-284-DUP", importe="80.00"),
            archivo_comprobante=_pdf("carrera.pdf"),
            token_presentacion=emitir_token(escenario.actores["b"]),
        )
    assert "numero_operacion_declarado" in exc_race.value.message_dict
    assert TramiteBase.objects.count() == tramites_antes
    assert Documento.objects.count() == docs_antes
    assert list(escenario.raiz.rglob("*")) == archivos_antes

    # 3) Colisión en corrección de solicitud -> rollback sin huérfanos.
    s2 = presentar_solicitud_facturacion(
        actor=escenario.actores["b"],
        datos=_datos_con_pago(datos, operacion="OP-284-UNICA", importe="90.00"),
        archivo_comprobante=_pdf("s2.pdf"),
        token_presentacion=emitir_token(escenario.actores["b"]),
    )
    observar_solicitud_facturacion(
        actor=op, numero_publico=s2.pk, motivo="Corregir número", version_esperada=1
    )
    docs_s2_antes = Documento.objects.count()
    with pytest.raises(ValidationError) as exc_corr:
        corregir_solicitud_facturacion(
            actor=escenario.actores["b"],
            numero_publico=s2.pk,
            datos=_datos_con_pago(datos, operacion="OP-284-DUP", importe="90.00"),
            version_esperada=2,
        )
    assert "numero_operacion_declarado" in exc_corr.value.message_dict
    assert Documento.objects.count() == docs_s2_antes
    assert s1.pk != s2.pk


def test_guardas_sql_0032_check_constraints_y_triggers(escenario, datos):
    op = _operador_completo(escenario)
    solicitud = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=_datos_con_pago(datos, operacion="OP-284-SQL", importe="100.25"),
        archivo_comprobante=_pdf(),
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    cobro = CobroExterno.objects.get(solicitud=solicitud)

    # 1) CheckConstraint importe_operacion_declarado >= 0.01 (NULL permitido, 0 rechazado).
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            SolicitudFacturacion.objects.filter(pk=solicitud.pk).update(
                importe_operacion_declarado=Decimal("0.00")
            )

    # 2) CheckConstraint NOT (retirado AND NOT sustituido).
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    "UPDATE facturacion_cobroexterno SET retirado = TRUE WHERE id = %s",
                    [cobro.pk],
                )

    # 3) INSERT con retirado=TRUE o sustituido=TRUE rechazado por trigger.
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO facturacion_cobroexterno (
                        solicitud_id, medio, numero_operacion, fecha_operacion, importe,
                        moneda, procedencia, documento_id, actor_id, fecha_registro,
                        sustituido, retirado, motivo_correccion
                    ) VALUES (
                        %s, 'BNA_COMUN', 'OP-INS-RET', '2026-12-20', 10.00,
                        'ARS', 'SOLICITANTE', %s, %s, NOW(),
                        TRUE, TRUE, ''
                    )
                    """,
                    [solicitud.pk, solicitud.documento_comprobante_inicial_id, cobro.actor_id],
                )

    # 4) UPDATE retirado=TRUE sin evento CORRECCION de retiro -> rechazado al commit por trigger.
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            CobroExterno.objects.filter(pk=cobro.pk).update(sustituido=True, retirado=True)

    # 5) UPDATE retirado=TRUE sobre cobro ya verificado -> rechazado inmediatamente.
    verificar_cobro(
        actor=op,
        numero=solicitud.pk,
        cobro_id=cobro.pk,
        datos={"resultado": "RECHAZADO", "motivo": "Rechazo SQL"},
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            CobroExterno.objects.filter(pk=cobro.pk).update(sustituido=True, retirado=True)


def test_regresion_cobro_manual_adicional_sobre_solicitud_con_pago_parcial(escenario, datos):
    op = _operador_completo(escenario)
    solicitud = presentar_solicitud_facturacion(
        actor=escenario.actores["a"],
        datos=_datos_con_pago(datos, operacion="OP-284-P1", importe="40.00"),
        archivo_comprobante=_pdf("parcial1.pdf"),
        token_presentacion=emitir_token(escenario.actores["a"]),
    )
    c1 = CobroExterno.objects.get(solicitud=solicitud)
    f = factura(escenario, solicitud, numero="9284")
    aceptar(escenario, f.documento)
    aceptar(escenario, c1.documento)
    verificar_cobro(
        actor=op, numero=solicitud.pk, cobro_id=c1.pk, datos={"resultado": "CONFIRMADO"}
    )

    # Segundo pago manual adicional mediante /cobros/nuevo/ cubre el saldo restante.
    c2 = registrar_cobro(
        actor=escenario.actores["a"],
        numero=solicitud.pk,
        datos={
            "medio": "NBCH",
            "numero_operacion": "OP-284-P2",
            "fecha_operacion": "2026-12-21",
            "importe": "60.25",
        },
        archivo=_pdf("parcial2.pdf"),
    )
    aceptar(escenario, c2.documento)
    verificar_cobro(
        actor=op, numero=solicitud.pk, cobro_id=c2.pk, datos={"resultado": "CONFIRMADO"}
    )
    diag = diagnostico(solicitud)
    assert diag["confirmado"] == Decimal("100.25")
    assert diag["restante"] == Decimal("0.00")
    resolver(escenario, solicitud)
    solicitud.refresh_from_db()
    assert solicitud.estado == "CERRADA"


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


def test_browser_284_precarga_importe_es_ar_viewports_teclado_y_sin_js(
    escenario, live_server, tmp_path
):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    usuario = escenario.usuarios["a"]
    client = _cliente(usuario)
    session_cookie = client.cookies["sessionid"].value
    host = live_server.url.split("://")[1].split(":")[0]
    url_nueva = f"{live_server.url}{reverse('facturacion:presentar')}"

    pdf_path = tmp_path / "comprobante_browser_284.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\nPago browser 284\n%%EOF")

    with sync_playwright() as p:
        browser = _lanzar_navegador(p)
        try:
            # 1) Escritorio 1280x800 con JS: overflow 0, alturas 32-36px, precarga y edición es-AR.
            ctx_d = browser.new_context(viewport={"width": 1280, "height": 800})
            ctx_d.add_cookies(
                [{"name": "sessionid", "value": session_cookie, "domain": host, "path": "/"}]
            )
            page = ctx_d.new_page()
            page.goto(url_nueva, wait_until="networkidle")

            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

            campo_fact = page.locator("#id_importe_factura")
            campo_abon = page.locator("#id_importe_operacion_declarado")
            sel_pago = page.locator("#id_presento_comprobante_pago")

            # Altura de control en escritorio 32-36 px (tolerancia 1 px por borde/subpixel).
            altura_d = campo_fact.bounding_box()["height"]
            assert 31 <= altura_d <= 37

            # Oculto/deshabilitado al inicio.
            assert campo_abon.is_disabled()

            # Cargar importe solicitado es-AR y pasar selector a Sí por teclado/select.
            campo_fact.click()
            campo_fact.type("15000,50")
            campo_fact.blur()
            assert campo_fact.input_value() == "15.000,50"

            sel_pago.focus()
            assert page.evaluate("document.activeElement.id") == "id_presento_comprobante_pago"
            sel_pago.select_option("True")
            assert not campo_abon.is_disabled()
            assert campo_abon.input_value() == "15.000,50"
            assert campo_fact.input_value() == "15.000,50"
            altura_abon_d = campo_abon.bounding_box()["height"]
            assert 31 <= altura_abon_d <= 37

            # Editar importe abonado sin tocar importe_factura; alternar No -> Sí no pisa edición.
            campo_abon.click()
            campo_abon.fill("")
            campo_abon.type("5000,25")
            campo_abon.blur()
            assert campo_abon.input_value() == "5.000,25"
            assert campo_fact.input_value() == "15.000,50"

            sel_pago.select_option("False")
            assert campo_abon.is_disabled()
            sel_pago.select_option("True")
            assert campo_abon.input_value() == "5.000,25"
            assert campo_fact.input_value() == "15.000,50"
            ctx_d.close()

            # 2) Móvil 390x844 con JS: overflow 0 y altura táctil >= 44 px.
            ctx_m = browser.new_context(viewport={"width": 390, "height": 844})
            ctx_m.add_cookies(
                [{"name": "sessionid", "value": session_cookie, "domain": host, "path": "/"}]
            )
            page_m = ctx_m.new_page()
            page_m.goto(url_nueva, wait_until="networkidle")
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page_m.locator("#id_importe_factura").type("2500")
            page_m.locator("#id_importe_factura").blur()
            page_m.locator("#id_presento_comprobante_pago").select_option("True")
            campo_abon_m = page_m.locator("#id_importe_operacion_declarado")
            assert campo_abon_m.input_value() == "2.500,00"
            assert campo_abon_m.bounding_box()["height"] >= 44
            assert page_m.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            ctx_m.close()

            # 3) Sin JS: flujo completo con Sí, error por falta de importe / CUENTA_CORRIENTE,
            # alta válida y detalle mostrando el cobro PENDIENTE.
            ctx_nojs = browser.new_context(
                viewport={"width": 1280, "height": 800}, java_script_enabled=False
            )
            ctx_nojs.add_cookies(
                [{"name": "sessionid", "value": session_cookie, "domain": host, "path": "/"}]
            )
            page_n = ctx_nojs.new_page()
            page_n.goto(url_nueva, wait_until="domcontentloaded")
            assert page_n.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert page_n.locator("#id_importe_operacion_declarado").is_visible()

            # Rellenar datos con Sí + CUENTA_CORRIENTE y sin importe abonado -> 400 con errores.
            page_n.fill("#id_nombre_solicitante", "Solicitante Sin JS")
            page_n.fill("#id_cuit_receptor", "30712345671")
            page_n.fill("#id_nombre_receptor", "Receptor Sin JS")
            page_n.select_option("#id_condicion_iva", "IVA_RESPONSABLE_INSCRIPTO")
            page_n.fill("#id_email_envio_factura", "sinjs@example.invalid")
            page_n.fill("#id_detalle_factura", "Servicio sin JS")
            page_n.fill("#id_importe_factura", "12.500,00")
            page_n.select_option("#id_producto_servicio", "ANALISIS")
            page_n.select_option("#id_centro_costo", "GISTAQ")
            page_n.select_option("#id_modalidad_cobro", "CUENTA_CORRIENTE")
            page_n.select_option("#id_presento_comprobante_pago", "True")
            page_n.fill("#id_fecha_operacion_declarada", "2026-12-20")
            page_n.fill("#id_numero_operacion_declarado", "OP-SINJS-284")
            page_n.set_input_files("#id_archivo_comprobante", str(pdf_path))
            page_n.click(".fac-form button[type='submit']")
            page_n.wait_for_load_state("domcontentloaded")

            assert page_n.locator(".fac-field-error#id_modalidad_cobro_error").is_visible()
            assert page_n.locator(
                ".fac-field-error#id_importe_operacion_declarado_error"
            ).is_visible()

            # Corregir a BNA_COMUN + importe abonado es-AR + re-adjuntar PDF -> detalle con cobro.
            page_n.select_option("#id_modalidad_cobro", "BNA_COMUN")
            page_n.fill("#id_importe_operacion_declarado", "8.000,50")
            page_n.set_input_files("#id_archivo_comprobante", str(pdf_path))
            page_n.click(".fac-form button[type='submit']")
            page_n.wait_for_load_state("domcontentloaded")

            assert "/facturacion/" in page_n.url
            contenido_det = page_n.content()
            assert "OP-SINJS-284" in contenido_det
            assert "$ 8.000,50" in contenido_det
            assert "Pendiente" in contenido_det
            assert page_n.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            ctx_nojs.close()
        finally:
            browser.close()
