"""Pruebas focalizadas para Bloque 1D: pulido UX/UI, consolidación Opción A y copy limpio."""

from __future__ import annotations

import re
from collections import Counter
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from documentos.models import Documento
from documentos.services import incorporar
from gastos.contracts import OpcionDocumental
from gastos.datos_transferencia import (
    CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR,
    registrar_revision_datos_transferencia,
)
from gastos.models import (
    CentroCosto,
    EstadoSolicitud,
    PagoExterno,
    ProveedorFrecuente,
    RevisionDatosTransferencia,
)
from identidad.services import Actor
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db

PDF_MINIMO = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<<>>\n%%EOF\n"


class _IdCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for nombre, valor in attrs:
            if nombre == "id" and valor:
                self.ids.append(valor)


def _crear_proveedor(
    nombre: str = "Ferretería Sintética 1D S.R.L.",
    identificacion: str = "30-70965354-3",
    cbu_alias: str = "CBU.RESERVADO.1D.445566",
    correo_comprobante: str = "cobros.1d@proveedor-sintetico.test",
    activo: bool = True,
) -> ProveedorFrecuente:
    return ProveedorFrecuente.objects.create(
        nombre=nombre,
        identificacion=identificacion,
        cbu_alias=cbu_alias,
        correo_comprobante=correo_comprobante,
        activo=activo,
    )


# --------------------------------------------------------------------------- #
# 1. Proveedor frecuente en Datos de transferencia del detalle + SPEC-013
# --------------------------------------------------------------------------- #


def test_detalle_transferencia_permite_proveedor_frecuente_y_protege_spec013(
    create_actor: Any, auth_client: Any
) -> None:
    """Elegir Proveedor frecuente en /gastos/<id>/ guarda origen_proveedor_frecuente=True."""
    sol_user, sol_actor = create_actor(
        "sol_1d_prov", ["gastos.presentar", "gastos.consultar_propias"]
    )
    tes_user, tes_actor = create_actor(
        "tes_1d_prov", ["gastos.consultar_todas", "gastos.registrar_pago"]
    )
    tes_user.groups.add(Group.objects.get_or_create(name="gastos_pago")[0])

    cc = CentroCosto.objects.create(codigo="lab-1d", nombre="Lab 1D", activo=True)
    prov = _crear_proveedor()
    gasto = crear_gasto_sintetico(
        concepto="Compra para probar proveedor frecuente en detalle",
        monto_estimado=Decimal("28500.00"),
        centro_costo=cc,
        solicitante=sol_user,
        estado=EstadoSolicitud.PRESENTADA,
    )

    sol_client = auth_client(sol_user, sol_actor)
    tes_client = auth_client(tes_user, tes_actor)

    # GET detalle expone combobox de proveedor, copy limpio y cero secretos ni IDs duplicados
    resp_det = sol_client.get(reverse("gastos:detalle", kwargs={"pk": gasto.pk}))
    assert resp_det.status_code == 200
    html_det = resp_det.content.decode("utf-8")
    assert 'name="proveedor_frecuente"' in html_det
    assert 'data-combobox="true"' in html_det
    assert "combobox_buscable.css" in html_det
    assert "combobox_buscable.js" in html_det
    assert "solicitud_proveedor.js" in html_det
    assert "Se usarán los datos bancarios registrados para este proveedor." in html_det
    assert "no se expone en el selector" not in html_det
    # Decisión G04 (#296): en compra directa editable el titular recibe datos de verificación
    assert prov.cbu_alias in html_det
    assert prov.correo_comprobante in html_det

    collector = _IdCollector()
    collector.feed(html_det)
    duplicados = {id_val: cnt for id_val, cnt in Counter(collector.ids).items() if cnt > 1}
    assert duplicados == {}, f"IDs duplicados en detalle: {duplicados}"

    # POST eligiendo proveedor frecuente desde el detalle
    resp_post = sol_client.post(
        reverse("gastos:datos-transferencia", kwargs={"pk": gasto.pk}),
        {
            "origen_transferencia": "detalle",
            "proveedor_frecuente": str(prov.pk),
            "titular_nombre": "",
            "identificacion": "",
            "cbu_alias": "",
            "correo_comprobante": "",
            "centro_costo": "",
        },
    )
    assert resp_post.status_code == 302
    assert resp_post.url == reverse("gastos:detalle", kwargs={"pk": gasto.pk})

    rev = RevisionDatosTransferencia.objects.get(solicitud=gasto, numero_revision=1)
    assert rev.origen_proveedor_frecuente is True
    assert rev.titular_nombre == prov.nombre
    assert rev.identificacion == prov.identificacion
    assert rev.cbu_alias == prov.cbu_alias
    assert rev.correo_comprobante == prov.correo_comprobante
    assert rev.centro_costo == cc.nombre

    # Solicitante verifica nombre, CUIT, CBU/alias y correo de su propia solicitud (G04 / #296)
    html_sol_tras_guardar = sol_client.get(
        reverse("gastos:detalle", kwargs={"pk": gasto.pk})
    ).content.decode("utf-8")
    assert prov.nombre in html_sol_tras_guardar
    assert prov.identificacion in html_sol_tras_guardar
    assert prov.cbu_alias in html_sol_tras_guardar
    assert prov.correo_comprobante in html_sol_tras_guardar
    assert "Resguardado en el catálogo de Cooperadora" not in html_sol_tras_guardar

    # Tesorería con gastos.registrar_pago sí ve CBU y correo
    html_tes = tes_client.get(
        reverse("gastos:detalle", kwargs={"pk": gasto.pk})
    ).content.decode("utf-8")
    assert prov.cbu_alias in html_tes
    assert prov.correo_comprobante in html_tes


def test_detalle_transferencia_rechaza_conflicto_manual_y_proveedores_invalidos(
    create_actor: Any, auth_client: Any
) -> None:
    """Rechaza proveedor + manual simultáneos, proveedor inactivo, inexistente o malformado."""
    sol_user, sol_actor = create_actor(
        "sol_1d_conflict", ["gastos.presentar", "gastos.consultar_propias"]
    )
    prov_activo = _crear_proveedor(nombre="Proveedor Activo 1D")
    prov_inactivo = _crear_proveedor(
        nombre="Proveedor Inactivo 1D",
        identificacion="30-70999888-1",
        cbu_alias="alias.inactivo.1d",
        correo_comprobante="inactivo@proveedor.test",
        activo=False,
    )
    gasto = crear_gasto_sintetico(
        concepto="Validaciones de proveedor en detalle",
        solicitante=sol_user,
        estado=EstadoSolicitud.PRESENTADA,
    )
    client = auth_client(sol_user, sol_actor)
    url = reverse("gastos:datos-transferencia", kwargs={"pk": gasto.pk})

    # 1. Conflicto exclusivo: proveedor frecuente + datos manuales a la vez
    resp_conflicto = client.post(
        url,
        {
            "origen_transferencia": "detalle",
            "proveedor_frecuente": str(prov_activo.pk),
            "titular_nombre": "Otro Titular Manual",
            "identificacion": "",
            "cbu_alias": "",
            "correo_comprobante": "",
            "centro_costo": CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR,
        },
    )
    assert resp_conflicto.status_code == 400
    assert resp_conflicto.context["detalle_datos_transferencia_con_error"] is True
    err_form = resp_conflicto.context["detalle_datos_transferencia_form"]
    assert "proveedor_frecuente" in err_form.errors
    html_conflicto = resp_conflicto.content.decode("utf-8")
    assert "no ambas opciones a la vez" in html_conflicto
    assert (
        'id="editar-datos-transferencia" '
        'class="ui-details sd-details sd-details-transferencia" open'
    ) in html_conflicto
    assert RevisionDatosTransferencia.objects.filter(solicitud=gasto).count() == 0

    # 2. Proveedor inactivo, inexistente o malformado
    valores_invalidos = (
        str(prov_inactivo.pk),
        "999999",
        f"+{prov_activo.pk}",
        "abc",
        "9" * 5000,
    )
    for valor_invalido in valores_invalidos:
        resp_inv = client.post(
            url,
            {
                "origen_transferencia": "detalle",
                "proveedor_frecuente": valor_invalido,
                "titular_nombre": "",
                "identificacion": "",
                "cbu_alias": "",
                "correo_comprobante": "",
                "centro_costo": "",
            },
        )
        assert resp_inv.status_code == 400, valor_invalido
        assert "proveedor_frecuente" in resp_inv.context["detalle_datos_transferencia_form"].errors
        assert RevisionDatosTransferencia.objects.filter(solicitud=gasto).count() == 0


def test_detalle_transferencia_proveedor_bloqueado_en_rechazada_o_pagada_retorna_409(
    create_actor: Any, auth_client: Any
) -> None:
    """Elegir proveedor frecuente sobre trámite rechazado o pagado devuelve 409 sin escribir."""
    sol_user, sol_actor = create_actor(
        "sol_1d_409", ["gastos.presentar", "gastos.consultar_propias"]
    )
    prov = _crear_proveedor(nombre="Proveedor 409 1D")
    gasto_rech = crear_gasto_sintetico(
        concepto="Rechazada 1D",
        solicitante=sol_user,
        estado=EstadoSolicitud.RECHAZADA,
    )
    gasto_pagado = crear_gasto_sintetico(
        concepto="Pagada 1D",
        solicitante=sol_user,
        estado=EstadoSolicitud.ACEPTADA,
    )
    PagoExterno.objects.create(
        solicitud=gasto_pagado,
        monto_bruto=Decimal("5000.00"),
        monto_retencion_atp=Decimal("0.00"),
        importe=Decimal("5000.00"),
        referencia_documental="FAC-1D-PAGADA",
        fecha_pago=date(2026, 11, 20),
        huella_idempotencia="huella-1d-pagada",
    )

    client = auth_client(sol_user, sol_actor)
    for gasto in (gasto_rech, gasto_pagado):
        resp = client.post(
            reverse("gastos:datos-transferencia", kwargs={"pk": gasto.pk}),
            {"proveedor_frecuente": str(prov.pk)},
        )
        assert resp.status_code == 409
        assert RevisionDatosTransferencia.objects.filter(solicitud=gasto).count() == 0


def test_servicio_registrar_revision_acepta_origen_proveedor_frecuente(
    create_actor: Any,
) -> None:
    """registrar_revision_datos_transferencia persiste origen_proveedor_frecuente=True y False."""
    sol_user, sol_actor = create_actor(
        "sol_1d_svc", ["gastos.presentar", "gastos.consultar_propias"]
    )
    gasto = crear_gasto_sintetico(solicitante=sol_user, estado=EstadoSolicitud.PRESENTADA)
    datos = {
        "titular_nombre": "Proveedor Servicio 1D",
        "identificacion": "30-70123456-7",
        "cbu_alias": "alias.servicio.1d",
        "correo_comprobante": "svc@proveedor.test",
        "centro_costo": "Decanato",
    }
    rev1 = registrar_revision_datos_transferencia(
        actor=sol_actor,
        solicitud_id=gasto.pk,
        datos=datos,
        origen_proveedor_frecuente=True,
    )
    rev2 = registrar_revision_datos_transferencia(
        actor=sol_actor,
        solicitud_id=gasto.pk,
        datos=datos,
    )
    assert rev1.origen_proveedor_frecuente is True
    assert rev2.origen_proveedor_frecuente is False


# --------------------------------------------------------------------------- #
# 2. Consolidación de vistas duplicadas (Opción A) y ?abrir=... SSR
# --------------------------------------------------------------------------- #


def test_consolidacion_opcion_a_redirects_permisos_y_apertura_ssr(
    create_actor: Any, auth_client: Any, tmp_path: Path, settings: Any
) -> None:
    """GET /datos-transferencia/ y /documentos/ consolidan en detalle manteniendo 403/404 y SSR."""
    settings.DOCUMENTOS_STORAGE_ROOT = str(tmp_path / "docs_1d")
    sol_user, sol_actor = create_actor(
        "sol_1d_opt_a",
        ["gastos.presentar", "gastos.consultar_propias"],
    )
    sol_user.groups.add(Group.objects.get_or_create(name="documentos_aporte")[0])
    otro_user, otro_actor = create_actor(
        "otro_1d_opt_a",
        ["gastos.presentar", "gastos.consultar_propias"],
    )
    lector_user, lector_actor = create_actor(
        "lector_1d_opt_a",
        ["gastos.consultar_todas"],
    )

    gasto = crear_gasto_sintetico(
        concepto="Consolidación Opción A",
        solicitante=sol_user,
        estado=EstadoSolicitud.PRESENTADA,
    )
    actor_sol_doc = Actor(
        subject_id=sol_user.pk,
        capabilities=sol_actor.capabilities | {"documentos.incorporar"},
    )
    doc = incorporar(
        actor=actor_sol_doc,
        referencia=f"gastos:{gasto.pk}",
        archivo=SimpleUploadedFile("fact-1d.pdf", PDF_MINIMO, "application/pdf"),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )

    bandeja = "atencion=1&estado=presentada"
    bandeja_qs = urlencode({"bandeja": bandeja})

    sol_client = auth_client(sol_user, sol_actor)
    otro_client = auth_client(otro_user, otro_actor)
    lector_client = auth_client(lector_user, lector_actor)

    url_tr = reverse("gastos:datos-transferencia", kwargs={"pk": gasto.pk})
    url_doc = reverse("gastos:documentos", kwargs={"pk": gasto.pk})
    url_det = reverse("gastos:detalle", kwargs={"pk": gasto.pk})

    # Permisos 404 (ajeno) y 403 (sin permiso / no titular) intactos
    assert otro_client.get(url_tr).status_code == 404
    assert otro_client.get(url_doc).status_code == 404
    assert lector_client.get(url_tr).status_code == 403
    assert lector_client.get(url_doc).status_code == 403

    # Redirect 302 en /datos-transferencia/ preservando ?bandeja=
    r_tr = sol_client.get(f"{url_tr}?{bandeja_qs}")
    assert r_tr.status_code == 302
    assert r_tr.url == f"{url_det}?abrir=transferencia&{bandeja_qs}#datos-transferencia"
    r_tr_det = sol_client.get(r_tr.url)
    assert r_tr_det.status_code == 200
    assert r_tr_det.context["abrir_transferencia"] is True
    assert (
        'id="editar-datos-transferencia" '
        'class="ui-details sd-details sd-details-transferencia" open'
        in r_tr_det.content.decode("utf-8")
    )

    # Redirect 302 en /documentos/ preservando ?reemplaza= y ?bandeja=
    r_doc = sol_client.get(f"{url_doc}?reemplaza={doc.pk}&{bandeja_qs}")
    assert r_doc.status_code == 302
    assert r_doc.url == (
        f"{url_det}?abrir=respaldo&reemplaza={doc.pk}&{bandeja_qs}#cargar-respaldo"
    )
    r_doc_det = sol_client.get(r_doc.url)
    assert r_doc_det.status_code == 200
    assert r_doc_det.context["abrir_respaldo"] is True
    assert (
        'id="cargar-respaldo" class="sd-details sd-details-aporte" open'
        in r_doc_det.content.decode("utf-8")
    )

    # Lector sin permiso no abre paneles inexistentes aun pasando ?abrir=
    r_lec_det = lector_client.get(f"{url_det}?abrir=transferencia")
    assert r_lec_det.status_code == 200
    assert r_lec_det.context["abrir_transferencia"] is False
    assert 'id="editar-datos-transferencia"' not in r_lec_det.content.decode("utf-8")

    # Templates redundantes eliminados del disco
    base = Path(settings.BASE_DIR)
    assert not (base / "templates" / "gastos" / "datos_transferencia_form.html").exists()
    assert not (base / "templates" / "gastos" / "documento_form.html").exists()


def test_enlaces_internos_reapuntados_y_copy_limpio(
    create_actor: Any, auth_client: Any, settings: Any, fake_document_provider: Any
) -> None:
    """Comprueba copy limpio en presentar/pagar/corregir y enlaces reapuntados al detalle."""
    sol_user, sol_actor = create_actor(
        "sol_1d_copy",
        ["gastos.presentar", "gastos.consultar_propias"],
    )
    sol_user.groups.add(Group.objects.get_or_create(name="documentos_aporte")[0])
    tes_user, tes_actor = create_actor(
        "tes_1d_copy",
        ["gastos.consultar_todas"],
    )
    for grupo in ("gastos_pago", "documentos_metadatos", "documentos_aporte"):
        tes_user.groups.add(Group.objects.get_or_create(name=grupo)[0])
    _crear_proveedor(nombre="Proveedor Copy 1D")

    # 1. /gastos/presentar/
    html_presentar = auth_client(sol_user, sol_actor).get(
        reverse("gastos:presentar")
    ).content.decode("utf-8")
    assert "Se usarán los datos bancarios registrados para este proveedor." in html_presentar
    assert "no se expone en el selector" not in html_presentar
    assert "Cada guardado fija el actor" not in html_presentar

    # 2. /gastos/<id>/corregir/
    gasto_obs = crear_gasto_sintetico(
        concepto="Observada 1D",
        solicitante=sol_user,
        estado=EstadoSolicitud.OBSERVADA,
    )
    html_corregir = auth_client(sol_user, sol_actor).get(
        reverse("gastos:corregir", kwargs={"pk": gasto_obs.pk})
    ).content.decode("utf-8")
    url_det_obs = reverse("gastos:detalle", kwargs={"pk": gasto_obs.pk})
    url_tr_obs = reverse("gastos:datos-transferencia", kwargs={"pk": gasto_obs.pk})
    url_doc_obs = reverse("gastos:documentos", kwargs={"pk": gasto_obs.pk})
    assert f'href="{url_det_obs}?abrir=transferencia#datos-transferencia"' in html_corregir
    assert f'href="{url_det_obs}?abrir=respaldo#cargar-respaldo"' in html_corregir
    assert f'href="{url_tr_obs}"' not in html_corregir
    assert f'href="{url_doc_obs}"' not in html_corregir

    # 3. /gastos/<id>/pagar/ (con opciones y sin opciones)
    gasto_ac = crear_gasto_sintetico(
        concepto="Aceptada pago 1D",
        solicitante=sol_user,
        estado=EstadoSolicitud.ACEPTADA,
    )
    opcion = OpcionDocumental(
        referencia_documental="doc-1d-op",
        tipo_documento="factura",
        etiqueta="Factura 1D",
    )
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[opcion])
    html_pagar_ok = auth_client(tes_user, tes_actor).get(
        reverse("gastos:pagar", kwargs={"pk": gasto_ac.pk})
    ).content.decode("utf-8")
    assert 'popovertarget="id_monto_bruto_helptext"' not in html_pagar_ok
    assert "Se precarga desde el importe estimado" not in html_pagar_ok
    assert 'popovertarget="id_monto_retencion_atp_helptext"' in html_pagar_ok
    assert 'popovertarget="id_referencia_documental_helptext"' in html_pagar_ok
    assert "No ejecuta transferencias" not in html_pagar_ok
    assert "Pago externo documentado" not in html_pagar_ok

    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = fake_document_provider(opciones=[])
    html_pagar_sin = auth_client(tes_user, tes_actor).get(
        reverse("gastos:pagar", kwargs={"pk": gasto_ac.pk})
    ).content.decode("utf-8")
    url_det_ac = reverse("gastos:detalle", kwargs={"pk": gasto_ac.pk})
    url_doc_ac = reverse("gastos:documentos", kwargs={"pk": gasto_ac.pk})
    assert f'href="{url_det_ac}?abrir=respaldo#cargar-respaldo"' in html_pagar_sin
    assert f'href="{url_doc_ac}"' not in html_pagar_sin


# --------------------------------------------------------------------------- #
# 3. Pulido de Catálogos (1B) y contrato de higiene CSS sin :root / !important
# --------------------------------------------------------------------------- #


def test_catalogos_boton_nuevo_proveedor_icono_square_pen_y_css_higienico(
    create_actor: Any, auth_client: Any
) -> None:
    """Verifica botón 'Nuevo proveedor', ícono square-pen y CSS limpio sin :root ni !important."""
    user, actor = create_actor("tes_1d_cat", ["gastos.decidir"])
    user.groups.add(Group.objects.get_or_create(name="gastos_pago")[0])
    CentroCosto.objects.create(codigo="lab-cat-1d", nombre="Lab Cat 1D", activo=True)
    _crear_proveedor(nombre="Proveedor Cat 1D")

    client = auth_client(user, actor)
    url_catalogos = reverse("gastos:gestion_catalogos")
    html_centros = client.get(url_catalogos).content.decode("utf-8")
    html = client.get(url_catalogos, {"seccion": "proveedores"}).content.decode("utf-8")

    # Botón acortado 'Nuevo proveedor' (simétrico con 'Nuevo centro') y modal conserva título
    assert re.search(r"<summary[^>]*>.*?Nuevo proveedor\s*</summary>", html, re.S)
    assert not re.search(r"<summary[^>]*>.*?Nuevo proveedor frecuente\s*</summary>", html, re.S)
    assert 'data-modal-title="Nuevo proveedor frecuente"' in html

    # Ícono Lucide square-pen en ambos botones Editar; antiguo pencil ausente
    square_pen_path = "M12 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"
    assert html_centros.count(square_pen_path) == html.count(square_pen_path) == 1
    assert "M21.174 6.812a1 1 0 0 0-3.986-3.987" not in html

    # Higiene CSS: cero :root y cero !important en hojas locales tocadas
    base = Path(settings.BASE_DIR) / "static" / "gastos" / "css"
    for nombre in (
        "solicitud_form.css",
        "solicitud_detail.css",
        "pago_externo.css",
        "gestion_catalogos.css",
    ):
        css = (base / nombre).read_text(encoding="utf-8")
        sin_comentarios = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        assert ":root" not in sin_comentarios, nombre
        assert "!important" not in sin_comentarios, nombre

    css_cat = (base / "gestion_catalogos.css").read_text(encoding="utf-8")
    assert ".catalog-tools select option" in css_cat
    assert "font-family: var(--font-sans);" in css_cat
