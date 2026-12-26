"""Bandeja, deuda documental y reporte cuatrimestral de gastos."""

import re
from datetime import date
from decimal import Decimal
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce, Concat, Lower, NullIf, Replace, Trim
from django.http import (
    HttpRequest,
    HttpResponse,
    QueryDict,
)
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from comunes.filtros import CLAVES_FILTRO_FECHA, limpiar_subcampos_periodo
from gastos.auth import has_capability
from gastos.catalogos_oficiales import palabras_clave_centro_costo
from gastos.excepciones_deuda import puede_gestionar_excepciones_deuda
from gastos.forms import FiltroEstadoGastoForm, parse_pk_positivo_ascii
from gastos.models import (
    CentroCosto,
    DecisionGasto,
    EstadoSolicitud,
    RevisionDatosTransferencia,
)
from gastos.pendientes_solicitante import (
    condicion_solicitud_incompleta,
    evaluar_informacion_pendiente_solicitante,
    subquery_tiene_datos_transferencia,
    subquery_tiene_respaldo_comercial,
)
from gastos.proyeccion_documental import condicion_revision_documental_pendiente
from gastos.queries import visible_expenses
from gastos.rendicion_mensual import puede_descargar_rendicion_mensual
from gastos.reportes_historicos import resumen_historicos_activos
from gastos.reports import (
    MESES_ES,
    obtener_pendientes_actuales_gastos,
    obtener_reporte_cuatrimestral_gastos,
)
from gastos.services import (
    obtener_deuda_documental_por_titular,
    verificar_deuda_documental_solicitante,
)
from gastos.views_comunes import _enforce_actor, _sanitizar_bandeja

_MAX_ID_SOLICITUD_GASTO = 9_223_372_036_854_775_807


def _numero_de_solicitud_buscado(texto: str) -> int | None:
    """Extrae un número de solicitud sólo si es seguro para el pk BigAutoField."""
    digitos = texto[1:] if texto.startswith("#") else texto
    if len(digitos) > 19 or not (digitos.isascii() and digitos.isdigit()):
        return None
    numero = int(digitos)
    if not numero or numero > _MAX_ID_SOLICITUD_GASTO:
        return None
    return numero


def _digitos_identificacion_buscados(texto: str) -> str | None:
    """Normaliza una consulta tipo CUIT/CUIL quitando guiones, puntos y espacios."""
    limpio = re.sub(r"[\s.\-/]", "", texto)
    if len(limpio) >= 3 and limpio.isascii() and limpio.isdigit():
        return limpio
    return None


def _construir_query_bandeja(
    parametros: QueryDict,
    *,
    incluir_atencion: bool = False,
    estados_compatibles: set[str] | None = None,
    pendientes_compatibles: set[str] | None = None,
    campos_excluidos: set[str] | None = None,
) -> QueryDict:
    """Arma parámetros de la bandeja sin paginación, vacíos ni criterios incompatibles."""
    excluidos = campos_excluidos or set()
    limpios = QueryDict(mutable=True)
    if incluir_atencion:
        limpios["atencion"] = "1"
    for campo in ("q", "estado", "pendiente", "tipo_fecha", *CLAVES_FILTRO_FECHA):
        if campo in excluidos:
            continue
        valor = parametros.get(campo, "")
        if not valor or (campo == "q" and not valor.strip()):
            continue
        if campo == "tipo_fecha" and valor == "presentacion":
            continue
        if (
            campo == "estado"
            and estados_compatibles is not None
            and valor not in estados_compatibles
        ):
            continue
        if (
            campo == "pendiente"
            and pendientes_compatibles is not None
            and valor not in pendientes_compatibles
        ):
            continue
        limpios[campo] = valor
    limpiar_subcampos_periodo(limpios)
    return limpios


def _capacidades_y_condiciones_bandeja(actor):
    """Resuelve capacidades y condiciones de atención/pendientes compartidas por la bandeja."""
    puede_decidir = has_capability(actor, "gastos.decidir")
    puede_registrar_pago = has_capability(actor, "gastos.registrar_pago")
    puede_pagar = puede_registrar_pago and all(
        has_capability(actor, capacidad)
        for capacidad in (
            "gastos.consultar_todas",
            "documentos.ver_metadatos",
            "documentos.incorporar",
        )
    )
    es_operador = puede_decidir or puede_registrar_pago
    puede_presentar = has_capability(actor, "gastos.presentar")
    puede_incorporar = has_capability(actor, "documentos.incorporar")
    revision_documental = condicion_revision_documental_pendiente(actor)

    resumen_deuda = verificar_deuda_documental_solicitante(actor) if puede_presentar else None
    deuda_por_solicitud = (
        {item.solicitud_id: item for item in resumen_deuda.solicitudes_pendientes}
        if resumen_deuda
        else {}
    )

    en_revision = Q(estado__in=(EstadoSolicitud.PRESENTADA, EstadoSolicitud.POSTERGADA))
    sin_pago = Q(estado=EstadoSolicitud.ACEPTADA, pago_externo__isnull=True)
    sin_atp = Q(
        estado=EstadoSolicitud.ACEPTADA,
        pago_externo__monto_retencion_atp__gt=0,
        pago_externo__constancia_atp__isnull=True,
    )
    condiciones_pendiente: dict[str, Q] = {}
    if puede_decidir:
        condiciones_pendiente["decision"] = en_revision & ~Q(solicitante_id=actor.subject_id)
    if puede_pagar:
        condiciones_pendiente["pago"] = sin_pago
        condiciones_pendiente["atp"] = sin_atp
    if puede_presentar:
        condiciones_pendiente["deuda"] = Q(pk__in=deuda_por_solicitud)
        condiciones_pendiente["subsanacion"] = Q(
            estado=EstadoSolicitud.OBSERVADA,
            solicitante_id=actor.subject_id,
            cierre__isnull=True,
        )
        cond_incompleta = condicion_solicitud_incompleta(actor)
        if cond_incompleta is not None:
            condiciones_pendiente["incompleta"] = cond_incompleta
    if revision_documental is not None:
        condiciones_pendiente["revision_documental"] = revision_documental

    ofrece_atencion = bool(condiciones_pendiente)
    atencion = Q(pk__in=[])
    for condicion in condiciones_pendiente.values():
        atencion |= condicion
    if ofrece_atencion:
        condiciones_pendiente["cualquiera"] = atencion

    opciones_pendiente = [
        (clave, etiqueta)
        for clave, etiqueta in (
            ("decision", "Pendiente de decisión"),
            ("subsanacion", "Observada para corregir"),
            ("incompleta", "Información pendiente"),
            ("pago", "Sin pago registrado"),
            ("atp", "Constancia ATP pendiente"),
            ("deuda", "Factura pendiente"),
            ("revision_documental", "Revisión documental pendiente"),
        )
        if clave in condiciones_pendiente
    ]
    return {
        "puede_decidir": puede_decidir,
        "puede_registrar_pago": puede_registrar_pago,
        "puede_pagar": puede_pagar,
        "es_operador": es_operador,
        "puede_presentar": puede_presentar,
        "puede_incorporar": puede_incorporar,
        "revision_documental": revision_documental,
        "resumen_deuda": resumen_deuda,
        "deuda_por_solicitud": deuda_por_solicitud,
        "condiciones_pendiente": condiciones_pendiente,
        "ofrece_atencion": ofrece_atencion,
        "atencion": atencion,
        "opciones_pendiente": opciones_pendiente,
    }


def _aplicar_filtros_bandeja(
    solicitudes,
    *,
    actor,
    parametros: QueryDict,
    ctx: dict,
    ultima_transferencia,
):
    """Aplica el pipeline de filtros de la bandeja (atención, texto, estado, pendiente y fechas)."""
    solo_atencion = parametros.get("atencion") == "1"
    filtro_form = FiltroEstadoGastoForm(
        parametros,
        pendientes=ctx["opciones_pendiente"],
        incluir_proveedor=ctx["puede_registrar_pago"] or ctx["puede_presentar"],
    )
    pendiente = ""
    if filtro_form.is_valid():
        tipo_fecha = filtro_form.cleaned_data["tipo_fecha"]
        if tipo_fecha == "pago":
            solicitudes = filtro_form.filtrar_fecha(
                solicitudes, "pago_externo__fecha_pago", es_date=True
            )
        elif tipo_fecha == "cierre":
            solicitudes = filtro_form.filtrar_fecha(solicitudes, "cierre__fecha_cierre")
        else:
            solicitudes = filtro_form.filtrar_fecha(solicitudes, "fecha_creacion")
        estado = filtro_form.cleaned_data["estado"]
        if estado == "pagada":
            solicitudes = solicitudes.filter(
                estado=EstadoSolicitud.ACEPTADA, pago_externo__isnull=False
            )
        elif estado:
            solicitudes = solicitudes.filter(estado=estado)
        texto = filtro_form.cleaned_data["q"]
        if texto:
            nombre_completo = Trim(
                Concat("solicitante__first_name", Value(" "), "solicitante__last_name")
            )
            solicitudes = solicitudes.alias(
                nombre_solicitante=Coalesce(
                    NullIf(nombre_completo, Value("")), "solicitante__username"
                )
            )
            criterio = Q(concepto__icontains=texto) | Q(nombre_solicitante__icontains=texto)
            numero = _numero_de_solicitud_buscado(texto)
            if numero is not None:
                criterio |= Q(pk=numero)

            correo = Q(solicitante__email__icontains=texto)
            if not ctx["puede_registrar_pago"]:
                # Mismo alcance que el correo del solicitante en el detalle.
                correo_visible = Q(solicitante_id=actor.subject_id)
                if ctx["puede_decidir"]:
                    correo_visible |= ctx["condiciones_pendiente"]["decision"]
                correo &= correo_visible

            # SPEC-013: buscar por proveedor/CUIT solo sobre revisiones visibles
            # (titular propio o gastos.registrar_pago), nunca por CBU ni correo bancario.
            criterio_proveedor = Q(proveedor_titular_vigente__icontains=texto) | Q(
                proveedor_cuit_vigente__icontains=texto
            )
            digitos_cuit = _digitos_identificacion_buscados(texto)
            if digitos_cuit:
                solicitudes = solicitudes.alias(
                    proveedor_cuit_limpio=Replace(
                        Replace(
                            Replace(
                                Coalesce(
                                    Subquery(ultima_transferencia.values("identificacion")[:1]),
                                    Value(""),
                                ),
                                Value("-"),
                                Value(""),
                            ),
                            Value("."),
                            Value(""),
                        ),
                        Value(" "),
                        Value(""),
                    )
                )
                criterio_proveedor |= Q(proveedor_cuit_limpio__icontains=digitos_cuit)
            if not ctx["puede_registrar_pago"]:
                criterio_proveedor &= Q(solicitante_id=actor.subject_id)

            solicitudes = solicitudes.filter(criterio | correo | criterio_proveedor)
        pendiente = filtro_form.cleaned_data["pendiente"]
        if pendiente:
            solicitudes = solicitudes.filter(ctx["condiciones_pendiente"][pendiente])
        elif solo_atencion:
            solicitudes = solicitudes.filter(ctx["atencion"])
    else:
        solicitudes = solicitudes.none()

    return solicitudes, filtro_form, solo_atencion, pendiente


def resolver_queryset_filtrado_bandeja(actor, parametros: QueryDict):
    """Reconstruye el QuerySet exacto de la bandeja filtrada para exportaciones."""
    ctx = _capacidades_y_condiciones_bandeja(actor)
    ultima_transferencia = RevisionDatosTransferencia.objects.filter(
        solicitud_id=OuterRef("pk")
    ).order_by("-numero_revision", "-pk")
    base = visible_expenses(actor).annotate(
        proveedor_titular_vigente=Subquery(ultima_transferencia.values("titular_nombre")[:1]),
        proveedor_cuit_vigente=Subquery(ultima_transferencia.values("identificacion")[:1]),
    )
    return _aplicar_filtros_bandeja(
        base,
        actor=actor,
        parametros=parametros,
        ctx=ctx,
        ultima_transferencia=ultima_transferencia,
    )


class SolicitudGastoListView(View):
    """Listado de solicitudes de gasto visibles para el actor (panel compacto Master-Detail)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        ctx = _capacidades_y_condiciones_bandeja(actor)
        puede_decidir = ctx["puede_decidir"]
        puede_registrar_pago = ctx["puede_registrar_pago"]
        puede_pagar = ctx["puede_pagar"]
        es_operador = ctx["es_operador"]
        puede_presentar = ctx["puede_presentar"]
        puede_incorporar = ctx["puede_incorporar"]
        revision_documental = ctx["revision_documental"]
        resumen_deuda = ctx["resumen_deuda"]
        deuda_por_solicitud = ctx["deuda_por_solicitud"]
        condiciones_pendiente = ctx["condiciones_pendiente"]
        ofrece_atencion = ctx["ofrece_atencion"]
        atencion = ctx["atencion"]

        base_solicitudes = visible_expenses(actor)
        total_atencion = (
            base_solicitudes.filter(atencion).count() if ofrece_atencion else 0
        )

        motivo = DecisionGasto.objects.filter(
            solicitud_id=OuterRef("pk"), estado_resultante=OuterRef("estado")
        ).order_by("-fecha", "-pk").values("motivo")[:1]
        ultima_transferencia = RevisionDatosTransferencia.objects.filter(
            solicitud_id=OuterRef("pk")
        ).order_by("-numero_revision", "-pk")
        solicitudes = base_solicitudes.select_related(
            "centro_costo", "pago_externo", "cierre", "solicitante"
        ).annotate(
            motivo_bandeja=Subquery(motivo),
            proveedor_titular_vigente=Subquery(ultima_transferencia.values("titular_nombre")[:1]),
            proveedor_cuit_vigente=Subquery(ultima_transferencia.values("identificacion")[:1]),
            revision_documental_bandeja=(
                revision_documental if revision_documental is not None else Value(False)
            ),
            tiene_respaldo_comercial_bandeja=subquery_tiene_respaldo_comercial(),
            tiene_datos_transferencia_bandeja=subquery_tiene_datos_transferencia(),
        )
        solicitudes, filtro_form, solo_atencion, pendiente = _aplicar_filtros_bandeja(
            solicitudes,
            actor=actor,
            parametros=request.GET,
            ctx=ctx,
            ultima_transferencia=ultima_transferencia,
        )

        paginator = Paginator(solicitudes, 25)
        page_number = request.GET.get("page") or request.GET.get("pagina")
        page_obj = paginator.get_page(page_number)

        for s in page_obj:
            puede_ver_proveedor_fila = (
                puede_registrar_pago or s.solicitante_id == actor.subject_id
            )
            s.proveedor_visible_bandeja = (
                s.proveedor_titular_vigente
                if puede_ver_proveedor_fila and s.proveedor_titular_vigente
                else ""
            )
            s.proveedor_cuit_visible_bandeja = (
                s.proveedor_cuit_vigente
                if puede_ver_proveedor_fila and s.proveedor_cuit_vigente
                else ""
            )
            s.accion_bandeja = "Ver detalle"
            s.ancla_bandeja = ""
            s.pendiente_bandeja = ""
            s.faltantes_solicitante = ()
            s.cerrada_bandeja = getattr(s, "cierre", None) is not None
            s.pagada_bandeja = (
                s.estado == EstadoSolicitud.ACEPTADA
                and getattr(s, "pago_externo", None) is not None
            )
            if s.cerrada_bandeja:
                continue
            resumen_incompleta = evaluar_informacion_pendiente_solicitante(
                es_solicitante=(s.solicitante_id == actor.subject_id),
                tipo_flujo=s.tipo_flujo,
                estado=s.estado,
                tiene_pago=getattr(s, "pago_externo", None) is not None,
                tiene_cierre=s.cerrada_bandeja,
                tiene_respaldo_comercial=bool(s.tiene_respaldo_comercial_bandeja),
                tiene_datos_transferencia=bool(s.tiene_datos_transferencia_bandeja),
            )
            s.faltantes_solicitante = resumen_incompleta.etiquetas
            s.deuda_documental_bandeja = deuda_por_solicitud.get(s.pk)
            if s.deuda_documental_bandeja:
                s.pendiente_bandeja = "Factura pendiente"
                if puede_incorporar:
                    s.accion_bandeja = "Adjuntar factura"
                    s.ancla_bandeja = "#cargar-respaldo"
                else:
                    s.ancla_bandeja = "#seguimiento-factura"
            elif s.estado == EstadoSolicitud.OBSERVADA and s.solicitante_id == actor.subject_id:
                s.pendiente_bandeja = "Observada para corregir"
                s.accion_bandeja = "Corregir solicitud" if puede_presentar else "Ver detalle"
                s.ancla_bandeja = "#observacion-solicitud"
            elif puede_decidir and s.solicitante_id != actor.subject_id and s.estado in (
                EstadoSolicitud.PRESENTADA, EstadoSolicitud.POSTERGADA,
            ):
                s.pendiente_bandeja = "Pendiente de decisión"
                s.accion_bandeja = "Revisar solicitud"
                s.ancla_bandeja = "#decision-solicitud"
            elif puede_pagar and s.estado == EstadoSolicitud.ACEPTADA:
                pago = getattr(s, "pago_externo", None)
                if pago is None:
                    s.pendiente_bandeja = "Sin pago registrado"
                    s.accion_bandeja = "Revisar pago"
                    s.ancla_bandeja = "#pago-externo"
                elif pago.constancia_atp_pendiente:
                    s.pendiente_bandeja = "Constancia ATP pendiente"
                    s.accion_bandeja = "Ver pago"
                    s.ancla_bandeja = "#pago-externo"
            if s.revision_documental_bandeja and (
                pendiente == "revision_documental"
                or (s.accion_bandeja == "Ver detalle" and not s.deuda_documental_bandeja)
            ):
                s.accion_bandeja = "Revisar respaldos"
                s.ancla_bandeja = "#respaldo-documental"
            if resumen_incompleta.incompleta and s.accion_bandeja == "Ver detalle":
                if (
                    resumen_incompleta.falta_respaldo
                    and resumen_incompleta.faltan_datos_transferencia
                ):
                    if puede_incorporar or puede_presentar:
                        s.accion_bandeja = "Completar datos"
                        s.ancla_bandeja = "#informacion-pendiente"
                elif resumen_incompleta.falta_respaldo and puede_incorporar:
                    s.accion_bandeja = "Cargar respaldo"
                    s.ancla_bandeja = "#cargar-respaldo"
                elif resumen_incompleta.faltan_datos_transferencia and puede_presentar:
                    s.accion_bandeja = "Agregar transferencia"
                    s.ancla_bandeja = "#editar-datos-transferencia"

        parametros = request.GET.copy()
        parametros.pop("page", None)
        parametros.pop("pagina", None)
        if parametros.get("tipo_fecha") == "presentacion":
            parametros.pop("tipo_fecha", None)

        campos_con_error = set(filtro_form.errors.keys())
        claves_fecha_set = set(CLAVES_FILTRO_FECHA)
        if campos_con_error & claves_fecha_set:
            campos_con_error |= claves_fecha_set

        estados_compatibles_atencion: set[str] = set()
        pendientes_compatibles_atencion: set[str] = set()
        if puede_decidir:
            estados_compatibles_atencion.update(
                {EstadoSolicitud.PRESENTADA, EstadoSolicitud.POSTERGADA}
            )
            pendientes_compatibles_atencion.add("decision")
        if puede_pagar:
            estados_compatibles_atencion.update({EstadoSolicitud.ACEPTADA, "pagada"})
            pendientes_compatibles_atencion.update({"pago", "atp"})
        if puede_presentar:
            estados_compatibles_atencion.update(
                {
                    EstadoSolicitud.PRESENTADA,
                    EstadoSolicitud.POSTERGADA,
                    EstadoSolicitud.OBSERVADA,
                    EstadoSolicitud.ACEPTADA,
                    "pagada",
                }
            )
            pendientes_compatibles_atencion.update({"subsanacion", "incompleta", "deuda"})
        if revision_documental is not None:
            estados_compatibles_atencion.update(
                set(EstadoSolicitud.values) - {EstadoSolicitud.RECHAZADA}
            )
            estados_compatibles_atencion.add("pagada")
            pendientes_compatibles_atencion.add("revision_documental")
        if pendientes_compatibles_atencion and "cualquiera" in condiciones_pendiente:
            pendientes_compatibles_atencion.add("cualquiera")

        base_url = reverse("gastos:lista")
        query_criterios = _construir_query_bandeja(parametros)
        tiene_filtros_activos = bool(query_criterios) or bool(filtro_form.errors)
        limpiar_filtros_url = f"{base_url}?atencion=1" if solo_atencion else base_url

        query_tab_todas = _construir_query_bandeja(
            parametros, campos_excluidos=campos_con_error
        )
        query_tab_atencion = _construir_query_bandeja(
            parametros,
            incluir_atencion=True,
            estados_compatibles=estados_compatibles_atencion,
            pendientes_compatibles=pendientes_compatibles_atencion,
            campos_excluidos=campos_con_error,
        )
        url_tab_todas = (
            f"{base_url}?{query_tab_todas.urlencode()}" if query_tab_todas else base_url
        )
        url_tab_atencion = f"{base_url}?{query_tab_atencion.urlencode()}"
        query_zip_bandeja = _construir_query_bandeja(
            parametros, incluir_atencion=solo_atencion
        )
        zip_filtros_ocultos = list(query_zip_bandeja.items())

        return render(
            request,
            "gastos/solicitud_list.html",
            {
                "solicitudes": page_obj,
                "page_obj": page_obj,
                "is_paginated": page_obj.has_other_pages(),
                "filtros_query": parametros.urlencode(),
                "actor": actor,
                "filtro_form": filtro_form,
                "resumen_deuda": resumen_deuda,
                "es_operador": es_operador,
                "puede_presentar": puede_presentar,
                "puede_descargar_rendicion": puede_descargar_rendicion_mensual(actor),
                "zip_filtros_ocultos": zip_filtros_ocultos,
                "solo_atencion": solo_atencion,
                "ofrece_atencion": ofrece_atencion,
                "total_atencion": total_atencion,
                "tiene_filtros_activos": tiene_filtros_activos,
                "limpiar_filtros_url": limpiar_filtros_url,
                "url_tab_todas": url_tab_todas,
                "url_tab_atencion": url_tab_atencion,
                "consulta_bandeja": _sanitizar_bandeja(request.GET.urlencode()),
            },
        )


class DeudaDocumentalGastosView(View):
    """Rendiciones pendientes de compras directas para la consulta global."""

    def get(self, request: HttpRequest) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        if not has_capability(actor, "gastos.consultar_todas"):
            raise PermissionDenied("No tenés permiso para consultar rendiciones por titular.")

        titulares = obtener_deuda_documental_por_titular()
        titular_abierto_id = parse_pk_positivo_ascii(request.GET.get("titular"))
        return render(
            request,
            "gastos/deuda_documental.html",
            {
                "actor": actor,
                "titulares": titulares,
                "titular_abierto_id": titular_abierto_id,
                "puede_gestionar_excepciones": puede_gestionar_excepciones_deuda(actor),
                "total_pendientes": sum(len(titular.tramites) for titular in titulares),
                "total_vencidas": sum(titular.total_vencidas for titular in titulares),
            },
        )


class ReporteCuatrimestralGastosView(View):
    """Vista de agregación directiva de montos solicitados y erogados (GAST-R08)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result

        if not has_capability(actor, "gastos.consultar_todas"):
            raise PermissionDenied(
                "No posee capacidad para consultar el reporte directivo de gastos."
            )

        anio_param = request.GET.get("anio") or request.GET.get("year")
        anio = None
        if anio_param:
            try:
                anio = int(anio_param)
            except (ValueError, TypeError):
                anio = None

        corte = (request.GET.get("corte") or "ANIO").strip().upper()
        mes_raw = (request.GET.get("mes") or "").strip()
        dia_raw = (request.GET.get("dia") or "").strip()
        desde_raw = (request.GET.get("fecha_desde") or "").strip()
        hasta_raw = (request.GET.get("fecha_hasta") or "").strip()

        mes: int | None = None
        if mes_raw:
            try:
                mes_int = int(mes_raw)
                if 1 <= mes_int <= 12:
                    mes = mes_int
            except (ValueError, TypeError):
                mes = None

        def _parse_fecha_local(valor: str) -> date | None:
            if not valor:
                return None
            try:
                parsed = date.fromisoformat(valor)
            except ValueError:
                return None
            return parsed if parsed < date.max else None

        dia = _parse_fecha_local(dia_raw)
        fecha_desde = _parse_fecha_local(desde_raw)
        fecha_hasta = _parse_fecha_local(hasta_raw)

        error_periodo = ""
        if corte == "MES" and mes is None:
            error_periodo = "Seleccioná un mes válido (1 a 12)."
        elif corte == "DIA" and dia is None:
            error_periodo = "Indicá un día válido anterior al 31/12/9999."
        elif corte == "RANGO":
            if fecha_desde is None or fecha_hasta is None:
                error_periodo = (
                    "Completá las fechas Desde y Hasta válidas (anteriores al 31/12/9999)."
                )
            elif fecha_desde > fecha_hasta:
                error_periodo = (
                    "La fecha final tiene que ser igual o posterior a la fecha inicial."
                )

        modalidad = request.GET.get("modalidad") or ""
        centros_costo_opciones = list(CentroCosto.objects.order_by(Lower("nombre"), "pk"))
        for centro in centros_costo_opciones:
            centro.palabras_clave_busqueda = palabras_clave_centro_costo(centro.codigo)
        centro_param = request.GET.get("centro_costo", "").strip()
        centro_costo_id = next(
            (centro.pk for centro in centros_costo_opciones if str(centro.pk) == centro_param),
            None,
        )
        mostrar_sin_actividad = request.GET.get("sin_actividad") == "1"
        reporte = obtener_reporte_cuatrimestral_gastos(
            anio,
            corte="ANIO" if error_periodo else corte,
            modalidad=modalidad,
            centro_costo_id=centro_costo_id,
            centros_costo=centros_costo_opciones,
            mes=mes,
            dia=dia,
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
        )
        centros_costo_top = sorted(
            (centro for centro in reporte.centros_costo if centro.monto_erogado_bruto > 0),
            key=lambda centro: (
                -centro.monto_erogado_bruto,
                centro.nombre.casefold(),
                centro.centro_costo_id or 0,
            ),
        )[:6]
        centros_costo_tabla = [
            centro
            for centro in reporte.centros_costo
            if centro.cantidad_solicitudes
            or centro.cantidad_pagos
            or (centro.centro_costo_id is not None and (mostrar_sin_actividad or centro_costo_id))
        ]

        max_bruto_cuatrimestre = max(
            (c.monto_erogado_bruto for c in reporte.cuatrimestres),
            default=Decimal("0.00"),
        )
        mitad_bruto_cuatrimestre = (max_bruto_cuatrimestre / Decimal("2")).quantize(
            Decimal("0.01")
        )

        anios_selector = tuple(
            sorted(set(reporte.anios_disponibles) | {reporte.anio}, reverse=True)
        )
        if reporte.corte == "MES_ANT":
            hoy_local = timezone.localdate()
            anio_periodo: int | str = (hoy_local.replace(day=1) - timezone.timedelta(days=1)).year
        elif reporte.corte == "DIA" and dia is not None:
            anio_periodo = dia.year
        elif reporte.corte == "RANGO" and fecha_desde is not None and fecha_hasta is not None:
            anio_periodo = (
                fecha_desde.year
                if fecha_desde.year == fecha_hasta.year
                else f"{fecha_desde.year}–{fecha_hasta.year}"
            )
        else:
            anio_periodo = reporte.anio

        extra_periodo_params: dict[str, str] = {}
        if not error_periodo:
            if reporte.corte == "MES" and mes is not None:
                extra_periodo_params["mes"] = str(mes)
            elif reporte.corte == "DIA" and dia is not None:
                extra_periodo_params["dia"] = dia.isoformat()
            elif reporte.corte == "RANGO" and fecha_desde is not None and fecha_hasta is not None:
                extra_periodo_params["fecha_desde"] = fecha_desde.isoformat()
                extra_periodo_params["fecha_hasta"] = fecha_hasta.isoformat()
        extra_periodo_query = f"&{urlencode(extra_periodo_params)}" if extra_periodo_params else ""
        corte_en_formulario = corte if error_periodo else reporte.corte
        es_corte_avanzado = corte_en_formulario not in {"ANIO", "C1", "C2", "C3", "MES_ANT"}
        abrir_mas_filtros = bool(
            modalidad or centro_costo_id or error_periodo or es_corte_avanzado
        )

        return render(
            request,
            "gastos/reporte_cuatrimestral.html",
            {
                "actor": actor,
                "reporte": reporte,
                "anio_seleccionado": reporte.anio,
                "anios_selector": anios_selector,
                "anio_periodo": anio_periodo,
                "corte": reporte.corte,
                "corte_form": corte_en_formulario,
                "mes_seleccionado": mes,
                "meses_opciones": tuple(
                    (idx, nombre.capitalize()) for idx, nombre in enumerate(MESES_ES, start=1)
                ),
                "dia_seleccionado": dia_raw if error_periodo else (dia.isoformat() if dia else ""),
                "fecha_desde_seleccionada": (
                    desde_raw
                    if error_periodo
                    else (fecha_desde.isoformat() if fecha_desde else "")
                ),
                "fecha_hasta_seleccionada": (
                    hasta_raw
                    if error_periodo
                    else (fecha_hasta.isoformat() if fecha_hasta else "")
                ),
                "extra_periodo_query": extra_periodo_query,
                "error_periodo": error_periodo,
                "abrir_mas_filtros": abrir_mas_filtros,
                "modalidad": reporte.modalidad,
                "centro_costo_seleccionado": str(centro_costo_id) if centro_costo_id else "",
                "centros_costo_opciones": centros_costo_opciones,
                "centros_costo_top": centros_costo_top,
                "centros_costo_tabla": centros_costo_tabla,
                "mostrar_sin_actividad": mostrar_sin_actividad,
                "periodo_label": reporte.periodo_label,
                "pendientes_actuales": obtener_pendientes_actuales_gastos(),
                "historicos_resumen": resumen_historicos_activos(),
                "puede_descargar_rendicion": puede_descargar_rendicion_mensual(actor),
                "max_bruto_cuatrimestre": max_bruto_cuatrimestre,
                "mitad_bruto_cuatrimestre": mitad_bruto_cuatrimestre,
            },
            status=400 if error_periodo else 200,
        )
