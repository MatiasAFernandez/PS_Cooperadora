"""Pruebas de alineación del alta de Gastos, centros de costo oficiales y proveedores frecuentes."""

from io import StringIO
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.urls import reverse

from gastos.catalogos_oficiales import CENTROS_COSTO_OFICIALES
from gastos.datos_transferencia import MENSAJE_CBU_ALIAS_FRECUENTE
from gastos.models import (
    CentroCosto,
    ProveedorFrecuente,
    RevisionDatosTransferencia,
    SolicitudGasto,
)
from gastos.proveedores_frecuentes import ProveedorFrecuenteEdicionForm, ProveedorFrecuenteForm
from gestion.formularios import esquema_editor
from gestion.models import ConfiguracionFormulario, RespuestaFormulario
from tests.soporte_gastos import asegurar_centro_costo_activo, crear_gasto_sintetico


@pytest.mark.django_db
def test_comando_precargar_centros_costo_es_idempotente_y_excluye_opcion_35() -> None:
    out1 = StringIO()
    call_command("precargar_centros_costo", stdout=out1)
    assert CentroCosto.objects.count() == len(CENTROS_COSTO_OFICIALES) == 34
    assert not CentroCosto.objects.filter(nombre__icontains="Opción 35").exists()
    assert not CentroCosto.objects.filter(nombre__icontains="Opcion 35").exists()
    assert CentroCosto.objects.filter(codigo="cooperadora", activo=True).exists()
    assert CentroCosto.objects.filter(codigo="sau-deportes", activo=True).exists()

    out2 = StringIO()
    call_command("precargar_centros_costo", stdout=out2)
    assert CentroCosto.objects.count() == 34
    assert "0 creados" in out2.getvalue()


@pytest.mark.django_db
def test_alta_sin_unidad_requirente_y_sin_campo_visible_en_html(
    create_actor: Any, auth_client: Any
) -> None:
    user, actor = create_actor(
        "solicitante_tramo5", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    centro = CentroCosto.objects.create(codigo="LAB_QUIMICA", nombre="LAB QUIMICA", activo=True)

    get_resp = client.get(reverse("gastos:presentar"))
    assert get_resp.status_code == 200
    html = get_resp.content.decode("utf-8")
    assert "Concepto / observaciones" in html
    assert '<label for="id_unidad_requirente">' not in html

    post_resp = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Reactivos para práctica de química orgánica",
            "monto_estimado": "18500,50",
            "tipo_flujo": "COMPRA_DIRECTA",
            "centro_costo": str(centro.pk),
        },
    )
    assert post_resp.status_code == 302
    solicitud = SolicitudGasto.objects.get(concepto="Reactivos para práctica de química orgánica")
    assert solicitud.unidad_requirente == ""
    assert solicitud.centro_costo_id == centro.pk


@pytest.mark.django_db
def test_selector_proveedor_frecuente_no_expone_cbu_ni_correo_en_html_spec_013(
    create_actor: Any, auth_client: Any
) -> None:
    user, actor = create_actor(
        "solicitante_prov_priv", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    prov_activo = ProveedorFrecuente.objects.create(
        nombre="Librería Técnica Sintética S.R.L.",
        identificacion="30-70999888-1",
        cbu_alias="CBU.SECRETO.NO.EXPONER.9999",
        correo_comprobante="tesoreria.secreta@proveedor.test",
        activo=True,
    )
    ProveedorFrecuente.objects.create(
        nombre="Proveedor Inactivo Sintético",
        identificacion="30-70111222-3",
        cbu_alias="CBU.INACTIVO.0000",
        correo_comprobante="inactivo@proveedor.test",
        activo=False,
    )

    resp = client.get(reverse("gastos:presentar"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert prov_activo.nombre in html
    assert prov_activo.identificacion in html
    assert "Proveedor Inactivo Sintético" not in html
    assert "CBU.INACTIVO.0000" not in html
    assert "inactivo@proveedor.test" not in html
    # Decisión G04 (#296): en compra directa el solicitante verifica CBU/alias y correo del activo
    assert "CBU.SECRETO.NO.EXPONER.9999" in html
    assert "tesoreria.secreta@proveedor.test" in html


@pytest.mark.django_db
def test_alta_con_proveedor_frecuente_crea_instantanea_inmutable_en_servidor(
    create_actor: Any, auth_client: Any
) -> None:
    user, actor = create_actor(
        "solicitante_prov_ok", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    centro = CentroCosto.objects.create(codigo="MANTENIMIENTO", nombre="MANTENIMIENTO", activo=True)
    prov = ProveedorFrecuente.objects.create(
        nombre="Ferretería Industrial Sintética",
        identificacion="30-71234567-8",
        cbu_alias="ferreteria.sintetica.cbu",
        correo_comprobante="cobros@ferreteria.test",
        activo=True,
    )

    resp = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Insumos eléctricos para aula 12",
            "monto_estimado": "42000.00",
            "tipo_flujo": "COMPRA_DIRECTA",
            "centro_costo": str(centro.pk),
            "proveedor_frecuente": str(prov.pk),
        },
    )
    assert resp.status_code == 302
    solicitud = SolicitudGasto.objects.get(concepto="Insumos eléctricos para aula 12")
    rev = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=1)
    assert rev.titular_nombre == "Ferretería Industrial Sintética"
    assert rev.identificacion == "30-71234567-8"
    assert rev.cbu_alias == "ferreteria.sintetica.cbu"
    assert rev.correo_comprobante == "cobros@ferreteria.test"
    assert rev.centro_costo == "MANTENIMIENTO"

    # Si luego se edita o desactiva el proveedor, la instantánea del trámite no cambia
    prov.cbu_alias = "nuevo.alias.despues"
    prov.activo = False
    prov.save()
    rev.refresh_from_db()
    assert rev.cbu_alias == "ferreteria.sintetica.cbu"


@pytest.mark.django_db
def test_alta_rechaza_proveedor_frecuente_simultaneo_con_datos_manuales_o_inactivo(
    create_actor: Any, auth_client: Any
) -> None:
    user, actor = create_actor(
        "solicitante_prov_err", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    prov_activo = ProveedorFrecuente.objects.create(
        nombre="Proveedor Activo Conflicto",
        identificacion="30-70000111-2",
        cbu_alias="alias.activo.111",
        correo_comprobante="activo@proveedor.test",
        activo=True,
    )
    prov_inactivo = ProveedorFrecuente.objects.create(
        nombre="Proveedor Dado De Baja",
        identificacion="30-70000222-3",
        cbu_alias="alias.baja.222",
        correo_comprobante="baja@proveedor.test",
        activo=False,
    )

    centro = asegurar_centro_costo_activo()
    resp_conflicto = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Compra ambigua",
            "monto_estimado": "1000.00",
            "centro_costo": str(centro.pk),
            "proveedor_frecuente": str(prov_activo.pk),
            "titular_nombre": "Otro Titular Manual",
            "identificacion": "20-12345678-9",
            "cbu_alias": "alias.manual.otro",
            "correo_comprobante": "manual@ejemplo.test",
        },
    )
    assert resp_conflicto.status_code == 400
    assert "proveedor_frecuente" in resp_conflicto.context["form"].errors
    assert SolicitudGasto.objects.count() == 0

    resp_inactivo = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Compra con proveedor inactivo",
            "monto_estimado": "1000.00",
            "centro_costo": str(centro.pk),
            "proveedor_frecuente": str(prov_inactivo.pk),
        },
    )
    assert resp_inactivo.status_code == 400
    assert "proveedor_frecuente" in resp_inactivo.context["form"].errors
    assert SolicitudGasto.objects.count() == 0


@pytest.mark.django_db
def test_crud_proveedores_frecuentes_autorizacion_validacion_y_toggle(
    create_actor: Any, auth_client: Any
) -> None:
    sol_user, sol_actor = create_actor("sol_sin_perm", ["gastos.presentar"])
    sol_client = auth_client(sol_user, sol_actor)
    url_gestion = reverse("gastos:proveedores_frecuentes_gestion")

    resp_denied = sol_client.post(
        url_gestion,
        {
            "action": "crear_proveedor",
            "nombre": "No Permitido",
            "identificacion": "30-70000001-1",
            "cbu_alias": "alias.no.permitido",
            "correo_comprobante": "no@ejemplo.test",
        },
    )
    assert resp_denied.status_code == 403

    adm_user, adm_actor = create_actor(
        "tesorero_prov", ["gastos.decidir", "gastos.registrar_pago"]
    )
    grupo_pago, _ = Group.objects.get_or_create(name="gastos_pago")
    adm_user.groups.add(grupo_pago)
    adm_client = auth_client(adm_user, adm_actor)

    # Rechaza el literal "frecuente" como CBU/alias
    resp_frecuente = adm_client.post(
        url_gestion,
        {
            "action": "crear_proveedor",
            "nombre": "Proveedor Sin CBU Real",
            "identificacion": "30-70000002-2",
            "cbu_alias": "frecuente",
            "correo_comprobante": "sin-cbu@ejemplo.test",
            "activo": "on",
        },
    )
    assert resp_frecuente.status_code == 400
    assert MENSAJE_CBU_ALIAS_FRECUENTE in resp_frecuente.content.decode("utf-8")

    # Alta válida
    resp_ok = adm_client.post(
        url_gestion,
        {
            "action": "crear_proveedor",
            "nombre": "Insumos Químicos del Litoral",
            "identificacion": "30-70555444-9",
            "cbu_alias": "insumos.litoral.banco",
            "correo_comprobante": "pagos@litoral.test",
            "activo": "on",
        },
    )
    assert resp_ok.status_code == 302
    prov = ProveedorFrecuente.objects.get(nombre="Insumos Químicos del Litoral")
    assert prov.activo is True

    # Edición válida
    resp_edit = adm_client.post(
        url_gestion,
        {
            "action": "editar_proveedor",
            "proveedor_id": str(prov.pk),
            "nombre": "Insumos Químicos del Litoral S.A.",
            "identificacion": "30-70555444-9",
            "cbu_alias": "insumos.litoral.nuevo",
            "correo_comprobante": "cobros@litoral.test",
        },
    )
    assert resp_edit.status_code == 302
    prov.refresh_from_db()
    assert prov.nombre == "Insumos Químicos del Litoral S.A."
    assert prov.cbu_alias == "insumos.litoral.nuevo"

    # Toggle idempotente: rechaza payload ausente/inválido y no invierte ante POST repetido
    url_toggle = reverse("gastos:proveedor_frecuente_toggle", kwargs={"pk": prov.pk})
    assert adm_client.post(url_toggle).status_code == 400
    assert adm_client.post(url_toggle, {"activo": "otro"}).status_code == 400
    prov.refresh_from_db()
    assert prov.activo is True

    assert adm_client.post(url_toggle, {"activo": "0"}).status_code == 302
    prov.refresh_from_db()
    assert prov.activo is False
    assert adm_client.post(url_toggle, {"activo": "0"}).status_code == 302
    prov.refresh_from_db()
    assert prov.activo is False

    assert adm_client.post(url_toggle, {"activo": "1"}).status_code == 302
    prov.refresh_from_db()
    assert prov.activo is True
    assert adm_client.post(url_toggle, {"activo": "1"}).status_code == 302
    prov.refresh_from_db()
    assert prov.activo is True


@pytest.mark.django_db
def test_alta_gasto_ignora_configuracion_previa_obligatoria_de_unidad_requirente(
    create_actor: Any, auth_client: Any
) -> None:
    """Una config publicada con unidad_requirente obligatorio no rompe nuevas altas."""
    user, actor = create_actor(
        "solicitante_config_vieja", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    centro = CentroCosto.objects.create(codigo="LAB_INFO", nombre="LAB INFO", activo=True)

    campos_viejos = [
        {
            "clave": "unidad_requirente",
            "etiqueta": "Unidad requirente",
            "ayuda": "Campo histórico obligatorio",
            "requerido": True,
            "activo": True,
            "tipo": "base",
            "opciones": [],
            "orden": 2,
        }
    ]
    ConfiguracionFormulario.objects.update_or_create(
        circuito="GASTO",
        defaults={"revision": 1, "campos": campos_viejos},
    )
    gasto_historico = crear_gasto_sintetico(
        concepto="Gasto histórico con unidad",
        unidad_requirente="Departamento Sistemas",
        solicitante=user,
    )
    respuesta_hist = RespuestaFormulario.objects.create(
        tramite=gasto_historico.tramite_base,
        actor_id=user.pk,
        revision=1,
        campos=campos_viejos,
        datos={
            "unidad_requirente": {
                "etiqueta": "Unidad requirente",
                "valor": "Departamento Sistemas",
                "entrada": "Departamento Sistemas",
                "tipo": "texto",
            }
        },
    )

    _, esquema = esquema_editor("GASTO")
    assert all(item["clave"] != "unidad_requirente" for item in esquema)

    post_resp = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Insumos con configuración anterior vigente",
            "monto_estimado": "12500.00",
            "tipo_flujo": "COMPRA_DIRECTA",
            "centro_costo": str(centro.pk),
            "configuracion_revision": "1",
        },
    )
    assert post_resp.status_code == 302
    nueva = SolicitudGasto.objects.get(concepto="Insumos con configuración anterior vigente")
    assert nueva.unidad_requirente == ""
    respuesta_hist.refresh_from_db()
    assert respuesta_hist.datos["unidad_requirente"]["valor"] == "Departamento Sistemas"


@pytest.mark.django_db
def test_proveedor_frecuente_oculta_cbu_y_correo_tras_guardar_en_detalle_y_edicion(
    create_actor: Any, auth_client: Any
) -> None:
    """Tras guardar con ProveedorFrecuente, CBU/alias y correo siguen reservados a Tesorería."""
    sol_user, sol_actor = create_actor(
        "sol_prov_post", ["gastos.presentar", "gastos.consultar_propias"]
    )
    tes_user, tes_actor = create_actor(
        "tes_prov_post", ["gastos.consultar_todas", "gastos.registrar_pago"]
    )
    grupo_pago, _ = Group.objects.get_or_create(name="gastos_pago")
    tes_user.groups.add(grupo_pago)
    sol_client = auth_client(sol_user, sol_actor)
    tes_client = auth_client(tes_user, tes_actor)

    centro = CentroCosto.objects.create(codigo="DECANATO", nombre="Decanato", activo=True)
    cbu_secreto = "CBU.CATALOGO.RESERVADO.777123"
    correo_secreto = "cobros.reservados@catalogo-sintetico.test"
    prov = ProveedorFrecuente.objects.create(
        nombre="Distribuidora Técnica Reservada S.A.",
        identificacion="30-71122334-5",
        cbu_alias=cbu_secreto,
        correo_comprobante=correo_secreto,
        activo=True,
    )

    resp_alta = sol_client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Materiales con proveedor frecuente reservado",
            "monto_estimado": "31000.00",
            "tipo_flujo": "COMPRA_DIRECTA",
            "centro_costo": str(centro.pk),
            "proveedor_frecuente": str(prov.pk),
        },
    )
    assert resp_alta.status_code == 302
    solicitud = SolicitudGasto.objects.get(concepto="Materiales con proveedor frecuente reservado")
    rev1 = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=1)
    assert rev1.origen_proveedor_frecuente is True

    # 1. Solicitante en detalle propio (G04 / #296): verifica nombre, CUIT, CBU/alias y correo
    resp_sol_det = sol_client.get(reverse("gastos:detalle", kwargs={"pk": solicitud.pk}))
    assert resp_sol_det.status_code == 200
    html_sol_det = resp_sol_det.content.decode("utf-8")
    assert "Distribuidora Técnica Reservada S.A." in html_sol_det
    assert "30-71122334-5" in html_sol_det
    assert cbu_secreto in html_sol_det
    assert correo_secreto in html_sol_det
    assert "Resguardado en el catálogo de Cooperadora" not in html_sol_det

    # 2. Solicitante en /datos-transferencia/: redirige 302 al detalle y ve sus propios datos
    url_edit = reverse("gastos:datos-transferencia", kwargs={"pk": solicitud.pk})
    resp_sol_edit_redir = sol_client.get(url_edit)
    assert resp_sol_edit_redir.status_code == 302
    assert resp_sol_edit_redir.url == (
        f"{reverse('gastos:detalle', kwargs={'pk': solicitud.pk})}"
        "?abrir=transferencia#datos-transferencia"
    )
    resp_sol_edit = sol_client.get(url_edit, follow=True)
    assert resp_sol_edit.status_code == 200
    html_sol_edit = resp_sol_edit.content.decode("utf-8")
    assert cbu_secreto in html_sol_edit
    assert correo_secreto in html_sol_edit

    # 3. Solicitante guarda revisión manual posterior: ve ambas revisiones de su solicitud
    resp_rev2 = sol_client.post(
        url_edit,
        {
            "titular_nombre": "Cuenta Manual Propia",
            "identificacion": "20-33444555-6",
            "cbu_alias": "alias.manual.titular",
            "correo_comprobante": "manual@titular.test",
            "centro_costo": "Decanato",
        },
    )
    assert resp_rev2.status_code == 302
    rev2 = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=2)
    assert rev2.origen_proveedor_frecuente is False

    html_sol_det2 = sol_client.get(
        reverse("gastos:detalle", kwargs={"pk": solicitud.pk})
    ).content.decode("utf-8")
    assert "alias.manual.titular" in html_sol_det2
    assert "manual@titular.test" in html_sol_det2
    assert cbu_secreto in html_sol_det2
    assert correo_secreto in html_sol_det2

    html_sol_edit2 = sol_client.get(url_edit, follow=True).content.decode("utf-8")
    assert "alias.manual.titular" in html_sol_edit2
    assert cbu_secreto in html_sol_edit2
    assert correo_secreto in html_sol_edit2

    # 4. Tesorería (gastos.registrar_pago) sí accede al CBU/alias y correo de ambas revisiones
    html_tes_det = tes_client.get(
        reverse("gastos:detalle", kwargs={"pk": solicitud.pk})
    ).content.decode("utf-8")
    assert "alias.manual.titular" in html_tes_det
    assert cbu_secreto in html_tes_det
    assert correo_secreto in html_tes_det

    # 5. Lector global sin gastos.registrar_pago sigue sin ver NINGÚN dato bancario
    lec_user, lec_actor = create_actor("lec_prov_post", ["gastos.consultar_todas"])
    html_lec_det = auth_client(lec_user, lec_actor).get(
        reverse("gastos:detalle", kwargs={"pk": solicitud.pk})
    ).content.decode("utf-8")
    assert cbu_secreto not in html_lec_det
    assert correo_secreto not in html_lec_det
    assert "alias.manual.titular" not in html_lec_det


@pytest.mark.django_db
def test_catalogo_proveedores_restringido_a_tesoreria_en_catalogos_y_configuracion(
    create_actor: Any, auth_client: Any
) -> None:
    """gastos_operacion y gestion_configuracion no ven ni modifican datos bancarios del catálogo."""
    cbu_privado = "CBU.PRIVADO.CATALOGO.555999"
    correo_privado = "pagos.privados@proveedor-cat.test"
    prov = ProveedorFrecuente.objects.create(
        nombre="Proveedor Reservado Catálogo S.A.",
        identificacion="30-71998877-6",
        cbu_alias=cbu_privado,
        correo_comprobante=correo_privado,
        activo=True,
    )
    url_catalogos = reverse("gastos:gestion_catalogos")
    url_catalogos_proveedores = f"{url_catalogos}?seccion=proveedores"
    url_config = reverse("gestion:configuracion", args=["GASTO"])
    url_gestion = reverse("gastos:proveedores_frecuentes_gestion")
    url_toggle = reverse("gastos:proveedor_frecuente_toggle", kwargs={"pk": prov.pk})

    # 1. Operadora solo decisión (gastos_operacion, SIN gastos.registrar_pago)
    op_user, op_actor = create_actor(
        "op_sin_pago_cat", ["gastos.decidir", "gastos.consultar_todas"]
    )
    op_client = auth_client(op_user, op_actor)
    resp_op_get = op_client.get(url_catalogos)
    assert resp_op_get.status_code == 200
    html_op = resp_op_get.content.decode("utf-8")
    assert cbu_privado not in html_op
    assert correo_privado not in html_op
    assert "Proveedores frecuentes" not in html_op
    assert op_client.get(url_catalogos_proveedores).status_code == 403
    resp_op_post = op_client.post(url_gestion, {"action": "crear_proveedor", "nombre": "X"})
    assert resp_op_post.status_code == 403
    assert op_client.post(url_toggle).status_code == 403

    # 2. Administración solo configuración (gestion_configuracion, SIN gastos.registrar_pago)
    cfg_user, cfg_actor = create_actor("cfg_sin_pago_cat", [])
    g_cfg, _ = Group.objects.get_or_create(name="gestion_configuracion")
    cfg_user.groups.add(g_cfg)
    cfg_client = auth_client(cfg_user, cfg_actor)
    resp_cfg_get = cfg_client.get(url_config)
    assert resp_cfg_get.status_code == 200
    html_cfg = resp_cfg_get.content.decode("utf-8")
    assert cbu_privado not in html_cfg
    assert correo_privado not in html_cfg
    assert cfg_client.get(f"{url_config}?seccion=proveedores").status_code == 403
    resp_cfg_post = cfg_client.post(url_gestion, {"action": "crear_proveedor", "nombre": "Y"})
    assert resp_cfg_post.status_code == 403
    assert cfg_client.post(url_toggle).status_code == 403

    # 3. Tesorería (gastos.registrar_pago + gestion.configurar) accede en ambas vistas
    tes_user, tes_actor = create_actor("tes_con_pago_cat", ["gastos.registrar_pago"])
    g_pago, _ = Group.objects.get_or_create(name="gastos_pago")
    tes_user.groups.add(g_pago, g_cfg)
    tes_client = auth_client(tes_user, tes_actor)
    for url in (url_catalogos_proveedores, f"{url_config}?seccion=proveedores"):
        resp_tes = tes_client.get(url)
        assert resp_tes.status_code == 200
        html_tes = resp_tes.content.decode("utf-8")
        assert cbu_privado in html_tes
        assert correo_privado in html_tes

    resp_edicion = tes_client.post(
        url_gestion,
        {
            "action": "editar_proveedor",
            "proveedor_id": prov.pk,
            "next": url_catalogos_proveedores,
            "nombre": "",
        },
    )
    assert resp_edicion.status_code == 400
    assert resp_edicion.context["seccion"] == "proveedores"
    assert resp_edicion.context["catalogos_next_url"] == url_catalogos_proveedores
    assert resp_edicion.context["centro_form"] is None
    assert resp_edicion.context["atp_form"] is None
    assert 'data-modal-auto-open="1"' in resp_edicion.content.decode("utf-8")


@pytest.mark.django_db
def test_proveedor_frecuente_concurrencia_nombre_duplicado_devuelve_error_recuperable(
    create_actor: Any, auth_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dos altas o ediciones intercaladas con el mismo nombre no dejan salir IntegrityError."""
    from django.db import IntegrityError

    datos_1 = {
        "nombre": "Electro Chaco S.R.L.",
        "identificacion": "30-70111222-3",
        "cbu_alias": "electro.chaco.1",
        "correo_comprobante": "uno@electro.test",
        "activo": True,
    }
    datos_2 = {
        "nombre": "electro chaco s.r.l.",
        "identificacion": "30-70111222-4",
        "cbu_alias": "electro.chaco.2",
        "correo_comprobante": "dos@electro.test",
        "activo": True,
    }
    f1 = ProveedorFrecuenteForm(data=datos_1)
    f2 = ProveedorFrecuenteForm(data=datos_2)
    assert f1.is_valid()
    assert f2.is_valid()
    p1 = f1.save()
    with pytest.raises(ValidationError) as exc_alta:
        f2.save()
    assert "nombre" in exc_alta.value.message_dict

    # Dos ediciones intercaladas intentando renombrar al mismo nombre
    p2 = ProveedorFrecuente.objects.create(
        nombre="Otro Proveedor S.A.",
        identificacion="30-70333444-5",
        cbu_alias="otro.proveedor.cbu",
        correo_comprobante="otro@proveedor.test",
        activo=True,
    )
    e1 = ProveedorFrecuenteEdicionForm(
        data={
            "nombre": "Nombre Compartido S.A.",
            "identificacion": p1.identificacion,
            "cbu_alias": p1.cbu_alias,
            "correo_comprobante": p1.correo_comprobante,
        },
        instance=p1,
    )
    e2 = ProveedorFrecuenteEdicionForm(
        data={
            "nombre": "nombre compartido s.a.",
            "identificacion": p2.identificacion,
            "cbu_alias": p2.cbu_alias,
            "correo_comprobante": p2.correo_comprobante,
        },
        instance=p2,
    )
    assert e1.is_valid()
    assert e2.is_valid()
    e1.save()
    with pytest.raises(ValidationError) as exc_edit:
        e2.save()
    assert "nombre" in exc_edit.value.message_dict

    # En la vista HTTP POST, un IntegrityError de carrera devuelve 400 con error en 'nombre'
    tes_user, tes_actor = create_actor("tes_conc_prov", ["gastos.registrar_pago"])
    g_pago, _ = Group.objects.get_or_create(name="gastos_pago")
    tes_user.groups.add(g_pago)
    tes_client = auth_client(tes_user, tes_actor)

    def _forzar_integrity_error(self: Any, *args: Any, **kwargs: Any) -> None:
        raise IntegrityError("duplicate key value violates unique constraint")

    monkeypatch.setattr(ProveedorFrecuente, "save", _forzar_integrity_error)
    resp = tes_client.post(
        reverse("gastos:proveedores_frecuentes_gestion"),
        {
            "action": "crear_proveedor",
            "nombre": "Nuevo en Carrera S.A.",
            "identificacion": "30-70555666-7",
            "cbu_alias": "carrera.alias.ok",
            "correo_comprobante": "carrera@proveedor.test",
            "activo": "on",
        },
    )
    assert resp.status_code == 400
    assert "Ya existe un proveedor frecuente con ese nombre." in resp.content.decode("utf-8")
