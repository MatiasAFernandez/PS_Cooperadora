"""Rutas de solicitudes de facturación."""

from django.urls import path

from . import views
from .exportacion import ExportarSolicitudPDFView
from .views_cobros import (
    ModificarCobroView,
    RectificarCobroView,
    RegistrarCobroView,
    VerificarCobroView,
)
from .views_comprobantes import ModificarComprobanteView, RegistrarComprobanteView
from .views_conciliacion_xubio import ConciliarXubioView
from .views_documentacion import DescargaZipBandejaFacturacionView
from .views_emision_individual import EmitirFacturaXubioView
from .views_envios import (
    ConfirmarRecepcionView,
    DeclararEnvioView,
    EnviarComprobanteCorreoView,
)
from .views_eventos import (
    CambiarEstadoEventoView,
    CrearEventoPublicoView,
    EditarEventoPublicoView,
    ListaEventosPublicosView,
)
from .views_eventos_publico import EventoPublicoView
from .views_importacion import (
    DescargarPlantillaImportacionView,
    ImportarSolicitudesView,
)
from .views_lotes_xubio import (
    CancelarLoteXubioView,
    CentroLotesXubioView,
    DescargarLoteXubioView,
    DetalleLoteXubioView,
    EmitirLoteXubioView,
    ReintentarEmisionLoteXubioView,
)
from .views_seguimiento import ActualizarRespaldoView, ResolverTramiteView
from .views_seguimiento_eventos import (
    ReenviarEnlaceSeguimientoView,
    SeguimientoEventoCorregirCobroView,
    SeguimientoEventoCorregirView,
    SeguimientoEventoDetalleView,
    SeguimientoEventoDocumentoView,
    SeguimientoEventoInformarCobroView,
)
from .views_xubio import ReintentarPdfXubioView, VincularXubioView

app_name = "facturacion"
urlpatterns = [
    path("<int:numero>/comprobantes/<int:comprobante_id>/envio/",
         DeclararEnvioView.as_view(), name="declarar_envio"),
    path(
        "<int:numero>/comprobantes/<int:comprobante_id>/enviar-correo/",
        EnviarComprobanteCorreoView.as_view(),
        name="enviar_comprobante_correo",
    ),
    path("<int:numero>/envios/<int:envio_id>/recepcion/",
         ConfirmarRecepcionView.as_view(), name="confirmar_recepcion"),
    path("<int:numero>/cobros/<int:cobro_id>/corregir/", ModificarCobroView.as_view(),
         name="corregir_cobro"),
    path("<int:numero>/cobros/<int:cobro_id>/rectificar/", RectificarCobroView.as_view(),
         name="rectificar_cobro"),
    path("<int:numero>/exportar.pdf", ExportarSolicitudPDFView.as_view(), name="exportar_pdf"),
    path("<int:numero>/resolver/", ResolverTramiteView.as_view(), name="resolver"),
    path("<int:numero>/respaldos/<str:clase>/<int:objeto_id>/", ActualizarRespaldoView.as_view(),
         name="actualizar_respaldo"),
    path("<int:numero>/cobros/nuevo/", RegistrarCobroView.as_view(), name="registrar_cobro"),
    path("<int:numero>/cobros/<int:cobro_id>/verificar/", VerificarCobroView.as_view(),
         name="verificar_cobro"),
    path("", views.ListaSolicitudesView.as_view(), name="lista"),
    path(
        "documentacion.zip",
        DescargaZipBandejaFacturacionView.as_view(),
        name="descarga_zip_bandeja",
    ),
    path("eventos/<slug:slug>/", EventoPublicoView.as_view(), name="evento_publico"),
    path(
        "seguimiento/<str:token>/",
        SeguimientoEventoDetalleView.as_view(),
        name="evento_seguimiento",
    ),
    path(
        "seguimiento/<str:token>/corregir/",
        SeguimientoEventoCorregirView.as_view(),
        name="evento_seguimiento_corregir",
    ),
    path(
        "seguimiento/<str:token>/cobros/nuevo/",
        SeguimientoEventoInformarCobroView.as_view(),
        name="evento_seguimiento_cobro_nuevo",
    ),
    path(
        "seguimiento/<str:token>/cobros/<int:cobro_id>/corregir/",
        SeguimientoEventoCorregirCobroView.as_view(),
        name="evento_seguimiento_cobro_corregir",
    ),
    path(
        "seguimiento/<str:token>/documentos/<int:documento_id>/",
        SeguimientoEventoDocumentoView.as_view(),
        name="evento_seguimiento_documento",
    ),
    path(
        "<int:numero>/seguimiento-evento/reenviar/",
        ReenviarEnlaceSeguimientoView.as_view(),
        name="reenviar_enlace_seguimiento",
    ),
    path("eventos-gestion/", ListaEventosPublicosView.as_view(), name="eventos_lista"),
    path("eventos-gestion/nuevo/", CrearEventoPublicoView.as_view(), name="eventos_crear"),
    path(
        "eventos-gestion/<int:evento_id>/editar/",
        EditarEventoPublicoView.as_view(),
        name="eventos_editar",
    ),
    path(
        "eventos-gestion/<int:evento_id>/estado/",
        CambiarEstadoEventoView.as_view(),
        name="eventos_cambiar_estado",
    ),
    path("xubio/", CentroLotesXubioView.as_view(), name="xubio_lotes"),
    path("xubio/emitir/", EmitirLoteXubioView.as_view(), name="xubio_lote_emitir"),
    path("xubio/conciliar/", ConciliarXubioView.as_view(), name="xubio_conciliar"),
    path(
        "xubio/lotes/<int:lote_id>/",
        DetalleLoteXubioView.as_view(),
        name="xubio_lote_detalle",
    ),
    path(
        "xubio/lotes/<int:lote_id>/descargar.zip",
        DescargarLoteXubioView.as_view(),
        name="xubio_lote_descargar",
    ),
    path(
        "xubio/lotes/<int:lote_id>/cancelar/",
        CancelarLoteXubioView.as_view(),
        name="xubio_lote_cancelar",
    ),
    path(
        "xubio/lotes/<int:lote_id>/reintentar-emision/",
        ReintentarEmisionLoteXubioView.as_view(),
        name="xubio_lote_reintentar_emision",
    ),
    path("nueva/", views.PresentarSolicitudView.as_view(), name="presentar"),
    path("importar/", ImportarSolicitudesView.as_view(), name="importar"),
    path(
        "importar/plantilla.<str:formato>",
        DescargarPlantillaImportacionView.as_view(),
        name="importar_plantilla",
    ),
    path("<int:numero>/", views.DetalleSolicitudView.as_view(), name="detalle"),
    path("<int:numero>/observar/", views.ObservarSolicitudView.as_view(), name="observar"),
    path("<int:numero>/corregir/", views.CorregirSolicitudView.as_view(), name="corregir"),
    path("<int:numero>/comprobantes/nuevo/", RegistrarComprobanteView.as_view(),
         name="registrar_comprobante"),
    path("<int:numero>/comprobantes/xubio/", VincularXubioView.as_view(),
         name="vincular_xubio"),
    path(
        "<int:numero>/comprobantes/xubio/emitir/",
        EmitirFacturaXubioView.as_view(),
        name="emitir_xubio",
    ),
    path(
        "<int:numero>/comprobantes/<int:comprobante_id>/xubio/pdf/",
        ReintentarPdfXubioView.as_view(),
        name="reintentar_pdf_xubio",
    ),
    path(
        "<int:numero>/comprobantes/<int:comprobante_id>/modificar/",
        ModificarComprobanteView.as_view(),
        name="modificar_comprobante",
    ),
]
