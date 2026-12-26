"""Rutas URL del módulo de gastos."""

from django.urls import path

from gastos.views import (
    CentroCostoToggleActivoView,
    DeudaDocumentalGastosView,
    GestionCatalogosView,
    ReporteCuatrimestralGastosView,
    SolicitudGastoCerrarView,
    SolicitudGastoCorregirView,
    SolicitudGastoCreateView,
    SolicitudGastoDatosTransferenciaView,
    SolicitudGastoDecidirView,
    SolicitudGastoDetailView,
    SolicitudGastoDocumentosView,
    SolicitudGastoListView,
    SolicitudGastoPagoATPView,
    SolicitudGastoPagoRectificarView,
    SolicitudGastoPagoView,
    SolicitudGastoRecordatorioManualView,
)
from gastos.views_envio_proveedor import SolicitudGastoEnviarProveedorView
from gastos.views_excepciones import ExcepcionTitularView, TitularesExcepcionView
from gastos.views_proveedores import ProveedorFrecuenteGestionView, ProveedorFrecuenteToggleView
from gastos.views_rendicion import (
    RendicionMensualGastosView,
    SolicitudGastoDocumentosZipView,
)
from gastos.views_zip_bandeja import SolicitudGastoBandejaZipView

app_name = "gastos"

urlpatterns = [
    path("", SolicitudGastoListView.as_view(), name="lista"),
    path(
        "documentos-zip/",
        SolicitudGastoBandejaZipView.as_view(),
        name="bandeja_documentos_zip",
    ),
    path("presentar/", SolicitudGastoCreateView.as_view(), name="presentar"),
    path(
        "reportes/cuatrimestral/",
        ReporteCuatrimestralGastosView.as_view(),
        name="reporte_cuatrimestral",
    ),
    path(
        "reportes/rendicion-mensual/",
        RendicionMensualGastosView.as_view(),
        name="rendicion_mensual",
    ),
    path(
        "reportes/deuda-documental/",
        DeudaDocumentalGastosView.as_view(),
        name="deuda_documental",
    ),
    path(
        "reportes/excepciones-urgencia/",
        TitularesExcepcionView.as_view(),
        name="excepciones_urgencia",
    ),
    path(
        "reportes/excepciones-urgencia/<int:titular_id>/",
        ExcepcionTitularView.as_view(),
        name="excepcion_titular",
    ),
    path(
        "catalogos/",
        GestionCatalogosView.as_view(),
    ),
    path(
        "administracion/catalogos/",
        GestionCatalogosView.as_view(),
        name="gestion_catalogos",
    ),
    path(
        "administracion/centros-costo/<int:pk>/toggle/",
        CentroCostoToggleActivoView.as_view(),
        name="centro_costo_toggle",
    ),
    path(
        "administracion/proveedores-frecuentes/",
        ProveedorFrecuenteGestionView.as_view(),
        name="proveedores_frecuentes_gestion",
    ),
    path(
        "administracion/proveedores-frecuentes/<int:pk>/toggle/",
        ProveedorFrecuenteToggleView.as_view(),
        name="proveedor_frecuente_toggle",
    ),
    path(
        "<int:pk>/datos-transferencia/",
        SolicitudGastoDatosTransferenciaView.as_view(),
        name="datos-transferencia",
    ),
    path("<int:pk>/", SolicitudGastoDetailView.as_view(), name="detalle"),
    path("<int:pk>/cerrar/", SolicitudGastoCerrarView.as_view(), name="cerrar"),
    path("<int:pk>/corregir/", SolicitudGastoCorregirView.as_view(), name="corregir"),
    path(
        "<int:pk>/documentos/",
        SolicitudGastoDocumentosView.as_view(),
        name="documentos",
    ),
    path(
        "<int:pk>/documentos-zip/",
        SolicitudGastoDocumentosZipView.as_view(),
        name="documentos_zip",
    ),
    path("<int:pk>/decidir/", SolicitudGastoDecidirView.as_view(), name="decidir"),
    path("<int:pk>/pagar/", SolicitudGastoPagoView.as_view(), name="pagar"),
    path(
        "<int:pk>/pagar/rectificar/",
        SolicitudGastoPagoRectificarView.as_view(),
        name="pago_rectificar",
    ),
    path(
        "<int:pk>/pagar/atp/",
        SolicitudGastoPagoATPView.as_view(),
        name="pago_atp",
    ),
    path(
        "<int:pk>/pago/enviar-proveedor/",
        SolicitudGastoEnviarProveedorView.as_view(),
        name="pago_enviar_proveedor",
    ),
    path(
        "<int:pk>/recordatorio-manual/",
        SolicitudGastoRecordatorioManualView.as_view(),
        name="recordatorio_manual",
    ),
]
