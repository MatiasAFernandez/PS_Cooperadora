"""Pantallas Django del recorrido de facturación, con autorización también en servicios."""

import logging
from dataclasses import replace
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import NON_FIELD_ERRORS, PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.http import Http404, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from comunes.actores import resolver_actores_visibles
from comunes.filtros import CLAVES_FILTRO_FECHA, limpiar_subcampos_periodo
from comunes.models import Circuito
from comunes.templatetags.formato_ars import ars
from documentos.policy import ArchivoInvalido, TipoArchivoNoSoportado
from documentos.revision import estado_revision_vigente
from documentos.services import documentos_visibles
from identidad.bloqueos_presentacion import permiso_para_actor
from identidad.services import has_capability, resolve_actor

from .atencion import (
    acciones_inmediatas,
    mensaje_espera,
    puede_tener_atencion,
    solicitudes_atencion,
)
from .choices import ModalidadCobro
from .cobros import puede_corregir_cobro, resumen_cobros
from .comprobantes import puede_registrar_comprobante, resumen_comprobantes
from .consultas import filtrar_solicitudes
from .descarga_documental import puede_descargar_documentacion
from .forms import FiltroFacturacionForm, SolicitudFacturacionForm
from .integraciones.xubio_emision import emision_api_habilitada
from .models import (
    ComprobanteExterno,
    EstadoItemLoteXubio,
    ItemLoteExportacionXubio,
    ModoLoteXubio,
    VinculoComprobanteXubio,
)
from .models import EstadoSolicitudFacturacion as Estado
from .mora import evaluar_mora_facturacion
from .permissions import (
    ObjetoNoVisibleError,
    filtrar_solicitudes_visibles,
    verificar_accion,
)
from .seguimiento import (
    diagnostico_visible,
    importes_cobro,
    respaldo_actual,
    respaldos_retirados_sin_uso,
    respaldos_solo_rectificados,
)
from .workflow import (
    ConflictoConcurrenciaError,
    corregir_solicitud_facturacion,
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from .zip_bandeja import CATEGORIAS_VALIDAS, CATEGORIAS_ZIP

logger = logging.getLogger(__name__)

_TIPOS_VERSION = {
    "PRESENTACION": "Presentación inicial",
    "OBSERVACION": "Observación",
    "CORRECCION": "Corrección",
    "CIERRE": "Cierre",
    "ANULACION": "Anulación",
}
_PROCEDENCIAS_COBRO = {
    "SOLICITANTE": "Solicitante",
    "INTERNO_COOPERADORA": "Cooperadora",
}


def _marcar_campos_invalidos(form):
    """Agrega aria-invalid y aria-describedby en campos con errores de validación."""
    if form is None or not getattr(form, "errors", None):
        return
    for nombre in form.errors:
        if nombre in form.fields:
            campo = form.fields[nombre]
            campo.widget.attrs["aria-invalid"] = "true"
            id_campo = form[nombre].id_for_label
            if id_campo:
                actual = campo.widget.attrs.get("aria-describedby", "")
                id_err = f"{id_campo}_error"
                if id_err not in actual.split():
                    campo.widget.attrs["aria-describedby"] = f"{actual} {id_err}".strip()


def _actores_visibles(actor, solicitud, *, comprobantes, cobros, historial):
    """Resuelve nombres legibles para perfiles internos y rótulos neutrales para solicitantes."""
    ids_texto = {str(evento.actor_id) for evento in historial if evento.actor_id is not None}
    for comprobante in comprobantes:
        if comprobante.actor_id is not None:
            ids_texto.add(str(comprobante.actor_id))
    for cobro in cobros:
        if cobro.actor_id is not None:
            ids_texto.add(str(cobro.actor_id))
        if cobro.resultado != "PENDIENTE":
            try:
                verif = cobro.verificacion
            except Exception:  # noqa: BLE001
                verif = None
            if verif is not None and verif.actor_id is not None:
                ids_texto.add(str(verif.actor_id))

    return resolver_actores_visibles(
        ids_texto,
        puede_ver_internos=has_capability(actor, "facturacion.consultar_todas"),
        titular_actor_id=solicitud.tramite_base.solicitante_actor_id,
    )


class FacturacionView(View):
    def dispatch(self, request, *args, **kwargs):
        self.actor = resolve_actor(request)
        if self.actor is None:
            if settings.LOCAL_IDENTITY_ENABLED and not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            raise PermissionDenied
        try:
            return super().dispatch(request, *args, **kwargs)
        except ObjetoNoVisibleError as exc:
            raise Http404 from exc
        except ConflictoConcurrenciaError as exc:
            return render(
                request,
                "facturacion/error.html",
                {
                    "actor": self.actor,
                    "error": str(exc),
                },
                status=409,
            )
        except (DatabaseError, OSError):
            logger.exception("Fallo de persistencia en facturación; revisar registro privado.")
            return render(
                request,
                "facturacion/error.html",
                {
                    "actor": self.actor,
                    "error": (
                        "No pudimos confirmar la operación. "
                        "Consultá el trámite antes de reintentar."
                    ),
                },
                status=503,
            )

    def objeto(self, numero):
        solicitud = filtrar_solicitudes_visibles(self.actor).filter(pk=numero).first()
        if solicitud is None:
            raise Http404
        return solicitud


def _version_post(request):
    try:
        version = int(request.POST.get("version_esperada", ""))
        if version < 1:
            raise ValueError
        return version
    except ValueError as exc:
        raise ValidationError("Falta una versión válida. Recargá el formulario.") from exc


def _mensaje_archivo(exc, *, solo_pdf=False):
    if isinstance(exc, TipoArchivoNoSoportado):
        formatos = "PDF (.pdf)" if solo_pdf else "PDF (.pdf), JPEG (.jpg, .jpeg) o PNG (.png)"
        return f"Tipo de archivo no soportado. Adjuntá un archivo en formato {formatos}."
    return str(exc)


def _errores(form, exc, *, campo_archivo=None):
    """Combina errores del servicio sin repetir los que ya produjo el formulario."""
    if isinstance(exc, ArchivoInvalido) and campo_archivo in form.fields:
        mensaje = _mensaje_archivo(exc, solo_pdf=campo_archivo == "archivo_pdf")
        errores = {campo_archivo: [mensaje]}
    elif hasattr(exc, "message_dict"):
        errores = exc.message_dict
    else:
        errores = {
            NON_FIELD_ERRORS: exc.messages if isinstance(exc, ValidationError) else [str(exc)]
        }
    for field, mensajes in errores.items():
        destino = field if field in form.fields else None
        for mensaje in mensajes:
            if mensaje not in form.errors.get(destino or NON_FIELD_ERRORS, []):
                form.add_error(destino, mensaje)


def _version_visible(datos):
    """Etiquetas del formulario; el esquema JSON no forma parte de la interfaz."""
    if not datos:
        return []
    filas = []
    for campo, field in SolicitudFacturacionForm.base_fields.items():
        if campo not in datos:
            continue
        valor = datos[campo]
        if campo == "presento_comprobante_pago":
            valor = "Sí" if valor else "No"
        elif campo in {"importe_factura", "importe_operacion_declarado"}:
            valor = ars(valor)
        elif hasattr(field, "choices"):
            valor = dict(field.choices).get(valor, valor)
        filas.append((field.label, valor))
    return filas


_CAMPOS_SOLO_OPERADOR = frozenset(
    {"origen", "evento", "centro_costo", "solicitante", "receptor"}
)
_CLAVES_FILTRO_BANDEJA = (
    "q",
    "estado",
    "origen",
    "evento",
    "centro_costo",
    "solicitante",
    "receptor",
    "tipo_fecha",
    *CLAVES_FILTRO_FECHA,
)
_CLAVES_BANDEJA_FACTURACION = frozenset(
    {
        "atencion",
        *_CLAVES_FILTRO_BANDEJA,
        "page",
        "pagina",
    }
)


def _sanitizar_bandeja(raw: str | None) -> str:
    """Valida la query de retorno hacia `facturacion:lista` para evitar open-redirects."""
    if not isinstance(raw, str):
        return ""
    texto = raw.strip()
    if not texto or len(texto) > 2048:
        return ""
    if any(ch in texto for ch in ("\r", "\n", "\x00")):
        return ""
    if texto.startswith(("/", "\\", "?")) or "://" in texto:
        return ""
    limpio = QueryDict(mutable=True)
    for clave, valor in parse_qsl(texto, keep_blank_values=False):
        if clave not in _CLAVES_BANDEJA_FACTURACION:
            continue
        if any(ch in valor for ch in ("\r", "\n", "\x00")):
            continue
        limpio.appendlist(clave, valor)
    return limpio.urlencode()


def _bandeja_param(request) -> str:
    """Lee y sanitiza `?bandeja=` desde POST o GET."""
    raw = request.POST.get("bandeja") or request.GET.get("bandeja") or ""
    return _sanitizar_bandeja(raw)


def _query_bandeja(bandeja: str) -> str:
    """Devuelve `bandeja=<encoded>` listo para enlaces de detalle y subformularios."""
    limpia = _sanitizar_bandeja(bandeja)
    return urlencode({"bandeja": limpia}) if limpia else ""


def _url_con_bandeja(url: str, bandeja: str) -> str:
    """Agrega `?bandeja=...` a una URL relativa interna preservando query y fragmento."""
    limpia = _sanitizar_bandeja(bandeja)
    if not limpia or not url:
        return url
    partes = urlsplit(url)
    if partes.scheme or partes.netloc or not partes.path.startswith("/"):
        return url
    qs = QueryDict(partes.query, mutable=True)
    qs["bandeja"] = limpia
    return urlunsplit(("", "", partes.path, qs.urlencode(), partes.fragment))


def _url_detalle(numero, bandeja: str = "", *, fragment: str = "") -> str:
    """Arma la URL del detalle de solicitud preservando `?bandeja=` validado."""
    url = reverse("facturacion:detalle", kwargs={"numero": numero})
    query = _query_bandeja(bandeja)
    if query:
        url = f"{url}?{query}"
    if fragment:
        url = f"{url}#{fragment}"
    return url


def _redirigir_detalle(numero, bandeja: str = "", *, fragment: str = ""):
    """Redirige a `facturacion:detalle` conservando `?bandeja=` sanitizado."""
    return redirect(_url_detalle(numero, bandeja, fragment=fragment))


def _construir_query_bandeja(
    parametros: QueryDict,
    *,
    incluir_atencion: bool = False,
    estados_compatibles: set[str] | None = None,
    campos_excluidos: set[str] | None = None,
) -> QueryDict:
    """Arma parámetros de la bandeja sin paginación, vacíos ni criterios incompatibles."""
    excluidos = campos_excluidos or set()
    limpios = QueryDict(mutable=True)
    if incluir_atencion:
        limpios["atencion"] = "1"
    for campo in _CLAVES_FILTRO_BANDEJA:
        if campo in excluidos:
            continue
        valor = parametros.get(campo, "")
        if not valor or (campo in {"q", "solicitante", "receptor"} and not valor.strip()):
            continue
        if campo == "tipo_fecha" and valor == "presentacion":
            continue
        if (
            campo == "estado"
            and estados_compatibles is not None
            and valor not in estados_compatibles
        ):
            continue
        limpios[campo] = valor
    limpiar_subcampos_periodo(limpios)
    return limpios


def contexto_bandeja_facturacion(
    actor,
    parametros_entrada: QueryDict,
    *,
    zip_error: str = "",
    zip_categorias=None,
    zip_seleccionadas=None,
) -> dict:
    por_circuito = has_capability(actor, "facturacion.consultar_todas")
    puede_presentar = has_capability(actor, "facturacion.presentar")
    puede_descargar_zip = puede_descargar_documentacion(actor)
    ofrece_atencion = puede_tener_atencion(actor)
    solo_atencion = parametros_entrada.get("atencion") == "1"

    filtro = FiltroFacturacionForm(parametros_entrada, incluir_eventos=por_circuito)
    visibles = filtrar_solicitudes_visibles(actor)
    consulta = filtrar_solicitudes(visibles, filtro, por_circuito=por_circuito)

    atencion = solicitudes_atencion(actor, visibles) if ofrece_atencion else []
    total_atencion = len(atencion)
    mapa_atencion = {tarjeta["solicitud"].pk: tarjeta for tarjeta in atencion}

    if solo_atencion:
        pks_filtrados = set(consulta.values_list("pk", flat=True)) if atencion else set()
        origen_pagina = [
            tarjeta["solicitud"]
            for tarjeta in atencion
            if tarjeta["solicitud"].pk in pks_filtrados
        ]
    else:
        origen_pagina = consulta.prefetch_related(
            "comprobantes", "cobros__verificacion__rectificacion"
        ).order_by("-fecha_presentacion", "-pk")

    page_number = parametros_entrada.get("page") or parametros_entrada.get("pagina")
    pagina = Paginator(origen_pagina, 25).get_page(page_number)

    consulta_bandeja = _sanitizar_bandeja(parametros_entrada.urlencode())
    for solicitud in pagina:
        info = mapa_atencion.get(solicitud.pk)
        if info:
            accion = info["accion"]
            solicitud.accion_bandeja = (
                replace(accion, url=_url_con_bandeja(accion.url, consulta_bandeja))
                if consulta_bandeja
                else accion
            )
        else:
            solicitud.accion_bandeja = None
        solicitud.cierre_mes_bandeja = bool(info and info["cierre_mes"])
        solicitud.importes_bandeja = importes_cobro(
            solicitud.comprobantes.all(), solicitud.cobros.all()
        )

    resumenes = [(solicitud, solicitud.importes_bandeja) for solicitud in pagina]

    parametros = parametros_entrada.copy()
    parametros.pop("page", None)
    parametros.pop("pagina", None)
    if parametros.get("tipo_fecha") == "presentacion":
        parametros.pop("tipo_fecha", None)
    if not por_circuito:
        for campo_op in _CAMPOS_SOLO_OPERADOR:
            parametros.pop(campo_op, None)

    campos_con_error = set(filtro.errors.keys())
    claves_fecha_set = set(CLAVES_FILTRO_FECHA)
    if campos_con_error & claves_fecha_set:
        campos_con_error |= claves_fecha_set
    campos_excluidos_tabs = set(campos_con_error)
    if not por_circuito:
        campos_excluidos_tabs |= set(_CAMPOS_SOLO_OPERADOR)

    estados_compatibles_atencion = (
        {"PRESENTADA", "FACTURADA_PENDIENTE_COBRO", "COBRADA_EN_REVISION", "CERRADA"}
        if por_circuito
        else {
            "PRESENTADA",
            "OBSERVADA",
            "FACTURADA_PENDIENTE_COBRO",
            "COBRADA_EN_REVISION",
            "CERRADA",
        }
    )

    base_url = reverse("facturacion:lista")
    query_criterios = _construir_query_bandeja(
        parametros,
        campos_excluidos=set() if por_circuito else set(_CAMPOS_SOLO_OPERADOR),
    )
    tiene_filtros_activos = bool(query_criterios) or bool(filtro.errors)
    limpiar_filtros_url = f"{base_url}?atencion=1" if solo_atencion else base_url

    query_tab_todas = _construir_query_bandeja(
        parametros, campos_excluidos=campos_excluidos_tabs
    )
    query_tab_atencion = _construir_query_bandeja(
        parametros,
        incluir_atencion=True,
        estados_compatibles=estados_compatibles_atencion,
        campos_excluidos=campos_excluidos_tabs,
    )
    url_tab_todas = (
        f"{base_url}?{query_tab_todas.urlencode()}" if query_tab_todas else base_url
    )
    url_tab_atencion = f"{base_url}?{query_tab_atencion.urlencode()}"

    query_zip = _construir_query_bandeja(
        parametros,
        incluir_atencion=solo_atencion,
        campos_excluidos=set() if por_circuito else set(_CAMPOS_SOLO_OPERADOR),
    )
    zip_filtros_ocultos = list(query_zip.items())
    if page_number:
        zip_filtros_ocultos.append(("page", str(page_number)))

    return {
        "actor": actor,
        "pagina": pagina,
        "is_paginated": pagina.has_other_pages(),
        "filtro_form": filtro,
        "filtros_query": parametros.urlencode(),
        "atencion": atencion,
        "resumenes": resumenes,
        "es_operador": por_circuito,
        "puede_presentar": puede_presentar,
        "puede_registrar_comprobante": puede_registrar_comprobante(actor),
        "puede_descargar_documentacion": puede_descargar_zip,
        "ofrece_atencion": ofrece_atencion,
        "solo_atencion": solo_atencion,
        "total_atencion": total_atencion,
        "tiene_filtros_activos": tiene_filtros_activos,
        "limpiar_filtros_url": limpiar_filtros_url,
        "url_tab_todas": url_tab_todas,
        "url_tab_atencion": url_tab_atencion,
        "consulta_bandeja": consulta_bandeja,
        "zip_categorias_opciones": CATEGORIAS_ZIP,
        "zip_categorias_activas": (
            CATEGORIAS_VALIDAS if zip_categorias is None else frozenset(zip_categorias)
        ),
        "zip_seleccionadas": (
            frozenset(str(x) for x in zip_seleccionadas) if zip_seleccionadas else frozenset()
        ),
        "zip_error": zip_error,
        "zip_filtros_ocultos": zip_filtros_ocultos,
    }


class ListaSolicitudesView(FacturacionView):
    def get(self, request):
        if not any(
            has_capability(self.actor, c)
            for c in (
                "facturacion.consultar_todas",
                "facturacion.consultar_propias",
            )
        ):
            raise PermissionDenied
        return render(
            request,
            "facturacion/lista.html",
            contexto_bandeja_facturacion(self.actor, request.GET),
        )


def _nombre_solicitante_inicial(request, actor) -> str:
    """Resuelve el nombre inicial editable del solicitante a partir de la cuenta del actor."""
    usuario = getattr(request, "user", None)
    if not (
        usuario is not None
        and getattr(usuario, "is_authenticated", False)
        and str(getattr(usuario, "pk", "")) == str(actor.subject_id)
    ):
        try:
            usuario = (
                get_user_model()
                .objects.select_related("cuenta_local")
                .filter(pk=actor.subject_id)
                .first()
            )
        except (ValueError, TypeError):
            usuario = None
    if usuario is None:
        return ""
    cuenta = getattr(usuario, "cuenta_local", None)
    candidato = str(getattr(cuenta, "nombre_completo", "") or "").strip()
    if not candidato:
        obtener_completo = getattr(usuario, "get_full_name", None)
        if callable(obtener_completo):
            candidato = str(obtener_completo() or "").strip()
    if not candidato:
        obtener_username = getattr(usuario, "get_username", None)
        if callable(obtener_username):
            candidato = str(obtener_username() or "").strip()
    return " ".join(candidato.split())[:200]


class PresentarSolicitudView(FacturacionView):
    def _capacidad(self):
        if not has_capability(self.actor, "facturacion.presentar"):
            raise PermissionDenied

    def get(self, request):
        self._capacidad()
        permiso = permiso_para_actor(self.actor, Circuito.FACTURACION)
        mora = evaluar_mora_facturacion(self.actor, permiso)
        motivo = permiso.mensaje_bloqueo_manual or permiso.mensaje_bloqueo_automatico(mora)
        if motivo:
            return render(request, "comunes/presentacion_bloqueada.html", {
                "actor": self.actor,
                "mensaje": motivo,
                "url_listado": "facturacion:lista",
                "circuito": "Facturación",
            }, status=403)
        nombre_inicial = _nombre_solicitante_inicial(request, self.actor)
        initial = {"nombre_solicitante": nombre_inicial} if nombre_inicial else None
        return self.mostrar(
            request,
            SolicitudFacturacionForm(initial=initial),
            emitir_token(self.actor),
        )

    def mostrar(self, request, form, token, status=200):
        _marcar_campos_invalidos(form)
        bandeja = _bandeja_param(request)
        return render(
            request,
            "facturacion/formulario.html",
            {
                "actor": self.actor,
                "form": form,
                "token": token,
                "titulo": "Presentar solicitud de facturación",
                "fecha_hoy_local": timezone.localdate().isoformat(),
                "bandeja_actual": bandeja,
                "bandeja_query": _query_bandeja(bandeja),
            },
            status=status,
        )

    def post(self, request):
        self._capacidad()
        bandeja = _bandeja_param(request)
        token = request.POST.get("token_presentacion", "")
        form = SolicitudFacturacionForm(request.POST, request.FILES)
        # El servicio mantiene precedencia de token antes de datos, aun si el form falla.
        try:
            solicitud = presentar_solicitud_facturacion(
                actor=self.actor,
                datos=request.POST,
                token_presentacion=token,
                archivo_comprobante=request.FILES.get("archivo_comprobante"),
                archivos_adicionales=request.FILES,
            )
        except (ValidationError, ArchivoInvalido) as exc:
            form.is_valid()
            _errores(form, exc, campo_archivo="archivo_comprobante")
            return self.mostrar(request, form, token, 400)
        return _redirigir_detalle(solicitud.pk, bandeja)


def _observacion_del_aviso(eventos, observacion):
    """Busca la observación referenciada entre los eventos de la solicitud visible."""
    if not observacion or not observacion.isdecimal():
        return None
    try:
        evento_id = int(observacion)
    except ValueError:
        return None
    return next(
        (
            evento
            for evento in eventos
            if evento.pk == evento_id and evento.tipo_evento == "OBSERVACION"
        ),
        None,
    )


def _contexto_detalle(
    actor,
    solicitud,
    *,
    observacion=None,
    error_observacion="",
    motivo_observacion="",
    bandeja="",
):
    respuesta_config = solicitud.tramite_base.respuestas_formulario.order_by("-pk").first()
    valores_configurados = respuesta_config.datos if respuesta_config else {}
    datos_configurados = {
        clave: item["valor"] for clave, item in valores_configurados.items()
        if item.get("tipo") != "documento"
    }
    diagnostico_actual = diagnostico_visible(actor, solicitud)
    eventos = list(solicitud.eventos.all())
    tiene_observacion_pendiente = (
        solicitud.estado == Estado.OBSERVADA and bool(solicitud.observacion_vigente)
    )
    ultima_observacion = max(
        (evento for evento in eventos if evento.tipo_evento == "OBSERVACION"),
        key=lambda evento: evento.pk,
        default=None,
    )
    observacion_aviso = _observacion_del_aviso(eventos, observacion)
    observacion_reemplazada = (
        observacion_aviso is not None
        and ultima_observacion is not None
        and ultima_observacion.pk > observacion_aviso.pk
    )
    motivo_anulacion = ""
    if solicitud.estado == Estado.ANULADA:
        motivo_anulacion = next(
            (e.motivo_o_detalle for e in eventos if e.tipo_evento == "ANULACION"), ""
        )
    comprobantes, _ = resumen_comprobantes(solicitud)

    from .envios import EnvioForm, envio_correo_plataforma_habilitado
    from .models import (
        ConfirmacionRecepcion,
        EnlaceSeguimientoEvento,
        EnvioComprobante,
        EnvioCorreoSeguimientoEvento,
    )
    from .seguimiento_eventos import (
        es_solicitud_evento_externa,
        puede_reenviar_enlace_seguimiento,
    )

    titular = solicitud.tramite_base.solicitante_actor_id == str(actor.subject_id)
    es_operador_interno = has_capability(actor, "facturacion.consultar_todas")
    envios = list(EnvioComprobante.objects.filter(
        comprobante__solicitud=solicitud
    ).select_related("comprobante", "confirmacion").order_by("pk"))
    for comprobante in comprobantes:
        try:
            vinculo = comprobante.vinculo_xubio
        except VinculoComprobanteXubio.DoesNotExist:
            vinculo = None
        comprobante.vinculo_xubio_vigente = vinculo if (vinculo and vinculo.vigente) else None
        envios_comp = [e for e in envios if e.comprobante_id == comprobante.pk]
        comprobante.ultimo_envio = next(
            (e for e in reversed(envios_comp) if e.estado == EnvioComprobante.Estado.ENVIADO),
            None,
        )
        ultimo_fallido = next(
            (e for e in reversed(envios_comp) if e.estado == EnvioComprobante.Estado.FALLIDO),
            None,
        )
        if (
            es_operador_interno
            and ultimo_fallido is not None
            and (
                comprobante.ultimo_envio is None
                or ultimo_fallido.pk > comprobante.ultimo_envio.pk
            )
        ):
            comprobante.ultimo_envio_fallido = ultimo_fallido
        else:
            comprobante.ultimo_envio_fallido = None
        comprobante.form_envio = EnvioForm(initial={
            "destinatario": solicitud.email_envio_factura, "fecha_envio": timezone.localdate(),
        })
    cobros, totales_cobros, eventos_cobros = resumen_cobros(solicitud)
    from django.db.models import Q

    from .models import ActualizacionRespaldo

    actualizaciones = ActualizacionRespaldo.objects.filter(
        Q(comprobante__solicitud=solicitud) | Q(cobro__solicitud=solicitud)
    ).select_related("comprobante", "cobro")
    medios = dict(ModalidadCobro.choices)
    for objeto in [*comprobantes, *cobros]:
        objeto.respaldo_vinculado = respaldo_actual(objeto)
        if has_capability(actor, "documentos.consultar_metadatos"):
            objeto.estado_revision = (
                estado_revision_vigente(objeto.respaldo_vinculado)
                if objeto.respaldo_vinculado else None
            )
    for cobro in cobros:
        cobro.puede_corregir = puede_corregir_cobro(actor, cobro)
        cobro.medio_mostrado = medios.get(cobro.medio, cobro.medio)
        cobro.procedencia_mostrado = _PROCEDENCIAS_COBRO.get(
            cobro.procedencia, cobro.procedencia
        )
    comprobante_inicial_en_cobros = False
    if solicitud.documento_comprobante_inicial_id:
        doc_inicial_id = solicitud.documento_comprobante_inicial_id
        comprobante_inicial_en_cobros = any(
            cobro.documento_id == doc_inicial_id
            or (
                cobro.respaldo_vinculado is not None
                and cobro.respaldo_vinculado.pk == doc_inicial_id
            )
            for cobro in cobros
        )
    mostrar_comprobante_inicial_en_datos = (
        bool(solicitud.documento_comprobante_inicial_id)
        and not comprobante_inicial_en_cobros
    )
    historial = [e.como_historial() for e in eventos] + [
        c.como_historial() for c in ComprobanteExterno.todos.filter(solicitud=solicitud)
    ]
    envios_historial = (
        envios
        if es_operador_interno
        else [e for e in envios if e.estado == EnvioComprobante.Estado.ENVIADO]
    )
    historial.extend(e.como_historial() for e in envios_historial)
    historial.extend(c.como_historial() for c in ConfirmacionRecepcion.objects.filter(
        envio__comprobante__solicitud=solicitud
    ).select_related("envio__comprobante"))
    historial.extend(eventos_cobros)
    if has_capability(actor, "facturacion.consultar_todas"):
        vinculos_xubio = VinculoComprobanteXubio.objects.filter(
            comprobante__solicitud=solicitud
        ).select_related("comprobante").order_by("pk")
        historial.extend(v.como_historial() for v in vinculos_xubio)
    if has_capability(actor, "documentos.consultar_metadatos"):
        historial.extend(a.como_historial() for a in actualizaciones)
    pendientes_revision = []
    if has_capability(actor, "documentos.consultar_metadatos"):
        from django.db.models import OuterRef, Subquery

        from documentos.models import RevisionDocumento

        excluidos = respaldos_solo_rectificados(cobros) | respaldos_retirados_sin_uso(
            solicitud, cobros=cobros, eventos=eventos
        )
        pendientes_revision = (
            documentos_visibles(actor)
            .filter(
                tramite_base=solicitud.tramite_base,
                sucesor__isnull=True,
            )
            .exclude(pk__in=excluidos)
            .annotate(
                resultado_revision=Subquery(
                    RevisionDocumento.objects.filter(documento_id=OuterRef("pk"))
                    .order_by("-id")
                    .values("resultado")[:1]
                )
            )
            .filter(Q(resultado_revision__isnull=True) | ~Q(resultado_revision="ACEPTADO"))
        )
    historial.sort(key=lambda e: (e.fecha_hora, e.evento_id, e.tipo_evento))
    actores_visibles = _actores_visibles(
        actor, solicitud, comprobantes=comprobantes, cobros=cobros, historial=historial
    )
    puede_corregir = (
        titular
        and solicitud.estado == Estado.OBSERVADA
        and has_capability(actor, "facturacion.corregir")
    )
    factura_vigente = next((c for c in comprobantes if c.tipo == "FACTURA"), None)
    puede_registrar = puede_registrar_comprobante(actor)
    puede_descargar = has_capability(actor, "documentos.recuperar_contenido")
    envio_correo_habilitado = envio_correo_plataforma_habilitado()
    puede_enviar_correo_factura = (
        puede_registrar and puede_descargar and envio_correo_habilitado
    )
    emision_xubio_habilitada = emision_api_habilitada()
    puede_emitir_xubio = False
    puede_reintentar_emision_xubio = False
    if (
        emision_xubio_habilitada
        and puede_registrar
        and solicitud.estado == Estado.PRESENTADA
        and factura_vigente is None
    ):
        items_lote_abiertos = list(
            ItemLoteExportacionXubio.objects.filter(
                solicitud=solicitud,
                estado__in=(
                    EstadoItemLoteXubio.PENDIENTE,
                    EstadoItemLoteXubio.ERROR_EMISION,
                ),
            )
            .select_related("lote")
            .order_by("-pk")
        )
        if not items_lote_abiertos:
            puede_emitir_xubio = True
            solicitud.tiene_envio_lote_pendiente = False
            solicitud.tiene_error_emision_api = False
            solicitud.tiene_error_emision_no_api = False
        else:
            tiene_pendiente_lote = any(
                it.estado == EstadoItemLoteXubio.PENDIENTE for it in items_lote_abiertos
            )
            tiene_error_api = any(
                it.estado == EstadoItemLoteXubio.ERROR_EMISION
                and it.lote.modo == ModoLoteXubio.API
                for it in items_lote_abiertos
            )
            tiene_error_no_api = any(
                it.estado == EstadoItemLoteXubio.ERROR_EMISION
                and it.lote.modo != ModoLoteXubio.API
                for it in items_lote_abiertos
            )
            solicitud.tiene_envio_lote_pendiente = tiene_pendiente_lote
            solicitud.tiene_error_emision_api = tiene_error_api
            solicitud.tiene_error_emision_no_api = tiene_error_no_api
            puede_reintentar_emision_xubio = not tiene_pendiente_lote and tiene_error_api
    bandeja_actual = _sanitizar_bandeja(bandeja)
    bandeja_query = _query_bandeja(bandeja_actual)
    acciones_lista = acciones_inmediatas(
        actor,
        solicitud,
        comprobantes=comprobantes,
        cobros=cobros,
        eventos=eventos,
    )
    if bandeja_actual:
        acciones_lista = [
            replace(accion, url=_url_con_bandeja(accion.url, bandeja_actual))
            for accion in acciones_lista
        ]
    mostrar_acciones = not (
        observacion_aviso is not None and tiene_observacion_pendiente and puede_corregir
    )
    mensaje_espera_actual = mensaje_espera(actor, solicitud, diagnostico_actual)
    mostrar_bloque_acciones = (
        mostrar_acciones
        and solicitud.estado != Estado.ANULADA
        and (
            not diagnostico_actual["terminal"]
            or bool(acciones_lista)
            or bool(mensaje_espera_actual)
        )
    )
    puede_operar_cobros = solicitud.estado != Estado.ANULADA
    es_evento_externo = es_solicitud_evento_externa(solicitud)
    puede_reenviar_enlace = es_evento_externo and puede_reenviar_enlace_seguimiento(actor)
    enlace_seguimiento_vigente = (
        EnlaceSeguimientoEvento.objects.filter(
            solicitud=solicitud, revocado_en__isnull=True
        )
        .order_by("-creado_en", "-pk")
        .first()
        if puede_reenviar_enlace
        else None
    )
    ultimo_envio_seguimiento = (
        EnvioCorreoSeguimientoEvento.objects.filter(solicitud=solicitud)
        .order_by("-creado_en", "-pk")
        .first()
        if puede_reenviar_enlace
        else None
    )
    return {
        "actor": actor,
        "solicitud": solicitud,
        "bandeja_actual": bandeja_actual,
        "bandeja_query": bandeja_query,
        "historial": historial,
        "actores_visibles": actores_visibles,
        "motivo_anulacion": motivo_anulacion,
        "observacion_anterior": (
            observacion_aviso
            if observacion_reemplazada or not tiene_observacion_pendiente
            else None
        ),
        "observacion_reemplazada": observacion_reemplazada,
        "tiene_observacion_pendiente": tiene_observacion_pendiente,
        "fecha_observacion_vigente": (
            ultima_observacion.fecha_hora
            if tiene_observacion_pendiente and ultima_observacion is not None
            else None
        ),
        "acciones_inmediatas": acciones_lista,
        "mostrar_acciones_inmediatas": mostrar_acciones,
        "mostrar_bloque_acciones": mostrar_bloque_acciones,
        "mensaje_espera": mensaje_espera_actual,
        "pendientes_revision": pendientes_revision,
        "diagnostico": diagnostico_actual,
        "datos_configurados": datos_configurados,
        "puede_cerrar": has_capability(actor, "facturacion.cerrar")
        and has_capability(actor, "documentos.consultar_metadatos"),
        "puede_anular": has_capability(actor, "facturacion.anular")
        and has_capability(actor, "documentos.consultar_metadatos"),
        "puede_actualizar_respaldo": has_capability(
            actor, "facturacion.actualizar_respaldo"
        )
        and has_capability(actor, "documentos.consultar_metadatos"),
        "cobros": cobros,
        "totales_cobros": totales_cobros,
        "mostrar_comprobante_inicial_en_datos": mostrar_comprobante_inicial_en_datos,
        "puede_operar_cobros": puede_operar_cobros,
        "puede_informar_cobro": any(
            has_capability(actor, c)
            for c in ("facturacion.informar_cobro", "facturacion.registrar_cobro")
        ),
        "puede_verificar_cobro": has_capability(actor, "facturacion.verificar_cobro"),
        "comprobantes": comprobantes,
        "es_titular": titular,
        "factura_vigente": factura_vigente,
        "puede_registrar_comprobante": puede_registrar,
        "envio_correo_habilitado": envio_correo_habilitado,
        "puede_enviar_correo_factura": puede_enviar_correo_factura,
        "puede_incorporar_documentos": has_capability(actor, "documentos.incorporar"),
        "xubio_enabled": bool(settings.XUBIO_ENABLED),
        "emision_xubio_habilitada": emision_xubio_habilitada,
        "puede_emitir_xubio": puede_emitir_xubio,
        "puede_reintentar_emision_xubio": puede_reintentar_emision_xubio,
        "versiones": [
            {
                "tipo": e.tipo_evento,
                "tipo_mostrado": _TIPOS_VERSION.get(e.tipo_evento, e.tipo_evento),
                "fecha": e.fecha_hora,
                "antes": _version_visible(e.snapshot_datos.get("antes")),
                "despues": _version_visible(e.snapshot_datos.get("despues")),
            }
            for e in eventos
        ],
        "respaldos": documentos_visibles(actor)
        .filter(tramite_base=solicitud.tramite_base)
        .order_by("fecha_incorporacion", "pk")
        if has_capability(actor, "documentos.consultar_metadatos")
        else [],
        "puede_observar": has_capability(actor, "facturacion.observar")
        and solicitud.estado == Estado.PRESENTADA,
        "puede_corregir": puede_corregir,
        "puede_descargar": puede_descargar,
        "puede_ver_revision": has_capability(actor, "documentos.consultar_metadatos"),
        "puede_revisar_documentos": not diagnostico_actual["terminal"]
        and has_capability(actor, "documentos.revisar"),
        "puede_revisar_cobros": puede_operar_cobros
        and has_capability(actor, "documentos.revisar"),
        "error_observacion": error_observacion,
        "motivo_observacion": motivo_observacion,
        "es_evento_externo": es_evento_externo,
        "puede_reenviar_enlace_seguimiento": puede_reenviar_enlace,
        "enlace_seguimiento_vigente": enlace_seguimiento_vigente,
        "ultimo_envio_seguimiento": ultimo_envio_seguimiento,
    }


class DetalleSolicitudView(FacturacionView):
    def get(self, request, numero):
        solicitud = self.objeto(numero)
        contexto = _contexto_detalle(
            self.actor,
            solicitud,
            observacion=request.GET.get("observacion"),
            bandeja=_bandeja_param(request),
        )
        return render(request, "facturacion/detalle.html", contexto)


class ObservarSolicitudView(FacturacionView):
    def post(self, request, numero):
        solicitud = self.objeto(numero)
        verificar_accion(self.actor, solicitud, "observar")
        bandeja = _bandeja_param(request)
        motivo = request.POST.get("motivo", "")
        try:
            observar_solicitud_facturacion(
                actor=self.actor,
                numero_publico=numero,
                motivo=motivo,
                version_esperada=_version_post(request),
            )
        except ValidationError as exc:
            return render(
                request,
                "facturacion/detalle.html",
                _contexto_detalle(
                    self.actor,
                    solicitud,
                    error_observacion=" ".join(exc.messages),
                    motivo_observacion=motivo,
                    bandeja=bandeja,
                ),
                status=400,
            )
        except ConflictoConcurrenciaError as exc:
            solicitud_actual = self.objeto(numero)
            return render(
                request,
                "facturacion/detalle.html",
                _contexto_detalle(
                    self.actor,
                    solicitud_actual,
                    error_observacion=str(exc),
                    motivo_observacion=motivo,
                    bandeja=bandeja,
                ),
                status=409,
            )
        messages.success(request, "Observación registrada.")
        return _redirigir_detalle(numero, bandeja)


class CorregirSolicitudView(FacturacionView):
    def _solicitud(self, numero):
        solicitud = self.objeto(numero)
        verificar_accion(self.actor, solicitud, "corregir")
        return solicitud

    def mostrar(self, request, solicitud, form, status=200):
        _marcar_campos_invalidos(form)
        bandeja = _bandeja_param(request)
        return render(
            request,
            "facturacion/formulario.html",
            {
                "actor": self.actor,
                "form": form,
                "titulo": f"Corregir solicitud #{solicitud.numero_visible}",
                "solicitud": solicitud,
                "nombre_respaldo_inicial": solicitud.documento_comprobante_inicial.nombre_original
                if solicitud.documento_comprobante_inicial_id
                and has_capability(self.actor, "documentos.consultar_metadatos")
                else "Documento de respaldo vigente",
                "fecha_hoy_local": timezone.localdate().isoformat(),
                "bandeja_actual": bandeja,
                "bandeja_query": _query_bandeja(bandeja),
            },
            status=status,
        )

    def get(self, request, numero):
        solicitud = self._solicitud(numero)
        if solicitud.estado != Estado.OBSERVADA:
            raise ConflictoConcurrenciaError("La solicitud no está observada.")
        initial = {
            name: getattr(solicitud, name)
            for name in SolicitudFacturacionForm.base_fields
            if hasattr(solicitud, name)
        }
        return self.mostrar(
            request,
            solicitud,
            SolicitudFacturacionForm(
                initial=initial, tramite_config=solicitud.tramite_base,
                documento_actual=bool(solicitud.documento_comprobante_inicial_id),
            ),
        )

    def post(self, request, numero):
        solicitud = self._solicitud(numero)
        bandeja = _bandeja_param(request)
        form = SolicitudFacturacionForm(
            request.POST,
            request.FILES, tramite_config=solicitud.tramite_base,
            documento_actual=bool(solicitud.documento_comprobante_inicial_id),
        )
        try:
            corregir_solicitud_facturacion(
                actor=self.actor,
                numero_publico=numero,
                datos=request.POST,
                version_esperada=_version_post(request),
                nota_correccion=request.POST.get("nota_correccion", ""),
                archivo_comprobante=request.FILES.get("archivo_comprobante"),
                archivos_adicionales=request.FILES,
            )
        except (ValidationError, ArchivoInvalido) as exc:
            form.is_valid()
            _errores(form, exc, campo_archivo="archivo_comprobante")
            return self.mostrar(request, solicitud, form, 400)
        return _redirigir_detalle(numero, bandeja)
