"""Pruebas integrales de gestión de Eventos / Congresos y filtros (#289)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth.hashers import check_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, override_settings
from django.urls import reverse

from facturacion.eventos import cambiar_estado_evento
from facturacion.lotes_xubio import solicitudes_aptas_exportacion
from facturacion.models import (
    CategoriaImporteEvento,
    EstadoEventoPublico,
    EventoPublicoFacturacion,
    ModoImporteEvento,
    SolicitudFacturacion,
)
from facturacion.views import _construir_query_bandeja, _sanitizar_bandeja
from facturacion.workflow import emitir_token, presentar_solicitud_facturacion

pytestmark = pytest.mark.django_db(transaction=True)


def _client_para(usuario) -> Client:
    client = Client()
    client.force_login(usuario)
    return client


def _presentar(escenario, datos, *, actor="a", evento=None, **overrides) -> SolicitudFacturacion:
    solicitud = presentar_solicitud_facturacion(
        actor=escenario.actores[actor],
        datos=dict(datos, **overrides),
        token_presentacion=emitir_token(escenario.actores[actor]),
    )
    if evento is not None:
        SolicitudFacturacion.objects.filter(pk=solicitud.pk).update(evento_publico=evento)
        solicitud.refresh_from_db()
    return solicitud


def _payload_formset(filas: list[dict[str, str]], *, initial_forms: int = 0) -> dict[str, str]:
    total = max(len(filas), initial_forms)
    data = {
        "categorias-TOTAL_FORMS": str(total),
        "categorias-INITIAL_FORMS": str(initial_forms),
        "categorias-MIN_NUM_FORMS": "0",
        "categorias-MAX_NUM_FORMS": "1000",
    }
    for idx, fila in enumerate(filas):
        for clave, valor in fila.items():
            data[f"categorias-{idx}-{clave}"] = valor
    return data


def _payload_evento(
    *,
    filas_categorias: list[dict[str, str]] | None = None,
    initial_forms: int = 0,
    **overrides,
) -> dict[str, str]:
    base = {
        "nombre": "Congreso de Ingeniería 2026",
        "slug": "congreso-ingenieria-2026",
        "descripcion": "Jornada anual académica sintética.",
        "estado": EstadoEventoPublico.BORRADOR,
        "fecha_inicio": "2026-08-10",
        "fecha_fin": "2026-08-12",
        "centro_costo_defecto": "EVENTO",
        "producto_servicio_defecto": "EVENTOS",
        "prefijo_detalle": "Congreso 2026 -",
        "modo_importe": ModoImporteEvento.LIBRE,
        "importe_fijo": "",
        "accion_codigo": "mantener",
        "codigo_acceso": "",
    }
    base.update(overrides)
    base.update(_payload_formset(filas_categorias or [], initial_forms=initial_forms))
    return base


def test_abm_evento_modos_fijo_categorias_y_libre(escenario):
    op = _client_para(escenario.usuarios["o"])
    crear_url = reverse("facturacion:eventos_crear")
    lista_url = reverse("facturacion:eventos_lista")

    # 1) Modo FIJO con importe en formato es-AR y comprobante obligatorio
    resp_fijo = op.post(
        crear_url,
        _payload_evento(
            nombre="Jornada FIJO 2026",
            slug="jornada-fijo-2026",
            estado=EstadoEventoPublico.ACTIVO,
            modo_importe=ModoImporteEvento.FIJO,
            importe_fijo="25.000,50",
            comprobante_pago_obligatorio="on",
        ),
    )
    assert resp_fijo.status_code == 302
    assert resp_fijo["Location"] == lista_url

    ev_fijo = EventoPublicoFacturacion.objects.get(slug="jornada-fijo-2026")
    assert ev_fijo.estado == EstadoEventoPublico.ACTIVO
    assert ev_fijo.modo_importe == ModoImporteEvento.FIJO
    assert ev_fijo.importe_fijo == Decimal("25000.50")
    assert ev_fijo.comprobante_pago_obligatorio is True
    assert ev_fijo.centro_costo_defecto == "EVENTO"
    assert ev_fijo.producto_servicio_defecto == "EVENTOS"
    assert ev_fijo.creado_por_id == escenario.usuarios["o"].pk

    # 2) Modo CATEGORIAS con múltiples filas en formato es-AR y orden
    resp_cat = op.post(
        crear_url,
        _payload_evento(
            nombre="Congreso Categorías",
            slug="congreso-categorias",
            estado=EstadoEventoPublico.ACTIVO,
            modo_importe=ModoImporteEvento.CATEGORIAS,
            filas_categorias=[
                {"nombre": "Estudiante", "importe": "12.500,00", "orden": "1", "activa": "on"},
                {"nombre": "Profesional", "importe": "35.000,75", "orden": "2", "activa": "on"},
                {"nombre": "Becado", "importe": "5.000,00", "orden": "3"},
            ],
        ),
    )
    assert resp_cat.status_code == 302
    ev_cat = EventoPublicoFacturacion.objects.get(slug="congreso-categorias")
    cats = list(ev_cat.categorias_importe.order_by("orden", "pk"))
    assert [(c.nombre, c.importe, c.orden, c.activa) for c in cats] == [
        ("Estudiante", Decimal("12500.00"), 1, True),
        ("Profesional", Decimal("35000.75"), 2, True),
        ("Becado", Decimal("5000.00"), 3, False),
    ]

    # Edición de categorías sin JS: actualizar una, desactivar otra, eliminar tercera y agregar una
    editar_cat_url = reverse("facturacion:eventos_editar", args=[ev_cat.pk])
    resp_edit_cat = op.post(
        editar_cat_url,
        _payload_evento(
            nombre="Congreso Categorías Editado",
            slug="congreso-categorias",
            estado=EstadoEventoPublico.ACTIVO,
            modo_importe=ModoImporteEvento.CATEGORIAS,
            initial_forms=3,
            filas_categorias=[
                {
                    "id": str(cats[0].pk),
                    "nombre": "Estudiante UTN",
                    "importe": "14.000,00",
                    "orden": "1",
                    "activa": "on",
                },
                {
                    "id": str(cats[1].pk),
                    "nombre": "Profesional",
                    "importe": "35.000,75",
                    "orden": "2",
                },
                {
                    "id": str(cats[2].pk),
                    "nombre": "Becado",
                    "importe": "5.000,00",
                    "orden": "3",
                    "DELETE": "on",
                },
                {"nombre": "Expositor", "importe": "20.000,00", "orden": "4", "activa": "on"},
            ],
        ),
    )
    assert resp_edit_cat.status_code == 302
    cats_despues = list(ev_cat.categorias_importe.order_by("orden", "pk"))
    assert [(c.nombre, c.importe, c.activa) for c in cats_despues] == [
        ("Estudiante UTN", Decimal("14000.00"), True),
        ("Profesional", Decimal("35000.75"), False),
        ("Expositor", Decimal("20000.00"), True),
    ]

    # 3) Modo LIBRE con auto-slug y cambio de FIJO -> LIBRE limpia importe_fijo
    resp_libre = op.post(
        crear_url,
        _payload_evento(
            nombre="Seminario Libre UTN",
            slug="",
            estado=EstadoEventoPublico.ACTIVO,
            fecha_inicio="",
            fecha_fin="",
            modo_importe=ModoImporteEvento.LIBRE,
        ),
    )
    assert resp_libre.status_code == 302
    ev_libre = EventoPublicoFacturacion.objects.get(slug="seminario-libre-utn")
    assert ev_libre.modo_importe == ModoImporteEvento.LIBRE
    assert ev_libre.importe_fijo is None
    assert ev_libre.comprobante_pago_obligatorio is False

    # Listado muestra URL pública, accesos y la ruta pública opera para eventos activos vigentes
    html_lista = op.get(lista_url).content.decode()
    assert "/facturacion/eventos/jornada-fijo-2026/" in html_lista
    assert "Ver solicitudes" in html_lista
    assert "Emitir lote" in html_lista
    # El evento fijo tiene fechas 2026-08-10..2026-08-12 (fuera de vigencia hoy -> 404),
    # mientras que el evento libre sin fechas límite está ACTIVO y vigente (-> 200).
    assert op.get("/facturacion/eventos/seminario-libre-utn/").status_code == 200


def test_codigo_acceso_hasheado_establecer_mantener_quitar_nunca_en_claro(escenario):
    op = _client_para(escenario.usuarios["o"])
    clave_inicial = "CLAVE-SECRETA-2026"
    clave_nueva = "NUEVA-CLAVE-9999"

    resp = op.post(
        reverse("facturacion:eventos_crear"),
        _payload_evento(
            nombre="Evento Privado",
            slug="evento-privado",
            codigo_acceso=clave_inicial,
        ),
    )
    assert resp.status_code == 302
    evento = EventoPublicoFacturacion.objects.get(slug="evento-privado")
    assert evento.requiere_codigo_acceso is True
    assert evento.codigo_acceso_hash != ""
    assert clave_inicial not in evento.codigo_acceso_hash
    assert check_password(clave_inicial, evento.codigo_acceso_hash)
    assert evento.verificar_codigo_acceso(clave_inicial) is True
    assert evento.verificar_codigo_acceso("INCORRECTA") is False
    assert evento.verificar_codigo_acceso("") is False

    # GET edición y listado jamás exponen el texto plano ni el hash
    editar_url = reverse("facturacion:eventos_editar", args=[evento.pk])
    html_edit = op.get(editar_url).content.decode()
    html_list = op.get(reverse("facturacion:eventos_lista")).content.decode()
    assert clave_inicial not in html_edit
    assert evento.codigo_acceso_hash not in html_edit
    assert clave_inicial not in html_list
    assert evento.codigo_acceso_hash not in html_list

    # Mantener conserva el mismo hash intacto
    hash_original = evento.codigo_acceso_hash
    resp_mantener = op.post(
        editar_url,
        _payload_evento(
            nombre="Evento Privado Actualizado",
            slug="evento-privado",
            accion_codigo="mantener",
            codigo_acceso="",
        ),
    )
    assert resp_mantener.status_code == 302
    evento.refresh_from_db()
    assert evento.codigo_acceso_hash == hash_original
    assert evento.verificar_codigo_acceso(clave_inicial) is True

    # Establecer vacío da 400 y no borra el hash vigente
    resp_vacio = op.post(
        editar_url,
        _payload_evento(
            nombre="Evento Privado Actualizado",
            slug="evento-privado",
            accion_codigo="establecer",
            codigo_acceso="   ",
        ),
    )
    assert resp_vacio.status_code == 400
    evento.refresh_from_db()
    assert evento.codigo_acceso_hash == hash_original

    # Establecer nuevo código actualiza el hash y no vuelve en claro
    resp_nuevo = op.post(
        editar_url,
        _payload_evento(
            nombre="Evento Privado Actualizado",
            slug="evento-privado",
            accion_codigo="establecer",
            codigo_acceso=clave_nueva,
        ),
    )
    assert resp_nuevo.status_code == 302
    evento.refresh_from_db()
    assert evento.codigo_acceso_hash != hash_original
    assert clave_nueva not in evento.codigo_acceso_hash
    assert evento.verificar_codigo_acceso(clave_inicial) is False
    assert evento.verificar_codigo_acceso(clave_nueva) is True
    assert clave_nueva not in op.get(editar_url).content.decode()

    # Quitar código limpia el hash
    resp_quitar = op.post(
        editar_url,
        _payload_evento(
            nombre="Evento Privado Actualizado",
            slug="evento-privado",
            accion_codigo="quitar",
            codigo_acceso="",
        ),
    )
    assert resp_quitar.status_code == 302
    evento.refresh_from_db()
    assert evento.codigo_acceso_hash == ""
    assert evento.requiere_codigo_acceso is False
    assert evento.verificar_codigo_acceso("") is True


def test_validaciones_activacion_transiciones_y_constraints_sql(escenario):
    op = _client_para(escenario.usuarios["o"])
    crear_url = reverse("facturacion:eventos_crear")

    # No permite crear ACTIVO en modo FIJO sin importe_fijo
    resp_bad_fijo = op.post(
        crear_url,
        _payload_evento(
            nombre="Sin Importe",
            slug="sin-importe",
            estado=EstadoEventoPublico.ACTIVO,
            modo_importe=ModoImporteEvento.FIJO,
            importe_fijo="",
        ),
    )
    assert resp_bad_fijo.status_code == 400
    assert not EventoPublicoFacturacion.objects.filter(slug="sin-importe").exists()

    # No permite crear ACTIVO en modo CATEGORIAS sin categorías activas
    resp_bad_cat = op.post(
        crear_url,
        _payload_evento(
            nombre="Sin Categorías",
            slug="sin-categorias",
            estado=EstadoEventoPublico.ACTIVO,
            modo_importe=ModoImporteEvento.CATEGORIAS,
            filas_categorias=[
                {"nombre": "Inactiva", "importe": "10.000,00", "orden": "1"},
            ],
        ),
    )
    assert resp_bad_cat.status_code == 400
    assert not EventoPublicoFacturacion.objects.filter(slug="sin-categorias").exists()

    # Fechas invertidas rechazadas en formulario
    resp_fechas = op.post(
        crear_url,
        _payload_evento(
            nombre="Fechas Mal",
            slug="fechas-mal",
            fecha_inicio="2026-09-20",
            fecha_fin="2026-09-10",
        ),
    )
    assert resp_fechas.status_code == 400

    # Crear BORRADOR FIJO sin importe -> activar bloqueado (400) -> cargar importe -> activar OK
    ev_fijo = EventoPublicoFacturacion.objects.create(
        nombre="Fijo Borrador",
        slug="fijo-borrador",
        estado=EstadoEventoPublico.BORRADOR,
        modo_importe=ModoImporteEvento.FIJO,
        importe_fijo=None,
        creado_por=escenario.usuarios["o"],
    )
    estado_fijo_url = reverse("facturacion:eventos_cambiar_estado", args=[ev_fijo.pk])
    resp_act_fail = op.post(estado_fijo_url, {"estado": "ACTIVO", "volver": "lista"})
    assert resp_act_fail.status_code == 400
    ev_fijo.refresh_from_db()
    assert ev_fijo.estado == EstadoEventoPublico.BORRADOR

    ev_fijo.importe_fijo = Decimal("15000.00")
    ev_fijo.save(update_fields=["importe_fijo"])
    assert op.post(estado_fijo_url, {"estado": "ACTIVO"}).status_code == 302
    ev_fijo.refresh_from_db()
    assert ev_fijo.estado == EstadoEventoPublico.ACTIVO

    # Transiciones explícitas ACTIVO -> CERRADO -> BORRADOR -> ACTIVO
    assert op.post(estado_fijo_url, {"estado": "CERRADO"}).status_code == 302
    ev_fijo.refresh_from_db()
    assert ev_fijo.estado == EstadoEventoPublico.CERRADO
    assert op.post(estado_fijo_url, {"estado": "BORRADOR"}).status_code == 302
    ev_fijo.refresh_from_db()
    assert ev_fijo.estado == EstadoEventoPublico.BORRADOR
    assert op.post(estado_fijo_url, {"estado": "INVALIDO"}).status_code == 400

    # CATEGORIAS en borrador sin activas -> activar bloqueado; al activar una -> OK
    ev_cat = EventoPublicoFacturacion.objects.create(
        nombre="Cat Borrador",
        slug="cat-borrador",
        estado=EstadoEventoPublico.BORRADOR,
        modo_importe=ModoImporteEvento.CATEGORIAS,
        creado_por=escenario.usuarios["o"],
    )
    cat = CategoriaImporteEvento.objects.create(
        evento=ev_cat, nombre="General", importe=Decimal("8000.00"), orden=1, activa=False
    )
    estado_cat_url = reverse("facturacion:eventos_cambiar_estado", args=[ev_cat.pk])
    assert op.post(estado_cat_url, {"estado": "ACTIVO", "volver": "editar"}).status_code == 400
    cat.activa = True
    cat.save(update_fields=["activa"])
    assert op.post(estado_cat_url, {"estado": "ACTIVO", "volver": "editar"}).status_code == 302
    ev_cat.refresh_from_db()
    assert ev_cat.estado == EstadoEventoPublico.ACTIVO

    # Constraints SQL directas en PostgreSQL
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EventoPublicoFacturacion.objects.create(
                nombre="SQL Fechas",
                slug="sql-fechas",
                fecha_inicio=date(2026, 10, 20),
                fecha_fin=date(2026, 10, 10),
                creado_por=escenario.usuarios["o"],
            )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EventoPublicoFacturacion.objects.create(
                nombre="SQL Activo Fijo Sin Importe",
                slug="sql-activo-fijo",
                estado=EstadoEventoPublico.ACTIVO,
                modo_importe=ModoImporteEvento.FIJO,
                importe_fijo=None,
                creado_por=escenario.usuarios["o"],
            )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EventoPublicoFacturacion.objects.create(
                nombre="SQL Importe Negativo",
                slug="sql-importe-cero",
                modo_importe=ModoImporteEvento.FIJO,
                importe_fijo=Decimal("0.00"),
                creado_por=escenario.usuarios["o"],
            )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            CategoriaImporteEvento.objects.create(
                evento=ev_cat, nombre="General", importe=Decimal("9000.00"), orden=2
            )


def test_permisos_403_solicitantes_y_lectura_y_boton_eventos(escenario):
    ev = EventoPublicoFacturacion.objects.create(
        nombre="Congreso Permisos",
        slug="congreso-permisos",
        creado_por=escenario.usuarios["o"],
    )
    rutas_get = [
        reverse("facturacion:eventos_lista"),
        reverse("facturacion:eventos_crear"),
        reverse("facturacion:eventos_editar", args=[ev.pk]),
    ]
    rutas_post = [
        (reverse("facturacion:eventos_crear"), _payload_evento(slug="nuevo-x")),
        (
            reverse("facturacion:eventos_editar", args=[ev.pk]),
            _payload_evento(slug="congreso-permisos"),
        ),
        (reverse("facturacion:eventos_cambiar_estado", args=[ev.pk]), {"estado": "CERRADO"}),
    ]

    for clave_usuario in ("a", "l"):
        cli = _client_para(escenario.usuarios[clave_usuario])
        for url in rutas_get:
            assert cli.get(url).status_code == 403
        for url, payload in rutas_post:
            assert cli.post(url, payload).status_code == 403
        with pytest.raises(PermissionDenied):
            cambiar_estado_evento(escenario.actores[clave_usuario], ev.pk, "CERRADO")

        # No ven el botón "Eventos" en la cabecera de /facturacion/
        html_lista = cli.get(reverse("facturacion:lista")).content.decode()
        assert reverse("facturacion:eventos_lista") not in html_lista

    # Operadora sí ve botón Eventos (btn-secondary) y mantiene un solo btn-primary en cabecera
    op = _client_para(escenario.usuarios["o"])
    html_op = op.get(reverse("facturacion:lista")).content.decode()
    cabecera = html_op.split('<header class="bandeja-header">', 1)[1].split("</header>", 1)[0]
    assert reverse("facturacion:eventos_lista") in cabecera
    assert "Eventos" in cabecera
    assert cabecera.count("btn-primary") <= 1


def test_filtros_origen_evento_bandeja_preservacion_y_badges(escenario, datos):
    ev1 = EventoPublicoFacturacion.objects.create(
        nombre="Congreso Sistemas 2026",
        slug="congreso-sistemas-2026",
        estado=EstadoEventoPublico.ACTIVO,
        creado_por=escenario.usuarios["o"],
    )
    ev2 = EventoPublicoFacturacion.objects.create(
        nombre="Jornada Química 2026",
        slug="jornada-quimica-2026",
        estado=EstadoEventoPublico.ACTIVO,
        creado_por=escenario.usuarios["o"],
    )

    sol_hab = _presentar(escenario, datos, nombre_receptor="Empresa Habitual SA")
    sol_ev1 = _presentar(escenario, datos, evento=ev1, nombre_receptor="Asistente Sistemas")
    sol_ev2 = _presentar(escenario, datos, evento=ev2, nombre_receptor="Asistente Química")

    lista_url = reverse("facturacion:lista")
    op = _client_para(escenario.usuarios["o"])

    # Filtro habituales
    resp_hab = op.get(lista_url, {"origen": "habitual"})
    assert [s.pk for s in resp_hab.context["pagina"]] == [sol_hab.pk]

    # Filtro de evento (todos los eventos)
    resp_ev = op.get(lista_url, {"origen": "evento"})
    assert {s.pk for s in resp_ev.context["pagina"]} == {sol_ev1.pk, sol_ev2.pk}

    # Filtro por evento concreto + combinado con búsqueda y estado
    resp_ev1 = op.get(
        lista_url,
        {"origen": "evento", "evento": str(ev1.pk), "estado": "PRESENTADA", "q": "Sistemas"},
    )
    assert [s.pk for s in resp_ev1.context["pagina"]] == [sol_ev1.pk]
    assert resp_ev1.context["tiene_filtros_activos"] is True

    # Preservación en tabs, paginación y ?bandeja=
    qs_todas = parse_qs(urlparse(resp_ev1.context["url_tab_todas"]).query)
    qs_atn = parse_qs(urlparse(resp_ev1.context["url_tab_atencion"]).query)
    assert qs_todas["origen"] == ["evento"]
    assert qs_todas["evento"] == [str(ev1.pk)]
    assert qs_atn["origen"] == ["evento"]
    assert qs_atn["evento"] == [str(ev1.pk)]
    assert qs_atn["atencion"] == ["1"]

    bandeja_limpia = _sanitizar_bandeja(f"origen=evento&evento={ev1.pk}&q=Sistemas")
    assert f"origen=evento&evento={ev1.pk}" in bandeja_limpia
    qd = _construir_query_bandeja(resp_ev1.wsgi_request.GET)
    assert qd["origen"] == "evento"
    assert qd["evento"] == str(ev1.pk)

    # Badge discreto en fila, drawer y detalle
    html_ev1 = resp_ev1.content.decode()
    assert "Evento: Congreso Sistemas 2026" in html_ev1
    assert "bandeja=" in html_ev1

    det_html = op.get(
        reverse("facturacion:detalle", args=[sol_ev1.pk]),
        {"bandeja": bandeja_limpia},
    ).content.decode()
    assert "Evento: Congreso Sistemas 2026" in det_html
    assert f"origen=evento&amp;evento={ev1.pk}" in det_html

    det_hab_html = op.get(reverse("facturacion:detalle", args=[sol_hab.pk])).content.decode()
    assert "Evento: Congreso Sistemas 2026" not in det_hab_html

    # Perfil lectura (tiene facturacion.consultar_todas) también puede filtrar por origen y evento
    lec = _client_para(escenario.usuarios["l"])
    resp_lec = lec.get(lista_url, {"origen": "evento", "evento": str(ev2.pk)})
    assert [s.pk for s in resp_lec.context["pagina"]] == [sol_ev2.pk]

    # Solicitante (sin facturacion.consultar_todas) no ve filtros de origen/evento ni filtra eventos
    sol_client = _client_para(escenario.usuarios["a"])
    resp_sol = sol_client.get(lista_url)
    assert "origen" not in resp_sol.context["filtro_form"].fields
    assert "evento" not in resp_sol.context["filtro_form"].fields
    html_sol = resp_sol.content.decode()
    assert 'id="id_origen"' not in html_sol
    assert 'id="id_evento"' not in html_sol


def test_filtros_origen_y_evento_en_centro_lotes_xubio(escenario, datos, settings):
    settings.XUBIO_ENABLED = False
    ev1 = EventoPublicoFacturacion.objects.create(
        nombre="Congreso Lotes A",
        slug="congreso-lotes-a",
        estado=EstadoEventoPublico.ACTIVO,
        creado_por=escenario.usuarios["o"],
    )
    ev2 = EventoPublicoFacturacion.objects.create(
        nombre="Congreso Lotes B",
        slug="congreso-lotes-b",
        estado=EstadoEventoPublico.ACTIVO,
        creado_por=escenario.usuarios["o"],
    )

    sol_hab = _presentar(escenario, datos, nombre_receptor="Habitual Lote SA")
    sol_ev1 = _presentar(escenario, datos, evento=ev1, nombre_receptor="Participante Lote A")
    sol_ev2 = _presentar(escenario, datos, evento=ev2, nombre_receptor="Participante Lote B")

    actor_op = escenario.actores["o"]
    assert list(
        solicitudes_aptas_exportacion(actor_op, {"origen": "habitual"}).values_list("pk", flat=True)
    ) == [sol_hab.pk]
    assert set(
        solicitudes_aptas_exportacion(actor_op, {"origen": "evento"}).values_list("pk", flat=True)
    ) == {sol_ev1.pk, sol_ev2.pk}
    assert list(
        solicitudes_aptas_exportacion(actor_op, {"origen": "evento", "evento": ev1.pk}).values_list(
            "pk", flat=True
        )
    ) == [sol_ev1.pk]

    with pytest.raises(ValidationError):
        solicitudes_aptas_exportacion(actor_op, {"origen": "invalido"})
    with pytest.raises(ValidationError):
        solicitudes_aptas_exportacion(actor_op, {"evento": "abc"})

    # Vista Centro de Lotes Xubio filtrada + Paso 2 preview
    op = _client_para(escenario.usuarios["o"])
    lotes_url = reverse("facturacion:xubio_lotes")
    resp = op.get(lotes_url, {"origen": "evento", "evento": str(ev1.pk)})
    assert resp.status_code == 200
    assert [s.pk for s in resp.context["solicitudes_cola"]] == [sol_ev1.pk]
    assert resp.context["tiene_filtros_activos"] is True
    html = resp.content.decode()
    assert "Evento: Congreso Lotes A" in html
    assert "Participante Lote B" not in html

    # Previsualización de lote filtrado sólo por el congreso
    resp_prev = op.post(
        f"{lotes_url}?origen=evento&evento={ev1.pk}",
        {
            "accion": "previsualizar",
            "solicitud_ids": [str(sol_ev1.pk)],
            "etiqueta": "Lote Congreso A",
            "fecha_comprobante": "2026-12-20",
            "fecha_vencimiento": "2026-12-20",
            "letra": "C",
            "punto_venta": "00001",
            "producto_default": "Servicios Cooperadora",
            "modo_iva": "EXENTO_SIN_IVA",
            "alicuota_iva": "21",
            "cuenta_contable_clientes": "Deudores por Venta",
            "incluir_centro_costo": "on",
        },
    )
    assert resp_prev.status_code == 200
    prev = resp_prev.context["previsualizacion"]
    assert prev is not None
    assert prev.puede_confirmar is True
    assert [it.solicitud_id for it in prev.items] == [sol_ev1.pk]


def test_migracion_0034_hacia_atras_y_hacia_adelante_postgresql():
    executor = MigrationExecutor(connection)
    finales = executor.loader.graph.leaf_nodes()
    previo = [("facturacion", "0033_cierre_saldo_cobros_post_cierre")]
    objetivo = [("facturacion", "0034_eventos_publicos_facturacion")]

    try:
        # 0034 -> 0033
        executor.migrate(previo)
        tablas_0033 = set(connection.introspection.table_names())
        assert "facturacion_eventopublicofacturacion" not in tablas_0033
        assert "facturacion_categoriaimporteevento" not in tablas_0033

        # 0033 -> 0034
        MigrationExecutor(connection).migrate(objetivo)
        tablas_0034 = set(connection.introspection.table_names())
        assert "facturacion_eventopublicofacturacion" in tablas_0034
        assert "facturacion_categoriaimporteevento" in tablas_0034
        with connection.cursor() as cursor:
            columnas = {
                col.name
                for col in connection.introspection.get_table_description(
                    cursor, "facturacion_solicitudfacturacion"
                )
            }
        assert "evento_publico_id" in columnas
    finally:
        MigrationExecutor(connection).migrate(finales)


def test_url_publica_absoluta_en_listado_y_edicion_eventos_310(escenario):
    op = _client_para(escenario.usuarios["o"])
    evento = EventoPublicoFacturacion.objects.create(
        nombre="Congreso URL Absoluta 2026",
        slug="congreso-url-absoluta-2026",
        estado=EstadoEventoPublico.ACTIVO,
        creado_por=escenario.usuarios["o"],
    )
    lista_url = reverse("facturacion:eventos_lista")
    editar_url = reverse("facturacion:eventos_editar", args=[evento.pk])

    with override_settings(AVISOS_PUBLIC_BASE_URL="https://cooperadora.ejemplo.edu.ar/"):
        esperada = "https://cooperadora.ejemplo.edu.ar/facturacion/eventos/congreso-url-absoluta-2026/"
        html_lista = op.get(lista_url).content.decode()
        assert f'<code class="fac-ev-url fd-break">{esperada}</code>' in html_lista
        assert f'data-copy="{esperada}"' in html_lista

        html_editar = op.get(editar_url).content.decode()
        assert f'<code class="fac-ev-url fd-break">{esperada}</code>' in html_editar
        assert f'data-copy="{esperada}"' in html_editar

    # Fallback a request.build_absolute_uri cuando AVISOS_PUBLIC_BASE_URL falta o es inválida
    for valor_invalido in ("", "http://externo-sin-tls.ejemplo.test"):
        with override_settings(AVISOS_PUBLIC_BASE_URL=valor_invalido):
            fallback = "http://testserver/facturacion/eventos/congreso-url-absoluta-2026/"
            html_lista = op.get(lista_url).content.decode()
            assert f'<code class="fac-ev-url fd-break">{fallback}</code>' in html_lista
            assert f'data-copy="{fallback}"' in html_lista

            html_editar = op.get(editar_url).content.decode()
            assert f'<code class="fac-ev-url fd-break">{fallback}</code>' in html_editar
            assert f'data-copy="{fallback}"' in html_editar
