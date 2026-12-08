# SPEC-014 — Administración de catálogos y capacidades operativas

## Implementación del 10/11/2026

El pedido actual amplía el mantenimiento a formularios de ambos circuitos.
[SPEC-021](021-matias-administracion-formularios-reportes.md) define la cuenta
administradora, campos esenciales protegidos (confirmado por el usuario),
versiones, respuestas y reportes separados. La base está integrada mediante PR #105
(76567e8), sin declarar validación institucional ni cierre de #77. El antecedente del 02/11 sigue
siendo histórico; las excepciones de #85 no se incluyen.


Ajuste puntual solicitado por Matías el 02/11/2026: retirar Opción 35 de las
opciones elegibles del formulario de facturación. Se mantiene el código histórico
en datos y catálogos internos para no reescribir trámites previos. Una nueva
presentación/corrección debe seleccionar otra opción válida. Este ajuste no
implementa el editor de catálogos ni completa #77.

- Estado: administración de formularios en SPEC-021; alcance de bloqueos
  administrativos por circuito definido para #85.
- Issue: [#77](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/77), [#85](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/85).
- Responsable principal: Matías Alejandro Fernández.
- Rol del compañero: Franco Damián Sánchez revisa contratos compartidos y mantiene gastos/pagos.
- Validador: Cooperadora para operación; equipo/Sistemas para interfaces según el tramo.

## Problema y valor

Cooperadora necesita cambiar opciones del formulario y acceder a reportes desde un perfil esporádico separado de la operación diaria (08:16–09:57). También pide excepciones temporales a impedimentos, cuyas reglas todavía no están cerradas (01:08:35–01:16:32).

## Alcance

### Incluye

Administración autorizada de los catálogos acordados y bloqueo administrativo
de nuevas solicitudes por cuenta local y circuito.

### No incluye

Convertir staff/superusuario en autoridad implícita; motor genérico de políticas; implementar reglas de deuda de gastos o inventar plazos, umbrales y sanciones.

## Requisitos verificables

Matriz técnica vigente de la demo (las facultades se combinan por capacidades):

| Perfil/capacidad | Formularios de ambos circuitos | Catálogos y ATP de gastos | Reportes | Operación |
|---|---|---|---|---|
| Administrador preparado por comando | Edita con `gestion.configurar` | Conserva acceso operativo | Ambos | Facultades de operadora de ambos circuitos |
| Operador sin gestión | Sin edición del esquema | Si tiene `gastos.decidir` o `gastos.registrar_pago` | Según lectura global del circuito | Según sus capacidades |
| Lector global | Sin edición | Sin edición por ser lector | Sólo circuito autorizado | Sin escritura por ser lector |
| Solicitante | Sin edición | Sin edición | Sin reporte global | Trámites propios según capacidades |

Los catálogos editables de facturación son producto/servicio, condición IVA y
centro de costo; los códigos que gobiernan reglas financieras permanecen
protegidos. Los centros y parámetros ATP de gastos conservan su productor y
permisos existentes. Configurar formularios y administrar cuentas son facultades
independientes.
La asignación de cargos institucionales no se deduce de los grupos de demo.
El responsable del pedido confirmó este alcance de demo el 10/11/2026 y difirió
la asignación de cargos institucionales a la puesta en marcha. Esta confirmación
no se atribuye a Cooperadora ni sustituye la revisión de interfaces de Franco.

- `ADM-R01`: un administrador con capacidad explícita mantiene las opciones acordadas sin modificar código.
- `ADM-R02`: conservar referencias históricas al cambiar o retirar opciones; una opción no utilizable para nuevas altas no elimina trámites anteriores.
- `ADM-R03`: separar mantenimiento y reportes de la operación diaria; denegar escrituras sin capacidad también por petición directa.
- `ADM-R04`: un administrador autenticado por el adaptador de demo, con
  `gestion.administrar_permisos`, puede gestionar bloqueos y concesiones de
  solicitantes de demo. Un administrador del adaptador local, con
  `identidad.administrar_cuentas`, puede gestionarlos para solicitantes locales.
  El comando `preparar_administrador` asigna el grupo que concede la capacidad
  específica de Permisos en demo.
  Cada cambio registra autor, fecha, circuito y el motivo cuando se informa.
- `ADM-R05`: ambos servicios de presentación comprueban el estado en la misma
  transacción en la que crean el trámite. El bloqueo permite iniciar sesión,
  consultar y subsanar trámites existentes según los permisos de la cuenta.
- `ADM-R06`: quien tiene `gestion.configurar` puede cambiar los límites de
  bloqueo automático desde **Configuración → Parámetros y bloqueos** y desde el
  panel **Configuraciones de bloqueo** de **Permisos** con secciones separadas
  por circuito:
  - En **Facturación**, configura el límite de solicitudes con factura y sin
    cobro (valor inicial `3`, acepta enteros positivos; el cálculo de mora se
    define en [SPEC-007](007-matias-seguimiento-cierre.md#bloqueo-de-nuevas-solicitudes-por-facturas-sin-cobro)).
  - En **Gastos**, configura el máximo de compras directas con rendición de
    factura vencida permitidas antes del bloqueo (valor inicial `2`, acepta
    enteros `>= 0`, donde `0` bloquea desde el primer vencimiento; el cálculo
    de mora se define en [SPEC-020](020-franco-doble-flujo-atp-ux.md#factura-definitiva-y-restricción-por-mora-gast-r07)).
  Cada modificación registra autor, fecha y valor anterior y nuevo en el
  historial paginado del circuito correspondiente.
- `ADM-R07`: Gestión → Permisos muestra exclusivamente solicitantes del
  adaptador del administrador, incluidas cuentas inactivas con perfil
  solicitante, con nombre, correo y estado por circuito. La misma restricción se
  aplica a búsqueda, filtros, detalles, historial y modificaciones. Una cuenta
  con ambos circuitos aparece en cualquiera de esos filtros. El listado muestra
  hasta cinco filas simultáneas y permite acceder al resto mediante desplazamiento.
- `ADM-R08`: cada circuito se muestra como Habilitado o Bloqueado. El formulario
  ofrece «Bloquear solicitudes» para un circuito habilitado y «Habilitar
  presentaciones» para uno bloqueado.
  Cuando una excepción por urgencia habilita Gastos ante la mora, Gestión
  identifica la excepción e informa su vencimiento en el detalle.
  Los cambios de Gastos y Facturación se seleccionan por separado y se guardan
  en una misma transacción.
- `ADM-R09`: Habilitar retira el bloqueo manual, si existe, y concede un cupo
  cuando la mora automática sigue vigente. El cupo es independiente por
  circuito, empieza en una solicitud por defecto y sólo se descuenta con altas
  exitosas. Al agotarse, vuelve el bloqueo automático mientras persista la
  mora. Los permisos indefinidos históricos conservan el corte que excluye del
  cálculo las solicitudes presentadas antes de la concesión.
  En Gastos, el formulario de alta informa cuántas solicitudes quedan en el cupo.
  La bandeja también muestra el saldo cuando evalúa el umbral de bloqueo.
- `ADM-R10`: el historial individual identifica al titular por el usuario Django y registra decisión, circuito, autor,
  fecha, motivo y cantidad concedida cuando corresponde. Conserva los alcances
  manuales previos. El sistema registra el agotamiento del cupo en la misma
  transacción que el alta y las transiciones de mora automática al evaluarlas
  durante una presentación o una consulta de permisos. La fecha del evento
  automático representa su observación, incluso para mora anterior al cambio.
  Cuando hay un motivo informado para la decisión, el mensaje al solicitante lo
  muestra en el bloqueo manual vigente o al volver el bloqueo tras agotar el cupo.

## Reglas de negocio

El catálogo exacto y su equivalencia con producto/servicio y centro de costo
requieren precisar. El bloqueo administrativo expresa una decisión individual.
La mora documental sigue aplicando la regla y la excepción por urgencia de
[SPEC-020](020-franco-doble-flujo-atp-ux.md). Si coinciden un impedimento manual
y uno automático, Habilitar retira el manual y concede el cupo en el mismo
guardado. Bloquear manualmente cancela un cupo previo en ese circuito. La concesión de permisos
de presentación opera dentro de las capacidades del perfil y del estado de la
cuenta.

## Criterios de aceptación

1. El administrador autorizado cambia una opción y el formulario refleja el cambio; un operador sin esa facultad no puede hacerlo.
2. Trámites anteriores mantienen significado y referencias después de retirar una opción de nuevas altas.
3. La matriz explicita quién mantiene catálogos y consulta reportes, sin otorgar escritura por ser lector global.
4. Se verifican ambos estados y el guardado conjunto con datos sintéticos,
   incluido el intento directo de presentación, la separación entre cuentas y
   la conservación del historial al quitar o modificar un bloqueo.
5. Las peticiones sin capacidad o sin CSRF se rechazan. Dos cambios simultáneos
   sobre la misma cuenta se serializan y el formulario obsoleto no reemplaza
   un alcance administrado posteriormente.
6. Con un lugar disponible y dos altas concurrentes se confirma a lo sumo una
   si persiste el bloqueo. La regularización de la mora puede habilitar más
   altas al agotarse el cupo de una cuenta sin bloqueo manual.
7. Un perdón histórico conserva las obligaciones anteriores visibles y cuenta
   únicamente la mora de solicitudes nuevas.

## Datos, permisos y sensibilidad

Acciones con capacidades explícitas y autorización por objeto en servidor. Datos sintéticos o anonimizados para pruebas; fuentes originales privadas. No copiar datos personales, credenciales, respuestas ni audio a GitHub.

## Módulos e interfaces

Matías mantiene catálogos de facturación, identidad y capacidades comunes. Franco mantiene reglas/consumidor de gastos y revisa el contrato antes de integrarlo. Reportes: SPEC-008/#30.

## Estrategia de prueba y evidencia

Autorización de mantenimiento, entradas inválidas, preservación histórica y
migración de opciones actuales. Para bloqueos, pruebas de administración y de
los servicios de alta de ambos circuitos en PostgreSQL. La entrega identifica
SHA, revisión y resultados ejecutados.

## Preguntas abiertas

Catálogos editables exactos, campos y retiro, y asignación institucional de
cargos administrativos.

## Decisiones

| Fecha | Fuente | Decisión | Consecuencia |
|---|---|---|---|
| 2026-10-29 | Demo; síntesis en [acta](../evidence/demo-2026-10-29.md) | Necesidad y límites descritos arriba. Los detalles abiertos no se consideran acordados. | Seguimiento propio, sin reabrir entregas técnicas históricas por ampliación. |
| 2026-11-29 | Pedido de implementación de #85 | El administrador decide qué circuitos bloquear por cuenta y puede retirar los bloqueos. | Se aplica a las nuevas solicitudes de Gastos y Facturación. |

Fuente: demo de Cooperadora del 29/10/2026, audio y dos transcripciones locales en `docs/fuentes/Demo/`. Matías identificó el 31/10/2026 la versión demostrada: `09095a6d472bfcceeab21a4b371c7880f35e98c4`. Las transcripciones corresponden al mismo audio. No se publica el audio ni su contenido incidental. Registro operativo y síntesis de evidencia: #29.
