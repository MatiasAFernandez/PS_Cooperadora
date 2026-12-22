"""Formulario de registro externo, integrado al detalle y al layout de facturación."""

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import render
from django.utils import timezone

from documentos.policy import ArchivoInvalido
from identidad.services import has_capability

from .comprobantes import (
    autorizar_registro,
    corregir_comprobante,
    puede_aceptar_al_registrar,
    puede_registrar_comprobante,
    registrar_comprobante,
)
from .forms_comprobantes import DATOS_COMPROBANTE, ComprobanteExternoForm, ModificarComprobanteForm
from .permissions import ObjetoNoVisibleError
from .seguimiento import (
    actualizar_respaldo,
    diagnostico,
    exigir_abierta,
    puede_actualizar_respaldo,
    respaldo_actual,
    sucesores_respaldo_comprobante,
)
from .views import (
    FacturacionView,
    _bandeja_param,
    _errores,
    _marcar_campos_invalidos,
    _query_bandeja,
    _redirigir_detalle,
)
from .workflow import ConflictoConcurrenciaError


def _sugerencias_emisor_desde_settings() -> dict[str, object]:
    """Sugiere defaults editables desde `settings.XUBIO_*` sin hardcodear valores."""
    sugerencias: dict[str, object] = {}
    cuit_raw = getattr(settings, "XUBIO_CUIT_EMISOR", None)
    if isinstance(cuit_raw, str):
        cuit_limpio = cuit_raw.strip().replace("-", "").replace(" ", "")
        if cuit_limpio:
            sugerencias["cuit_emisor"] = cuit_limpio
    letra_raw = getattr(settings, "XUBIO_EXPORT_LETRA_DEFAULT", None)
    if isinstance(letra_raw, str):
        letra_limpia = letra_raw.strip().upper()
        if len(letra_limpia) == 1 and "A" <= letra_limpia <= "Z":
            sugerencias["letra"] = letra_limpia
    pv_raw = getattr(settings, "XUBIO_EXPORT_PUNTO_VENTA_DEFAULT", None)
    if pv_raw not in (None, ""):
        pv_texto = str(pv_raw).strip()
        if pv_texto.isascii() and pv_texto.isdigit():
            pv_num = int(pv_texto)
            if 1 <= pv_num <= 99999:
                sugerencias["punto_venta"] = pv_num
    return sugerencias


class RegistrarComprobanteView(FacturacionView):
    def mostrar(self, request, solicitud, form, status=200):
        _marcar_campos_invalidos(form)
        bandeja = _bandeja_param(request)
        return render(
            request,
            "facturacion/comprobante_form.html",
            {
                "actor": self.actor,
                "solicitud": solicitud,
                "form": form,
                "factura": solicitud.comprobantes.filter(tipo="FACTURA").first(),
                "xubio_enabled": bool(settings.XUBIO_ENABLED),
                "bandeja_actual": bandeja,
                "bandeja_query": _query_bandeja(bandeja),
            },
            status=status,
        )

    def get(self, request, numero):
        solicitud = autorizar_registro(self.actor, numero)
        hoy = timezone.localdate()
        initial: dict[str, object] = {
            "importe": solicitud.importe_factura,
            "destinatario": solicitud.email_envio_factura,
            "fecha_emision": hoy,
            "fecha_envio": hoy,
        }
        factura_vigente = solicitud.comprobantes.filter(tipo="FACTURA").first()
        if factura_vigente is not None:
            initial["cuit_emisor"] = factura_vigente.cuit_emisor
            initial["letra"] = factura_vigente.letra
            initial["punto_venta"] = factura_vigente.punto_venta
        else:
            initial.update(_sugerencias_emisor_desde_settings())
        form = ComprobanteExternoForm(
            initial=initial,
            puede_aceptar=puede_aceptar_al_registrar(self.actor),
        )
        return self.mostrar(request, solicitud, form)

    def post(self, request, numero):
        solicitud = autorizar_registro(self.actor, numero)
        form = ComprobanteExternoForm(
            request.POST, request.FILES, puede_aceptar=puede_aceptar_al_registrar(self.actor)
        )
        try:
            registrar_comprobante(
                actor=self.actor,
                numero_publico=numero,
                datos=request.POST,
                archivo_pdf=request.FILES.get("archivo_pdf"),
            )
        except ConflictoConcurrenciaError as exc:
            form.is_valid()
            form.add_error(None, str(exc))
            return self.mostrar(request, solicitud, form, 409)
        except (ValidationError, ArchivoInvalido) as exc:
            form.is_valid()
            _errores(form, exc, campo_archivo="archivo_pdf")
            return self.mostrar(request, solicitud, form, 400)
        return _redirigir_detalle(numero, _bandeja_param(request))


class ModificarComprobanteView(FacturacionView):
    def contexto(self, request, numero, comprobante_id):
        solicitud = self.objeto(numero)
        exigir_abierta(solicitud)
        comprobante = solicitud.comprobantes.filter(pk=comprobante_id).first()
        if comprobante is None:
            raise ObjetoNoVisibleError
        puede_corregir = puede_registrar_comprobante(self.actor)
        puede_vincular = puede_actualizar_respaldo(self.actor)
        if not (puede_corregir or puede_vincular):
            raise PermissionDenied
        anterior = respaldo_actual(comprobante)
        opciones = None
        if puede_vincular and anterior:
            opciones = sucesores_respaldo_comprobante(self.actor, anterior)
            if not puede_corregir:
                opciones = opciones.filter(procedencia=comprobante.procedencia)
        bandeja = _bandeja_param(request)
        datos = (request.POST, request.FILES) if request.method == "POST" else ()
        return dict(
            actor=self.actor,
            solicitud=solicitud,
            comprobante=comprobante,
            bandeja_actual=bandeja,
            bandeja_query=_query_bandeja(bandeja),
            documento_actual=(
                anterior if has_capability(self.actor, "documentos.consultar_metadatos") else None
            ),
            puede_corregir=puede_corregir,
            form=ModificarComprobanteForm(
                *datos,
                comprobante=comprobante,
                revision=diagnostico(solicitud)["revision"],
                puede_corregir=puede_corregir,
                puede_adjuntar=has_capability(self.actor, "documentos.incorporar"),
                opciones=opciones,
            ),
        )

    def get(self, request, numero, comprobante_id):
        return render(
            request,
            "facturacion/comprobante_form.html",
            self.contexto(request, numero, comprobante_id),
        )

    def post(self, request, numero, comprobante_id):
        contexto = self.contexto(request, numero, comprobante_id)
        form = contexto["form"]
        if "nuevo" not in form.fields and request.POST.get("nuevo"):
            raise PermissionDenied
        if "archivo_pdf" not in form.fields and request.FILES.get("archivo_pdf"):
            raise PermissionDenied
        if not contexto["puede_corregir"] and any(
            campo in request.POST for campo in DATOS_COMPROBANTE
        ):
            raise PermissionDenied
        status = 400
        try:
            if form.is_valid():
                self.guardar(numero, contexto)
                return _redirigir_detalle(numero, contexto["bandeja_actual"])
        except (ValidationError, ArchivoInvalido, ConflictoConcurrenciaError) as exc:
            _errores(form, exc, campo_archivo="archivo_pdf")
            if isinstance(exc, ConflictoConcurrenciaError):
                status = 409
        _marcar_campos_invalidos(form)
        return render(request, "facturacion/comprobante_form.html", contexto, status=status)

    def guardar(self, numero, contexto):
        form = contexto["form"]
        datos = form.cleaned_data
        comprobante = contexto["comprobante"]
        if datos["revision"] != form.initial["revision"]:
            raise ConflictoConcurrenciaError("El trámite cambió. Recargá el formulario.")
        nuevo = datos.get("nuevo")
        archivo = datos.get("archivo_pdf")
        if (archivo and not comprobante.documento_id) or any(
            datos[campo] != getattr(comprobante, campo) for campo in DATOS_COMPROBANTE
        ):
            corregir_comprobante(
                actor=self.actor,
                numero=numero,
                comprobante_id=comprobante.pk,
                datos=form.data,
                archivo_pdf=archivo,
            )
        elif nuevo or archivo:
            actualizar_respaldo(
                actor=self.actor,
                numero=numero,
                clase="comprobante",
                objeto_id=comprobante.pk,
                nuevo_id=nuevo.pk if nuevo else None,
                archivo=archivo,
                motivo=datos["motivo"],
                revision_esperada=datos["revision"],
            )
        else:
            raise ValidationError("Modificá algún dato o elegí un PDF.")
