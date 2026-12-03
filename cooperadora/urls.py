"""URL configuration for the Cooperadora project."""

from django.conf import settings
from django.contrib import admin
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import include, path


def redirigir_raiz(request: HttpRequest) -> HttpResponse:
    """Redirige la ruta raíz al acceso habilitado (local prioritario, luego demo)."""
    if settings.LOCAL_IDENTITY_ENABLED:
        return redirect("cuentas:inicio")
    if settings.DEMO_IDENTITY_ENABLED:
        return redirect("identidad:inicio")
    raise Http404


urlpatterns = [
    path("", redirigir_raiz, name="raiz"),
    path("gestion/", include("gestion.urls")),
    path("facturacion/", include("facturacion.urls")),
    path("admin/", admin.site.urls),
    path("gastos/", include("gastos.urls")),
    path("avisos/", include("avisos.urls")),
    path("documentos/", include("documentos.urls")),
    path("demo/", include("identidad.urls")),
    path("cuentas/", include("identidad.urls_local")),
]

handler403 = "comunes.error_views.error_403"
handler404 = "comunes.error_views.error_404"
handler500 = "comunes.error_views.error_500"
