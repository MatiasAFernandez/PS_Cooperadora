"""Contexto compartido de encabezado, KPIs y accesos directos para Inicio según perfil."""

from __future__ import annotations

from typing import Any

from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.http import HttpRequest
from django.urls import reverse

from avisos.permisos import avisos_autorizados_queryset, puede_acceder_bandeja_avisos
from documentos.models import Documento, RevisionDocumento
from facturacion.models import (
    ComprobanteExterno,
    EstadoSolicitudFacturacion,
    SolicitudFacturacion,
)
from gastos.models import EstadoSolicitud, SolicitudGasto, TipoFlujoGasto
from identidad.models import CuentaLocal
from identidad.services import Actor

_CAPACIDADES_CIRCUITOS = (
    "gastos.presentar",
    "gastos.consultar_propias",
    "gastos.consultar_todas",
    "gastos.decidir",
    "gastos.registrar_pago",
    "facturacion.presentar",
    "facturacion.consultar_propias",
    "facturacion.consultar_todas",
    "identidad.administrar_cuentas",
    "gestion.configurar",
    "gestion.administrar_permisos",
)

_CAPACIDADES_GESTION = frozenset(
    {
        "gastos.consultar_todas",
        "gastos.decidir",
        "gastos.registrar_pago",
        "facturacion.consultar_todas",
        "facturacion.observar",
        "facturacion.registrar_factura_externa",
        "facturacion.verificar_cobro",
        "facturacion.cerrar",
        "identidad.administrar_cuentas",
        "gestion.configurar",
        "gestion.administrar_permisos",
    }
)

_CAPACIDADES_OPERACION_COOPERADORA = frozenset(
    {
        "gastos.decidir",
        "gastos.registrar_pago",
        "facturacion.observar",
        "facturacion.registrar_factura_externa",
        "facturacion.verificar_cobro",
        "facturacion.cerrar",
    }
)

_GRUPO_SLUG = {
    "Trámites": "tramites",
    "Gestión": "gestion",
    "Cuenta": "cuenta",
}


def nombre_saludo(request: HttpRequest, cuenta: CuentaLocal | None = None) -> str:
    """Devolver el nombre visible del usuario con fallback seguro, sin 'Hola, .'."""
    candidatos = [
        cuenta.nombre_completo if cuenta is not None else "",
        request.user.get_full_name() if request.user.is_authenticated else "",
        request.user.get_username() if request.user.is_authenticated else "",
    ]
    for valor in candidatos:
        limpio = (valor or "").strip()
        if limpio:
            return limpio
    return ""


def _puede_pagar_gastos(caps: frozenset[str]) -> bool:
    """Replicar el requisito de capacidades de la bandeja de pagos en /gastos/."""
    return "gastos.registrar_pago" in caps and {
        "gastos.consultar_todas",
        "documentos.ver_metadatos",
        "documentos.incorporar",
    } <= caps


def _metricas_gastos(actor: Actor, *, global_view: bool) -> dict[str, int]:
    """Calcular indicadores agregados de Gastos en una única consulta SQL."""
    if not global_view and actor.subject_id is None:
        return {
            "en_curso": 0,
            "observados": 0,
            "por_decidir": 0,
            "presentadas": 0,
            "aceptadas": 0,
            "listos_para_pagar": 0,
            "facturas_pendientes": 0,
        }

    qs = (
        SolicitudGasto.objects.all()
        if global_view
        else SolicitudGasto.objects.filter(solicitante_id=actor.subject_id)
    )
    ultima_revision = RevisionDocumento.objects.filter(
        documento_id=OuterRef("pk")
    ).order_by("-id")
    facturas_vigentes = Documento.objects.filter(
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        sucesor__isnull=True,
    ).filter(
        Q(solicitud_gasto_id=OuterRef("pk"))
        | Q(solicitud_gasto_id__isnull=True, tramite_base_id=OuterRef("tramite_base_id"))
    )
    facturas_validas = facturas_vigentes.alias(
        ultimo_resultado=Subquery(ultima_revision.values("resultado")[:1])
    ).filter(
        Q(ultimo_resultado__isnull=True)
        | Q(ultimo_resultado=RevisionDocumento.Resultado.ACEPTADO)
    )
    qs = qs.annotate(_tiene_factura_valida=Exists(facturas_validas))
    cond_deuda = Q(
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        pago_externo__isnull=False,
        cierre__isnull=True,
        _tiene_factura_valida=False,
    )

    if global_view:
        cond_decision = Q(
            estado__in=(EstadoSolicitud.PRESENTADA, EstadoSolicitud.POSTERGADA)
        )
        if actor.subject_id is not None:
            cond_decision &= ~Q(solicitante_id=actor.subject_id)
        res = qs.aggregate(
            por_decidir=Count("id", filter=cond_decision),
            presentadas=Count("id", filter=Q(estado=EstadoSolicitud.PRESENTADA)),
            aceptadas=Count("id", filter=Q(estado=EstadoSolicitud.ACEPTADA)),
            listos_para_pagar=Count(
                "id",
                filter=Q(estado=EstadoSolicitud.ACEPTADA, pago_externo__isnull=True),
            ),
            facturas_pendientes=Count("id", filter=cond_deuda),
        )
        return {clave: int(valor or 0) for clave, valor in res.items()}

    res = qs.aggregate(
        en_curso=Count(
            "id",
            filter=Q(cierre__isnull=True) & ~Q(estado=EstadoSolicitud.RECHAZADA),
        ),
        observados=Count(
            "id",
            filter=Q(estado=EstadoSolicitud.OBSERVADA, cierre__isnull=True),
        ),
        facturas_pendientes=Count("id", filter=cond_deuda),
    )
    return {clave: int(valor or 0) for clave, valor in res.items()}


def _metricas_facturacion(actor: Actor, *, global_view: bool) -> dict[str, int]:
    """Calcular indicadores agregados de Facturación en una única consulta SQL."""
    if not global_view and actor.subject_id is None:
        return {"por_emitir": 0, "en_curso": 0, "observadas": 0}

    qs = SolicitudFacturacion.objects.operativas()
    if not global_view:
        qs = qs.filter(tramite_base__solicitante_actor_id=str(actor.subject_id))
        res = qs.aggregate(
            en_curso=Count(
                "id",
                filter=Q(
                    estado__in=(
                        EstadoSolicitudFacturacion.PRESENTADA,
                        EstadoSolicitudFacturacion.OBSERVADA,
                    )
                ),
            ),
            observadas=Count(
                "id",
                filter=Q(estado=EstadoSolicitudFacturacion.OBSERVADA),
            ),
        )
        return {clave: int(valor or 0) for clave, valor in res.items()}

    facturas_emitidas = ComprobanteExterno.objects.filter(
        solicitud_id=OuterRef("pk"),
        tipo=ComprobanteExterno.Tipo.FACTURA,
    )
    qs = qs.annotate(_tiene_factura=Exists(facturas_emitidas))
    res = qs.aggregate(
        por_emitir=Count(
            "id",
            filter=Q(
                estado=EstadoSolicitudFacturacion.PRESENTADA,
                _tiene_factura=False,
            ),
        ),
        en_curso=Count(
            "id",
            filter=Q(
                estado__in=(
                    EstadoSolicitudFacturacion.PRESENTADA,
                    EstadoSolicitudFacturacion.OBSERVADA,
                )
            ),
        ),
    )
    return {clave: int(valor or 0) for clave, valor in res.items()}


def _metricas_cuentas() -> dict[str, int]:
    """Calcular indicadores agregados de cuentas locales en una única consulta SQL."""
    res = CuentaLocal.objects.aggregate(
        altas_pendientes=Count("id", filter=Q(estado=CuentaLocal.Estado.PENDIENTE)),
        usuarios_activos=Count(
            "id",
            filter=Q(estado=CuentaLocal.Estado.APROBADA, user__is_active=True),
        ),
    )
    return {clave: int(valor or 0) for clave, valor in res.items()}


def _avisos_sin_leer(actor: Actor) -> int:
    """Contar avisos autorizados sin leer para el actor sin escribir estado."""
    if actor.subject_id is None:
        return 0
    return int(avisos_autorizados_queryset(actor).filter(leida_en__isnull=True).count())


def _construir_kpi(
    *,
    clave: str,
    etiqueta: str,
    valor: int,
    url: str,
    accionable: bool,
    tono_activo: str = "warn",
    texto_activo: str = "Requiere atención",
    texto_neutro: str | None = None,
) -> dict[str, Any]:
    """Armar un indicador KPI respetando UX-19 (neutro en 0, acento sutil solo si > 0)."""
    activo = accionable and valor > 0
    estado_neutro = (
        texto_neutro
        if texto_neutro is not None
        else ("Al día" if accionable else "Ver listado")
    )
    return {
        "clave": clave,
        "etiqueta": etiqueta,
        "valor": valor,
        "url": url,
        "tono": tono_activo if activo else "neutral",
        "estado_texto": texto_activo if activo else estado_neutro,
    }


def _kpis_y_badges(
    actor: Actor,
    *,
    es_cuenta_local: bool,
    sin_circuitos_operativos: bool,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Construir hasta 4 KPIs reales por perfil y reutilizar conteos en badges sin queries extra."""
    if sin_circuitos_operativos:
        return [], {}

    caps = actor.capabilities
    kpis: list[dict[str, Any]] = []
    badges: dict[str, int] = {}

    tiene_gastos_global = "gastos.consultar_todas" in caps
    tiene_facturacion_global = "facturacion.consultar_todas" in caps
    tiene_admin_cuentas = es_cuenta_local and "identidad.administrar_cuentas" in caps

    if tiene_gastos_global or tiene_facturacion_global:
        if tiene_gastos_global:
            mg = _metricas_gastos(actor, global_view=True)
            puede_decidir = "gastos.decidir" in caps
            puede_pagar = _puede_pagar_gastos(caps)
            puede_gestionar_deuda = (
                puede_decidir
                or puede_pagar
                or "gastos.cerrar" in caps
                or "gastos.gestionar_excepciones_deuda" in caps
            )
            if puede_decidir:
                kpis.append(
                    _construir_kpi(
                        clave="gastos_por_decidir",
                        etiqueta="Gastos por decidir",
                        valor=mg["por_decidir"],
                        url=f"{reverse('gastos:lista')}?pendiente=decision",
                        accionable=True,
                        tono_activo="warn",
                        texto_activo="Por revisar",
                    )
                )
            else:
                kpis.append(
                    _construir_kpi(
                        clave="gastos_presentados",
                        etiqueta="Gastos presentados",
                        valor=mg["presentadas"],
                        url=f"{reverse('gastos:lista')}?estado={EstadoSolicitud.PRESENTADA}",
                        accionable=False,
                    )
                )

            if puede_pagar:
                kpis.append(
                    _construir_kpi(
                        clave="gastos_listos_para_pagar",
                        etiqueta="Listos para pagar",
                        valor=mg["listos_para_pagar"],
                        url=f"{reverse('gastos:lista')}?pendiente=pago",
                        accionable=True,
                        tono_activo="brand",
                        texto_activo="Por pagar",
                    )
                )
            else:
                kpis.append(
                    _construir_kpi(
                        clave="gastos_aceptados",
                        etiqueta="Gastos aceptados",
                        valor=mg["aceptadas"],
                        url=f"{reverse('gastos:lista')}?estado={EstadoSolicitud.ACEPTADA}",
                        accionable=False,
                    )
                )

            # Si el perfil también cubre Facturación y Administración de cuentas,
            # reservamos el 4.° indicador para Altas por aprobar y cubrir los 3 dominios.
            if not (tiene_facturacion_global and tiene_admin_cuentas):
                kpis.append(
                    _construir_kpi(
                        clave="gastos_facturas_pendientes",
                        etiqueta="Facturas definitivas pendientes",
                        valor=mg["facturas_pendientes"],
                        url=reverse("gastos:deuda_documental"),
                        accionable=puede_gestionar_deuda,
                        tono_activo="warn",
                        texto_activo="Por rendir",
                    )
                )

        if tiene_facturacion_global:
            mf = _metricas_facturacion(actor, global_view=True)
            puede_operar_fac = (
                "facturacion.registrar_factura_externa" in caps
                or "facturacion.observar" in caps
            )
            kpis.append(
                _construir_kpi(
                    clave="facturacion_por_emitir",
                    etiqueta="Facturaciones por emitir",
                    valor=mf["por_emitir"],
                    url=f"{reverse('facturacion:lista')}?estado={EstadoSolicitudFacturacion.PRESENTADA}",
                    accionable=puede_operar_fac,
                    tono_activo="warn",
                    texto_activo="Por emitir",
                )
            )
            if not tiene_gastos_global:
                kpis.append(
                    _construir_kpi(
                        clave="facturacion_en_curso",
                        etiqueta="Facturaciones en curso",
                        valor=mf["en_curso"],
                        url=reverse("facturacion:lista"),
                        accionable=False,
                    )
                )

        if tiene_admin_cuentas:
            mc = _metricas_cuentas()
            badges["cuentas_altas"] = mc["altas_pendientes"]
            kpis.append(
                _construir_kpi(
                    clave="cuentas_altas_pendientes",
                    etiqueta="Altas por aprobar",
                    valor=mc["altas_pendientes"],
                    url=reverse("cuentas:altas"),
                    accionable=True,
                    tono_activo="warn",
                    texto_activo="Por aprobar",
                )
            )

    elif tiene_admin_cuentas:
        mc = _metricas_cuentas()
        badges["cuentas_altas"] = mc["altas_pendientes"]
        kpis.append(
            _construir_kpi(
                clave="cuentas_altas_pendientes",
                etiqueta="Altas por aprobar",
                valor=mc["altas_pendientes"],
                url=reverse("cuentas:altas"),
                accionable=True,
                tono_activo="warn",
                texto_activo="Por aprobar",
            )
        )
        kpis.append(
            _construir_kpi(
                clave="cuentas_usuarios_activos",
                etiqueta="Usuarios activos",
                valor=mc["usuarios_activos"],
                url=f"{reverse('cuentas:usuarios')}?estado={CuentaLocal.Estado.APROBADA}&actividad=activa",
                accionable=False,
            )
        )
        if "gastos.consultar_propias" in caps:
            mg = _metricas_gastos(actor, global_view=False)
            kpis.append(
                _construir_kpi(
                    clave="gastos_en_curso",
                    etiqueta="Tus gastos en curso",
                    valor=mg["en_curso"],
                    url=reverse("gastos:lista"),
                    accionable=False,
                )
            )
            kpis.append(
                _construir_kpi(
                    clave="gastos_observados",
                    etiqueta="Observados para corregir",
                    valor=mg["observados"],
                    url=f"{reverse('gastos:lista')}?estado={EstadoSolicitud.OBSERVADA}",
                    accionable="gastos.presentar" in caps,
                    tono_activo="warn",
                    texto_activo="Por corregir",
                )
            )
        elif "facturacion.consultar_propias" in caps:
            mf = _metricas_facturacion(actor, global_view=False)
            kpis.append(
                _construir_kpi(
                    clave="facturacion_en_curso",
                    etiqueta="Tus facturaciones en curso",
                    valor=mf["en_curso"],
                    url=reverse("facturacion:lista"),
                    accionable=False,
                )
            )

    else:
        tiene_gastos_propias = "gastos.consultar_propias" in caps
        tiene_facturacion_propias = "facturacion.consultar_propias" in caps

        if tiene_gastos_propias:
            mg = _metricas_gastos(actor, global_view=False)
            puede_presentar_gastos = "gastos.presentar" in caps
            kpis.append(
                _construir_kpi(
                    clave="gastos_en_curso",
                    etiqueta="Tus gastos en curso",
                    valor=mg["en_curso"],
                    url=reverse("gastos:lista"),
                    accionable=False,
                )
            )
            kpis.append(
                _construir_kpi(
                    clave="gastos_observados",
                    etiqueta="Observados para corregir",
                    valor=mg["observados"],
                    url=f"{reverse('gastos:lista')}?estado={EstadoSolicitud.OBSERVADA}",
                    accionable=puede_presentar_gastos,
                    tono_activo="warn",
                    texto_activo="Por corregir",
                )
            )
            if puede_presentar_gastos:
                kpis.append(
                    _construir_kpi(
                        clave="gastos_facturas_pendientes",
                        etiqueta="Facturas definitivas pendientes",
                        valor=mg["facturas_pendientes"],
                        url=f"{reverse('gastos:lista')}?atencion=1&pendiente=deuda",
                        accionable=True,
                        tono_activo="warn",
                        texto_activo="Por rendir",
                    )
                )

        if tiene_facturacion_propias:
            mf = _metricas_facturacion(actor, global_view=False)
            puede_corregir_fac = "facturacion.corregir" in caps
            tiene_obs_fac = mf["observadas"] > 0 and puede_corregir_fac
            kpis.append(
                _construir_kpi(
                    clave="facturacion_en_curso",
                    etiqueta="Tus facturaciones en curso",
                    valor=mf["en_curso"],
                    url=reverse("facturacion:lista"),
                    accionable=tiene_obs_fac and tiene_gastos_propias,
                    tono_activo="warn",
                    texto_activo="Con observaciones",
                    texto_neutro="Ver listado",
                )
            )
            if not tiene_gastos_propias:
                kpis.append(
                    _construir_kpi(
                        clave="facturacion_observadas",
                        etiqueta="Observadas para corregir",
                        valor=mf["observadas"],
                        url=f"{reverse('facturacion:lista')}?estado={EstadoSolicitudFacturacion.OBSERVADA}",
                        accionable=puede_corregir_fac,
                        tono_activo="warn",
                        texto_activo="Por corregir",
                    )
                )

    if len(kpis) < 4 and puede_acceder_bandeja_avisos(actor):
        no_leidos = _avisos_sin_leer(actor)
        badges["avisos"] = no_leidos
        kpis.append(
            _construir_kpi(
                clave="avisos_sin_leer",
                etiqueta="Avisos sin leer",
                valor=no_leidos,
                url=f"{reverse('avisos:lista')}?estado=no_leidos",
                accionable=True,
                tono_activo="brand",
                texto_activo="Sin leer",
            )
        )

    return kpis[:4], badges


def _encabezado_inicio(
    actor: Actor,
    *,
    cuenta: CuentaLocal | None,
    es_cuenta_local: bool,
    sin_circuitos_operativos: bool,
) -> dict[str, Any]:
    """Construir eyebrow, subtítulo contextual y acciones del encabezado según perfil."""
    caps = actor.capabilities
    es_cooperadora = "gastos.consultar_todas" in caps or "facturacion.consultar_todas" in caps
    es_operacion_cooperadora = bool(caps & _CAPACIDADES_OPERACION_COOPERADORA)
    es_admin = (
        "identidad.administrar_cuentas" in caps
        or "gestion.configurar" in caps
        or "gestion.administrar_permisos" in caps
    )
    es_solicitante = (
        "gastos.presentar" in caps
        or "facturacion.presentar" in caps
        or "gastos.consultar_propias" in caps
        or "facturacion.consultar_propias" in caps
    )

    if es_cooperadora:
        rol_base = "Cooperadora" if es_operacion_cooperadora else "Cooperadora · Consulta"
    elif es_admin:
        rol_base = "Administración"
    elif es_solicitante:
        rol_base = "Solicitante"
    else:
        rol_base = "Cuenta local" if es_cuenta_local else "Cuenta"

    area = (cuenta.area_habitual or "").strip() if cuenta is not None else ""
    segmentos_rol = {parte.strip().casefold() for parte in rol_base.split("·")}
    if area and area.casefold() not in segmentos_rol:
        if rol_base == "Cooperadora · Consulta":
            eyebrow = f"Cooperadora · {area}"
        else:
            eyebrow = f"{rol_base} · {area}"
    else:
        eyebrow = rol_base

    if sin_circuitos_operativos:
        subtitulo = "Consultá el estado de tu cuenta y tus opciones de seguridad."
    elif (
        es_cooperadora
        and es_operacion_cooperadora
        and es_cuenta_local
        and "identidad.administrar_cuentas" in caps
    ):
        subtitulo = "Seguí el estado operativo de gastos, facturación y administración de cuentas."
    elif es_cooperadora and es_operacion_cooperadora:
        subtitulo = "Revisá trámites pendientes, pagos y facturación desde un solo lugar."
    elif es_cooperadora:
        subtitulo = "Consultá el avance de trámites y reportes de Cooperadora."
    elif es_admin:
        if es_cuenta_local and "identidad.administrar_cuentas" in caps:
            subtitulo = "Gestioná altas pendientes, cuentas activas y parámetros del sistema."
        else:
            subtitulo = "Administrá formularios, catálogos y permisos de presentación."
    elif es_solicitante:
        subtitulo = (
            "Seguí tus trámites en curso, resolvé observaciones y presentá nuevas solicitudes."
        )
    else:
        subtitulo = "Accedé rápidamente a los módulos habilitados para tu cuenta."

    accion_primaria: dict[str, str] | None = None
    accion_secundaria: dict[str, str] | None = None

    if not sin_circuitos_operativos:
        if "gastos.presentar" in caps:
            accion_primaria = {
                "etiqueta": "Nueva solicitud de gasto",
                "url": reverse("gastos:presentar"),
                "icono": "plus",
            }
            if (
                es_cuenta_local
                and "facturacion.presentar" in caps
                and not (caps & _CAPACIDADES_GESTION)
            ):
                accion_secundaria = {
                    "etiqueta": "Nueva facturación",
                    "url": reverse("facturacion:presentar"),
                    "icono": "plus",
                }
        elif "facturacion.presentar" in caps:
            accion_primaria = {
                "etiqueta": "Nueva facturación",
                "url": reverse("facturacion:presentar"),
                "icono": "plus",
            }
        elif ("gastos.decidir" in caps or "gastos.registrar_pago" in caps) and (
            "gastos.consultar_todas" in caps or "gastos.consultar_propias" in caps
        ):
            accion_primaria = {
                "etiqueta": "Ir a bandeja de gastos",
                "url": reverse("gastos:lista"),
                "icono": "arrow-right",
            }
        elif "facturacion.consultar_todas" in caps:
            accion_primaria = {
                "etiqueta": "Ir a Facturación",
                "url": reverse("facturacion:lista"),
                "icono": "arrow-right",
            }
        elif "gastos.consultar_todas" in caps:
            accion_primaria = {
                "etiqueta": "Ir a bandeja de gastos",
                "url": reverse("gastos:lista"),
                "icono": "arrow-right",
            }
        elif es_cuenta_local and "identidad.administrar_cuentas" in caps:
            accion_primaria = {
                "etiqueta": "Revisar altas",
                "url": reverse("cuentas:altas"),
                "icono": "arrow-right",
            }
        elif "gestion.configurar" in caps:
            accion_primaria = {
                "etiqueta": "Abrir configuración",
                "url": reverse("gestion:configuracion", args=["GASTO"]),
                "icono": "arrow-right",
            }
        elif "gestion.administrar_permisos" in caps:
            accion_primaria = {
                "etiqueta": "Administrar permisos",
                "url": reverse("gestion:permisos"),
                "icono": "arrow-right",
            }
        elif "gastos.decidir" in caps or "gastos.registrar_pago" in caps:
            accion_primaria = {
                "etiqueta": "Abrir configuración",
                "url": reverse("gastos:gestion_catalogos"),
                "icono": "arrow-right",
            }

    return {
        "perfil_eyebrow": eyebrow,
        "subtitulo_inicio": subtitulo,
        "accion_primaria": accion_primaria,
        "accion_secundaria": accion_secundaria,
    }


def tarjetas_inicio(
    actor: Actor,
    *,
    es_cuenta_local: bool,
    badges: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Construir accesos directos alineados con el sidebar (Trámites, Gestión, Cuenta)."""
    caps = actor.capabilities
    conteos = badges or {}
    tarjetas: list[dict[str, Any]] = []

    def _agregar(
        *,
        grupo: str,
        titulo: str,
        descripcion: str,
        cta: str,
        url: str,
        icono: str,
        badge: int = 0,
    ) -> None:
        tarjetas.append(
            {
                "grupo": grupo,
                "grupo_slug": _GRUPO_SLUG[grupo],
                "titulo": titulo,
                "descripcion": descripcion,
                "cta": cta,
                "url": url,
                "icono": icono,
                "badge": badge if badge > 0 else None,
            }
        )

    # Grupo 1: Trámites
    if "gastos.consultar_todas" in caps:
        _agregar(
            grupo="Trámites",
            titulo="Solicitudes de gasto",
            descripcion="Decisiones, pagos registrados y seguimiento documental.",
            cta="Ir a Gastos",
            url=reverse("gastos:lista"),
            icono="receipt",
        )
    elif "gastos.consultar_propias" in caps:
        _agregar(
            grupo="Trámites",
            titulo="Mis solicitudes de gasto",
            descripcion="Consultá tus pedidos de compra o reintegro y seguí su estado.",
            cta="Ir a Gastos",
            url=reverse("gastos:lista"),
            icono="receipt",
        )
    elif "gastos.presentar" in caps:
        _agregar(
            grupo="Trámites",
            titulo="Presentar solicitud de gasto",
            descripcion="Iniciá un nuevo pedido de compra directa o reintegro ante Cooperadora.",
            cta="Nueva solicitud",
            url=reverse("gastos:presentar"),
            icono="receipt",
        )

    if "facturacion.consultar_todas" in caps:
        _agregar(
            grupo="Trámites",
            titulo="Solicitudes de facturación",
            descripcion="Emisión de comprobantes externos, revisión de respaldos y cobros.",
            cta="Ir a Facturación",
            url=reverse("facturacion:lista"),
            icono="file-text",
        )
    elif "facturacion.consultar_propias" in caps:
        _agregar(
            grupo="Trámites",
            titulo="Mis solicitudes de facturación",
            descripcion="Consultá tus trámites de facturación, comprobantes e informes de cobro.",
            cta="Ir a Facturación",
            url=reverse("facturacion:lista"),
            icono="file-text",
        )
    elif "facturacion.presentar" in caps:
        _agregar(
            grupo="Trámites",
            titulo="Presentar solicitud de facturación",
            descripcion="Cargá los datos necesarios para que Cooperadora emita la factura.",
            cta="Nueva solicitud",
            url=reverse("facturacion:presentar"),
            icono="file-text",
        )

    # Grupo 2: Gestión (mismo orden y nombres que el sidebar)
    if es_cuenta_local and "identidad.administrar_cuentas" in caps:
        _agregar(
            grupo="Gestión",
            titulo="Solicitudes de cuenta",
            descripcion="Evaluá solicitudes de alta pendientes y confirmá su habilitación.",
            cta="Revisar solicitudes",
            url=reverse("cuentas:altas"),
            icono="user-plus",
            badge=conteos.get("cuentas_altas", 0),
        )
        _agregar(
            grupo="Gestión",
            titulo="Usuarios",
            descripcion="Consultá cuentas registradas, datos, perfiles y estado de acceso.",
            cta="Gestionar usuarios",
            url=reverse("cuentas:usuarios"),
            icono="users",
        )

    if "gastos.consultar_todas" in caps or "facturacion.consultar_todas" in caps:
        url_reporte = (
            reverse("gestion:reporte_gastos")
            if "gastos.consultar_todas" in caps
            else reverse("gestion:reporte_facturacion")
        )
        _agregar(
            grupo="Gestión",
            titulo="Reportes",
            descripcion="Resumen económico, compromisos y evolución por período.",
            cta="Ver reportes",
            url=url_reporte,
            icono="bar-chart",
        )

    if (
        "identidad.administrar_cuentas" in caps
        or "gestion.configurar" in caps
        or "gestion.administrar_permisos" in caps
    ):
        _agregar(
            grupo="Gestión",
            titulo="Permisos",
            descripcion="Administrá bloqueos, cupos temporales y reglas de mora por solicitante.",
            cta="Administrar permisos",
            url=reverse("gestion:permisos"),
            icono="shield-check",
        )

    if (
        "gestion.configurar" in caps
        or "gastos.decidir" in caps
        or "gastos.registrar_pago" in caps
    ):
        url_config = (
            reverse("gestion:configuracion", args=["GASTO"])
            if "gestion.configurar" in caps
            else reverse("gastos:gestion_catalogos")
        )
        _agregar(
            grupo="Gestión",
            titulo="Configuración",
            descripcion="Centros de costo, parámetros operativos y campos configurables.",
            cta="Abrir configuración",
            url=url_config,
            icono="sliders",
        )

    # Grupo 3: Cuenta
    if puede_acceder_bandeja_avisos(actor):
        _agregar(
            grupo="Cuenta",
            titulo="Avisos",
            descripcion="Novedades de trámites de Gastos y Facturación.",
            cta="Ver avisos",
            url=reverse("avisos:lista"),
            icono="bell",
            badge=conteos.get("avisos", 0),
        )

    if es_cuenta_local:
        _agregar(
            grupo="Cuenta",
            titulo="Mi cuenta",
            descripcion="Consultá el estado de tu cuenta, tus datos y la seguridad de acceso.",
            cta="Ver mi cuenta",
            url=reverse("cuentas:estado"),
            icono="user",
        )

    return tarjetas


def contexto_inicio(
    request: HttpRequest,
    actor: Actor,
    *,
    cuenta: CuentaLocal | None = None,
    acceso_local: bool = False,
) -> dict[str, object]:
    """Construir el contexto unificado de Inicio para cuentas locales y demo."""
    tiene_circuitos = any(cap in actor.capabilities for cap in _CAPACIDADES_CIRCUITOS)
    sin_circuitos = not tiene_circuitos
    kpis, badges = _kpis_y_badges(
        actor,
        es_cuenta_local=acceso_local,
        sin_circuitos_operativos=sin_circuitos,
    )
    tarjetas = tarjetas_inicio(actor, es_cuenta_local=acceso_local, badges=badges)
    encabezado = _encabezado_inicio(
        actor,
        cuenta=cuenta,
        es_cuenta_local=acceso_local,
        sin_circuitos_operativos=sin_circuitos,
    )
    return {
        "actor": actor,
        "cuenta": cuenta,
        "acceso_local": acceso_local,
        "nombre_saludo": nombre_saludo(request, cuenta),
        "kpis_inicio": kpis,
        "tarjetas_inicio": tarjetas,
        "sin_circuitos_operativos": sin_circuitos,
        **encabezado,
    }
