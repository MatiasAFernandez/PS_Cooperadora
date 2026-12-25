"""Comportamiento PostgreSQL, HTTP y formatos de importación de la Ola 3."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from io import BytesIO
from threading import Barrier
from zipfile import ZipFile

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.models import DecimalField, Value
from django.db.models.functions import Cast
from django.test import Client
from django.urls import reverse
from openpyxl import Workbook

from comunes.models import TramiteBase
from gastos import planillas_historicas
from gastos.importacion_historica import (
    analizar_archivo,
    cambiar_estado_lote,
    confirmar_lote,
    contexto_previa,
)
from gastos.models import CentroCosto, EstadoSolicitud, PagoExterno, SolicitudGasto
from gastos.models_historicos import (
    IndiceIPCMensual,
    LoteImportacionHistorica,
    RegistroGastoHistorico,
)
from gastos.reportes_historicos import contexto_reporte_historico
from gestion import previa_historica
from tests.soporte_gastos import crear_gasto_sintetico
from tests.soporte_identidad import asegurar_cuenta_local

pytestmark = pytest.mark.django_db


def _usuario(nombre, *grupos):
    usuario = get_user_model().objects.create_user(username=nombre, email=f"{nombre}@example.test")
    asegurar_cuenta_local(usuario)
    usuario.groups.set([Group.objects.get_or_create(name=grupo)[0] for grupo in grupos])
    return usuario


def _csv(contenido, *, nombre="historico.csv", encoding="utf-8"):
    return SimpleUploadedFile(nombre, contenido.encode(encoding), content_type="text/csv")


def test_previa_csv_y_confirmacion_aislada():
    usuario = _usuario("administracion")
    centro = CentroCosto.objects.get_or_create(
        codigo="lab-fisica", defaults={"nombre": "Lab Física"}
    )
    centro = centro[0]
    contenido = (
        "Marca temporal;Monto;Área;Observaciones;Estado;CBU;Alias;Correo\n"
        '05/01/2019 13:14:15;"$ 125.000,50";Laboratorio Física;Reparación;Registrada;'
        "9999000000000000000001;alias.ficticio;otra.cuenta@example.test\n"
        "2020-02-01;30.25;Área cerrada;CBU: 9999000000000000000001 alias: alias.ficticio "
        "otra.cuenta@example.test y otra.cuenta.alias;;ignored;otra.cuenta.alias;ignored\n"
        '2019-01-05;"125000,50";Lab Fisica;Reparacion;Otro estado\n'
        "2021-01-02;1;Biblioteca;Insumos\n"
        "2021-02-30;6;Biblioteca;Fecha inválida\n"
        "2022-01-03;NaN;Biblioteca;Importe inválido\n"
    )
    plan = analizar_archivo(_csv(contenido, encoding="utf-8-sig"))
    previa = contexto_previa(plan)
    assert (previa["leidas"], previa["validas"], previa["duplicadas"], previa["con_error"]) == (
        6,
        3,
        1,
        2,
    )
    assert previa["anios"] == [2019, 2020, 2021]
    assert previa["sin_asignar"][0] == ("Área cerrada", 1)
    assert "otra.cuenta@example.test" not in str(previa)
    for fila in plan["filas"]:
        assert "otra.cuenta@example.test" not in fila["concepto"]
        assert "otra.cuenta@example.test" not in fila["centro"]
        assert "otra.cuenta@example.test" not in fila["estado"]
    assert "alias.ficticio" not in str(plan)
    assert "otra.cuenta.alias" not in str(plan)
    assert not LoteImportacionHistorica.objects.exists()
    operativos = (SolicitudGasto, PagoExterno, TramiteBase, get_user_model())
    antes = [modelo.objects.count() for modelo in operativos]

    lote = confirmar_lote(plan, usuario)
    assert lote.fecha_minima == date(2019, 1, 5)
    assert lote.fecha_maxima == date(2021, 1, 2)
    assert lote.importado_por == usuario
    assert lote.registros.get(anio=2019).centro_costo == centro
    assert lote.registros.get(anio=2019).importe_nominal == Decimal("125000.50")
    assert lote.registros.get(anio=2019).correo_solicitante == "otra.cuenta@example.test"
    assert lote.registros.get(anio=2020).centro_costo is None
    assert lote.registros.get(anio=2020).centro_costo_origen == "Área cerrada"
    assert lote.registros.get(anio=2020).correo_solicitante == ""
    assert "[reservado]" in lote.registros.get(anio=2020).concepto_resumen
    assert [modelo.objects.count() for modelo in operativos] == antes
    assert analizar_archivo(_csv(contenido, encoding="utf-8-sig"))["duplicadas"] == 4


@pytest.mark.parametrize("importe", ["-1", "0", "Infinity", "NaN", "1.2.3", "1,001", "10000000000"])
def test_importes_invalidos(importe):
    previa = analizar_archivo(_csv(f"Fecha;Importe\n2019-05-01;{importe}\n"))
    assert not previa["filas"]
    assert previa["con_error"] == 1


def test_xlsx_varias_hojas_y_deduplicacion_en_formatos_distintos():
    usuario = _usuario("xlsx")
    libro = Workbook()
    libro.active.append(["Fecha", "Monto", "Área", "Concepto"])
    libro.active.append([datetime(2018, 6, 8, 14), 1234.5, "Centro sin catálogo", "Mantenimiento"])
    hoja = libro.create_sheet("2021")
    hoja.append(["Fecha", "Importe"])
    hoja.append([date(2021, 1, 2), 100])
    archivo = BytesIO()
    libro.save(archivo)
    libro.close()
    lote = confirmar_lote(
        analizar_archivo(SimpleUploadedFile("archivo.xlsx", archivo.getvalue())),
        usuario,
    )
    assert set(lote.registros.values_list("anio", flat=True)) == {2018, 2021}
    duplicado = analizar_archivo(
        _csv(
            "Fecha;Importe;Área;Concepto\n8/6/2018;1234,50;Centro sin catálogo;Mantenimiento\n",
            encoding="latin-1",
        )
    )
    assert duplicado["duplicadas"] == 1
    assert duplicado["filas"] == []


def test_archivos_invalidos_y_limites(monkeypatch):
    with pytest.raises(ValidationError, match="dañado"):
        analizar_archivo(SimpleUploadedFile("archivo.xlsx", b"no es xlsx"))
    with pytest.raises(ValidationError, match="encabezados"):
        analizar_archivo(_csv("fecha,monto,importe\n2019-11-09,1000,1000\n"))
    libro = Workbook()
    libro.active.append(["Fecha", "Importe"])
    libro.active.append([date(2024, 1, 1), 1])
    bytes_xlsx = BytesIO()
    libro.save(bytes_xlsx)
    libro.close()
    monkeypatch.setattr(planillas_historicas, "MAX_XLSX_EXPANDIDO", 10)
    with pytest.raises(ValidationError, match="tamaño interno"):
        analizar_archivo(SimpleUploadedFile("archivo.xlsx", bytes_xlsx.getvalue()))
    monkeypatch.setattr(planillas_historicas, "MAX_COLUMNAS", 2)
    with pytest.raises(ValidationError, match="columnas"):
        analizar_archivo(_csv("fecha,importe,concepto\n2019-01-01,1,Prueba\n"))


def test_xlsx_con_una_hoja_danada_devuelve_error_de_archivo():
    original, truncado = BytesIO(), BytesIO()
    libro = Workbook()
    libro.active.append(["Fecha", "Importe"])
    libro.active.append([date(2024, 1, 1), 1])
    libro.save(original)
    libro.close()
    with ZipFile(original) as entrada, ZipFile(truncado, "w") as salida:
        for nombre in entrada.namelist():
            datos = entrada.read(nombre)
            if nombre == "xl/worksheets/sheet1.xml":
                datos = datos.removesuffix(b"</worksheet>")
            salida.writestr(nombre, datos)
    with pytest.raises(ValidationError, match="dañado"):
        analizar_archivo(SimpleUploadedFile("truncado.xlsx", truncado.getvalue()))


def test_texto_largo_descarta_el_token_partido_y_preserva_el_concepto():
    libro = Workbook()
    libro.active.append(["Fecha", "Importe", "Concepto"])
    libro.active.append([date(2024, 1, 1), 1, "Material sintético " + "x" * 30000])
    archivo = BytesIO()
    libro.save(archivo)
    libro.close()
    plan = analizar_archivo(SimpleUploadedFile("archivo.xlsx", archivo.getvalue()))
    assert plan["filas"][0]["concepto"] == "Material sintético"


def test_un_centro_personalizado_no_se_deduplica_con_un_sinonimo_oficial():
    usuario = _usuario("centros_distintos")
    cisco, _ = CentroCosto.objects.get_or_create(codigo="cisco", defaults={"nombre": "CISCO"})
    redes = CentroCosto.objects.create(codigo="redes-propias", nombre="Redes")
    plan = analizar_archivo(
        _csv(
            "Fecha,Importe,Centro de costo,Concepto\n"
            "2020-01-01,120,Redes,Insumo sintético\n2020-01-01,120,CISCO,Insumo sintético\n",
        )
    )
    lote = confirmar_lote(plan, usuario)
    assert lote.filas_duplicadas == 0
    assert set(lote.registros.values_list("centro_costo_id", flat=True)) == {cisco.pk, redes.pk}


def test_anular_reactivar_y_conflicto_de_reimportacion():
    usuario = _usuario("reimportacion")
    contenido = "Fecha,Importe\n2021-01-02,20\n"
    lote = confirmar_lote(analizar_archivo(_csv(contenido)), usuario)
    assert cambiar_estado_lote(lote.pk, activar=False, usuario=usuario)
    assert not cambiar_estado_lote(lote.pk, activar=False, usuario=usuario)
    assert not contexto_reporte_historico({})["cantidad"]
    otro = confirmar_lote(analizar_archivo(_csv(contenido)), usuario)
    with pytest.raises(ValidationError, match="superpone"):
        cambiar_estado_lote(lote.pk, activar=True, usuario=usuario)
    assert cambiar_estado_lote(otro.pk, activar=False, usuario=usuario)
    assert cambiar_estado_lote(lote.pk, activar=True, usuario=usuario)
    lote.refresh_from_db()
    assert lote.anulado_por == lote.reactivado_por == usuario
    assert lote.anulado_en <= lote.reactivado_en
    assert contexto_reporte_historico({})["cantidad"] == 1


@pytest.mark.django_db(transaction=True)
def test_confirmaciones_concurrentes_no_duplican_huellas():
    usuario = _usuario("concurrencia")
    planes = [
        analizar_archivo(_csv("Fecha,Importe\n2021-01-02,20\n")),
        analizar_archivo(_csv("Fecha;Importe\n02/01/2021;20,00\n")),
    ]
    barrera = Barrier(2)

    def confirmar(plan):
        close_old_connections()
        try:
            barrera.wait(timeout=10)
            return confirmar_lote(plan, usuario)
        except ValidationError:
            return None
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as hilos:
        lotes = list(hilos.map(confirmar, planes))
    assert sum(lote is not None for lote in lotes) == 1
    assert RegistroGastoHistorico.objects.count() == 1


@pytest.mark.parametrize("modelo", ["ipc", "registro"])
def test_constraints_postgresql_rechazan_nan(modelo):
    nan_en_sql = Cast(Value("NaN"), DecimalField(max_digits=14, decimal_places=4))
    with pytest.raises(IntegrityError), transaction.atomic():
        if modelo == "ipc":
            indice = IndiceIPCMensual.objects.create(anio=2024, mes=1, indice_nivel=Decimal("1"))
            IndiceIPCMensual.objects.filter(pk=indice.pk).update(indice_nivel=nan_en_sql)
        else:
            usuario = _usuario("constraint")
            lote = confirmar_lote(analizar_archivo(_csv("Fecha,Importe\n2021-01-02,20\n")), usuario)
            lote.registros.update(importe_nominal=nan_en_sql)


def test_reporte_corte_local_combinado_ipc_y_filtros():
    usuario = _usuario("evolucion")
    centro, _ = CentroCosto.objects.get_or_create(
        codigo="biblioteca",
        defaults={"nombre": "Biblioteca"},
    )
    lote = confirmar_lote(
        analizar_archivo(
            _csv(
                "Fecha,Importe,Centro de costo\n2020-03-05,100,Biblioteca\n"
                "2024-01-10,100,Biblioteca\n",
            )
        ),
        usuario,
    )
    datos = (
        (datetime(2024, 1, 10, 1, tzinfo=UTC), 98),
        (datetime(2024, 1, 11, 2, 59, tzinfo=UTC), 99),
        (datetime(2024, 1, 11, 3, tzinfo=UTC), 100),
        (datetime(2024, 2, 15, 12, tzinfo=UTC), 200),
    )
    for fecha, monto in datos:
        gasto = crear_gasto_sintetico(solicitante=usuario, monto_estimado=monto)
        SolicitudGasto.objects.filter(pk=gasto.pk).update(fecha_creacion=fecha)
    PagoExterno.objects.create(
        solicitud=gasto,
        fecha_pago=date(2024, 2, 16),
        importe=Decimal("200.00"),
        moneda="ARS",
        referencia_externa="pago-sintetico",
        referencia_documental="doc-sintetico",
        huella_idempotencia="pago-sintetico",
        monto_bruto=Decimal("200.00"),
        monto_retencion_atp=Decimal("0.00"),
    )
    nominal = contexto_reporte_historico({"excluir": [2020]})
    assert nominal["corte"] == date(2024, 1, 10)
    assert nominal["cantidad"] == 3
    assert nominal["total"] == Decimal("400")
    assert nominal["promedio"] == Decimal("200")
    assert nominal["faltantes"] == [date(2024, 1, 1), date(2024, 2, 1)]
    assert nominal["centros"][0]["participacion"] == Decimal("66.7")
    incompleto = contexto_reporte_historico({"excluir": [2020], "moneda": "constante"})
    assert incompleto["cantidad"] == nominal["cantidad"]
    assert incompleto["moneda"] == "nominal"
    assert incompleto["moneda_solicitada"] == "constante"
    assert incompleto["fallback_nominal"] is True
    assert incompleto["disponible"] is True
    assert incompleto["total"] == nominal["total"]
    assert incompleto["promedio"] == nominal["promedio"]
    assert incompleto["referencias"] == []
    assert incompleto["centros"] == nominal["centros"]

    for mes, nivel in ((1, 50), (2, 100), (3, 200)):
        IndiceIPCMensual.objects.create(anio=2024, mes=mes, indice_nivel=nivel)
    constante = contexto_reporte_historico({"anio_desde": 2024, "moneda": "constante"})
    assert constante["base"] == date(2024, 3, 1)
    assert constante["total"] == Decimal("1200")
    assert constante["referencias"] == [(3, 1800), (6, 3600), (12, 7200)]
    assert constante["centros"][0]["participacion"] == nominal["centros"][0]["participacion"]
    assert contexto_reporte_historico({"centro": centro, "anio_desde": 2024})["cantidad"] == 1
    assert contexto_reporte_historico({"fuente": "sistema"})["cantidad"] == 4
    assert contexto_reporte_historico({"fuente": "historico"})["cantidad"] == 2
    cambiar_estado_lote(lote.pk, activar=False, usuario=usuario)
    assert contexto_reporte_historico({})["cantidad"] == 4


@pytest.fixture
def entorno_historicos(monkeypatch, tmp_path):
    monkeypatch.setattr(previa_historica, "_storage", lambda: FileSystemStorage(location=tmp_path))
    return reverse("gestion:configuracion_historicos"), reverse("gestion:reporte_historico")


def test_permisos_y_csrf(entorno_historicos):
    gestion, reporte = entorno_historicos
    user = _usuario("solo_reportes", "gastos_lectura")
    admin = _usuario("solo_gestion", "gestion_configuracion")
    cliente = Client(enforce_csrf_checks=True)
    cliente.force_login(user)
    resultado = cliente.get(reporte)
    assert resultado.status_code == 200
    assert b"Hist\xc3\xb3ricos e IPC" not in resultado.content
    assert "private" in resultado["Cache-Control"] and "no-store" in resultado["Cache-Control"]
    assert cliente.get(gestion).status_code == 403
    cliente.force_login(admin)
    resultado = cliente.get(gestion)
    assert resultado.status_code == 200
    assert "private" in resultado["Cache-Control"] and "no-store" in resultado["Cache-Control"]
    assert cliente.get(reporte).status_code == 403
    assert cliente.post(gestion, {"accion": "previsualizar"}).status_code == 403
    token = cliente.cookies["csrftoken"].value
    cliente.force_login(user)
    assert cliente.post(gestion, {"accion": "confirmar"}, HTTP_X_CSRFTOKEN=token).status_code == 403


def test_previa_no_se_transfiere_a_otra_sesion_y_confirmacion_http(entorno_historicos):
    gestion, reporte = entorno_historicos
    admin = _usuario("admin_combinado", "gestion_configuracion", "gastos_lectura")
    cliente = Client()
    cliente.force_login(admin)
    archivo = _csv("Fecha,Importe\n2021-01-02,20\n")
    previa = cliente.post(gestion, {"accion": "previsualizar", "archivo": archivo})
    assert previa.status_code == 200
    token = previa.context["token"]
    assert token and not LoteImportacionHistorica.objects.exists()
    otro = Client()
    otro.force_login(admin)
    assert otro.post(gestion, {"accion": "confirmar", "token": token}).status_code == 400
    assert cliente.post(gestion, {"accion": "confirmar", "token": token}).status_code == 302
    lote = LoteImportacionHistorica.objects.get()
    assert (
        cliente.get(reporte, {"anio_desde": 2020, "excluir": [2021]}).context["reporte"]["cantidad"]
        == 0
    )
    assert cliente.get(reporte, {"anio_desde": 2022, "anio_hasta": 2021}).status_code == 400
    estado = reverse("gestion:estado_lote_historico", args=[lote.pk])
    assert cliente.get(estado).status_code == 405
    assert cliente.post(estado, {"accion": "anular"}).status_code == 302
    lote.refresh_from_db()
    assert lote.estado == LoteImportacionHistorica.Estado.ANULADO
    assert cliente.post(gestion, {"accion": "confirmar", "token": token}).status_code == 400


def test_ipc_csv_y_manual_y_rechazo_atomico(entorno_historicos):
    gestion, _ = entorno_historicos
    admin = _usuario("ipc_admin", "gestion_configuracion")
    cliente = Client()
    cliente.force_login(admin)
    respuesta = cliente.post(
        gestion,
        {
            "accion": "ipc_csv",
            "serie-fuente": "Serie sintética",
            "serie-archivo": _csv("periodo;indice_nivel\n2024-01;100,0010\n2024-02;102,5\n"),
        },
    )
    assert respuesta.status_code == 302
    indice = IndiceIPCMensual.objects.get(anio=2024, mes=1)
    assert indice.indice_nivel == Decimal("100.0010")
    assert indice.actualizado_por == admin
    assert cliente.get(gestion, {"ipc": indice.pk}).context["mes_form"]["anio"].value() == 2024
    assert (
        cliente.post(
            gestion,
            {
                "accion": "ipc_mes",
                "mes-anio": 2024,
                "mes-mes": 1,
                "mes-indice_nivel": "101,1250",
                "mes-variacion_mensual_pct": "1,25",
                "mes-fuente": "Edición sintética",
            },
        ).status_code
        == 302
    )
    assert (
        cliente.post(
            gestion,
            {
                "accion": "ipc_csv",
                "serie-fuente": "No se guarda",
                "serie-archivo": _csv("anio,mes,indice_nivel\n2024,1,100\n2024,3,0\n"),
            },
        ).status_code
        == 400
    )
    indice.refresh_from_db()
    assert indice.indice_nivel == Decimal("101.1250")
    assert indice.variacion_mensual_pct == Decimal("1.2500")
    assert indice.fuente == "Edición sintética"
    assert IndiceIPCMensual.objects.count() == 2


def test_csv_indec_importa_solo_el_nivel_general_nacional(entorno_historicos):
    gestion, _ = entorno_historicos
    cliente = Client()
    cliente.force_login(_usuario("ipc_oficial", "gestion_configuracion"))
    resultado = cliente.post(
        gestion,
        {
            "accion": "ipc_csv",
            "serie-archivo": _csv(
                "Codigo;Descripcion;Clasificador;Periodo;Indice_IPC;v_m_IPC;v_i_a_IPC;Region\n"
                "0;NIVEL GENERAL;Nivel general;202401;111,4321;NA;NA;Nacional\n"
                "0;NIVEL GENERAL;Nivel general;202401;222,1000;NA;NA;GBA\n"
                "01;Alimentos;División;202401;333,2000;NA;NA;Nacional\n"
                "0;NIVEL GENERAL;Nivel general;202402;120,21;7,88;NA;Nacional\n",
                encoding="latin-1",
            ),
        },
    )
    assert resultado.status_code == 302
    assert resultado.url.endswith("?vista=ipc")
    assert set(
        IndiceIPCMensual.objects.values_list("mes", "indice_nivel", "variacion_mensual_pct")
    ) == {
        (1, Decimal("111.4321"), None),
        (2, Decimal("120.21"), Decimal("7.8800")),
    }
    assert IndiceIPCMensual.objects.get(mes=1).fuente.startswith("INDEC")


def test_edicion_ipc_conserva_el_periodo_seleccionado(entorno_historicos):
    gestion, _ = entorno_historicos
    cliente = Client()
    cliente.force_login(_usuario("edicion_periodo", "gestion_configuracion"))
    indice = IndiceIPCMensual.objects.create(anio=2024, mes=1, indice_nivel=120)
    resultado = cliente.post(
        gestion,
        {
            "accion": "ipc_mes",
            "indice_id": indice.pk,
            "mes-anio": 2025,
            "mes-mes": 8,
            "mes-indice_nivel": "121,5",
            "mes-fuente": "Edición de prueba",
        },
    )
    assert resultado.status_code == 302
    indice.refresh_from_db()
    assert (indice.anio, indice.mes, indice.indice_nivel) == (2024, 1, Decimal("121.5"))
    assert IndiceIPCMensual.objects.count() == 1


def test_importes_ajustados_grandes_conservan_centavos_y_renderizan(entorno_historicos):
    _, url = entorno_historicos
    usuario = _usuario("indice_extremo", "gastos_lectura")
    filas = "".join(f"2024-01-15,9999999999.99,Concepto {n}\n" for n in range(9))
    confirmar_lote(analizar_archivo(_csv(f"Fecha,Importe,Concepto\n{filas}")), usuario)
    IndiceIPCMensual.objects.create(anio=2024, mes=1, indice_nivel=Decimal("0.0001"))
    IndiceIPCMensual.objects.create(anio=2024, mes=2, indice_nivel=Decimal("9999999999.9999"))
    cliente = Client()
    cliente.force_login(usuario)
    respuesta = cliente.get(url)
    assert respuesta.status_code == 200
    assert respuesta.context["reporte"]["referencias"][-1] == (
        12,
        Decimal("107999999999890920000000001.08"),
    )
    assert b"$ 107.999.999.999.890.920.000.000.001,08" in respuesta.content


def test_ipc_manual_encadena_porcentaje_mensual_y_valida_mes_previo(entorno_historicos):
    gestion, _ = entorno_historicos
    cliente = Client()
    cliente.force_login(_usuario("ipc_pct", "gestion_configuracion"))
    # Sin mes previo, cargar solo % rechaza con 400
    sin_base = cliente.post(
        gestion,
        {
            "accion": "ipc_mes",
            "mes-anio": 2024,
            "mes-mes": 5,
            "mes-variacion_mensual_pct": "2,5",
        },
    )
    assert sin_base.status_code == 400
    assert IndiceIPCMensual.objects.count() == 0

    # Con mes anterior existente, encadena automáticamente el nivel del índice
    IndiceIPCMensual.objects.create(anio=2024, mes=4, indice_nivel=Decimal("1000.0000"))
    get_agregar = cliente.get(gestion, {"vista": "ipc", "ipc_accion": "agregar"})
    assert get_agregar.status_code == 200
    assert get_agregar.context["mes_form"].initial["anio"] == 2024
    assert get_agregar.context["mes_form"].initial["mes"] == 5

    ok = cliente.post(
        gestion,
        {
            "accion": "ipc_mes",
            "mes-anio": 2024,
            "mes-mes": 5,
            "mes-variacion_mensual_pct": "2,5",
        },
    )
    assert ok.status_code == 302
    mayo = IndiceIPCMensual.objects.get(anio=2024, mes=5)
    assert mayo.indice_nivel == Decimal("1025.0000")
    assert mayo.variacion_mensual_pct == Decimal("2.5000")

    # CSV propio solo con variación mensual encadena meses consecutivos
    csv_pct = cliente.post(
        gestion,
        {
            "accion": "ipc_csv",
            "serie-archivo": _csv("periodo,variacion_mensual_pct\n2024-06,2\n2024-07,1.5\n"),
        },
    )
    assert csv_pct.status_code == 302
    assert IndiceIPCMensual.objects.get(anio=2024, mes=6).indice_nivel == Decimal("1045.5000")
    assert IndiceIPCMensual.objects.get(anio=2024, mes=7).indice_nivel == Decimal("1061.1825")

    # DM-1: Al editar solo %, reencadena indice_nivel sin dejar el viejo
    editar_pct = cliente.post(
        gestion,
        {
            "accion": "ipc_mes",
            "indice_id": mayo.pk,
            "mes-variacion_mensual_pct": "3,5",
            "mes-indice_nivel": "1025,0000",
            "mes-fuente": mayo.fuente,
        },
    )
    assert editar_pct.status_code == 302
    mayo.refresh_from_db()
    assert mayo.variacion_mensual_pct == Decimal("3.5000")
    assert mayo.indice_nivel == Decimal("1035.0000")

    # DM-1 simétrico: Al editar solo indice_nivel, recalcula variacion_mensual_pct
    editar_nivel = cliente.post(
        gestion,
        {
            "accion": "ipc_mes",
            "indice_id": mayo.pk,
            "mes-variacion_mensual_pct": "3,5000",
            "mes-indice_nivel": "1050,0000",
            "mes-fuente": mayo.fuente,
        },
    )
    assert editar_nivel.status_code == 302
    mayo.refresh_from_db()
    assert mayo.indice_nivel == Decimal("1050.0000")
    assert mayo.variacion_mensual_pct == Decimal("5.0000")


def test_ipc_variacion_derivada_en_cotas_no_desborda_ni_genera_menos_100(entorno_historicos):
    gestion, _ = entorno_historicos
    cliente = Client()
    cliente.force_login(_usuario("ipc_cotas", "gestion_configuracion"))
    IndiceIPCMensual.objects.create(anio=2024, mes=1, indice_nivel=Decimal("10.0000"))
    # Cota superior: variación cruda 9999.999 % -> 10000.00 % (fuera de rango -> None, sin 500)
    sup = cliente.post(
        gestion,
        {
            "accion": "ipc_mes",
            "mes-anio": 2024,
            "mes-mes": 2,
            "mes-indice_nivel": "1009,9999",
        },
    )
    assert sup.status_code == 302
    feb = IndiceIPCMensual.objects.get(anio=2024, mes=2)
    assert feb.indice_nivel == Decimal("1009.9999")
    assert feb.variacion_mensual_pct is None

    # Cota inferior: variación cruda -99.999 % -> redondea a -100.00 % (inválido -> None)
    IndiceIPCMensual.objects.create(anio=2024, mes=3, indice_nivel=Decimal("10000.0000"))
    inf = cliente.post(
        gestion,
        {
            "accion": "ipc_mes",
            "mes-anio": 2024,
            "mes-mes": 4,
            "mes-indice_nivel": "0,0100",
        },
    )
    assert inf.status_code == 302
    abr = IndiceIPCMensual.objects.get(anio=2024, mes=4)
    assert abr.indice_nivel == Decimal("0.0100")
    assert abr.variacion_mensual_pct is None


def test_puente_reporte_gastos_y_navegacion_activa(entorno_historicos):
    gestion, reporte = entorno_historicos
    usuario = _usuario("nav_ola3", "gestion_configuracion", "gastos_lectura")
    confirmar_lote(
        analizar_archivo(_csv("Fecha,Importe,Concepto\n2021-04-10,500,Insumo sintético\n")),
        usuario,
    )
    cliente = Client()
    cliente.force_login(usuario)

    resp_ej = cliente.get(reverse("gestion:reporte_gastos"))
    assert resp_ej.status_code == 200
    assert resp_ej.context["historicos_resumen"]["registros"] == 1
    assert b"Ver hist\xc3\xb3rico y evoluci\xc3\xb3n" in resp_ej.content

    resp_hist = cliente.get(reporte)
    assert resp_hist.status_code == 200
    html_hist = resp_hist.content.decode("utf-8")
    assert 'title="Reportes" aria-current="page"' in html_hist
    assert resp_hist.context["reporte"]["cantidad_historico"] == 1
    assert resp_hist.context["reporte"]["cantidad_sistema"] == 0

    resp_cfg = cliente.get(gestion)
    assert resp_cfg.status_code == 200
    html_cfg = resp_cfg.content.decode("utf-8")
    assert 'title="Configuración" aria-current="page"' in html_cfg


def test_reglas_presupuestarias_calendario_default_ipc_ranking_y_serie_viva(entorno_historicos):
    _, url_reporte = entorno_historicos
    usuario = _usuario("tesoreria_ola3", "gastos_lectura")
    lab = CentroCosto.objects.get_or_create(
        codigo="lab-fisica", defaults={"nombre": "Lab Física"}
    )[0]
    bib = CentroCosto.objects.get_or_create(
        codigo="biblioteca", defaults={"nombre": "Biblioteca"}
    )[0]
    # Cobertura completa 01/2023..12/2024 (24 meses calendario):
    # - Biblioteca hace 3 pedidos chicos ($ 100 c/u = $ 300)
    # - Lab Física pide solo 1 vez por año ($ 1.000 en 06/2023 y $ 1.000 en 06/2024 = $ 2.000)
    confirmar_lote(
        analizar_archivo(
            _csv(
                "Fecha,Importe,Centro de costo,Concepto\n"
                "2023-01-10,100,Biblioteca,Resma 1\n"
                "2023-06-15,1000,Lab Física,Equipo 2023\n"
                "2024-06-15,1000,Lab Física,Equipo 2024\n"
                "2024-08-10,100,Biblioteca,Resma 2\n"
                "2024-12-20,100,Biblioteca,Resma 3\n"
            )
        ),
        usuario,
    )
    # Solicitudes en el sistema en 2025: una RECHAZADA (se excluye) y una pagada por monto_bruto=140
    rechazada = crear_gasto_sintetico(
        solicitante=usuario,
        monto_estimado=Decimal("99999.00"),
        estado=EstadoSolicitud.RECHAZADA,
    )
    SolicitudGasto.objects.filter(pk=rechazada.pk).update(
        fecha_creacion=datetime(2025, 3, 10, 12, tzinfo=UTC)
    )
    pagada = crear_gasto_sintetico(
        solicitante=usuario,
        monto_estimado=Decimal("100.00"),
        estado=EstadoSolicitud.ACEPTADA,
        centro_costo=bib,
    )
    SolicitudGasto.objects.filter(pk=pagada.pk).update(
        fecha_creacion=datetime(2025, 4, 10, 12, tzinfo=UTC)
    )
    PagoExterno.objects.create(
        solicitud=pagada,
        fecha_pago=date(2025, 4, 12),
        importe=Decimal("120.00"),
        moneda="ARS",
        referencia_externa="pago-bruto-real",
        referencia_documental="doc-bruto-real",
        huella_idempotencia="pago-bruto-real",
        monto_bruto=Decimal("140.00"),
        monto_retencion_atp=Decimal("20.00"),
    )

    # Sin IPC completo: abre en nominal, ordena por importe (Lab Física primero), excluye rechazada
    rep_global = contexto_reporte_historico({})
    assert rep_global["moneda"] == "nominal"
    assert rep_global["cantidad"] == 6
    assert rep_global["total"] == Decimal("2440.00")
    assert rep_global["centros"][0]["etiqueta"] == "Lab Física"
    assert rep_global["centros"][0]["participacion_monto"] == Decimal("82.0")

    # Con IPC completo para 2023-2024 (constante 1:1):
    for anio, mes in ((2023, 1), (2023, 6), (2024, 6), (2024, 8), (2024, 12)):
        IndiceIPCMensual.objects.create(anio=anio, mes=mes, indice_nivel=Decimal("100.0000"))

    # Default inteligente abre en constante y filtra Lab Física sobre 24 meses calendario (no 2!)
    rep_lab = contexto_reporte_historico({"centro": lab, "anio_desde": 2023, "anio_hasta": 2024})
    assert rep_lab["moneda"] == "constante"
    assert rep_lab["cantidad_meses"] == 24
    assert rep_lab["cantidad_meses_activos"] == 2
    assert rep_lab["referencias"][-1] == (12, Decimal("1000.00"))

    # Respeto explícito cuando el usuario pide nominal aunque haya IPC completo
    rep_nom = contexto_reporte_historico(
        {"centro": lab, "anio_desde": 2023, "anio_hasta": 2024, "moneda": "nominal"}
    )
    assert rep_nom["moneda"] == "nominal"

    # Cuando falta IPC en modo constante, hace fallback total a nominales sin mezclar valuaciones
    rep_sin_ipc = contexto_reporte_historico({"moneda": "constante"})
    assert rep_sin_ipc["moneda"] == "nominal"
    assert rep_sin_ipc["moneda_solicitada"] == "constante"
    assert rep_sin_ipc["fallback_nominal"] is True
    assert rep_sin_ipc["disponible"] is True
    assert rep_sin_ipc["total"] == rep_global["total"]
    assert rep_sin_ipc["promedio"] == rep_global["promedio"]
    assert rep_sin_ipc["referencias"] == []
    assert rep_sin_ipc["centros"][0]["etiqueta"] == "Lab Física"
    assert rep_sin_ipc["centros"][0]["monto"] == rep_global["centros"][0]["monto"]

    # Períodos rápidos dinámicos respecto al último año disponible (2025 -> desde 2021 y 2023)
    cliente = Client()
    cliente.force_login(usuario)
    resp = cliente.get(url_reporte)
    assert resp.status_code == 200
    assert resp.context["desde_5_anios"] == 2021
    assert resp.context["desde_3_anios"] == 2023
    html = resp.content.decode("utf-8")
    assert "Últimos 5 años" in html and "Últimos 3 años" in html
