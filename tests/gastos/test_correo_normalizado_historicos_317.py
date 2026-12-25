"""Pruebas de Issue #317: correo normalizado en históricos y estadísticas combinadas."""

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.urls import reverse

from facturacion.choices import CondicionIVA, ModalidadCobro, ProductoServicio
from facturacion.models import SolicitudFacturacion
from facturacion.models_historicos import RegistroFacturacionHistorica
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from gastos.importacion_historica import (
    analizar_archivo,
    confirmar_lote,
    contexto_previa,
)
from gastos.models import CentroCosto, EstadoSolicitud, SolicitudGasto
from gastos.models_historicos import (
    IndiceIPCMensual,
    LoteImportacionHistorica,
    RegistroGastoHistorico,
)
from gastos.reportes_historicos import contexto_reporte_historico
from gestion.reportes import reporte_facturacion
from identidad.models import CuentaLocal
from identidad.services import actor_para_usuario
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import asegurar_cuenta_local

SIN_DESBORDE = "document.documentElement.scrollWidth <= document.documentElement.clientWidth"


def _crear_usuario(username, grupos=(), *, email=None, con_cuenta_local=True, email_local=None):
    correo = f"{username}@example.test" if email is None else email
    usuario = get_user_model().objects.create_user(username=username, email=correo)
    if con_cuenta_local:
        cuenta = asegurar_cuenta_local(usuario)
        if email_local is not None:
            CuentaLocal.objects.filter(pk=cuenta.pk).update(email=email_local)
            cuenta.refresh_from_db()
        if email == "":
            get_user_model().objects.filter(pk=usuario.pk).update(email="")
            usuario.refresh_from_db()
    if grupos:
        usuario.groups.set([Group.objects.get_or_create(name=g)[0] for g in grupos])
    return usuario


def _csv(contenido, *, nombre="historico_317.csv"):
    return SimpleUploadedFile(nombre, contenido.encode("utf-8"), content_type="text/csv")


def _crear_solicitud(usuario, centro, fecha, monto, *, estado=EstadoSolicitud.PRESENTADA):
    solicitud = crear_gasto_sintetico(
        solicitante=usuario,
        concepto="Gasto sintético 317",
        monto_estimado=Decimal(monto),
        centro_costo=centro,
        estado=estado,
    )
    SolicitudGasto.objects.filter(pk=solicitud.pk).update(
        fecha_creacion=datetime(fecha.year, fecha.month, fecha.day, 12, 0, tzinfo=UTC)
    )
    return solicitud


@pytest.mark.django_db(transaction=True)
def test_migracion_0025_ida_y_vuelta_postgresql():
    executor = MigrationExecutor(connection)
    finales = executor.loader.graph.leaf_nodes()
    mig_nueva = [("gastos", "0025_registrogastohistorico_correo_solicitante")]
    mig_anterior = [("gastos", "0024_recordatorio_manual_gasto")]

    def _columnas_tabla():
        with connection.cursor() as cursor:
            return {
                col.name
                for col in connection.introspection.get_table_description(
                    cursor, "gastos_registrogastohistorico"
                )
            }

    try:
        apps_25 = MigrationExecutor(connection).migrate(mig_nueva)
        assert "correo_solicitante" in _columnas_tabla()
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE tablename = 'gastos_registrogastohistorico' "
                "AND indexdef ILIKE '%correo_solicitante%'"
            )
            assert cursor.fetchall()

        lote_cls = apps_25.apps.get_model("gastos", "LoteImportacionHistorica")
        reg_cls = apps_25.apps.get_model("gastos", "RegistroGastoHistorico")
        lote = lote_cls.objects.create(
            circuito="GASTO",
            nombre_archivo="mig317.csv",
            sha256_archivo="a" * 64,
            estado="activo",
            fecha_minima=date(2024, 1, 1),
            fecha_maxima=date(2024, 1, 1),
            filas_leidas=1,
            filas_importadas=1,
            filas_duplicadas=0,
            filas_error=0,
        )
        reg = reg_cls.objects.create(
            lote=lote,
            huella_fila="b" * 64,
            fecha=date(2024, 1, 1),
            anio=2024,
            mes=1,
            importe_nominal=Decimal("100.00"),
            correo_solicitante="migracion@example.test",
        )

        # Vuelta a 0024
        MigrationExecutor(connection).migrate(mig_anterior)
        assert "correo_solicitante" not in _columnas_tabla()

        # Reaplicación a 0025: registros previos conservados con default ""
        apps_25_bis = MigrationExecutor(connection).migrate(mig_nueva)
        assert "correo_solicitante" in _columnas_tabla()
        reg_bis = apps_25_bis.apps.get_model("gastos", "RegistroGastoHistorico").objects.get(
            pk=reg.pk
        )
        assert reg_bis.importe_nominal == Decimal("100.00")
        assert reg_bis.correo_solicitante == ""
    finally:
        MigrationExecutor(connection).migrate(finales)


@pytest.mark.django_db
def test_ingesta_historica_correo_normalizado_privacidad_y_compatibilidad():
    usuario = _crear_usuario("ingesta317", ("gestion_configuracion",))
    contenido = (
        "Marca temporal;Importe;Centro de costo;Observaciones;Estado;"
        "Dirección de correo electrónico;CBU;Alias\n"
        "2023-05-10;1500,00;Biblioteca;Compra para DOCENTE.UNO@EXAMPLE.TEST "
        "CBU 9999000000000000000001 alias: alias.prueba;Aprobada;"
        "  Docente.Uno@Example.Test  ;9999000000000000000001;alias.prueba\n"
        "2023-06-15;2000,00;Biblioteca;Sin correo válido;Aprobada;correo-invalido;;\n"
        "2023-07-20;500,00;Biblioteca;Correo vacío;Aprobada;;;\n"
    )
    plan = analizar_archivo(_csv(contenido))
    previa = contexto_previa(plan)
    assert previa["validas"] == 3
    assert "docente.uno@example.test" not in str(previa)
    assert "alias.prueba" not in str(plan)
    assert "9999000000000000000001" not in str(plan)

    lote = confirmar_lote(plan, usuario)
    r1 = lote.registros.get(mes=5)
    r2 = lote.registros.get(mes=6)
    r3 = lote.registros.get(mes=7)
    assert r1.correo_solicitante == "docente.uno@example.test"
    assert r2.correo_solicitante == ""
    assert r3.correo_solicitante == ""
    assert "docente.uno@example.test" not in r1.concepto_resumen.casefold()
    assert "[reservado]" in r1.concepto_resumen
    assert "9999000000000000000001" not in r1.concepto_resumen
    assert "alias.prueba" not in r1.concepto_resumen

    # Planilla sin columna de correo: compatible y deduplica la misma huella_fila
    sin_correo = (
        "Fecha;Importe;Centro de costo;Observaciones\n"
        "2023-06-15;2000,00;Biblioteca;Sin correo válido\n"
        "2023-08-01;300,00;Biblioteca;Registro nuevo sin correo\n"
    )
    plan_sin = analizar_archivo(_csv(sin_correo, nombre="sin_correo.csv"))
    assert plan_sin["duplicadas"] == 1
    assert len(plan_sin["filas"]) == 1
    lote_sin = confirmar_lote(plan_sin, usuario)
    assert lote_sin.registros.get().correo_solicitante == ""

    # Alias alternativos aceptados
    con_alias = (
        "Fecha;Importe;Correo del solicitante\n"
        "2023-09-01;400,00;  OTRO@EXAMPLE.INVALID \n"
    )
    lote_alias = confirmar_lote(
        analizar_archivo(_csv(con_alias, nombre="alias_correo.csv")), usuario
    )
    assert lote_alias.registros.get().correo_solicitante == "otro@example.invalid"


@pytest.mark.django_db
def test_agrupacion_combinada_correos_ipc_fallback_nominal_filtros_y_no_fusion():
    admin = _crear_usuario("rep317_admin", ("gastos_lectura", "gestion_configuracion"))
    centro_a = CentroCosto.objects.create(codigo="CC-317A", nombre="Laboratorio Alfa", activo=True)
    centro_b = CentroCosto.objects.create(codigo="CC-317B", nombre="Taller Beta", activo=True)

    # Histórico (corte = 2024-01-15)
    lote = confirmar_lote(
        analizar_archivo(
            _csv(
                "Fecha;Importe;Centro de costo;Observaciones;Email\n"
                "2024-01-10;100,00;Laboratorio Alfa;Pedido hist 1;  Ana.Perez@Example.Test \n"
                "2024-01-15;50,00;Laboratorio Alfa;Pedido hist sin correo;\n"
            )
        ),
        admin,
    )
    # Registro histórico con correo inválido insertado directamente -> debe excluirse
    RegistroGastoHistorico.objects.create(
        lote=lote,
        huella_fila="c" * 64,
        fecha=date(2024, 1, 12),
        anio=2024,
        mes=1,
        importe_nominal=Decimal("25.00"),
        centro_costo=centro_a,
        centro_costo_origen="Laboratorio Alfa",
        concepto_resumen="Correo inválido directo",
        correo_solicitante="no-es-correo",
    )

    # Solicitante nativo 1: CuentaLocal en mayúsculas -> debe agruparse con histórico de ana.perez
    sol_ana = _crear_usuario(
        "sol317_ana",
        email="fallback_ignorado@example.test",
        email_local="ANA.PEREZ@EXAMPLE.TEST",
    )
    sol_ana.first_name = "Ana"
    sol_ana.last_name = "Pérez"
    sol_ana.save(update_fields=["first_name", "last_name"])
    _crear_solicitud(sol_ana, centro_a, date(2024, 2, 10), "200.00")
    # Solicitud rechazada -> excluida
    _crear_solicitud(
        sol_ana, centro_a, date(2024, 2, 12), "9999.00", estado=EstadoSolicitud.RECHAZADA
    )

    # Solicitante nativo 2: sin CuentaLocal (o email local vacío) -> fallback a solicitante__email
    sol_beto = _crear_usuario(
        "sol317_beto",
        email="  Beto.Ruiz@Example.Test  ",
        con_cuenta_local=False,
    )
    _crear_solicitud(sol_beto, centro_b, date(2024, 2, 15), "150.00")

    # Solicitante nativo 3: mismo nombre que Ana pero SIN correo -> NUNCA fusionar por nombre
    sol_homonimo = _crear_usuario(
        "sol317_homonimo",
        email="",
        con_cuenta_local=True,
        email_local="",
    )
    sol_homonimo.first_name = "Ana"
    sol_homonimo.last_name = "Pérez"
    sol_homonimo.save(update_fields=["first_name", "last_name"])
    _crear_solicitud(sol_homonimo, centro_a, date(2024, 2, 18), "75.00")

    # 1) Sin IPC -> fallback nominal
    rep_fall = contexto_reporte_historico({})
    assert rep_fall["moneda"] == "nominal"
    assert rep_fall["fallback_nominal"] is True
    assert rep_fall["cantidad"] == 6
    assert rep_fall["total"] == Decimal("600.00")
    assert rep_fall["cantidad_sin_correo"] == 3
    assert [f["etiqueta"] for f in rep_fall["correos"]] == [
        "ana.perez@example.test",
        "beto.ruiz@example.test",
    ]
    ana_nom, beto_nom = rep_fall["correos"]
    assert (ana_nom["cantidad"], ana_nom["cantidad_historico"], ana_nom["cantidad_sistema"]) == (
        2,
        1,
        1,
    )
    assert ana_nom["monto"] == Decimal("300.00")
    assert ana_nom["participacion"] == Decimal("33.3")
    assert ana_nom["participacion_monto"] == Decimal("50.0")
    assert (
        beto_nom["cantidad"],
        beto_nom["cantidad_historico"],
        beto_nom["cantidad_sistema"],
    ) == (1, 0, 1)
    assert beto_nom["monto"] == Decimal("150.00")
    assert beto_nom["participacion_monto"] == Decimal("25.0")

    # 2) Con IPC completo -> constante por defecto
    IndiceIPCMensual.objects.create(anio=2024, mes=1, indice_nivel=Decimal("50.0000"))
    IndiceIPCMensual.objects.create(anio=2024, mes=2, indice_nivel=Decimal("100.0000"))
    IndiceIPCMensual.objects.create(anio=2024, mes=3, indice_nivel=Decimal("200.0000"))

    rep_const = contexto_reporte_historico({})
    assert rep_const["moneda"] == "constante"
    assert rep_const["cantidad_sin_correo"] == 3
    # Enero x4: 100->400, 50->200, 25->100 (700) | Febrero x2: 200->400, 150->300, 75->150 (850)
    assert rep_const["total"] == Decimal("1550.00")
    ana_const, beto_const = rep_const["correos"]
    assert ana_const["etiqueta"] == "ana.perez@example.test"
    assert ana_const["monto"] == Decimal("800.00")
    assert (
        ana_const["cantidad"],
        ana_const["cantidad_historico"],
        ana_const["cantidad_sistema"],
    ) == (2, 1, 1)
    assert beto_const["etiqueta"] == "beto.ruiz@example.test"
    assert beto_const["monto"] == Decimal("300.00")

    # 3) Nominal explícito respeta nominal
    rep_nom = contexto_reporte_historico({"moneda": "nominal"})
    assert rep_nom["moneda"] == "nominal"
    assert rep_nom["correos"][0]["monto"] == Decimal("300.00")

    # 4) Filtros: centro y fuente
    rep_centro_b = contexto_reporte_historico({"centro": centro_b})
    assert [f["etiqueta"] for f in rep_centro_b["correos"]] == ["beto.ruiz@example.test"]
    assert rep_centro_b["cantidad_sin_correo"] == 0

    rep_solo_hist = contexto_reporte_historico({"fuente": "historico"})
    assert [f["etiqueta"] for f in rep_solo_hist["correos"]] == ["ana.perez@example.test"]
    assert rep_solo_hist["correos"][0]["cantidad_historico"] == 1
    assert rep_solo_hist["correos"][0]["cantidad_sistema"] == 0
    assert rep_solo_hist["cantidad_sin_correo"] == 2

    rep_solo_sist = contexto_reporte_historico({"fuente": "sistema"})
    assert {f["etiqueta"] for f in rep_solo_sist["correos"]} == {
        "ana.perez@example.test",
        "beto.ruiz@example.test",
    }
    assert rep_solo_sist["cantidad_sin_correo"] == 1


@pytest.mark.django_db(transaction=True)
def test_reporte_facturacion_normaliza_correos_sin_duplicados_ni_vacios():
    solicitante = _crear_usuario("fac317_sol", ("facturacion_solicitante",))
    actor = actor_para_usuario(solicitante)

    datos_base = {
        "presento_comprobante_pago": False,
        "nombre_solicitante": "Solicitante Sintético",
        "cuit_receptor": "20111111112",
        "nombre_receptor": "Cliente Sintético",
        "condicion_iva": CondicionIVA.CONSUMIDOR_FINAL,
        "email_envio_factura": "destino@example.test",
        "detalle_factura": "Servicio sintético 317",
        "importe_factura": Decimal("100.00"),
        "producto_servicio": ProductoServicio.ANALISIS,
        "centro_costo": "GISTAQ",
        "modalidad_cobro": ModalidadCobro.CUENTA_CORRIENTE,
    }
    fecha = datetime(2024, 5, 10, 15, 0, tzinfo=UTC)
    with patch("facturacion.workflow.timezone.now", return_value=fecha):
        s1 = presentar_solicitud_facturacion(
            actor=actor,
            datos=dict(datos_base, importe_factura=Decimal("100.00")),
            token_presentacion=emitir_token(actor),
        )
        s2 = presentar_solicitud_facturacion(
            actor=actor,
            datos=dict(datos_base, importe_factura=Decimal("200.00")),
            token_presentacion=emitir_token(actor),
        )
        s_espacios = presentar_solicitud_facturacion(
            actor=actor,
            datos=dict(datos_base, importe_factura=Decimal("50.00")),
            token_presentacion=emitir_token(actor),
        )
    SolicitudFacturacion.objects.filter(pk=s1.pk).update(
        correo_solicitante="  Equipo.Fac@Example.Test "
    )
    SolicitudFacturacion.objects.filter(pk=s2.pk).update(
        correo_solicitante="equipo.fac@example.test"
    )
    SolicitudFacturacion.objects.filter(pk=s_espacios.pk).update(correo_solicitante="   ")

    lote = LoteImportacionHistorica.objects.create(
        circuito="FACTURACION",
        nombre_archivo="fac317.csv",
        sha256_archivo="d" * 64,
        estado=LoteImportacionHistorica.Estado.ACTIVO,
        fecha_minima=date(2024, 5, 1),
        fecha_maxima=date(2024, 5, 2),
        filas_leidas=2,
        filas_importadas=2,
        filas_duplicadas=0,
        filas_error=0,
        importado_por=solicitante,
    )
    RegistroFacturacionHistorica.objects.create(
        lote=lote,
        huella_fila="e" * 64,
        fecha_presentacion=date(2024, 5, 1),
        importe_solicitado=Decimal("300.00"),
        centro_costo="GISTAQ",
        correo_solicitante="  EQUIPO.FAC@EXAMPLE.TEST ",
    )
    RegistroFacturacionHistorica.objects.create(
        lote=lote,
        huella_fila="f" * 64,
        fecha_presentacion=date(2024, 5, 2),
        importe_solicitado=Decimal("40.00"),
        centro_costo="GISTAQ",
        correo_solicitante="",
    )

    rep = reporte_facturacion(2024)
    assert len(rep["correos"]) == 1
    assert rep["correos"][0]["nombre"] == "equipo.fac@example.test"
    assert rep["correos"][0]["cantidad"] == 3
    assert rep["correos"][0]["solicitado"] == Decimal("600.00")


@pytest.mark.django_db
def test_seguridad_y_privacidad_coincidencia_correo_no_otorga_acceso_ajeno():
    titular_a = _crear_usuario("seg317_a", email_local="mismo.correo.hist@example.test")
    titular_b = _crear_usuario("seg317_b", email_local="otro.correo.seg@example.test")
    centro = CentroCosto.objects.create(codigo="CC-SEG317", nombre="Centro Seguridad", activo=True)

    # Histórico con el correo de titular_a y también con el correo de titular_b
    confirmar_lote(
        analizar_archivo(
            _csv(
                "Fecha;Importe;Centro de costo;Correo\n"
                "2023-04-01;100,00;Centro Seguridad;mismo.correo.hist@example.test\n"
                "2023-04-02;200,00;Centro Seguridad;otro.correo.seg@example.test\n"
            )
        ),
        titular_a,
    )
    solicitud_a = _crear_solicitud(titular_a, centro, date(2024, 5, 10), "500.00")

    # Sin gastos.consultar_todas: 403 incluso si su correo aparece en históricos
    cliente_a = Client()
    cliente_a.force_login(titular_a)
    assert cliente_a.get(reverse("gestion:reporte_historico")).status_code == 403

    # Coincidencia de correo histórico/local no concede acceso a trámites ni documentos ajenos
    cliente_b = Client()
    cliente_b.force_login(titular_b)
    assert cliente_b.get(reverse("gestion:reporte_historico")).status_code == 403
    assert cliente_b.get(reverse("gastos:detalle", args=[solicitud_a.pk])).status_code in {403, 404}
    assert (
        cliente_b.get(reverse("gastos:documentos", args=[solicitud_a.pk])).status_code
        in {403, 404}
    )
    assert (
        cliente_b.post(reverse("gastos:documentos_zip", args=[solicitud_a.pk])).status_code
        in {403, 404}
    )
    lista_b = cliente_b.get(reverse("gastos:lista"))
    assert lista_b.status_code == 200
    assert f"#{solicitud_a.pk}" not in lista_b.content.decode("utf-8")


@pytest.mark.django_db(transaction=True)
def test_browser_ranking_correos_normalizado_escritorio_movil_teclado_y_sin_js(live_server):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    from tests.test_ola2c_a_browser import (
        _cookie_sesion,
        _crear_contexto,
        _lanzar_navegador,
    )

    correo_largo = (
        "departamento.investigacion.administracion.cooperadora.largo.sintetico@example.test"
    )
    lector = _crear_usuario("e2e317_lector", ("gastos_lectura",))
    sol_largo = _crear_usuario("e2e317_largo", email_local=correo_largo.upper())
    centro = CentroCosto.objects.create(codigo="CC-E2E317", nombre="Centro Visual 317", activo=True)

    confirmar_lote(
        analizar_archivo(
            _csv(
                "Fecha;Importe;Centro de costo;Correo\n"
                f"2024-01-10;300,00;Centro Visual 317;  {correo_largo}  \n"
                "2024-01-15;100,00;Centro Visual 317;\n"
            )
        ),
        lector,
    )
    _crear_solicitud(sol_largo, centro, date(2024, 2, 10), "200.00")
    IndiceIPCMensual.objects.create(anio=2024, mes=1, indice_nivel=Decimal("100.0000"))
    IndiceIPCMensual.objects.create(anio=2024, mes=2, indice_nivel=Decimal("100.0000"))

    sesion = _cookie_sesion(lector)
    url = live_server.url + reverse("gestion:reporte_historico")

    with sync_playwright() as playwright:
        browser = _lanzar_navegador(playwright)
        try:
            for ancho, alto in ((1280, 800), (390, 844)):
                contexto = _crear_contexto(
                    browser, live_server, sesion, width=ancho, height=alto, color_scheme="light"
                )
                try:
                    page = contexto.new_page()
                    errores = []
                    page.on("pageerror", lambda err, lista=errores: lista.append(err))
                    resp = page.goto(url)
                    assert resp and resp.status == 200
                    assert page.evaluate(SIN_DESBORDE), ancho

                    tarjeta = page.locator(".hist-correos-card")
                    assert tarjeta.is_visible()
                    assert correo_largo in tarjeta.inner_text()
                    assert "1 hist. · 1 sist." in tarjeta.inner_text()
                    nota = page.locator("#historico-sin-correo")
                    assert nota.is_visible()
                    assert "1 solicitud del período no registra correo válido" in nota.inner_text()

                    resumen = tarjeta.locator("details.hist-card-details > summary")
                    if ancho == 1280:
                        resumen.focus()
                        page.keyboard.press("Enter")
                    else:
                        resumen.click()
                    tabla = tarjeta.locator("table.hist-correos-table")
                    assert tabla.is_visible()
                    assert correo_largo in tabla.inner_text()
                    assert page.evaluate(SIN_DESBORDE), (ancho, "tabla_abierta")
                    assert errores == []
                finally:
                    contexto.close()

            # Verificación sin JavaScript en móvil 390x844
            contexto_nojs = _crear_contexto(
                browser,
                live_server,
                sesion,
                width=390,
                height=844,
                color_scheme="light",
                java_script_enabled=False,
            )
            try:
                page = contexto_nojs.new_page()
                resp = page.goto(url)
                assert resp and resp.status == 200
                assert page.evaluate(SIN_DESBORDE)
                tarjeta = page.locator(".hist-correos-card")
                assert tarjeta.is_visible()
                assert correo_largo in tarjeta.inner_text()
                tarjeta.locator("details.hist-card-details > summary").click()
                assert tarjeta.locator("table.hist-correos-table").is_visible()
                assert page.evaluate(SIN_DESBORDE)

                page.get_by_role("link", name="Pesos nominales").click()
                page.wait_for_load_state("domcontentloaded")
                assert "moneda=nominal" in page.url
                assert page.locator(".hist-correos-card").is_visible()
                assert page.evaluate(SIN_DESBORDE)
            finally:
                contexto_nojs.close()
        finally:
            browser.close()
