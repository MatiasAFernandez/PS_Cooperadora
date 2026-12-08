"""Recorrido de históricos en Chromium, incluidos los formularios sin JavaScript."""

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from gastos.importacion_historica import analizar_archivo, confirmar_lote
from gastos.models_historicos import IndiceIPCMensual
from gestion import previa_historica
from tests.test_ola2c_a_browser import (
    _cookie_sesion,
    _crear_contexto,
    _lanzar_navegador,
    sync_playwright,
)

CONTRASTE = """elemento => {
  const componentes = texto => texto.match(/[\\d.]+/g).map(Number);
  const combinar = (base, capa) => {
    const alfa = capa[3] ?? 1;
    return base.map((valor, i) => alfa * capa[i] + (1 - alfa) * valor);
  };
  const superficies = [];
  for (let nodo = elemento; nodo; nodo = nodo.parentElement) {
    superficies.push(componentes(getComputedStyle(nodo).backgroundColor));
  }
  const fondo = superficies.reverse().reduce(combinar, [255, 255, 255]);
  const tinta = combinar(fondo, componentes(getComputedStyle(elemento).color));
  const luminancia = color => color.map(componente => {
    const lineal = componente / 255;
    return lineal <= .04045 ? lineal / 12.92 : ((lineal + .055) / 1.055) ** 2.4;
  }).reduce((total, valor, i) => total + valor * [.2126, .7152, .0722][i], 0);
  const valores = [luminancia(fondo), luminancia(tinta)];
  return (Math.max(...valores) + .05) / (Math.min(...valores) + .05);
}"""

SIN_DESBORDE = "document.documentElement.scrollWidth <= document.documentElement.clientWidth"


@pytest.mark.django_db(transaction=True)
def test_ola3_reportes_y_configuracion_escritorio_movil_y_sin_js(
    live_server,
    settings,
    monkeypatch,
    tmp_path,
):
    settings.DEMO_IDENTITY_ENABLED = True
    settings.LOCAL_IDENTITY_ENABLED = True
    monkeypatch.setattr(previa_historica, "_storage", lambda: FileSystemStorage(location=tmp_path))
    usuario = get_user_model().objects.create_user(username="ola3_e2e", email="ola3@example.test")
    usuario.groups.set(
        [
            Group.objects.get_or_create(name=nombre)[0]
            for nombre in ("demo_lectura", "demo_administracion", "demo_facturacion_lectura")
        ]
    )
    confirmar_lote(
        analizar_archivo(
            SimpleUploadedFile(
                "historico_sintetico.csv",
                b"Fecha,Importe,Concepto\n"
                b"2020-03-05,20,Insumo de prueba\n"
                b"2024-01-02,100,Equipo sintetico\n",
            )
        ),
        usuario,
    )
    IndiceIPCMensual.objects.create(anio=2024, mes=1, indice_nivel=100)
    sesion = _cookie_sesion(usuario)
    reporte = live_server.url + reverse("gestion:reporte_historico")
    reporte_constante = reporte + "?moneda=constante"
    gestion = live_server.url + reverse("gestion:configuracion_historicos")
    ipc = gestion + "?vista=ipc"

    with sync_playwright() as playwright:
        browser = _lanzar_navegador(playwright)
        for ancho, alto in ((1920, 1080), (1280, 800), (390, 844)):
            for tema in ("light", "dark"):
                contexto = _crear_contexto(
                    browser,
                    live_server,
                    sesion,
                    width=ancho,
                    height=alto,
                    color_scheme=tema,
                )
                try:
                    page = contexto.new_page()
                    errores = []
                    page.on("pageerror", lambda error, lista=errores: lista.append(error))
                    rutas = (
                        reporte,
                        reporte_constante,
                        gestion,
                        ipc,
                        ipc + "&ipc_accion=agregar",
                    )
                    for ruta in rutas:
                        respuesta = page.goto(ruta)
                        assert respuesta and respuesta.status == 200
                        assert page.evaluate(SIN_DESBORDE), (ruta, ancho, tema)
                    page.goto(reporte_constante)
                    for selector in (
                        ".control-meta",
                        ".hist-notice--warning strong",
                        ".kpi-lbl",
                        ".kpi-num",
                        ".hist-control-bar button[type=submit]",
                    ):
                        assert page.locator(selector).first.evaluate(CONTRASTE) >= 4.5, (
                            selector,
                            ancho,
                            tema,
                        )
                    boton = page.get_by_role("button", name="Filtrar", exact=True)
                    assert boton.bounding_box()["height"] >= (44 if ancho == 390 else 32)
                    if ancho == 1280 and tema == "light":
                        page.goto(gestion)
                        selector = page.locator("#historico-carga-selector")
                        assert selector.get_by_text("Seleccionar archivo").is_visible()
                        archivo = page.evaluate_handle(
                            """() => {
                                const datos = new DataTransfer();
                                datos.items.add(new File(
                                    ['Fecha,Importe\\n2024-03-01,50\\n'], 'prueba.csv',
                                    {type: 'text/csv'}
                                ));
                                return datos;
                            }"""
                        )
                        selector.locator("[data-sc-drop]").dispatch_event(
                            "drop",
                            {"dataTransfer": archivo},
                        )
                        assert selector.get_by_text("prueba.csv").is_visible()
                        page.goto(ipc + "&ipc_accion=importar")
                        assert page.locator("#ipc-carga-selector [data-sc-trigger]").is_visible()
                    if ancho == 390:
                        for nombre in ("reporte_gastos", "reporte_facturacion"):
                            page.goto(live_server.url + reverse(f"gestion:{nombre}"))
                            assert page.evaluate(SIN_DESBORDE), (nombre, ancho, tema)
                    assert errores == []
                finally:
                    contexto.close()

        contexto = _crear_contexto(
            browser,
            live_server,
            sesion,
            width=390,
            height=844,
            color_scheme="dark",
            java_script_enabled=False,
        )
        try:
            page = contexto.new_page()
            errores = []
            page.on("pageerror", lambda error: errores.append(error))
            page.goto(gestion)
            page.get_by_label("Archivo de gastos").set_input_files(
                {
                    "name": "lote_sintetico.csv",
                    "mimeType": "text/csv",
                    "buffer": b"Fecha,Importe,Concepto\n2024-02-12,40,Insumo sintetico\n",
                }
            )
            page.get_by_role("button", name="Revisar planilla").click()
            assert page.get_by_role("heading", name="Vista previa de importación").is_visible()
            page.get_by_role("button", name="Confirmar importación").click()
            assert page.get_by_text("lote_sintetico.csv", exact=False).is_visible()

            # Flujo mensual simplificado sin JS: agregar mes 02/2024 solo con % (100% -> 200)
            page.get_by_role("link", name="Índice de precios (IPC)").click()
            page.get_by_role("link", name="Agregar mes").click()
            page.get_by_label("Inflación mensual (%)", exact=True).fill("100")
            page.get_by_role("button", name="Guardar índice", exact=True).click()
            assert page.get_by_text("100,00 %", exact=False).is_visible()

            page.goto(live_server.url + reverse("gestion:reporte_gastos"))
            enlace = page.get_by_role("link", name="Histórico y evolución", exact=True)
            enlace.focus()
            enlace.press("Enter")
            page.get_by_role("link", name="Pesos constantes (IPC)", exact=True).click()
            page.get_by_text("Más filtros", exact=True).click()
            page.get_by_label("2020", exact=True).check()
            page.get_by_role("button", name="Filtrar", exact=True).click()
            assert page.locator("#historico-total").inner_text() == "$ 240,00"
            assert page.locator("#historico-cantidad").inner_text() == "2"
            assert page.get_by_text("No constituye presupuesto aprobado", exact=False).is_visible()
            assert page.evaluate(SIN_DESBORDE)
            assert errores == []
        finally:
            contexto.close()
            browser.close()
