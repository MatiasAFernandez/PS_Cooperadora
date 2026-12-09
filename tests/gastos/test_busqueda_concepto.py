"""Búsqueda de gastos combinada con estado, acceso y conservación de datos."""

from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from gastos.models import (
    DecisionGasto,
    EstadoSolicitud,
    RevisionDatosTransferencia,
    SolicitudGasto,
)
from gastos.services import decide_expense
from identidad.services import Actor
from tests.soporte_gastos import crear_gasto_sintetico

pytestmark = pytest.mark.django_db


@pytest.fixture
def gastos_busqueda(demo_accounts: Any) -> dict[str, SolicitudGasto]:
    accounts, _ = demo_accounts
    ejemplos = {
        "a_presentada": ("demo_a", "presentada", "Insumos para laboratorio"),
        "a_aceptada": ("demo_a", "aceptada", "INSUMOS de oficina"),
        "a_rechazada": ("demo_a", "rechazada", "Mobiliario para oficina"),
        "b_aceptada": ("demo_b", "aceptada", "Insumos de depósito"),
        "b_presentada": ("demo_b", "presentada", "Concepto exclusivamente ajeno"),
    }
    return {
        name: crear_gasto_sintetico(
            solicitante=accounts[owner],
            estado=estado,
            concepto=concepto,
            monto_estimado="125.50",
            unidad_requirente="Unidad sintética",
        )
        for name, (owner, estado, concepto) in ejemplos.items()
    }


def _client(accounts: Any, username: str = "demo_a") -> Client:
    client = Client()
    client.force_login(accounts[username])
    return client


@pytest.mark.parametrize(
    "username,expected",
    [
        ("demo_a", {"a_presentada", "a_aceptada"}),
        ("demo_b", {"b_aceptada"}),
        ("demo_o", {"a_presentada", "a_aceptada", "b_aceptada"}),
        ("demo_l", {"a_presentada", "a_aceptada", "b_aceptada"}),
    ],
)
@pytest.mark.parametrize("estado", ["", "aceptada"])
def test_contenido_sin_distinguir_mayusculas_intersecta_estado_y_visibilidad(
    demo_accounts: Any, gastos_busqueda: Any, username: str, expected: set[str], estado: str
) -> None:
    accounts, _ = demo_accounts
    response = _client(accounts, username).get(
        reverse("gastos:lista"), {"q": "sUmOs", "estado": estado}
    )
    assert response.status_code == 200
    if estado:
        expected = {name for name in expected if gastos_busqueda[name].estado == estado}
    assert {s.pk for s in response.context["solicitudes"]} == {
        gastos_busqueda[name].pk for name in expected
    }
    content = response.content.decode()
    assert 'value="sUmOs"' in content
    if estado:
        assert '<option value="aceptada" selected>Aceptada</option>' in content
    assert 'href="/gastos/">Quitar filtros</a>' in content


@pytest.mark.parametrize("q", ["", "   ", "  InSuMoS  "])
def test_espacios_y_texto_vacio_conservan_semantica_del_estado(
    demo_accounts: Any, gastos_busqueda: Any, q: str
) -> None:
    accounts, _ = demo_accounts
    response = _client(accounts).get(reverse("gastos:lista"), {"q": q, "estado": "aceptada"})
    assert list(response.context["solicitudes"]) == [gastos_busqueda["a_aceptada"]]
    assert response.context["filtro_form"].cleaned_data["q"] == q.strip()


def test_busqueda_sin_coincidencias_no_revela_gastos_ajenos(
    demo_accounts: Any, gastos_busqueda: Any
) -> None:
    accounts, _ = demo_accounts
    response = _client(accounts).get(reverse("gastos:lista"), {"q": "exclusivamente ajeno"})
    assert list(response.context["solicitudes"]) == []
    content = response.content.decode()
    assert "No se encontraron solicitudes que coincidan con la búsqueda y los filtros" in content
    assert gastos_busqueda["b_presentada"].concepto not in content


@pytest.mark.parametrize(
    ("username", "texto", "esperadas"),
    [
        ("demo_l", "  alICIA lÓP  ", {"a_presentada", "a_aceptada", "a_rechazada"}),
        ("demo_b", "Alicia López", set()),
        ("demo_l", "demo_b", {"b_aceptada", "b_presentada"}),
        ("demo_l", "demo_a", set()),
    ],
)
def test_busqueda_usa_el_nombre_visible_del_solicitante(
    demo_accounts: Any,
    gastos_busqueda: dict[str, SolicitudGasto],
    username: str,
    texto: str,
    esperadas: set[str],
) -> None:
    accounts, _ = demo_accounts
    solicitante = accounts["demo_a"]
    solicitante.first_name = "María Alicia"
    solicitante.last_name = "López"
    solicitante.save(update_fields=["first_name", "last_name"])

    response = _client(accounts, username).get(reverse("gastos:lista"), {"q": texto})

    assert response.status_code == 200
    assert {s.pk for s in response.context["solicitudes"]} == {
        gastos_busqueda[clave].pk for clave in esperadas
    }


@pytest.mark.parametrize(
    ("username", "registra_pago", "estados_autorizados"),
    [
        ("demo_a", False, set(EstadoSolicitud.values)),
        ("demo_b", False, set()),
        ("demo_l", False, set()),
        ("demo_o", False, {EstadoSolicitud.PRESENTADA, EstadoSolicitud.POSTERGADA}),
        ("demo_l", True, set(EstadoSolicitud.values)),
    ],
)
def test_busqueda_por_correo_respeta_la_visibilidad_en_cada_detalle(
    demo_accounts: Any,
    username: str,
    registra_pago: bool,
    estados_autorizados: set[str],
) -> None:
    accounts, _ = demo_accounts
    titular = accounts["demo_a"]
    titular.email = "contacto-a@example.test"
    titular.save(update_fields=["email"])
    if registra_pago:
        accounts[username].groups.add(Group.objects.get_or_create(name="demo_gastos_pago")[0])
    solicitudes = [
        crear_gasto_sintetico(solicitante=titular, estado=estado)
        for estado in EstadoSolicitud.values
    ]
    client = _client(accounts, username)

    response = client.get(reverse("gastos:lista"), {"q": "CONTACTO-A@"})

    assert response.status_code == 200
    assert {s.estado for s in response.context["solicitudes"]} == estados_autorizados
    if username != "demo_a":
        assert titular.email not in response.content.decode()
    for solicitud in solicitudes:
        detalle = client.get(reverse("gastos:detalle", args=[solicitud.pk]))
        if username == "demo_b":
            assert detalle.status_code == 404
        else:
            assert detalle.status_code == 200
            correo_esperado = titular.email if solicitud.estado in estados_autorizados else ""
            assert detalle.context["detalle_solicitante"]["correo"] == correo_esperado


@pytest.mark.parametrize("query,expected", [("%", "literal_%"), ("_", "literal__")])
def test_porcentaje_y_guion_bajo_son_literales(
    demo_accounts: Any, gastos_busqueda: Any, query: str, expected: str
) -> None:
    accounts, _ = demo_accounts
    solicitante = accounts["demo_a"]
    solicitante.first_name = "Alicia"
    solicitante.email = "alicia@example.invalid"
    solicitante.save(update_fields=["first_name", "email"])
    solicitante.cuenta_local.nombre_completo = "Alicia"
    solicitante.cuenta_local.email = solicitante.email
    solicitante.cuenta_local.save(update_fields=["nombre_completo", "email"])
    literals = {
        name: crear_gasto_sintetico(
            concepto=f"Referencia {character} literal",
            monto_estimado="10.00",
            unidad_requirente="Unidad sintética",
            solicitante=solicitante,
        )
        for name, character in [("literal_%", "%"), ("literal__", "_")]
    }
    response = _client(accounts).get(reverse("gastos:lista"), {"q": query})
    assert list(response.context["solicitudes"]) == [literals[expected]]


@pytest.mark.parametrize("length,valid", [(255, True), (256, False)])
def test_limite_coincide_con_longitud_del_concepto(
    demo_accounts: Any, length: int, valid: bool
) -> None:
    accounts, _ = demo_accounts
    solicitud = crear_gasto_sintetico(
        concepto="x" * 255,
        monto_estimado="10.00",
        unidad_requirente="Unidad sintética",
        solicitante=accounts["demo_a"],
    )
    response = _client(accounts).get(reverse("gastos:lista"), {"q": "x" * length})
    assert response.status_code == 200
    if valid:
        assert list(response.context["solicitudes"]) == [solicitud]
    else:
        assert list(response.context["solicitudes"]) == []
        assert "q" in response.context["filtro_form"].errors
        content = response.content.decode()
        assert "Corregí los filtros" in content
        assert 'id="id_q_error"' in content
        assert "255" in content


def test_estado_invalido_no_se_ignora_aunque_el_texto_coincida(
    demo_accounts: Any, gastos_busqueda: Any
) -> None:
    accounts, _ = demo_accounts
    response = _client(accounts).get(
        reverse("gastos:lista"), {"q": "insumos", "estado": "invalido"}
    )
    assert list(response.context["solicitudes"]) == []
    assert "estado" in response.context["filtro_form"].errors


def test_parametro_repetido_usa_ultimo_valor_validado(
    demo_accounts: Any, gastos_busqueda: Any
) -> None:
    accounts, _ = demo_accounts
    client = _client(accounts)
    url = reverse("gastos:lista")
    response = client.get(url + "?q=insumos&q=mobiliario")
    assert list(response.context["solicitudes"]) == [gastos_busqueda["a_rechazada"]]
    invalid = client.get(url, {"q": ["mobiliario", "x" * 256]})
    assert "q" in invalid.context["filtro_form"].errors
    assert list(invalid.context["solicitudes"]) == []


def test_busqueda_por_numero_exacto_y_prefijo_hash(
    demo_accounts: Any, gastos_busqueda: dict[str, SolicitudGasto]
) -> None:
    accounts, _ = demo_accounts
    client = _client(accounts)
    solicitud = gastos_busqueda["a_presentada"]
    for consulta in (str(solicitud.pk), f"#{solicitud.pk}"):
        response = client.get(reverse("gastos:lista"), {"q": consulta})
        assert response.status_code == 200
        assert list(response.context["solicitudes"]) == [solicitud]

    ajena = gastos_busqueda["b_presentada"]
    response = client.get(reverse("gastos:lista"), {"q": str(ajena.pk)})
    assert list(response.context["solicitudes"]) == []


def test_numero_exacto_se_suma_a_la_coincidencia_de_concepto(
    demo_accounts: Any, gastos_busqueda: dict[str, SolicitudGasto]
) -> None:
    accounts, _ = demo_accounts
    numero = gastos_busqueda["a_presentada"].pk
    literal = crear_gasto_sintetico(
        solicitante=accounts["demo_a"],
        concepto=f"Referencia {numero}",
        monto_estimado="10.00",
        unidad_requirente="Unidad sintética",
    )
    response = _client(accounts).get(reverse("gastos:lista"), {"q": str(numero)})
    assert {s.pk for s in response.context["solicitudes"]} == {numero, literal.pk}


@pytest.mark.parametrize(
    "consulta",
    ["9" * 19, "9" * 100, "#" + "9" * 19, "#" + "9" * 100],
)
def test_numero_fuera_de_rango_no_desborda(
    demo_accounts: Any, gastos_busqueda: dict[str, SolicitudGasto], consulta: str
) -> None:
    accounts, _ = demo_accounts
    response = _client(accounts).get(reverse("gastos:lista"), {"q": consulta})
    assert response.status_code == 200
    assert list(response.context["solicitudes"]) == []


def test_sin_capacidades_no_obtiene_coincidencias(
    demo_accounts: Any, gastos_busqueda: Any
) -> None:
    accounts, _ = demo_accounts
    accounts["demo_a"].groups.clear()
    response = _client(accounts).get(reverse("gastos:lista"), {"q": "insumos"})
    assert response.status_code == 200
    assert list(response.context["solicitudes"]) == []


def test_consulta_combinada_y_recarga_no_escriben_solicitudes_o_decisiones(
    demo_accounts: Any, gastos_busqueda: Any
) -> None:
    accounts, _ = demo_accounts
    decide_expense(
        actor=Actor(
            subject_id=accounts["demo_o"].pk,
            capabilities=frozenset({"gastos.consultar_todas", "gastos.decidir"}),
        ),
        solicitud_id=gastos_busqueda["a_presentada"].pk,
        action="postergar",
        expected_version=0,
        motivo="Revisión sintética posterior",
    )
    before_solicitudes = list(SolicitudGasto.objects.order_by("pk").values())
    before_decisiones = list(DecisionGasto.objects.order_by("pk").values())
    client = _client(accounts)
    params = {"q": "  insumos  ", "estado": "postergada"}
    response = client.get(reverse("gastos:lista"), params)
    reload = client.get(reverse("gastos:lista"), params)
    assert response.status_code == reload.status_code == 200
    # El formulario de salida incorpora un token CSRF enmascarado por respuesta.
    assert list(response.context["solicitudes"]) == list(reload.context["solicitudes"])
    assert list(response.context["solicitudes"]) == [gastos_busqueda["a_presentada"]]
    content = response.content.decode()
    assert (
        '<label for="id_q">Buscar por concepto, número de solicitud, '
        "solicitante, proveedor o CUIT</label>"
    ) in content
    assert 'placeholder="Concepto, #, solicitante, proveedor o CUIT"' in content
    assert 'value="  insumos  "' in content
    assert '<option value="postergada" selected>Postergada</option>' in content
    assert list(SolicitudGasto.objects.order_by("pk").values()) == before_solicitudes
    assert list(DecisionGasto.objects.order_by("pk").values()) == before_decisiones


def test_busqueda_por_proveedor_y_cuit_respeta_spec_013_y_ultima_revision(
    demo_accounts: Any, gastos_busqueda: Any
) -> None:
    """Buscar por titular/CUIT respeta SPEC-013, última revisión y no filtra por CBU."""
    accounts, _ = demo_accounts
    gasto_a = gastos_busqueda["a_aceptada"]
    gasto_b = gastos_busqueda["b_aceptada"]

    # Gasto A tiene 2 revisiones: la vigente reemplaza a la anterior
    RevisionDatosTransferencia.objects.create(
        solicitud=gasto_a,
        numero_revision=1,
        titular_nombre="Proveedor Viejo Descartado",
        identificacion="30-70000001-1",
        cbu_alias="cbu.viejo.secreto",
        correo_comprobante="viejo@proveedor.test",
        centro_costo="LAB",
        actor=accounts["demo_a"],
    )
    RevisionDatosTransferencia.objects.create(
        solicitud=gasto_a,
        numero_revision=2,
        titular_nombre="Droguería Química del Litoral S.R.L.",
        identificacion="30-70987654-3",
        cbu_alias="drogueria.alias.privado.999",
        correo_comprobante="cobros.privados@drogueria.test",
        centro_costo="LAB",
        actor=accounts["demo_a"],
    )
    RevisionDatosTransferencia.objects.create(
        solicitud=gasto_b,
        numero_revision=1,
        titular_nombre="Ferretería Industrial Resistencia S.A.",
        identificacion="30-71122334-5",
        cbu_alias="ferreteria.alias.privado.888",
        correo_comprobante="pagos@ferreteria.test",
        centro_costo="MANT",
        actor=accounts["demo_b"],
    )

    url = reverse("gastos:lista")

    # 1. Operadora solo-decisión (sin gastos.registrar_pago) no filtra proveedor ajeno (SPEC-013)
    client_solo_decision = _client(accounts, "demo_o")
    assert list(client_solo_decision.get(url, {"q": "Droguería"}).context["solicitudes"]) == []
    assert list(client_solo_decision.get(url, {"q": "30709876543"}).context["solicitudes"]) == []

    # 2. Operadora con gastos.registrar_pago busca por nombre, CUIT con y sin guiones
    grupo_pago, _ = Group.objects.get_or_create(name="demo_gastos_pago")
    accounts["demo_o"].groups.add(grupo_pago)
    client_o = _client(accounts, "demo_o")
    resp_nombre = client_o.get(url, {"q": "Droguería"})
    assert list(resp_nombre.context["solicitudes"]) == [gasto_a]
    html_o = resp_nombre.content.decode("utf-8")
    assert "Droguería Química del Litoral S.R.L." in html_o
    assert "30-70987654-3" in html_o
    assert "drogueria.alias.privado.999" not in html_o

    resp_cuit_guion = client_o.get(url, {"q": "30-71122334-5"})
    assert list(resp_cuit_guion.context["solicitudes"]) == [gasto_b]

    resp_cuit_plano = client_o.get(url, {"q": "30711223345"})
    assert list(resp_cuit_plano.context["solicitudes"]) == [gasto_b]

    # No coincide con revisiones históricas reemplazadas ni con CBU/correo bancario
    assert (
        list(client_o.get(url, {"q": "Proveedor Viejo Descartado"}).context["solicitudes"]) == []
    )
    assert (
        list(client_o.get(url, {"q": "drogueria.alias.privado.999"}).context["solicitudes"]) == []
    )
    assert (
        list(client_o.get(url, {"q": "cobros.privados@drogueria.test"}).context["solicitudes"])
        == []
    )

    # 3. Solicitante busca SUS propias solicitudes por proveedor/CUIT, nunca las ajenas
    client_a = _client(accounts, "demo_a")
    assert list(client_a.get(url, {"q": "30709876543"}).context["solicitudes"]) == [gasto_a]
    assert list(client_a.get(url, {"q": "Ferretería"}).context["solicitudes"]) == []

    # 4. Lector global (sin gastos.registrar_pago) no descubre proveedor/CUIT ajenos (SPEC-013)
    client_l = _client(accounts, "demo_l")
    assert list(client_l.get(url, {"q": "Droguería"}).context["solicitudes"]) == []
    assert list(client_l.get(url, {"q": "30-70987654-3"}).context["solicitudes"]) == []
    assert list(client_l.get(url, {"q": "30709876543"}).context["solicitudes"]) == []
    html_l = client_l.get(url).content.decode("utf-8")
    assert "Droguería Química del Litoral S.R.L." not in html_l
    assert "Ferretería Industrial Resistencia S.A." not in html_l
    assert 'placeholder="Concepto, #, nombre o correo"' in html_l

    # 5. Titular propio con rol combinado (presentar + consultar_todas, SIN registrar_pago):
    # ve y busca proveedor/CUIT únicamente en SUS propios trámites, jamás en los de terceros.
    grupo_op, _ = Group.objects.get_or_create(name="demo_operadora")
    accounts["demo_a"].groups.add(grupo_op)
    client_combinado = _client(accounts, "demo_a")
    resp_comb_lista = client_combinado.get(url)
    html_comb = resp_comb_lista.content.decode("utf-8")
    assert {gasto_a, gasto_b}.issubset(set(resp_comb_lista.context["solicitudes"]))
    assert "Droguería Química del Litoral S.R.L." in html_comb
    assert "Ferretería Industrial Resistencia S.A." not in html_comb
    assert list(client_combinado.get(url, {"q": "30709876543"}).context["solicitudes"]) == [
        gasto_a
    ]
    assert list(client_combinado.get(url, {"q": "Ferretería"}).context["solicitudes"]) == []
    assert list(client_combinado.get(url, {"q": "30711223345"}).context["solicitudes"]) == []
