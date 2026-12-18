# Contribuciones

1. Delimitá el resultado y cómo comprobarlo. Para una funcionalidad o un arreglo con seguimiento, usá una Issue. Un ajuste menor puede describirse en la PR.
2. Partí de `main` actualizada. Usá una rama corta `tipo/numero-descripcion` (por ejemplo, `feat/244-reenvio-gasto-observado`) o `tipo/descripcion` si no hay Issue. Evitá trabajar directamente en `main`.
3. Implementá un cambio coherente con las [verificaciones pertinentes](docs/QUALITY.md). Actualizá sólo la [documentación afectada](docs/WORKFLOW.md).
4. Abrí una PR con el resultado, la Issue si existe, las pruebas y los límites. Usá datos sintéticos y revisá que el diff y las capturas estén libres de secretos y datos reales.
5. Revisá el diff y los resultados de CI de la última versión antes de integrar por *squash merge*. Quien mantiene el cambio puede integrarlo con CI en verde sin esperar la aprobación de otra persona. Pedí otra opinión cuando haya una duda concreta que lo justifique.

El trabajo puede abarcar cualquier módulo. Respetá las contribuciones existentes y verificá los cambios concurrentes antes de integrar.
