"""Utilidades compartidas por las vistas del circuito de gastos."""

import re
from typing import Any
from urllib.parse import parse_qsl, urlencode

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import (
    HttpRequest,
    HttpResponse,
    QueryDict,
)
from django.urls import reverse

from comunes.filtros import CLAVES_FILTRO_FECHA
from comunes.models import Circuito
from documentos.models import Documento
from documentos.services import TIPOS_POR_CIRCUITO
from gastos.auth import has_capability, resolve_actor
from gastos.contracts import (
    OpcionDocumental,
    tipos_documento_admitidos_para_flujo,
)
from gastos.document_provider import cargar_proveedor_documental
from gastos.forms import DocumentoGastoForm
from gastos.models import (
    PagoExterno,
    TipoFlujoGasto,
)
from gastos.proyeccion_documental import (
    TIPOS_RESPALDO_COMERCIAL,
    obtener_versiones_reemplazables_titular,
    proyectar_documentos,
)


def _enforce_actor(request: HttpRequest) -> Any:
    """Exige un actor operativo y ofrece el ingreso local a visitantes anónimos."""
    actor = resolve_actor(request)
    if actor is not None:
        return actor

    if settings.LOCAL_IDENTITY_ENABLED and not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())

    raise PermissionDenied("El acceso a trámites no está habilitado.")


def _pago_externo_registrado(solicitud: Any) -> bool:
    """Indica si el gasto visible ya posee un pago externo persistido."""
    return PagoExterno.objects.filter(solicitud_id=solicitud.pk).exists()


def _servicio_pago_no_disponible() -> HttpResponse:
    """Respuesta genérica fail-closed cuando falta el proveedor o su listado."""
    return HttpResponse(
        "El registro de pago no está disponible en este entorno.",
        status=503,
        content_type="text/plain; charset=utf-8",
    )


def _listar_opciones_documentales(
    proveedor: Any, actor: Any, solicitud: Any
) -> list[OpcionDocumental] | None:
    """Consulta y valida el listado seguro del proveedor para el gasto visible."""
    tipos_admitidos = tipos_documento_admitidos_para_flujo(
        getattr(solicitud, "tipo_flujo", None)
    )
    try:
        opciones = list(
            proveedor.listar_opciones_para_pago(
                actor=actor,
                gasto=solicitud,
                tipos_admitidos=tipos_admitidos,
            )
        )
    except Exception:
        # Un listado que falla no habilita ningún registro: fail-closed (503).
        return None

    referencias: set[str] = set()
    for opcion in opciones:
        referencia = getattr(opcion, "referencia_documental", None)
        tipo = getattr(opcion, "tipo_documento", None)
        etiqueta = getattr(opcion, "etiqueta", None)
        if not isinstance(referencia, str) or not referencia.strip():
            return None
        if "\x00" in referencia or len(referencia) > 255 or referencia in referencias:
            return None
        if tipo not in tipos_admitidos:
            return None
        if not isinstance(etiqueta, str) or not etiqueta.strip():
            return None
        referencias.add(referencia)

    return opciones


def _cargar_opciones_documentales(
    actor: Any, solicitud: Any
) -> tuple[Any, list[OpcionDocumental]] | None:
    """Carga el proveedor de servidor y su listado seguro de opciones.

    Devuelve `None` (fail-closed) si el proveedor no está configurado, no cumple
    el puerto, lanza un error o entrega opciones que no respetan el contrato.
    El proveedor proviene exclusivamente de la configuración de servidor,
    nunca del POST.
    """
    proveedor = cargar_proveedor_documental()
    if proveedor is None:
        return None

    opciones = _listar_opciones_documentales(proveedor, actor, solicitud)
    if opciones is None:
        return None

    return proveedor, opciones


def _combinaciones_documentales_para_aporte(
    actor: Any, solicitud: Any = None
) -> dict[str, tuple[str, ...]]:
    """Limita las opciones visibles a respaldos comerciales ya admitidos."""
    combinaciones = TIPOS_POR_CIRCUITO[Circuito.GASTO]
    personal = has_capability(actor, "gastos.consultar_todas")
    es_solicitante_propio = (
        solicitud is not None
        and actor is not None
        and getattr(solicitud, "solicitante_id", None) is not None
        and solicitud.solicitante_id == actor.subject_id
    )
    resultado: dict[str, tuple[str, ...]] = {}
    for tipo, procedencias in combinaciones.items():
        if tipo not in TIPOS_RESPALDO_COMERCIAL:
            continue
        if (
            tipo == Documento.Tipo.PRESUPUESTO_PROFORMA
            and (
                getattr(solicitud, "tipo_flujo", None) == TipoFlujoGasto.REINTEGRO
                or (personal and not es_solicitante_propio)
            )
        ):
            continue
        permitidas = tuple(
            procedencia
            for procedencia in sorted(procedencias)
            if (
                procedencia != Documento.Procedencia.SOLICITANTE
                if personal
                else procedencia == Documento.Procedencia.SOLICITANTE
            )
        )
        if permitidas:
            resultado[tipo] = permitidas
    return resultado


_PROYECCION_NO_PROVISTA = object()


def _formulario_aporte_documental(
    actor: Any,
    solicitud: Any,
    *,
    data: Any = None,
    files: Any = None,
    preseleccionar_reemplaza_id: Any = None,
    proyeccion: Any = _PROYECCION_NO_PROVISTA,
) -> tuple[DocumentoGastoForm, tuple[Any, ...]]:
    """Arma opciones de reemplazo sólo desde la proyección documental autorizada."""
    combinaciones = _combinaciones_documentales_para_aporte(actor, solicitud)
    if has_capability(actor, "gastos.consultar_todas"):
        if proyeccion is _PROYECCION_NO_PROVISTA:
            proyeccion = proyectar_documentos(actor, solicitud)
        versiones_reemplazables = (
            tuple(
                version
                for version in proyeccion.versiones
                if version.vigente and version.tipo in combinaciones
            )
            if proyeccion is not None
            else ()
        )
    elif actor is not None and getattr(actor, "subject_id", None) == solicitud.solicitante_id:
        versiones_reemplazables = obtener_versiones_reemplazables_titular(
            actor, solicitud, combinaciones
        )
    else:
        versiones_reemplazables = ()

    initial = {}
    if preseleccionar_reemplaza_id is not None and data is None:
        version_preseleccionada = next(
            (
                v
                for v in versiones_reemplazables
                if str(v.documento_id) == str(preseleccionar_reemplaza_id)
            ),
            None,
        )
        if version_preseleccionada is not None:
            initial["reemplaza_id"] = str(version_preseleccionada.documento_id)
            initial["tipo"] = version_preseleccionada.tipo

    form = DocumentoGastoForm(
        data=data,
        files=files,
        initial=initial or None,
        combinaciones_documentales=combinaciones,
        versiones_reemplazables=versiones_reemplazables,
    )
    return form, versiones_reemplazables


_CLAVES_BANDEJA_GASTOS = frozenset(
    {
        "atencion",
        "q",
        "estado",
        "pendiente",
        "tipo_fecha",
        *CLAVES_FILTRO_FECHA,
        "page",
        "pagina",
    }
)
_RE_TOKEN_BANDEJA = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)


def _sanitizar_bandeja(raw: str | None) -> str:
    """Valida la query de retorno hacia `gastos:lista` para evitar open-redirects."""
    if not isinstance(raw, str):
        return ""
    texto = raw.strip()
    if not texto or len(texto) > 2048:
        return ""
    if any(ch in texto for ch in ("\r", "\n", "\x00")):
        return ""
    if texto.startswith(("/", "\\", "?")) or "://" in texto:
        return ""
    if "=" not in texto:
        return texto if _RE_TOKEN_BANDEJA.fullmatch(texto) else ""
    limpio = QueryDict(mutable=True)
    for clave, valor in parse_qsl(texto, keep_blank_values=False):
        if clave not in _CLAVES_BANDEJA_GASTOS:
            continue
        if any(ch in valor for ch in ("\r", "\n", "\x00")):
            continue
        limpio.appendlist(clave, valor)
    return limpio.urlencode()


def _bandeja_param(request: HttpRequest) -> str:
    """Lee y sanitiza el parámetro de retorno de bandeja desde POST o GET."""
    raw = request.POST.get("bandeja") or request.GET.get("bandeja") or ""
    return _sanitizar_bandeja(raw)


def _url_detalle_gasto(
    pk: int,
    *,
    bandeja: str = "",
    abrir: str = "",
    reemplaza: str = "",
    fragment: str = "",
) -> str:
    """Arma la URL del detalle preservando parámetros de apertura/retorno y ancla."""
    url = reverse("gastos:detalle", kwargs={"pk": pk})
    params: dict[str, str] = {}
    if abrir:
        params["abrir"] = abrir
    if reemplaza:
        params["reemplaza"] = reemplaza
    if bandeja:
        params["bandeja"] = bandeja
    if params:
        url = f"{url}?{urlencode(params)}"
    if fragment:
        url = f"{url}#{fragment}"
    return url


def _puede_adjuntar_respaldo(actor: Any) -> bool:
    """Adjuntar exige aporte documental y visibilidad propia o global."""
    return has_capability(actor, "documentos.incorporar") and (
        has_capability(actor, "gastos.consultar_propias")
        or has_capability(actor, "gastos.consultar_todas")
    )


def _carga_respaldo_multiple(request: HttpRequest, adicionales=()) -> bool:
    """El alta acepta a lo sumo un archivo en el campo acordado."""
    if not request.FILES:
        return False
    return (
        not set(request.FILES).issubset({"respaldo_archivo", *adicionales})
        or any(len(request.FILES.getlist(k)) != 1 for k in request.FILES)
    )


def _marcar_campos_invalidos(*formularios: Any) -> None:
    """Agrega aria-invalid y aria-describedby a campos visibles con errores."""
    for formulario in formularios:
        if formulario is None or not getattr(formulario, "errors", None):
            continue
        for nombre in formulario.errors:
            if nombre in formulario.fields:
                campo = formulario.fields[nombre]
                campo.widget.attrs["aria-invalid"] = "true"
                id_campo = formulario[nombre].id_for_label
                if id_campo:
                    actual = campo.widget.attrs.get("aria-describedby", "")
                    id_err = f"{id_campo}_error"
                    if id_err not in actual.split():
                        campo.widget.attrs["aria-describedby"] = f"{actual} {id_err}".strip()
