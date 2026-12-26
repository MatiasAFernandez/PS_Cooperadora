"""Pruebas integrales de Issue #328: comando poblar_demo_sintetica en PostgreSQL 17."""

from __future__ import annotations

import io
import smtplib
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from avisos.models import Aviso, IntencionCorreo, PreferenciaAviso, TipoAviso
from documentos.models import Documento
from facturacion.models import (
    ComprobanteExterno,
    ConfiguracionMoraFacturacion,
    ConfirmacionRecepcion,
    EnlaceSeguimientoEvento,
    EnvioComprobante,
    EstadoEventoPublico,
    EstadoSolicitudFacturacion,
    EventoPublicoFacturacion,
    SolicitudFacturacion,
)
from facturacion.models_historicos import RegistroFacturacionHistorica
from facturacion.seguimiento import diagnostico as diagnostico_facturacion
from facturacion.validation import validar_cuit
from gastos.cierre import evaluar_requisitos_cierre
from gastos.deuda_documental import obtener_deuda_documental_por_titular
from gastos.models import (
    CentroCosto,
    CierreGasto,
    ConfiguracionMoraGastos,
    ConfiguracionPlazosRendicionGastos,
    EstadoSolicitud,
    PagoExterno,
    ParametroOperativo,
    ProveedorFrecuente,
    RecordatorioManualGasto,
    RevisionDatosTransferencia,
    SolicitudGasto,
    SubsanacionGasto,
    TipoFlujoGasto,
)
from gastos.models_historicos import (
    IndiceIPCMensual,
    LoteImportacionHistorica,
    RegistroGastoHistorico,
)
from gastos.reportes_historicos import contexto_reporte_historico
from gestion.demo_sintetica import (
    CUENTAS_SECUNDARIAS_SINTETICAS,
    PERFILES_POR_ROL,
    validar_cbu_22,
)
from gestion.models import ConfiguracionFormulario
from identidad.datos_bancarios import guardar_datos_bancarios_personales
from identidad.models import CuentaLocal, DatosBancariosPersonales
from tests.soporte_identidad import activar_identidad_local

pytestmark = pytest.mark.django_db(transaction=True)

CLAVE_LOCAL_PRUEBA = "ClaveDemoSintetica328!"
PROVEEDOR_C01 = "documentos.c01.ProveedorDocumentalGastos"


def _preparar_entorno(settings, tmp_path: Path) -> Path:
    activar_identidad_local(settings)
    settings.DEBUG = True
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = PROVEEDOR_C01
    raiz = tmp_path / "storage_demo_328"
    raiz.mkdir(parents=True, exist_ok=True)
    settings.DOCUMENT_STORAGE_ROOT = raiz
    settings.DOCUMENT_STORAGE_BACKEND = "filesystem"
    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    settings.AVISOS_EMAIL_ENABLED = True
    return raiz


def _crear_cuenta_preexistente(
    *,
    username: str,
    email: str,
    password: str,
    nombre: str,
    area: str,
    grupos: tuple[str, ...],
) -> tuple[object, CuentaLocal]:
    partes = nombre.split()
    user = get_user_model().objects.create_user(
        username=username,
        email=email,
        password=password,
        first_name=partes[0],
        last_name=" ".join(partes[1:]),
        is_active=True,
    )
    for nombre_grupo in grupos:
        grupo, _ = Group.objects.get_or_create(name=nombre_grupo)
        user.groups.add(grupo)
    now = timezone.now()
    cuenta = CuentaLocal.objects.create(
        user=user,
        email=email,
        nombre_completo=nombre,
        area_habitual=area,
        estado=CuentaLocal.Estado.APROBADA,
        email_verificado_en=now,
        decidida_en=now,
    )
    return user, cuenta


def _archivos_en_disco(raiz: Path) -> set[str]:
    if not raiz.exists():
        return set()
    return {
        ruta.relative_to(raiz).as_posix()
        for ruta in raiz.rglob("*")
        if ruta.is_file()
    }


def _verificar_zip_valido(response) -> set[str]:
    assert response.status_code == 200
    assert response["Content-Type"] == "application/zip"
    crudo = b"".join(response.streaming_content) if response.streaming else response.content
    with ZipFile(io.BytesIO(crudo)) as zf:
        nombres = set(zf.namelist())
        assert "indice.csv" in nombres
        return nombres


# ---------------------------------------------------------------------------
# 1. Guardas obligatorias
# ---------------------------------------------------------------------------


def test_guardas_obligatorias(settings, tmp_path, monkeypatch):
    _preparar_entorno(settings, tmp_path)
    monkeypatch.delenv("DEMO_LOCAL_PASSWORD", raising=False)

    # Falla sin --confirmar
    with pytest.raises(CommandError, match="--confirmar"):
        call_command("poblar_demo_sintetica", crear_cuentas_locales=True)

    # Falla con DEBUG=False sin --permitir-sin-debug
    settings.DEBUG = False
    with pytest.raises(CommandError, match="--permitir-sin-debug"):
        call_command("poblar_demo_sintetica", confirmar=True, crear_cuentas_locales=True)

    # Falla sin LOCAL_IDENTITY_ENABLED
    settings.DEBUG = True
    settings.LOCAL_IDENTITY_ENABLED = False
    with pytest.raises(CommandError, match="LOCAL_IDENTITY_ENABLED"):
        call_command("poblar_demo_sintetica", confirmar=True, crear_cuentas_locales=True)

    # Falla sin proveedor documental de pagos
    settings.LOCAL_IDENTITY_ENABLED = True
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = None
    with pytest.raises(CommandError, match="GASTOS_PAYMENT_DOCUMENT_PROVIDER"):
        call_command("poblar_demo_sintetica", confirmar=True, crear_cuentas_locales=True)

    # Falla con --crear-cuentas-locales sin DEMO_LOCAL_PASSWORD en entorno
    settings.GASTOS_PAYMENT_DOCUMENT_PROVIDER = PROVEEDOR_C01
    with pytest.raises(CommandError, match="DEMO_LOCAL_PASSWORD"):
        call_command("poblar_demo_sintetica", confirmar=True, crear_cuentas_locales=True)

    # Falla también si DEMO_LOCAL_PASSWORD está vacía/espacios
    monkeypatch.setenv("DEMO_LOCAL_PASSWORD", "   ")
    with pytest.raises(CommandError, match="DEMO_LOCAL_PASSWORD"):
        call_command("poblar_demo_sintetica", confirmar=True, crear_cuentas_locales=True)


# ---------------------------------------------------------------------------
# 2. Preservación estricta, limpieza sin huérfanos y cero correo SMTP real
# ---------------------------------------------------------------------------


def test_preservacion_estricta_re_ejecucion_y_cero_correo_real(settings, tmp_path, monkeypatch):
    raiz = _preparar_entorno(settings, tmp_path)
    monkeypatch.delenv("DEMO_LOCAL_PASSWORD", raising=False)

    # 4 cuentas preexistentes con contraseñas conocidas y un grupo ajeno en cada una
    claves = {
        "admin": "AdminRealSegura#111!",
        "operario": "OperarioRealSegura#222!",
        "solicitante": "SolicitanteRealSegura#333!",
        "contabilidad": "ContabilidadRealSegura#444!",
    }
    admin_u, admin_c = _crear_cuenta_preexistente(
        username="pre_admin_328",
        email="pre.admin@example.test",
        password=claves["admin"],
        nombre="Admin Preexistente",
        area="Dirección",
        grupos=("local_administracion", "grupo_ajeno_admin"),
    )
    operario_u, operario_c = _crear_cuenta_preexistente(
        username="pre_operario_328",
        email="pre.operario@example.test",
        password=claves["operario"],
        nombre="Operario Preexistente",
        area="Tesorería",
        grupos=("gastos_operacion", "grupo_ajeno_operario"),
    )
    sol_u, sol_c = _crear_cuenta_preexistente(
        username="pre_solicitante_328",
        email="pre.solicitante@example.test",
        password=claves["solicitante"],
        nombre="Solicitante Preexistente",
        area="Laboratorio Central",
        grupos=("grupo_ajeno_solicitante",),
    )
    # Contabilidad preexistente SIN el grupo 'contabilidad' todavía -> --asegurar-perfiles lo agrega
    conta_u, conta_c = _crear_cuenta_preexistente(
        username="pre_contabilidad_328",
        email="pre.contabilidad@example.test",
        password=claves["contabilidad"],
        nombre="Contable Preexistente",
        area="Estudio Contable",
        grupos=("grupo_ajeno_contable",),
    )

    hashes_originales = {
        "admin": admin_u.password,
        "operario": operario_u.password,
        "solicitante": sol_u.password,
        "contabilidad": conta_u.password,
    }
    cuentas_pk_originales = {
        "admin": admin_c.pk,
        "operario": operario_c.pk,
        "solicitante": sol_c.pk,
        "contabilidad": conta_c.pk,
    }

    # Preferencias de aviso, bancarios personales y configuraciones de mora/plazos/parámetros
    pref_op = PreferenciaAviso.objects.create(
        destinatario=operario_u,
        tipo=TipoAviso.NUEVA_SOLICITUD_GASTO,
        habilitado=True,
    )
    pref_sol = PreferenciaAviso.objects.create(
        destinatario=sol_u,
        tipo=TipoAviso.DECISION_SOLICITUD_GASTO,
        habilitado=True,
    )
    bancarios_sol = guardar_datos_bancarios_personales(
        user=sol_u,
        datos={
            "titular_nombre": "Solicitante Preexistente",
            "identificacion": "20-30111222-3",
            "cbu_alias": "alias.preexistente.personal",
            "correo_comprobante": "banco.preexistente@example.test",
        },
    )
    mora_gastos = ConfiguracionMoraGastos.objects.create(pk=1, max_tramites_vencidos=1)
    plazos_gastos = ConfiguracionPlazosRendicionGastos.objects.create(
        pk=1,
        dias_gracia=21,
        ultimos_dias_mes=5,
        dia_mes_siguiente=12,
        dias_recordatorio=4,
    )
    mora_fac = ConfiguracionMoraFacturacion.objects.create(
        pk=1,
        bloqueo_activo=True,
        limite_solicitudes=1,
    )
    param_atp = ParametroOperativo.objects.create(
        clave="ATP_BASE_IMPONIBLE",
        valor_decimal=Decimal("125000.00"),
        descripcion="Parámetro preexistente de prueba",
    )
    cfg_formularios_antes = list(
        ConfiguracionFormulario.objects.order_by("pk").values_list("pk", "circuito", "revision")
    )

    # Configurar env vars DEMO_CUENTA_* (alternando correo y username)
    monkeypatch.setenv("DEMO_CUENTA_ADMIN", "pre.admin@example.test")
    monkeypatch.setenv("DEMO_CUENTA_OPERARIO", "pre_operario_328")
    monkeypatch.setenv("DEMO_CUENTA_SOLICITANTE", "pre.solicitante@example.test")
    monkeypatch.setenv("DEMO_CUENTA_CONTABILIDAD", "pre_contabilidad_328")

    # Jamás debe abrirse una conexión SMTP real (incluso con DEBUG=False y --permitir-sin-debug)
    settings.DEBUG = False
    with (
        patch.object(smtplib, "SMTP", side_effect=AssertionError("SMTP real invocado")),
        patch.object(smtplib, "SMTP_SSL", side_effect=AssertionError("SMTP_SSL real invocado")),
    ):
        salida_1 = io.StringIO()
        call_command(
            "poblar_demo_sintetica",
            confirmar=True,
            permitir_sin_debug=True,
            asegurar_perfiles=True,
            stdout=salida_1,
        )

    archivos_corrida_1 = _archivos_en_disco(raiz)
    rutas_bd_1 = set(Documento.objects.values_list("archivo", flat=True))
    assert archivos_corrida_1 == rutas_bd_1
    assert len(archivos_corrida_1) > 20
    assert IntencionCorreo.objects.count() == 0

    # Re-ejecutar con --confirmar --limpiar-datos-demo --asegurar-perfiles
    with (
        patch.object(smtplib, "SMTP", side_effect=AssertionError("SMTP real invocado")),
        patch.object(smtplib, "SMTP_SSL", side_effect=AssertionError("SMTP_SSL real invocado")),
    ):
        salida_2 = io.StringIO()
        call_command(
            "poblar_demo_sintetica",
            confirmar=True,
            permitir_sin_debug=True,
            limpiar_datos_demo=True,
            asegurar_perfiles=True,
            stdout=salida_2,
        )

    # Cero archivos huérfanos en DOCUMENT_STORAGE_ROOT y limpieza efectiva de la corrida 1
    archivos_corrida_2 = _archivos_en_disco(raiz)
    rutas_bd_2 = set(Documento.objects.values_list("archivo", flat=True))
    assert archivos_corrida_2 == rutas_bd_2
    assert archivos_corrida_1.isdisjoint(archivos_corrida_2)
    assert IntencionCorreo.objects.count() == 0

    # Ninguna contraseña aparece en la salida
    texto_salidas = salida_1.getvalue() + salida_2.getvalue()
    for clave in claves.values():
        assert clave not in texto_salidas

    # Contraseñas, CuentaLocal.pk, emails y datos personales 100 % intactos
    for rol, user, cuenta, email_esp, nombre_esp, area_esp, grupo_ajeno in (
        ("admin", admin_u, admin_c, "pre.admin@example.test", "Admin Preexistente",
         "Dirección", "grupo_ajeno_admin"),
        ("operario", operario_u, operario_c, "pre.operario@example.test", "Operario Preexistente",
         "Tesorería", "grupo_ajeno_operario"),
        ("solicitante", sol_u, sol_c, "pre.solicitante@example.test", "Solicitante Preexistente",
         "Laboratorio Central", "grupo_ajeno_solicitante"),
        ("contabilidad", conta_u, conta_c, "pre.contabilidad@example.test", "Contable Preexistente",
         "Estudio Contable", "grupo_ajeno_contable"),
    ):
        user.refresh_from_db()
        cuenta.refresh_from_db()
        assert user.password == hashes_originales[rol]
        assert user.check_password(claves[rol])
        assert cuenta.pk == cuentas_pk_originales[rol]
        assert user.email == email_esp
        assert cuenta.email == email_esp
        assert cuenta.nombre_completo == nombre_esp
        assert cuenta.area_habitual == area_esp
        grupos_user = set(user.groups.values_list("name", flat=True))
        assert grupo_ajeno in grupos_user
        assert set(PERFILES_POR_ROL[rol]).issubset(grupos_user)

    # PreferenciaAviso, bancarios personales y configuraciones 100 % intactas
    assert PreferenciaAviso.objects.filter(pk=pref_op.pk, habilitado=True).exists()
    assert PreferenciaAviso.objects.filter(pk=pref_sol.pk, habilitado=True).exists()
    bancarios_sol.refresh_from_db()
    assert bancarios_sol.cbu_alias == "alias.preexistente.personal"
    assert bancarios_sol.correo_comprobante == "banco.preexistente@example.test"

    mora_gastos.refresh_from_db()
    assert mora_gastos.max_tramites_vencidos == 1
    plazos_gastos.refresh_from_db()
    assert (
        plazos_gastos.dias_gracia,
        plazos_gastos.ultimos_dias_mes,
        plazos_gastos.dia_mes_siguiente,
        plazos_gastos.dias_recordatorio,
    ) == (21, 5, 12, 4)
    mora_fac.refresh_from_db()
    assert mora_fac.bloqueo_activo is True
    assert mora_fac.limite_solicitudes == 1
    param_atp.refresh_from_db()
    assert param_atp.valor_decimal == Decimal("125000.00")
    assert (
        list(
            ConfiguracionFormulario.objects.order_by("pk").values_list("pk", "circuito", "revision")
        )
        == cfg_formularios_antes
    )


# ---------------------------------------------------------------------------
# 3. Cobertura completa de casos en BD + Smoke HTTP 200 integral para 4 roles
# ---------------------------------------------------------------------------


def test_cobertura_completa_y_smoke_http_cuatro_roles(settings, tmp_path, monkeypatch):
    _preparar_entorno(settings, tmp_path)
    monkeypatch.setenv("DEMO_LOCAL_PASSWORD", CLAVE_LOCAL_PRUEBA)
    for env_rol in (
        "DEMO_CUENTA_ADMIN",
        "DEMO_CUENTA_OPERARIO",
        "DEMO_CUENTA_SOLICITANTE",
        "DEMO_CUENTA_CONTABILIDAD",
    ):
        monkeypatch.delenv(env_rol, raising=False)

    salida = io.StringIO()
    with (
        patch.object(smtplib, "SMTP", side_effect=AssertionError("SMTP real invocado")),
        patch.object(smtplib, "SMTP_SSL", side_effect=AssertionError("SMTP_SSL real invocado")),
    ):
        call_command(
            "poblar_demo_sintetica",
            confirmar=True,
            crear_cuentas_locales=True,
            stdout=salida,
        )

    assert CLAVE_LOCAL_PRUEBA not in salida.getvalue()
    assert IntencionCorreo.objects.count() == 0
    # Sólo el envío simulado en memoria de Facturación usó locmem outbox
    assert len(getattr(mail, "outbox", [])) <= 1

    # --- A. Cuentas creadas (4 principales + 5 secundarias) ---
    User = get_user_model()
    admin_u = User.objects.get(cuenta_local__email="admin.demo@example.test")
    operario_u = User.objects.get(cuenta_local__email="operario.demo@example.test")
    sol_u = User.objects.get(cuenta_local__email="solicitante.demo@example.test")
    conta_u = User.objects.get(cuenta_local__email="contabilidad.demo@example.test")

    for rol, user in (
        ("admin", admin_u),
        ("operario", operario_u),
        ("solicitante", sol_u),
        ("contabilidad", conta_u),
    ):
        assert user.check_password(CLAVE_LOCAL_PRUEBA)
        assert user.cuenta_local.estado == CuentaLocal.Estado.APROBADA
        assert user.cuenta_local.email_verificado_en is not None
        assert set(user.groups.values_list("name", flat=True)) == set(PERFILES_POR_ROL[rol])

    for def_sec in CUENTAS_SECUNDARIAS_SINTETICAS:
        u_sec = User.objects.get(cuenta_local__email=def_sec.email)
        assert not u_sec.has_usable_password()
        assert u_sec.cuenta_local.estado == CuentaLocal.Estado.APROBADA
        assert u_sec.groups.filter(name="local_solicitante").exists()

    # --- B. Catálogos y bancarios del solicitante ---
    assert CentroCosto.objects.filter(activo=True).count() >= 34
    proveedores = list(ProveedorFrecuente.objects.all())
    assert 5 <= len(proveedores) <= 6
    for prov in proveedores:
        validar_cuit(prov.identificacion.replace("-", ""))
        assert validar_cbu_22(prov.cbu_alias)
        assert prov.correo_comprobante.endswith("@example.test")
    assert DatosBancariosPersonales.objects.filter(user=sol_u).exists()

    # --- C. Gastos: 14 solicitudes y cobertura de todos los escenarios ---
    gastos = list(SolicitudGasto.objects.all())
    assert len(gastos) == 14
    hoy = timezone.localdate()
    assert all(
        (hoy - timedelta(days=370)) <= timezone.localtime(g.fecha_creacion).date() <= hoy
        for g in gastos
    )

    # Presentadas: 1 CD con presupuesto sin revisar, 1 CD incompleta, 1 Reintegro con factura+transf
    presentadas = SolicitudGasto.objects.filter(estado=EstadoSolicitud.PRESENTADA)
    assert presentadas.count() == 3
    assert presentadas.filter(
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        documentos__tipo=Documento.Tipo.PRESUPUESTO_PROFORMA,
        documentos__revisiones__isnull=True,
    ).exists()
    assert presentadas.filter(
        tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
        documentos__isnull=True,
        revisiones_datos_transferencia__isnull=True,
    ).exists()
    reint_pres = presentadas.get(tipo_flujo=TipoFlujoGasto.REINTEGRO)
    assert Documento.objects.filter(
        solicitud_gasto=reint_pres, tipo=Documento.Tipo.FACTURA_PROVEEDOR
    ).exists()
    assert RevisionDatosTransferencia.objects.filter(solicitud=reint_pres).exists()

    # Observada, SubsanacionGasto, Postergada, Rechazada
    assert SolicitudGasto.objects.filter(estado=EstadoSolicitud.OBSERVADA).count() == 1
    assert SubsanacionGasto.objects.count() == 1
    assert SolicitudGasto.objects.filter(estado=EstadoSolicitud.POSTERGADA).count() == 1
    assert SolicitudGasto.objects.filter(estado=EstadoSolicitud.RECHAZADA).count() == 1

    # Aceptadas sin pago: 1 compra directa y 1 reintegro listos para pagar
    aceptadas_sin_pago = SolicitudGasto.objects.filter(
        estado=EstadoSolicitud.ACEPTADA, pago_externo__isnull=True
    )
    assert aceptadas_sin_pago.count() == 2
    assert aceptadas_sin_pago.filter(tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA).count() == 1
    assert aceptadas_sin_pago.filter(tipo_flujo=TipoFlujoGasto.REINTEGRO).count() == 1

    # 2 Compras directas pagadas con retención ATP (1 abierta lista para cerrar, 1 cerrada)
    pagos_atp = list(
        PagoExterno.objects.select_related("solicitud").filter(
            solicitud__tipo_flujo=TipoFlujoGasto.COMPRA_DIRECTA,
            monto_retencion_atp__gt=Decimal("0.00"),
        )
    )
    assert len(pagos_atp) == 2
    assert all(p.comprobante_bancario_id and p.constancia_atp_id for p in pagos_atp)
    atp_abierta = [
        p.solicitud
        for p in pagos_atp
        if not CierreGasto.objects.filter(solicitud=p.solicitud).exists()
    ]
    atp_cerrada = [
        p.solicitud
        for p in pagos_atp
        if CierreGasto.objects.filter(solicitud=p.solicitud).exists()
    ]
    assert len(atp_abierta) == 1
    assert evaluar_requisitos_cierre(atp_abierta[0]).puede_cerrar is True
    assert len(atp_cerrada) == 1
    assert CierreGasto.objects.get(solicitud=atp_cerrada[0]).documento_constancia_atp_id is not None

    # 2 Compras directas con deuda documental vencida (> 20 días) + 1 RecordatorioManualGasto
    deuda_titulares = obtener_deuda_documental_por_titular()
    tramites_en_mora = [t for tit in deuda_titulares for t in tit.tramites if t.en_mora]
    assert len(tramites_en_mora) == 2
    assert all(t.dias_transcurridos > 20 for t in tramites_en_mora)
    assert RecordatorioManualGasto.objects.count() == 1

    # 2 Reintegros pagados y cerrados en distintos meses/trimestres
    cierres_reintegro = list(
        CierreGasto.objects.select_related("solicitud__pago_externo").filter(
            solicitud__tipo_flujo=TipoFlujoGasto.REINTEGRO
        )
    )
    assert len(cierres_reintegro) == 2
    fechas_reint = [c.solicitud.pago_externo.fecha_pago for c in cierres_reintegro]
    assert (fechas_reint[0].year, fechas_reint[0].month) != (
        fechas_reint[1].year,
        fechas_reint[1].month,
    )
    assert ((fechas_reint[0].month - 1) // 3) != ((fechas_reint[1].month - 1) // 3)

    # --- D. Eventos públicos (3) y Facturación (14) ---
    assert EventoPublicoFacturacion.objects.count() == 3
    ev_activo = EventoPublicoFacturacion.objects.get(estado=EstadoEventoPublico.ACTIVO)
    assert set(ev_activo.categorias_importe.values_list("nombre", flat=True)) == {
        "Docente",
        "Estudiante",
        "Profesional externo",
    }
    assert EventoPublicoFacturacion.objects.filter(estado=EstadoEventoPublico.BORRADOR).count() == 1
    assert EventoPublicoFacturacion.objects.filter(estado=EstadoEventoPublico.CERRADO).count() == 1

    facs = list(SolicitudFacturacion.objects.operativas().select_related("tramite_base"))
    assert len(facs) == 14

    # 1 PRESENTADA sin comprobante inicial ni factura
    sin_comp_ini = [
        f
        for f in facs
        if f.estado == EstadoSolicitudFacturacion.PRESENTADA
        and not f.presento_comprobante_pago
        and not f.evento_publico_id
        and not f.comprobantes.exists()
    ]
    assert len(sin_comp_ini) == 1

    # 1 PRESENTADA con comprobante inicial + cobro PENDIENTE automático (#284)
    con_comp_ini = [
        f
        for f in facs
        if f.estado == EstadoSolicitudFacturacion.PRESENTADA
        and f.presento_comprobante_pago
        and not f.evento_publico_id
        and not f.comprobantes.exists()
    ]
    assert len(con_comp_ini) == 1
    assert con_comp_ini[0].cobros.count() == 1
    assert con_comp_ini[0].cobros.first().resultado == "PENDIENTE"

    # 3 facturadas pendientes de cobro (PLATAFORMA_EMAIL, EXTERNO_DECLARADO, ND+NC+parcial)
    facturadas_pend = [
        f for f in facs if f.estado_seguimiento == "Facturada pendiente de cobro"
    ]
    assert len(facturadas_pend) == 3
    assert EnvioComprobante.objects.filter(
        canal=EnvioComprobante.Canal.PLATAFORMA_EMAIL,
        estado=EnvioComprobante.Estado.ENVIADO,
    ).exists()
    assert ConfirmacionRecepcion.objects.count() == 1
    assert EnvioComprobante.objects.filter(
        canal=EnvioComprobante.Canal.EXTERNO_DECLARADO
    ).exists()
    assert ComprobanteExterno.objects.filter(tipo=ComprobanteExterno.Tipo.DEBITO).exists()
    assert ComprobanteExterno.objects.filter(tipo=ComprobanteExterno.Tipo.CREDITO).exists()

    # 2 cobradas listas para cerrar
    cobradas = [f for f in facs if f.estado_seguimiento == "Cobrada en revisión"]
    assert len(cobradas) == 2
    assert all(not diagnostico_facturacion(f)["faltas_cierre"] for f in cobradas)

    # 3 cerradas: 2 completas + 1 con cobro post-cierre (#285)
    cerradas_fac = [f for f in facs if f.estado == EstadoSolicitudFacturacion.CERRADA]
    assert len(cerradas_fac) == 3
    assert any(f.cobros.count() == 2 for f in cerradas_fac)

    # 1 anulada
    anuladas = SolicitudFacturacion.objects.filter(estado=EstadoSolicitudFacturacion.ANULADA)
    assert anuladas.count() == 1

    # 2 solicitudes de Evento público externo (evento:<uuid>): PRESENTADA y OBSERVADA + enlaces
    ev_sols = [f for f in facs if f.tramite_base.solicitante_actor_id.startswith("evento:")]
    assert len(ev_sols) == 2
    assert {f.estado for f in ev_sols} == {
        EstadoSolicitudFacturacion.PRESENTADA,
        EstadoSolicitudFacturacion.OBSERVADA,
    }
    for sol_ev in ev_sols:
        enlaces = list(EnlaceSeguimientoEvento.objects.filter(solicitud=sol_ev))
        assert enlaces and any(e.esta_vigente for e in enlaces)

    # --- E. Históricos e IPC ---
    assert LoteImportacionHistorica.objects.filter(
        circuito="GASTO", estado=LoteImportacionHistorica.Estado.ACTIVO
    ).exists()
    assert LoteImportacionHistorica.objects.filter(
        circuito="FACTURACION", estado=LoteImportacionHistorica.Estado.ACTIVO
    ).exists()
    assert RegistroGastoHistorico.objects.count() == 24
    assert RegistroGastoHistorico.objects.filter(correo_solicitante="").count() == 2
    assert RegistroFacturacionHistorica.objects.count() == 18
    assert IndiceIPCMensual.objects.filter(anio=2024).count() == 12
    assert IndiceIPCMensual.objects.filter(anio=2025).count() == 12
    assert IndiceIPCMensual.objects.filter(anio=hoy.year, mes=hoy.month).exists()

    rep_hist = contexto_reporte_historico({})
    assert rep_hist["moneda"] == "constante"
    assert rep_hist["fallback_nominal"] is False
    assert rep_hist["faltantes"] == []
    assert rep_hist["cantidad_sin_correo"] >= 2

    # --- F. Avisos reales (leídos y no leídos para Operario y Solicitante) ---
    for usuario_av in (operario_u, sol_u):
        assert Aviso.objects.filter(destinatario=usuario_av, leida_en__isnull=False).exists()
        assert Aviso.objects.filter(destinatario=usuario_av, leida_en__isnull=True).exists()

    # --- G. Smoke HTTP 200 integral para los 4 roles + 403 Contabilidad en escritura ---
    sol_fac_propia = SolicitudFacturacion.objects.filter(
        tramite_base__solicitante_actor_id=str(sol_u.pk)
    ).first()
    assert sol_fac_propia is not None

    # 1) Solicitante
    cli_sol = Client()
    cli_sol.force_login(sol_u)
    for url in (
        reverse("cuentas:inicio"),
        reverse("gastos:lista"),
        reverse("facturacion:lista"),
        reverse("facturacion:exportar_pdf", args=[sol_fac_propia.pk]),
    ):
        resp = cli_sol.get(url)
        assert resp.status_code == 200, f"Solicitante falló en {url}: {resp.status_code}"

    # 2) Administrador
    cli_adm = Client()
    cli_adm.force_login(admin_u)
    for url in (
        reverse("cuentas:inicio"),
        reverse("cuentas:usuarios"),
        reverse("gestion:permisos"),
        reverse("gestion:configuracion", args=["GASTO"]),
        reverse("gestion:configuracion_historicos"),
        reverse("gastos:lista"),
        reverse("facturacion:lista"),
    ):
        resp = cli_adm.get(url)
        assert resp.status_code == 200, f"Administrador falló en {url}: {resp.status_code}"

    # 3) Operario y 4) Contabilidad sobre todas las vistas globales, reportes y descargas ZIP/PDF
    rutas_globales = (
        reverse("cuentas:inicio"),
        reverse("gastos:lista"),
        reverse("facturacion:lista"),
        reverse("gastos:reporte_cuatrimestral"),
        reverse("gastos:deuda_documental"),
        reverse("gastos:rendicion_mensual"),
        reverse("gestion:reporte_facturacion"),
        reverse("gestion:descarga_documental_facturacion"),
        reverse("gestion:reporte_historico"),
        reverse("facturacion:exportar_pdf", args=[sol_fac_propia.pk]),
    )
    ids_gasto_zip = [str(g.pk) for g in gastos[:4]]
    ids_fac_zip = [str(f.pk) for f in cerradas_fac[:2]]

    for rol_etiqueta, usuario in (("Operario", operario_u), ("Contabilidad", conta_u)):
        cli = Client()
        cli.force_login(usuario)
        for url in rutas_globales:
            resp = cli.get(url)
            assert resp.status_code == 200, f"{rol_etiqueta} falló en {url}: {resp.status_code}"

        resp_hist = cli.get(reverse("gestion:reporte_historico"))
        assert resp_hist.context["moneda_actual"] == "constante"
        assert resp_hist.context["fallback_nominal"] is False

        # ZIP bandeja Gastos (#319)
        resp_zip_gastos = cli.post(
            reverse("gastos:bandeja_documentos_zip"),
            {"modo": "seleccionadas", "solicitudes": ids_gasto_zip},
        )
        _verificar_zip_valido(resp_zip_gastos)

        # ZIP bandeja Facturación (#320)
        resp_zip_fac = cli.post(
            reverse("facturacion:descarga_zip_bandeja"),
            {
                "modo": "seleccionadas",
                "solicitudes": ids_fac_zip,
                "categorias": ["facturas", "notas", "comprobantes_pago", "pdf_resumen"],
            },
        )
        _verificar_zip_valido(resp_zip_fac)

    # Eventos lista: 200 para Operario, 403 para Contabilidad
    cli_op = Client()
    cli_op.force_login(operario_u)
    assert cli_op.get(reverse("facturacion:eventos_lista")).status_code == 200

    cli_conta = Client()
    cli_conta.force_login(conta_u)
    assert cli_conta.get(reverse("facturacion:eventos_lista")).status_code == 403

    # 403 para Contabilidad en escrituras de muestra
    gasto_presentado = SolicitudGasto.objects.filter(estado=EstadoSolicitud.PRESENTADA).first()
    assert gasto_presentado is not None
    assert (
        cli_conta.post(
            reverse("gastos:decidir", args=[gasto_presentado.pk]),
            {
                "action": "aceptar",
                "version": str(gasto_presentado.version),
                "motivo": "Intento no autorizado",
            },
        ).status_code
        == 403
    )
    assert cli_conta.get(reverse("gastos:presentar")).status_code == 403
    assert (
        cli_conta.post(
            reverse("facturacion:observar", args=[sin_comp_ini[0].pk]),
            {
                "motivo": "Intento no autorizado",
                "version": str(sin_comp_ini[0].version_concurrencia),
            },
        ).status_code
        == 403
    )
