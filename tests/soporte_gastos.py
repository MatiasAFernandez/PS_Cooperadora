"""Datos sintéticos compartidos por las pruebas de gastos.

Las solicitudes ahora comparten número público y titular con su cabecera. Esta
fábrica reserva el número y crea ambas filas en una transacción para que los
fixtures directos sigan representando gastos válidos sin duplicar la lógica de
producción ni reutilizar cabeceras.
"""

from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from django.db import connection, transaction
from django.http import HttpResponse
from django.test.html import Element, parse_html

from comunes.models import Circuito, TramiteBase
from gastos.models import CentroCosto, EstadoSolicitud, SolicitudGasto


def asegurar_centro_costo_activo(
    codigo: str = "cc-sintetico-default",
    nombre: str = "Centro de costo sintético",
) -> CentroCosto:
    """Obtiene o crea un centro de costo activo para pruebas de alta actual."""
    centro, _ = CentroCosto.objects.get_or_create(
        codigo=codigo,
        defaults={"nombre": nombre, "activo": True},
    )
    if not centro.activo:
        centro.activo = True
        centro.save(update_fields=["activo"])
    return centro


def _elementos_html(nodo: Element, etiqueta: str) -> Iterator[Element]:
    for hijo in nodo.children:
        if isinstance(hijo, Element):
            if hijo.name == etiqueta:
                yield hijo
            yield from _elementos_html(hijo, etiqueta)


def enlace_renderizado(respuesta: HttpResponse, texto: str) -> str:
    html = parse_html(respuesta.content.decode())
    enlace = next(enlace for enlace in _elementos_html(html, "a") if texto in enlace)
    return dict(enlace.attributes)["href"]


def formulario_renderizado(
    respuesta: HttpResponse, ruta: str, *, accion: str | None = None
) -> tuple[str, dict[str, str]]:
    """Recupera campos y destino de un formulario de Gastos para reenviarlo por HTTP."""
    html = parse_html(respuesta.content.decode())
    for formulario in _elementos_html(html, "form"):
        destino = dict(formulario.attributes).get("action", "")
        if urlsplit(destino).path != ruta:
            continue
        if accion is not None and not any(
            dict(boton.attributes).get("value") == accion
            for boton in _elementos_html(formulario, "button")
        ):
            continue

        datos = {}
        for campo in _elementos_html(formulario, "input"):
            atributos = dict(campo.attributes)
            if "name" in atributos:
                datos[atributos["name"]] = atributos.get("value", "")
        for area in _elementos_html(formulario, "textarea"):
            datos[dict(area.attributes)["name"]] = "".join(area.children)
        for selector in _elementos_html(formulario, "select"):
            opciones = [dict(opcion.attributes) for opcion in _elementos_html(selector, "option")]
            seleccion = next((opcion for opcion in opciones if "selected" in opcion), opciones[0])
            datos[dict(selector.attributes)["name"]] = seleccion["value"]
        if accion is not None:
            datos["action"] = accion
        return destino, datos

    raise AssertionError(f"No se encontró un formulario para {ruta} (acción {accion!r}).")


def reservar_numero_solicitud_gasto() -> int:
    """Reserva un número libre, incluso tras fixtures con PK explícita."""
    with connection.cursor() as cursor:
        while True:
            cursor.execute("SELECT nextval(pg_get_serial_sequence('gastos_solicitudgasto', 'id'))")
            numero = cursor.fetchone()[0]
            if not TramiteBase.objects.filter(
                circuito=Circuito.GASTO, numero_publico=numero
            ).exists():
                return numero


def crear_gasto_sintetico(
    *,
    solicitante: Any = None,
    solicitante_id: int | None = None,
    pk: int | None = None,
    tramite_base: TramiteBase | None = None,
    **kwargs: Any,
) -> SolicitudGasto:
    """Crea una solicitud válida con su cabecera sintética y número explícito.

    Acepta los mismos campos de modelo que `SolicitudGasto.objects.create` para
    reemplazar fixtures existentes. `solicitante` o `solicitante_id` son
    obligatorios; una cabecera explícita debe ser coherente con la solicitud.
    """
    if (solicitante is None) == (solicitante_id is None):
        raise ValueError("Indicá exactamente uno de 'solicitante' o 'solicitante_id'.")
    if solicitante is not None:
        solicitante_id = solicitante.pk

    with transaction.atomic():
        numero = pk if pk is not None else reservar_numero_solicitud_gasto()
        if tramite_base is None:
            cc = kwargs.get("centro_costo")
            tramite_base = TramiteBase.objects.create(
                circuito=Circuito.GASTO,
                numero_publico=numero,
                solicitante_actor_id=str(solicitante_id),
                centro_costo_codigo=cc.codigo[:50] if cc else None,
            )
        datos = {
            "concepto": "Gasto sintético de prueba",
            "monto_estimado": Decimal("10.00"),
            "unidad_requirente": "Unidad sintética",
            "estado": EstadoSolicitud.PRESENTADA,
            "version": 0,
        }
        datos.update(kwargs)
        return SolicitudGasto.objects.create(
            pk=numero,
            tramite_base=tramite_base,
            solicitante_id=solicitante_id,
            **datos,
        )
