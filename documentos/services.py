"""Incorporación, reemplazo y lectura; cada versión conserva sus bytes y metadatos."""

import uuid

from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.db import transaction

from comunes.models import Circuito, TramiteBase
from comunes.services import registrar_cabecera_gasto
from gastos.models import TipoFlujoGasto
from gastos.proyeccion_documental import TIPOS_RESPALDO_COMERCIAL
from identidad.services import Actor, has_capability

from .acceso import (
    DocumentoNoVisible,
    adjuntos_gastos_visibles,
    bloquear_facturacion_abierta,
    destino_visible,
    documentos_visibles,
)
from .models import Documento, RevisionDocumento
from .policy import ArchivoInvalido, ArchivoValidado, validar_archivo
from .storage import construir_almacenamiento

TIPOS_POR_CIRCUITO = {
    Circuito.GASTO: {
        Documento.Tipo.ANEXO_SOLICITUD: {
            Documento.Procedencia.SOLICITANTE,
            Documento.Procedencia.INTERNO_COOPERADORA,
        },
        Documento.Tipo.PRESUPUESTO_PROFORMA: {
            Documento.Procedencia.SOLICITANTE,
            Documento.Procedencia.INTERNO_COOPERADORA,
        },
        Documento.Tipo.FACTURA_PROVEEDOR: {
            Documento.Procedencia.SOLICITANTE,
            Documento.Procedencia.INTERNO_COOPERADORA,
        },
        Documento.Tipo.TICKET_NO_FISCAL: {
            Documento.Procedencia.SOLICITANTE,
            Documento.Procedencia.INTERNO_COOPERADORA,
        },
        Documento.Tipo.COMPROBANTE_PAGO: {Documento.Procedencia.EXTERNO_BANCO},
        Documento.Tipo.CONSTANCIA_RETENCION_ATP: {Documento.Procedencia.EXTERNO_ATP},
    },
    Circuito.FACTURACION: {
        Documento.Tipo.ANEXO_SOLICITUD: {
            Documento.Procedencia.SOLICITANTE,
            Documento.Procedencia.INTERNO_COOPERADORA,
        },
        Documento.Tipo.FACTURA_EMITIDA_XUBIO: {
            Documento.Procedencia.EXTERNO_XUBIO,
            Documento.Procedencia.EXTERNO_OTRO,
        },
        Documento.Tipo.NOTA_CREDITO_XUBIO: {
            Documento.Procedencia.EXTERNO_XUBIO,
            Documento.Procedencia.EXTERNO_OTRO,
        },
        Documento.Tipo.NOTA_DEBITO_XUBIO: {
            Documento.Procedencia.EXTERNO_XUBIO,
            Documento.Procedencia.EXTERNO_OTRO,
        },
        Documento.Tipo.COMPROBANTE_COBRO: {
            Documento.Procedencia.SOLICITANTE,
            Documento.Procedencia.EXTERNO_BANCO,
        },
    },
}

# Compatibilidad de entrada para clientes del primer tramo. La migración
# convierte sólo estos códigos conocidos; nunca interpreta documentos antiguos.
TIPOS_ANTERIORES = {
    "PRESUPUESTO": Documento.Tipo.PRESUPUESTO_PROFORMA,
    "TICKET_PROVEEDOR": Documento.Tipo.TICKET_NO_FISCAL,
    "FACTURA_EMITIDA": Documento.Tipo.FACTURA_EMITIDA_XUBIO,
    "NOTA_CREDITO": Documento.Tipo.NOTA_CREDITO_XUBIO,
    "NOTA_DEBITO": Documento.Tipo.NOTA_DEBITO_XUBIO,
}
TIPOS_ELEGIBLES_PAGO_GASTOS = frozenset(
    {
        Documento.Tipo.FACTURA_PROVEEDOR,
        Documento.Tipo.PRESUPUESTO_PROFORMA,
    }
)
TIPOS_EXTERNO_EVENTO = frozenset(
    {
        Documento.Tipo.COMPROBANTE_COBRO,
        Documento.Tipo.ANEXO_SOLICITUD,
    }
)


class AlmacenamientoNoDisponible(OSError):
    """La escritura privada falló; se intentó compensar cualquier archivo creado."""


def almacenamiento() -> Storage:
    return construir_almacenamiento()


def _exigir(actor: Actor | None, capacidad: str) -> None:
    if not has_capability(actor, capacidad):
        raise PermissionDenied("Capacidad documental insuficiente.")


def _validar_clasificacion(
    actor: Actor, circuito: str, tipo: str, procedencia: str, *, gasto=None
) -> None:
    if tipo not in Documento.Tipo.values or procedencia not in Documento.Procedencia.values:
        raise ArchivoInvalido("Tipo documental o procedencia no admitidos.")
    capacidad_global = (
        "gastos.consultar_todas" if circuito == Circuito.GASTO else "facturacion.consultar_todas"
    )
    if has_capability(actor, capacidad_global):
        if procedencia == Documento.Procedencia.SOLICITANTE:
            raise PermissionDenied("El personal no puede declarar procedencia del solicitante.")
    elif procedencia != Documento.Procedencia.SOLICITANTE or tipo not in {
        Documento.Tipo.ANEXO_SOLICITUD,
        Documento.Tipo.PRESUPUESTO_PROFORMA,
        Documento.Tipo.FACTURA_PROVEEDOR,
        Documento.Tipo.TICKET_NO_FISCAL,
        Documento.Tipo.COMPROBANTE_COBRO,
    }:
        raise PermissionDenied("El solicitante no puede declarar ese tipo o procedencia.")
    if (
        circuito == Circuito.GASTO
        and tipo in {Documento.Tipo.COMPROBANTE_PAGO, Documento.Tipo.CONSTANCIA_RETENCION_ATP}
        and not has_capability(actor, "gastos.registrar_pago")
    ):
        raise PermissionDenied(
            "Se requiere permiso de registro de pago para incorporar este tipo documental."
        )
    if procedencia not in TIPOS_POR_CIRCUITO[circuito].get(tipo, set()):
        raise ArchivoInvalido("Tipo y procedencia incompatibles con el circuito.")
    if (
        circuito == Circuito.GASTO
        and gasto is not None
        and tipo == Documento.Tipo.PRESUPUESTO_PROFORMA
        and gasto.tipo_flujo == TipoFlujoGasto.REINTEGRO
    ):
        raise ArchivoInvalido(
            "Un trámite de reintegro no admite presupuesto o proforma como respaldo."
        )


def incorporar(
    *,
    actor: Actor | None,
    referencia: str,
    archivo: object,
    tipo: str,
    procedencia: str,
    reemplaza_id: int | None = None,
    _escrituras=None,
) -> Documento:
    """Valida antes de escribir y compensa fallos internos de BD/almacenamiento.

    Los consumidores futuros no deben anidar esta carga en una transacción más
    amplia sin resolver su rollback exterior (pendiente explícito de #28).
    """
    destino = destino_visible(actor, referencia)
    _exigir(actor, "documentos.incorporar")
    tipo = TIPOS_ANTERIORES.get(tipo, tipo)
    _validar_clasificacion(actor, destino.ref.circuito, tipo, procedencia, gasto=destino.gasto)
    validado = archivo if isinstance(archivo, ArchivoValidado) else validar_archivo(archivo)
    ruta = f"documentos/{uuid.uuid4().hex}"
    storage = almacenamiento()
    guardado = None
    try:
        with transaction.atomic():
            base = registrar_cabecera_gasto(destino.gasto) if destino.gasto else destino.base
            bloquear_facturacion_abierta(
                base,
                permitir_cerrada=(
                    destino.ref.circuito == Circuito.FACTURACION
                    and tipo == Documento.Tipo.COMPROBANTE_COBRO
                ),
            )
            # La revalidación cubre cambios de titular entre consulta y bloqueo.
            destino_visible(actor, referencia)
            anterior = None
            if reemplaza_id is not None:
                anterior = obtener(
                    actor=actor, documento_id=reemplaza_id, capacidad="documentos.incorporar"
                )
                if anterior.tramite_base_id != base.pk or anterior.tipo != tipo:
                    raise ArchivoInvalido("El reemplazo debe conservar trámite y tipo.")
                bloquear_serie(anterior)
                if Documento.objects.filter(reemplaza=anterior).exists():
                    raise ArchivoInvalido("La versión ya fue reemplazada.")
                # SEC-01: un solicitante en Gastos sólo puede reemplazar versiones propias
                # (procedencia SOLICITANTE) cuya última revisión sea OBSERVADO o RECHAZADO.
                # En Facturación, COMPROBANTE_COBRO conserva su reemplazo gobernado por
                # facturacion.cobros/workflow (correcciones y rectificaciones del titular).
                exige_revision_negativa = (
                    destino.ref.circuito == Circuito.GASTO
                    and not has_capability(actor, "gastos.consultar_todas")
                ) or (
                    destino.ref.circuito == Circuito.FACTURACION
                    and not has_capability(actor, "facturacion.consultar_todas")
                    and tipo != Documento.Tipo.COMPROBANTE_COBRO
                )
                if exige_revision_negativa:
                    ultima = anterior.revisiones.order_by("-id").first()
                    if (
                        anterior.procedencia != Documento.Procedencia.SOLICITANTE
                        or anterior.autor_id != actor.subject_id
                        or ultima is None
                        or ultima.resultado
                        not in {
                            RevisionDocumento.Resultado.OBSERVADO,
                            RevisionDocumento.Resultado.RECHAZADO,
                        }
                    ):
                        raise PermissionDenied(
                            "Sólo podés reemplazar documentos propios que hayan sido "
                            "observados o rechazados."
                        )
            if _escrituras is not None:
                _escrituras.registrar(storage, ruta)
            guardado = storage.save(ruta, ContentFile(validado.contenido))
            if _escrituras is not None:
                _escrituras.registrar(storage, guardado)
            documento = Documento.objects.create(
                solicitud_gasto=destino.gasto,
                tramite_base=base,
                tipo=tipo,
                procedencia=procedencia,
                archivo=guardado,
                nombre_original=validado.nombre,
                formato=validado.formato,
                tamano=len(validado.contenido),
                sha256=validado.sha256,
                autor_id=actor.subject_id,
                serie=anterior.serie if anterior else uuid.uuid4(),
                version=anterior.version + 1 if anterior else 1,
                reemplaza=anterior,
            )
            if destino.gasto is not None and tipo in TIPOS_RESPALDO_COMERCIAL:
                from avisos.models import TipoAviso
                from avisos.services import programar_aviso_evento_gasto

                programar_aviso_evento_gasto(TipoAviso.RESPALDO_GASTO_INCORPORADO, documento.pk)
            return documento
    except Exception as exc:
        if _escrituras is not None:
            # La operación exterior conserva la excepción y compensa tras rollback.
            raise
        for nombre in {ruta, guardado} - {None}:
            try:
                storage.delete(nombre)
            except OSError:
                pass
        if isinstance(exc, OSError):
            raise AlmacenamientoNoDisponible("No se pudo guardar el archivo.") from exc
        raise


def incorporar_externo_evento(
    *,
    tramite_base: TramiteBase,
    archivo: object,
    tipo: str = Documento.Tipo.COMPROBANTE_COBRO,
    reemplaza_id: int | None = None,
    _escrituras=None,
) -> Documento:
    """Incorpora respaldo de participante externo en un trámite de evento sin cuenta.

    Conserva las validaciones de `policy.py`, el almacenamiento privado y el rollback
    de `operacion_documental()`, sin abrir `incorporar()` a actores anónimos.
    """
    if (
        not isinstance(tramite_base, TramiteBase)
        or tramite_base.circuito != Circuito.FACTURACION
        or not tramite_base.solicitante_actor_id.startswith("evento:")
        or len(tramite_base.solicitante_actor_id) <= 7
    ):
        raise PermissionDenied("Solo se admite incorporación externa para trámites de evento.")
    tipo = TIPOS_ANTERIORES.get(tipo, tipo)
    if tipo not in TIPOS_EXTERNO_EVENTO:
        raise ArchivoInvalido("Tipo documental no admitido para participante externo de evento.")
    validado = archivo if isinstance(archivo, ArchivoValidado) else validar_archivo(archivo)
    ruta = f"documentos/{uuid.uuid4().hex}"
    storage = almacenamiento()
    guardado = None
    try:
        with transaction.atomic():
            base = TramiteBase.objects.select_for_update().get(pk=tramite_base.pk)
            if (
                base.circuito != Circuito.FACTURACION
                or not base.solicitante_actor_id.startswith("evento:")
                or len(base.solicitante_actor_id) <= 7
            ):
                raise PermissionDenied(
                    "Solo se admite incorporación externa para trámites de evento."
                )
            bloquear_facturacion_abierta(
                base,
                permitir_cerrada=(tipo == Documento.Tipo.COMPROBANTE_COBRO),
            )
            anterior = None
            if reemplaza_id is not None:
                anterior = Documento.objects.filter(
                    pk=reemplaza_id,
                    tramite_base=base,
                    tipo=tipo,
                    procedencia=Documento.Procedencia.SOLICITANTE,
                    autor__isnull=True,
                ).first()
                if anterior is None:
                    raise ArchivoInvalido("El reemplazo debe conservar trámite, tipo y autoría.")
                bloquear_serie(anterior)
                if Documento.objects.filter(reemplaza=anterior).exists():
                    raise ArchivoInvalido("La versión ya fue reemplazada.")
            if _escrituras is not None:
                _escrituras.registrar(storage, ruta)
            guardado = storage.save(ruta, ContentFile(validado.contenido))
            if _escrituras is not None:
                _escrituras.registrar(storage, guardado)
            return Documento.objects.create(
                solicitud_gasto=None,
                tramite_base=base,
                tipo=tipo,
                procedencia=Documento.Procedencia.SOLICITANTE,
                archivo=guardado,
                nombre_original=validado.nombre,
                formato=validado.formato,
                tamano=len(validado.contenido),
                sha256=validado.sha256,
                autor=None,
                serie=anterior.serie if anterior else uuid.uuid4(),
                version=anterior.version + 1 if anterior else 1,
                reemplaza=anterior,
            )
    except Exception as exc:
        if _escrituras is not None:
            raise
        for nombre in {ruta, guardado} - {None}:
            try:
                storage.delete(nombre)
            except OSError:
                pass
        if isinstance(exc, OSError):
            raise AlmacenamientoNoDisponible("No se pudo guardar el archivo.") from exc
        raise


def bloquear_serie(documento: Documento) -> None:
    """Todos los reemplazos y verificaciones C01 bloquean la misma fila raíz."""
    Documento.objects.select_for_update().get(serie=documento.serie, version=1)


def listar(*, actor: Actor | None, referencia: str):
    destino = destino_visible(actor, referencia)
    _exigir(actor, "documentos.consultar_metadatos")
    # La lectura de un gasto nuevo sin cabecera devuelve vacío, sin crear filas.
    return documentos_visibles(actor).filter(tramite_base=destino.base).order_by("id")


def obtener(*, actor: Actor | None, documento_id: int, capacidad: str) -> Documento:
    _exigir(actor, capacidad)
    documento = documentos_visibles(actor).filter(pk=documento_id).first()
    if documento is None:
        raise DocumentoNoVisible("Documento inexistente o no visible.")
    return documento


def obtener_archivo(*, actor: Actor | None, documento_id: int) -> Documento:
    """Autoriza la descarga general o la lectura acotada de adjuntos de Gastos."""
    capacidad_general = "documentos.recuperar_contenido"
    if not has_capability(actor, capacidad_general):
        documento = adjuntos_gastos_visibles(actor).filter(pk=documento_id).first()
        if documento is not None:
            return documento
    return obtener(actor=actor, documento_id=documento_id, capacidad=capacidad_general)


def metadatos(documento: Documento) -> dict:
    """Expone identidad y versión lógica, nunca la ruta física del archivo."""
    return {
        "id": documento.pk,
        "tramite": documento.referencia_tramite,
        "tipo": documento.tipo,
        "procedencia": documento.procedencia,
        "nombre": documento.nombre_original,
        "formato": documento.formato,
        "tamano": documento.tamano,
        "autor_id": documento.autor_id,
        "fecha_incorporacion": documento.fecha_incorporacion.isoformat(),
        "version": documento.version,
    }
