from django.urls import path

from facturacion import importacion_historica as historicos_facturacion
from facturacion.views_documentacion import DescargaDocumentalFacturacionView
from gastos.views import ReporteCuatrimestralGastosView

from .views import CampoView, ConfiguracionView, ReporteFacturacionView
from .views_historicos import (
    ConfiguracionHistoricosView,
    EstadoLoteHistoricoView,
    ReporteHistoricoView,
)
from .views_permisos import PermisosSolicitanteView, PermisosView

app_name = "gestion"
_HISTORICOS_FACTURACION = {
    "servicio": historicos_facturacion,
    "ruta_config": "gestion:configuracion_historicos_facturacion",
    "ruta_estado": "gestion:estado_lote_historico_facturacion",
    "ruta_reporte": "gestion:reporte_facturacion",
    "capacidad_reporte": "facturacion.consultar_todas",
}
urlpatterns = [
    path("permisos/", PermisosView.as_view(), name="permisos"),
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
    path(
        "configuracion/historicos/facturacion/",
        ConfiguracionHistoricosView.as_view(**_HISTORICOS_FACTURACION),
        name="configuracion_historicos_facturacion",
    ),
    path(
        "configuracion/historicos/facturacion/lotes/<int:pk>/estado/",
        EstadoLoteHistoricoView.as_view(**_HISTORICOS_FACTURACION),
        name="estado_lote_historico_facturacion",
    ),
    path("configuracion/<str:circuito>/", ConfiguracionView.as_view(), name="configuracion"),
    path("configuracion/<str:circuito>/nuevo/", CampoView.as_view(), name="campo_nuevo"),
    path("configuracion/<str:circuito>/campos/<str:clave>/", CampoView.as_view(), name="campo"),
    path("reportes/gastos/", ReporteCuatrimestralGastosView.as_view(), name="reporte_gastos"),
    path("reportes/facturacion/", ReporteFacturacionView.as_view(), name="reporte_facturacion"),
    path(
        "reportes/facturacion/documentacion/",
        DescargaDocumentalFacturacionView.as_view(),
        name="descarga_documental_facturacion",
    ),
    path("reportes/historicos/", ReporteHistoricoView.as_view(), name="reporte_historico"),
]
