# Calidad de los cambios

Elegí la solución más sencilla que cubra el comportamiento acordado. Justificá la complejidad adicional por el riesgo que resuelve y su costo de mantenimiento. Separá las reglas de negocio de HTTP y presentación. Reutilizá las reglas existentes para evitar validaciones divergentes.

## Verificación según el riesgo

| Cambio | Qué comprobar |
| --- | --- |
| Documentación o texto | Exactitud, coherencia, enlaces y diff. Si cambia un mensaje de la interfaz, revisalo en contexto. |
| Comportamiento | Caso esperado, errores relevantes y regresión del defecto. Probá lo afectado y ampliá si cambia una dependencia común. |
| Permisos o datos sensibles | Autorización en servidor por actor, acción y objeto. Probá denegaciones y que no se filtren datos en listados, búsquedas, errores ni archivos. |
| Dinero, estados o escrituras concurrentes | Importes y precisión, transiciones, duplicados, versiones obsoletas, concurrencia, trazabilidad y rollback según el contrato. Verificá persistencia y bloqueos con PostgreSQL. |
| Esquema, archivos o integraciones | Migración y compatibilidad con datos existentes, consumidores, fallos parciales y recuperación según las garantías vigentes. |
| Interfaz | Aplicá la [guía visual](visual-guide/README.md). Comprobá acciones por estado y permiso, navegación, errores visibles, conservación de datos, teclado, móvil y funcionamiento sin JS. |

Combiná los controles que correspondan. Usá datos sintéticos. Una transacción SQL no revierte archivos. Antes de quitar validaciones, restricciones o triggers, comprobá qué vías de escritura protege cada uno. No debilites garantías existentes para simplificar el código.

Considerá consultas, paginación y bloqueos según el volumen previsto. Medí antes de introducir optimizaciones complejas. Los controles de [CI](../.github/workflows/ci.yml) complementan las pruebas focalizadas y la revisión del comportamiento.

## Revisión y entrega

Revisá el diff y las pruebas de la versión entregada. Indicá qué comprobaste, el resultado y qué quedó sin verificar. Un control omitido no cuenta como aprobado.

Agrupá los defectos materiales con escenario, impacto y criterio de corrección. Verificá después el delta y sus efectos. Separá las mejoras opcionales y evitá rondas por preferencias. Si diferís deuda concreta, dejá ubicación, impacto y motivo en la Issue o PR. Un criterio de aceptación incumplido sigue pendiente.
