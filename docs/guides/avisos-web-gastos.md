# Avisos web y por correo de Gastos

El comportamiento se detalla en [SPEC-028](../specs/028-franco-avisos-web-gastos.md), [SPEC-029](../specs/029-franco-correo-nueva-solicitud-gastos.md), [SPEC-030](../specs/030-franco-avisos-decision-gastos.md), [SPEC-031](../specs/031-franco-avisos-pago-registrado.md), [SPEC-032](../specs/032-franco-observacion-subsanacion.md) y [SPEC-035](../specs/035-franco-aviso-factura-observada.md).

## Preparación y configuración

Aplicar las migraciones con `python manage.py migrate`. La migración `avisos.0005`
incorpora la referencia a la revisión documental. La migración `avisos.0010`
incorpora el origen de las subsanaciones y aportes comerciales. Los avisos de
estos dos tipos se generan para los hechos nuevos confirmados a partir del despliegue.

Habilitar `LOCAL_IDENTITY_ENABLED`. La cuenta local debe estar aprobada, tener
el correo verificado y pertenecer a un usuario activo. Para usar la bandeja y
el contador, iniciar sesión con esa cuenta. Las capacidades surgen de los
grupos asignados en Cooperadora, también para las cuentas administradoras.
La elegibilidad para cada aviso depende de esas capacidades y del acceso
al trámite o documento que corresponda al evento.

Autorización vigente por tipo de evento en la bandeja, el contador y el envío por correo:

- **Nueva solicitud a operadores:** destinatario activo con `gastos.consultar_todas` y `gastos.decidir`, excluyendo al autor de la solicitud.
- **Decisión de gasto al titular:** destinatario activo igual al `solicitante` de la solicitud, con visibilidad efectiva sobre esa solicitud (`gastos.consultar_propias` o `gastos.consultar_todas`). No exige `gastos.decidir`.
- **Pago externo registrado al titular:** destinatario activo igual al `solicitante` de la solicitud, con visibilidad efectiva sobre esa solicitud (`gastos.consultar_propias` o `gastos.consultar_todas`), verificado por encadenamiento `evento -> pago -> solicitud`. No exige `gastos.registrar_pago` ni `gastos.decidir`, ni excluye el aviso cuando quien registra el pago coincide con el titular.
- **Factura observada al titular.** El solicitante activo con acceso al gasto recibe el aviso para la revisión que dejó observada una factura definitiva vigente de una compra directa ya pagada.
- **Solicitud reenviada a revisión.** Los decisores con acceso al gasto reciben un
  aviso al confirmar **Guardar y reenviar** o **Reenviar a revisión**.
- **Respaldo comercial incorporado o reemplazado.** Los decisores con acceso al
  gasto reciben un aviso por cada versión de presupuesto o proforma, factura de
  proveedor o ticket no fiscal. También lo reciben los revisores con consulta de
  metadatos y acceso a esa versión. Si una cuenta reúne ambos perfiles, recibe un
  solo aviso. El autor de la subsanación o del aporte queda excluido de su aviso.
- **Bandeja y contador.** Cada identidad con `gastos.consultar_propias` o `gastos.consultar_todas` consulta sus propios avisos.

En **Avisos → Preferencias → Gastos · Cooperadora**, la cuenta ve las opciones
de reenvíos y aportes de respaldo comercial según sus permisos. Ambas están
activas por defecto. Desactivar una opción detiene los nuevos avisos y omite
los correos pendientes o reintentados de ese tipo. El historial web autorizado
sigue disponible. Al reactivar una opción, se toma la fecha original de cada
hecho y se reciben avisos sólo para hechos ocurridos desde esa reactivación.

El canal de correo está deshabilitado por defecto (`AVISOS_EMAIL_ENABLED=False`). Para habilitarlo en un entorno controlado, definir en variables de entorno del proceso (sin versionar credenciales ni `.env`):

- `AVISOS_EMAIL_ENABLED=True`
- `AVISOS_PUBLIC_BASE_URL`: URL raíz sin ruta, usuario, clave, consulta ni fragmento. En prueba local se permite HTTP de loopback explícito (por ejemplo, `http://127.0.0.1:8000` o `http://localhost:8000`); fuera de prueba local requiere `https://...`.
- `EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS` y `DEFAULT_FROM_EMAIL` para el remitente.
- Para pruebas locales con Mailpit (SMTP en puerto `1025` y UI web en puerto `8026`), configurar `EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend`, `EMAIL_HOST=127.0.0.1`, `EMAIL_PORT=1025`, `EMAIL_USE_TLS=False` y un remitente sintético en variables del proceso. Usar exclusivamente datos y direcciones sintéticas.

La configuración de `AVISOS_EMAIL_ENABLED` se aplica a los avisos nuevos. Las intenciones existentes se gestionan con `correo_aviso_gasto`.

## Recorrido

1. Presentar una solicitud de Gastos con una identidad solicitante.
2. Si `AVISOS_EMAIL_ENABLED=True`, tras confirmar la solicitud y los avisos web, se prepara una intención de correo por operador elegible y se envía un correo individual (texto y HTML) con asunto `[SysCoop · Cooperadora UTN FRRe] Nueva solicitud de gasto #N`, número, fecha de presentación en la zona horaria de la aplicación y el enlace protegido **Ver solicitud**.
3. Registrar una decisión (`Aceptada`, `Postergada` o `Rechazada`) con una identidad operadora habilitada. Si la decisión se confirma, se genera un aviso web por `DecisionGasto` para el titular y, si `AVISOS_EMAIL_ENABLED=True`, se envía un correo individual (texto y HTML) con asunto `[SysCoop · Cooperadora UTN FRRe] Decisión sobre solicitud de gasto #N`, resultado y fecha de esa decisión y el enlace **Ver solicitud** (sin motivo de decisión ni datos sensibles).
4. Los avisos de decisión informan un hecho histórico (`El ... se registró la decisión ...`), separado del estado actual de la solicitud: una postergación previa conserva su aviso propio aunque luego la solicitud sea aceptada o rechazada.
5. Registrar por primera vez un pago externo sobre una solicitud aceptada. Tras confirmar el pago y el `EventoPagoExterno` inicial, se genera un aviso web para el titular y, si el correo está habilitado, se envía la fecha de registro y el enlace **Ver solicitud**.
6. Registrar una revisión **Observada** de la factura definitiva vigente de una compra directa pagada. Al comenzar una observación, el titular recibe el aviso **Factura observada** y el correo si está habilitado. **Ver documentos** abre el motivo en el detalle y el reemplazo cuando está disponible.
7. Cargar o reemplazar un respaldo comercial en un gasto abierto. Esta acción
   genera el aviso documental. Si el archivo viene con el alta, también puede
   llegar **Nueva solicitud de gasto**. Si la solicitud está observada, el aviso
   de subsanación se genera al confirmar el reenvío.
8. Abrir **Avisos** y elegir **Todos** o **No leídos**. Un aviso de reenvío,
   incorporación o reemplazo muestra el número y la fecha del hecho.
   **Ver solicitud** abre el detalle y **Ver documentos** lleva a
   **Respaldo comercial**. Ambos consultan el trámite vigente con los permisos
   actuales. El correo reproduce el título, número, fecha y enlace, sin adjuntos.
9. Usar **Marcar como leído** para actualizar el aviso propio.

La bandeja web funciona sin JavaScript. El contador de navegación requiere JavaScript. Los avisos web y correos incluyen los datos del evento y un enlace al trámite para consultar la información protegida.

## Recuperar un aviso web

Un fallo de generación web se registra en el logger `avisos.services` con el
identificador del hecho confirmado. Los siguientes tipos tienen comandos para
recuperar el aviso web después de resolver la causa.

```powershell
python manage.py reintentar_aviso_gasto 123
python manage.py reintentar_aviso_decision_gasto 456
python manage.py reintentar_aviso_pago_externo 789
python manage.py reintentar_aviso_factura_observada 321
```

Usar el ID de la solicitud, decisión, evento de pago o revisión documental, respectivamente. Cada comando recupera los avisos web faltantes para los destinatarios autorizados cuya preferencia admite la fecha del hecho. Al reactivar un evento, sólo se recuperan hechos ocurridos desde la reactivación.

## Estados de envío y operación (`correo_aviso_gasto`)

Cada intención de correo vinculada a un aviso web registra uno de seis estados:

- `pendiente` (**Pendiente**): preparada, aún no enviada.
- `en_proceso` (**En proceso**): reclamada para envío; puede conservarse tras una interrupción. El bloqueo PostgreSQL impide conciliar mientras el emisor siga activo.
- `aceptado` (**Aceptado por el servidor**): el servidor SMTP aceptó el mensaje. No garantiza entrega en buzón ni lectura, y no se reenvía al repetir el productor o el reintento.
- `fallido` (**Fallido**): fallo anterior a la entrega (por ejemplo, configuración inválida o conexión rechazada); es reintentable.
- `omitido` (**Omitido**) indica que el envío perdió autorización por identidad,
  permisos o preferencias, o que terminó la vigencia de un aviso que la requiere.
- `incierto` (**Incierto**): excepción durante la entrega o falta de confirmación persistida tras iniciarla; no garantiza entrega única (*exactly-once*) y requiere conciliación manual.

Consultar, reintentar o conciliar las intenciones persistidas con
`correo_aviso_gasto`. La consulta muestra el tipo y el ID del origen en
`decision=`, `evento_pago=`, `revision=` u `origen_gasto=`. Este último
identifica la subsanación o la versión documental según el tipo. Los logs
registran identificadores y códigos acotados.

### Consultar estado

En los comandos siguientes, reemplazar `<solicitud_id>` y `<intencion_id>` por sus números correspondientes antes de ejecutar.

```powershell
python manage.py correo_aviso_gasto <solicitud_id>
```

### Reintentar pendientes o fallidos

```powershell
python manage.py correo_aviso_gasto <solicitud_id> --reintentar
```

El comando selecciona intenciones pendientes o fallidas. Antes de enviar
revalida identidad, permisos, dirección, preferencias y el origen del hecho.
También verifica vigencia cuando el tipo de aviso depende de una observación
actual.

### Conciliar `incierto` o `en_proceso`

Antes de conciliar, corroborar en la UI de Mailpit (puerto `8026` en prueba local) o en el servidor SMTP si el mensaje fue recibido, y verificar que no haya un emisor activo:

- Si el correo figura en Mailpit:

```powershell
python manage.py correo_aviso_gasto <solicitud_id> --conciliar-envio <intencion_id> --resultado aceptado
```

- Si el correo no figura en Mailpit y se autoriza reenviar asumiendo riesgo de duplicado:

```powershell
python manage.py correo_aviso_gasto <solicitud_id> --conciliar-envio <intencion_id> --resultado reintentar --confirmar-riesgo-duplicado
python manage.py correo_aviso_gasto <solicitud_id> --reintentar
```
