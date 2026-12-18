# Instrucciones para agentes

- Antes de editar, revisá el estado de Git, la rama y el cambio pedido. Preservá el trabajo existente. Un solo implementador por checkout. Durante la revisión, inspeccioná y verificá sin reimplementar.
- Leé [Calidad](docs/QUALITY.md) y la Issue o el pedido. Consultá las specs y contratos del comportamiento afectado. Para interfaz, usá la [guía visual](docs/visual-guide/README.md) antes de diseñar, implementar o revisar. Para ramas y entregas, consultá [Contribuciones](CONTRIBUTING.md) y el [flujo](docs/WORKFLOW.md). Reutilizá lecturas vigentes.
- Mantené Django modular, PostgreSQL y plantillas Django. Podés trabajar en cualquier módulo dentro del alcance pedido. Al cambiar una interfaz compartida, revisá sus consumidores.
- H1–H4 siguen siendo hipótesis hasta que se registre su validación. No anticipes SSO, ejecución de pagos, facturación externa ni reglas institucionales sin requisitos confirmados.
- Usá datos sintéticos. No expongas ni versiones secretos, `.env`, credenciales, bases ni respuestas reales. Mantené fuera del repositorio los borradores privados, encargos y auditorías externas. No versiones `.local/`.
- Si delegás, indicá alcance, archivos pertinentes y estas instrucciones, incluida la lectura de Calidad. No se requieren herramientas ni agentes adicionales.
- Entregá el diff con su versión, verificaciones y límites. Respetá la autorización vigente para commits, publicación, push y merge.
