"""Administración de catálogos de gastos."""

from typing import Any
from urllib.parse import parse_qs, urlsplit

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models.functions import Lower
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.decorators.cache import never_cache

from gastos.auth import has_capability, resolve_actor
from gastos.forms import (
    CentroCostoEdicionForm,
    CentroCostoForm,
    ParametrosATPForm,
)
from gastos.models import (
    CentroCosto,
    ProveedorFrecuente,
    formatear_importe_es_ar,
)
from gastos.proveedores_frecuentes import ProveedorFrecuenteForm
from gastos.services import (
    actualizar_base_imponible_atp,
    obtener_base_imponible_atp,
)
from gastos.views_comunes import (
    _enforce_actor,
    _marcar_campos_invalidos,
)

SECCIONES_CATALOGOS = frozenset({"centros", "proveedores", "atp"})


def _puede_administrar_catalogos(actor: Any) -> bool:
    """Verifica si el actor posee facultades para administrar catálogos y parámetros."""
    if actor is None:
        return False
    return (
        has_capability(actor, "gastos.decidir")
        or has_capability(actor, "gastos.registrar_pago")
        or has_capability(actor, "gestion.configurar")
    )


def _puede_administrar_proveedores_frecuentes(actor: Any) -> bool:
    """Sólo perfiles con gastos.registrar_pago acceden a datos bancarios del catálogo (SPEC-013)."""
    if actor is None:
        return False
    return has_capability(actor, "gastos.registrar_pago")


def contexto_catalogos(
    actor,
    *,
    incluir_centros: bool = True,
    incluir_proveedores: bool = True,
    incluir_atp: bool = True,
):
    centros = (
        CentroCosto.objects.all().order_by(Lower("nombre"), "pk")
        if incluir_centros
        else CentroCosto.objects.none()
    )
    centro_form = CentroCostoForm() if incluir_centros else None
    puede_proveedores = _puede_administrar_proveedores_frecuentes(actor)
    proveedores = (
        ProveedorFrecuente.objects.all().order_by(Lower("nombre"), "pk")
        if incluir_proveedores and puede_proveedores
        else ProveedorFrecuente.objects.none()
    )
    proveedor_form = (
        ProveedorFrecuenteForm() if incluir_proveedores and puede_proveedores else None
    )
    atp_form = (
        ParametrosATPForm(
            initial={
                "base_imponible_atp": formatear_importe_es_ar(obtener_base_imponible_atp()),
            }
        )
        if incluir_atp
        else None
    )
    return dict(
        actor=actor,
        centros_costo=centros,
        centro_form=centro_form,
        puede_administrar_proveedores=puede_proveedores,
        proveedores_frecuentes=proveedores,
        proveedor_form=proveedor_form,
        atp_form=atp_form,
    )


def _contexto_hub_catalogos(actor: Any, *, seccion: str) -> dict[str, Any]:
    if seccion == "proveedores" and not _puede_administrar_proveedores_frecuentes(actor):
        raise PermissionDenied("No tenés permiso para administrar proveedores frecuentes.")

    contexto = contexto_catalogos(
        actor,
        incluir_centros=seccion == "centros",
        incluir_proveedores=seccion == "proveedores",
        incluir_atp=seccion == "atp",
    )
    contexto["seccion"] = seccion
    contexto["catalogos_next_url"] = f"{reverse('gastos:gestion_catalogos')}?seccion={seccion}"
    return contexto


def _resolver_retorno_catalogos_detalle(
    request: HttpRequest,
    actor: Any,
    *,
    seccion_defecto: str = "centros",
) -> tuple[str, bool, str]:
    """Devuelve (url_destino, desde_configuracion, seccion) validando `next` de forma estricta."""
    catalogos_path = reverse("gastos:gestion_catalogos")
    retorno_defecto = catalogos_path, False, seccion_defecto
    raw_next = request.POST.get("next", "").strip()
    if not raw_next or not url_has_allowed_host_and_scheme(
        raw_next,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return retorno_defecto
    parsed = urlsplit(raw_next)
    if parsed.scheme or parsed.netloc:
        return retorno_defecto

    seccion = parse_qs(parsed.query).get("seccion", [""])[0].strip().lower()
    if seccion == "proveedores" and not _puede_administrar_proveedores_frecuentes(actor):
        seccion = ""

    if parsed.path == catalogos_path:
        if seccion in SECCIONES_CATALOGOS:
            return f"{catalogos_path}?seccion={seccion}", False, seccion
        return retorno_defecto

    config_gasto_path = reverse("gestion:configuracion", args=["GASTO"])
    if parsed.path != config_gasto_path or not has_capability(actor, "gestion.configurar"):
        return retorno_defecto
    if seccion not in {"centros", "proveedores", "parametros"}:
        seccion = seccion_defecto
    return f"{config_gasto_path}?seccion={seccion}", True, seccion


def _resolver_retorno_catalogos(
    request: HttpRequest,
    actor: Any,
    *,
    seccion_defecto: str = "centros",
) -> tuple[str, bool]:
    """Devuelve (url_destino, desde_configuracion) validando `next` de forma estricta."""
    destino, desde_config, _ = _resolver_retorno_catalogos_detalle(
        request, actor, seccion_defecto=seccion_defecto
    )
    return destino, desde_config


def _render_error_catalogos(
    request: HttpRequest,
    actor: Any,
    contexto_catalogos_error: dict[str, Any],
    *,
    seccion_defecto: str = "centros",
) -> HttpResponse:
    """Re-renderiza Hub de Configuración o Catálogos según el origen del POST."""
    _destino, desde_configuracion, _seccion_destino = _resolver_retorno_catalogos_detalle(
        request, actor, seccion_defecto=seccion_defecto
    )
    _marcar_campos_invalidos(
        contexto_catalogos_error.get("centro_form"),
        contexto_catalogos_error.get("proveedor_form"),
        contexto_catalogos_error.get("atp_form"),
        contexto_catalogos_error.get("centro_edicion_form"),
        contexto_catalogos_error.get("proveedor_edicion_form"),
    )
    if desde_configuracion:
        from gestion.views import contexto_hub_configuracion

        contexto = contexto_hub_configuracion(
            request,
            actor,
            "GASTO",
            seccion=seccion_defecto,
            overrides=contexto_catalogos_error,
        )
        response = render(request, "gestion/configuracion.html", contexto, status=400)
        add_never_cache_headers(response)
        return response
    seccion = "atp" if seccion_defecto == "parametros" else seccion_defecto
    base_catalogos = _contexto_hub_catalogos(actor, seccion=seccion)
    base_catalogos.update(contexto_catalogos_error)
    response = render(
        request,
        "gastos/gestion_catalogos.html",
        base_catalogos,
        status=400,
    )
    add_never_cache_headers(response)
    return response


@method_decorator(never_cache, name="dispatch")
class GestionCatalogosView(View):
    """Administración de catálogos (centros de costo) y parámetros de Cooperadora."""

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        result = _enforce_actor(request)
        if isinstance(result, HttpResponse):
            return result
        actor = result
        if not _puede_administrar_catalogos(actor):
            raise PermissionDenied("No posee permisos para administrar catálogos y parámetros.")
        self.actor = actor
        return super().dispatch(request, *args, **kwargs)

    def get(self, request: HttpRequest) -> HttpResponse:
        seccion = request.GET.get("seccion", "centros").strip().lower()
        if seccion not in SECCIONES_CATALOGOS:
            seccion = "centros"
        contexto = _contexto_hub_catalogos(self.actor, seccion=seccion)
        response = render(request, "gastos/gestion_catalogos.html", contexto)
        add_never_cache_headers(response)
        return response

    def post(self, request: HttpRequest) -> HttpResponse:
        action = request.POST.get("action", "").strip()
        seccion_defecto = "parametros" if action == "actualizar_atp" else "centros"
        destino, _ = _resolver_retorno_catalogos(
            request, self.actor, seccion_defecto=seccion_defecto
        )

        if action == "crear_centro":
            centro_form = CentroCostoForm(request.POST)
            if centro_form.is_valid():
                try:
                    centro_form.save()
                except ValidationError as exc:
                    centro_form.add_error(None, exc)
                else:
                    messages.success(
                        request,
                        f"Centro de costo '{centro_form.instance.nombre}' creado exitosamente.",
                    )
                    return redirect(destino)
            return _render_error_catalogos(
                request,
                self.actor,
                {"centro_form": centro_form},
                seccion_defecto="centros",
            )

        if action == "editar_centro":
            try:
                centro_id = int(request.POST.get("centro_id", ""))
            except ValueError as exc:
                raise Http404("Centro de costo no encontrado.") from exc
            centro = get_object_or_404(CentroCosto, pk=centro_id)
            edicion_form = CentroCostoEdicionForm(
                request.POST, instance=centro, auto_id=f"id_centro_{centro.pk}_%s"
            )
            if edicion_form.is_valid():
                try:
                    edicion_form.save()
                except ValidationError as exc:
                    edicion_form.add_error(None, exc)
                else:
                    messages.success(request, "Nombre del centro de costo actualizado.")
                    return redirect(destino)
            return _render_error_catalogos(
                request,
                self.actor,
                {
                    "centro_editado_id": centro.pk,
                    "centro_edicion_form": edicion_form,
                },
                seccion_defecto="centros",
            )

        if action == "actualizar_atp":
            atp_form = ParametrosATPForm(request.POST)
            if atp_form.is_valid():
                try:
                    actualizar_base_imponible_atp(
                        base_imponible=atp_form.cleaned_data["base_imponible_atp"],
                        actor=self.actor,
                    )
                except ValidationError as exc:
                    atp_form.add_error("base_imponible_atp", exc)
                else:
                    messages.success(
                        request,
                        "Parámetro de retención ATP actualizado exitosamente.",
                    )
                    return redirect(destino)
            return _render_error_catalogos(
                request,
                self.actor,
                {"atp_form": atp_form},
                seccion_defecto="parametros",
            )

        return redirect(destino)


def _espera_json(request: HttpRequest) -> bool:
    """Detecta peticiones AJAX/JSON progresivas para responder JsonResponse."""
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept.lower()


def _resolver_actor_toggle(request: HttpRequest) -> tuple[Any, HttpResponse | None]:
    """Resuelve actor en vistas toggle; devuelve 401 JSON ante sesión expirada en AJAX."""
    if _espera_json(request):
        actor = resolve_actor(request)
        if actor is None:
            return None, JsonResponse(
                {"ok": False, "error": "Sesión expirada. Volvé a iniciar sesión."},
                status=401,
            )
        return actor, None
    result = _enforce_actor(request)
    if isinstance(result, HttpResponse):
        return None, result
    return result, None


def _parsear_estado_activo_destino(request: HttpRequest) -> bool | None:
    """Interpreta el estado destino explícito (`activo` = '1' o '0') para toggles idempotentes."""
    raw = request.POST.get("activo", "").strip()
    if raw == "1":
        return True
    if raw == "0":
        return False
    return None


class CentroCostoToggleActivoView(View):
    """Activa o desactiva (baja lógica) de forma idempotente un centro de costo existente."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        espera_json = _espera_json(request)
        actor, respuesta_auth = _resolver_actor_toggle(request)
        if respuesta_auth is not None:
            return respuesta_auth

        if not _puede_administrar_catalogos(actor):
            if espera_json:
                return JsonResponse(
                    {"ok": False, "error": "No tenés permiso para administrar catálogos."},
                    status=403,
                )
            raise PermissionDenied("No posee permisos para administrar catálogos.")

        estado_destino = _parsear_estado_activo_destino(request)
        if estado_destino is None:
            if espera_json:
                return JsonResponse(
                    {"ok": False, "error": "Estado destino inválido."},
                    status=400,
                )
            return HttpResponseBadRequest("Estado destino inválido.")

        if espera_json:
            centro = CentroCosto.objects.filter(pk=pk).first()
            if centro is None:
                return JsonResponse(
                    {"ok": False, "error": "Centro de costo no encontrado."},
                    status=404,
                )
        else:
            centro = get_object_or_404(CentroCosto, pk=pk)

        hubo_cambio = centro.activo != estado_destino
        if hubo_cambio:
            centro.activo = estado_destino
            centro.save(update_fields=["activo"])
            estado_desc = "activado" if centro.activo else "desactivado"
            mensaje = f"Centro de costo '{centro.nombre}' {estado_desc}."
        else:
            estado_actual = "activo" if centro.activo else "inactivo"
            mensaje = f"El centro de costo '{centro.nombre}' ya se encontraba {estado_actual}."

        if espera_json:
            return JsonResponse(
                {
                    "ok": True,
                    "id": centro.pk,
                    "activo": centro.activo,
                    "nombre": centro.nombre,
                    "cambio": hubo_cambio,
                    "mensaje": mensaje,
                },
                status=200,
            )

        messages.info(request, mensaje)
        destino, _ = _resolver_retorno_catalogos(request, actor, seccion_defecto="centros")
        return redirect(destino)
