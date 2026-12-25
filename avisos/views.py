"""Vistas HTTP para la bandeja común de avisos."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any, cast
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import QuerySet
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from avisos.configuracion import PreferenciasAvisosForm
from avisos.eventos_facturacion import FUENTES_FACTURACION, hechos_facturacion_visibles
from avisos.eventos_gasto import (
    hechos_gasto_visibles,
    recordatorios_manuales_gasto_visibles,
    titulo_evento_gasto,
)
from avisos.models import TIPOS_GASTO_CON_ORIGEN, Aviso, TipoAviso
from avisos.permisos import (
    TIPO_EVENTO_PAGO_REGISTRADO,
    avisos_autorizados_queryset,
    puede_acceder_bandeja_avisos,
)
from documentos.models import RevisionDocumento
from gastos.models import DecisionGasto, EventoPagoExterno, MotivoRecordatorioManualGasto
from gastos.recordatorio_manual import (
    DESCRIPCION_MOTIVO_RECORDATORIO,
    ancla_para_motivo_recordatorio,
    titulo_aviso_recordatorio_manual,
)
from identidad.services import Actor, resolve_actor

ESTADOS_VALIDOS = ("todos", "no_leidos")
POR_PAGINA = 25
AVISOS_VISIBLES = 6
AVISOS_RECIENTES_LIMITE = 8
ERROR_PERMISO = "No tenés permiso para consultar avisos."


def _autorizar(request: HttpRequest) -> Actor:
    """Resolver el actor actual y exigir una capacidad de consulta de trámites."""
    actor = resolve_actor(request)
    if not puede_acceder_bandeja_avisos(actor):
        raise PermissionDenied(ERROR_PERMISO)
    return cast(Actor, actor)


def _espera_json(request: HttpRequest) -> bool:
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "").lower()
    )


def _autorizar_lectura(request: HttpRequest, espera_json: bool) -> Actor | JsonResponse:
    if not espera_json:
        return _autorizar(request)
    actor = resolve_actor(request)
    if actor is None:
        return JsonResponse(
            {"ok": False, "error": "Sesión expirada. Volvé a iniciar sesión."}, status=401
        )
    if not puede_acceder_bandeja_avisos(actor):
        return JsonResponse({"ok": False, "error": ERROR_PERMISO}, status=403)
    return actor


def _avisos_del_actor(actor: Actor) -> QuerySet[Aviso]:
    """Devolver avisos del actor autenticado según la matriz compartida por tipo."""
    return avisos_autorizados_queryset(actor)


def _parse_page_number(raw: str | None) -> int | None:
    """Validar un número de página positivo; devuelve None si no es válido."""
    valor = (raw or "").strip()
    if len(valor) > 10 or not valor.isascii() or not valor.isdigit():
        return None
    numero = int(valor)
    return numero if numero >= 1 else None


def _proyectar_avisos(actor: Actor, avisos: Sequence[Aviso]) -> list[dict[str, Any]]:
    """Proyecta metadatos y textos de una secuencia de avisos en consultas acotadas."""
    avisos_lista = list(avisos)
    if not avisos_lista:
        return []

    decision_ids = [
        aviso.decision_id
        for aviso in avisos_lista
        if aviso.tipo == TipoAviso.DECISION_SOLICITUD_GASTO and aviso.decision_id is not None
    ]
    decisiones_por_id = (
        DecisionGasto.objects.only("id", "solicitud_id", "estado_resultante", "fecha").in_bulk(
            decision_ids
        )
        if decision_ids
        else {}
    )
    evento_pago_ids = [
        aviso.evento_pago_id
        for aviso in avisos_lista
        if aviso.tipo == TipoAviso.PAGO_EXTERNO_REGISTRADO
        and aviso.evento_pago_id is not None
    ]
    eventos_pago_por_id = (
        {
            evento["pk"]: evento
            for evento in EventoPagoExterno.objects.filter(pk__in=evento_pago_ids).values(
                "pk", "pago__solicitud_id", "fecha_hora", "tipo_evento"
            )
        }
        if evento_pago_ids
        else {}
    )
    revisiones_ids = [
        aviso.revision_documento_id
        for aviso in avisos_lista
        if aviso.tipo == TipoAviso.FACTURA_OBSERVADA_GASTO
    ]
    fechas_revision_por_id = (
        dict(RevisionDocumento.objects.filter(pk__in=revisiones_ids).values_list("pk", "fecha"))
        if revisiones_ids
        else {}
    )
    ids_facturacion = defaultdict(list)
    ids_gasto = defaultdict(list)
    recordatorio_ids: list[int] = []
    for aviso in avisos_lista:
        if fuente := FUENTES_FACTURACION.get(aviso.tipo):
            ids_facturacion[aviso.tipo].append(getattr(aviso, fuente.campo_aviso))
        elif aviso.tipo in TIPOS_GASTO_CON_ORIGEN:
            ids_gasto[aviso.tipo].append(aviso.origen_gasto_id)
        elif (
            aviso.tipo == TipoAviso.RECORDATORIO_MANUAL_GASTO
            and aviso.origen_gasto_id is not None
        ):
            recordatorio_ids.append(aviso.origen_gasto_id)

    hechos_por_tipo_id = {
        (tipo, hecho["pk"]): hecho
        for tipo, ids in ids_facturacion.items()
        for hecho in hechos_facturacion_visibles(tipo, actor)
        .filter(pk__in=ids)
        .values("pk", "fecha_evento", "numero_visible")
    }
    hechos_gasto_por_tipo_id = {
        (tipo, hecho["pk"]): hecho
        for tipo, ids in ids_gasto.items()
        for hecho in hechos_gasto_visibles(tipo, actor)
        .filter(pk__in=ids)
        .values("pk", "solicitud_aviso_id", "fecha_evento", "es_reemplazo")
    }
    recordatorios_por_id = (
        {
            rec["pk"]: rec
            for rec in recordatorios_manuales_gasto_visibles(actor)
            .filter(pk__in=recordatorio_ids)
            .values("pk", "solicitud_id", "motivo_pendiente", "nota_opcional", "creado_en")
        }
        if recordatorio_ids
        else {}
    )

    items: list[dict[str, Any]] = []
    for aviso in avisos_lista:
        es_decision = aviso.tipo == TipoAviso.DECISION_SOLICITUD_GASTO
        es_pago = aviso.tipo == TipoAviso.PAGO_EXTERNO_REGISTRADO
        es_factura_observada = aviso.tipo == TipoAviso.FACTURA_OBSERVADA_GASTO
        es_respaldo_gasto = aviso.tipo == TipoAviso.RESPALDO_GASTO_INCORPORADO
        es_observacion_facturacion = aviso.tipo == TipoAviso.SOLICITUD_FACTURACION_OBSERVADA
        es_recordatorio_manual = aviso.tipo == TipoAviso.RECORDATORIO_MANUAL_GASTO
        fuente = FUENTES_FACTURACION.get(aviso.tipo)
        resultado_evento = ""
        fecha_evento = None
        numero_visible = aviso.solicitud_id
        titulo_gasto = ""
        motivo_recordatorio = ""
        nota_recordatorio = ""

        if es_decision and aviso.decision_id is not None:
            decision = decisiones_por_id.get(aviso.decision_id)
            if decision is not None and decision.solicitud_id == aviso.solicitud_id:
                resultado_evento = decision.get_estado_resultante_display()
                fecha_evento = decision.fecha
        elif es_pago and aviso.evento_pago_id is not None:
            evento_pago = eventos_pago_por_id.get(aviso.evento_pago_id)
            if (
                evento_pago is not None
                and evento_pago["tipo_evento"] == TIPO_EVENTO_PAGO_REGISTRADO
                and evento_pago["pago__solicitud_id"] == aviso.solicitud_id
            ):
                fecha_evento = evento_pago["fecha_hora"]
        elif es_factura_observada:
            fecha_evento = fechas_revision_por_id.get(aviso.revision_documento_id)
        elif es_recordatorio_manual:
            rec = recordatorios_por_id.get(aviso.origen_gasto_id)
            if rec is None or rec["solicitud_id"] != aviso.solicitud_id:
                continue
            fecha_evento = rec["creado_en"]
            motivo_recordatorio = rec["motivo_pendiente"]
            nota_recordatorio = (rec["nota_opcional"] or "").strip()
            titulo_gasto = titulo_aviso_recordatorio_manual(motivo_recordatorio)
            aviso._ancla_recordatorio_manual = ancla_para_motivo_recordatorio(motivo_recordatorio)
        elif aviso.tipo in TIPOS_GASTO_CON_ORIGEN:
            hecho = hechos_gasto_por_tipo_id.get((aviso.tipo, aviso.origen_gasto_id))
            if hecho is None or hecho["solicitud_aviso_id"] != aviso.solicitud_id:
                continue
            fecha_evento = hecho["fecha_evento"]
            titulo_gasto = titulo_evento_gasto(aviso.tipo, es_reemplazo=hecho["es_reemplazo"])
        elif fuente:
            hecho = hechos_por_tipo_id.get((aviso.tipo, getattr(aviso, fuente.campo_aviso)))
            if hecho is None:
                continue
            fecha_evento = hecho["fecha_evento"]
            numero_visible = hecho["numero_visible"]

        fecha_ref = fecha_evento or aviso.creada_en
        fecha_local = timezone.localtime(fecha_ref)
        fecha_iso = fecha_local.isoformat()
        fecha_texto = fecha_local.strftime("%d/%m/%Y %H:%M")

        if es_decision:
            titulo = f"Decisión registrada: {resultado_evento} (solicitud #{aviso.solicitud_id})"
            detalle = (
                f"Se registró la decisión {resultado_evento} "
                f"sobre la solicitud #{aviso.solicitud_id}."
            )
        elif es_pago:
            titulo = f"Pago externo registrado (solicitud #{aviso.solicitud_id})"
            detalle = f"Se registró un pago externo para la solicitud #{aviso.solicitud_id}."
        elif es_factura_observada:
            titulo = f"Factura observada (solicitud #{aviso.solicitud_id})"
            detalle = "Revisá la observación documental para continuar con el trámite."
        elif es_recordatorio_manual:
            titulo = f"{titulo_gasto} (solicitud #{aviso.solicitud_id})"
            if nota_recordatorio:
                detalle = f"Nota: {nota_recordatorio}"
            else:
                detalle = DESCRIPCION_MOTIVO_RECORDATORIO.get(
                    motivo_recordatorio,
                    "Tenés un pendiente vigente en esta solicitud de gasto.",
                )
        elif titulo_gasto:
            titulo = f"{titulo_gasto} (solicitud #{aviso.solicitud_id})"
            detalle = f"Novedad registrada sobre la solicitud #{aviso.solicitud_id}."
        elif es_observacion_facturacion:
            titulo = f"Solicitud de facturación #{numero_visible} observada"
            detalle = f"Observación registrada en la solicitud de facturación #{numero_visible}."
        elif fuente:
            titulo = f"{fuente.titulo} (solicitud #{numero_visible})"
            detalle = f"Novedad registrada en la solicitud de facturación #{numero_visible}."
        else:
            titulo = f"Nueva solicitud de gasto #{aviso.solicitud_id}"
            detalle = f"Ingresó una nueva solicitud de gasto (#{aviso.solicitud_id})."

        cta_documentos = (
            es_factura_observada
            or es_respaldo_gasto
            or motivo_recordatorio
            in (
                MotivoRecordatorioManualGasto.FACTURA_DEFINITIVA,
                MotivoRecordatorioManualGasto.DOCUMENTACION_RECHAZADA,
            )
        )
        items.append(
            {
                "aviso": aviso,
                "es_decision": es_decision,
                "es_pago": es_pago,
                "es_factura_observada": es_factura_observada,
                "es_respaldo_gasto": es_respaldo_gasto,
                "es_observacion_facturacion": es_observacion_facturacion,
                "es_recordatorio_manual": es_recordatorio_manual,
                "titulo_gasto": titulo_gasto,
                "titulo_facturacion": fuente.titulo if fuente else "",
                "numero_visible": numero_visible,
                "resultado_evento": resultado_evento,
                "fecha_evento": fecha_evento,
                "motivo_recordatorio": motivo_recordatorio,
                "nota_recordatorio": nota_recordatorio,
                "titulo": titulo,
                "detalle": detalle,
                "fecha_iso": fecha_iso,
                "fecha_texto": fecha_texto,
                "url": aviso.get_absolute_url(),
                "cta_texto": "Ver documentos" if cta_documentos else "Ver solicitud",
            }
        )
    return items


@never_cache
@require_GET
def lista(request: HttpRequest) -> HttpResponse:
    """Bandeja personal de avisos con filtro Todos / No leídos y paginación."""
    actor = _autorizar(request)

    base_qs = _avisos_del_actor(actor)
    total_no_leidos = base_qs.filter(leida_en__isnull=True).count()

    if "estado" in request.GET:
        estado = request.GET["estado"]
        if estado not in ESTADOS_VALIDOS:
            return render(
                request,
                "avisos/lista.html",
                {
                    "actor": actor,
                    "estado": "todos",
                    "estado_invalido": True,
                    "avisos": None,
                    "page_obj": None,
                    "total": 0,
                    "total_no_leidos": total_no_leidos,
                },
                status=400,
            )
    else:
        estado = "todos"

    qs = base_qs.filter(leida_en__isnull=True) if estado == "no_leidos" else base_qs

    paginator = Paginator(qs, POR_PAGINA)
    page_obj = paginator.get_page(request.GET.get("page"))
    items_pagina = _proyectar_avisos(actor, page_obj.object_list)

    return render(
        request,
        "avisos/lista.html",
        {
            "actor": actor,
            "estado": estado,
            "estado_invalido": False,
            "avisos": items_pagina,
            "avisos_visibles": items_pagina[:AVISOS_VISIBLES],
            "avisos_restantes": items_pagina[AVISOS_VISIBLES:],
            "page_obj": page_obj,
            "total": paginator.count,
            "total_no_leidos": total_no_leidos,
            "preferencias": PreferenciasAvisosForm(actor=actor),
            "preferencias_abiertas": request.GET.get("seccion") == "preferencias",
        },
    )


@never_cache
@require_GET
def recientes(request: HttpRequest) -> JsonResponse:
    """Devuelve hasta 8 avisos recientes del actor autenticado para el panel emergente."""
    actor = _autorizar_lectura(request, espera_json=True)
    if isinstance(actor, JsonResponse):
        return actor

    base_qs = _avisos_del_actor(actor)
    no_leidos = base_qs.filter(leida_en__isnull=True).count()
    total = base_qs.count()
    items = _proyectar_avisos(actor, list(base_qs[:AVISOS_RECIENTES_LIMITE]))
    lista_url = reverse("avisos:lista")

    return JsonResponse(
        {
            "ok": True,
            "no_leidos": no_leidos,
            "total": total,
            "lista_url": lista_url,
            "lista_no_leidos_url": f"{lista_url}?estado=no_leidos",
            "leer_todos_url": reverse("avisos:leer_todos"),
            "items": [
                {
                    "id": item["aviso"].pk,
                    "titulo": item["titulo"],
                    "detalle": item["detalle"],
                    "fecha_iso": item["fecha_iso"],
                    "fecha_texto": item["fecha_texto"],
                    "leido": item["aviso"].leida_en is not None,
                    "url": item["url"],
                    "leer_url": reverse("avisos:leer", kwargs={"pk": item["aviso"].pk}),
                    "cta_texto": item["cta_texto"],
                }
                for item in items
            ],
        }
    )


@never_cache
@require_POST
def guardar_preferencias(request: HttpRequest) -> HttpResponse:
    actor = _autorizar(request)
    form = PreferenciasAvisosForm(request.POST, actor=actor)
    if not form.fields:
        raise PermissionDenied("Tu cuenta no tiene avisos configurables.")
    if not form.is_valid():
        return HttpResponseBadRequest()
    if form.guardar():
        messages.success(request, "Guardaste tus preferencias de avisos.")
    else:
        messages.warning(
            request, "El formulario de preferencias quedó desactualizado. "
            "Revisá los valores actuales y volvé a guardar.",
        )
    return _volver_a_bandeja(request, preferencias=True)


@never_cache
@require_GET
def contador(request: HttpRequest) -> JsonResponse:
    """Devolver la cantidad de avisos no leídos del actor en formato JSON."""
    actor = _autorizar(request)
    no_leidos = _avisos_del_actor(actor).filter(leida_en__isnull=True).count()
    return JsonResponse({"no_leidos": no_leidos})


@never_cache
@require_POST
def leer(request: HttpRequest, pk: int) -> HttpResponse:
    """Marcar un aviso autorizado como leído de forma idempotente."""
    espera_json = _espera_json(request)
    actor = _autorizar_lectura(request, espera_json)
    if isinstance(actor, JsonResponse):
        return actor

    avisos = _avisos_del_actor(actor)
    try:
        aviso = get_object_or_404(avisos, pk=pk)
    except Http404:
        if not espera_json:
            raise
        return JsonResponse({"ok": False, "error": "Aviso no encontrado."}, status=404)

    ahora = timezone.now()
    actualizados = avisos.filter(pk=aviso.pk, leida_en__isnull=True).update(leida_en=ahora)
    if espera_json:
        return JsonResponse(
            {
                "ok": True,
                "id": aviso.pk,
                "actualizado": bool(actualizados),
                "no_leidos": avisos.filter(leida_en__isnull=True).count(),
            }
        )

    referencia = (
        "de Facturación"
        if aviso.tipo in FUENTES_FACTURACION
        else f"de la solicitud #{aviso.solicitud_id}"
    )

    if actualizados:
        messages.success(
            request,
            f"Aviso {referencia} marcado como leído.",
        )
    else:
        messages.info(
            request,
            f"El aviso {referencia} ya estaba marcado como leído.",
        )

    return _volver_a_bandeja(request)


@never_cache
@require_POST
def leer_todos(request: HttpRequest) -> HttpResponse:
    """Marcar los avisos no leídos del actor con una sola actualización."""
    espera_json = _espera_json(request)
    actor = _autorizar_lectura(request, espera_json)
    if isinstance(actor, JsonResponse):
        return actor

    actualizados = _avisos_del_actor(actor).filter(leida_en__isnull=True).update(
        leida_en=timezone.now()
    )
    if espera_json:
        return JsonResponse({"ok": True, "actualizados": actualizados, "no_leidos": 0})

    if actualizados == 1:
        messages.success(request, "Marcaste 1 aviso como leído.")
    elif actualizados:
        messages.success(request, f"Marcaste {actualizados} avisos como leídos.")
    else:
        messages.info(request, "No tenías avisos sin leer.")

    return _volver_a_bandeja(request, conservar_pagina=request.POST.get("estado") != "no_leidos")


def _volver_a_bandeja(
    request: HttpRequest, *, preferencias=False, conservar_pagina=True
) -> HttpResponse:
    estado = request.POST.get("estado", "todos")
    if estado not in ESTADOS_VALIDOS:
        estado = "todos"
    page_num = _parse_page_number(request.POST.get("page")) if conservar_pagina else None

    params: list[tuple[str, str]] = [("estado", estado)]
    if page_num is not None and page_num > 1:
        params.append(("page", str(page_num)))

    if preferencias:
        params.append(("seccion", "preferencias"))
    destino = f"{reverse('avisos:lista')}?{urlencode(params)}"
    return redirect(f"{destino}#avisos-preferencias" if preferencias else destino)
