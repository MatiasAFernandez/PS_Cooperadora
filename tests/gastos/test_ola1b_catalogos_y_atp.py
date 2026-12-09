"""Pruebas integrales del Bloque 1B: FN-05, FN-07, UX-03/04/05, retiro alicuota_atp y SEC-04."""

from collections import Counter
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.urls import reverse

import gastos.services as gastos_services
from gastos.datos_transferencia import LONGITUDES_DATOS_TRANSFERENCIA
from gastos.forms import (
    CentroCostoEdicionForm,
    CentroCostoForm,
    CorregirSolicitudGastoForm,
    ParametrosATPForm,
    SolicitudGastoForm,
)
from gastos.models import (
    CentroCosto,
    EstadoSolicitud,
    PagoExterno,
    ParametroOperativo,
    ProveedorFrecuente,
)
from gastos.reports import obtener_reporte_cuatrimestral_gastos
from gastos.services import (
    CLAVE_PARAMETRO_ATP_BASE,
    actualizar_base_imponible_atp,
    actualizar_parametro_decimal,
    obtener_base_imponible_atp,
)
from tests.gastos.conftest import issue_csrf_credentials
from tests.soporte_gastos import crear_gasto_sintetico


class _IdCollector(HTMLParser):
    """Extrae todos los atributos id del HTML para detectar duplicados."""

    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for attr, val in attrs:
            if attr == "id" and val:
                self.ids.append(val)

# ---------------------------------------------------------------------------
# FN-05: Orden alfabético case-insensitive Lower("nombre"), "pk" y unicidad
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_orden_alfabetico_case_insensitive_en_catalogos_formularios_y_reporte(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """Centros y proveedores se ordenan por Lower('nombre'), 'pk' en todas las superficies."""
    user_tes, actor_tes = create_actor(
        "tes_fn05",
        ["gastos.decidir", "gastos.consultar_todas"],
    )
    g_pago, _ = Group.objects.get_or_create(name="demo_gastos_pago")
    user_tes.groups.add(g_pago)
    client = auth_client(user_tes, actor_tes)

    # Centro renombrado cuyo código empieza con 'z-' pero su nombre empieza con 'aula'
    c_renombrado = CentroCosto.objects.create(codigo="z-viejo", nombre="aula magna", activo=True)
    c_biblio = CentroCosto.objects.create(codigo="biblio", nombre="Biblioteca", activo=True)
    c_calc = CentroCosto.objects.create(codigo="calc", nombre="cálculo", activo=True)
    c_decanato = CentroCosto.objects.create(codigo="decanato", nombre="Decanato", activo=True)
    esperado_centros = [c_renombrado.pk, c_biblio.pk, c_calc.pk, c_decanato.pk]

    # 1. Meta.ordering en el modelo
    assert list(CentroCosto.objects.values_list("pk", flat=True)) == esperado_centros

    # 2. Proveedores en orden case-insensitive
    p_beta = ProveedorFrecuente.objects.create(
        nombre="Beta Insumos",
        identificacion="30-70000002-2",
        cbu_alias="beta.alias.ok",
        correo_comprobante="beta@ejemplo.test",
        activo=True,
    )
    p_alfa = ProveedorFrecuente.objects.create(
        nombre="alfa servicios",
        identificacion="30-70000001-1",
        cbu_alias="alfa.alias.ok",
        correo_comprobante="alfa@ejemplo.test",
        activo=True,
    )
    p_gamma = ProveedorFrecuente.objects.create(
        nombre="gamma librería",
        identificacion="30-70000003-3",
        cbu_alias="gamma.alias.ok",
        correo_comprobante="gamma@ejemplo.test",
        activo=True,
    )
    esperado_provs = [p_alfa.pk, p_beta.pk, p_gamma.pk]
    assert list(ProveedorFrecuente.objects.values_list("pk", flat=True)) == esperado_provs

    # 3. Formularios de alta y subsanación
    form_alta = SolicitudGastoForm()
    assert (
        list(form_alta.fields["centro_costo"].queryset.values_list("pk", flat=True))
        == esperado_centros
    )
    assert (
        list(form_alta.fields["proveedor_frecuente"].queryset.values_list("pk", flat=True))
        == esperado_provs
    )

    solicitud_obs = crear_gasto_sintetico(
        concepto="Observada para subsanación",
        solicitante=user_tes,
        estado=EstadoSolicitud.OBSERVADA,
        centro_costo=c_biblio,
    )
    form_corregir = CorregirSolicitudGastoForm(solicitud=solicitud_obs)
    assert (
        list(form_corregir.fields["centro_costo"].queryset.values_list("pk", flat=True))
        == esperado_centros
    )

    # 4. Vista de gestión de catálogos
    url_catalogos = reverse("gastos:gestion_catalogos")
    resp_centros = client.get(url_catalogos)
    assert resp_centros.status_code == 200
    assert [c.pk for c in resp_centros.context["centros_costo"]] == esperado_centros
    assert resp_centros.context["proveedor_form"] is None
    resp_proveedores = client.get(url_catalogos, {"seccion": "proveedores"})
    assert resp_proveedores.status_code == 200
    assert [p.pk for p in resp_proveedores.context["proveedores_frecuentes"]] == esperado_provs
    assert resp_proveedores.context["centro_form"] is None

    # 5. Reporte cuatrimestral y desempate en centros_costo_top por nombre casefold + pk
    for centro in (c_decanato, c_renombrado, c_biblio):
        sol = crear_gasto_sintetico(
            concepto=f"Gasto {centro.nombre}",
            monto_estimado=Decimal("10000.00"),
            solicitante=user_tes,
            estado=EstadoSolicitud.ACEPTADA,
            centro_costo=centro,
        )
        PagoExterno.objects.create(
            solicitud=sol,
            importe=Decimal("10000.00"),
            monto_bruto=Decimal("10000.00"),
            monto_retencion_atp=Decimal("0.00"),
            moneda="ARS",
            fecha_pago=date(2026, 3, 15),
            referencia_externa=f"TRF-{centro.pk}",
            referencia_documental=f"doc-{centro.pk}",
            huella_idempotencia=f"huella-{centro.pk}",
        )

    reporte = obtener_reporte_cuatrimestral_gastos(2026)
    ids_reporte = [c.centro_costo_id for c in reporte.centros_costo if c.centro_costo_id]
    assert ids_reporte == esperado_centros

    resp_rep = client.get(reverse("gastos:reporte_cuatrimestral"), {"anio": 2026})
    assert resp_rep.status_code == 200
    assert [c.pk for c in resp_rep.context["centros_costo_opciones"]] == esperado_centros
    # Mismo monto erogado ($10.000): desempate alfabético case-insensitive ignora codigo 'z-viejo'
    assert [c.centro_costo_id for c in resp_rep.context["centros_costo_top"]] == [
        c_renombrado.pk,
        c_biblio.pk,
        c_decanato.pk,
    ]


@pytest.mark.django_db(transaction=True)
def test_centro_costo_unicidad_case_insensitive_bd_alta_y_edicion(
    client: Client,
    demo_accounts: tuple[dict[str, Any], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CentroCosto impide duplicados case-insensitive en BD, alta y edición sin 500."""
    _, password = demo_accounts
    client.login(username="demo_o", password=password)
    url = reverse("gastos:gestion_catalogos")

    c1 = CentroCosto.objects.create(codigo="lab-quimica", nombre="Lab Química")
    c2 = CentroCosto.objects.create(codigo="biblioteca", nombre="Biblioteca")

    # 1. Restricción SQL directa en PostgreSQL
    with transaction.atomic():
        with pytest.raises(IntegrityError):
            CentroCosto.objects.create(codigo="otro-slug", nombre="lab química")

    # 2. Alta por vista HTTP con duplicado case-insensitive -> 400 con error en nombre
    resp_dup_alta = client.post(
        url,
        {
            "csrfmiddlewaretoken": issue_csrf_credentials(client),
            "action": "crear_centro",
            "nombre": "  LAB QUÍMICA  ",
            "activo": "on",
        },
    )
    assert resp_dup_alta.status_code == 400
    assert "Ya existe un centro de costo con ese nombre." in resp_dup_alta.content.decode("utf-8")

    # 3. Edición al nombre de otro centro (case-insensitive) -> 400 sin 500
    resp_dup_edit = client.post(
        url,
        {
            "csrfmiddlewaretoken": issue_csrf_credentials(client),
            "action": "editar_centro",
            "centro_id": c2.pk,
            "nombre": "  lab química ",
        },
    )
    assert resp_dup_edit.status_code == 400
    c2.refresh_from_db()
    assert c2.nombre == "Biblioteca"
    assert "Ya existe un centro de costo con ese nombre." in resp_dup_edit.content.decode("utf-8")

    # 4. Edición del mismo centro cambiando mayúsculas/espacios -> 302 permitido
    resp_same_edit = client.post(
        url,
        {
            "csrfmiddlewaretoken": issue_csrf_credentials(client),
            "action": "editar_centro",
            "centro_id": c1.pk,
            "nombre": "  LAB QUÍMICA  ",
        },
    )
    assert resp_same_edit.status_code == 302
    c1.refresh_from_db()
    assert c1.nombre == "LAB QUÍMICA"

    # 5. Carrera concurrente en alta y edición (IntegrityError -> ValidationError recuperable)
    f1 = CentroCostoForm(data={"nombre": "Carrera Única", "activo": True})
    f2 = CentroCostoForm(data={"nombre": "carrera única", "activo": True})
    assert f1.is_valid()
    assert f2.is_valid()
    f1.save()
    with pytest.raises(ValidationError) as exc_alta:
        f2.save()
    assert "nombre" in exc_alta.value.message_dict

    e1 = CentroCostoEdicionForm(data={"nombre": "Renombre Carrera"}, instance=c1)
    e2 = CentroCostoEdicionForm(data={"nombre": "renombre carrera"}, instance=c2)
    assert e1.is_valid()
    assert e2.is_valid()
    e1.save()
    with pytest.raises(ValidationError) as exc_edit:
        e2.save()
    assert "nombre" in exc_edit.value.message_dict

    # 6. IntegrityError forzado durante POST editar_centro -> 400 recuperable
    def _forzar_integrity_error(self: Any, *args: Any, **kwargs: Any) -> None:
        raise IntegrityError("duplicate key value violates unique constraint")

    monkeypatch.setattr(CentroCosto, "save", _forzar_integrity_error)
    resp_carrera = client.post(
        url,
        {
            "csrfmiddlewaretoken": issue_csrf_credentials(client),
            "action": "editar_centro",
            "centro_id": c2.pk,
            "nombre": "Nombre En Carrera HTTP",
        },
    )
    assert resp_carrera.status_code == 400
    assert "Ya existe un centro de costo con ese nombre." in resp_carrera.content.decode("utf-8")


# ---------------------------------------------------------------------------
# UX-03 + SEC-08: Switches Activo/Inactivo AJAX/JSON + fallback 302 sin JS
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_centro_costo_toggle_json_completo_y_fallback_sin_ajax(
    client: Client,
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    """CentroCostoToggleActivoView responde JSON estricto (200/400/401/403/404) y 405 en GET."""
    _, password = demo_accounts
    centro = CentroCosto.objects.create(codigo="lab-ajax", nombre="Lab AJAX", activo=True)
    url = reverse("gastos:centro_costo_toggle", kwargs={"pk": centro.pk})
    url_inexistente = reverse("gastos:centro_costo_toggle", kwargs={"pk": 999999})
    ajax_headers = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest", "HTTP_ACCEPT": "application/json"}

    # 1. Anónimo con AJAX -> 401 JSON (sin redirect 302 a login)
    resp_anon = client.post(
        url,
        data={"csrfmiddlewaretoken": issue_csrf_credentials(client), "activo": "0"},
        **ajax_headers,
    )
    assert resp_anon.status_code == 401
    assert resp_anon.json()["ok"] is False

    # 2. Sin permiso (solicitante demo_a) -> 403 JSON
    client.login(username="demo_a", password=password)
    resp_forb = client.post(
        url,
        data={"csrfmiddlewaretoken": issue_csrf_credentials(client), "activo": "0"},
        HTTP_ACCEPT="application/json",
    )
    assert resp_forb.status_code == 403
    assert resp_forb.json()["ok"] is False

    # 3. Operadora autorizada: GET -> 405
    client.login(username="demo_o", password=password)
    assert client.get(url, **ajax_headers).status_code == 405

    # 4. Payload vacío (sin activo) o inválido -> 400 JSON sin mutar
    csrf = issue_csrf_credentials(client)
    resp_vacio = client.post(
        url,
        data={"csrfmiddlewaretoken": csrf},
        **ajax_headers,
    )
    assert resp_vacio.status_code == 400
    assert resp_vacio.json()["ok"] is False

    resp_400 = client.post(
        url,
        data={"csrfmiddlewaretoken": csrf, "activo": "invalido"},
        **ajax_headers,
    )
    assert resp_400.status_code == 400
    assert resp_400.json()["ok"] is False
    centro.refresh_from_db()
    assert centro.activo is True

    # 5. Inexistente -> 404 JSON
    resp_404 = client.post(
        url_inexistente,
        data={"csrfmiddlewaretoken": csrf, "activo": "0"},
        **ajax_headers,
    )
    assert resp_404.status_code == 404
    assert resp_404.json()["ok"] is False

    # 6. Éxito idempotente (desactivar -> repetir -> activar) sin encolar messages flash
    resp_off = client.post(
        url,
        data={"csrfmiddlewaretoken": csrf, "activo": "0"},
        **ajax_headers,
    )
    assert resp_off.status_code == 200
    assert list(get_messages(resp_off.wsgi_request)) == []
    data_off = resp_off.json()
    assert data_off["ok"] is True
    assert data_off["id"] == centro.pk
    assert data_off["activo"] is False
    assert data_off["nombre"] == "Lab AJAX"
    assert data_off["cambio"] is True
    assert "desactivado" in data_off["mensaje"]

    resp_off_rep = client.post(
        url,
        data={"csrfmiddlewaretoken": csrf, "activo": "0"},
        **ajax_headers,
    )
    assert resp_off_rep.status_code == 200
    assert resp_off_rep.json()["activo"] is False
    assert resp_off_rep.json()["cambio"] is False

    resp_on = client.post(
        url,
        data={"csrfmiddlewaretoken": csrf, "activo": "1"},
        **ajax_headers,
    )
    assert resp_on.status_code == 200
    assert resp_on.json()["activo"] is True
    assert resp_on.json()["cambio"] is True

    # 7. Sin cabeceras AJAX/JSON conserva 302 estándar
    resp_html = client.post(url, data={"csrfmiddlewaretoken": csrf, "activo": "0"})
    assert resp_html.status_code == 302
    centro.refresh_from_db()
    assert centro.activo is False


@pytest.mark.django_db
def test_proveedor_frecuente_toggle_json_completo_y_fallback_sin_ajax(
    client: Client,
    demo_accounts: tuple[dict[str, Any], str],
) -> None:
    """ProveedorFrecuenteToggleView responde JSON estricto (200/400/401/403/404) y 302 sin JS."""
    accounts, password = demo_accounts
    prov = ProveedorFrecuente.objects.create(
        nombre="Proveedor Toggle S.A.",
        identificacion="30-70965354-3",
        cbu_alias="proveedor.toggle.alias",
        correo_comprobante="toggle@proveedor.test",
        activo=True,
    )
    url = reverse("gastos:proveedor_frecuente_toggle", kwargs={"pk": prov.pk})
    url_inexistente = reverse("gastos:proveedor_frecuente_toggle", kwargs={"pk": 999999})
    ajax_headers = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest", "HTTP_ACCEPT": "application/json"}

    # 1. Anónimo -> 401 JSON
    resp_anon = client.post(
        url,
        data={"csrfmiddlewaretoken": issue_csrf_credentials(client), "activo": "0"},
        **ajax_headers,
    )
    assert resp_anon.status_code == 401
    assert resp_anon.json()["ok"] is False

    # 2. Operadora SIN gastos.registrar_pago -> 403 JSON
    client.login(username="demo_o", password=password)
    resp_forb = client.post(
        url,
        data={"csrfmiddlewaretoken": issue_csrf_credentials(client), "activo": "0"},
        **ajax_headers,
    )
    assert resp_forb.status_code == 403
    assert resp_forb.json()["ok"] is False

    # 3. Tesorería (con gastos.registrar_pago) -> 405 GET, 400 inválido, 404, 200 idempotente
    g_pago, _ = Group.objects.get_or_create(name="demo_gastos_pago")
    accounts["demo_o"].groups.add(g_pago)

    assert client.get(url, **ajax_headers).status_code == 405
    csrf = issue_csrf_credentials(client)
    assert (
        client.post(
            url, data={"csrfmiddlewaretoken": csrf}, **ajax_headers
        ).status_code
        == 400
    )
    assert (
        client.post(
            url, data={"csrfmiddlewaretoken": csrf, "activo": "no"}, **ajax_headers
        ).status_code
        == 400
    )
    assert (
        client.post(
            url_inexistente, data={"csrfmiddlewaretoken": csrf, "activo": "0"}, **ajax_headers
        ).status_code
        == 404
    )

    resp_off = client.post(
        url, data={"csrfmiddlewaretoken": csrf, "activo": "0"}, **ajax_headers
    )
    assert resp_off.status_code == 200
    assert list(get_messages(resp_off.wsgi_request)) == []
    data_off = resp_off.json()
    assert data_off["ok"] is True
    assert data_off["id"] == prov.pk
    assert data_off["activo"] is False
    assert data_off["cambio"] is True

    resp_off_rep = client.post(
        url, data={"csrfmiddlewaretoken": csrf, "activo": "0"}, **ajax_headers
    )
    assert resp_off_rep.status_code == 200
    assert resp_off_rep.json()["cambio"] is False

    # 4. Sin AJAX conserva 302
    resp_html = client.post(url, data={"csrfmiddlewaretoken": csrf, "activo": "1"})
    assert resp_html.status_code == 302
    prov.refresh_from_db()
    assert prov.activo is True


# ---------------------------------------------------------------------------
# FN-07, UX-04 y UX-05: maxlength, modal triggers, buscador proveedores, empty state
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_catalogos_html_ux04_ux05_fn07_y_retiro_alicuota(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """Verifica retiro de alicuota_atp, triggers de alta en modal, buscador, maxlength y vacío."""
    user, actor = create_actor("tes_ux1b", ["gastos.decidir"])
    g_pago, _ = Group.objects.get_or_create(name="demo_gastos_pago")
    user.groups.add(g_pago)
    client = auth_client(user, actor)
    url = reverse("gastos:gestion_catalogos")

    html_centros = client.get(url).content.decode("utf-8")
    assert "Todavía no hay centros de costo registrados." in html_centros
    assert 'class="catalog-empty-ic"' in html_centros
    assert html_centros.count('data-catalog-modal-source="crear"') == 1
    assert 'data-modal-title="Nuevo centro de costo"' in html_centros

    html_proveedores = client.get(url, {"seccion": "proveedores"}).content.decode("utf-8")
    assert "Todavía no hay proveedores frecuentes registrados." in html_proveedores
    assert 'class="catalog-empty-ic"' in html_proveedores
    assert html_proveedores.count('data-catalog-modal-source="crear"') == 1
    assert 'data-modal-title="Nuevo proveedor frecuente"' in html_proveedores

    html_atp = client.get(url, {"seccion": "atp"}).content.decode("utf-8")
    assert "Parámetro de retención ATP" in html_atp
    assert "Guardar parámetro ATP" in html_atp
    assert 'name="base_imponible_atp"' in html_atp
    assert "alicuota_atp" not in html_atp

    # 2. Con datos: buscador de proveedores + maxlength FN-07 alineados
    CentroCosto.objects.create(codigo="lab-q", nombre="Lab Química", activo=True)
    prov = ProveedorFrecuente.objects.create(
        nombre="Ferretería Norte S.R.L.",
        identificacion="30-70965354-3",
        cbu_alias="ferreteria.norte.coop",
        correo_comprobante="pagos@ferreteria.test",
        activo=True,
    )
    html_datos = client.get(url, {"seccion": "proveedores"}).content.decode("utf-8")
    assert 'id="catalog-proveedores-search"' in html_datos
    assert 'id="catalog-proveedores-status"' in html_datos
    assert 'data-catalog-cuit="30-70965354-3"' in html_datos
    assert "1 proveedor" in html_datos
    assert "1 proveedors" not in html_datos

    # Los IDs permanecen únicos en cada sección y conservan el prefijo del formulario.
    html_centros_datos = client.get(url).content.decode("utf-8")
    for html, prefijo in ((html_centros_datos, "centro"), (html_datos, "proveedor")):
        collector = _IdCollector()
        collector.feed(html)
        duplicados = {id_val: cnt for id_val, cnt in Counter(collector.ids).items() if cnt > 1}
        assert duplicados == {}, f"Se detectaron IDs HTML duplicados: {duplicados}"
        assert f"id_{prefijo}_nombre" in collector.ids
        assert f"id_{prefijo}_activo" in collector.ids

    # FN-07: maxlength de edición de proveedores alineado con LONGITUDES_DATOS_TRANSFERENCIA
    assert (
        f'id="prov-nombre-{prov.pk}" name="nombre"' in html_datos
        and f'maxlength="{LONGITUDES_DATOS_TRANSFERENCIA["titular_nombre"]}"' in html_datos
    )
    assert (
        f'id="prov-ident-{prov.pk}" name="identificacion"' in html_datos
        and f'maxlength="{LONGITUDES_DATOS_TRANSFERENCIA["identificacion"]}"' in html_datos
    )
    assert (
        f'id="prov-cbu-{prov.pk}" name="cbu_alias"' in html_datos
        and f'maxlength="{LONGITUDES_DATOS_TRANSFERENCIA["cbu_alias"]}"' in html_datos
    )
    assert (
        f'id="prov-correo-{prov.pk}" name="correo_comprobante"' in html_datos
        and f'maxlength="{LONGITUDES_DATOS_TRANSFERENCIA["correo_comprobante"]}"' in html_datos
    )

    # UX-05: CSS sin border dashed en .catalog-filter-empty
    css_path = Path(settings.BASE_DIR) / "static" / "gastos" / "css" / "gestion_catalogos.css"
    css = css_path.read_text(encoding="utf-8")
    assert "dashed" not in css

    # Retiro definitivo de símbolos obsoletos de alícuota ATP en servicios y formulario
    assert not hasattr(gastos_services, "CLAVE_PARAMETRO_ATP_ALICUOTA")
    assert not hasattr(gastos_services, "VALOR_DEFECTO_ATP_ALICUOTA")
    assert not hasattr(gastos_services, "obtener_alicuota_atp")
    assert not hasattr(gastos_services, "actualizar_parametros_atp")
    assert "alicuota_atp" not in ParametrosATPForm.base_fields


# ---------------------------------------------------------------------------
# SEC-04: Autorización, validación de rango y CheckConstraint SQL en ParametroOperativo
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_sec04_servicios_parametros_autorizacion_y_validacion(
    actor_factory: Any,
) -> None:
    """actualizar_parametro_decimal y actualizar_base_imponible_atp validan actor y rango."""
    _, actor_sin_perm = actor_factory(["gastos.presentar", "gastos.consultar_todas"])
    user_decisor, actor_decisor = actor_factory(["gastos.decidir"])
    user_pagador, actor_pagador = actor_factory(["gastos.registrar_pago"])

    # 1. Rechazo por falta de actor o capacidad (PermissionDenied)
    for actor_invalido in (None, actor_sin_perm):
        with pytest.raises(PermissionDenied):
            actualizar_parametro_decimal(
                clave=CLAVE_PARAMETRO_ATP_BASE,
                valor=Decimal("100000.00"),
                actor=actor_invalido,
            )
        with pytest.raises(PermissionDenied):
            actualizar_base_imponible_atp(
                base_imponible=Decimal("100000.00"),
                actor=actor_invalido,
            )

    # 2. Rechazo por valores no finitos, fuera de rango o no-Decimal (ValidationError)
    valores_invalidos: list[Any] = [
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        Decimal("-0.01"),
        Decimal("-1"),
        Decimal("10000000000.00"),
        True,
        False,
        100.0,
        100,
        "100.00",
        None,
    ]
    for valor_invalido in valores_invalidos:
        with pytest.raises(ValidationError):
            actualizar_parametro_decimal(
                clave=CLAVE_PARAMETRO_ATP_BASE,
                valor=valor_invalido,
                actor=actor_decisor,
            )
        with pytest.raises(ValidationError):
            actualizar_base_imponible_atp(
                base_imponible=valor_invalido,
                actor=actor_pagador,
            )

    # 3. Acepta límites exactos [0.00, 9999999999.99] con gastos.decidir y gastos.registrar_pago
    p0 = actualizar_base_imponible_atp(base_imponible=Decimal("0.00"), actor=actor_decisor)
    assert p0.valor_decimal == Decimal("0.00")
    assert p0.modificado_por_id == user_decisor.pk
    assert obtener_base_imponible_atp() == Decimal("0.00")

    p_max = actualizar_base_imponible_atp(
        base_imponible=Decimal("9999999999.99"),
        actor=actor_pagador,
    )
    assert p_max.valor_decimal == Decimal("9999999999.99")
    assert p_max.modificado_por_id == user_pagador.pk
    assert obtener_base_imponible_atp() == Decimal("9999999999.99")


@pytest.mark.django_db(transaction=True)
def test_sec04_check_constraint_postgresql_bloquea_nan_y_negativos() -> None:
    """PostgreSQL rechaza NaN y negativos directos sobre ParametroOperativo (IntegrityError)."""
    with transaction.atomic():
        with pytest.raises(IntegrityError):
            ParametroOperativo.objects.create(
                clave="SQL_TEST_NEG",
                valor_decimal=Decimal("-1.00"),
            )

    # En ORM Django 5.2 DecimalField bloquea NaN en Python; probamos también SQL directo en PG
    with transaction.atomic():
        with pytest.raises(ValidationError):
            ParametroOperativo.objects.create(
                clave="ORM_TEST_NAN",
                valor_decimal=Decimal("NaN"),
            )

    tabla = ParametroOperativo._meta.db_table
    with transaction.atomic():
        with pytest.raises(IntegrityError):
            with connection.cursor() as cursor:
                cursor.execute(
                    f"INSERT INTO {tabla} "  # noqa: S608
                    "(clave, valor_decimal, valor_texto, descripcion, fecha_modificacion) "
                    "VALUES (%s, 'NaN'::numeric, '', '', NOW())",
                    ["SQL_TEST_NAN"],
                )

    with transaction.atomic():
        with pytest.raises(IntegrityError):
            with connection.cursor() as cursor:
                cursor.execute(
                    f"INSERT INTO {tabla} "  # noqa: S608
                    "(clave, valor_decimal, valor_texto, descripcion, fecha_modificacion) "
                    "VALUES (%s, -1.00, '', '', NOW())",
                    ["SQL_TEST_NEG_RAW"],
                )

    # Nulo, extremos válidos y fila histórica ATP_ALICUOTA_DEFECTO compatibles con 0018
    p_null = ParametroOperativo.objects.create(clave="SQL_TEST_NULL", valor_decimal=None)
    assert p_null.valor_decimal is None
    p_zero = ParametroOperativo.objects.create(
        clave="SQL_TEST_ZERO", valor_decimal=Decimal("0.00")
    )
    assert p_zero.valor_decimal == Decimal("0.00")
    p_max = ParametroOperativo.objects.create(
        clave="SQL_TEST_MAX", valor_decimal=Decimal("9999999999.99")
    )
    assert p_max.valor_decimal == Decimal("9999999999.99")
    p_hist = ParametroOperativo.objects.create(
        clave="ATP_ALICUOTA_DEFECTO", valor_decimal=Decimal("3.50")
    )
    assert p_hist.valor_decimal == Decimal("3.50")
