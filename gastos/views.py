"""Punto de entrada de las vistas del circuito de gastos.

Las vistas viven en submódulos por responsabilidad (#163). Este módulo conserva
los nombres públicos que importan `gastos.urls` y `gestion`. Las pruebas que
sustituyen dependencias deben parchear el submódulo donde se resuelve el nombre.
"""

from gastos.views_bandeja import (
    DeudaDocumentalGastosView,
    ReporteCuatrimestralGastosView,
    SolicitudGastoListView,
)
from gastos.views_catalogos import (
    CentroCostoToggleActivoView,
    GestionCatalogosView,
    contexto_catalogos,
)
from gastos.views_detalle import (
    SolicitudGastoDetailView,
    SolicitudGastoRecordatorioManualView,
)
from gastos.views_pago_atp import SolicitudGastoPagoATPView
from gastos.views_pagos import SolicitudGastoPagoRectificarView, SolicitudGastoPagoView
from gastos.views_presentacion import SolicitudGastoCreateView
from gastos.views_tramite import (
    SolicitudGastoCerrarView,
    SolicitudGastoCorregirView,
    SolicitudGastoDecidirView,
    SolicitudGastoDocumentosView,
)
from gastos.views_transferencia import SolicitudGastoDatosTransferenciaView

__all__ = [
    "CentroCostoToggleActivoView",
    "DeudaDocumentalGastosView",
    "GestionCatalogosView",
    "ReporteCuatrimestralGastosView",
    "SolicitudGastoCerrarView",
    "SolicitudGastoCorregirView",
    "SolicitudGastoCreateView",
    "SolicitudGastoDatosTransferenciaView",
    "SolicitudGastoDecidirView",
    "SolicitudGastoDetailView",
    "SolicitudGastoDocumentosView",
    "SolicitudGastoListView",
    "SolicitudGastoPagoATPView",
    "SolicitudGastoPagoRectificarView",
    "SolicitudGastoPagoView",
    "SolicitudGastoRecordatorioManualView",
    "contexto_catalogos",
]
