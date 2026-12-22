"""Pruebas de integración HTTP + PostgreSQL para importación masiva de solicitudes (#264)."""

from __future__ import annotations

import csv
import io
import re
from decimal import Decimal

import openpyxl
import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from comunes.models import Circuito
from facturacion.comprobantes import puede_registrar_comprobante
from facturacion.importacion_solicitudes import (
    COLUMNAS_PLANTILLA,
    confirmar_importacion_solicitudes,
    previsualizar_importacion_solicitudes,
)
from facturacion.lotes_xubio import solicitudes_aptas_exportacion
from facturacion.models import (
    ConfiguracionMoraFacturacion,
    EstadoSolicitudFacturacion,
    SolicitudFacturacion,
)
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion
from gestion.permisos import AccionPermiso, CambioPermiso, cambiar_permiso
from identidad.services import actor_para_usuario
from tests.facturacion.test_cierre import factura, resolver
from tests.soporte_identidad import asegurar_cuenta_local

pytestmark = pytest.mark.django_db(transaction=True)


def _client_para(user, *, csrf: bool = False) -> Client:
    client = Client(enforce_csrf_checks=csrf)
    client.force_login(user)
    return client


def _fila_sintetica(**overrides) -> dict[str, object]:
    base: dict[str, object] = {
        "nombre_receptor": "Cliente Sintético SA",
        "cuit_receptor": "30712345671",
        "condicion_iva": "IVA Responsable Inscripto",
        "email_envio_factura": "cliente@example.invalid",
        "producto_servicio": "Análisis",
        "centro_costo": "GISTAQ",
        "modalidad_cobro": "Cuenta corriente (aún no se cobró la factura que se va a emitir)",
        "importe_factura": "$ 150.000,50",
        "detalle_factura": "Ensayo de laboratorio lote A",
        "observaciones": "",
        "nombre_solicitante": "",
    }
    base.update(overrides)
    return base


def _archivo_xlsx(
    filas: list[dict[str, object]], nombre: str = "planilla.xlsx"
) -> SimpleUploadedFile:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Solicitudes"
    ws.append(list(COLUMNAS_PLANTILLA))
    for fila in filas:
        ws.append([fila.get(col, "") for col in COLUMNAS_PLANTILLA])
    buf = io.BytesIO()
    wb.save(buf)
    return SimpleUploadedFile(
        nombre,
        buf.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def _archivo_csv(
    filas: list[dict[str, object]], nombre: str = "planilla.csv"
) -> SimpleUploadedFile:
    buf = io.StringIO()
    escritor = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    escritor.writerow(list(COLUMNAS_PLANTILLA))
    for fila in filas:
        escritor.writerow([fila.get(col, "") for col in COLUMNAS_PLANTILLA])
    return SimpleUploadedFile(
        nombre,
        buf.getvalue().encode("utf-8-sig"),
        content_type="text/csv",
    )


def _extraer_preview_token(html: str) -> str:
    match = re.search(r'name="preview_token"\s+value="([^"]+)"', html)
    assert match is not None, "No se encontró preview_token en la vista previa."
    return match.group(1)


def test_permisos_y_plantillas_http(escenario):
    url_importar = reverse("facturacion:importar")
    url_xlsx = reverse("facturacion:importar_plantilla", kwargs={"formato": "xlsx"})
    url_csv = reverse("facturacion:importar_plantilla", kwargs={"formato": "csv"})
    url_invalido = reverse("facturacion:importar_plantilla", kwargs={"formato": "pdf"})

    # Sin facturacion.presentar (lectura y operación sin presentar) -> 403
    for rol in ("l", "o"):
        client = _client_para(escenario.usuarios[rol])
        assert client.get(url_importar).status_code == 403
        assert client.post(url_importar, {"accion": "previsualizar"}).status_code == 403
        assert client.get(url_xlsx).status_code == 403
        assert client.get(url_csv).status_code == 403
        # Botón "Importar planilla" no visible en /facturacion/
        lista_html = client.get(reverse("facturacion:lista")).content.decode()
        assert "Importar planilla" not in lista_html

    # Solicitante con facturacion.presentar -> 200 y descarga plantillas válidas; 404 otro formato
    cli_a = _client_para(escenario.usuarios["a"])
    lista_a = cli_a.get(reverse("facturacion:lista")).content.decode()
    assert "Importar planilla" in lista_a
    assert url_importar in lista_a

    resp_get = cli_a.get(url_importar)
    assert resp_get.status_code == 200
    assert url_xlsx in resp_get.content.decode()
    assert url_csv in resp_get.content.decode()

    resp_xlsx = cli_a.get(url_xlsx)
    assert resp_xlsx.status_code == 200
    assert "spreadsheetml" in resp_xlsx["Content-Type"]
    wb = openpyxl.load_workbook(io.BytesIO(resp_xlsx.content))
    try:
        assert wb.sheetnames == ["Solicitudes", "Referencia"]
        assert [c.value for c in wb["Solicitudes"][1]] == list(COLUMNAS_PLANTILLA)
    finally:
        wb.close()

    resp_csv = cli_a.get(url_csv)
    assert resp_csv.status_code == 200
    assert resp_csv.content.startswith(b"\xef\xbb\xbf")

    assert cli_a.get(url_invalido).status_code == 404


def test_flujo_http_completo_autoria_sin_cuentas_ficticias_y_elegibilidad_xubio(escenario):
    user_a = escenario.usuarios["a"]
    user_a.first_name = "Lucía"
    user_a.last_name = "Fernández"
    user_a.save(update_fields=["first_name", "last_name"])

    usuarios_antes = get_user_model().objects.count()
    cli_a = _client_para(user_a)
    url = reverse("facturacion:importar")

    archivo = _archivo_xlsx(
        [
            _fila_sintetica(
                nombre_receptor="Receptor Uno SA",
                cuit_receptor="30-71234567-1",
                importe_factura="$ 150.000,50",
                detalle_factura="Ensayo 1",
                nombre_solicitante="",
            ),
            _fila_sintetica(
                nombre_receptor="Receptor Dos SRL",
                cuit_receptor="30712345671",
                importe_factura="25000.00",
                detalle_factura="Ensayo 2",
                nombre_solicitante="Docente Responsable",
                observaciones="Nota sintética",
            ),
            _fila_sintetica(
                nombre_receptor="=HYPERLINK(\"http://x.invalid\")",
                cuit_receptor="12345678",
                importe_factura="0",
                detalle_factura="Fila inválida",
            ),
        ]
    )

    # Paso 1 -> Paso 2: Vista previa semáforo sin escrituras en BD
    resp_prev = cli_a.post(url, {"accion": "previsualizar", "archivo": archivo})
    assert resp_prev.status_code == 200
    assert SolicitudFacturacion.objects.count() == 0
    html_prev = resp_prev.content.decode()
    assert "Paso 2 de 3" in html_prev
    assert "Receptor Uno SA" in html_prev
    assert "Receptor Dos SRL" in html_prev
    assert "$ 175.000,50" in html_prev
    assert "CUIT / CUIL" in html_prev
    assert "Bloqueada" in html_prev
    token_prev = _extraer_preview_token(html_prev)

    # Paso 2 -> Paso 3: Confirmación de filas válidas (2 y 3)
    resp_conf = cli_a.post(
        url,
        {
            "accion": "confirmar",
            "preview_token": token_prev,
            "filas_seleccionadas": ["2", "3"],
        },
    )
    assert resp_conf.status_code == 200
    html_res = resp_conf.content.decode()
    assert "Paso 3 de 3" in html_res
    assert "2 presentadas" in html_res
    assert "$ 175.000,50" in html_res
    # El solicitante NO recibe permisos ni link a Xubio
    assert not puede_registrar_comprobante(escenario.actores["a"])
    assert reverse("facturacion:xubio_lotes") not in html_res

    # No se crearon cuentas de usuario ficticias
    assert get_user_model().objects.count() == usuarios_antes

    creadas = list(SolicitudFacturacion.objects.operativas().order_by("pk"))
    assert len(creadas) == 2
    assert creadas[0].tramite_base.solicitante_actor_id == str(escenario.actores["a"].subject_id)
    assert creadas[0].correo_solicitante == escenario.actores["a"].email_registrado
    assert creadas[0].nombre_solicitante == "Lucía Fernández"
    assert creadas[0].presento_comprobante_pago is False
    assert creadas[0].estado == EstadoSolicitudFacturacion.PRESENTADA
    assert creadas[0].importe_factura == Decimal("150000.50")
    assert creadas[1].nombre_solicitante == "Docente Responsable"
    assert creadas[1].observaciones == "Nota sintética"

    # Inmediatamente elegibles en solicitudes_aptas_exportacion para operador con permiso Xubio
    aptas_ids = set(
        solicitudes_aptas_exportacion(escenario.actores["o"]).values_list("pk", flat=True)
    )
    assert {s.pk for s in creadas} <= aptas_ids

    # Doble confirmación con el mismo preview_token -> idempotencia, cero duplicados en BD
    resp_rep = cli_a.post(
        url,
        {
            "accion": "confirmar",
            "preview_token": token_prev,
            "filas_seleccionadas": ["2", "3"],
        },
    )
    assert resp_rep.status_code == 200
    html_rep = resp_rep.content.decode()
    assert "Ya registrada" in html_rep
    assert SolicitudFacturacion.objects.operativas().count() == 2


def test_resultado_muestra_acceso_xubio_solo_si_puede_registrar_comprobante(escenario):
    # Operador con permiso de presentar + registrar comprobante
    grupo_sol = Group.objects.get(name="facturacion_solicitante")
    user_o = escenario.usuarios["o"]
    user_o.groups.add(grupo_sol)
    actor_o = actor_para_usuario(user_o)
    assert puede_registrar_comprobante(actor_o)

    cli_o = _client_para(user_o)
    url = reverse("facturacion:importar")
    resp_prev = cli_o.post(
        url, {"accion": "previsualizar", "archivo": _archivo_csv([_fila_sintetica()])}
    )
    token_prev = _extraer_preview_token(resp_prev.content.decode())
    resp_conf = cli_o.post(
        url,
        {"accion": "confirmar", "preview_token": token_prev, "filas_seleccionadas": ["2"]},
    )
    assert resp_conf.status_code == 200
    assert reverse("facturacion:xubio_lotes") in resp_conf.content.decode()


def test_visibilidad_duplicados_no_filtra_solicitudes_ajenas_ni_anuladas(escenario, datos):
    actor_a = escenario.actores["a"]
    actor_b = escenario.actores["b"]

    # Solicitud ajena de B con mismo CUIT/importe/detalle -> A NO debe ver advertencia de duplicado
    datos_b = dict(
        datos,
        cuit_receptor="30712345671",
        importe_factura="150000.50",
        detalle_factura="Servicio compartido confidencial",
    )
    presentar_solicitud_facturacion(
        actor=actor_b, datos=datos_b, token_presentacion=emitir_token(actor_b)
    )

    # Solicitud propia de A en estado ANULADA -> tampoco dispara duplicado
    sol_anulada = presentar_solicitud_facturacion(
        actor=actor_a,
        datos=dict(datos_b, detalle_factura="Servicio anulado previo"),
        token_presentacion=emitir_token(actor_a),
    )
    resolver(escenario, sol_anulada, accion="anular", motivo="Anulada en prueba")

    # Solicitud propia de A activa (PRESENTADA) -> sí dispara advertencia opt-in
    presentar_solicitud_facturacion(
        actor=actor_a,
        datos=dict(datos_b, detalle_factura="Servicio ya activo de A"),
        token_presentacion=emitir_token(actor_a),
    )

    archivo = _archivo_csv(
        [
            _fila_sintetica(detalle_factura="Servicio compartido confidencial"),  # ajena de B
            _fila_sintetica(detalle_factura="Servicio anulado previo"),  # anulada de A
            _fila_sintetica(detalle_factura="Servicio ya activo de A"),  # propia activa
            _fila_sintetica(detalle_factura="Duplicado interno"),  # fila 5
            _fila_sintetica(detalle_factura="duplicado   interno"),  # fila 6 (dup interno)
        ]
    )

    prev = previsualizar_importacion_solicitudes(
        actor=actor_a, archivo=archivo, user=escenario.usuarios["a"]
    )
    por_fila = {f.numero_fila: f for f in prev.filas}
    assert por_fila[2].clasificacion == "LISTA"
    assert por_fila[2].advertencias == ()
    assert por_fila[3].clasificacion == "LISTA"
    assert por_fila[3].advertencias == ()
    assert por_fila[4].clasificacion == "ADVERTENCIA"
    assert por_fila[4].preseleccionada is False
    assert por_fila[4].seleccionable is True
    assert por_fila[5].clasificacion == "ADVERTENCIA"
    assert por_fila[6].clasificacion == "ADVERTENCIA"


def test_bloqueo_manual_en_get_y_post_devuelve_403_presentacion_bloqueada(escenario):
    admin = get_user_model().objects.create_user(username="adm_imp", email="adm@example.invalid")
    admin.groups.add(Group.objects.get_or_create(name="local_administracion")[0])
    asegurar_cuenta_local(admin, nombre_completo="Admin")

    user_a = escenario.usuarios["a"]
    cambiar_permiso(
        actor=actor_para_usuario(admin),
        titular_id=user_a.pk,
        revision=0,
        cambios_por_circuito={
            Circuito.FACTURACION: CambioPermiso(
                accion=AccionPermiso.BLOQUEAR, motivo="Bloqueo sintético"
            )
        },
    )

    cli_a = _client_para(user_a)
    url = reverse("facturacion:importar")
    r_get = cli_a.get(url)
    assert r_get.status_code == 403
    assert "Presentación bloqueada" in r_get.content.decode()
    assert "Bloqueo sintético" in r_get.content.decode()

    r_post = cli_a.post(
        url, {"accion": "previsualizar", "archivo": _archivo_csv([_fila_sintetica()])}
    )
    assert r_post.status_code == 403
    assert "Presentación bloqueada" in r_post.content.decode()


def test_aislamiento_errores_mora_y_cupo_a_mitad_del_lote(escenario, datos):
    admin = get_user_model().objects.create_user(username="adm_mora", email="admm@example.invalid")
    admin.groups.add(Group.objects.get_or_create(name="local_administracion")[0])
    asegurar_cuenta_local(admin, nombre_completo="Admin Mora")

    user_a = escenario.usuarios["a"]
    actor_a = escenario.actores["a"]

    # Activar bloqueo automático por mora con límite = 1 y crear 1 solicitud facturada sin cobro
    ConfiguracionMoraFacturacion.objects.update_or_create(
        pk=1, defaults={"bloqueo_activo": True, "limite_solicitudes": 1}
    )
    sol_previa = presentar_solicitud_facturacion(
        actor=actor_a, datos=datos, token_presentacion=emitir_token(actor_a)
    )
    factura(escenario, sol_previa, numero=5001)

    # Sin cupo -> GET /facturacion/importar/ bloqueado con 403
    cli_a = _client_para(user_a)
    url = reverse("facturacion:importar")
    assert cli_a.get(url).status_code == 403

    # Cupo temporal de 1: entra con 2 filas -> fila 2 se crea, fila 3 se aísla
    cambiar_permiso(
        actor=actor_para_usuario(admin),
        titular_id=user_a.pk,
        revision=0,
        cambios_por_circuito={
            Circuito.FACTURACION: CambioPermiso(
                accion=AccionPermiso.HABILITAR,
                motivo="Cupo acotado",
                cupo=1,
            )
        },
    )

    archivo = _archivo_csv(
        [
            _fila_sintetica(detalle_factura="Primera del lote con cupo"),
            _fila_sintetica(detalle_factura="Segunda del lote excede cupo"),
        ]
    )
    resp_prev = cli_a.post(url, {"accion": "previsualizar", "archivo": archivo})
    assert resp_prev.status_code == 200
    token_prev = _extraer_preview_token(resp_prev.content.decode())

    resp_conf = cli_a.post(
        url,
        {
            "accion": "confirmar",
            "preview_token": token_prev,
            "filas_seleccionadas": ["2", "3"],
        },
    )
    assert resp_conf.status_code == 200
    html = resp_conf.content.decode()
    assert "1 presentada" in html
    assert "1 con error" in html
    # La primera solicitud creada se conserva y la segunda no rompió el lote
    assert SolicitudFacturacion.objects.operativas().filter(
        detalle_factura="Primera del lote con cupo"
    ).exists()
    assert not SolicitudFacturacion.objects.operativas().filter(
        detalle_factura="Segunda del lote excede cupo"
    ).exists()


def test_confirmacion_rechaza_token_alterado_y_filas_no_habilitadas(escenario):
    user_a = escenario.usuarios["a"]
    actor_a = escenario.actores["a"]
    cli_a = _client_para(user_a)
    url = reverse("facturacion:importar")

    archivo = _archivo_csv(
        [
            _fila_sintetica(detalle_factura="Fila válida"),
            _fila_sintetica(cuit_receptor="123", detalle_factura="Fila bloqueada"),
        ]
    )
    prev = previsualizar_importacion_solicitudes(actor=actor_a, archivo=archivo, user=user_a)

    # Intentar forzar fila bloqueada (#3) por POST -> 400, 0 creadas
    resp_bloq = cli_a.post(
        url,
        {
            "accion": "confirmar",
            "preview_token": prev.preview_token,
            "filas_seleccionadas": ["3"],
        },
    )
    assert resp_bloq.status_code == 400
    assert SolicitudFacturacion.objects.operativas().count() == 0

    # Intentar usar el preview_token de A desde la sesión de B -> 400, 0 creadas
    cli_b = _client_para(escenario.usuarios["b"])
    resp_ajeno = cli_b.post(
        url,
        {
            "accion": "confirmar",
            "preview_token": prev.preview_token,
            "filas_seleccionadas": ["2"],
        },
    )
    assert resp_ajeno.status_code == 400
    assert SolicitudFacturacion.objects.operativas().count() == 0

    # Confirmar directamente vía servicio con selección vacía -> ValidationError
    with pytest.raises(Exception, match="Seleccioná al menos una fila"):
        confirmar_importacion_solicitudes(
            actor=actor_a,
            preview_token=prev.preview_token,
            filas_seleccionadas=[],
        )
