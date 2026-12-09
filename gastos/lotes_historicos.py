"""Persistencia de lotes analíticos y control de duplicados por circuito."""

from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone

from gastos.models_historicos import LoteImportacionHistorica


def resumen_previa(plan):
    campos_muestra = ("centro", "concepto", "centro_mapeado")
    muestra = [
        dict(
            {clave: fila[clave] for clave in campos_muestra if clave in fila},
            fecha=date.fromisoformat(fila["fecha"]),
            importe=Decimal(fila["importe"]),
        )
        for fila in plan["filas"][:5]
    ]
    return {
        "archivo": plan["nombre"],
        "leidas": plan["leidas"],
        "validas": len(plan["filas"]),
        "duplicadas": plan["duplicadas"],
        "con_error": plan["con_error"],
        "errores": plan["errores"],
        "anios": plan["anios_detectados"],
        "muestra": muestra,
    }


class LotesHistoricos:
    def __init__(self, circuito, registros, bloqueo):
        self.circuito = circuito
        self.registros = registros
        self.bloqueo = bloqueo

    def todos(self):
        return LoteImportacionHistorica.objects.filter(circuito=self.circuito)

    def activos(self):
        return self.todos().filter(estado=LoteImportacionHistorica.Estado.ACTIVO)

    def _registros_activos(self):
        return self.registros.objects.filter(lote__in=self.activos())

    def filtrar_duplicadas(self, plan):
        if self.activos().filter(sha256_archivo=plan["sha256"]).exists():
            return [], len(plan["filas"])
        candidatas = {fila["huella"] for fila in plan["filas"]}
        vistas = set(
            self._registros_activos().filter(huella_fila__in=candidatas)
            .values_list("huella_fila", flat=True)
        )
        validas = []
        for fila in plan["filas"]:
            if fila["huella"] not in vistas:
                vistas.add(fila["huella"])
                validas.append(fila)
        return validas, len(plan["filas"]) - len(validas)

    def _bloquear(self):
        # La unicidad entre lotes activos depende del estado de otra tabla.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [105335, self.bloqueo])

    @transaction.atomic
    def confirmar(self, plan, usuario, preparar_registros):
        self._bloquear()
        filas, duplicadas_nuevas = self.filtrar_duplicadas(plan)
        if not filas:
            raise ValidationError("Ya se importaron los registros válidos de esta vista previa.")
        fechas = [date.fromisoformat(fila["fecha"]) for fila in filas]
        lote = LoteImportacionHistorica.objects.create(
            circuito=self.circuito,
            nombre_archivo=plan["nombre"],
            sha256_archivo=plan["sha256"],
            fecha_minima=min(fechas),
            fecha_maxima=max(fechas),
            filas_leidas=plan["leidas"],
            filas_importadas=len(filas),
            filas_duplicadas=plan["duplicadas"] + duplicadas_nuevas,
            filas_error=plan["con_error"],
            resumen_errores=plan["errores"],
            importado_por=usuario,
        )
        self.registros.objects.bulk_create(
            preparar_registros(lote, filas, fechas), batch_size=1000,
        )
        return lote

    @transaction.atomic
    def cambiar_estado(self, pk, *, activar, usuario):
        self._bloquear()
        lote = self.todos().get(pk=pk)
        estados = LoteImportacionHistorica.Estado
        destino = estados.ACTIVO if activar else estados.ANULADO
        if lote.estado == destino:
            return False
        if activar:
            huellas = self.registros.objects.filter(lote=lote).values("huella_fila")
            if self.activos().filter(sha256_archivo=lote.sha256_archivo).exists() or (
                self._registros_activos().filter(huella_fila__in=huellas).exists()
            ):
                raise ValidationError("El lote se superpone con otra importación activa.")
            lote.reactivado_por = usuario
            lote.reactivado_en = timezone.now()
            campos = ["reactivado_por", "reactivado_en"]
        else:
            lote.anulado_por = usuario
            lote.anulado_en = timezone.now()
            campos = ["anulado_por", "anulado_en"]
        lote.estado = destino
        lote.save(update_fields=["estado", *campos])
        return True
