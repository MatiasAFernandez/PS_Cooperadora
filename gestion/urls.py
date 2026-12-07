from django.urls import path

from gastos.views import ReporteCuatrimestralGastosView

from .views import CampoView, ConfiguracionView, ReporteFacturacionView
from .views_historicos import (
    ConfiguracionHistoricosView,
    EstadoLoteHistoricoView,
    ReporteHistoricoView,
)
from .views_permisos import PermisosSolicitanteView, PermisosView

app_name = "gestion"
urlpatterns = [
    path("permisos/", PermisosView.as_view(), name="permisos"),
    path(
        "permisos/demo/<int:pk>/",
        PermisosSolicitanteView.as_view(),
        {"demo": True},
        name="permisos_solicitante_demo",
    ),
    path("permisos/<int:pk>/", PermisosSolicitanteView.as_view(), name="permisos_solicitante"),
    path(
        "configuracion/historicos/",
        ConfiguracionHistoricosView.as_view(),
        name="configuracion_historicos",
    ),
    path(
        "configuracion/historicos/lotes/<int:pk>/estado/",
        EstadoLoteHistoricoView.as_view(),
        name="estado_lote_historico",
    ),
    path("configuracion/<str:circuito>/", ConfiguracionView.as_view(), name="configuracion"),
    path("configuracion/<str:circuito>/nuevo/", CampoView.as_view(), name="campo_nuevo"),
    path("configuracion/<str:circuito>/campos/<str:clave>/", CampoView.as_view(), name="campo"),
    path("reportes/gastos/", ReporteCuatrimestralGastosView.as_view(), name="reporte_gastos"),
    path("reportes/facturacion/", ReporteFacturacionView.as_view(), name="reporte_facturacion"),
    path("reportes/historicos/", ReporteHistoricoView.as_view(), name="reporte_historico"),
]
