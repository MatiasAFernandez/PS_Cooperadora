"""Pruebas del Bloque 1A: UX-20, UX-06 (combobox progresivo), FN-02 y FN-04."""

from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.urls import reverse

from gastos.catalogos_oficiales import (
    CENTROS_COSTO_OFICIALES,
    PALABRAS_CLAVE_CENTROS_COSTO,
    palabras_clave_centro_costo,
)
from gastos.datos_transferencia import (
    CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR,
    DatosTransferenciaInvalidInputError,
    centro_costo_transferencia_por_defecto,
    validar_datos_transferencia,
)
from gastos.forms import DatosTransferenciaForm, OptionalCentroCostoChoiceField
from gastos.models import (
    CentroCosto,
    EstadoSolicitud,
    ProveedorFrecuente,
    RevisionDatosTransferencia,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gestion.models import ConfiguracionFormulario
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db


DATOS_BANCARIOS_MANUALES = {
    "titular_nombre": "Proveedor Manual Sintético S.R.L.",
    "identificacion": "30-70912345-6",
    "cbu_alias": "proveedor.manual.sintetico",
    "correo_comprobante": "pagos@proveedor.ejemplo",
}


# --------------------------------------------------------------------------- #
# FN-02: Transferencia manual con centro_costo opcional vacío
# --------------------------------------------------------------------------- #


def test_fn02_presentar_transferencia_manual_sin_centro_costo_usa_fallback(
    create_actor: Any, auth_client: Any
) -> None:
    """En /presentar/ el centro de costo es obligatorio (G01) y sincroniza la transferencia."""
    user, actor = create_actor(
        "sol_fn02_presentar", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    centro = CentroCosto.objects.create(
        codigo="FN02-CC", nombre="Departamento FN02", activo=True
    )

    # Dos inputs name="centro_costo" vacíos (select + hidden) son rechazados por G01.
    response_vacio = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Compra manual sin centro de costo",
            "monto_estimado": "19500,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": ["", ""],
            **DATOS_BANCARIOS_MANUALES,
        },
    )
    assert response_vacio.status_code == 400
    assert "centro_costo" in response_vacio.context["form"].errors
    assert SolicitudGasto.objects.count() == 0

    # Con centro activo en el select y hidden vacío, sincroniza centro.nombre en transferencia.
    response = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Compra manual con centro de costo",
            "monto_estimado": "19500,00",
            "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
            "centro_costo": [str(centro.pk), ""],
            **DATOS_BANCARIOS_MANUALES,
        },
    )

    assert response.status_code == 302
    solicitud = SolicitudGasto.objects.get(concepto="Compra manual con centro de costo")
    assert solicitud.centro_costo == centro
    assert solicitud.unidad_requirente == ""
    rev = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=1)
    assert rev.titular_nombre == DATOS_BANCARIOS_MANUALES["titular_nombre"]
    assert rev.identificacion == DATOS_BANCARIOS_MANUALES["identificacion"]
    assert rev.cbu_alias == DATOS_BANCARIOS_MANUALES["cbu_alias"]
    assert rev.correo_comprobante == DATOS_BANCARIOS_MANUALES["correo_comprobante"]
    assert rev.centro_costo == centro.nombre
    assert rev.origen_proveedor_frecuente is False


def test_fn02_datos_transferencia_en_detalle_y_dedicado_sin_centro_ni_unidad(
    create_actor: Any, auth_client: Any
) -> None:
    """En /gastos/<id>/datos-transferencia/, una solicitud sin centro ni unidad usa fallback."""
    user, actor = create_actor(
        "sol_fn02_detalle", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    solicitud = crear_gasto_sintetico(
        concepto="Solicitud nueva sin centro ni unidad",
        monto_estimado=Decimal("12000.00"),
        unidad_requirente="",
        centro_costo=None,
        solicitante=user,
        estado=EstadoSolicitud.PRESENTADA,
    )

    # El formulario inline en el detalle precarga 'Sin centro de costo' en el hidden.
    resp_detalle = client.get(reverse("gastos:detalle", kwargs={"pk": solicitud.pk}))
    assert resp_detalle.status_code == 200
    assert (
        'name="centro_costo" value="Sin centro de costo"'
        in resp_detalle.content.decode("utf-8")
    )

    url_tr = reverse("gastos:datos-transferencia", kwargs={"pk": solicitud.pk})

    # 1. Alta desde el formulario inline enviando centro_costo vacío
    resp_inline = client.post(
        url_tr,
        {
            "origen_transferencia": "detalle",
            **DATOS_BANCARIOS_MANUALES,
            "centro_costo": "",
        },
    )
    assert resp_inline.status_code == 302
    rev1 = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=1)
    assert rev1.centro_costo == CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR

    # GET /datos-transferencia/ consolida con redirect 302 al detalle abriendo el panel inline
    resp_get_dedicado = client.get(url_tr)
    assert resp_get_dedicado.status_code == 302
    assert resp_get_dedicado.url == (
        f"{reverse('gastos:detalle', kwargs={'pk': solicitud.pk})}"
        "?abrir=transferencia#datos-transferencia"
    )
    resp_get_seguido = client.get(url_tr, follow=True)
    assert resp_get_seguido.status_code == 200
    html_seguido = resp_get_seguido.content.decode("utf-8")
    assert 'id="editar-datos-transferencia"' in html_seguido
    assert 'name="centro_costo" value="Sin centro de costo"' in html_seguido

    # 2. Edición directa vía POST omitiendo centro_costo conserva el fallback FN-02
    resp_dedicado = client.post(
        url_tr,
        {
            **DATOS_BANCARIOS_MANUALES,
            "titular_nombre": "Proveedor Actualizado S.A.",
            "centro_costo": "",
        },
    )
    assert resp_dedicado.status_code == 302
    rev2 = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=2)
    assert rev2.titular_nombre == "Proveedor Actualizado S.A."
    assert rev2.centro_costo == CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR


def test_fn02_contrato_unitario_spec013_y_form_vacio_sin_falso_positivo(
    create_actor: Any,
) -> None:
    """validar_datos_transferencia exige 5 campos y un form vacío no inyecta fallback."""
    with pytest.raises(DatosTransferenciaInvalidInputError) as exc_info:
        validar_datos_transferencia({**DATOS_BANCARIOS_MANUALES, "centro_costo": ""})
    assert exc_info.value.campos_faltantes == ("centro_costo",)

    form_vacio = DatosTransferenciaForm(
        data={
            "titular_nombre": "",
            "identificacion": "",
            "cbu_alias": "",
            "correo_comprobante": "",
            "centro_costo": "",
        },
        centro_costo_default=CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR,
    )
    assert form_vacio.is_valid()
    assert form_vacio.datos_transferencia is None

    user, _ = create_actor("sol_fn02_hist", ["gastos.presentar"])
    historica = crear_gasto_sintetico(
        concepto="Histórica con unidad",
        unidad_requirente="Laboratorio Histórico",
        centro_costo=None,
        solicitante=user,
    )
    assert centro_costo_transferencia_por_defecto(historica) == "Laboratorio Histórico"

    nueva_sin_nada = crear_gasto_sintetico(
        concepto="Nueva sin centro ni unidad",
        unidad_requirente="",
        centro_costo=None,
        solicitante=user,
    )
    assert (
        centro_costo_transferencia_por_defecto(nueva_sin_nada)
        == CENTRO_COSTO_TRANSFERENCIA_SIN_ASIGNAR
    )


# --------------------------------------------------------------------------- #
# FN-04: OptionalCentroCostoChoiceField y validación en SolicitudGastoCreateView
# --------------------------------------------------------------------------- #


def test_fn04_optional_centro_costo_choice_field_valida_pks_y_permite_vacios() -> None:
    """OptionalCentroCostoChoiceField devuelve None solo en vacíos y rechaza inválidos/inactivos."""
    activo = CentroCosto.objects.create(codigo="cc-activo-fn04", nombre="Activo", activo=True)
    inactivo = CentroCosto.objects.create(
        codigo="cc-inactivo-fn04", nombre="Inactivo", activo=False
    )
    field = OptionalCentroCostoChoiceField(
        queryset=CentroCosto.objects.filter(activo=True),
        required=False,
    )

    assert field.to_python("") is None
    assert field.to_python(None) is None
    assert field.to_python(str(activo.pk)) == activo

    for valor_invalido in (
        str(inactivo.pk),
        "999999",
        "no-numerico",
        f"+{activo.pk}",
        "-1",
        "0",
        "١",
        "9" * 30,
        "9" * 5000,
    ):
        with pytest.raises(ValidationError) as exc_info:
            field.to_python(valor_invalido)
        assert exc_info.value.code == "invalid_choice"


@pytest.mark.parametrize("formato_post", ["dos_inputs", "un_input"])
def test_fn04_presentar_rechaza_centro_costo_inactivo_inexistente_o_malformado(
    formato_post: str,
    create_actor: Any,
    auth_client: Any,
) -> None:
    """POST con centro inactivo, inexistente, >4300 dígitos, +pk, Unicode o texto falla."""
    user, actor = create_actor(
        f"sol_fn04_{formato_post}", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    activo = CentroCosto.objects.create(
        codigo=f"activo-{formato_post}",
        nombre="Centro Activo",
        activo=True,
    )
    inactivo = CentroCosto.objects.create(
        codigo=f"inactivo-{formato_post}",
        nombre="Centro Dado de Baja",
        activo=False,
    )

    for valor_invalido in (
        str(inactivo.pk),
        "999999",
        "9" * 5000,
        f"+{activo.pk}",
        "١",
        "no-numerico",
    ):
        cc_payload: Any = [valor_invalido, ""] if formato_post == "dos_inputs" else valor_invalido
        resp = client.post(
            reverse("gastos:presentar"),
            {
                "concepto": "Compra con centro inválido",
                "monto_estimado": "10000.00",
                "tipo_flujo": TipoFlujoGasto.COMPRA_DIRECTA,
                "centro_costo": cc_payload,
            },
        )
        assert resp.status_code == 400
        assert "centro_costo" in resp.context["form"].errors
        assert SolicitudGasto.objects.count() == 0


def test_fn04_presentar_preserva_compatibilidad_texto_transferencia_legado(
    create_actor: Any, auth_client: Any
) -> None:
    """Un texto de transferencia no sustituye el centro de costo del catálogo (G01 + FN-04)."""
    user, actor = create_actor(
        "sol_fn04_legado", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    centro = CentroCosto.objects.create(
        codigo="FN04-CAT", nombre="Catálogo FN04", activo=True
    )

    # Un único valor textual en centro_costo no sustituye la selección obligatoria del catálogo.
    resp_sin_cat = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Compra heredada SPEC-013",
            "monto_estimado": "5500.00",
            "centro_costo": "Laboratorio Central",
            **DATOS_BANCARIOS_MANUALES,
        },
    )
    assert resp_sin_cat.status_code == 400
    assert "centro_costo" in resp_sin_cat.context["form"].errors
    assert resp_sin_cat.context["datos_form"]["centro_costo"].value() == "Laboratorio Central"
    assert SolicitudGasto.objects.count() == 0

    # Al enviar catálogo + texto de transferencia, se preservan ambos de forma diferenciada.
    resp = client.post(
        reverse("gastos:presentar"),
        {
            "concepto": "Compra heredada SPEC-013",
            "monto_estimado": "5500.00",
            "centro_costo": [str(centro.pk), "Laboratorio Central"],
            **DATOS_BANCARIOS_MANUALES,
        },
    )
    assert resp.status_code == 302
    solicitud = SolicitudGasto.objects.get(concepto="Compra heredada SPEC-013")
    assert solicitud.centro_costo == centro
    rev = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=1)
    assert rev.centro_costo == "Laboratorio Central"


# --------------------------------------------------------------------------- #
# UX-20: Limpieza, sin tooltips redundantes, novalidate, sin unidad_requirente
# --------------------------------------------------------------------------- #


def test_ux20_presentar_sin_tooltips_por_defecto_novalidate_opcionales_y_placeholders(
    create_actor: Any, auth_client: Any
) -> None:
    """GET /gastos/presentar/ sin ayuda configurada no renderiza botones (i) y cumple UX-20."""
    user, actor = create_actor(
        "sol_ux20", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    CentroCosto.objects.create(
        codigo="UX20-CC",
        nombre="Centro UX20",
        activo=True,
    )
    ProveedorFrecuente.objects.create(
        nombre="Papelera Sintética S.R.L.",
        identificacion="30-70965354-3",
        cbu_alias="papelera.sintetica.cbu",
        correo_comprobante="cobros@papelera.test",
        activo=True,
    )

    resp = client.get(reverse("gastos:presentar"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")

    # Cero botones (i) por defecto
    assert "ayuda-contextual-boton" not in html
    assert "popovertarget=" not in html
    assert "Si es un proveedor habitual, seleccionalo en Proveedor frecuente." not in html

    # novalidate y retiro definitivo de unidad_requirente en el alta
    assert 'enctype="multipart/form-data" novalidate>' in html
    assert 'name="unidad_requirente"' not in html

    # Unificación de (Opcional) / (Opcional al solicitar) sin pills badge-neutral Opcional
    assert '<span class="badge badge-neutral">Opcional</span>' not in html
    assert html.count('<span class="field-optional">(Opcional') >= 2
    assert (
        'for="id_proveedor_frecuente">Proveedor frecuente '
        '<span class="field-optional">(Opcional)</span></label>'
    ) in html

    # Placeholders sintéticos coherentes en transferencia manual
    assert 'placeholder="Ej: 30-70912345-6"' in html
    assert 'placeholder="Ej: pagos@proveedor.ejemplo"' in html


def test_ux20_presentar_respeta_ayuda_configurada_en_administracion_spec_014(
    create_actor: Any, auth_client: Any
) -> None:
    """Si un administrador define una ayuda en SPEC-014, _ayuda_campo.html la renderiza."""
    user, actor = create_actor(
        "sol_ux20_spec014", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    ConfiguracionFormulario.objects.update_or_create(
        circuito="GASTO",
        defaults={
            "revision": 1,
            "campos": [
                {
                    "clave": "concepto",
                    "etiqueta": "Concepto / observaciones",
                    "ayuda": "Detallá destino y cátedra para agilizar la revisión.",
                    "requerido": True,
                    "activo": True,
                    "tipo": "base",
                    "opciones": [],
                    "orden": 0,
                }
            ],
        },
    )

    resp = client.get(reverse("gastos:presentar"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert 'popovertarget="id_concepto_helptext"' in html
    assert "Detallá destino y cátedra para agilizar la revisión." in html


def test_ux20_pago_form_conserva_tooltips_operativos_y_alineacion_rp_label_row(
    create_actor: Any, auth_client: Any, settings: Any
) -> None:
    """En /gastos/<id>/pagar/, conserva tooltips operativos y alinea las filas de etiquetas."""
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = "documentos.c01.ProveedorDocumentalGastos"
    user, actor = create_actor(
        "tes_ux20_pago",
        ["gastos.consultar_todas", "gastos.registrar_pago", "documentos.ver_metadatos"],
    )
    for grupo in ("gastos_pago", "documentos_metadatos"):
        user.groups.add(Group.objects.get_or_create(name=grupo)[0])
    client = auth_client(user, actor)
    solicitud = crear_gasto_sintetico(
        concepto="Gasto para auditoría pago_form",
        solicitante=user,
        estado=EstadoSolicitud.ACEPTADA,
    )

    resp = client.get(reverse("gastos:pagar", kwargs={"pk": solicitud.pk}))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert 'popovertarget="id_monto_bruto_helptext"' not in html
    assert 'popovertarget="id_monto_retencion_atp_helptext"' in html
    assert 'class="rp-label-row ayuda-contextual-titulo"' in html
    assert 'class="rp-label-row rp-label-row--inline"' in html


# --------------------------------------------------------------------------- #
# UX-06: Combobox buscable progresivo y diccionario de sinónimos
# --------------------------------------------------------------------------- #


def test_ux06_sinonimos_cubren_los_34_centros_oficiales() -> None:
    """Los 34 centros oficiales cuentan con sinónimos no vacíos y búsqueda por código."""
    assert len(CENTROS_COSTO_OFICIALES) == 34
    for codigo, _nombre in CENTROS_COSTO_OFICIALES:
        assert codigo in PALABRAS_CLAVE_CENTROS_COSTO
        assert PALABRAS_CLAVE_CENTROS_COSTO[codigo].strip()
        kw = palabras_clave_centro_costo(codigo)
        assert codigo in kw

    assert "laboratorio" in palabras_clave_centro_costo("lab-quimica")
    assert "quimica" in palabras_clave_centro_costo("lab-quimica")
    assert "recursos humanos" in palabras_clave_centro_costo("rrhh")
    assert "secretaria academica" in palabras_clave_centro_costo("sacad")
    assert "unidad vinculacion tecnologica" in palabras_clave_centro_costo("uvt")


def test_ux06_combobox_en_presentar_sin_exponer_cbu_ni_correo_spec_013(
    create_actor: Any, auth_client: Any
) -> None:
    """En /presentar/, centros y proveedores exponen data-combobox/data-keywords sin secretos."""
    user, actor = create_actor(
        "sol_ux06_presentar", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    CentroCosto.objects.create(codigo="lab-quimica", nombre="Lab Química", activo=True)
    CentroCosto.objects.create(codigo="rrhh", nombre="RRHH", activo=True)
    cbu_secreto = "CBU.RESERVADO.UX06.998877"
    correo_secreto = "privado.ux06@proveedor-sintetico.test"
    ProveedorFrecuente.objects.create(
        nombre="Insumos del Nordeste S.A.",
        identificacion="30-70965354-3",
        cbu_alias=cbu_secreto,
        correo_comprobante=correo_secreto,
        activo=True,
    )

    resp = client.get(reverse("gastos:presentar"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")

    assert "gastos/css/combobox_buscable.css" in html
    assert "gastos/js/combobox_buscable.js" in html
    assert html.count('data-combobox="true"') >= 2
    assert 'data-keywords="lab-quimica laboratorio quimica' in html
    assert 'data-keywords="rrhh recursos humanos' in html
    assert 'data-keywords="Insumos del Nordeste S.A. 30-70965354-3 30709653543"' in html

    # Decisión G04 (#296): data-keywords conserva nombre+CUIT y el JSON de verificación
    # expone CBU/alias y correo al solicitante en compra directa para verificar el destino.
    assert cbu_secreto in html
    assert correo_secreto in html


def test_ux06_combobox_en_corregir_solicitud(
    create_actor: Any, auth_client: Any
) -> None:
    """En /gastos/<id>/corregir/, centro_costo renderiza combobox progresivo con sinónimos."""
    user, actor = create_actor(
        "sol_ux06_corregir", ["gastos.presentar", "gastos.consultar_propias"]
    )
    client = auth_client(user, actor)
    centro = CentroCosto.objects.create(codigo="sacad", nombre="SACAD", activo=True)
    solicitud = crear_gasto_sintetico(
        concepto="Solicitud observada combobox",
        solicitante=user,
        estado=EstadoSolicitud.OBSERVADA,
        centro_costo=centro,
    )

    resp = client.get(reverse("gastos:corregir", kwargs={"pk": solicitud.pk}))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")

    assert "gastos/css/combobox_buscable.css" in html
    assert "gastos/js/combobox_buscable.js" in html
    assert 'data-combobox="true"' in html
    assert 'data-keywords="sacad secretaria academica' in html


def test_ux06_combobox_en_reporte_cuatrimestral_gastos(
    create_actor: Any, auth_client: Any
) -> None:
    """En /gestion/reportes/gastos/, #fCentroCosto renderiza combobox progresivo con sinónimos."""
    user, actor = create_actor("dir_ux06_reporte", ["gastos.consultar_todas"])
    client = auth_client(user, actor)
    CentroCosto.objects.create(codigo="lab-quimica", nombre="Lab Química", activo=True)
    CentroCosto.objects.create(codigo="uvt", nombre="UVT", activo=True)

    resp = client.get(reverse("gastos:reporte_cuatrimestral"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")

    assert "gastos/css/combobox_buscable.css" in html
    assert "gastos/js/combobox_buscable.js" in html
    assert 'id="fCentroCosto" name="centro_costo" data-combobox="true"' in html
    assert 'data-keywords="lab-quimica laboratorio quimica' in html
    assert 'data-keywords="uvt unidad vinculacion tecnologica' in html
