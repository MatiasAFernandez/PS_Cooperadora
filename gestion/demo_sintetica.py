"""Poblamiento sintético completo para entornos de demostración y staging (Issue #328).

Preserva cuentas existentes, contraseñas, preferencias y tablas de configuración.
Usa los servicios reales de dominio, genera PDFs livianos con ReportLab y ejecuta
toda la fase de poblamiento con backend de correo en memoria para evitar envíos
SMTP reales o colas ``IntencionCorreo`` pendientes.
"""

from __future__ import annotations

import csv
import io
import os
from calendar import monthrange
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test.utils import override_settings
from django.utils import timezone
from psycopg import sql
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from avisos.models import Aviso, IntencionCorreo
from documentos.models import Documento, RevisionDocumento
from documentos.revision import revisar as revisar_documento
from documentos.services import almacenamiento, incorporar
from facturacion import importacion_historica as historicos_facturacion
from facturacion.choices import CondicionIVA, ModalidadCobro, ProductoServicio
from facturacion.cobros import registrar_cobro
from facturacion.comprobantes import registrar_comprobante
from facturacion.envios import confirmar_recepcion, enviar_comprobante_por_correo
from facturacion.eventos import cambiar_estado_evento, guardar_evento_publico
from facturacion.eventos_publicos import (
    emitir_token_publico,
    presentar_solicitud_evento_publico,
)
from facturacion.forms_eventos import CategoriaImporteFormSet, EventoPublicoForm
from facturacion.models import (
    CobroExterno,
    ComprobanteExterno,
    ConfirmacionRecepcion,
    EnlaceSeguimientoEvento,
    EnvioComprobante,
    EstadoEventoPublico,
    EventoPublicoFacturacion,
    ModoImporteEvento,
    SolicitudFacturacion,
)
from facturacion.models_historicos import RegistroFacturacionHistorica
from facturacion.seguimiento import diagnostico as diagnostico_facturacion
from facturacion.seguimiento import resolver_tramite
from facturacion.workflow import (
    emitir_token,
    observar_solicitud_facturacion,
    presentar_solicitud_facturacion,
)
from gastos import importacion_historica as historicos_gastos
from gastos.catalogos_oficiales import precargar_centros_costo_oficiales
from gastos.cierre import cerrar_solicitud_gasto, evaluar_requisitos_cierre
from gastos.document_provider import cargar_proveedor_documental
from gastos.models import (
    CentroCosto,
    CierreGasto,
    MotivoRecordatorioManualGasto,
    PagoExterno,
    ProveedorFrecuente,
    RecordatorioManualGasto,
    SolicitudGasto,
    SubsanacionGasto,
    TipoFlujoGasto,
)
from gastos.models_historicos import (
    IndiceIPCMensual,
    LoteImportacionHistorica,
    RegistroGastoHistorico,
)
from gastos.parametros import plazos_rendicion_gastos
from gastos.payments import registrar_pago_externo
from gastos.proveedores_frecuentes import datos_transferencia_desde_proveedor
from gastos.recordatorio_manual import enviar_recordatorio_manual_gasto
from gastos.serie_ipc import guardar_serie_ipc, leer_serie_ipc
from gastos.services import (
    corregir_solicitud_gasto,
    crear_solicitud_gasto,
    decide_expense,
)
from identidad.cuentas import normalizar_correo
from identidad.datos_bancarios import guardar_datos_bancarios_personales
from identidad.models import CuentaLocal, DatosBancariosPersonales
from identidad.services import Actor, actor_para_usuario, has_capability

PASSWORD_ENV_DEFAULT = "DEMO_LOCAL_PASSWORD"  # noqa: S105

ENV_CUENTA_POR_ROL: dict[str, str] = {
    "admin": "DEMO_CUENTA_ADMIN",
    "operario": "DEMO_CUENTA_OPERARIO",
    "solicitante": "DEMO_CUENTA_SOLICITANTE",
    "contabilidad": "DEMO_CUENTA_CONTABILIDAD",
}

PERFILES_POR_ROL: dict[str, tuple[str, ...]] = {
    "admin": (
        "local_administracion",
        "gestion_configuracion",
        "local_solicitante",
    ),
    "operario": (
        "gastos_operacion",
        "gastos_pago",
        "gastos_cierre",
        "gastos_excepciones",
        "facturacion_operacion",
        "facturacion_verificacion_cobros",
        "facturacion_resolucion",
        "documentos_aporte",
        "documentos_revision",
        "documentos_metadatos",
        "documentos_descarga",
    ),
    "solicitante": ("local_solicitante",),
    "contabilidad": ("contabilidad",),
}

CAPACIDADES_MINIMAS_OPERARIO: frozenset[str] = frozenset(
    {
        "gastos.consultar_todas",
        "gastos.decidir",
        "gastos.registrar_pago",
        "gastos.cerrar",
        "facturacion.consultar_todas",
        "facturacion.observar",
        "facturacion.registrar_factura_externa",
        "facturacion.registrar_cobro",
        "facturacion.verificar_cobro",
        "facturacion.cerrar",
        "facturacion.anular",
        "documentos.incorporar",
        "documentos.revisar",
        "documentos.consultar_metadatos",
        "documentos.recuperar_contenido",
    }
)

CAPACIDADES_MINIMAS_SOLICITANTE: frozenset[str] = frozenset(
    {
        "gastos.presentar",
        "gastos.consultar_propias",
        "facturacion.presentar",
        "facturacion.consultar_propias",
        "facturacion.corregir",
        "facturacion.informar_cobro",
        "documentos.incorporar",
        "documentos.consultar_metadatos",
        "documentos.recuperar_contenido",
    }
)

# Lista explícita de tablas transaccionales para TRUNCATE TABLE ... RESTART IDENTITY sin CASCADE.
# Preserva al 100 % usuarios, grupos, identidad_*, sesiones, migraciones, formularios,
# preferencias de aviso, configuraciones de mora/plazos, parámetros operativos y catálogos.
TABLAS_TRANSACCIONALES_DEMO: tuple[str, ...] = (
    "avisos_intencioncorreo",
    "avisos_aviso",
    "gestion_respuestaformulario",
    "facturacion_confirmacionrecepcion",
    "facturacion_enviocomprobante",
    "facturacion_vinculocomprobantexubio",
    "facturacion_itemloteexportacionxubio",
    "facturacion_loteexportacionxubio",
    "facturacion_actualizacionrespaldo",
    "facturacion_rectificacioncobro",
    "facturacion_verificacioncobro",
    "facturacion_cobroexterno",
    "facturacion_comprobanteexterno",
    "facturacion_enviocorreoseguimientoevento",
    "facturacion_enlaceseguimientoevento",
    "facturacion_eventofacturacion",
    "facturacion_solicitudfacturacion",
    "facturacion_categoriaimporteevento",
    "facturacion_eventopublicofacturacion",
    "facturacion_registrofacturacionhistorica",
    "gastos_cierregasto",
    "gastos_enviocomprobanteproveedor",
    "gastos_pagoexternocambio",
    "gastos_pagoexternooriginal",
    "gastos_eventopagoexterno",
    "gastos_pagoexterno",
    "gastos_subsanaciongasto",
    "gastos_decisiongasto",
    "gastos_revisiondatostransferencia",
    "gastos_recordatoriodeudaenviado",
    "gastos_recordatoriomanualgasto",
    "gastos_excepciondeudadocumental",
    "gastos_solicitudgasto",
    "gastos_registrogastohistorico",
    "gastos_loteimportacionhistorica",
    "gastos_indiceipcmensual",
    "documentos_revisiondocumento",
    "documentos_documento",
    "comunes_tramitebase",
)


@dataclass(frozen=True, slots=True)
class DefinicionCuentaSintetica:
    """Metadatos sintéticos de una cuenta local de demostración."""

    rol: str
    username: str
    email: str
    nombre_completo: str
    area_habitual: str
    grupos: tuple[str, ...]


CUENTAS_PRINCIPALES_DEFECTO: dict[str, DefinicionCuentaSintetica] = {
    "admin": DefinicionCuentaSintetica(
        rol="admin",
        username="admin_demo",
        email="admin.demo@example.test",
        nombre_completo="Adm. Sofía Administración",
        area_habitual="Administración",
        grupos=PERFILES_POR_ROL["admin"],
    ),
    "operario": DefinicionCuentaSintetica(
        rol="operario",
        username="operario_demo",
        email="operario.demo@example.test",
        nombre_completo="Cdor. Sergio Operación",
        area_habitual="Tesorería",
        grupos=PERFILES_POR_ROL["operario"],
    ),
    "solicitante": DefinicionCuentaSintetica(
        rol="solicitante",
        username="solicitante_demo",
        email="solicitante.demo@example.test",
        nombre_completo="Ing. Martín Solicitante",
        area_habitual="GISTAQ",
        grupos=PERFILES_POR_ROL["solicitante"],
    ),
    "contabilidad": DefinicionCuentaSintetica(
        rol="contabilidad",
        username="contabilidad_demo",
        email="contabilidad.demo@example.test",
        nombre_completo="Cra. Lucía Contable",
        area_habitual="Contabilidad",
        grupos=PERFILES_POR_ROL["contabilidad"],
    ),
}

CUENTAS_SECUNDARIAS_SINTETICAS: tuple[DefinicionCuentaSintetica, ...] = (
    DefinicionCuentaSintetica(
        rol="solicitante_secundario",
        username="demo_sol_laura",
        email="laura.mendez@example.test",
        nombre_completo="Dra. Laura Méndez",
        area_habitual="Lab Química",
        grupos=("local_solicitante",),
    ),
    DefinicionCuentaSintetica(
        rol="solicitante_secundario",
        username="demo_sol_carlos",
        email="carlos.benitez@example.test",
        nombre_completo="Ing. Carlos Benítez",
        area_habitual="GISTAQ",
        grupos=("local_solicitante",),
    ),
    DefinicionCuentaSintetica(
        rol="solicitante_secundario",
        username="demo_sol_sofia",
        email="sofia.romero@example.test",
        nombre_completo="Lic. Sofía Romero",
        area_habitual="Biblioteca",
        grupos=("local_solicitante",),
    ),
    DefinicionCuentaSintetica(
        rol="solicitante_secundario",
        username="demo_sol_diego",
        email="diego.paredes@example.test",
        nombre_completo="Téc. Diego Paredes",
        area_habitual="Mantenimiento",
        grupos=("local_solicitante",),
    ),
    DefinicionCuentaSintetica(
        rol="solicitante_secundario",
        username="demo_sol_valentina",
        email="valentina.sosa@example.test",
        nombre_completo="Mg. Valentina Sosa",
        area_habitual="SEU",
        grupos=("local_solicitante",),
    ),
)


@dataclass(frozen=True, slots=True)
class OpcionesPoblamientoDemo:
    """Parámetros de ejecución del poblamiento sintético."""

    confirmar: bool = False
    permitir_sin_debug: bool = False
    limpiar_datos_demo: bool = False
    asegurar_perfiles: bool = False
    crear_cuentas_locales: bool = False
    password_env: str = PASSWORD_ENV_DEFAULT
    admin: str | None = None
    operario: str | None = None
    solicitante: str | None = None
    contabilidad: str | None = None


@dataclass(frozen=True, slots=True)
class CuentaResuelta:
    """Cuenta principal resuelta o creada para un rol de la demo."""

    rol: str
    user: Any
    cuenta: CuentaLocal
    creada: bool
    grupos_agregados: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ResumenPoblamientoDemo:
    """Resumen estructurado sin credenciales ni secretos del poblamiento."""

    cuentas_principales: dict[str, CuentaResuelta]
    secundarias_creadas: int
    secundarias_existentes: int
    archivos_eliminados: int
    centros_costo_creados: int
    centros_costo_existentes: int
    proveedores_creados: int
    proveedores_existentes: int
    datos_bancarios_creados: bool
    gastos_creados: int
    gastos_pagados: int
    gastos_cerrados: int
    gastos_subsanaciones: int
    gastos_recordatorios_manuales: int
    facturacion_creadas: int
    facturacion_comprobantes: int
    facturacion_cobros: int
    facturacion_envios: int
    facturacion_confirmaciones: int
    facturacion_enlaces_eventos: int
    eventos_creados: int
    historico_gastos_registros: int
    historico_facturacion_registros: int
    ipc_meses: int
    documentos_totales: int
    avisos_operario_leidos: int
    avisos_operario_no_leidos: int
    avisos_solicitante_leidos: int
    avisos_solicitante_no_leidos: int
    intenciones_correo_pendientes: int


def construir_cuit_valido(prefijo: str, cuerpo_8: str, *, con_guiones: bool = False) -> str:
    """Construye un CUIT sintético de 11 dígitos con dígito verificador módulo 11 válido."""
    base = f"{prefijo}{cuerpo_8}"
    if len(base) != 10 or not base.isdigit():
        raise ValueError("El prefijo y cuerpo del CUIT deben sumar 10 dígitos numéricos.")
    pesos = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)
    suma = sum(int(d) * p for d, p in zip(base, pesos, strict=True))
    digito = 11 - (suma % 11)
    digito = 0 if digito == 11 else 9 if digito == 10 else digito
    cuit = f"{base}{digito}"
    if con_guiones:
        return f"{cuit[:2]}-{cuit[2:10]}-{cuit[10]}"
    return cuit


def construir_cbu_valido(banco_3: str, sucursal_4: str, cuenta_13: str) -> str:
    """Construye un CBU sintético de 22 dígitos con ambos dígitos verificadores BCRA válidos."""
    b1 = f"{banco_3}{sucursal_4}"
    b2 = f"{cuenta_13}"
    if len(b1) != 7 or len(b2) != 13 or not (b1.isdigit() and b2.isdigit()):
        raise ValueError("Bloques de CBU inválidos (se requieren 3+4 y 13 dígitos).")
    w1 = (7, 1, 3, 9, 7, 1, 3)
    w2 = (3, 9, 7, 1, 3, 9, 7, 1, 3, 9, 7, 1, 3)
    d1 = (10 - (sum(int(c) * w for c, w in zip(b1, w1, strict=True)) % 10)) % 10
    d2 = (10 - (sum(int(c) * w for c, w in zip(b2, w2, strict=True)) % 10)) % 10
    return f"{b1}{d1}{b2}{d2}"


def validar_cbu_22(cbu: str) -> bool:
    """Verifica el formato de 22 dígitos y ambos dígitos verificadores de un CBU."""
    if not isinstance(cbu, str) or len(cbu) != 22 or not cbu.isdigit():
        return False
    return construir_cbu_valido(cbu[:3], cbu[3:7], cbu[8:21]) == cbu


def generar_pdf_sintetico(
    *,
    nombre_archivo: str,
    tipo_comprobante: str,
    numero_ficticio: str,
    fecha_ficticia: date,
    emisor: str,
    receptor: str,
    concepto: str,
    importe: Decimal,
    observacion: str = "",
) -> SimpleUploadedFile:
    """Genera un PDF sintético liviano y válido con ReportLab (sin validez fiscal)."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    ancho, alto = A4
    pdf.setTitle(f"{tipo_comprobante} {numero_ficticio} (Sintético)")

    # Encabezado institucional sintético
    pdf.setFillColor(colors.HexColor("#1f3a5f"))
    pdf.rect(18 * mm, alto - 34 * mm, ancho - 36 * mm, 16 * mm, stroke=0, fill=1)
    pdf.setFillColor(colors.white)
    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(
        23 * mm,
        alto - 24 * mm,
        "Documento sintético de demostración — Sin validez fiscal",
    )
    pdf.setFont("Helvetica", 9)
    pdf.drawString(
        23 * mm,
        alto - 30 * mm,
        "Asociación Cooperadora · Entorno de demostración con datos ficticios",
    )

    # Datos del comprobante ficticio
    y = alto - 48 * mm
    pdf.setFillColor(colors.HexColor("#111827"))
    pdf.setFont("Helvetica-Bold", 14)
    pdf.drawString(20 * mm, y, tipo_comprobante)
    y -= 9 * mm

    monto_txt = f"$ {importe:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    filas = [
        ("Número ficticio", numero_ficticio),
        ("Fecha ficticia", fecha_ficticia.strftime("%d/%m/%Y")),
        ("Emisor sintético", emisor),
        ("Receptor sintético", receptor),
        ("Concepto", concepto[:95]),
        ("Importe (ARS)", monto_txt),
    ]
    if observacion:
        filas.append(("Detalle", observacion[:95]))

    pdf.setStrokeColor(colors.HexColor("#d1d5db"))
    pdf.setLineWidth(0.5)
    for etiqueta, valor in filas:
        pdf.setFillColor(colors.HexColor("#4b5563"))
        pdf.setFont("Helvetica-Bold", 9.5)
        pdf.drawString(20 * mm, y, f"{etiqueta}:")
        pdf.setFillColor(colors.HexColor("#111827"))
        pdf.setFont("Helvetica", 9.5)
        pdf.drawString(62 * mm, y, str(valor))
        pdf.line(20 * mm, y - 2.5 * mm, ancho - 20 * mm, y - 2.5 * mm)
        y -= 8.5 * mm

    # Marca de pie
    pdf.setFillColor(colors.HexColor("#6b7280"))
    pdf.setFont("Helvetica-Oblique", 8.5)
    pdf.drawCentredString(
        ancho / 2,
        18 * mm,
        "Documento sintético de demostración — Sin validez fiscal — Generado con ReportLab.",
    )
    pdf.showPage()
    pdf.save()
    return SimpleUploadedFile(nombre_archivo, buffer.getvalue(), content_type="application/pdf")


def _fecha_meses_atras(hoy: date, meses_atras: int, dia_objetivo: int = 12) -> date:
    """Devuelve una fecha calendario ``meses_atras`` meses antes de ``hoy``, acotada a ``hoy``."""
    indice_total = (hoy.year * 12 + (hoy.month - 1)) - meses_atras
    anio = indice_total // 12
    mes = (indice_total % 12) + 1
    ultimo = monthrange(anio, mes)[1]
    candidata = date(anio, mes, min(dia_objetivo, ultimo))
    if candidata > hoy:
        return hoy
    return candidata


def _datetime_local(fecha: date, hora: int = 10, minuto: int = 30) -> datetime:
    tz = timezone.get_current_timezone()
    return timezone.make_aware(datetime.combine(fecha, time(hora, minuto)), tz)


def _dividir_nombre(nombre_completo: str) -> tuple[str, str]:
    partes = nombre_completo.strip().split()
    if not partes:
        return "", ""
    if len(partes) == 1:
        return partes[0][:150], ""
    return partes[0][:150], " ".join(partes[1:])[:150]


def _buscar_usuario_existente(identificador: str):
    """Resuelve un User preexistente por correo (CuentaLocal o User) o username."""
    user_model = get_user_model()
    limpio = identificador.strip()
    correo_norm = normalizar_correo(limpio)

    cuenta = (
        CuentaLocal.objects.select_related("user")
        .filter(email__iexact=correo_norm)
        .first()
    )
    if cuenta is not None:
        return cuenta.user

    por_username = (
        user_model.objects.select_related("cuenta_local")
        .filter(username=limpio)
        .first()
    )
    if por_username is not None:
        return por_username

    coincidencias = list(
        user_model.objects.select_related("cuenta_local").filter(email__iexact=correo_norm)[:2]
    )
    if len(coincidencias) > 1:
        raise CommandError(
            f"El identificador '{limpio}' coincide con más de un usuario; especificá el username."
        )
    if len(coincidencias) == 1:
        return coincidencias[0]
    return None


def _validar_guardas(opciones: OpcionesPoblamientoDemo) -> tuple[Any, str | None]:
    """Valida todas las guardas obligatorias antes de tocar la base o el almacenamiento."""
    if not opciones.confirmar:
        raise CommandError(
            "Operación cancelada por seguridad: debés pasar --confirmar para ejecutar el "
            "poblamiento sintético."
        )

    if not settings.DEBUG and not opciones.permitir_sin_debug:
        raise CommandError(
            "DJANGO_DEBUG está desactivado (entorno no local). Para habilitar el poblamiento "
            "en staging (p. ej. Render), confirmá explícitamente con --permitir-sin-debug."
        )

    if not getattr(settings, "LOCAL_IDENTITY_ENABLED", False):
        raise CommandError(
            "LOCAL_IDENTITY_ENABLED debe estar activo (True) para poblar la demostración."
        )

    proveedor = cargar_proveedor_documental()
    if proveedor is None:
        raise CommandError(
            "GASTOS_PAYMENT_DOCUMENT_PROVIDER no está configurado o no es válido "
            "(ej.: 'documentos.c01.ProveedorDocumentalGastos')."
        )

    password_env = (opciones.password_env or PASSWORD_ENV_DEFAULT).strip() or PASSWORD_ENV_DEFAULT
    password_local: str | None = None
    if opciones.crear_cuentas_locales:
        valor_env = os.getenv(password_env, "")
        if not valor_env or not valor_env.strip():
            raise CommandError(
                f"Al usar --crear-cuentas-locales debés definir una contraseña no vacía en "
                f"la variable de entorno {password_env}. Nunca se usan contraseñas hardcodeadas."
            )
        password_local = valor_env

    return proveedor, password_local


def _resolver_o_crear_cuenta_principal(
    rol: str,
    *,
    identificador_flag: str | None,
    asegurar_perfiles: bool,
    crear_cuentas_locales: bool,
    password_local: str | None,
) -> CuentaResuelta:
    """Resuelve una cuenta existente sin tocar contraseña ni datos, o crea una sintética."""
    definicion = CUENTAS_PRINCIPALES_DEFECTO[rol]
    env_var = ENV_CUENTA_POR_ROL[rol]
    identificador = (identificador_flag or "").strip() or (os.getenv(env_var, "") or "").strip()

    user = None
    if identificador:
        user = _buscar_usuario_existente(identificador)
        if user is None:
            raise CommandError(
                f"No se encontró una cuenta existente para el rol '{rol}' "
                f"con identificador '{identificador}'."
            )
    else:
        # Si ya existe la cuenta sintética por defecto, reutilizarla sin modificar contraseña.
        user = _buscar_usuario_existente(definicion.email)

    creada = False
    if user is None:
        if not crear_cuentas_locales:
            raise CommandError(
                f"No se pudo resolver la cuenta para el rol '{rol}'. Pasá --{rol} / "
                f"{env_var} con una cuenta existente, o usá --crear-cuentas-locales."
            )
        if password_local is None:
            raise CommandError("Falta la contraseña de entorno para crear cuentas locales.")
        user, cuenta = _crear_cuenta_sintetica(definicion, password=password_local)
        creada = True
        return CuentaResuelta(
            rol=rol,
            user=user,
            cuenta=cuenta,
            creada=True,
            grupos_agregados=definicion.grupos,
        )

    # Cuenta existente: JAMÁS modificar contraseña, correo ni datos personales.
    if not user.is_active:
        raise CommandError(
            f"La cuenta existente '{user.username}' asignada al rol '{rol}' está inactiva."
        )
    cuenta = CuentaLocal.objects.filter(user_id=user.pk).first()
    if cuenta is None:
        raise CommandError(
            f"El usuario '{user.username}' asignado al rol '{rol}' no posee CuentaLocal. "
            "Preparalo primero con preparar_cuenta_local."
        )
    if cuenta.estado != CuentaLocal.Estado.APROBADA or cuenta.email_verificado_en is None:
        raise CommandError(
            f"La CuentaLocal de '{user.username}' (rol '{rol}') debe estar aprobada y con "
            "correo verificado."
        )
    user.cuenta_local = cuenta

    grupos_agregados: list[str] = []
    if asegurar_perfiles:
        grupos_actuales = set(user.groups.values_list("name", flat=True))
        faltantes = [g for g in definicion.grupos if g not in grupos_actuales]
        if faltantes:
            objetos = [Group.objects.get_or_create(name=nombre)[0] for nombre in faltantes]
            user.groups.add(*objetos)
            grupos_agregados = faltantes

    return CuentaResuelta(
        rol=rol,
        user=user,
        cuenta=cuenta,
        creada=creada,
        grupos_agregados=tuple(grupos_agregados),
    )


def _crear_cuenta_sintetica(
    definicion: DefinicionCuentaSintetica,
    *,
    password: str | None,
) -> tuple[Any, CuentaLocal]:
    """Crea un User + CuentaLocal aprobada y verificada con sus grupos de rol."""
    user_model = get_user_model()
    email_norm = normalizar_correo(definicion.email)
    first_name, last_name = _dividir_nombre(definicion.nombre_completo)
    now = timezone.now()

    username = definicion.username
    sufijo = 2
    while user_model.objects.filter(username=username).exists():
        username = f"{definicion.username}_{sufijo}"
        sufijo += 1

    with transaction.atomic():
        if password is not None:
            user = user_model.objects.create_user(
                username=username,
                email=email_norm,
                password=password,
                first_name=first_name,
                last_name=last_name,
                is_active=True,
            )
        else:
            user = user_model.objects.create_user(
                username=username,
                email=email_norm,
                password=None,
                first_name=first_name,
                last_name=last_name,
                is_active=True,
            )
            user.set_unusable_password()
            user.save(update_fields=["password"])

        cuenta = CuentaLocal.objects.create(
            user=user,
            email=email_norm,
            nombre_completo=definicion.nombre_completo[:150],
            area_habitual=definicion.area_habitual[:150],
            estado=CuentaLocal.Estado.APROBADA,
            email_verificado_en=now,
            decidida_en=now,
            motivo="Cuenta sintética generada para demostración.",
        )
        grupos_obj = [Group.objects.get_or_create(name=nombre)[0] for nombre in definicion.grupos]
        user.groups.add(*grupos_obj)
        user.cuenta_local = cuenta
        return user, cuenta


def _resolver_cuentas_principales(
    opciones: OpcionesPoblamientoDemo,
    password_local: str | None,
) -> dict[str, CuentaResuelta]:
    flags = {
        "admin": opciones.admin,
        "operario": opciones.operario,
        "solicitante": opciones.solicitante,
        "contabilidad": opciones.contabilidad,
    }
    resueltas: dict[str, CuentaResuelta] = {}
    for rol in ("admin", "operario", "solicitante", "contabilidad"):
        resueltas[rol] = _resolver_o_crear_cuenta_principal(
            rol,
            identificador_flag=flags[rol],
            asegurar_perfiles=opciones.asegurar_perfiles,
            crear_cuentas_locales=opciones.crear_cuentas_locales,
            password_local=password_local,
        )

    operario_user = resueltas["operario"].user
    solicitante_user = resueltas["solicitante"].user
    if operario_user.pk == solicitante_user.pk:
        raise CommandError(
            "Las cuentas de Operario y Solicitante deben ser usuarios distintos "
            "(la auto-decisión en Gastos está prohibida por H2)."
        )

    actor_op = actor_para_usuario(operario_user)
    actor_sol = actor_para_usuario(solicitante_user)
    faltan_op = sorted(
        cap for cap in CAPACIDADES_MINIMAS_OPERARIO if not has_capability(actor_op, cap)
    )
    if faltan_op:
        raise CommandError(
            f"La cuenta de Operario '{operario_user.username}' carece de capacidades "
            f"necesarias ({', '.join(faltan_op)}). Ejecutá con --asegurar-perfiles para "
            "agregar los grupos faltantes sin modificar contraseña ni datos."
        )
    faltan_sol = sorted(
        cap for cap in CAPACIDADES_MINIMAS_SOLICITANTE if not has_capability(actor_sol, cap)
    )
    if faltan_sol:
        raise CommandError(
            f"La cuenta de Solicitante '{solicitante_user.username}' carece de capacidades "
            f"necesarias ({', '.join(faltan_sol)}). Ejecutá con --asegurar-perfiles para "
            "agregar el grupo local_solicitante sin modificar contraseña ni datos."
        )

    return resueltas


def _asegurar_cuentas_secundarias() -> tuple[list[tuple[Any, Actor]], int, int]:
    """Crea de forma idempotente 5 solicitantes sintéticos secundarios sin contraseña utilizable."""
    resultado: list[tuple[Any, Actor]] = []
    creadas = 0
    existentes = 0

    for definicion in CUENTAS_SECUNDARIAS_SINTETICAS:
        existente = _buscar_usuario_existente(definicion.email)
        if existente is not None:
            cuenta = CuentaLocal.objects.filter(user_id=existente.pk).first()
            if cuenta is not None:
                existente.cuenta_local = cuenta
            actor = actor_para_usuario(existente)
            if actor is None or not has_capability(actor, "gastos.presentar"):
                raise CommandError(
                    f"La cuenta sintética secundaria '{definicion.email}' ya existe pero no "
                    "está habilitada como solicitante local."
                )
            resultado.append((existente, actor))
            existentes += 1
        else:
            user, _ = _crear_cuenta_sintetica(definicion, password=None)
            actor = actor_para_usuario(user)
            if actor is None:
                raise RuntimeError("No se pudo construir actor para cuenta secundaria creada.")
            resultado.append((user, actor))
            creadas += 1

    return resultado, creadas, existentes


def limpiar_datos_transaccionales_demo() -> int:
    """Elimina datos transaccionales mediante TRUNCATE sin CASCADE y borra archivos físicos."""
    rutas = [ruta for ruta in Documento.objects.values_list("archivo", flat=True) if ruta]

    consulta = sql.SQL("TRUNCATE TABLE {} RESTART IDENTITY").format(
        sql.SQL(", ").join(sql.Identifier(tabla) for tabla in TABLAS_TRANSACCIONALES_DEMO)
    )
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(consulta)

    storage = almacenamiento()
    eliminados = 0
    for ruta in rutas:
        try:
            storage.delete(ruta)
            eliminados += 1
        except (FileNotFoundError, OSError):
            continue
    return eliminados


def _poblar_catalogos_y_bancarios(
    solicitante_user: Any,
) -> tuple[int, int, list[ProveedorFrecuente], int, int, bool]:
    """Precarga centros de costo oficiales, 6 proveedores sintéticos y bancarios del solicitante."""
    cc_creados, cc_existentes = precargar_centros_costo_oficiales()

    specs_proveedores = (
        (
            "Librería Técnica del Litoral S.R.L.",
            construir_cuit_valido("30", "71420101", con_guiones=True),
            construir_cbu_valido("011", "0429", "4000429100101"),
            "pagos.libreria@example.test",
        ),
        (
            "Droguería y Reactivos del Nordeste S.A.",
            construir_cuit_valido("30", "71420202", con_guiones=True),
            construir_cbu_valido("311", "0030", "0100030200202"),
            "cobranzas.reactivos@example.test",
        ),
        (
            "Insumos Informáticos Resistencia S.R.L.",
            construir_cuit_valido("30", "71420303", con_guiones=True),
            construir_cbu_valido("011", "0429", "4000429300303"),
            "tesoreria.informatica@example.test",
        ),
        (
            "Ferretería Industrial Chaco S.A.",
            construir_cuit_valido("30", "71420404", con_guiones=True),
            construir_cbu_valido("311", "0030", "0100030400404"),
            "pagos.ferreteria@example.test",
        ),
        (
            "Imprenta Universitaria Sintética S.R.L.",
            construir_cuit_valido("30", "71420505", con_guiones=True),
            construir_cbu_valido("285", "0590", "4009041813505"),
            "facturacion.imprenta@example.test",
        ),
        (
            "Servicios de Calibración del Norte S.A.",
            construir_cuit_valido("30", "71420606", con_guiones=True),
            construir_cbu_valido("017", "0204", "4000000123606"),
            "admin.calibracion@example.test",
        ),
    )

    proveedores: list[ProveedorFrecuente] = []
    prov_creados = 0
    prov_existentes = 0
    for nombre, cuit, cbu, correo in specs_proveedores:
        existente = ProveedorFrecuente.objects.filter(nombre__iexact=nombre).first()
        if existente is not None:
            proveedores.append(existente)
            prov_existentes += 1
        else:
            proveedores.append(
                ProveedorFrecuente.objects.create(
                    nombre=nombre,
                    identificacion=cuit,
                    cbu_alias=cbu,
                    correo_comprobante=correo,
                    activo=True,
                )
            )
            prov_creados += 1

    datos_bancarios_creados = False
    if not DatosBancariosPersonales.objects.filter(user_id=solicitante_user.pk).exists():
        cuenta_sol = CuentaLocal.objects.filter(user_id=solicitante_user.pk).first()
        titular_nombre = (
            (cuenta_sol.nombre_completo if cuenta_sol else "")
            or solicitante_user.get_full_name()
            or solicitante_user.username
        )
        guardar_datos_bancarios_personales(
            user=solicitante_user,
            datos={
                "titular_nombre": titular_nombre,
                "identificacion": construir_cuit_valido("20", "32450112", con_guiones=True),
                "cbu_alias": construir_cbu_valido("011", "0429", "3000429880112"),
                "correo_comprobante": "bancarios.solicitante@example.test",
            },
        )
        datos_bancarios_creados = True

    return (
        cc_creados,
        cc_existentes,
        proveedores,
        prov_creados,
        prov_existentes,
        datos_bancarios_creados,
    )


def _datos_transferencia_reintegro(
    titular: str,
    cuit_cuerpo: str,
    cbu_sufijo: str,
    correo: str,
    centro_nombre: str,
) -> dict[str, str]:
    return {
        "titular_nombre": titular,
        "identificacion": construir_cuit_valido("20", cuit_cuerpo, con_guiones=True),
        "cbu_alias": construir_cbu_valido("011", "0429", f"3000429{cbu_sufijo}"),
        "correo_comprobante": correo,
        "centro_costo": centro_nombre,
    }


def _poblar_gastos(
    *,
    hoy: date,
    actor_op: Actor,
    actor_sol: Actor,
    solicitante_user: Any,
    secundarias: Sequence[tuple[Any, Actor]],
    proveedores: Sequence[ProveedorFrecuente],
    proveedor_documental: Any,
) -> dict[str, int]:
    """Crea 14 solicitudes de Gastos en los últimos 10–12 meses cubriendo todos los estados."""
    centros = {cc.codigo: cc for cc in CentroCosto.objects.filter(activo=True)}
    (user_laura, actor_laura) = secundarias[0]
    (user_carlos, actor_carlos) = secundarias[1]
    (user_sofia, actor_sofia) = secundarias[2]
    (user_diego, actor_diego) = secundarias[3]
    (user_valentina, actor_valentina) = secundarias[4]

    prov_libreria, prov_reactivos, prov_informatica, prov_ferreteria, prov_imprenta, prov_calib = (
        proveedores[0],
        proveedores[1],
        proveedores[2],
        proveedores[3],
        proveedores[4],
        proveedores[5],
    )

    plazos = plazos_rendicion_gastos()
    dias_mora_1 = min(300, max(35, plazos.dias_gracia + 15))
    dias_mora_2 = min(330, max(52, plazos.dias_gracia + 30))

    fecha_g1 = hoy - timedelta(days=2)
    fecha_g2 = hoy - timedelta(days=4)
    fecha_g3 = hoy - timedelta(days=5)
    fecha_g4 = _fecha_meses_atras(hoy, 1, 10)
    fecha_g5 = _fecha_meses_atras(hoy, 1, 14)
    fecha_g6 = _fecha_meses_atras(hoy, 2, 11)
    fecha_g7 = _fecha_meses_atras(hoy, 3, 9)
    fecha_g8 = _fecha_meses_atras(hoy, 1, 18)
    fecha_g9 = _fecha_meses_atras(hoy, 2, 8)
    fecha_g10 = _fecha_meses_atras(hoy, 6, 10)
    fecha_g11_pago = hoy - timedelta(days=dias_mora_1)
    fecha_g11_crea = fecha_g11_pago - timedelta(days=4)
    fecha_g12_pago = hoy - timedelta(days=dias_mora_2)
    fecha_g12_crea = fecha_g12_pago - timedelta(days=5)
    fecha_g13 = _fecha_meses_atras(hoy, 9, 12)
    fecha_g14 = _fecha_meses_atras(hoy, 4, 15)

    sol_nombre = (
        getattr(getattr(solicitante_user, "cuenta_local", None), "nombre_completo", "")
        or solicitante_user.get_full_name()
        or solicitante_user.username
    )

    # ------------------------------------------------------------------
    # Fase A: crear las 14 solicitudes antes de registrar pagos con mora
    # (así ninguna configuración previa de mora de Gastos bloquea altas).
    # ------------------------------------------------------------------

    # G1: Compra directa presentada con presupuesto sin revisar (Atención + Revisión documental)
    g1 = crear_solicitud_gasto(
        actor=actor_sol,
        concepto="Adquisición de reactivos analíticos para ensayos GISTAQ",
        monto_estimado=Decimal("145000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centros["gistaq"],
        datos_transferencia=datos_transferencia_desde_proveedor(
            prov_reactivos, centros["gistaq"].nombre
        ),
        origen_proveedor_frecuente=True,
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="presupuesto_g1_reactivos.pdf",
            tipo_comprobante="Presupuesto / Proforma",
            numero_ficticio="PR-2026-0101",
            fecha_ficticia=fecha_g1,
            emisor=prov_reactivos.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Reactivos analíticos grado HPLC (lote sintético)",
            importe=Decimal("145000.00"),
        ),
        tipo_respaldo=Documento.Tipo.PRESUPUESTO_PROFORMA,
    )

    # G2: Compra directa presentada incompleta (sin respaldo ni transferencia)
    g2 = crear_solicitud_gasto(
        actor=actor_laura,
        concepto="Reposición de material de vidrio volumétrico para laboratorio",
        monto_estimado=Decimal("68500.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centros["lab-quimica"],
    )

    # G3: Reintegro presentada con factura fiscal y transferencia obligatoria
    g3 = crear_solicitud_gasto(
        actor=actor_sol,
        concepto="Compra urgente de adaptadores de red y cables Patch Cord UTD",
        monto_estimado=Decimal("42300.00"),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=centros["utd"],
        datos_transferencia=_datos_transferencia_reintegro(
            sol_nombre, "32450112", "880112", "bancarios.solicitante@example.test",
            centros["utd"].nombre,
        ),
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="factura_g3_reintegro_utd.pdf",
            tipo_comprobante="Factura de Proveedor",
            numero_ficticio="FC-B-00003-00004512",
            fecha_ficticia=fecha_g3,
            emisor=prov_informatica.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Adaptadores Gigabit Ethernet y patch cords Cat6",
            importe=Decimal("42300.00"),
        ),
        tipo_respaldo=Documento.Tipo.FACTURA_PROVEEDOR,
    )

    # G4: Compra directa observada con motivo claro
    g4 = crear_solicitud_gasto(
        actor=actor_sol,
        concepto="Adquisición de bibliografía técnica para cátedras de Ingeniería",
        monto_estimado=Decimal("95000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centros["biblioteca"],
        datos_transferencia=datos_transferencia_desde_proveedor(
            prov_libreria, centros["biblioteca"].nombre
        ),
        origen_proveedor_frecuente=True,
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="presupuesto_g4_biblioteca.pdf",
            tipo_comprobante="Presupuesto / Proforma",
            numero_ficticio="PR-2026-0104",
            fecha_ficticia=fecha_g4,
            emisor=prov_libreria.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Lote de manuales técnicos de ingeniería",
            importe=Decimal("95000.00"),
        ),
        tipo_respaldo=Documento.Tipo.PRESUPUESTO_PROFORMA,
    )

    # G5: Compra directa que pasa por observación -> subsanación/reenvío (SubsanacionGasto)
    # y luego queda aceptada lista para pagar con presupuesto aceptado + transferencia.
    g5 = crear_solicitud_gasto(
        actor=actor_sol,
        concepto="Equipamiento de red para laboratorio CINAPTIC (versión inicial)",
        monto_estimado=Decimal("112000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centros["cinaptic"],
        datos_transferencia=datos_transferencia_desde_proveedor(
            prov_informatica, centros["cinaptic"].nombre
        ),
        origen_proveedor_frecuente=True,
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="presupuesto_g5_cinaptic.pdf",
            tipo_comprobante="Presupuesto / Proforma",
            numero_ficticio="PR-2026-0105",
            fecha_ficticia=fecha_g5,
            emisor=prov_informatica.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Switch administrable 24 puertos PoE para CINAPTIC",
            importe=Decimal("118500.00"),
        ),
        tipo_respaldo=Documento.Tipo.PRESUPUESTO_PROFORMA,
    )

    # G6: Compra directa postergada con motivo
    g6 = crear_solicitud_gasto(
        actor=actor_carlos,
        concepto="Pintura epoxi e insumos de remodelación de pasillos bloque B",
        monto_estimado=Decimal("230000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centros["mantenimiento"],
        datos_transferencia=datos_transferencia_desde_proveedor(
            prov_ferreteria, centros["mantenimiento"].nombre
        ),
        origen_proveedor_frecuente=True,
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="presupuesto_g6_mantenimiento.pdf",
            tipo_comprobante="Presupuesto / Proforma",
            numero_ficticio="PR-2026-0106",
            fecha_ficticia=fecha_g6,
            emisor=prov_ferreteria.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Pintura epoxi alto tránsito y rodillos industriales",
            importe=Decimal("230000.00"),
        ),
        tipo_respaldo=Documento.Tipo.PRESUPUESTO_PROFORMA,
    )

    # G7: Compra directa rechazada con motivo
    g7 = crear_solicitud_gasto(
        actor=actor_diego,
        concepto="Cartelería promocional externa fuera de partida presupuestaria",
        monto_estimado=Decimal("84000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centros["sau"],
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="presupuesto_g7_carteleria.pdf",
            tipo_comprobante="Presupuesto / Proforma",
            numero_ficticio="PR-2026-0107",
            fecha_ficticia=fecha_g7,
            emisor=prov_imprenta.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Banners y lonas promocionales",
            importe=Decimal("84000.00"),
        ),
        tipo_respaldo=Documento.Tipo.PRESUPUESTO_PROFORMA,
    )

    # G8: Reintegro aceptada lista para pagar (factura aceptada + transferencia)
    g8 = crear_solicitud_gasto(
        actor=actor_sofia,
        concepto="Encuadernación y reposición de insumos de catalogación Biblioteca",
        monto_estimado=Decimal("53800.00"),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=centros["biblioteca"],
        datos_transferencia=_datos_transferencia_reintegro(
            user_sofia.cuenta_local.nombre_completo,
            "27331104",
            "880203",
            "sofia.romero@example.test",
            centros["biblioteca"].nombre,
        ),
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="factura_g8_reintegro_biblioteca.pdf",
            tipo_comprobante="Factura de Proveedor",
            numero_ficticio="FC-C-00002-00001892",
            fecha_ficticia=fecha_g8,
            emisor=prov_imprenta.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Encuadernación de tesis y etiquetas de catálogo",
            importe=Decimal("53800.00"),
        ),
        tipo_respaldo=Documento.Tipo.FACTURA_PROVEEDOR,
    )

    # G9: Compra directa aceptada pagada con retención ATP (abierta lista para cerrar)
    g9 = crear_solicitud_gasto(
        actor=actor_sol,
        concepto="Calibración certificada de balanzas analíticas y espectrofotómetro",
        monto_estimado=Decimal("320000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centros["gistaq"],
        datos_transferencia=datos_transferencia_desde_proveedor(
            prov_calib, centros["gistaq"].nombre
        ),
        origen_proveedor_frecuente=True,
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="presupuesto_g9_calibracion.pdf",
            tipo_comprobante="Presupuesto / Proforma",
            numero_ficticio="PR-2026-0109",
            fecha_ficticia=fecha_g9,
            emisor=prov_calib.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Servicio anual de calibración instrumental con certificado",
            importe=Decimal("320000.00"),
        ),
        tipo_respaldo=Documento.Tipo.PRESUPUESTO_PROFORMA,
    )

    # G10: Compra directa aceptada pagada con retención ATP y CERRADA (CierreGasto)
    g10 = crear_solicitud_gasto(
        actor=actor_carlos,
        concepto="Adquisición de estación de soldadura y osciloscopio digital INTECNOR",
        monto_estimado=Decimal("480000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centros["intecnor"],
        datos_transferencia=datos_transferencia_desde_proveedor(
            prov_informatica, centros["intecnor"].nombre
        ),
        origen_proveedor_frecuente=True,
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="presupuesto_g10_intecnor.pdf",
            tipo_comprobante="Presupuesto / Proforma",
            numero_ficticio="PR-2026-0110",
            fecha_ficticia=fecha_g10,
            emisor=prov_informatica.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Osciloscopio digital 100 MHz y estación de soldadura",
            importe=Decimal("480000.00"),
        ),
        tipo_respaldo=Documento.Tipo.PRESUPUESTO_PROFORMA,
    )

    # G11: Compra directa pagada con deuda documental vencida (> 20 días) + RecordatorioManualGasto
    g11 = crear_solicitud_gasto(
        actor=actor_sol,
        concepto="Repuestos eléctricos y luminarias LED para aulas primer piso",
        monto_estimado=Decimal("135000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centros["mantenimiento"],
        datos_transferencia=datos_transferencia_desde_proveedor(
            prov_ferreteria, centros["mantenimiento"].nombre
        ),
        origen_proveedor_frecuente=True,
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="presupuesto_g11_luminarias.pdf",
            tipo_comprobante="Presupuesto / Proforma",
            numero_ficticio="PR-2026-0111",
            fecha_ficticia=fecha_g11_crea,
            emisor=prov_ferreteria.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Luminarias LED 40W y térmicas tetrapolares",
            importe=Decimal("135000.00"),
        ),
        tipo_respaldo=Documento.Tipo.PRESUPUESTO_PROFORMA,
    )

    # G12: Segunda compra directa pagada con deuda documental vencida (> 20 días)
    g12 = crear_solicitud_gasto(
        actor=actor_laura,
        concepto="Solventes y estándares de referencia para prácticas de química",
        monto_estimado=Decimal("92000.00"),
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        centro_costo=centros["lab-quimica"],
        datos_transferencia=datos_transferencia_desde_proveedor(
            prov_reactivos, centros["lab-quimica"].nombre
        ),
        origen_proveedor_frecuente=True,
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="presupuesto_g12_solventes.pdf",
            tipo_comprobante="Presupuesto / Proforma",
            numero_ficticio="PR-2026-0112",
            fecha_ficticia=fecha_g12_crea,
            emisor=prov_reactivos.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Solventes analíticos certificados (compra directa)",
            importe=Decimal("92000.00"),
        ),
        tipo_respaldo=Documento.Tipo.PRESUPUESTO_PROFORMA,
    )

    # G13: Reintegro aceptada pagada y cerrada (mes/trimestre 1)
    g13 = crear_solicitud_gasto(
        actor=actor_sol,
        concepto="Compra de sensores de temperatura y placa de pruebas Lab Física",
        monto_estimado=Decimal("64500.00"),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=centros["lab-fisica"],
        datos_transferencia=_datos_transferencia_reintegro(
            sol_nombre, "32450112", "880112", "bancarios.solicitante@example.test",
            centros["lab-fisica"].nombre,
        ),
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="factura_g13_reintegro_fisica.pdf",
            tipo_comprobante="Factura de Proveedor",
            numero_ficticio="FC-B-00004-00002201",
            fecha_ficticia=fecha_g13,
            emisor=prov_informatica.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Sensores térmicos digitales y módulos de adquisición",
            importe=Decimal("64500.00"),
        ),
        tipo_respaldo=Documento.Tipo.FACTURA_PROVEEDOR,
    )

    # G14: Segundo reintegro aceptada pagada y cerrada (mes/trimestre distinto)
    g14 = crear_solicitud_gasto(
        actor=actor_valentina,
        concepto="Material didáctico e impresiones para jornadas de extensión SEU",
        monto_estimado=Decimal("76000.00"),
        tipo_flujo=TipoFlujoGasto.REINTEGRO,
        centro_costo=centros["seu"],
        datos_transferencia=_datos_transferencia_reintegro(
            user_valentina.cuenta_local.nombre_completo,
            "27358912",
            "880505",
            "valentina.sosa@example.test",
            centros["seu"].nombre,
        ),
        respaldo_archivo=generar_pdf_sintetico(
            nombre_archivo="factura_g14_reintegro_seu.pdf",
            tipo_comprobante="Factura de Proveedor",
            numero_ficticio="FC-C-00001-00003314",
            fecha_ficticia=fecha_g14,
            emisor=prov_imprenta.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Carpetas institucionales y certificados impresos SEU",
            importe=Decimal("76000.00"),
        ),
        tipo_respaldo=Documento.Tipo.FACTURA_PROVEEDOR,
    )

    # ------------------------------------------------------------------
    # Fase B: decisiones, subsanación, revisiones, pagos y cierres
    # ------------------------------------------------------------------
    def _aceptar_doc(doc: Documento, motivo: str = "Documentación verificada y conforme.") -> None:
        revisar_documento(
            actor=actor_op,
            documento_id=doc.pk,
            resultado=RevisionDocumento.Resultado.ACEPTADO,
            motivo=motivo,
            revision_esperada=0,
        )

    def _primer_doc(solicitud: SolicitudGasto, tipo: str) -> Documento:
        return Documento.objects.filter(solicitud_gasto=solicitud, tipo=tipo).order_by("id").first()

    # G4 -> Observada
    decide_expense(
        actor=actor_op,
        solicitud_id=g4.pk,
        action="observar",
        expected_version=g4.version,
        motivo=(
            "El presupuesto adjunto no detalla el listado de títulos ni el plazo de entrega. "
            "Corregí el concepto o adjuntá una cotización desglosada."
        ),
    )

    # G5 -> Observada -> Subsanación (SubsanacionGasto) -> Aceptada lista para pagar
    g5 = decide_expense(
        actor=actor_op,
        solicitud_id=g5.pk,
        action="observar",
        expected_version=g5.version,
        motivo="El monto estimado no coincide con el total del presupuesto adjunto ($ 118.500,00).",
    )
    g5 = corregir_solicitud_gasto(
        actor=actor_sol,
        solicitud_id=g5.pk,
        expected_version=g5.version,
        concepto="Switch administrable 24 puertos PoE para laboratorio CINAPTIC",
        monto_estimado=Decimal("118500.00"),
        centro_costo=centros["cinaptic"],
    )
    _aceptar_doc(_primer_doc(g5, Documento.Tipo.PRESUPUESTO_PROFORMA))
    g5 = decide_expense(
        actor=actor_op,
        solicitud_id=g5.pk,
        action="aceptar",
        expected_version=g5.version,
        motivo="Subsanación verificada; aprobada para pago por transferencia.",
        confirmar_con_mora=True,
    )

    # G6 -> Postergada
    decide_expense(
        actor=actor_op,
        solicitud_id=g6.pk,
        action="postergar",
        expected_version=g6.version,
        motivo="Se difiere al próximo corte presupuestario de mantenimiento edilicio.",
    )

    # G7 -> Rechazada
    decide_expense(
        actor=actor_op,
        solicitud_id=g7.pk,
        action="rechazar",
        expected_version=g7.version,
        motivo="El gasto no corresponde a una partida habilitada de Cooperadora.",
    )

    # G8 -> Reintegro aceptada lista para pagar
    _aceptar_doc(_primer_doc(g8, Documento.Tipo.FACTURA_PROVEEDOR))
    decide_expense(
        actor=actor_op,
        solicitud_id=g8.pk,
        action="aceptar",
        expected_version=g8.version,
        motivo="Factura fiscal conforme; listo para transferir reintegro.",
        confirmar_con_mora=True,
    )

    # G9 -> Compra directa pagada con ATP + factura definitiva aceptada (ABIERTA lista para cerrar)
    doc_pres_g9 = _primer_doc(g9, Documento.Tipo.PRESUPUESTO_PROFORMA)
    _aceptar_doc(doc_pres_g9)
    g9 = decide_expense(
        actor=actor_op,
        solicitud_id=g9.pk,
        action="aceptar",
        expected_version=g9.version,
        motivo="Aprobada por presupuesto de calibración anual.",
        confirmar_con_mora=True,
    )
    fecha_pago_g9 = min(hoy, fecha_g9 + timedelta(days=5))
    pago_g9 = registrar_pago_externo(
        actor=actor_op,
        solicitud_id=g9.pk,
        fecha_pago=fecha_pago_g9,
        referencia_documental=str(doc_pres_g9.referencia_version),
        monto_bruto=Decimal("320000.00"),
        monto_retencion_atp=Decimal("9600.00"),
        referencia_externa="TRF-BNA-2026-0909",
        referencia_atp="ATP-CH-2026-00909",
        comprobante_bancario=generar_pdf_sintetico(
            nombre_archivo="comprobante_banco_g9.pdf",
            tipo_comprobante="Comprobante de Transferencia Bancaria",
            numero_ficticio="TRF-BNA-2026-0909",
            fecha_ficticia=fecha_pago_g9,
            emisor="Asociación Cooperadora UTN FRRe",
            receptor=prov_calib.nombre,
            concepto="Pago neto calibración instrumental (retención ATP aplicada)",
            importe=Decimal("310400.00"),
        ),
        constancia_atp=generar_pdf_sintetico(
            nombre_archivo="constancia_atp_g9.pdf",
            tipo_comprobante="Constancia de Retención ATP",
            numero_ficticio="ATP-CH-2026-00909",
            fecha_ficticia=fecha_pago_g9,
            emisor="ATP Provincia del Chaco (Sintético)",
            receptor=prov_calib.nombre,
            concepto="Retención Ingresos Brutos 3 % sobre bruto $ 320.000,00",
            importe=Decimal("9600.00"),
        ),
        document_provider=proveedor_documental,
        confirmar_con_mora=True,
    )
    doc_fac_g9 = incorporar(
        actor=actor_sol,
        referencia=f"gastos:{g9.pk}",
        archivo=generar_pdf_sintetico(
            nombre_archivo="factura_definitiva_g9.pdf",
            tipo_comprobante="Factura de Proveedor",
            numero_ficticio="FC-A-00005-00008119",
            fecha_ficticia=min(hoy, fecha_pago_g9 + timedelta(days=3)),
            emisor=prov_calib.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Calibración certificada de balanzas y espectrofotómetro",
            importe=Decimal("320000.00"),
        ),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    _aceptar_doc(doc_fac_g9)
    _aceptar_doc(pago_g9.comprobante_bancario)
    _aceptar_doc(pago_g9.constancia_atp)
    if not evaluar_requisitos_cierre(g9).puede_cerrar:
        raise RuntimeError("La solicitud G9 debería quedar abierta y lista para cerrar.")

    # G10 -> Compra directa pagada con ATP + factura definitiva aceptada + CERRADA (CierreGasto)
    doc_pres_g10 = _primer_doc(g10, Documento.Tipo.PRESUPUESTO_PROFORMA)
    _aceptar_doc(doc_pres_g10)
    g10 = decide_expense(
        actor=actor_op,
        solicitud_id=g10.pk,
        action="aceptar",
        expected_version=g10.version,
        motivo="Aprobada para equipamiento de laboratorio INTECNOR.",
        confirmar_con_mora=True,
    )
    fecha_pago_g10 = min(hoy, fecha_g10 + timedelta(days=4))
    pago_g10 = registrar_pago_externo(
        actor=actor_op,
        solicitud_id=g10.pk,
        fecha_pago=fecha_pago_g10,
        referencia_documental=str(doc_pres_g10.referencia_version),
        monto_bruto=Decimal("480000.00"),
        monto_retencion_atp=Decimal("14400.00"),
        referencia_externa="TRF-BNA-2026-1010",
        referencia_atp="ATP-CH-2026-01010",
        comprobante_bancario=generar_pdf_sintetico(
            nombre_archivo="comprobante_banco_g10.pdf",
            tipo_comprobante="Comprobante de Transferencia Bancaria",
            numero_ficticio="TRF-BNA-2026-1010",
            fecha_ficticia=fecha_pago_g10,
            emisor="Asociación Cooperadora UTN FRRe",
            receptor=prov_informatica.nombre,
            concepto="Pago neto osciloscopio y estación de soldadura",
            importe=Decimal("465600.00"),
        ),
        constancia_atp=generar_pdf_sintetico(
            nombre_archivo="constancia_atp_g10.pdf",
            tipo_comprobante="Constancia de Retención ATP",
            numero_ficticio="ATP-CH-2026-01010",
            fecha_ficticia=fecha_pago_g10,
            emisor="ATP Provincia del Chaco (Sintético)",
            receptor=prov_informatica.nombre,
            concepto="Retención Ingresos Brutos 3 % sobre bruto $ 480.000,00",
            importe=Decimal("14400.00"),
        ),
        document_provider=proveedor_documental,
        confirmar_con_mora=True,
    )
    doc_fac_g10 = incorporar(
        actor=actor_carlos,
        referencia=f"gastos:{g10.pk}",
        archivo=generar_pdf_sintetico(
            nombre_archivo="factura_definitiva_g10.pdf",
            tipo_comprobante="Factura de Proveedor",
            numero_ficticio="FC-A-00002-00007410",
            fecha_ficticia=min(hoy, fecha_pago_g10 + timedelta(days=4)),
            emisor=prov_informatica.nombre,
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Estación de soldadura y osciloscopio digital 100 MHz",
            importe=Decimal("480000.00"),
        ),
        tipo=Documento.Tipo.FACTURA_PROVEEDOR,
        procedencia=Documento.Procedencia.SOLICITANTE,
    )
    _aceptar_doc(doc_fac_g10)
    _aceptar_doc(pago_g10.comprobante_bancario)
    _aceptar_doc(pago_g10.constancia_atp)
    eval_g10 = evaluar_requisitos_cierre(g10)
    cerrar_solicitud_gasto(
        actor=actor_op,
        solicitud_id=g10.pk,
        expected_version=g10.version,
        huella_cierre=eval_g10.huella_cierre,
        observacion="Expediente completo con comprobante bancario, constancia ATP y factura.",
    )

    # G13 y G14 -> 2 Reintegros pagados y cerrados en distintos meses/trimestres
    for sol_reint, fecha_base, ref_ext, nom_banco in (
        (g13, fecha_g13, "TRF-BNA-2026-1313", "comprobante_banco_g13.pdf"),
        (g14, fecha_g14, "TRF-BNA-2026-1414", "comprobante_banco_g14.pdf"),
    ):
        doc_fac = _primer_doc(sol_reint, Documento.Tipo.FACTURA_PROVEEDOR)
        _aceptar_doc(doc_fac)
        sol_reint = decide_expense(
            actor=actor_op,
            solicitud_id=sol_reint.pk,
            action="aceptar",
            expected_version=sol_reint.version,
            motivo="Reintegro verificado con factura fiscal y transferencia.",
            confirmar_con_mora=True,
        )
        fecha_pago_r = min(hoy, fecha_base + timedelta(days=3))
        pago_r = registrar_pago_externo(
            actor=actor_op,
            solicitud_id=sol_reint.pk,
            fecha_pago=fecha_pago_r,
            referencia_documental=str(doc_fac.referencia_version),
            monto_bruto=sol_reint.monto_estimado,
            monto_retencion_atp=Decimal("0.00"),
            referencia_externa=ref_ext,
            comprobante_bancario=generar_pdf_sintetico(
                nombre_archivo=nom_banco,
                tipo_comprobante="Comprobante de Transferencia Bancaria",
                numero_ficticio=ref_ext,
                fecha_ficticia=fecha_pago_r,
                emisor="Asociación Cooperadora UTN FRRe",
                receptor=sol_reint.solicitante.get_full_name() or sol_reint.solicitante.username,
                concepto=f"Reintegro solicitud #{sol_reint.pk}",
                importe=sol_reint.monto_estimado,
            ),
            document_provider=proveedor_documental,
            confirmar_con_mora=True,
        )
        _aceptar_doc(pago_r.comprobante_bancario)
        eval_r = evaluar_requisitos_cierre(sol_reint)
        cerrar_solicitud_gasto(
            actor=actor_op,
            solicitud_id=sol_reint.pk,
            expected_version=sol_reint.version,
            huella_cierre=eval_r.huella_cierre,
            observacion="Reintegro pagado y cerrado con respaldo completo.",
        )

    # G11 y G12 -> 2 Compras directas pagadas con deuda documental vencida (> 20 días)
    # (se pagan al final para no disparar bloqueos durante las presentaciones anteriores).
    doc_pres_g11 = _primer_doc(g11, Documento.Tipo.PRESUPUESTO_PROFORMA)
    _aceptar_doc(doc_pres_g11)
    g11 = decide_expense(
        actor=actor_op,
        solicitud_id=g11.pk,
        action="aceptar",
        expected_version=g11.version,
        motivo="Aprobada contra presupuesto; factura definitiva a rendir tras el pago.",
        confirmar_con_mora=True,
    )
    registrar_pago_externo(
        actor=actor_op,
        solicitud_id=g11.pk,
        fecha_pago=fecha_g11_pago,
        referencia_documental=str(doc_pres_g11.referencia_version),
        monto_bruto=Decimal("135000.00"),
        monto_retencion_atp=Decimal("0.00"),
        referencia_externa="TRF-BNA-2026-1111",
        comprobante_bancario=generar_pdf_sintetico(
            nombre_archivo="comprobante_banco_g11.pdf",
            tipo_comprobante="Comprobante de Transferencia Bancaria",
            numero_ficticio="TRF-BNA-2026-1111",
            fecha_ficticia=fecha_g11_pago,
            emisor="Asociación Cooperadora UTN FRRe",
            receptor=prov_ferreteria.nombre,
            concepto="Pago de luminarias LED (pendiente de factura definitiva)",
            importe=Decimal("135000.00"),
        ),
        document_provider=proveedor_documental,
        confirmar_con_mora=True,
    )
    # Registrar 1 RecordatorioManualGasto en G11 (solicitante principal)
    enviar_recordatorio_manual_gasto(
        actor_op,
        g11.pk,
        motivo_pendiente=MotivoRecordatorioManualGasto.FACTURA_DEFINITIVA,
        nota_opcional=(
            "Por favor adjuntá la factura definitiva del proveedor para regularizar la rendición."
        ),
    )

    doc_pres_g12 = _primer_doc(g12, Documento.Tipo.PRESUPUESTO_PROFORMA)
    _aceptar_doc(doc_pres_g12)
    g12 = decide_expense(
        actor=actor_op,
        solicitud_id=g12.pk,
        action="aceptar",
        expected_version=g12.version,
        motivo="Aprobada contra presupuesto para insumos de laboratorio.",
        confirmar_con_mora=True,
    )
    registrar_pago_externo(
        actor=actor_op,
        solicitud_id=g12.pk,
        fecha_pago=fecha_g12_pago,
        referencia_documental=str(doc_pres_g12.referencia_version),
        monto_bruto=Decimal("92000.00"),
        monto_retencion_atp=Decimal("0.00"),
        referencia_externa="TRF-BNA-2026-1212",
        comprobante_bancario=generar_pdf_sintetico(
            nombre_archivo="comprobante_banco_g12.pdf",
            tipo_comprobante="Comprobante de Transferencia Bancaria",
            numero_ficticio="TRF-BNA-2026-1212",
            fecha_ficticia=fecha_g12_pago,
            emisor="Asociación Cooperadora UTN FRRe",
            receptor=prov_reactivos.nombre,
            concepto="Pago de solventes analíticos (pendiente de factura definitiva)",
            importe=Decimal("92000.00"),
        ),
        document_provider=proveedor_documental,
        confirmar_con_mora=True,
    )

    # Ajustar fecha_creacion para distribuir las 14 solicitudes en los últimos 10–12 meses
    fechas_creacion = (
        (g1, fecha_g1, 9, 15),
        (g2, fecha_g2, 10, 0),
        (g3, fecha_g3, 11, 20),
        (g4, fecha_g4, 9, 40),
        (g5, fecha_g5, 10, 10),
        (g6, fecha_g6, 14, 30),
        (g7, fecha_g7, 15, 0),
        (g8, fecha_g8, 11, 45),
        (g9, fecha_g9, 9, 30),
        (g10, fecha_g10, 10, 15),
        (g11, fecha_g11_crea, 11, 0),
        (g12, fecha_g12_crea, 10, 50),
        (g13, fecha_g13, 9, 20),
        (g14, fecha_g14, 16, 10),
    )
    for sol, fecha, hora, minuto in fechas_creacion:
        SolicitudGasto.objects.filter(pk=sol.pk).update(
            fecha_creacion=_datetime_local(fecha, hora, minuto)
        )

    return {
        "gastos_creados": SolicitudGasto.objects.count(),
        "gastos_pagados": PagoExterno.objects.count(),
        "gastos_cerrados": CierreGasto.objects.count(),
        "gastos_subsanaciones": SubsanacionGasto.objects.count(),
        "gastos_recordatorios_manuales": RecordatorioManualGasto.objects.count(),
    }


def _crear_eventos_publicos(
    *,
    hoy: date,
    actor_op: Actor,
) -> tuple[EventoPublicoFacturacion, EventoPublicoFacturacion, EventoPublicoFacturacion]:
    """Crea 3 eventos públicos (#289): 1 ACTIVO con 3 categorías, 1 BORRADOR y 1 CERRADO."""
    # 1. Evento ACTIVO con 3 categorías (Docente, Estudiante, Profesional externo)
    form_activo = EventoPublicoForm(
        {
            "nombre": "Jornadas Regionales de Ingeniería UTN FRRe",
            "slug": "jornadas-ingenieria-utn-frre",
            "descripcion": (
                "Encuentro académico anual de ingeniería, tecnología aplicada y vinculación."
            ),
            "estado": EstadoEventoPublico.ACTIVO,
            "fecha_inicio": (hoy - timedelta(days=15)).isoformat(),
            "fecha_fin": (hoy + timedelta(days=45)).isoformat(),
            "centro_costo_defecto": "EVENTO",
            "producto_servicio_defecto": ProductoServicio.EVENTOS,
            "prefijo_detalle": "Inscripción Jornadas Ingeniería -",
            "modo_importe": ModoImporteEvento.CATEGORIAS,
            "comprobante_pago_obligatorio": False,
            "accion_codigo": "mantener",
            "codigo_acceso": "",
        }
    )
    formset_activo = CategoriaImporteFormSet(
        {
            "categorias-TOTAL_FORMS": "3",
            "categorias-INITIAL_FORMS": "0",
            "categorias-MIN_NUM_FORMS": "0",
            "categorias-MAX_NUM_FORMS": "1000",
            "categorias-0-nombre": "Docente",
            "categorias-0-importe": "25000.00",
            "categorias-0-orden": "1",
            "categorias-0-activa": "on",
            "categorias-1-nombre": "Estudiante",
            "categorias-1-importe": "12000.00",
            "categorias-1-orden": "2",
            "categorias-1-activa": "on",
            "categorias-2-nombre": "Profesional externo",
            "categorias-2-importe": "45000.00",
            "categorias-2-orden": "3",
            "categorias-2-activa": "on",
        },
        prefix="categorias",
    )
    if not (form_activo.is_valid() and formset_activo.is_valid()):
        raise RuntimeError(
            f"Evento activo inválido: {form_activo.errors} / {formset_activo.errors}"
        )
    evento_activo = guardar_evento_publico(actor_op, form=form_activo, formset=formset_activo)

    # 2. Evento BORRADOR
    form_borrador = EventoPublicoForm(
        {
            "nombre": "Simposio de Energías Renovables del NEA",
            "slug": "simposio-energias-renovables-nea",
            "descripcion": "Edición en preparación junto al grupo de investigación GITEA.",
            "estado": EstadoEventoPublico.BORRADOR,
            "fecha_inicio": (hoy + timedelta(days=30)).isoformat(),
            "fecha_fin": (hoy + timedelta(days=60)).isoformat(),
            "centro_costo_defecto": "GITEA",
            "producto_servicio_defecto": ProductoServicio.EVENTOS,
            "prefijo_detalle": "Simposio Energías NEA -",
            "modo_importe": ModoImporteEvento.FIJO,
            "importe_fijo": "30000.00",
            "comprobante_pago_obligatorio": False,
            "accion_codigo": "mantener",
            "codigo_acceso": "",
        }
    )
    formset_vacio = CategoriaImporteFormSet(
        {
            "categorias-TOTAL_FORMS": "0",
            "categorias-INITIAL_FORMS": "0",
            "categorias-MIN_NUM_FORMS": "0",
            "categorias-MAX_NUM_FORMS": "1000",
        },
        prefix="categorias",
    )
    if not (form_borrador.is_valid() and formset_vacio.is_valid()):
        raise RuntimeError(
            f"Evento borrador inválido: {form_borrador.errors} / {formset_vacio.errors}"
        )
    evento_borrador = guardar_evento_publico(actor_op, form=form_borrador, formset=formset_vacio)

    # 3. Evento CERRADO
    form_cerrado = EventoPublicoForm(
        {
            "nombre": "Congreso de Tecnología en Alimentos — Edición Anterior",
            "slug": "congreso-tecnologia-alimentos-anterior",
            "descripcion": "Edición finalizada con cierre administrativo completo.",
            "estado": EstadoEventoPublico.BORRADOR,
            "fecha_inicio": (hoy - timedelta(days=150)).isoformat(),
            "fecha_fin": (hoy - timedelta(days=120)).isoformat(),
            "centro_costo_defecto": "GISTAQ",
            "producto_servicio_defecto": ProductoServicio.EVENTOS,
            "prefijo_detalle": "Congreso Alimentos -",
            "modo_importe": ModoImporteEvento.LIBRE,
            "comprobante_pago_obligatorio": False,
            "accion_codigo": "mantener",
            "codigo_acceso": "",
        }
    )
    formset_vacio_2 = CategoriaImporteFormSet(
        {
            "categorias-TOTAL_FORMS": "0",
            "categorias-INITIAL_FORMS": "0",
            "categorias-MIN_NUM_FORMS": "0",
            "categorias-MAX_NUM_FORMS": "1000",
        },
        prefix="categorias",
    )
    if not (form_cerrado.is_valid() and formset_vacio_2.is_valid()):
        raise RuntimeError(
            f"Evento cerrado inválido: {form_cerrado.errors} / {formset_vacio_2.errors}"
        )
    evento_cerrado = guardar_evento_publico(actor_op, form=form_cerrado, formset=formset_vacio_2)
    evento_cerrado = cambiar_estado_evento(
        actor_op, evento_cerrado.pk, EstadoEventoPublico.CERRADO
    )

    return evento_activo, evento_borrador, evento_cerrado


def _poblar_facturacion(
    *,
    hoy: date,
    actor_op: Actor,
    actor_sol: Actor,
    solicitante_user: Any,
    secundarias: Sequence[tuple[Any, Actor]],
    evento_activo: EventoPublicoFacturacion,
) -> dict[str, int]:
    """Crea 14 solicitudes de Facturación en varios meses cubriendo todos los recorridos."""
    (user_laura, actor_laura) = secundarias[0]
    (user_carlos, actor_carlos) = secundarias[1]
    (user_sofia, actor_sofia) = secundarias[2]
    (user_diego, actor_diego) = secundarias[3]
    (user_valentina, actor_valentina) = secundarias[4]

    cuit_cooperadora = construir_cuit_valido("30", "71999001")
    cuits_rec = [
        construir_cuit_valido("30", f"71880{idx:03d}")
        for idx in range(1, 15)
    ]

    sol_nombre = (
        getattr(getattr(solicitante_user, "cuenta_local", None), "nombre_completo", "")
        or solicitante_user.get_full_name()
        or solicitante_user.username
    )

    fechas = {
        "f1": hoy - timedelta(days=2),
        "f2": hoy - timedelta(days=3),
        "f3": hoy - timedelta(days=6),
        "f4": _fecha_meses_atras(hoy, 1, 9),
        "f5": _fecha_meses_atras(hoy, 1, 15),
        "f6": _fecha_meses_atras(hoy, 2, 10),
        "f7": _fecha_meses_atras(hoy, 2, 18),
        "f8": _fecha_meses_atras(hoy, 3, 12),
        "f9": _fecha_meses_atras(hoy, 5, 11),
        "f10": _fecha_meses_atras(hoy, 8, 14),
        "f11": _fecha_meses_atras(hoy, 4, 8),
        "f12": _fecha_meses_atras(hoy, 6, 17),
        "f13": hoy - timedelta(days=4),
        "f14": hoy - timedelta(days=2),
    }

    def _presentar(
        actor: Actor,
        nombre_sol: str,
        cuit_rec: str,
        receptor: str,
        iva: str,
        email_envio: str,
        detalle: str,
        importe: str,
        producto: str,
        centro: str,
        *,
        presento_pago: bool = False,
        modalidad: str = ModalidadCobro.CUENTA_CORRIENTE,
        fecha_op: date | None = None,
        nro_op: str = "",
        archivo: SimpleUploadedFile | None = None,
        obs: str = "",
    ) -> SolicitudFacturacion:
        datos: dict[str, Any] = {
            "presento_comprobante_pago": "True" if presento_pago else "False",
            "nombre_solicitante": nombre_sol,
            "cuit_receptor": cuit_rec,
            "nombre_receptor": receptor,
            "condicion_iva": iva,
            "email_envio_factura": email_envio,
            "detalle_factura": detalle,
            "importe_factura": importe,
            "producto_servicio": producto,
            "centro_costo": centro,
            "modalidad_cobro": modalidad,
            "observaciones": obs,
        }
        if presento_pago and fecha_op is not None:
            datos["fecha_operacion_declarada"] = fecha_op.isoformat()
            datos["numero_operacion_declarado"] = nro_op
            datos["importe_operacion_declarado"] = importe
        return presentar_solicitud_facturacion(
            actor=actor,
            datos=datos,
            token_presentacion=emitir_token(actor),
            archivo_comprobante=archivo,
        )

    # ------------------------------------------------------------------
    # Fase A: presentar las 12 solicitudes internas ANTES de registrar
    # facturas abiertas sin cobro (evita bloqueos si hay mora activa).
    # ------------------------------------------------------------------
    # F1: PRESENTADA sin comprobante inicial (lista para Xubio / manual)
    f1 = _presentar(
        actor_sol,
        sol_nombre,
        cuits_rec[0],
        "Alimentos del Litoral Sintético S.A.",
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        "cuentas.litoral@example.test",
        "Análisis fisicoquímico de muestras de agua industrial (lote sintético)",
        "120000.00",
        ProductoServicio.GISTAQ_ANALISIS_AGUA,
        "GISTAQ",
        obs="Requiere envío de factura electrónica por correo al área contable.",
    )

    # F2: PRESENTADA con comprobante inicial declarado + cobro PENDIENTE automático (#284)
    f2 = _presentar(
        actor_carlos,
        user_carlos.cuenta_local.nombre_completo,
        cuits_rec[1],
        "Industrias Químicas del Chaco S.R.L.",
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        "pagos.quimicas@example.test",
        "Ensayo de control de calidad de materia prima — Lab Química",
        "95000.00",
        ProductoServicio.ANALISIS,
        "LAB_QUIMICA",
        presento_pago=True,
        modalidad=ModalidadCobro.BNA_COMUN,
        fecha_op=fechas["f2"],
        nro_op="BNA-DEMO-2026-0002",
        archivo=generar_pdf_sintetico(
            nombre_archivo="cobro_inicial_f2.pdf",
            tipo_comprobante="Comprobante de Cobro",
            numero_ficticio="BNA-DEMO-2026-0002",
            fecha_ficticia=fechas["f2"],
            emisor="Industrias Químicas del Chaco S.R.L.",
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Transferencia adelantada ensayo de laboratorio",
            importe=Decimal("95000.00"),
        ),
    )

    # F3: OBSERVADA con motivo claro
    f3 = _presentar(
        actor_sol,
        sol_nombre,
        cuits_rec[2],
        "Cooperativa de Servicios Técnicos NEA Ltda.",
        CondicionIVA.IVA_SUJETO_EXENTO,
        "administracion.coopnea@example.test",
        "Dictado de curso intensivo de seguridad industrial",
        "78000.00",
        ProductoServicio.CAPACITACION_CONVENIO,
        "CAPACITACION",
    )

    # F4: PRESENTADA facturada pendiente de cobro (envío PLATAFORMA_EMAIL + ConfirmacionRecepcion)
    f4 = _presentar(
        actor_sol,
        sol_nombre,
        cuits_rec[3],
        "Establecimiento Agroindustrial Norte S.A.",
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        "facturas.agro@example.test",
        "Determinación de parámetros fisicoquímicos de carbón vegetal — GISTAQ",
        "185000.00",
        ProductoServicio.GISTAQ_ANALISIS_CARBON,
        "GISTAQ",
    )

    # F5: PRESENTADA facturada pendiente de cobro (envío EXTERNO_DECLARADO)
    f5 = _presentar(
        actor_laura,
        user_laura.cuenta_local.nombre_completo,
        cuits_rec[4],
        "Bioprocesos del Litoral S.R.L.",
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        "contabilidad.bioprocesos@example.test",
        "Asistencia técnica en cultivos microbiológicos — Biotec",
        "142000.00",
        ProductoServicio.CONSULTORIA_Y_SERVICIOS,
        "BIOTEC",
    )

    # F6: PRESENTADA facturada pendiente de cobro (Factura + ND + NC + cobro parcial verificado)
    f6 = _presentar(
        actor_sofia,
        user_sofia.cuenta_local.nombre_completo,
        cuits_rec[5],
        "Constructora Regional Sintética S.A.",
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        "tesoreria.constructora@example.test",
        "Auditoría técnica de instalaciones eléctricas — Servicios a Terceros",
        "220000.00",
        ProductoServicio.SERVICIOS_AUDITORIAS,
        "STERCEROS",
    )

    # F7: PRESENTADA cobrada lista para cerrar (solicitante principal)
    f7 = _presentar(
        actor_sol,
        sol_nombre,
        cuits_rec[6],
        "Tecnología y Redes del Nordeste S.R.L.",
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        "pagos.redes@example.test",
        "Capacitación corporativa Academia CISCO CCNA módulo 1",
        "160000.00",
        ProductoServicio.CURSOS_CISCO,
        "CISCO",
    )

    # F8: PRESENTADA cobrada lista para cerrar (solicitante secundaria)
    f8 = _presentar(
        actor_valentina,
        user_valentina.cuenta_local.nombre_completo,
        cuits_rec[7],
        "Fundación Educación Regional Sintética",
        CondicionIVA.IVA_SUJETO_EXENTO,
        "administracion.fundacion@example.test",
        "Diplomatura universitaria en gestión de proyectos — SEU",
        "110000.00",
        ProductoServicio.CURSOS_CAPACITACION_PRESENCIAL,
        "SEU",
    )

    # F9: CERRADA completa (solicitante principal)
    f9 = _presentar(
        actor_sol,
        sol_nombre,
        cuits_rec[8],
        "Energía y Desarrollo Industrial S.A.",
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        "proveedores.energia@example.test",
        "Transferencia tecnológica por convenio específico UVT",
        "310000.00",
        ProductoServicio.PROYECTO_UVT,
        "UVT",
    )

    # F10: CERRADA completa (solicitante secundario)
    f10 = _presentar(
        actor_diego,
        user_diego.cuenta_local.nombre_completo,
        cuits_rec[9],
        "Consorcio Parque Industrial Sintético",
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        "tesoreria.parque@example.test",
        "Asesoramiento y mediciones de puesta a tierra — Mantenimiento",
        "245000.00",
        ProductoServicio.TRABAJOS_MANTENIMIENTO,
        "MANTENIMIENTO",
    )

    # F11: CERRADA con saldo pendiente y cobro posterior post-cierre (#285)
    f11 = _presentar(
        actor_carlos,
        user_carlos.cuenta_local.nombre_completo,
        cuits_rec[10],
        "Logística y Puertos del Paraná S.A.",
        CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
        "cuentas.parana@example.test",
        "Desarrollo de tablero de indicadores operativos — Gestión Tecnológica",
        "200000.00",
        ProductoServicio.CONSULTORIA_Y_SERVICIOS,
        "GESTION_TECNOLOGICA",
    )

    # F12: ANULADA con motivo
    f12 = _presentar(
        actor_laura,
        user_laura.cuenta_local.nombre_completo,
        cuits_rec[11],
        "Estudio Ambiental Sintético S.R.L.",
        CondicionIVA.RESPONSABLE_MONOTRIBUTO,
        "admin.ambiental@example.test",
        "Arancel de seminario de posgrado (solicitud reemplazada)",
        "64000.00",
        ProductoServicio.CURSOS_CAPACITACION_VIRTUAL,
        "POSGRADO",
    )

    # ------------------------------------------------------------------
    # Fase B: 2 solicitudes de Evento público externo (evento:<uuid>)
    # ------------------------------------------------------------------
    categorias = {cat.nombre: cat for cat in evento_activo.categorias_importe.all()}

    # F13: Evento público PRESENTADA con comprobante de pago + EnlaceSeguimientoEvento activo
    f13, _ = presentar_solicitud_evento_publico(
        evento=evento_activo,
        datos={
            "correo_solicitante": "participante.profesional@example.test",
            "mismo_correo_factura": True,
            "email_envio_factura": "participante.profesional@example.test",
            "nombre_solicitante": "Ing. Esteban Ramírez",
            "cuit_receptor": cuits_rec[12],
            "nombre_receptor": "Consultora Estructural Sintética S.R.L.",
            "condicion_iva": CondicionIVA.IVA_RESPONSABLE_INSCRIPTO,
            "categoria_importe": str(categorias["Profesional externo"].pk),
            "detalle_factura": "Asistencia jornada completa y talleres prácticos",
            "observaciones": "Inscripción registrada desde el enlace público del evento.",
            "presento_comprobante_pago": "True",
            "modalidad_cobro": ModalidadCobro.MERCADO_PAGO,
            "fecha_operacion_declarada": fechas["f13"].isoformat(),
            "numero_operacion_declarado": "MP-DEMO-2026-0013",
            "importe_operacion_declarado": "45000.00",
        },
        token_presentacion=emitir_token_publico(evento_activo.pk),
        archivo_comprobante=generar_pdf_sintetico(
            nombre_archivo="cobro_evento_f13.pdf",
            tipo_comprobante="Comprobante de Cobro",
            numero_ficticio="MP-DEMO-2026-0013",
            fecha_ficticia=fechas["f13"],
            emisor="Ing. Esteban Ramírez",
            receptor="Asociación Cooperadora UTN FRRe",
            concepto="Inscripción Jornadas Ingeniería — Profesional externo",
            importe=Decimal("45000.00"),
        ),
    )

    # F14: Evento público OBSERVADA con EnlaceSeguimientoEvento activo
    f14, _ = presentar_solicitud_evento_publico(
        evento=evento_activo,
        datos={
            "correo_solicitante": "participante.docente@example.test",
            "mismo_correo_factura": True,
            "email_envio_factura": "participante.docente@example.test",
            "nombre_solicitante": "Prof. Mariana Pereyra",
            "cuit_receptor": cuits_rec[13],
            "nombre_receptor": "Instituto Técnico Regional Sintético",
            "condicion_iva": CondicionIVA.IVA_SUJETO_EXENTO,
            "categoria_importe": str(categorias["Docente"].pk),
            "detalle_factura": "Participación docente en comisión de trabajo",
            "observaciones": "",
            "presento_comprobante_pago": "False",
        },
        token_presentacion=emitir_token_publico(evento_activo.pk),
    )

    # Ajustar fecha_presentacion mientras todas siguen abiertas (antes de cerrar/anular)
    mapa_fechas = (
        (f1, fechas["f1"], 9, 30),
        (f2, fechas["f2"], 10, 15),
        (f3, fechas["f3"], 11, 0),
        (f4, fechas["f4"], 10, 20),
        (f5, fechas["f5"], 11, 30),
        (f6, fechas["f6"], 9, 45),
        (f7, fechas["f7"], 14, 15),
        (f8, fechas["f8"], 15, 20),
        (f9, fechas["f9"], 10, 0),
        (f10, fechas["f10"], 11, 10),
        (f11, fechas["f11"], 9, 50),
        (f12, fechas["f12"], 16, 0),
        (f13, fechas["f13"], 12, 30),
        (f14, fechas["f14"], 13, 15),
    )
    for sol, fecha, hora, minuto in mapa_fechas:
        SolicitudFacturacion.objects.filter(pk=sol.pk).update(
            fecha_presentacion=_datetime_local(fecha, hora, minuto)
        )
        sol.refresh_from_db()

    # ------------------------------------------------------------------
    # Fase C: observaciones, comprobantes, envíos, cobros, cierres y anulación
    # ------------------------------------------------------------------
    observar_solicitud_facturacion(
        actor=actor_op,
        numero_publico=f3.pk,
        motivo=(
            "Confirmar si la razón social corresponde a IVA Exento y adjuntar orden de servicio "
            "para completar el detalle de la factura."
        ),
        version_esperada=f3.version_concurrencia,
    )

    observar_solicitud_facturacion(
        actor=actor_op,
        numero_publico=f14.pk,
        motivo=(
            "Revisá la razón social declarada en el formulario del evento y confirmá el correo "
            "institucional para el envío de la factura."
        ),
        version_esperada=f14.version_concurrencia,
    )

    def _registrar_factura(
        sol: SolicitudFacturacion,
        *,
        numero: int,
        fecha_emision: date,
        importe: Decimal,
        enviado_externo: bool = False,
        fecha_envio: date | None = None,
    ) -> ComprobanteExterno:
        datos_comp: dict[str, Any] = {
            "tipo": ComprobanteExterno.Tipo.FACTURA,
            "cuit_emisor": cuit_cooperadora,
            "letra": "C",
            "punto_venta": "1",
            "numero": str(numero),
            "fecha_emision": fecha_emision.isoformat(),
            "importe": format(importe, ".2f"),
            "procedencia": "EXTERNO_XUBIO",
            "aceptar_respaldo": True,
        }
        if enviado_externo and fecha_envio is not None:
            datos_comp["enviado"] = True
            datos_comp["destinatario"] = sol.email_envio_factura
            datos_comp["fecha_envio"] = fecha_envio.isoformat()
        return registrar_comprobante(
            actor=actor_op,
            numero_publico=sol.pk,
            datos=datos_comp,
            archivo_pdf=generar_pdf_sintetico(
                nombre_archivo=f"factura_c_00001_{numero:08d}.pdf",
                tipo_comprobante="Factura Emitida (Xubio)",
                numero_ficticio=f"C 00001-{numero:08d}",
                fecha_ficticia=fecha_emision,
                emisor=f"Asociación Cooperadora UTN FRRe (CUIT {cuit_cooperadora})",
                receptor=sol.nombre_receptor,
                concepto=sol.detalle_factura,
                importe=importe,
            ),
        )

    def _registrar_cobro_confirmado(
        sol: SolicitudFacturacion,
        *,
        medio: str,
        nro_op: str,
        fecha_op: date,
        importe: Decimal,
        nombre_pdf: str,
    ) -> CobroExterno:
        return registrar_cobro(
            actor=actor_op,
            numero=sol.pk,
            datos={
                "medio": medio,
                "numero_operacion": nro_op,
                "fecha_operacion": fecha_op.isoformat(),
                "importe": format(importe, ".2f"),
                "confirmar_al_registrar": True,
            },
            archivo=generar_pdf_sintetico(
                nombre_archivo=nombre_pdf,
                tipo_comprobante="Comprobante de Cobro",
                numero_ficticio=nro_op,
                fecha_ficticia=fecha_op,
                emisor=sol.nombre_receptor,
                receptor="Asociación Cooperadora UTN FRRe",
                concepto=f"Cobro acreditado solicitud #{sol.pk}",
                importe=importe,
            ),
        )

    # F4: Factura + envío PLATAFORMA_EMAIL en memoria + ConfirmacionRecepcion del solicitante
    fecha_emision_f4 = min(hoy, fechas["f4"] + timedelta(days=2))
    comp_f4 = _registrar_factura(
        f4, numero=32804, fecha_emision=fecha_emision_f4, importe=Decimal("185000.00")
    )
    # Habilitar AVISOS_EMAIL_ENABLED sólo dentro de este bloque con backend en memoria (locmem)
    with override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        AVISOS_EMAIL_ENABLED=True,
    ):
        envio_f4 = enviar_comprobante_por_correo(
            actor=actor_op,
            numero=f4.pk,
            comprobante_id=comp_f4.pk,
            destinatario=f4.email_envio_factura,
            nota_adicional="Se adjunta comprobante electrónico en formato PDF (demo sintética).",
        )
    confirmar_recepcion(actor=actor_sol, numero=f4.pk, envio_id=envio_f4.pk)

    # F5: Factura + envío EXTERNO_DECLARADO
    fecha_emision_f5 = min(hoy, fechas["f5"] + timedelta(days=2))
    _registrar_factura(
        f5,
        numero=32805,
        fecha_emision=fecha_emision_f5,
        importe=Decimal("142000.00"),
        enviado_externo=True,
        fecha_envio=min(hoy, fecha_emision_f5 + timedelta(days=1)),
    )

    # F6: Factura + Nota de débito + Nota de crédito + cobro parcial verificado
    fecha_emision_f6 = min(hoy, fechas["f6"] + timedelta(days=2))
    _registrar_factura(
        f6, numero=32806, fecha_emision=fecha_emision_f6, importe=Decimal("220000.00")
    )
    registrar_comprobante(
        actor=actor_op,
        numero_publico=f6.pk,
        datos={
            "tipo": ComprobanteExterno.Tipo.DEBITO,
            "cuit_emisor": cuit_cooperadora,
            "letra": "C",
            "punto_venta": "1",
            "numero": "32807",
            "fecha_emision": min(hoy, fecha_emision_f6 + timedelta(days=3)).isoformat(),
            "importe": "25000.00",
            "procedencia": "EXTERNO_XUBIO",
            "aceptar_respaldo": True,
        },
        archivo_pdf=generar_pdf_sintetico(
            nombre_archivo="nota_debito_c_00001_00032807.pdf",
            tipo_comprobante="Nota de Débito (Xubio)",
            numero_ficticio="ND C 00001-00032807",
            fecha_ficticia=min(hoy, fecha_emision_f6 + timedelta(days=3)),
            emisor=f"Asociación Cooperadora UTN FRRe (CUIT {cuit_cooperadora})",
            receptor=f6.nombre_receptor,
            concepto="Ajuste por horas adicionales de medición en planta",
            importe=Decimal("25000.00"),
        ),
    )
    registrar_comprobante(
        actor=actor_op,
        numero_publico=f6.pk,
        datos={
            "tipo": ComprobanteExterno.Tipo.CREDITO,
            "cuit_emisor": cuit_cooperadora,
            "letra": "C",
            "punto_venta": "1",
            "numero": "32808",
            "fecha_emision": min(hoy, fecha_emision_f6 + timedelta(days=5)).isoformat(),
            "importe": "15000.00",
            "procedencia": "EXTERNO_XUBIO",
            "aceptar_respaldo": True,
        },
        archivo_pdf=generar_pdf_sintetico(
            nombre_archivo="nota_credito_c_00001_00032808.pdf",
            tipo_comprobante="Nota de Crédito (Xubio)",
            numero_ficticio="NC C 00001-00032808",
            fecha_ficticia=min(hoy, fecha_emision_f6 + timedelta(days=5)),
            emisor=f"Asociación Cooperadora UTN FRRe (CUIT {cuit_cooperadora})",
            receptor=f6.nombre_receptor,
            concepto="Bonificación comercial acordada por convenio",
            importe=Decimal("15000.00"),
        ),
    )
    _registrar_cobro_confirmado(
        f6,
        medio=ModalidadCobro.BNA_COMUN,
        nro_op="BNA-DEMO-2026-0006",
        fecha_op=min(hoy, fecha_emision_f6 + timedelta(days=8)),
        importe=Decimal("100000.00"),
        nombre_pdf="cobro_parcial_f6.pdf",
    )

    # F7 y F8: Cobradas listas para cerrar
    for sol_cob, num_comp, f_base, medio, nro_op, nom_pdf in (
        (f7, 32809, fechas["f7"], ModalidadCobro.BNA_UVT, "UVT-DEMO-2026-0007", "cobro_f7.pdf"),
        (f8, 32810, fechas["f8"], ModalidadCobro.NBCH, "NBCH-DEMO-2026-0008", "cobro_f8.pdf"),
    ):
        f_emi = min(hoy, f_base + timedelta(days=2))
        _registrar_factura(
            sol_cob, numero=num_comp, fecha_emision=f_emi, importe=sol_cob.importe_factura
        )
        _registrar_cobro_confirmado(
            sol_cob,
            medio=medio,
            nro_op=nro_op,
            fecha_op=min(hoy, f_emi + timedelta(days=4)),
            importe=sol_cob.importe_factura,
            nombre_pdf=nom_pdf,
        )

    # F9 y F10: Cerradas completas
    for sol_cer, num_comp, f_base, medio, nro_op, nom_pdf in (
        (f9, 32811, fechas["f9"], ModalidadCobro.BNA_UVT, "UVT-DEMO-2026-0009", "cobro_f9.pdf"),
        (
            f10,
            32812,
            fechas["f10"],
            ModalidadCobro.BNA_COMUN,
            "BNA-DEMO-2026-0010",
            "cobro_f10.pdf",
        ),
    ):
        f_emi = min(hoy, f_base + timedelta(days=2))
        _registrar_factura(
            sol_cer, numero=num_comp, fecha_emision=f_emi, importe=sol_cer.importe_factura
        )
        _registrar_cobro_confirmado(
            sol_cer,
            medio=medio,
            nro_op=nro_op,
            fecha_op=min(hoy, f_emi + timedelta(days=5)),
            importe=sol_cer.importe_factura,
            nombre_pdf=nom_pdf,
        )
        sol_cer.refresh_from_db()
        diag = diagnostico_facturacion(sol_cer)
        resolver_tramite(
            actor=actor_op,
            numero=sol_cer.pk,
            accion="cerrar",
            revision_esperada=diag["revision"],
            motivo="Facturación y cobranza conciliadas en su totalidad.",
        )

    # F11: Cerrada con saldo pendiente y cobro posterior post-cierre (#285)
    f_emi_11 = min(hoy, fechas["f11"] + timedelta(days=2))
    _registrar_factura(f11, numero=32813, fecha_emision=f_emi_11, importe=Decimal("200000.00"))
    _registrar_cobro_confirmado(
        f11,
        medio=ModalidadCobro.BNA_COMUN,
        nro_op="BNA-DEMO-2026-0011A",
        fecha_op=min(hoy, f_emi_11 + timedelta(days=4)),
        importe=Decimal("120000.00"),
        nombre_pdf="cobro_inicial_f11.pdf",
    )
    f11.refresh_from_db()
    diag_f11 = diagnostico_facturacion(f11)
    if not diag_f11["cierre_con_saldo_pendiente"]:
        raise RuntimeError("La solicitud F11 debe quedar elegible para cierre con saldo pendiente.")
    resolver_tramite(
        actor=actor_op,
        numero=f11.pk,
        accion="cerrar",
        revision_esperada=diag_f11["revision"],
        motivo="Cierre administrativo con saldo acordado a cobrar en cuota posterior.",
    )
    # Cobro posterior registrado y confirmado tras el cierre (#285)
    _registrar_cobro_confirmado(
        f11,
        medio=ModalidadCobro.BNA_COMUN,
        nro_op="BNA-DEMO-2026-0011B",
        fecha_op=min(hoy, f_emi_11 + timedelta(days=25)),
        importe=Decimal("80000.00"),
        nombre_pdf="cobro_post_cierre_f11.pdf",
    )

    # F12: Anulada con motivo
    f12.refresh_from_db()
    diag_f12 = diagnostico_facturacion(f12)
    resolver_tramite(
        actor=actor_op,
        numero=f12.pk,
        accion="anular",
        revision_esperada=diag_f12["revision"],
        motivo="Anulada a pedido del área por cambio de CUIT del receptor antes de facturar.",
    )

    return {
        "facturacion_creadas": SolicitudFacturacion.objects.operativas().count(),
        "facturacion_comprobantes": ComprobanteExterno.objects.count(),
        "facturacion_cobros": CobroExterno.objects.count(),
        "facturacion_envios": EnvioComprobante.objects.count(),
        "facturacion_confirmaciones": ConfirmacionRecepcion.objects.count(),
        "facturacion_enlaces_eventos": EnlaceSeguimientoEvento.objects.count(),
    }


def _poblar_historicos_e_ipc(
    *,
    hoy: date,
    admin_user: Any,
    solicitante_email: str,
    correos_secundarios: Sequence[str],
) -> tuple[int, int, int]:
    """Importa lotes históricos 2024–2025 (Gastos y Facturación) y serie mensual IPC completa."""
    correos_ciclo = [
        solicitante_email,
        *correos_secundarios,
    ]

    # 1. Lote histórico activo de Gastos (2024–2025, 24 filas: 22 con correo, 2 sin correo)
    centros_hist = (
        "GISTAQ",
        "Lab Química",
        "Biblioteca",
        "Mantenimiento",
        "CISCO",
        "Lab Física",
        "UTD",
        "SEU",
        "CINAPTIC",
        "UVT",
        "Biotec",
        "Posgrado",
    )
    conceptos_hist = (
        "Insumos de laboratorio y reactivos analíticos",
        "Mantenimiento preventivo de equipamiento",
        "Bibliografía técnica y suscripciones",
        "Materiales eléctricos y luminarias",
        "Licencias y repuestos informáticos",
        "Calibración de instrumentos de medición",
        "Impresiones y material didáctico",
        "Mobiliario y acondicionamiento de aulas",
    )
    buf_gastos = io.StringIO()
    writer_g = csv.writer(buf_gastos, delimiter=";")
    writer_g.writerow(["Fecha", "Importe", "Centro de costo", "Concepto", "Estado", "Correo"])

    idx = 0
    for anio in (2024, 2025):
        for mes in range(1, 13):
            dia = 18 if (anio == 2025 and mes == 12) else 10 + (idx % 12)
            fecha_fila = date(anio, mes, dia)
            base_monto = Decimal("55000.00") + Decimal(idx * 4250) + (
                Decimal("22000.00") if anio == 2025 else Decimal("0.00")
            )
            centro = centros_hist[idx % len(centros_hist)]
            concepto = f"{conceptos_hist[idx % len(conceptos_hist)]} ({mes:02d}/{anio})"
            # Dejar exactamente 2 registros sin correo para visibilizar la métrica en #317
            correo = "" if idx in (7, 19) else correos_ciclo[idx % len(correos_ciclo)]
            writer_g.writerow(
                [
                    fecha_fila.isoformat(),
                    format(base_monto, ".2f"),
                    centro,
                    concepto,
                    "Pagado",
                    correo,
                ]
            )
            idx += 1

    archivo_gastos = SimpleUploadedFile(
        "historico_gastos_sintetico_2024_2025.csv",
        buf_gastos.getvalue().encode("utf-8"),
        content_type="text/csv",
    )
    plan_gastos = historicos_gastos.analizar_archivo(archivo_gastos)
    lote_gastos = historicos_gastos.confirmar_lote(plan_gastos, admin_user)

    # 2. Lote histórico activo de Facturación (2024–2025, 18 registros)
    buf_fac = io.StringIO()
    writer_f = csv.writer(buf_fac, delimiter=";")
    writer_f.writerow(list(historicos_facturacion.ENCABEZADOS.values()))

    centros_fac = (
        "GISTAQ",
        "LAB_QUIMICA",
        "CAPACITACION",
        "CISCO",
        "SEU",
        "UVT",
        "STERCEROS",
        "MANTENIMIENTO",
        "BIOTEC",
    )
    fechas_fac_hist = (
        date(2024, 2, 12),
        date(2024, 3, 18),
        date(2024, 4, 22),
        date(2024, 5, 14),
        date(2024, 6, 19),
        date(2024, 8, 15),
        date(2024, 9, 20),
        date(2024, 10, 17),
        date(2024, 11, 21),
        date(2025, 1, 24),
        date(2025, 2, 19),
        date(2025, 4, 11),
        date(2025, 5, 23),
        date(2025, 6, 18),
        date(2025, 7, 16),
        date(2025, 9, 12),
        date(2025, 10, 21),
        date(2025, 11, 26),
    )
    for pos, fecha_f in enumerate(fechas_fac_hist):
        importe_f = Decimal("80000.00") + Decimal(pos * 9500)
        correo_f = "" if pos in (5, 14) else correos_ciclo[pos % len(correos_ciclo)]
        cuit_f = construir_cuit_valido("30", f"71770{pos + 1:03d}")
        writer_f.writerow(
            [
                f"{fecha_f.isoformat()} 10:00:00",
                correo_f,
                "No",
                f"Solicitante Histórico {pos + 1}",
                cuit_f,
                f"Empresa Cliente Histórica {pos + 1} S.A.",
                "IVA Responsable Inscripto",
                f"facturacion.cliente{pos + 1}@example.test",
                f"Servicio técnico histórico #{pos + 1} ({fecha_f:%m/%Y})",
                format(importe_f, ".2f"),
                "Servicios técnicos",
                centros_fac[pos % len(centros_fac)],
                "Cuenta corriente",
                "Registro histórico sintético",
                "",
                "",
                "",
            ]
        )

    archivo_fac = SimpleUploadedFile(
        "historico_facturacion_sintetico_2024_2025.csv",
        buf_fac.getvalue().encode("utf-8"),
        content_type="text/csv",
    )
    plan_fac = historicos_facturacion.analizar_archivo(archivo_fac)
    lote_fac = historicos_facturacion.confirmar_lote(plan_fac, admin_user)

    # 3. Serie mensual de IPC completa desde 2024-01 hasta el mes actual (hoy.year, hoy.month)
    # para que /gestion/reportes/historicos/ abra siempre en Pesos constantes (IPC) sin fallback.
    variaciones_base = (
        Decimal("3.80"),
        Decimal("3.40"),
        Decimal("3.10"),
        Decimal("2.90"),
        Decimal("2.70"),
        Decimal("2.50"),
        Decimal("2.40"),
        Decimal("2.30"),
        Decimal("2.20"),
        Decimal("2.10"),
        Decimal("2.00"),
        Decimal("1.90"),
    )
    buf_ipc = io.StringIO()
    writer_ipc = csv.writer(buf_ipc, delimiter=";")
    writer_ipc.writerow(["periodo", "indice_nivel", "variacion_mensual_pct"])

    nivel = Decimal("1000.0000")
    anio_cur, mes_cur = 2024, 1
    paso = 0
    while (anio_cur, mes_cur) <= (hoy.year, hoy.month):
        if paso == 0:
            var_pct = Decimal("4.0000")
        else:
            var_pct = variaciones_base[paso % len(variaciones_base)]
            nivel = (nivel * (Decimal("1") + var_pct / Decimal("100"))).quantize(
                Decimal("0.0001")
            )
        writer_ipc.writerow([f"{anio_cur:04d}-{mes_cur:02d}", f"{nivel:.4f}", f"{var_pct:.4f}"])
        if mes_cur == 12:
            anio_cur += 1
            mes_cur = 1
        else:
            mes_cur += 1
        paso += 1

    archivo_ipc = SimpleUploadedFile(
        "serie_ipc_sintetica.csv",
        buf_ipc.getvalue().encode("utf-8"),
        content_type="text/csv",
    )
    registros_ipc = leer_serie_ipc(
        archivo_ipc, fuente="Serie IPC sintética de demostración"
    )
    guardar_serie_ipc(registros_ipc, admin_user)

    return (
        lote_gastos.filas_importadas,
        lote_fac.filas_importadas,
        IndiceIPCMensual.objects.count(),
    )


def _marcar_avisos_mixtos(user: Any) -> tuple[int, int]:
    """Marca la mitad más antigua de los avisos como leída y deja el resto sin leer."""
    avisos = list(Aviso.objects.filter(destinatario=user).order_by("creada_en", "pk"))
    if not avisos:
        return 0, 0
    cantidad_leidos = max(1, len(avisos) // 2) if len(avisos) >= 2 else 0
    if cantidad_leidos:
        ids_leidos = [aviso.pk for aviso in avisos[:cantidad_leidos]]
        Aviso.objects.filter(pk__in=ids_leidos).update(
            leida_en=timezone.now() - timedelta(hours=3)
        )
    leidos = Aviso.objects.filter(destinatario=user, leida_en__isnull=False).count()
    no_leidos = Aviso.objects.filter(destinatario=user, leida_en__isnull=True).count()
    return leidos, no_leidos


def poblar_demo_sintetica(opciones: OpcionesPoblamientoDemo) -> ResumenPoblamientoDemo:
    """Orquesta validaciones, cuentas, limpieza opcional y poblamiento completo sin SMTP real."""
    proveedor_documental, password_local = _validar_guardas(opciones)

    # Resolver/validar cuentas ANTES de una eventual limpieza transaccional
    cuentas = _resolver_cuentas_principales(opciones, password_local)
    secundarias, sec_creadas, sec_existentes = _asegurar_cuentas_secundarias()

    archivos_eliminados = 0
    if opciones.limpiar_datos_demo:
        archivos_eliminados = limpiar_datos_transaccionales_demo()
    elif (
        SolicitudGasto.objects.exists()
        or SolicitudFacturacion.objects.exists()
        or EventoPublicoFacturacion.objects.exists()
        or LoteImportacionHistorica.objects.exists()
    ):
        raise CommandError(
            "La base ya contiene datos transaccionales. Ejecutá con --limpiar-datos-demo para "
            "reiniciar los datos de demostración preservando cuentas y configuración."
        )

    admin_user = cuentas["admin"].user
    operario_user = cuentas["operario"].user
    solicitante_user = cuentas["solicitante"].user
    actor_op = actor_para_usuario(operario_user)
    actor_sol = actor_para_usuario(solicitante_user)
    if actor_op is None or actor_sol is None:
        raise CommandError("No se pudieron construir los actores de Operario o Solicitante.")

    hoy = timezone.localdate()

    # Toda la fase de poblamiento corre con backend de correo en memoria y avisos SMTP apagados.
    with override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        AVISOS_EMAIL_ENABLED=False,
    ):
        (
            cc_creados,
            cc_existentes,
            proveedores,
            prov_creados,
            prov_existentes,
            datos_bancarios_creados,
        ) = _poblar_catalogos_y_bancarios(solicitante_user)

        metricas_gastos = _poblar_gastos(
            hoy=hoy,
            actor_op=actor_op,
            actor_sol=actor_sol,
            solicitante_user=solicitante_user,
            secundarias=secundarias,
            proveedores=proveedores,
            proveedor_documental=proveedor_documental,
        )

        evento_activo, _, _ = _crear_eventos_publicos(hoy=hoy, actor_op=actor_op)

        metricas_facturacion = _poblar_facturacion(
            hoy=hoy,
            actor_op=actor_op,
            actor_sol=actor_sol,
            solicitante_user=solicitante_user,
            secundarias=secundarias,
            evento_activo=evento_activo,
        )

        solicitante_email = (
            cuentas["solicitante"].cuenta.email.strip().casefold()
            or normalizar_correo(solicitante_user.email)
        )
        correos_sec = [
            normalizar_correo(u.cuenta_local.email) for u, _ in secundarias
        ]
        hist_gastos, hist_facturacion, ipc_meses = _poblar_historicos_e_ipc(
            hoy=hoy,
            admin_user=admin_user,
            solicitante_email=solicitante_email,
            correos_secundarios=correos_sec,
        )

        op_leidos, op_no_leidos = _marcar_avisos_mixtos(operario_user)
        sol_leidos, sol_no_leidos = _marcar_avisos_mixtos(solicitante_user)

    intenciones_pendientes = IntencionCorreo.objects.count()
    return ResumenPoblamientoDemo(
        cuentas_principales=cuentas,
        secundarias_creadas=sec_creadas,
        secundarias_existentes=sec_existentes,
        archivos_eliminados=archivos_eliminados,
        centros_costo_creados=cc_creados,
        centros_costo_existentes=cc_existentes,
        proveedores_creados=prov_creados,
        proveedores_existentes=prov_existentes,
        datos_bancarios_creados=datos_bancarios_creados,
        gastos_creados=metricas_gastos["gastos_creados"],
        gastos_pagados=metricas_gastos["gastos_pagados"],
        gastos_cerrados=metricas_gastos["gastos_cerrados"],
        gastos_subsanaciones=metricas_gastos["gastos_subsanaciones"],
        gastos_recordatorios_manuales=metricas_gastos["gastos_recordatorios_manuales"],
        facturacion_creadas=metricas_facturacion["facturacion_creadas"],
        facturacion_comprobantes=metricas_facturacion["facturacion_comprobantes"],
        facturacion_cobros=metricas_facturacion["facturacion_cobros"],
        facturacion_envios=metricas_facturacion["facturacion_envios"],
        facturacion_confirmaciones=metricas_facturacion["facturacion_confirmaciones"],
        facturacion_enlaces_eventos=metricas_facturacion["facturacion_enlaces_eventos"],
        eventos_creados=EventoPublicoFacturacion.objects.count(),
        historico_gastos_registros=RegistroGastoHistorico.objects.count()
        if hist_gastos
        else 0,
        historico_facturacion_registros=RegistroFacturacionHistorica.objects.count()
        if hist_facturacion
        else 0,
        ipc_meses=ipc_meses,
        documentos_totales=Documento.objects.count(),
        avisos_operario_leidos=op_leidos,
        avisos_operario_no_leidos=op_no_leidos,
        avisos_solicitante_leidos=sol_leidos,
        avisos_solicitante_no_leidos=sol_no_leidos,
        intenciones_correo_pendientes=intenciones_pendientes,
    )
