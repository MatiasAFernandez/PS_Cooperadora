"""Diagnóstico reproducible y resolución explícita del trámite de facturación."""

import hashlib
import json
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Prefetch

from comunes.models import TramiteBase
from comunes.templatetags.formato_ars import ars
from documentos.acceso import documentos_visibles
from documentos.models import Documento, RevisionDocumento
from documentos.operaciones import operacion_documental
from documentos.policy import validar_archivo
from documentos.revision import version_aceptada
from documentos.services import bloquear_serie, incorporar
from identidad.services import has_capability

from .choices import ModalidadCobro
from .comprobantes import pdf_comprobante
from .models import (
    ActualizacionRespaldo,
    CobroExterno,
    ComprobanteExterno,
    EventoFacturacion,
    SolicitudFacturacion,
    VinculoComprobanteXubio,
)
from .permissions import ObjetoNoVisibleError, filtrar_solicitudes_visibles
from .workflow import ConflictoConcurrenciaError, _evento, _serializar

TERMINALES = {"CERRADA", "ANULADA"}


def importes_cobro(comprobantes, cobros):
    cero = Decimal("0.00")
    neto = sum(
        (-c.importe if c.tipo == "NOTA_CREDITO" else c.importe for c in comprobantes), cero
    )
    confirmado = sum((c.importe for c in cobros if c.resultado == "CONFIRMADO"), cero)
    pendiente = sum((c.importe for c in cobros if c.resultado == "PENDIENTE"), cero)
    return dict(
        hay_factura=any(c.tipo == "FACTURA" for c in comprobantes),
        neto=neto,
        confirmado=confirmado,
        pendiente=pendiente,
        registrado=confirmado + pendiente,
        restante=max(neto - confirmado, cero),
    )


def estado_visible(solicitud):
    if solicitud.estado != "PRESENTADA":
        return solicitud.get_estado_display()
    importes = importes_cobro(solicitud.comprobantes.all(), solicitud.cobros.all())
    if not importes["hay_factura"]:
        return "Presentada"
    return (
        "Cobrada en revisión"
        if 0 <= importes["neto"] <= importes["confirmado"]
        else "Facturada pendiente de cobro"
    )


def exigir_abierta(solicitud):
    if solicitud.estado in TERMINALES:
        raise PermissionDenied("El trámite es terminal y sólo admite consulta.")


def exigir_no_anulada(solicitud):
    if solicitud.estado == "ANULADA":
        raise PermissionDenied("El trámite fue anulado y sólo admite consulta.")


def motivo_valido(motivo, *, obligatorio=True):
    if motivo is None and not obligatorio:
        return ""
    if (
        not isinstance(motivo, str)
        or len(motivo) > 2000
        or "\x00" in motivo
        or (obligatorio and not motivo.strip())
    ):
        raise ValidationError("Indicá un motivo con texto de hasta 2000 caracteres.")
    return motivo.strip()


def prefetch_actualizaciones_respaldo():
    """Prefetch independiente de actualizaciones de respaldo ordenadas por ID."""
    return Prefetch(
        "actualizaciones_respaldo",
        queryset=ActualizacionRespaldo.objects.select_related("nuevo").order_by("id"),
    )


def _id_respaldo_actual(objeto, *, refrescar=False):
    if not refrescar:
        cache = getattr(objeto, "_prefetched_objects_cache", None)
        if cache and "actualizaciones_respaldo" in cache:
            actualizaciones = cache["actualizaciones_respaldo"]
            if actualizaciones:
                return max(actualizaciones, key=lambda a: a.pk).nuevo_id
            return objeto.documento_id
    actualizacion_id = (
        objeto.actualizaciones_respaldo.order_by("id").values_list("nuevo_id", flat=True).last()
    )
    return actualizacion_id if actualizacion_id is not None else objeto.documento_id


def respaldo_actual(objeto, *, refrescar=False):
    if not refrescar:
        cache = getattr(objeto, "_prefetched_objects_cache", None)
        if cache and "actualizaciones_respaldo" in cache:
            actualizaciones = cache["actualizaciones_respaldo"]
            if actualizaciones:
                return max(actualizaciones, key=lambda a: a.pk).nuevo
            return objeto.documento
    actualizacion = objeto.actualizaciones_respaldo.select_related("nuevo").order_by("id").last()
    return actualizacion.nuevo if actualizacion else objeto.documento


def _id_respaldo_inicial_retirado(snapshot) -> int | None:
    """Extrae de forma estricta (fail-closed) el ID retirado en un snapshot v1 de CORRECCION."""
    if not isinstance(snapshot, dict):
        return None
    esquema = snapshot.get("esquema_version")
    if type(esquema) is not int or esquema != 1:
        return None
    if snapshot.get("tipo_evento") != "CORRECCION":
        return None
    antes = snapshot.get("antes")
    despues = snapshot.get("despues")
    if not isinstance(antes, dict) or not isinstance(despues, dict):
        return None
    if (
        "documento_comprobante_inicial" not in antes
        or "documento_comprobante_inicial" not in despues
    ):
        return None
    if despues["documento_comprobante_inicial"] is not None:
        return None
    antes_doc = antes["documento_comprobante_inicial"]
    if not isinstance(antes_doc, dict):
        return None
    if antes_doc.get("tipo") != "COMPROBANTE_COBRO":
        return None
    doc_id = antes_doc.get("id")
    if type(doc_id) is not int or doc_id <= 0:
        return None
    return doc_id


def _eventos_correccion(solicitud, *, eventos=None, refrescar=False):
    if refrescar:
        return list(
            EventoFacturacion.objects.filter(
                solicitud_id=solicitud.pk,
                tipo_evento="CORRECCION",
            ).only("id", "tipo_evento", "snapshot_datos")
        )
    if eventos is not None:
        return [evento for evento in eventos if evento.tipo_evento == "CORRECCION"]
    if hasattr(solicitud, "eventos_correccion"):
        return [
            evento
            for evento in solicitud.eventos_correccion
            if evento.tipo_evento == "CORRECCION"
        ]
    cache = getattr(solicitud, "_prefetched_objects_cache", None)
    if cache and "eventos" in cache:
        return [evento for evento in cache["eventos"] if evento.tipo_evento == "CORRECCION"]
    return list(
        solicitud.eventos.filter(tipo_evento="CORRECCION").only(
            "id", "tipo_evento", "snapshot_datos"
        )
    )


def _cobros_vigentes_para_retiro(solicitud, *, cobros=None, refrescar=False):
    if not refrescar:
        if cobros is not None:
            return cobros
        cache = getattr(solicitud, "_prefetched_objects_cache", None)
        if cache and "cobros" in cache:
            return list(cache["cobros"])
    return list(
        CobroExterno.objects.filter(solicitud_id=solicitud.pk)
        .select_related("verificacion__rectificacion")
        .prefetch_related(
            Prefetch(
                "actualizaciones_respaldo",
                queryset=ActualizacionRespaldo.objects.only(
                    "id", "cobro_id", "nuevo_id"
                ).order_by("id"),
            )
        )
    )


def respaldos_retirados_sin_uso(
    solicitud, *, cobros=None, eventos=None, refrescar=False
) -> set[int]:
    """IDs de comprobantes iniciales retirados explícitamente sin otro uso vigente."""
    retirados = {
        doc_id
        for evento in _eventos_correccion(solicitud, eventos=eventos, refrescar=refrescar)
        if (doc_id := _id_respaldo_inicial_retirado(evento.snapshot_datos)) is not None
    }
    if not retirados:
        return set()
    if refrescar:
        inicial_id = (
            SolicitudFacturacion.objects.filter(pk=solicitud.pk)
            .values_list("documento_comprobante_inicial_id", flat=True)
            .first()
        )
    else:
        inicial_id = solicitud.documento_comprobante_inicial_id
    en_uso: set[int] = set()
    if inicial_id:
        en_uso.add(inicial_id)
    for cobro in _cobros_vigentes_para_retiro(solicitud, cobros=cobros, refrescar=refrescar):
        if not cobro.sustituido and cobro.resultado != "RECTIFICADO":
            en_uso.add(cobro.documento_id)
            actual_id = _id_respaldo_actual(cobro, refrescar=False)
            if actual_id:
                en_uso.add(actual_id)
    return retirados - en_uso


def documento_retirado_sin_uso(solicitud, documento, *, refrescar=False) -> bool:
    """Indica si un comprobante inicial de Facturación fue retirado y carece de uso vigente."""
    if (
        documento is None
        or documento.tipo != "COMPROBANTE_COBRO"
        or documento.tramite_base_id != solicitud.tramite_base_id
    ):
        return False
    return documento.pk in respaldos_retirados_sin_uso(solicitud, refrescar=refrescar)


def _solicitud_de_documento(documento, *, solicitud=None, refrescar=False):
    if solicitud is not None:
        return solicitud
    if not refrescar:
        try:
            return documento.tramite_base.solicitud_facturacion
        except SolicitudFacturacion.DoesNotExist:
            return None
    return (
        SolicitudFacturacion.objects.only(
            "pk", "tramite_base_id", "documento_comprobante_inicial_id"
        )
        .filter(tramite_base_id=documento.tramite_base_id)
        .first()
    )


def puede_actualizar_respaldo(actor):
    return has_capability(actor, "facturacion.actualizar_respaldo") and has_capability(
        actor, "documentos.consultar_metadatos"
    )


def sucesores_respaldo(actor, anterior, *, solicitud=None, refrescar=False):
    consulta = documentos_visibles(actor).filter(
        tramite_base_id=anterior.tramite_base_id,
        serie=anterior.serie,
        tipo=anterior.tipo,
        version__gt=anterior.version,
        sucesor__isnull=True,
    )
    if anterior.tipo == "COMPROBANTE_COBRO":
        sol = _solicitud_de_documento(anterior, solicitud=solicitud, refrescar=refrescar)
        if sol is not None:
            retirados = respaldos_retirados_sin_uso(sol, refrescar=refrescar)
            if retirados:
                consulta = consulta.exclude(pk__in=retirados)
    return consulta


def sucesores_respaldo_cobro(actor, anterior, *, solicitud=None, refrescar=False):
    return (
        sucesores_respaldo(actor, anterior, solicitud=solicitud, refrescar=refrescar)
        .exclude(pk__in=ActualizacionRespaldo.objects.values("nuevo_id"))
        .exclude(pk__in=CobroExterno.todos.values("documento_id"))
    )


def sucesores_respaldo_comprobante(actor, anterior):
    return sucesores_respaldo(actor, anterior).filter(formato="application/pdf").exclude(
        pk__in=ActualizacionRespaldo.objects.values("nuevo_id")
    ).exclude(pk__in=ComprobanteExterno.todos.filter(documento_id__isnull=False).values("documento_id"))


def respaldos_solo_rectificados(cobros):
    rectificados = [cobro for cobro in cobros if cobro.resultado == "RECTIFICADO"]
    if not rectificados:
        return set()
    return {_id_respaldo_actual(cobro) for cobro in rectificados} - {
        _id_respaldo_actual(cobro) for cobro in cobros if cobro.resultado != "RECTIFICADO"
    }


def diagnostico(solicitud):
    comprobantes = list(
        ComprobanteExterno.objects.filter(solicitud_id=solicitud.pk)
        .select_related("documento")
        .prefetch_related(prefetch_actualizaciones_respaldo())
    )
    cobros = list(
        CobroExterno.objects.filter(solicitud_id=solicitud.pk)
        .select_related("documento", "verificacion__rectificacion")
        .prefetch_related(prefetch_actualizaciones_respaldo())
    )
    importes = importes_cobro(comprobantes, cobros)
    neto, confirmado, factura = importes["neto"], importes["confirmado"], importes["hay_factura"]
    faltas_cierre, faltas_anulacion = {}, {}
    if not factura:
        faltas_cierre["Falta registrar la factura."] = "#comprobantes-externos"
    if neto <= 0:
        faltas_cierre["El cierre normal exige neto positivo."] = "#comprobantes-externos"
    if solicitud.estado == "OBSERVADA":
        mensaje = "La observación de la solicitud sigue pendiente de corrección."
        faltas_cierre[mensaje] = "#observacion-solicitud"
    if importes["pendiente"]:
        mensaje = "Hay ingresos pendientes de verificación."
        faltas_cierre[mensaje] = faltas_anulacion[mensaje] = "#cobros-externos"
    if (
        solicitud.presento_comprobante_pago
        and solicitud.modalidad_cobro in {"MERCADO_PAGO", "BNA_COMUN", "BNA_UVT", "NBCH"}
        and not CobroExterno.todos.filter(
            solicitud=solicitud, medio=solicitud.modalidad_cobro,
            numero_operacion=solicitud.numero_operacion_declarado.strip(),
        ).exists()
    ):
        mensaje = (
            "La operación declarada inicialmente aún debe registrarse y verificarse como cobro."
        )
        faltas_cierre[mensaje] = faltas_anulacion[mensaje] = "#cobros-externos"
    documentos, faltas_documentales = [], []
    for objeto in [*comprobantes, *(c for c in cobros if c.resultado == "CONFIRMADO")]:
        documento = respaldo_actual(objeto)
        if documento is None and objeto in comprobantes and objeto.procedencia == "EXTERNO_XUBIO":
            continue
        documentos.append(documento)
        if not version_aceptada(documento):
            etiqueta = (
                objeto.identificacion
                if objeto in comprobantes
                else (
                    f"Cobro {objeto.numero_operacion} "
                    f"({dict(ModalidadCobro.choices).get(objeto.medio, objeto.medio)})"
                )
            )
            mensaje = (
                f'{etiqueta} — documento de respaldo "{documento.nombre_original}", '
                f"versión {documento.version}: debe ser vigente y estar ACEPTADO."
            )
            faltas_documentales.append(mensaje)
            prefijo = "comprobante" if objeto in comprobantes else "cobro"
            faltas_cierre[mensaje] = f"#{prefijo}-{objeto.pk}"
            if objeto in comprobantes:
                faltas_anulacion[mensaje] = faltas_cierre[mensaje]
    # Incluye todos los aportes/revisiones: una pantalla anterior no resuelve un trámite cambiado.
    docs = list(
        Documento.objects.filter(tramite_base=solicitud.tramite_base).values_list(
            "pk", "reemplaza_id"
        )
    )
    revisiones = list(
        RevisionDocumento.objects.filter(
            documento__tramite_base=solicitud.tramite_base
        ).values_list("pk", flat=True)
    )
    actualizaciones = list(
        ActualizacionRespaldo.objects.filter(comprobante__solicitud=solicitud).values_list(
            "pk", flat=True
        )
    ) + list(
        ActualizacionRespaldo.objects.filter(cobro__solicitud=solicitud).values_list(
            "pk", flat=True
        )
    )
    vinculos_xubio = list(
        VinculoComprobanteXubio.objects.filter(
            comprobante__solicitud=solicitud,
            vigente=True,
        ).values_list("pk", "estado_pdf")
    )
    datos = [
        solicitud.pk,
        solicitud.estado,
        solicitud.version_concurrencia,
        sorted(c.pk for c in comprobantes),
        sorted((c.pk, c.resultado) for c in cobros),
        sorted(docs),
        sorted(revisiones),
        sorted(actualizaciones),
        sorted(vinculos_xubio),
    ]
    revision = hashlib.sha256(json.dumps(datos).encode()).hexdigest()
    estado = solicitud.estado
    if estado == "PRESENTADA" and factura:
        estado = (
            "COBRADA_EN_REVISION"
            if neto >= 0 and confirmado >= neto
            else "FACTURADA_PENDIENTE_COBRO"
        )
    cierre_con_saldo_pendiente = bool(factura and neto > 0 and importes["restante"] > 0)
    advertencia_cierre = (
        f"Saldo pendiente de cobro de {ars(importes['restante'])}. "
        "Podés cerrar el trámite igualmente y registrar o verificar cobros posteriores "
        "sin reabrirlo."
        if cierre_con_saldo_pendiente
        else ""
    )
    return dict(
        **importes,
        diferencia=neto - confirmado,
        exceso=max(confirmado - neto, Decimal("0.00")),
        estado=estado,
        faltas_cierre=list(faltas_cierre),
        faltas_anulacion=list(faltas_anulacion),
        destinos_pendientes=faltas_cierre | faltas_anulacion,
        cierre_con_saldo_pendiente=cierre_con_saldo_pendiente,
        advertencia_cierre=advertencia_cierre,
        revision=revision,
        terminal=solicitud.estado in TERMINALES,
        documentos=documentos,
        faltas_documentales=faltas_documentales,
    )


def diagnostico_visible(actor, solicitud):
    resultado = diagnostico(solicitud)
    destinos = resultado.pop("destinos_pendientes")
    if not has_capability(actor, "documentos.consultar_metadatos"):
        for campo in ("faltas_cierre", "faltas_anulacion"):
            resultado[campo] = [
                m for m in resultado[campo] if m not in resultado["faltas_documentales"]
            ]
            resultado[campo].append("Condiciones documentales no disponibles para esta cuenta.")
        resultado["documentos"] = []
        resultado["faltas_documentales"] = []
    for accion in ("cierre", "anulacion"):
        resultado[f"pendientes_{accion}"] = [
            (mensaje, destinos.get(mensaje)) for mensaje in resultado[f"faltas_{accion}"]
        ]
    return resultado


def _bloquear_tramite(actor, numero, capacidad):
    if not filtrar_solicitudes_visibles(actor).filter(pk=numero).exists():
        raise ObjetoNoVisibleError
    if not has_capability(actor, capacidad):
        raise PermissionDenied("No tenés permiso para esta acción del trámite.")
    if not has_capability(actor, "documentos.consultar_metadatos"):
        raise PermissionDenied("Se requiere permiso de metadatos para resolver el trámite.")
    base = TramiteBase.objects.select_for_update().get(
        circuito="FACTURACION", numero_publico=numero
    )
    return SolicitudFacturacion.objects.select_for_update().get(tramite_base=base)


def _bloquear(actor, numero, capacidad):
    solicitud = _bloquear_tramite(actor, numero, capacidad)
    if solicitud.estado in TERMINALES:
        raise ConflictoConcurrenciaError("El trámite ya tiene una resolución definitiva.")
    return solicitud


def resolver_tramite(*, actor, numero, accion, revision_esperada, motivo=None):
    if accion not in {"cerrar", "anular"}:
        raise ValidationError("Acción de resolución inválida.")
    with transaction.atomic():
        solicitud = _bloquear(actor, numero, f"facturacion.{accion}")
        motivo = motivo_valido(motivo, obligatorio=accion == "anular")
        estado = diagnostico(solicitud)
        if revision_esperada != estado["revision"]:
            raise ConflictoConcurrenciaError("El trámite cambió. Recargá el detalle.")
        faltas = estado["faltas_cierre" if accion == "cerrar" else "faltas_anulacion"]
        if faltas:
            raise ValidationError(faltas)
        antes = _serializar(solicitud)
        solicitud.estado = "CERRADA" if accion == "cerrar" else "ANULADA"
        solicitud.version_concurrencia += 1
        solicitud.save(update_fields=["estado", "version_concurrencia"])
        _evento(
            solicitud, actor, "CIERRE" if accion == "cerrar" else "ANULACION", antes, nota=motivo
        )
        return solicitud


def actualizar_respaldo(
    *, actor, numero, clase, objeto_id, nuevo_id=None, archivo=None, motivo, revision_esperada
):
    with operacion_documental() as escrituras:
        solicitud = _bloquear_tramite(actor, numero, "facturacion.actualizar_respaldo")
        if clase not in {"comprobante", "cobro"}:
            raise ValidationError("Tipo de registro inválido.")
        if clase == "cobro":
            exigir_no_anulada(solicitud)
        else:
            exigir_abierta(solicitud)
        if revision_esperada != diagnostico(solicitud)["revision"]:
            raise ConflictoConcurrenciaError("El trámite cambió. Recargá el detalle.")
        objeto = (
            (solicitud.comprobantes if clase == "comprobante" else solicitud.cobros)
            .filter(pk=objeto_id)
            .first()
        )
        if objeto is None:
            raise ObjetoNoVisibleError
        if clase == "cobro" and objeto.resultado == "RECTIFICADO":
            raise ValidationError("Para reutilizar el cobro rectificado, corregí sus datos.")
        anterior = respaldo_actual(objeto, refrescar=True)
        if anterior is None:
            raise ValidationError("Aportá el primer PDF desde Modificar comprobante externo.")
        bloquear_serie(anterior)
        if bool(nuevo_id) == bool(archivo):
            raise ValidationError("Elegí una versión existente o un nuevo archivo, sólo uno.")
        if archivo:
            validar = pdf_comprobante if clase == "comprobante" else validar_archivo
            validado = validar(archivo)
            nuevo = incorporar(
                actor=actor,
                referencia=f"facturacion:{numero}",
                archivo=validado,
                tipo=anterior.tipo,
                procedencia="EXTERNO_BANCO"
                if anterior.tipo == "COMPROBANTE_COBRO"
                else objeto.procedencia,
                reemplaza_id=Documento.objects.filter(serie=anterior.serie).latest("version").pk,
                _escrituras=escrituras,
            )
            nuevo_id = nuevo.pk
        nuevo = (
            sucesores_respaldo(actor, anterior, solicitud=solicitud, refrescar=True)
            .filter(pk=nuevo_id)
            .first()
        )
        if nuevo is None:
            raise ValidationError(
                "Elegí la versión sucesora vigente del mismo trámite, tipo y serie."
            )
        if clase == "comprobante" and nuevo.procedencia != objeto.procedencia:
            raise ValidationError("La versión debe conservar el origen del comprobante.")
        if clase == "comprobante" and nuevo.formato != "application/pdf":
            raise ValidationError("El comprobante externo requiere PDF.")
        otros = ComprobanteExterno.todos if clase == "comprobante" else CobroExterno.todos
        if otros.exclude(pk=objeto.pk).filter(documento=nuevo).exists() or (
            ActualizacionRespaldo.objects.filter(nuevo=nuevo).exists()
        ):
            raise ValidationError("Esa versión ya respalda otro registro.")
        actualizacion = ActualizacionRespaldo.objects.create(
            **{clase: objeto},
            anterior=anterior,
            nuevo=nuevo,
            actor_id=actor.subject_id,
            motivo=motivo_valido(motivo),
        )
        if clase == "comprobante" and objeto.tipo == ComprobanteExterno.Tipo.FACTURA:
            from avisos.models import TipoAviso
            from avisos.services import programar_aviso_facturacion

            programar_aviso_facturacion(TipoAviso.RESPALDO_FACTURA_ACTUALIZADO, actualizacion.pk)
        return actualizacion
