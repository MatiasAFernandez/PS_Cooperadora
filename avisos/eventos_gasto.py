"""Hechos de subsanación y respaldo comercial que se avisan a Cooperadora."""

from django.db.models import F, Q, QuerySet, Value

from avisos.models import Aviso, TipoAviso
from comunes.models import Circuito
from documentos.acceso import documentos_visibles
from documentos.models import Documento
from gastos.models import EstadoSolicitud, RecordatorioManualGasto, SubsanacionGasto
from gastos.proyeccion_documental import CAPACIDAD_CONSULTA_DOCUMENTAL, TIPOS_RESPALDO_COMERCIAL
from gastos.queries import visible_expenses
from identidad.services import Actor, has_capability


def hechos_gasto(tipo: str) -> QuerySet:
    """Resuelve el gasto y la fecha originales sin depender del estado actual."""
    if tipo == TipoAviso.SOLICITUD_GASTO_CORREGIDA:
        return SubsanacionGasto.objects.filter(
            estado_anterior=EstadoSolicitud.OBSERVADA,
            estado_resultante=EstadoSolicitud.PRESENTADA,
            decision_observacion__estado_resultante=EstadoSolicitud.OBSERVADA,
            decision_observacion__solicitud_id=F("solicitud_id"),
            autor_id=F("solicitud__solicitante_id"),
        ).annotate(
            solicitud_aviso_id=F("solicitud_id"),
            fecha_evento=F("fecha"),
            es_reemplazo=Value(False),
        )
    if tipo == TipoAviso.RESPALDO_GASTO_INCORPORADO:
        return Documento.objects.filter(
            tipo__in=TIPOS_RESPALDO_COMERCIAL,
            tramite_base__circuito=Circuito.GASTO,
            tramite_base_id=F("solicitud_gasto__tramite_base_id"),
        ).annotate(
            solicitud_aviso_id=F("solicitud_gasto_id"),
            fecha_evento=F("fecha_incorporacion"),
            es_reemplazo=Q(reemplaza_id__isnull=False),
        )
    raise ValueError(f"Tipo de aviso operativo de Gastos desconocido: {tipo}")


def puede_recibir_aviso_operativo_gasto(tipo: str, actor: Actor | None) -> bool:
    """Comprueba el perfil operativo. La visibilidad por objeto se verifica aparte."""
    return has_capability(actor, "gastos.decidir") or (
        tipo == TipoAviso.RESPALDO_GASTO_INCORPORADO
        and has_capability(actor, "documentos.revisar")
        and has_capability(actor, CAPACIDAD_CONSULTA_DOCUMENTAL)
    )


def hechos_gasto_visibles(tipo: str, actor: Actor | None) -> QuerySet:
    hechos = hechos_gasto(tipo)
    if actor is None or not puede_recibir_aviso_operativo_gasto(tipo, actor):
        return hechos.none()
    hechos = hechos.filter(
        solicitud_aviso_id__in=visible_expenses(actor).values("pk"),
    ).exclude(autor_id=actor.subject_id)
    if not has_capability(actor, "gastos.decidir"):
        hechos = hechos.filter(pk__in=documentos_visibles(actor).values("pk"))
    return hechos


def hecho_gasto_autorizado(aviso: Aviso, actor: Actor | None):
    if actor is None or actor.subject_id != aviso.destinatario_id:
        return None
    return hechos_gasto_visibles(aviso.tipo, actor).filter(
        pk=aviso.origen_gasto_id, solicitud_aviso_id=aviso.solicitud_id,
    ).only("id").first()


def titulo_evento_gasto(tipo: str, *, es_reemplazo: bool) -> str:
    if tipo == TipoAviso.SOLICITUD_GASTO_CORREGIDA:
        return TipoAviso.SOLICITUD_GASTO_CORREGIDA.label
    if es_reemplazo:
        return "Respaldo comercial reemplazado"
    return "Respaldo comercial incorporado"


def recordatorios_manuales_gasto_visibles(actor: Actor | None) -> QuerySet:
    """Recordatorios manuales de Gastos autorizados exclusivamente para el titular."""
    if actor is None:
        return RecordatorioManualGasto.objects.none()
    return RecordatorioManualGasto.objects.filter(
        destinatario_id=actor.subject_id,
        solicitud__solicitante_id=actor.subject_id,
        solicitud_id__in=visible_expenses(actor).values("pk"),
    )

