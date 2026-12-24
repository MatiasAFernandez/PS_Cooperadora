"""Pruebas integrales de precarga editable de datos bancarios en Reintegros (Issue #297)."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from gastos.contracts import DocumentoVerificado, OpcionDocumental
from gastos.models import (
    EstadoSolicitud,
    RevisionDatosTransferencia,
    SolicitudGasto,
    TipoFlujoGasto,
)
from gastos.payments import registrar_pago_externo
from gastos.services import crear_solicitud_gasto
from identidad.datos_bancarios import (
    eliminar_datos_bancarios_personales,
    guardar_datos_bancarios_personales,
    obtener_datos_bancarios_personales,
)
from identidad.services import Actor, actor_para_usuario
from tests.gastos.conftest import FakeDocumentVerificationPort
from tests.soporte_gastos import asegurar_centro_costo_activo, crear_gasto_sintetico
from tests.soporte_pagos import pdf_comprobante

DATOS_PERSONALES_CON_CORREO = {
    "titular_nombre": "Valeria Personal Sintética",
    "identificacion": "27-32555666-9",
    "cbu_alias": "valeria.personal.297",
    "correo_comprobante": "valeria.banco@ejemplo.test",
}

DATOS_PERSONALES_SIN_CORREO = {
    "titular_nombre": "Valeria Sin Correo",
    "identificacion": "27-32555666-9",
    "cbu_alias": "valeria.sincorreo.297",
    "correo_comprobante": "",
}

DATOS_OTRO_BENEFICIARIO = {
    "titular_nombre": "Martín Beneficiario Tercero",
    "identificacion": "20-28777888-1",
    "cbu_alias": "martin.tercero.297",
    "correo_comprobante": "martin.tercero@ejemplo.test",
}


def _con_grupos(user: Any, *grupos: str) -> Actor:
    for nombre in grupos:
        user.groups.add(Group.objects.get_or_create(name=nombre)[0])
    actor = actor_para_usuario(user)
    assert actor is not None
    return actor


# ---------------------------------------------------------------------------
# Precarga en /gastos/presentar/
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_presentar_reintegro_precarga_con_y_sin_correo_y_no_altera_mi_cuenta(
    create_actor: Any,
    auth_client: Any,
) -> None:
    """Precarga en alta de reintegro (con/sin correo), editable y aislada de Mi cuenta."""
    user, _ = create_actor(
        "sol_297_pres",
        ["gastos.presentar", "gastos.consultar_propias"],
        email="sesion.valeria@ejemplo.test",
    )
    actor = _con_grupos(user, "documentos_aporte")
    centro = asegurar_centro_costo_activo()
    client = auth_client(user, actor)
    url = reverse("gastos:presentar")

    # 1. Sin datos bancarios guardados: nota breve con enlace a Mi cuenta + never_cache
    resp_vacio = client.get(f"{url}?tipo_flujo=REINTEGRO")
    assert resp_vacio.status_code == 200
    assert "no-store" in resp_vacio.headers.get("Cache-Control", "")
    assert resp_vacio.context["datos_bancarios_personales"] is None
    html_vacio = resp_vacio.content.decode("utf-8")
    assert reverse("cuentas:datos_bancarios") in html_vacio
    assert "Usar mis datos bancarios guardados" not in html_vacio

    # 2. Guardar en Mi cuenta con correo y pedir precarga sin JS en REINTEGRO
    guardar_datos_bancarios_personales(user=user, datos=DATOS_PERSONALES_CON_CORREO)
    resp_precarga = client.get(f"{url}?tipo_flujo=REINTEGRO&precargar_bancarios=1")
    assert resp_precarga.status_code == 200
    assert resp_precarga.context["modalidad_seleccionada"] == TipoFlujoGasto.REINTEGRO
    assert resp_precarga.context["precarga_bancarios_aplicada"] is True
    datos_form = resp_precarga.context["datos_form"]
    assert datos_form.initial == DATOS_PERSONALES_CON_CORREO
    html_precarga = resp_precarga.content.decode("utf-8")
    assert "Usar mis datos bancarios guardados" in html_precarga
    assert "Administrar en Mi cuenta" in html_precarga

    # 3. En COMPRA_DIRECTA, ?precargar_bancarios=1 NO precarga ni aplica
    resp_cd = client.get(f"{url}?tipo_flujo=COMPRA_DIRECTA&precargar_bancarios=1")
    assert resp_cd.status_code == 200
    assert resp_cd.context["modalidad_seleccionada"] == TipoFlujoGasto.COMPRA_DIRECTA
    assert resp_cd.context["precarga_bancarios_aplicada"] is False
    assert resp_cd.context["datos_form"].initial == {}

    # 4. Guardar sin correo en Mi cuenta -> precarga deja correo vacío sin copiar correo de sesión
    guardar_datos_bancarios_personales(user=user, datos=DATOS_PERSONALES_SIN_CORREO)
    resp_sin_correo = client.get(f"{url}?tipo_flujo=REINTEGRO&precargar_bancarios=1")
    assert resp_sin_correo.status_code == 200
    assert resp_sin_correo.context["datos_form"].initial["correo_comprobante"] == ""
    assert (
        resp_sin_correo.context["datos_form"].initial["correo_comprobante"]
        != "sesion.valeria@ejemplo.test"
    )

    # 5. Restaurar con correo y verificar que POST con errores conserva lo ingresado (no pisa)
    guardar_datos_bancarios_personales(user=user, datos=DATOS_PERSONALES_CON_CORREO)
    resp_err = client.post(
        url,
        {
            "concepto": "",  # error forzado
            "monto_estimado": "12000,00",
            "tipo_flujo": TipoFlujoGasto.REINTEGRO,
            "centro_costo": str(centro.pk),
            "respaldo_archivo": pdf_comprobante("factura-err-297.pdf"),
            **DATOS_OTRO_BENEFICIARIO,
        },
    )
    assert resp_err.status_code == 400
    assert resp_err.context["precarga_bancarios_aplicada"] is False
    html_err = resp_err.content.decode("utf-8")
    assert DATOS_OTRO_BENEFICIARIO["titular_nombre"] in html_err
    assert DATOS_OTRO_BENEFICIARIO["cbu_alias"] in html_err

    # 6. Enviar reintegro editando los 4 campos (otro beneficiario/correo) -> NO altera Mi cuenta
    resp_ok = client.post(
        url,
        {
            "concepto": "Reintegro editado con otro beneficiario",
            "monto_estimado": "18500,00",
            "tipo_flujo": TipoFlujoGasto.REINTEGRO,
            "centro_costo": str(centro.pk),
            "respaldo_archivo": pdf_comprobante("factura-ok-297.pdf"),
            **DATOS_OTRO_BENEFICIARIO,
        },
    )
    assert resp_ok.status_code == 302
    solicitud = SolicitudGasto.objects.get(
        concepto="Reintegro editado con otro beneficiario"
    )
    rev = RevisionDatosTransferencia.objects.get(solicitud=solicitud, numero_revision=1)
    assert rev.titular_nombre == DATOS_OTRO_BENEFICIARIO["titular_nombre"]
    assert rev.correo_comprobante == DATOS_OTRO_BENEFICIARIO["correo_comprobante"]

    # Mi cuenta intacta
    reg = obtener_datos_bancarios_personales(user.pk)
    assert reg is not None
    assert reg.titular_nombre == DATOS_PERSONALES_CON_CORREO["titular_nombre"]
    assert reg.identificacion == DATOS_PERSONALES_CON_CORREO["identificacion"]
    assert reg.cbu_alias == DATOS_PERSONALES_CON_CORREO["cbu_alias"]
    assert reg.correo_comprobante == DATOS_PERSONALES_CON_CORREO["correo_comprobante"]


# ---------------------------------------------------------------------------
# Precarga en detalle de reintegro (/gastos/<id>/) e inmutabilidad histórica
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_detalle_reintegro_precarga_aislamiento_e_inmutabilidad_historica(
    create_actor: Any,
    auth_client: Any,
    settings: Any,
) -> None:
    """Precarga en detalle (con/sin datos), oculta en CD y a Cooperadora, sin alterar historial."""
    titular, _ = create_actor(
        "sol_297_det", ["gastos.presentar", "gastos.consultar_propias"]
    )
    titular_actor = _con_grupos(titular, "documentos_aporte")

    op_user, _ = create_actor(
        "op_297_det",
        ["gastos.decidir", "gastos.consultar_todas", "gastos.registrar_pago"],
    )
    op_actor = _con_grupos(
        op_user, "gastos_pago", "documentos_aporte", "documentos_metadatos"
    )
    centro = asegurar_centro_costo_activo()

    guardar_datos_bancarios_personales(user=titular, datos=DATOS_PERSONALES_CON_CORREO)
    titular_client = auth_client(titular, titular_actor)
    op_client = auth_client(op_user, op_actor)

    # 1. Reintegro previo SIN datos -> detalle ofrece precarga y GET precarga abre el panel
    reintegro_sin_datos = crear_gasto_sintetico(
        solicitante=titular,
        concepto="Reintegro legado sin transferencia 297",
        monto_estimado=Decimal("16000.00"),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=centro,
        estado=EstadoSolicitud.PRESENTADA,
    )
    url_det = reverse("gastos:detalle", kwargs={"pk": reintegro_sin_datos.pk})
    resp_det = titular_client.get(f"{url_det}?abrir=transferencia&precargar_bancarios=1")
    assert resp_det.status_code == 200
    assert resp_det.context["abrir_transferencia"] is True
    assert resp_det.context["precarga_bancarios_aplicada"] is True
    assert (
        resp_det.context["detalle_datos_transferencia_form"].initial
        == DATOS_PERSONALES_CON_CORREO
    )

    # 2. Cooperadora / Tesorería viendo el reintegro NO ve datos personales guardados en Mi cuenta
    resp_op = op_client.get(f"{url_det}?abrir=transferencia&precargar_bancarios=1")
    assert resp_op.status_code == 200
    assert resp_op.context["datos_bancarios_personales"] is None
    assert resp_op.context["precarga_bancarios_aplicada"] is False
    html_op = resp_op.content.decode("utf-8")
    assert DATOS_PERSONALES_CON_CORREO["cbu_alias"] not in html_op
    assert DATOS_PERSONALES_CON_CORREO["correo_comprobante"] not in html_op
    assert "Usar mis datos bancarios guardados" not in html_op

    # 3. Guardar datos en el detalle con correo modificado -> NO modifica Mi cuenta
    resp_guardar = titular_client.post(
        reverse("gastos:datos-transferencia", kwargs={"pk": reintegro_sin_datos.pk}),
        {
            **DATOS_PERSONALES_CON_CORREO,
            "correo_comprobante": "otro.comprobante@ejemplo.test",
            "centro_costo": centro.nombre,
        },
    )
    assert resp_guardar.status_code == 302
    rev1 = RevisionDatosTransferencia.objects.get(
        solicitud=reintegro_sin_datos, numero_revision=1
    )
    assert rev1.correo_comprobante == "otro.comprobante@ejemplo.test"
    reg = obtener_datos_bancarios_personales(titular.pk)
    assert reg is not None
    assert reg.correo_comprobante == DATOS_PERSONALES_CON_CORREO["correo_comprobante"]

    # 4. POST inválido en detalle NO sobrescribe lo ingresado con precarga
    resp_err_det = titular_client.post(
        reverse("gastos:datos-transferencia", kwargs={"pk": reintegro_sin_datos.pk}),
        {
            "titular_nombre": "Titular Con Error",
            "identificacion": "20-11111111-1",
            "cbu_alias": "frecuente",
            "correo_comprobante": "error@ejemplo.test",
            "centro_costo": centro.nombre,
        },
    )
    assert resp_err_det.status_code == 400
    assert resp_err_det.context["precarga_bancarios_aplicada"] is False
    assert "Titular Con Error" in resp_err_det.content.decode("utf-8")

    # 5. Compra directa editable NO muestra precarga personal ni JSON e ignora query param
    compra_directa = crear_gasto_sintetico(
        solicitante=titular,
        concepto="Compra directa sin precarga personal 297",
        monto_estimado=Decimal("10000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centro,
        estado=EstadoSolicitud.PRESENTADA,
    )
    resp_cd = titular_client.get(
        f"{reverse('gastos:detalle', kwargs={'pk': compra_directa.pk})}"
        "?abrir=transferencia&precargar_bancarios=1"
    )
    assert resp_cd.status_code == 200
    assert resp_cd.context["datos_bancarios_personales"] is None
    assert resp_cd.context["precarga_bancarios_aplicada"] is False
    html_cd = resp_cd.content.decode("utf-8")
    assert "Usar mis datos bancarios guardados" not in html_cd
    assert DATOS_PERSONALES_CON_CORREO["cbu_alias"] not in html_cd

    # 6. Editar y eliminar DatosBancariosPersonales en Mi cuenta NUNCA altera revisiones ni pagos
    reintegro_pagado = crear_solicitud_gasto(
        actor=titular_actor,
        concepto="Reintegro aceptado para pago e inmutabilidad 297",
        monto_estimado=Decimal("25000.00"),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=centro,
        datos_transferencia={
            **DATOS_PERSONALES_CON_CORREO,
            "centro_costo": centro.nombre,
        },
        respaldo_archivo=pdf_comprobante("factura-pagado-297.pdf"),
    )
    reintegro_pagado.estado = EstadoSolicitud.ACEPTADA
    reintegro_pagado.save(update_fields=["estado"])
    opciones = [
        OpcionDocumental(
            referencia_documental="ref-fac-297",
            tipo_documento="factura",
            etiqueta="Factura A-0001-00000297",
        )
    ]
    provider = FakeDocumentVerificationPort(
        opciones=opciones,
        resultado=DocumentoVerificado(
            solicitud_id=reintegro_pagado.pk,
            referencia_documental="ref-fac-297",
            tipo_documento="factura",
        ),
    )
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = provider
    pago = registrar_pago_externo(
        actor=op_actor,
        solicitud_id=reintegro_pagado.pk,
        monto_bruto=Decimal("25000.00"),
        monto_retencion_atp=Decimal("0.00"),
        fecha_pago=date(2026, 12, 22),
        referencia_externa="TRF-297-INM",
        referencia_documental="ref-fac-297",
        comprobante_bancario=pdf_comprobante("banco-297.pdf"),
        document_provider=provider,
    )
    rev_pagada = RevisionDatosTransferencia.objects.get(
        solicitud=reintegro_pagado, numero_revision=1
    )

    # Editar y luego eliminar en Mi cuenta
    guardar_datos_bancarios_personales(
        user=titular,
        datos={
            "titular_nombre": "Otro Nombre Posterior",
            "identificacion": "27-99999999-0",
            "cbu_alias": "otro.alias.posterior.297",
            "correo_comprobante": "posterior@ejemplo.test",
        },
    )
    eliminar_datos_bancarios_personales(user=titular)

    rev1.refresh_from_db()
    rev_pagada.refresh_from_db()
    pago.refresh_from_db()
    assert rev1.titular_nombre == DATOS_PERSONALES_CON_CORREO["titular_nombre"]
    assert rev1.cbu_alias == DATOS_PERSONALES_CON_CORREO["cbu_alias"]
    assert rev_pagada.titular_nombre == DATOS_PERSONALES_CON_CORREO["titular_nombre"]
    assert rev_pagada.cbu_alias == DATOS_PERSONALES_CON_CORREO["cbu_alias"]
    assert rev_pagada.correo_comprobante == DATOS_PERSONALES_CON_CORREO["correo_comprobante"]
    assert pago.referencia_externa == "TRF-297-INM"


# ---------------------------------------------------------------------------
# E2E Playwright Chromium headless (1280x800, 390x844, teclado y sin JS)
# ---------------------------------------------------------------------------


def _cookie_sesion(user: Any) -> str:
    cliente = Client()
    cliente.force_login(user)
    return cliente.cookies[django_settings.SESSION_COOKIE_NAME].value


def _lanzar_chromium(playwright: Any) -> Any:
    try:
        return playwright.chromium.launch(headless=True)
    except Exception:
        return playwright.chromium.launch(headless=True, channel="msedge")


def _contexto_autenticado(
    browser: Any,
    live_server: Any,
    session_id: str,
    *,
    width: int,
    height: int,
    java_script_enabled: bool = True,
) -> Any:
    ctx = browser.new_context(
        viewport={"width": width, "height": height},
        java_script_enabled=java_script_enabled,
    )
    ctx.add_cookies(
        [
            {
                "name": django_settings.SESSION_COOKIE_NAME,
                "value": session_id,
                "url": live_server.url,
            }
        ]
    )
    return ctx


@pytest.mark.django_db(transaction=True)
def test_e2e_browser_297_escritorio_movil_teclado_y_sin_js(
    live_server: Any,
    create_actor: Any,
    settings: Any,
    tmp_path: Path,
) -> None:
    """Verifica Mi cuenta y precarga editable en 1280x800, 390x844, teclado y sin JS."""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
    settings.DOCUMENT_STORAGE_ROOT = str(tmp_path / "storage_297_e2e")

    sol, _ = create_actor(
        "sol_297_browser",
        ["gastos.presentar", "gastos.consultar_propias"],
        email="sol297.sesion@ejemplo.test",
        nombre_completo="Camila Solicitante 297",
    )
    sol_actor = _con_grupos(sol, "documentos_aporte")
    centro = asegurar_centro_costo_activo(
        codigo="cc-browser-297", nombre="Laboratorio Física 297"
    )
    session_id = _cookie_sesion(sol)

    pdf_path = tmp_path / "factura-297-e2e.pdf"
    pdf_path.write_bytes(pdf_comprobante("factura-297-e2e.pdf").read())

    url_estado = f"{live_server.url}{reverse('cuentas:estado')}"
    url_bancarios = f"{live_server.url}{reverse('cuentas:datos_bancarios')}"
    url_presentar = f"{live_server.url}{reverse('gastos:presentar')}"

    with sync_playwright() as p:
        browser = _lanzar_chromium(p)
        try:
            # 1. Escritorio 1280x800 + navegación por teclado
            ctx_desk = _contexto_autenticado(
                browser, live_server, session_id, width=1280, height=800
            )
            page = ctx_desk.new_page()
            errores_js: list[Any] = []
            page.on("pageerror", lambda err: errores_js.append(err))

            # 1a. Mi cuenta vacío -> cargar datos bancarios
            page.goto(url_estado)
            page.wait_for_load_state("domcontentloaded")
            assert page.evaluate(
                "() => document.documentElement.scrollWidth <= window.innerWidth"
            )
            btn_cargar = page.get_by_role("link", name="Cargar datos bancarios")
            assert btn_cargar.is_visible()
            caja_btn = btn_cargar.bounding_box()
            assert caja_btn is not None and 32 <= caja_btn["height"] <= 40

            btn_cargar.focus()
            btn_cargar.press("Enter")
            page.wait_for_url(f"**{reverse('cuentas:datos_bancarios')}")

            page.fill("#id_titular_nombre", DATOS_PERSONALES_CON_CORREO["titular_nombre"])
            page.fill("#id_identificacion", DATOS_PERSONALES_CON_CORREO["identificacion"])
            page.fill("#id_cbu_alias", DATOS_PERSONALES_CON_CORREO["cbu_alias"])
            page.fill(
                "#id_correo_comprobante",
                DATOS_PERSONALES_CON_CORREO["correo_comprobante"],
            )
            page.get_by_role("button", name="Guardar datos bancarios").click()
            page.wait_for_url(f"**{reverse('cuentas:estado')}")
            assert DATOS_PERSONALES_CON_CORREO["cbu_alias"] in page.content()

            # 1b. Alta de reintegro: oculto en COMPRA_DIRECTA, precarga por teclado en REINTEGRO,
            # limpieza al volver sin editar y edición sin alterar Mi cuenta
            page.goto(url_presentar)
            page.wait_for_load_state("domcontentloaded")
            assert page.evaluate(
                "() => document.documentElement.scrollWidth <= window.innerWidth"
            )
            assert page.locator("[data-precarga-bancarios-bloque]").is_hidden()

            page.select_option("#id_tipo_flujo", TipoFlujoGasto.REINTEGRO)
            trigger = page.locator("[data-precarga-bancarios-trigger]")
            assert trigger.is_visible()
            caja_trigger = trigger.bounding_box()
            assert caja_trigger is not None and 32 <= caja_trigger["height"] <= 40

            # Activar precarga con teclado (focus + Enter)
            trigger.focus()
            trigger.press("Enter")
            assert (
                page.locator("#id_titular_nombre").input_value()
                == DATOS_PERSONALES_CON_CORREO["titular_nombre"]
            )
            assert (
                page.locator("#id_cbu_alias").input_value()
                == DATOS_PERSONALES_CON_CORREO["cbu_alias"]
            )
            status_txt = page.locator("[data-precarga-bancarios-status]").text_content() or ""
            assert "editables" in status_txt.lower()
            assert "mi cuenta" in status_txt.lower()

            # Volver a COMPRA_DIRECTA sin editar limpia los campos precargados
            page.select_option("#id_tipo_flujo", TipoFlujoGasto.COMPRA_DIRECTA)
            assert page.locator("[data-precarga-bancarios-bloque]").is_hidden()
            assert page.locator("#id_titular_nombre").input_value() == ""
            assert page.locator("#id_cbu_alias").input_value() == ""

            # Volver a REINTEGRO, precargar, editar correo y presentar reintegro
            page.select_option("#id_tipo_flujo", TipoFlujoGasto.REINTEGRO)
            trigger.click()
            page.fill("#id_correo_comprobante", "editado.e2e@ejemplo.test")
            page.fill("#id_concepto", "Reintegro E2E precargado 297")
            page.fill("#id_monto_estimado", "15200,00")
            page.evaluate(
                """(pk) => {
                    const sel = document.querySelector('select[name="centro_costo"]');
                    sel.value = pk;
                    sel.dispatchEvent(new Event('change', { bubbles: true }));
                }""",
                str(centro.pk),
            )
            page.set_input_files("#id_respaldo_archivo", str(pdf_path))
            page.get_by_role("button", name="Enviar solicitud").click()
            page.wait_for_url("**/gastos/*/")

            solicitud_e2e = SolicitudGasto.objects.get(
                concepto="Reintegro E2E precargado 297"
            )
            rev_e2e = RevisionDatosTransferencia.objects.get(
                solicitud=solicitud_e2e, numero_revision=1
            )
            assert rev_e2e.correo_comprobante == "editado.e2e@ejemplo.test"
            reg_mi_cuenta = obtener_datos_bancarios_personales(sol.pk)
            assert reg_mi_cuenta is not None
            assert (
                reg_mi_cuenta.correo_comprobante
                == DATOS_PERSONALES_CON_CORREO["correo_comprobante"]
            )

            # 1c. Detalle de reintegro: abrir corrección y usar precarga en el lugar
            page.locator("#editar-datos-transferencia > summary").click()
            assert page.locator("[data-precarga-bancarios-trigger]").is_visible()
            page.locator("[data-precarga-bancarios-trigger]").click()
            assert (
                page.locator("#editar-datos-transferencia #id_correo_comprobante").input_value()
                == DATOS_PERSONALES_CON_CORREO["correo_comprobante"]
            )
            assert errores_js == []
            ctx_desk.close()

            # 2. Móvil 390x844: overflow 0 px y controles >= 44 px
            ctx_mob = _contexto_autenticado(
                browser, live_server, session_id, width=390, height=844
            )
            page_mob = ctx_mob.new_page()
            for ruta in (
                url_estado,
                url_bancarios,
                f"{url_presentar}?tipo_flujo=REINTEGRO",
                f"{live_server.url}{reverse('gastos:detalle', kwargs={'pk': solicitud_e2e.pk})}"
                "?abrir=transferencia",
            ):
                page_mob.goto(ruta)
                page_mob.wait_for_load_state("domcontentloaded")
                assert page_mob.evaluate(
                    "() => document.documentElement.scrollWidth <= window.innerWidth"
                ), f"Overflow horizontal en móvil 390x844 en {ruta}"

            page_mob.goto(url_estado)
            btn_edit_mob = page_mob.get_by_role("link", name="Editar datos bancarios")
            sum_del_mob = page_mob.locator("#eliminar-datos-bancarios > summary")
            assert btn_edit_mob.bounding_box()["height"] >= 44
            assert sum_del_mob.bounding_box()["height"] >= 44

            page_mob.goto(f"{url_presentar}?tipo_flujo=REINTEGRO")
            trig_mob = page_mob.locator("[data-precarga-bancarios-trigger]")
            assert trig_mob.bounding_box()["height"] >= 44
            ctx_mob.close()

            # 3. Sin JS (java_script_enabled=False): precarga alta, detalle y borrado <details>
            ctx_nojs = _contexto_autenticado(
                browser,
                live_server,
                session_id,
                width=1280,
                height=800,
                java_script_enabled=False,
            )
            page_nojs = ctx_nojs.new_page()

            # 3a. Precarga sin JS en /gastos/presentar/
            page_nojs.goto(url_presentar)
            page_nojs.locator("#ns-transfer-details > summary").click()
            page_nojs.get_by_role(
                "link", name="Usar mis datos bancarios guardados (sólo Reintegro)"
            ).click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert page_nojs.locator("#id_tipo_flujo").input_value() == TipoFlujoGasto.REINTEGRO
            assert (
                page_nojs.locator("#id_cbu_alias").input_value()
                == DATOS_PERSONALES_CON_CORREO["cbu_alias"]
            )

            # 3b. Precarga sin JS en detalle de reintegro sin datos previos
            reintegro_nojs = crear_gasto_sintetico(
                solicitante=sol,
                concepto="Reintegro sin JS detalle 297",
                monto_estimado=Decimal("9500.00"),
                tipo_flujo=TipoFlujoGasto.REINTEGRO,
                centro_costo=centro,
                estado=EstadoSolicitud.PRESENTADA,
            )
            url_det_nojs = (
                f"{live_server.url}"
                f"{reverse('gastos:detalle', kwargs={'pk': reintegro_nojs.pk})}"
                "?abrir=transferencia"
            )
            page_nojs.goto(url_det_nojs)
            page_nojs.get_by_role("link", name="Usar mis datos bancarios guardados").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert (
                page_nojs.locator("#editar-datos-transferencia #id_cbu_alias").input_value()
                == DATOS_PERSONALES_CON_CORREO["cbu_alias"]
            )
            page_nojs.locator("#editar-datos-transferencia").get_by_role(
                "button", name="Guardar"
            ).click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert RevisionDatosTransferencia.objects.filter(solicitud=reintegro_nojs).exists()

            # 3c. Eliminación explícita sin JS desde Mi cuenta (<details> + POST)
            page_nojs.goto(url_estado)
            page_nojs.locator("#eliminar-datos-bancarios > summary").click()
            page_nojs.get_by_role("button", name="Confirmar eliminación").click()
            page_nojs.wait_for_load_state("domcontentloaded")
            assert obtener_datos_bancarios_personales(sol.pk) is None
            assert "Cargar datos bancarios" in page_nojs.content()

            # Revisiones históricas intactas tras eliminar Mi cuenta
            rev_e2e.refresh_from_db()
            assert rev_e2e.cbu_alias == DATOS_PERSONALES_CON_CORREO["cbu_alias"]
            assert sol_actor.subject_id == sol.pk
            ctx_nojs.close()
        finally:
            browser.close()
