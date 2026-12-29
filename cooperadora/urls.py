"""URL configuration for the Cooperadora project."""

from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from identidad.views import portada

admin.site.site_header = "SysCoop · Administración técnica"
admin.site.site_title = "SysCoop Admin"
admin.site.index_title = "Panel técnico de SysCoop"

urlpatterns = [
    path("", portada, name="portada"),
    path("gestion/", include("gestion.urls")),
    path("facturacion/", include("facturacion.urls")),
    path("gastos/", include("gastos.urls")),
    path("avisos/", include("avisos.urls")),
    path("documentos/", include("documentos.urls")),
    path("cuentas/", include("identidad.urls_local")),
]

if settings.DEBUG:
    urlpatterns.append(path("admin/", admin.site.urls))

handler403 = "comunes.error_views.error_403"
handler404 = "comunes.error_views.error_404"
handler500 = "comunes.error_views.error_500"
