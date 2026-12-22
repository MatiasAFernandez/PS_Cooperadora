"""Vistas Django de importación masiva de solicitudes de facturación desde Excel/CSV (#264)."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import render

from comunes.models import Circuito
from identidad.bloqueos_presentacion import permiso_para_actor
from identidad.services import has_capability

from .comprobantes import puede_registrar_comprobante
from .importacion_solicitudes import (
    MAX_ARCHIVO_IMPORTACION,
    MAX_FILAS_IMPORTACION,
    confirmar_importacion_solicitudes,
    generar_plantilla_csv,
    generar_plantilla_xlsx,
    obtener_catalogos_activos,
    previsualizar_importacion_solicitudes,
    resolver_nombre_solicitante_por_defecto,
)
from .mora import evaluar_mora_facturacion
from .views import FacturacionView


def _verificar_bloqueo_presentacion(request, actor):
    """Replica el chequeo de bloqueo manual y mora de `PresentarSolicitudView`."""
    permiso = permiso_para_actor(actor, Circuito.FACTURACION)
    mora = evaluar_mora_facturacion(actor, permiso)
    motivo = permiso.mensaje_bloqueo_manual or permiso.mensaje_bloqueo_automatico(mora)
    if motivo:
        return render(
            request,
            "comunes/presentacion_bloqueada.html",
            {
                "actor": actor,
                "mensaje": motivo,
                "url_listado": "facturacion:lista",
                "circuito": "Facturación",
            },
            status=403,
        )
    return None


class DescargarPlantillaImportacionView(FacturacionView):
    """Descarga la plantilla modelo en `.xlsx` (con hoja de referencia) o `.csv` (UTF-8 BOM)."""

    def get(self, request, formato: str):
        if not has_capability(self.actor, "facturacion.presentar"):
            raise PermissionDenied
        if formato == "xlsx":
            contenido = generar_plantilla_xlsx(obtener_catalogos_activos())
            respuesta = HttpResponse(
                contenido,
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            respuesta["Content-Disposition"] = (
                'attachment; filename="plantilla_solicitudes_facturacion.xlsx"'
            )
            respuesta["Cache-Control"] = "no-store"
            return respuesta
        if formato == "csv":
            contenido = generar_plantilla_csv()
            respuesta = HttpResponse(contenido, content_type="text/csv; charset=utf-8")
            respuesta["Content-Disposition"] = (
                'attachment; filename="plantilla_solicitudes_facturacion.csv"'
            )
            respuesta["Cache-Control"] = "no-store"
            return respuesta
        raise Http404


class ImportarSolicitudesView(FacturacionView):
    """Flujo en 3 pasos: carga de planilla -> vista previa semáforo -> confirmación."""

    def _exigir_permiso(self) -> None:
        if not has_capability(self.actor, "facturacion.presentar"):
            raise PermissionDenied

    def _contexto_base(
        self,
        request,
        *,
        previsualizacion=None,
        resultado=None,
        errores_generales: list[str] | None = None,
        errores_campos: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        return {
            "actor": self.actor,
            "puede_registrar_comprobante": puede_registrar_comprobante(self.actor),
            "nombre_solicitante_default": resolver_nombre_solicitante_por_defecto(
                user=request.user, actor=self.actor
            ),
            "max_filas": MAX_FILAS_IMPORTACION,
            "max_mb": MAX_ARCHIVO_IMPORTACION // (1024 * 1024),
            "max_bytes": MAX_ARCHIVO_IMPORTACION,
            "previsualizacion": previsualizacion,
            "resultado": resultado,
            "errores_generales": list(errores_generales or []),
            "errores_campos": dict(errores_campos or {}),
        }

    def get(self, request):
        self._exigir_permiso()
        if bloqueado := _verificar_bloqueo_presentacion(request, self.actor):
            return bloqueado
        return render(request, "facturacion/importar.html", self._contexto_base(request))

    def post(self, request):
        self._exigir_permiso()
        if bloqueado := _verificar_bloqueo_presentacion(request, self.actor):
            return bloqueado

        accion = (request.POST.get("accion") or "").strip().lower()
        if accion == "previsualizar":
            archivo = request.FILES.get("archivo")
            if archivo is None:
                contexto = self._contexto_base(
                    request,
                    errores_campos={
                        "archivo": ["Seleccioná una planilla Excel (.xlsx) o CSV (.csv)."]
                    },
                )
                return render(request, "facturacion/importar.html", contexto, status=400)
            try:
                previsualizacion = previsualizar_importacion_solicitudes(
                    actor=self.actor,
                    archivo=archivo,
                    user=request.user,
                )
            except ValidationError as exc:
                contexto = self._contexto_base(
                    request,
                    errores_campos={"archivo": [str(m) for m in exc.messages]},
                )
                return render(request, "facturacion/importar.html", contexto, status=400)
            return render(
                request,
                "facturacion/importar.html",
                self._contexto_base(request, previsualizacion=previsualizacion),
            )

        if accion == "confirmar":
            preview_token = request.POST.get("preview_token", "")
            filas_seleccionadas = request.POST.getlist("filas_seleccionadas")
            try:
                resultado = confirmar_importacion_solicitudes(
                    actor=self.actor,
                    preview_token=preview_token,
                    filas_seleccionadas=filas_seleccionadas,
                )
            except ValidationError as exc:
                contexto = self._contexto_base(
                    request,
                    errores_generales=[str(m) for m in exc.messages],
                )
                return render(request, "facturacion/importar.html", contexto, status=400)
            return render(
                request,
                "facturacion/importar.html",
                self._contexto_base(request, resultado=resultado),
            )

        contexto = self._contexto_base(
            request,
            errores_generales=["La acción solicitada no es válida."],
        )
        return render(request, "facturacion/importar.html", contexto, status=400)
