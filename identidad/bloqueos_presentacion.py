"""Reglas administrativas compartidas de presentación por circuito."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q

from comunes.models import Circuito, TramiteBase
from identidad.models import AlcanceBloqueoPresentacion, CambioBloqueoPresentacion
from identidad.models import TipoCambioPermiso as Tipo
from identidad.services import GROUP_CAPABILITIES, Actor

MENSAJE_PRESENTACION_BLOQUEADA = (
    "La administración bloqueó las nuevas solicitudes de tu cuenta en este circuito."
)

GRUPOS_POR_CIRCUITO = {
    circuito: tuple(
        grupo for grupo, capacidades in GROUP_CAPABILITIES.items()
        if capacidad in capacidades
    )
    for circuito, capacidad in (
        (Circuito.GASTO, "gastos.presentar"),
        (Circuito.FACTURACION, "facturacion.presentar"),
    )
}


class BloqueoPresentacionDesactualizado(ValidationError):
    pass


@dataclass(frozen=True)
class PermisoPresentacion:
    bloqueo_manual: bool = False
    cupo_restante: int = 0
    perdon_desde: datetime | None = None
    mora_observada: bool = False
    motivo_manual: str = ""
    motivo_habilitacion_anterior: str = ""

    @property
    def manual_impide_presentar(self) -> bool:
        return self.bloqueo_manual and not self.cupo_restante

    @property
    def mensaje_bloqueo_manual(self) -> str | None:
        if not self.manual_impide_presentar:
            return None
        if self.motivo_manual:
            return (
                f"{MENSAJE_PRESENTACION_BLOQUEADA} "
                f"Motivo informado por la administración «{self.motivo_manual}»."
            )
        return MENSAJE_PRESENTACION_BLOQUEADA

    def mensaje_bloqueo_automatico(self, mensaje: str | None) -> str | None:
        if mensaje and self.motivo_habilitacion_anterior:
            return (
                f"{mensaje} Motivo de la última habilitación temporal "
                f"«{self.motivo_habilitacion_anterior}»."
            )
        return mensaje


def circuitos_solicitante(grupos) -> tuple[Circuito, ...]:
    grupos = set(grupos)
    return tuple(
        circuito for circuito, habilitados in GRUPOS_POR_CIRCUITO.items()
        if grupos.intersection(habilitados)
    )


def ultimos_cambios(titulares_ids):
    """Recupera sólo el último evento de cada tipo y alcance por cuenta."""
    resultado = defaultdict(dict)
    eventos = (
        CambioBloqueoPresentacion.objects.filter(titular_id__in=titulares_ids)
        .order_by("titular_id", "alcance", "tipo", "-pk")
        .distinct("titular_id", "alcance", "tipo")
    )
    for evento in eventos:
        resultado[evento.titular_id][(evento.alcance, evento.tipo)] = evento
    return resultado


def revision_administrativa(cambios) -> int:
    return max((e.pk for e in cambios.values() if e.autor_id is not None), default=0)


def _desglosar_cambios_circuito(circuito: Circuito, cambios):
    def ultimo(*tipos):
        return max(
            (cambios[(circuito, tipo)] for tipo in tipos if (circuito, tipo) in cambios),
            key=lambda e: e.pk,
            default=None,
        )

    alcance = max(
        (evento for evento in cambios.values() if evento.tipo == Tipo.ALCANCE),
        key=lambda e: e.pk,
        default=None,
    )
    manual = ultimo(Tipo.BLOQUEO, Tipo.RETIRO, Tipo.PERDON)
    manual_vigente = manual and (alcance is None or manual.pk > alcance.pk)
    motivo_manual = ""
    if manual_vigente:
        bloqueo = manual.tipo == Tipo.BLOQUEO
        if bloqueo:
            motivo_manual = manual.motivo
    else:
        bloqueo = alcance is not None and alcance.alcance in (
            circuito, AlcanceBloqueoPresentacion.AMBOS,
        )
        if bloqueo:
            motivo_manual = alcance.motivo
    perdon = ultimo(Tipo.PERDON)
    automatico = ultimo(Tipo.MORA, Tipo.FIN_MORA)
    cambio = ultimo(Tipo.BLOQUEO, Tipo.CUPO, Tipo.PERDON)
    cambio_cupo = (
        cambio
        if cambio and cambio.tipo == Tipo.CUPO and (alcance is None or cambio.pk > alcance.pk)
        else None
    )
    return (
        bloqueo,
        motivo_manual,
        perdon.fecha if perdon else None,
        bool(automatico and automatico.tipo == Tipo.MORA),
        cambio_cupo,
    )


def calcular_permiso(titular_id, circuito: Circuito, cambios) -> PermisoPresentacion:
    bloqueo, motivo_manual, perdon_desde, mora_observada, cambio_cupo = (
        _desglosar_cambios_circuito(circuito, cambios)
    )
    restantes = 0
    motivo_habilitacion_anterior = ""
    if cambio_cupo is not None:
        solicitudes = TramiteBase.objects.filter(
            circuito=circuito, solicitante_actor_id=str(titular_id),
        ).order_by()
        if circuito == Circuito.FACTURACION:
            solicitudes = solicitudes.filter(
                solicitud_facturacion__fecha_presentacion__gt=cambio_cupo.fecha,
            )
        else:
            solicitudes = solicitudes.filter(creado_en__gt=cambio_cupo.fecha)
        restantes = cambio_cupo.cupo - solicitudes[:cambio_cupo.cupo].count()
        if not restantes:
            motivo_habilitacion_anterior = cambio_cupo.motivo
    return PermisoPresentacion(
        bloqueo_manual=bloqueo,
        cupo_restante=restantes,
        perdon_desde=perdon_desde,
        mora_observada=mora_observada,
        motivo_manual=motivo_manual,
        motivo_habilitacion_anterior=motivo_habilitacion_anterior,
    )


def calcular_permisos_en_lote(circuitos_por_titular, cambios_por_titular):
    """Calcula PermisoPresentacion para múltiples (titular, circuito) en O(1) consultas."""
    base = {}
    cupos_gasto = []
    cupos_facturacion = []
    for titular_id, circuitos in circuitos_por_titular.items():
        cambios = cambios_por_titular.get(titular_id, {})
        for circuito in circuitos:
            circuito = Circuito(circuito)
            datos = _desglosar_cambios_circuito(circuito, cambios)
            base[(titular_id, circuito)] = datos
            cambio_cupo = datos[4]
            if cambio_cupo is not None:
                if circuito == Circuito.FACTURACION:
                    cupos_facturacion.append((titular_id, cambio_cupo))
                else:
                    cupos_gasto.append((titular_id, cambio_cupo))

    usados_gasto: dict[str, int] = {}
    if cupos_gasto:
        condicion = Q()
        for titular_id, cambio_cupo in cupos_gasto:
            condicion |= Q(
                solicitante_actor_id=str(titular_id),
                creado_en__gt=cambio_cupo.fecha,
            )
        usados_gasto = dict(
            TramiteBase.objects.filter(circuito=Circuito.GASTO)
            .filter(condicion)
            .order_by()
            .values_list("solicitante_actor_id")
            .annotate(total=Count("pk"))
        )

    usados_facturacion: dict[str, int] = {}
    if cupos_facturacion:
        condicion = Q()
        for titular_id, cambio_cupo in cupos_facturacion:
            condicion |= Q(
                solicitante_actor_id=str(titular_id),
                solicitud_facturacion__fecha_presentacion__gt=cambio_cupo.fecha,
            )
        usados_facturacion = dict(
            TramiteBase.objects.filter(circuito=Circuito.FACTURACION)
            .filter(condicion)
            .order_by()
            .values_list("solicitante_actor_id")
            .annotate(total=Count("pk"))
        )

    resultado = {}
    for (titular_id, circuito), (
        bloqueo,
        motivo_manual,
        perdon_desde,
        mora_observada,
        cambio_cupo,
    ) in base.items():
        restantes = 0
        motivo_habilitacion_anterior = ""
        if cambio_cupo is not None:
            usados_mapa = (
                usados_facturacion if circuito == Circuito.FACTURACION else usados_gasto
            )
            usados = usados_mapa.get(str(titular_id), 0)
            restantes = max(0, cambio_cupo.cupo - usados)
            if not restantes:
                motivo_habilitacion_anterior = cambio_cupo.motivo
        resultado[(titular_id, circuito)] = PermisoPresentacion(
            bloqueo_manual=bloqueo,
            cupo_restante=restantes,
            perdon_desde=perdon_desde,
            mora_observada=mora_observada,
            motivo_manual=motivo_manual,
            motivo_habilitacion_anterior=motivo_habilitacion_anterior,
        )
    return resultado


def permiso_para_actor(actor: Actor, circuito: Circuito) -> PermisoPresentacion:
    if not (settings.LOCAL_IDENTITY_ENABLED or settings.DEMO_IDENTITY_ENABLED):
        return PermisoPresentacion()
    titular_id = actor.subject_id
    return calcular_permiso(titular_id, circuito, ultimos_cambios([titular_id])[titular_id])


def exigir_presentacion_habilitada(actor: Actor, circuito: Circuito) -> PermisoPresentacion:
    """Debe ejecutarse en la transacción de alta, bajo el mismo bloqueo que la edición."""
    if settings.LOCAL_IDENTITY_ENABLED or settings.DEMO_IDENTITY_ENABLED:
        get_user_model().objects.select_for_update(no_key=True).get(pk=actor.subject_id)
    permiso = permiso_para_actor(actor, circuito)
    if mensaje := permiso.mensaje_bloqueo_manual:
        raise ValidationError(mensaje)
    return permiso


def guardar_observacion_mora(titular_id, circuito, permiso, motivo):
    """Registra transiciones evaluadas bajo el bloqueo del titular."""
    if permiso.mora_observada == bool(motivo):
        return
    CambioBloqueoPresentacion.objects.create(
        titular_id=titular_id,
        alcance=circuito,
        tipo=Tipo.MORA if motivo else Tipo.FIN_MORA,
        motivo=motivo or "La mora automática ya no impide presentar.",
    )


def registrar_cupo_agotado(actor, tramite, permiso):
    resultado = (
        "Vuelve a regir el bloqueo manual."
        if permiso.bloqueo_manual else "Vuelve a regir la regla de mora del circuito."
    )
    CambioBloqueoPresentacion.objects.create(
        titular_id=actor.subject_id, alcance=tramite.circuito, tipo=Tipo.FIN_CUPO,
        motivo=f"La solicitud #{tramite.numero_publico} agotó el cupo. {resultado}",
    )


def observar_mora(actor, circuito, permiso, motivo, evaluar):
    """Audita el bloqueo observado en una entrada de presentación, sin duplicarlo."""
    if permiso.mora_observada == bool(motivo):
        return
    if not (settings.LOCAL_IDENTITY_ENABLED or settings.DEMO_IDENTITY_ENABLED):
        return
    titular_id = actor.subject_id
    with transaction.atomic():
        get_user_model().objects.select_for_update(no_key=True).get(pk=titular_id)
        cambios = ultimos_cambios([titular_id])[titular_id]
        vigente = calcular_permiso(titular_id, circuito, cambios)
        guardar_observacion_mora(titular_id, circuito, vigente, evaluar(vigente))
