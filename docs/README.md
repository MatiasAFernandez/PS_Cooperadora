# Documentación de SysCoop

Índice maestro de la documentación vigente de **SysCoop** (*Sistema de Gestión de la Asociación Cooperadora — UTN Facultad Regional Resistencia*), organizado por audiencia.

---

## Guías de usuario (Asociación Cooperadora)

Manuales operativos orientados a cada rol funcional de la plataforma:

| Manual | Audiencia y alcance |
| --- | --- |
| [Manual del solicitante](guides/manual-solicitante.md) | Creación de cuenta, carga de datos bancarios personales, presentación y subsanación de solicitudes de Gastos y Facturación, declaración de cobros y seguimiento de avisos. |
| [Manual del operario](guides/manual-operario.md) | Evaluación y decisión de gastos, revisión documental, registro de pagos externos y retención ATP, operación de Facturación y Xubio, gestión de eventos públicos, verificación de cobros, descargas ZIP, reportes y cierre de trámites. |
| [Manual de contabilidad](guides/manual-contabilidad.md) | Uso del perfil **Contabilidad**: consulta de solo lectura global en Gastos, Facturación, reportes, históricos y descarga de comprobantes y paquetes ZIP, sin acciones de modificación. |
| [Manual del administrador](guides/manual-administrador.md) | Aprobación e invitación de cuentas locales, gestión de los 17 perfiles y permisos, bloqueos por circuito, administración de catálogos, plazos y formularios, e importación de datos históricos e IPC. |

---

## Operación y traspaso a Sistemas UTN

Documentación técnica para instalación, configuración, integración externa y operación en entorno institucional:

| Guía | Contenido principal |
| --- | --- |
| [Despliegue en producción para Sistemas UTN FRRe](guides/despliegue-produccion-utn.md) | Requisitos, topología con `compose.prod.yaml` y `.env.prod.example`, alta inicial de administración, correo y tareas programadas del host, resguardo coordinado (PostgreSQL + almacenamiento privado/S3), actualización y rollback. |
| [Manual técnico y operativo de integración con Xubio](guides/integracion-xubio-sistemas.md) | Configuración y operación vigente de los 4 carriles progresivos con Xubio API 1.1 (manual, Excel/CSV, API solo lectura y emisión asistida por lote o individual), envío de facturas por correo con PDF, diagnóstico y seguridad. |
| [Preparación histórica de referencias Xubio](guides/preparacion-xubio.md) | Análisis inicial de fuentes Xubio, correspondencia de plantillas CSV y corte histórico v1–v3 de referencias manuales. |
| [Acceso local permanente](guides/acceso-local.md) | Rutas HTTP de `/cuentas/`, configuración de identidad local (`LOCAL_IDENTITY_ENABLED`, `LOCAL_PUBLIC_BASE_URL`), correo local con Mailpit y preparación de cuentas sintéticas. |
| [Documentos protegidos (almacenamiento privado y prueba local)](guides/documentos-prueba-local.md) | Configuración de `DOCUMENT_STORAGE_ROOT`, política de archivos (PDF/JPEG/PNG, máximo 5 MB), permisos por capacidad documental y verificación local. |

### Guías técnicas complementarias

- [Avisos web y operación del correo de Gastos](guides/avisos-web-gastos.md) — Bandeja de avisos, preferencias por evento, variables SMTP y recuperación ante fallos de envío.
- [Administración de formularios y reportes](guides/administracion-formularios-reportes.md) — Configuración de campos adicionales por circuito, permisos de solicitantes y criterios de reportes.
- [Simulación de identidad Sysadmin](guides/simulacion-sysadmin.md) — Ejecución de pruebas con respuestas sintéticas sobre el contrato preparatorio institucional.
- [Historial y navegación comunes](guides/historial-y-navegacion-comunes.md) — Proyección compartida de eventos y navegación entre circuitos.
- [Pago externo con proveedor documental (C04)](guides/c04-pago-externo-proveedor.md) — Reproducción técnica del proveedor documental C01 en el circuito de gastos.
- [Consulta, presentación y exportación tras el ensayo](guides/mejoras-demo-consultas.md) · [Verificación y recuperación I2](guides/entrega-y-recuperacion-i2.md) · [Recorrido local de facturación I2](guides/recorrido-facturacion-i2.md) · [Reproducción técnica I1](guides/recorrido-tecnico-i1.md) — Guías de referencia histórica de iteraciones previas.

---

## Arquitectura, decisiones y estándares

Referencias de diseño, contratos internos, especificaciones funcionales y criterios de ingeniería:

| Sección | Descripción |
| --- | --- |
| [Decisiones de arquitectura (`decisions/`)](decisions/) | Registros de decisiones técnicas: [0001 — Base técnica inicial](decisions/0001-initial-technical-baseline.md) y [0002 — Documentos protegidos (#19)](decisions/0002-documentos-issue-19.md). |
| [Contratos técnicos (`contracts/`)](contracts/) | Interfaces acordadas entre módulos y con integraciones externas: [identidad local](contracts/identidad-local.md), [identidad Sysadmin](contracts/identidad-sysadmin.md), [identidad demo I1](contracts/identidad-demo-i1.md), [trámites, documentos e historial](contracts/i2-tramites-provider-matias.md), [pago externo](contracts/i2-pago-externo.md), [revisión documental](contracts/revision-documental-i2.md), [referencias Xubio](contracts/referencias-xubio.md) y [vinculación de facturas Xubio](contracts/vinculacion-factura-xubio.md). |
| [Especificaciones funcionales (`specs/`)](specs/README.md) | Índice de especificaciones (`SPEC-001` a `SPEC-035`), enfoque *spec-driven development*, autoría por módulo y trazabilidad contra requisitos. |
| [Guía visual y de interfaz (`visual-guide/`)](visual-guide/README.md) | Sistema visual vigente (Manual de Marca UTN FRRe 2026, `tokens.css`, tema claro/oscuro, ergonomía escritorio `1280 px` / móvil `390 px`, accesibilidad WCAG AA y mejora progresiva sin JS). |
| [Calidad de los cambios (`QUALITY.md`)](QUALITY.md) | Criterios de verificación según riesgo, seguridad en servidor, integridad de datos y revisión de entregas. |
| [Seguimiento y documentación (`WORKFLOW.md`)](WORKFLOW.md) | Uso de una fuente por finalidad entre Issues, PRs, specs, contratos y guías (complementa [CONTRIBUTING.md](../CONTRIBUTING.md)). |

---

## Registros históricos archivados

Los borradores temporales de planificación, descomposiciones de tareas y actas/capturas de evidencia generadas durante las iteraciones iniciales (`I1–I3`, anteriormente ubicadas en `docs/planning/` y `docs/evidence/`) se retiraron del árbol vigente para mantener la documentación clara y libre de información desactualizada. Todo ese material se conserva íntegro y consultable en el historial de Git del repositorio.
