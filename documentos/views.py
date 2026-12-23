"""Rutas HTTP protegidas para metadatos y contenido documental."""

from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from comunes.actores import presentar_historial, resolver_actores_visibles
from comunes.models import Circuito
from facturacion.choices import ModalidadCobro
from facturacion.models import CobroExterno
from facturacion.seguimiento import documento_retirado_sin_uso
from gastos.models import CierreGasto, EstadoSolicitud, SolicitudGasto
from gastos.proyeccion_documental import proyectar_archivos_repetidos
from identidad.services import has_capability, resolve_actor

from .forms import RevisionDocumentoForm
from .models import Documento
from .policy import ArchivoInvalido
from .revision import ConflictoRevision, consultar_revision, revisar, ultima_revision
from .services import (
    AlmacenamientoNoDisponible,
    DocumentoNoVisible,
    almacenamiento,
    incorporar,
    listar,
    metadatos,
    obtener,
    obtener_archivo,
)

_MAX_BIGINT = 9_223_372_036_854_775_807


def _actor(request):
    actor = resolve_actor(request)
    if actor is None:
        raise PermissionDenied("Identidad no disponible.")
    return actor


def _json_privado(datos: dict, *, status: int = 200) -> JsonResponse:
    respuesta = JsonResponse(datos, status=status)
    respuesta["Cache-Control"] = "private, no-store"
    return respuesta


@require_http_methods(["GET", "POST"])
def documentos_tramite(request, modulo: str, tramite_id: int):
    actor = _actor(request)
    referencia = f"{modulo}:{tramite_id}"
    try:
        if request.method == "GET":
            documentos = [metadatos(d) for d in listar(actor=actor, referencia=referencia)]
            return _json_privado({"documentos": documentos})
        archivo = request.FILES.get("archivo")
        if archivo is None:
            return _json_privado({"error": "Archivo requerido."}, status=400)
        raw_reemplaza = (request.POST.get("reemplaza_id") or "").strip()
        reemplaza_id = None
        if raw_reemplaza:
            if modulo != "gastos":
                raise PermissionDenied(
                    "El reemplazo de versiones debe realizarse desde el flujo del trámite."
                )
            if not (
                raw_reemplaza.isascii()
                and raw_reemplaza.isdigit()
                and len(raw_reemplaza) <= 19
            ):
                return _json_privado(
                    {"error": "Identificador de versión inválido."}, status=400
                )
            reemplaza_id = int(raw_reemplaza)
            if reemplaza_id <= 0 or reemplaza_id > _MAX_BIGINT:
                return _json_privado(
                    {"error": "Identificador de versión inválido."}, status=400
                )
        documento = incorporar(
            actor=actor,
            referencia=referencia,
            archivo=archivo,
            tipo=request.POST.get("tipo"),
            procedencia=request.POST.get("procedencia"),
            reemplaza_id=reemplaza_id,
        )
        return _json_privado(metadatos(documento), status=201)
    except DocumentoNoVisible as exc:
        raise Http404(str(exc)) from exc
    except ArchivoInvalido as exc:
        return _json_privado({"error": str(exc)}, status=400)
    except AlmacenamientoNoDisponible:
        return _json_privado({"error": "Almacenamiento no disponible."}, status=503)


@require_http_methods(["GET"])
def documento_detalle(request, documento_id: int):
    try:
        documento = obtener(
            actor=_actor(request), documento_id=documento_id,
            capacidad="documentos.consultar_metadatos"
        )
    except DocumentoNoVisible as exc:
        raise Http404(str(exc)) from exc
    respuesta = JsonResponse(metadatos(documento))
    respuesta["Cache-Control"] = "private, no-store"
    return respuesta


@require_http_methods(["GET"])
def documento_archivo(request, documento_id: int):
    try:
        documento = obtener_archivo(actor=_actor(request), documento_id=documento_id)
    except DocumentoNoVisible as exc:
        raise Http404(str(exc)) from exc
    try:
        archivo = almacenamiento().open(documento.archivo, "rb")
    except OSError:
        return JsonResponse({"error": "Archivo no disponible."}, status=503)
    respuesta = FileResponse(
        archivo, as_attachment=True, filename=documento.nombre_original,
        content_type=documento.formato,
    )
    respuesta["Cache-Control"] = "private, no-store"
    respuesta["X-Content-Type-Options"] = "nosniff"
    return respuesta


@require_http_methods(["GET", "POST"])
def documento_revision(request, documento_id: int):
    actor = _actor(request)
    bandeja = (request.GET.get("bandeja") or request.POST.get("bandeja") or "").strip()
    try:
        documento, revisiones = consultar_revision(actor=actor, documento_id=documento_id)
        actual = ultima_revision(documento)
        vigente = not documento.__class__.objects.filter(reemplaza=documento).exists()
        base = documento.tramite_base
        terminal = False
        retirado_sin_uso = False
        if base.circuito == Circuito.FACTURACION:
            solicitud = base.solicitud_facturacion
            terminal = (
                solicitud.estado == "ANULADA"
                if documento.tipo == Documento.Tipo.COMPROBANTE_COBRO
                else solicitud.estado in {"CERRADA", "ANULADA"}
            )
            retirado_sin_uso = documento_retirado_sin_uso(solicitud, documento)
            numero_solicitud = (
                base.numero_publico
                if has_capability(actor, "facturacion.consultar_todas")
                else solicitud.numero_solicitante
            )
            solicitud_url = reverse("facturacion:detalle", args=[base.numero_publico])
        else:
            numero_solicitud = base.numero_publico
            solicitud_url = reverse("gastos:detalle", args=[base.numero_publico])
            terminal = (
                CierreGasto.objects.filter(solicitud_id=base.numero_publico).exists()
                or SolicitudGasto.objects.filter(
                    pk=base.numero_publico, estado=EstadoSolicitud.RECHAZADA
                ).exists()
            )
        if bandeja:
            solicitud_url = f"{solicitud_url}?{urlencode({'bandeja': bandeja})}"
        puede_revisar = (
            has_capability(actor, "documentos.revisar")
            and vigente
            and not terminal
            and not retirado_sin_uso
        )
        form = RevisionDocumentoForm(initial={"revision_esperada": actual.pk if actual else 0})
        status = 200
        if request.method == "POST":
            if not has_capability(actor, "documentos.revisar"):
                raise PermissionDenied("No tenés permiso para revisar documentos.")
            form = RevisionDocumentoForm(request.POST)
            status = 400
            if form.is_valid():
                try:
                    revisar(actor=actor, documento_id=documento_id, **form.cleaned_data)
                except ValidationError as exc:
                    form.add_error(None, exc)
                except ConflictoRevision as exc:
                    form.add_error(None, str(exc))
                    status = 409
                else:
                    messages.success(request, "Revisión documental registrada.")
                    destino = reverse("documentos:revision", kwargs={"documento_id": documento_id})
                    if bandeja:
                        destino = f"{destino}?{urlencode({'bandeja': bandeja})}"
                    return redirect(destino)
        form.fields["motivo"].widget.attrs["aria-describedby"] = "id_motivo_help"
        if form.errors:
            if "resultado" in form.errors:
                form.fields["resultado"].widget.attrs["aria-invalid"] = "true"
                form.fields["resultado"].widget.attrs["aria-describedby"] = "id_resultado_error"
            if "motivo" in form.errors:
                form.fields["motivo"].widget.attrs["aria-invalid"] = "true"
                form.fields["motivo"].widget.attrs["aria-describedby"] = (
                    "id_motivo_error id_motivo_help"
                )
        cobros_revision = []
        if base.circuito == Circuito.FACTURACION and documento.tipo == "COMPROBANTE_COBRO":
            cobros = CobroExterno.todos.filter(solicitud=solicitud, retirado=False).filter(
                Q(documento=documento) | Q(actualizaciones_respaldo__nuevo=documento)
            ).distinct()
            medios = dict(ModalidadCobro.choices)
            cobros_revision = [(cobro, medios.get(cobro.medio, cobro.medio)) for cobro in cobros]
        historial = [r.como_historial() for r in revisiones]
        cap_consulta_circuito = (
            "facturacion.consultar_todas"
            if base.circuito == Circuito.FACTURACION
            else "gastos.consultar_todas"
        )
        actores_visibles = resolver_actores_visibles(
            (evento.actor_id for evento in historial),
            puede_ver_internos=(
                has_capability(actor, "documentos.revisar")
                or has_capability(actor, cap_consulta_circuito)
            ),
            titular_actor_id=base.solicitante_actor_id,
        )
        solicitudes_con_archivo_identico, hay_mas_coincidencias = (
            proyectar_archivos_repetidos(actor, documento)
            if puede_revisar
            else ((), False)
        )
        respuesta = render(request, "documentos/revision.html", {
            "actor": actor, "documento": documento, "actual": actual, "vigente": vigente,
            "numero_solicitud": numero_solicitud, "solicitud_url": solicitud_url,
            "bandeja": bandeja,
            "terminal": terminal,
            "retirado_sin_uso": retirado_sin_uso,
            "cobros_revision": cobros_revision,
            "puede_revisar": puede_revisar, "form": form,
            "puede_descargar": has_capability(actor, "documentos.recuperar_contenido"),
            "historial": historial,
            "historial_presentacion": presentar_historial(historial, actores_visibles),
            "solicitudes_con_archivo_identico": solicitudes_con_archivo_identico,
            "hay_mas_coincidencias": hay_mas_coincidencias,
        }, status=status)
    except DocumentoNoVisible as exc:
        raise Http404(str(exc)) from exc
    respuesta["Cache-Control"] = "private, no-store"
    return respuesta
