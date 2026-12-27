# Especificaciones

El equipo acordó usar *spec-driven development*: definir el comportamiento
verificable antes de producir la implementación de una capacidad relevante.

No implica instalar automáticamente una herramienta ni generar documentación
extensa. La especificación debe ayudar a:

- validar valor y reglas con el stakeholder;
- separar módulos y responsabilidades individuales;
- convertir el alcance en Issues y pruebas;
- definir interfaces e integración antes de unir trabajo;
- conservar evidencia trazable sin duplicar el Plan de Trabajo.

## Ciclo de cada especificación

1. **Borrador:** problema, alcance y preguntas abiertas.
2. **Validación:** stakeholder, tutor o cátedra resuelven lo que corresponda.
3. **Plan:** módulos, interfaces, responsables, tareas y pruebas.
4. **Implementación:** Pull Requests vinculadas a la especificación.
5. **Convergencia:** comprobar código, pruebas y evidencia contra los criterios.

Se usa [`_template.md`](_template.md) como punto de partida. El equipo evaluará
más adelante si una herramienta como
[GitHub Spec Kit](https://github.com/github/spec-kit) aporta valor adicional.

## Autoría y trazabilidad

Cada especificación nueva identifica al responsable principal con su nombre completo
en el documento y en el nombre del archivo: `NNN-matias-<capacidad>.md` para
Matías Alejandro Fernández y `NNN-franco-<capacidad>.md` para Franco Damián
Sánchez. El número es único en este directorio. `001-demostracion-gastos.md` conserva
su nombre original y ya identifica a Franco como propietario en su encabezado.
Cuando una capacidad es compartida, el documento indica el aporte del compañero
y quién revisa el contrato; la autoría no convierte una regla pendiente en aprobada.

Las specs pueden tener un tramo de demo implementado y otros tramos todavía en
borrador. SPEC-002 tiene un adaptador sintético de I1 para gastos sin afirmar que
estén validados el proveedor institucional ni los permisos reales. Las demás specs de
Matías conservan sus pendientes. Las hipótesis explícitas permiten preparar una
demo acotada; no sustituyen la confirmación de las reglas de operación real.

La IA puede proponer arquitectura, contratos y tareas. Los alumnos revisan y
comprenden la solución; Cooperadora confirma reglas operativas y Sistemas describe
la interfaz institucional. Pruebas técnicas y devolución funcional son evidencias distintas.

| Spec | Capacidad | Referencia principal del plan |
|---|---|---|
| [002](002-matias-identidad-permisos.md) | Identidad recibida y permisos | RF-001, RNF-001, M-E03, I02 |
| [003](003-matias-documentos.md) | Documentos protegidos | RF-004, RNF-004, M-E04, I03 |
| [004](004-matias-solicitudes-facturacion.md) | Solicitudes de facturación | RF-002, M-E05 |
| [005](005-matias-facturas-notas.md) | Facturas y notas externas | RF-002, M-E06 |
| [006](006-matias-cobros.md) | Cobros y comprobantes | RF-002, M-E07 |
| [007](007-matias-seguimiento-cierre.md) | Estados, historial y cierre | RF-002, RF-006, M-E08 |
| [008](008-matias-consultas.md) | Filtros y resúmenes | RF-007, M-E09 |
| [009](009-matias-integracion-compartida.md) | Contratos e integración de módulos | I01-I05 |
| [010](010-franco-consulta-gastos.md) | Consulta por estado y concepto; apoyo parcial de I2 | RF-007, F-E09 |
| [011](011-franco-seguimiento-pago-externo.md) | Propuesta de núcleo I2: gasto aceptado, pago externo y pendientes | RF-003/004/005/006, F-E07/08, I03 |
| [012](012-mejoras-demo-consultas.md) | Ajustes de consulta/presentación del ensayo, integrados antes de la demo | Consulta y presentación; #30 |
| [013](013-franco-datos-operativos-transferencia.md) | Datos operativos y continuidad de transferencia en gastos | #74, RF-001/003/004/006, RNF-001/002/003 |
| [014](014-matias-administracion-catalogos-capacidades.md) | Administración de catálogos y contrato de excepciones | Evolución RF-001/002; #77/#85 |
| [015](015-matias-avisos-pendientes.md) | Avisos y acceso a pendientes | Evolución del seguimiento; #78 |
| [016](016-matias-preparacion-identidad-institucional.md) | Contrato y preparación del origen institucional | Evolución RF-001; #79 |
| [017](017-matias-historicos-proyecciones.md) | Historia importada y proyección, dos tramos por definir | Alcance nuevo de demo; #82/#83 |
| [018](018-matias-registro-externo-simplificado.md) | Referencias Xubio, trazabilidad y cierre sin duplicar archivos | Evolución RF-002/004/006; #76 |
| [019](019-matias-correccion-cobros.md) | Corrección trazable de cobros propios pendientes/rechazados | Evolución RF-002; #87 |
| [020](020-franco-doble-flujo-atp-ux.md) | Doble flujo de gastos, retención ATP parametrizada, alertas preventivas y panel operativo compacto | Incremento I3; #89–#95 |
| [021](021-matias-administracion-formularios-reportes.md) | Administración de formularios y reportes por circuito | #77/#30; pedido del 10/11/2026 |
| [022](022-franco-acceso-local-administracion.md) | Acceso local permanente, registro verificado y gestión de credenciales | #109; primer incremento integrado (#111), revisión compartida pendiente |
| [023](023-franco-consulta-usuarios-locales.md) | Consulta administrativa de usuarios locales | SPEC-022; #115 (integrado por #116) |
| [024](024-franco-edicion-datos-usuarios.md) | Edición administrativa de datos básicos locales | SPEC-023; #117 (integrado por #118) |
| [025](025-franco-actividad-cuentas-locales.md) | Desactivación y reactivación de cuentas locales | SPEC-022/023/024; #119 (integrado por #120) |
| [026](026-franco-perfiles-usuarios-locales.md) | Asignación administrativa de perfiles locales | SPEC-023/024/025; #121 (integrado por #122) |
| [027](027-franco-alta-administrativa-invitaciones.md) | Alta administrativa mediante invitación | SPEC-022/023–026; #123 (integrado por #124) |
| [028](028-franco-avisos-web-gastos.md) | Avisos web de nuevas solicitudes de Gastos | SPEC-015; #125 |
| [029](029-franco-correo-nueva-solicitud-gastos.md) | Correo de nueva solicitud de Gastos, estado y reintento | SPEC-028; #127; evolución pendiente en #128 |
| [030](030-franco-avisos-decision-gastos.md) | Avisos web y correo de decisiones de Gastos al solicitante | SPEC-028/029; #130 |
| [031](031-franco-avisos-pago-registrado.md) | Avisos del registro inicial de pago externo de Gastos | SPEC-028/029/030; #132 |
| [032](032-franco-observacion-subsanacion.md) | Observación y subsanación de solicitudes de gasto | RF-003, F-E06, #134 |
| [033](033-franco-cierre-gasto.md) | Seguimiento documental y cierre explícito de gasto | RF-005, F-E08, #136 |
| [034](034-franco-reversion-decision-gasto.md) | Reversión de decisiones de Gastos con motivo e historial | I1-R03 a I1-R06, SPEC-030, SPEC-033 |
| [035](035-franco-aviso-factura-observada.md) | Aviso al titular por factura definitiva observada | SPEC-031, SPEC-033, #128 |

La demo del 29/10/2026 (acta histórica archivada en el historial Git) aporta necesidades,
confirmaciones parciales y preguntas abiertas. SPEC-014–018 son cambios
solicitados/propuestos, no implementación ni ampliación académica con horas o
prioridad comprometidas. #80/#81/#84 usan specs existentes. Los estados operativos
se mantienen en GitHub Issues.

## De las specs a las tareas

El paquete histórico de tareas I2 (archivado en el historial Git) descompone SPEC-011 en tramos,
con dependencias y evidencia, preservando las consultas S0 y los pendientes T06/T07 de I1.
Es un plan compartido para revisión; no declara I2 completo ni contratos acordados.

La secuencia inicial sugerida es acordar primero SPEC-002 con Franco para el
primer incremento de gastos; relevar y validar el recorrido de facturación de
SPEC-004; completar comprobantes, cobros, documentos y cierre con SPEC-005,
SPEC-006, SPEC-003 y SPEC-007; y abordar los resúmenes SHOULD de SPEC-008 después
de los recorridos principales. SPEC-009 acompaña cada interfaz compartida, no es
una integración única al final.

Se pueden registrar Issues en Backlog mientras una spec está en borrador. Para
pasar una tarea a Ready se requieren alcance suficiente, responsable, aceptación
verificable y dependencias resueltas para empezar; una hipótesis de demo debe quedar
identificada como tal. No se necesita cerrar todas las specs del sistema a la vez.
Las Issues indican requisitos y criterios cubiertos, dependencia, prueba y evidencia.
Un cambio de contrato entre módulos requiere una tarea de integración y revisión
cruzada explícita. Las tareas académicas de relevamiento, manuales, pruebas y
entrega se trazan al plan, aunque no todas necesitan una spec funcional propia.

El paquete inicial histórico de I1 (archivado en el historial Git) definió siete tareas locales
para revisión, implementación, demostración y devolución operativa; sus Issues
se publicaron después. El [contrato v1](../contracts/identidad-demo-i1.md) evita
duplicar la interfaz en cada spec. Escribir o integrar documentación no inicia por
sí mismo la implementación de todo el backlog.

El paquete histórico de I2 de Matías (archivado en el historial Git) valida sus specs
contra el Plan de Trabajo y registra las Issues #20–#30 con orden y dependencias.
La identidad sintética de T02 ya está en el repositorio; I2 amplía su uso a
facturación y a las pruebas cruzadas.

## Mantener una spec vigente

Actualizar o reemplazar el texto que dejó de aplicar; Git conserva el historial.
No acumular notas de conversaciones que obliguen a deducir qué decisión sigue vigente.
Mantener preguntas abiertas identificadas y conservar sólo la justificación útil
de decisiones relevantes. Un cambio de contrato exige revisar consumidores y pruebas.
