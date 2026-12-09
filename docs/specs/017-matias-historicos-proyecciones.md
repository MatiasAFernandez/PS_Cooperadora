# SPEC-017 — Importación histórica y proyecciones de gestión

- Estado: alcance técnico definido para históricos de Gastos y Facturación y evolución de Gastos.
  La aceptación institucional y los demás circuitos conservan su seguimiento separado.
- Issue: [#82](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/82), [#83](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/83).
- Responsable principal: Matías Alejandro Fernández.
- Rol del compañero: Franco Damián Sánchez revisa contratos compartidos y mantiene gastos/pagos.
- Validador: Cooperadora para operación; equipo/Sistemas para interfaces según el tramo.

## Problema y valor

Cooperadora pide importar sus Excel históricos y estimar gastos de períodos futuros usando antecedentes e inflación (01:54:00–01:59:12).

## Alcance

### Incluye

Tramo H: especificar/importar una muestra histórica para análisis. Tramo P: definir y producir proyecciones identificadas como estimaciones. Son issues distintas con dependencias explícitas.

### No incluye

Datos reales en Git/pruebas; inventar solicitudes operativas o actores para filas históricas; conciliación bancaria; API de inflación o regresión obligatorias; garantía de predicción.

## Requisitos verificables

- `HIS-R01`: acordar columnas, origen, períodos, moneda, fechas, identificadores, duplicados y errores con una muestra sintética equivalente a los formularios.
- `HIS-R02`: el administrador conoce el resultado de importar y puede distinguir historia importada de trámites operativos; una repetición no duplica silenciosamente métricas.
- `HIS-R03`: agrupación por correo/área no modifica la titularidad ni fusiona personas; no agrupar direcciones sólo por parecido sin regla validada.
- `PRO-R01`: definir período base, medida de gasto/ingreso, índice y fórmula antes de calcular; permitir la alternativa manual solicitada si se acuerda.
- `PRO-R02`: presentar por separado dato real y proyección, con período base, ajuste aplicado, fecha y límites; datos insuficientes no producen cifras engañosas.

## Reglas de negocio

La reunión menciona historia desde 2018/2019 sin confirmar cobertura completa. Que las columnas provengan de formularios no resuelve por sí solo duplicados, fechas ni calidad. Importación histórica y RF-007 operativo son alcances distintos. La inflación externa y el método predictivo requieren definición; no se fija una fuente por inferencia.

## Criterios de aceptación

1. Una muestra sintética válida produce totales reconstruibles y queda diferenciada del circuito operativo.
2. Errores y reimportación tienen resultados definidos sin inflar estadísticas ni alterar solicitudes existentes.
3. Una proyección sobre datos sintéticos coincide con un cálculo manual y explicita base/ajuste; falta de datos informa el límite.
4. No se activa consumo externo ni se declara una fórmula aprobada mientras siga pendiente.

## Datos, permisos y sensibilidad

Acciones con capacidades explícitas y autorización por objeto en servidor. Datos sintéticos o anonimizados para pruebas; fuentes originales privadas. No copiar datos personales, credenciales, respuestas ni audio a GitHub.

## Módulos e interfaces

Matías: importación/analítica común propuesta y facturación; Franco valida significado y datos de gastos y mantiene su productor. Depende de definiciones de SPEC-008/#30 y de contrato histórico acordado.

## Estrategia de prueba y evidencia

Fixtures sintéticos con errores, duplicados y variantes de correo; totales decimales y permisos; comparación manual de proyección y casos sin datos. La entrega debe enlazar SHA, revisión y resultados realmente ejecutados; esta especificación no acredita nuevas pruebas ni implementación.

## Preguntas abiertas

Plantilla y cobertura reales; carga parcial o rechazo de lote; clave de duplicado; correcciones de importación; fecha de corte y medida de gasto; agrupaciones; fórmula/índice y prioridad académica.

## Decisiones

| Fecha | Fuente | Decisión | Consecuencia |
|---|---|---|---|
| 2026-10-29 | Demo; síntesis en [acta](../evidence/demo-2026-10-29.md) | Necesidad y límites descritos arriba. Los detalles abiertos no se consideran acordados. | Seguimiento propio, sin reabrir entregas técnicas históricas por ampliación. |

## Alcance técnico de Ola 3 en Gastos

- **Carga inicial.** Configuración → Datos históricos → Gastos históricos, con capacidad
  `gestion.configurar`. Se admiten CSV (UTF-8 con o sin BOM o Latin-1, coma o
  punto y coma) y XLSX (cada hoja con datos debe tener encabezados de fecha e
  importe). Límite de 5 MiB, 20.000 filas con datos y 80 columnas. Se conservan
  todos los años válidos, y las filas inválidas se informan antes de confirmar.
  Solo se leen las columnas analíticas de fecha, importe, centro de costo,
  concepto y estado. Los centros sin coincidencia quedan en «Sin asignar».
- **Duplicados y corrección.** La huella usa fecha, importe, centro normalizado
  y concepto normalizado. Dos filas coincidentes se tratan como una
  en ausencia de un identificador interoperable. Se deshabilita el efecto del
  lote sin borrar sus filas y se puede reactivar si sus huellas y archivo siguen
  libres de conflictos con lotes activos.
- **Reporte.** Reportes → Gastos → Histórico y evolución, con `gastos.consultar_todas`
  (compartiendo el mismo marco directivo e impresión A4 que Ejecución del ejercicio).
  En la serie combinada se toma el histórico activo hasta la última fecha
  de esos lotes inclusive y las solicitudes operativas posteriores (excluyendo
  rechazadas) por fecha local de presentación. En solicitudes del sistema se usa
  el gasto bruto pagado cuando existe pago registrado y el monto estimado en caso
  contrario, con un conteo por solicitud. El corte y la composición
  histórico/sistema son visibles e independientes de los filtros. Los modos de
  fuente individual permiten inspeccionar el solapamiento. Con importes
  disponibles, la distribución por centro ordena por importe (`%` del gasto) y
  cae a cantidad de solicitudes cuando falta IPC.
- **IPC y referencia.** Se puede importar el CSV de divisiones del INDEC
  directamente (Nivel general nacional, diciembre de 2016 = 100), tomando
  tanto el nivel del índice como la variación mensual (`v_m_IPC`). También se
  admite un CSV propio (por nivel o por variación mensual encadenable) o el
  alta manual mensual ingresando solo el porcentaje de inflación (que encadena
  automáticamente sobre el índice del mes anterior) o el nivel exacto. Con
  cobertura completa de IPC, el reporte abre directamente en pesos constantes;
  cada importe se multiplica por el cociente entre el último índice cargado y el
  índice del mes del movimiento. Si faltan índices de meses con solicitudes, el
  reporte enumera los faltantes y mantiene los conteos. Con cobertura completa,
  el promedio mensual y la referencia (3, 6 y 12 meses) se calculan sobre los
  meses calendario efectivos del período filtrado (evitando inflar áreas
  esporádicas o meses sin actividad). Indica el mes base y su carácter
  orientativo, sin predicción ni aprobación presupuestaria.

## Alcance técnico de Facturación histórica

- Configuración → Datos históricos → Facturación histórica usa la capacidad `gestion.configurar`.
  Se cargan respuestas de solicitudes cerradas gestionadas fuera del sistema, con vista previa
  de filas válidas, duplicadas y con error. La confirmación guarda únicamente las válidas.
  Cada circuito administra sus propios lotes y puede anular o reactivar su efecto en el reporte.
- Se acepta XLSX o CSV (UTF-8 con o sin BOM o Latin-1, delimitado por coma o punto y coma), hasta
  5 MiB y 20.000 filas con datos. Cada hoja con datos lleva la marca temporal y los 16 encabezados
  de la [Solicitud de Factura relevada](../planning/i2-issues/01-relevamiento-fuentes.md#datos-visibles-en-los-formularios),
  en el orden que muestra **Formato de la planilla de facturación**. La marca temporal identifica
  el momento de presentación (DD/MM/AAAA o AAAA-MM-DD, con hora opcional, años 2000–2100).
  El importe solicitado debe ser positivo en ARS y tener hasta dos decimales.
- Para el reporte se conservan la fecha de presentación, el importe solicitado, el centro de costo
  y el correo válido del solicitante. Los demás valores de la respuesta se usan para calcular la
  huella de deduplicación. El archivo original y los adjuntos quedan fuera de la carga. Los valores
  de correo inválidos o vacíos se omiten del ranking sin perder la solicitud histórica. El correo
  agrupa estadísticas sin asignar la respuesta a una cuenta local.
- Reportes → Facturación incorpora las filas de lotes activos en los conteos, el importe promedio y
  solicitado, la evolución y los rankings por centro y correo en el período de presentación. El
  neto facturado, los importes cobrados y los pendientes se obtienen de los trámites operativos del
  sistema. La importación no crea solicitudes operativas, actores, comprobantes, cobros ni cierres.
  Los lotes deben incluir filas gestionadas fuera del sistema. Los campos relevados para la
  carga no definen una clave común con las solicitudes operativas.

Fuente: demo de Cooperadora del 29/10/2026, audio y dos transcripciones locales en `docs/fuentes/Demo/`. Matías identificó el 31/10/2026 la versión demostrada: `09095a6d472bfcceeab21a4b371c7880f35e98c4`. Las transcripciones corresponden al mismo audio. No se publica el audio ni su contenido incidental. Registro operativo y síntesis de evidencia: #29.
