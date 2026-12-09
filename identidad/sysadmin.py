"""Datos de identidad institucional y simulación con vínculos de prueba."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from identidad.services import Actor, capacidades_para_grupos


class RespuestaSysadminInvalida(ValueError):
    """El proveedor no entregó los atributos mínimos requeridos."""


@dataclass(frozen=True, slots=True)
class IdentidadSysadmin:
    """Atributos internos de la identidad y su vigencia en el padrón."""

    origen: str
    id_externo: str
    nombre_visible: str
    email: str
    pertenece: bool
    vigente: bool

    def __post_init__(self) -> None:
        textos = (self.origen, self.id_externo, self.nombre_visible, self.email)
        if not all(isinstance(valor, str) and valor.strip() for valor in textos):
            raise RespuestaSysadminInvalida("Faltan atributos de identidad válidos.")
        if not isinstance(self.pertenece, bool) or not isinstance(self.vigente, bool):
            raise RespuestaSysadminInvalida("La pertenencia y la vigencia deben ser booleanas.")
        try:
            validate_email(self.email)
        except ValidationError:
            raise RespuestaSysadminInvalida("El correo informado es inválido.") from None


class ProveedorSysadmin(Protocol):
    def consultar(self, origen: str, id_externo: str) -> IdentidadSysadmin:
        """Obtener los atributos de padrón de un sujeto identificado en su origen."""


class ProveedorSysadminJSON:
    """Lee respuestas JSON sintéticas indexadas por origen y sujeto."""

    def __init__(self, respuestas: Mapping[tuple[str, str], str]) -> None:
        self._respuestas = respuestas

    def consultar(self, origen: str, id_externo: str) -> IdentidadSysadmin:
        try:
            datos = json.loads(self._respuestas[origen, id_externo])
        except (KeyError, ValueError):
            raise RespuestaSysadminInvalida("Respuesta JSON ausente o inválida.") from None
        if not isinstance(datos, dict):
            raise RespuestaSysadminInvalida("La respuesta debe ser un objeto JSON.")

        try:
            return IdentidadSysadmin(
                origen=datos["origen"],
                id_externo=datos["id_externo"],
                nombre_visible=datos["nombre_visible"],
                email=datos["email"],
                pertenece=datos["pertenece"],
                vigente=datos["vigente"],
            )
        except KeyError:
            raise RespuestaSysadminInvalida("La respuesta está incompleta.") from None


@dataclass(frozen=True, slots=True)
class VinculoSysadmin:
    """Sujeto, autorización y grupos locales suministrados por la simulación."""

    subject_id: int
    autorizado: bool = False
    grupos: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ResultadoSimulacionSysadmin:
    estado: Literal["deshabilitada", "invalida", "no_vigente", "pendiente", "autorizada"]
    actor: Actor | None = None


def simular_ingreso_sysadmin(
    proveedor: ProveedorSysadmin,
    *,
    origen: str,
    id_externo: str,
    vinculos: Mapping[tuple[str, str], VinculoSysadmin],
) -> ResultadoSimulacionSysadmin:
    """Resolver un ingreso simulado con datos sintéticos y autorizaciones en memoria."""
    if not settings.SYSADMIN_IDENTITY_ENABLED:
        return ResultadoSimulacionSysadmin("deshabilitada")

    try:
        identidad = proveedor.consultar(origen, id_externo)
    except RespuestaSysadminInvalida:
        return ResultadoSimulacionSysadmin("invalida")

    clave = (identidad.origen, identidad.id_externo)
    if clave != (origen, id_externo):
        return ResultadoSimulacionSysadmin("invalida")
    if not identidad.pertenece or not identidad.vigente:
        return ResultadoSimulacionSysadmin("no_vigente")

    vinculo = vinculos.get(clave)
    if vinculo is None or vinculo.autorizado is not True:
        return ResultadoSimulacionSysadmin("pendiente")

    actor = Actor(
        subject_id=vinculo.subject_id,
        capabilities=capacidades_para_grupos(vinculo.grupos),
        email_registrado=identidad.email,
    )
    return ResultadoSimulacionSysadmin("autorizada", actor)
