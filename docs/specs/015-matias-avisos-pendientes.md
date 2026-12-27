# SPEC-015 — Avisos y acceso a pendientes

## Desplazamiento en la bandeja

En Todos y No leídos, los primeros seis avisos de la página fijan el alto de la
lista. Si la página contiene más, el resto se alcanza con la barra de
desplazamiento vertical, por teclado o con un gesto táctil. Se mantiene la
paginación de 25 avisos y el desplazamiento funciona sin JavaScript.
Un margen separa las tarjetas de la barra cuando hay más de seis avisos.
Con seis o menos, las tarjetas ocupan todo el ancho disponible.

## Primer aviso al titular por solicitud observada

- Al confirmar la transición de **Presentada** a **Observada**, Facturación
  entrega el ID de su `EventoFacturacion` de tipo `OBSERVACION` al módulo
  de Avisos. El aviso web se guarda una vez por evento y titular. Una observación
  posterior a una corrección es otro evento.
- El destinatario es el titular registrado en la cabecera con una identidad
  activa y acceso al trámite. Se muestra la fecha del evento y el número que
  el titular ve en el detalle. **Ver solicitud** y el enlace del correo incluyen
  `observacion=<evento_id>` para ubicar el motivo y la fecha del evento.
  Una observación anterior se muestra con su estado. **Corregir solicitud**
  sólo aparece en la observación vigente para quien tiene permiso.
- Si se habilita el canal de correo, Avisos prepara una intención junto al aviso
  nuevo y utiliza la dirección de la identidad vigente. El motivo queda en el
  detalle protegido. Los reintentos revalidan el permiso actual y omiten un correo
  pendiente si la observación ya fue atendida o hubo otra posterior. El aviso web
  conserva la fecha del hecho histórico mientras el titular tenga acceso.
- La bandeja y el contador se comparten con Gastos. Los enlaces y las operaciones
  de correo usan circuito y número público para identificar el trámite.

## Eventos y destinatarios de Avisos

| Circuito | Solicitante titular | Operador de Cooperadora |
|---|---|---|
| Facturación | Factura registrada o modificada, respaldo de factura actualizado y solicitud observada | Solicitud nueva, cobro informado o corregido por el solicitante y corrección de una solicitud observada |
| Gastos | Decisión sobre la solicitud, pago externo registrado y factura del proveedor observada | Solicitud nueva |

El registro de la factura genera un aviso aunque el PDF se adjunte después. Si
la factura se registra junto con el PDF, se genera un solo aviso. Actualizar el
respaldo de una factura por separado constituye otro hecho. Cada aviso se vincula
al trámite protegido sin adjuntar documentación ni reproducir observaciones.
En Facturación, el evento se procesa al confirmar la transacción y se registra
una vez por destinatario y hecho. Los operadores destinatarios tienen una
identidad activa, acceso global al circuito y capacidad para intervenir en el
evento. El autor de la acción queda fuera de la distribución a operadores.

En **Avisos → Mis preferencias**, cada cuenta elige los eventos que quiere
recibir en Gastos y Facturación. El panel muestra los eventos habilitados por
sus permisos y su condición de titular u operador. Las opciones empiezan
activas salvo que el evento tenga un valor inicial registrado en la versión
anterior. La elección de la cuenta prevalece sobre ese valor y se aplica al
aviso web y al correo si el canal está habilitado. Al desactivar un evento,
la cuenta conserva su historial web y omite los correos pendientes o fallidos
que se intenten procesar mientras siga desactivado. Al volver a activarlo,
sólo se notifican los hechos ocurridos desde la reactivación, incluso al usar
un comando de recuperación o reintento. Si las preferencias cambiaron desde
que se abrió el panel, el guardado pide revisar los valores vigentes.

Si un cobro ya fue reemplazado, un correo pendiente de la versión anterior
se omite. El aviso web anterior sigue disponible en el historial.

## Resaltado de pendientes en la bandeja

El segmento «Requieren atención» está disponible para todos los perfiles con
acceso a la bandeja. El texto usa el color de aviso cuando hay al menos una
solicitud con una acción pendiente para la cuenta, independientemente de los
filtros de búsqueda. El fondo amarillo se aplica sólo al seleccionar el segmento
con pendientes. Con cero pendientes conserva el estilo neutro. Los perfiles de
sólo lectura ven el contador en cero y la vista de pendientes vacía.

## Ajuste de interfaz integrado el 26/11/2026 — Convergencia UX/UI (`D-3` / `D-5`)

Con conformidad de Matías dentro de la convergencia al sistema visual común (`docs/visual-guide/README.md`), el acceso a pendientes de `/facturacion/` se unifica con `/gastos/` mediante pestañas segmentadas `Todas | Requieren atención (N)` sobre enlaces reales operables sin JavaScript (con contador únicamente en `Requieren atención`, ocultas para perfiles de sólo lectura), reemplazando el bloque superior de tarjetas acotado a 2/3 trámites para no ocultar pendientes antiguos. Se mantiene el aviso de cierre próximo en los últimos siete días naturales del mes, las reglas de elegibilidad y permisos, y la explicación de espera en el detalle (`mensaje_espera`), ajustando el copy para no prometer notificaciones automáticas mientras Facturación no incorpore avisos web o correo (`#128`).

## Tramo interno solicitado el 02/11/2026 — #78/#80

Sin enviar correos, el listado muestra por encima de los filtros hasta dos
solicitudes propias abiertas con acciones ejecutables por el titular, ordenadas
por su actualización más reciente. No muestra acciones pendientes de Cooperadora
ni trámites terminales. Las tarjetas son independientes del filtro del listado.
Durante los últimos siete días naturales del mes se destaca el cierre próximo,
excluyendo solicitudes creadas en esa última semana; sólo se avisa si el titular
tiene una acción pendiente. No crea plazos de deuda ni bloquea solicitudes.

Al operador se muestran hasta tres solicitudes abiertas con trabajo ejecutable,
ordenadas por la última intervención del titular (presentación/corrección,
aporte documental o cobro). Permanecen mientras quede una acción del operador,
aunque haya sido él quien intervino por última vez. Sólo se resume la siguiente
acción; la cabecera del detalle expone la secuencia completa de acciones posibles.
Las observadas esperan corrección del titular. Un cobro pendiente de verificación
no se pide de nuevo al solicitante. Un lector sin escritura no recibe acciones.

Los cobros propios rechazados o con respaldo observado/rechazado ofrecen corregir
el cobro según [SPEC-019](019-matias-correccion-cobros.md)/#87. Se prioriza esa
subsanación frente a pedir otro ingreso. Los pendientes pueden corregirse desde
el detalle sin que su mera espera de revisión los convierta en tarea obligatoria.

Los enlaces reutilizan permisos y servicios existentes: observar/corregir,
registrar factura, revisar respaldo, verificar ingreso, actualizar vínculo y
cierre explícito. La sugerencia no ejecuta acciones ni acredita una revisión.
Los envíos por correo y sus definiciones siguen fuera de este tramo.

En el detalle, **Acciones inmediatas** explica la espera cuando el titular no
tiene un paso que ejecutar y Cooperadora debe cargar la factura o verificar los
cobros. La operadora ve si falta que el titular registre el cobro o corrija una
observación. Las tarjetas de atención explican el siguiente paso junto al botón.

- Estado: eventos y destinatarios definidos para #78. La activación del correo
  real depende de la configuración del entorno.
- Issue: [#78](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/78).
- Responsable principal: Matías Alejandro Fernández.
- Rol del compañero: Franco Damián Sánchez revisa contratos compartidos y mantiene gastos/pagos.
- Validador: Cooperadora para operación; equipo/Sistemas para interfaces según el tramo.

## Problema y valor

Una solicitud nueva u observada puede pasar días sin atención si el usuario no entra al detalle. Cooperadora pide avisos por correo y un acceso visible a pendientes (19:36–20:56; 01:28:42–01:29:27).

## Alcance

### Incluye

Avisos web y por correo por los eventos de Facturación de la tabla, acceso a
pendientes y preferencias personales por evento para los dos circuitos.

### No incluye

Deuda y bloqueos, emisión fiscal, envío de documentación adjunta y nuevos eventos
de Gastos. La aceptación del correo por el canal de envío no acredita su lectura.

## Requisitos verificables

- `AVI-R01`: generar avisos sólo por hechos persistidos y destinatarios configurados/autorizados.
- `AVI-R02`: mostrar al titular sus observaciones y pendientes mediante acceso directo desde inicio, sin revelar trámites ajenos.
- `AVI-R03`: una reentrega o reenvío HTTP no crea avisos indistinguibles duplicados; un fallo de correo no pierde la solicitud ni finge entrega.
- `AVI-R04`: acordar emisor, destinatarios, eventos, contenido mínimo y vínculo protegido antes de activar envíos reales.

## Reglas de negocio

Avisos confirma el acceso y la dirección de la identidad activa del destinatario
después de abrir la conexión SMTP y antes de enviar. Si pierde acceso, se omite
el envío. Si cambia la dirección, el intento usa la vigente cuando es válida.
El correo de agrupación y el destinatario de la
factura se usan para sus propios fines. La bandeja web funciona con el canal de
correo deshabilitado.

## Criterios de aceptación

1. Una solicitud válida deja el hecho de aviso correspondiente; una fallida no notifica una solicitud inexistente.
2. El titular accede desde su panel a la observación; otro usuario no obtiene el trámite ni por enlace directo.
3. Un fallo/reintento tiene resultado observable y no revierte el trámite ni declara entrega no comprobada.
4. El caso administrativo y el del titular se verifican con correo simulado y datos sintéticos.

## Datos, permisos y sensibilidad

Acciones con capacidades explícitas y autorización por objeto en servidor. Datos sintéticos o anonimizados para pruebas; fuentes originales privadas. No copiar datos personales, credenciales, respuestas ni audio a GitHub.

## Módulos e interfaces

Matías: facturación y mecanismo común mínimo. Franco: eventos, adjuntos y destinatarios de gastos/pagos. Identidad entrega titular; cada módulo determina pendientes y permisos.

## Estrategia de prueba y evidencia

Correo simulado, acceso por objeto, reenvíos, fallo/reintento y preservación del trámite. No usar datos ni buzones reales en pruebas. La entrega debe enlazar SHA, revisión y resultados realmente ejecutados; esta especificación no acredita nuevas pruebas ni implementación.

## Preguntas abiertas

Validación en la demo de la utilidad de los avisos y de la operación con el
emisor del entorno. Cualquier aviso de cierre o correo a proveedores requiere
su propia definición.

## Decisiones

| Fecha | Fuente | Decisión | Consecuencia |
|---|---|---|---|
| 2026-10-29 | Demo; síntesis en acta histórica (archivada en el historial Git) | Necesidad y límites descritos arriba. Los detalles abiertos no se consideran acordados. | Seguimiento propio, sin reabrir entregas técnicas históricas por ampliación. |
| 2026-12-06 | Criterios de [#78](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/78) | Avisar por factura, observación, solicitud nueva, cobro informado y corrección. Cada cuenta elige qué avisos recibir por circuito. | Se usa una casilla personal por evento. Los avisos se emiten al destinatario habilitado para ese trámite. |

Fuente: demo de Cooperadora del 29/10/2026, audio y dos transcripciones locales en `docs/fuentes/Demo/`. Matías identificó el 31/10/2026 la versión demostrada: `09095a6d472bfcceeab21a4b371c7880f35e98c4`. Las transcripciones corresponden al mismo audio. No se publica el audio ni su contenido incidental. Registro operativo y síntesis de evidencia: #29.
