# Contrato preparatorio de identidad Sysadmin

**Estado pendiente de validación con Sistemas de UTN Facultad Regional Resistencia.** Este documento define lo que Cooperadora necesita para integrar el acceso institucional. Sistemas debe confirmar el contrato que ofrece Sysadmin. El seguimiento queda en la [Issue #79](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/79) y el comportamiento en [SPEC-016](../specs/016-matias-preparacion-identidad-institucional.md).

El JSON sintético y `ProveedorSysadmin.consultar(origen, id_externo)` describen
la interfaz de prueba de Cooperadora. El endpoint y el mecanismo de autenticación
institucional siguen pendientes de confirmación por Sistemas.
[Guía para ejecutar la simulación](../guides/simulacion-sysadmin.md).

## Responsabilidades

| Responsable | Entrega |
|---|---|
| Sistemas UTN FRRe | Confirma qué sistema acredita la identidad de quien intenta ingresar y qué datos provee Sysadmin. Entrega documentación de la interfaz, acceso a un entorno de prueba y el procedimiento para alta, rotación y revocación de credenciales del servicio. |
| Identidad en Cooperadora | Verifica la identidad recibida con el mecanismo acordado, vincula a la persona con un `User` interno, abre la sesión y resuelve las capacidades locales. Prepara las pruebas de integración. |
| Administración de Cooperadora | Autoriza y asigna los perfiles de solicitante u operación, suspende accesos y gestiona el bloqueo de nuevas presentaciones por circuito. |
| Gastos y Facturación | Consumen el `Actor` y aplican sus permisos por acción y trámite. Verifican que el cambio de origen conserve titularidad e historial. |

## Información que necesita Cooperadora

| Aspecto | Definición a confirmar con Sistemas |
|---|---|
| Interfaz | Especificación OpenAPI o equivalente, versión, URL base de prueba y producción, operaciones autorizadas, métodos, parámetros y esquemas. Indicar si autenticación y consulta del padrón pertenecen a la misma interfaz. |
| Prueba de identidad | Cómo se acredita a la persona ante Cooperadora. Documentar emisor, validación, vigencia y revocación del resultado de autenticación, y cómo se obtiene el identificador de esa misma persona. Si Sysadmin sólo ofrece lectura de padrón, acordar un mecanismo de autenticación institucional separado y cómo vincular ambos resultados. |
| Cobertura | Qué categorías de la comunidad universitaria devuelve Sysadmin, cómo se verifica su pertenencia a UTN FRRe y qué representa el estado activo, suspendido o dado de baja. Indicar qué casos requieren conservar el acceso local. |
| Red y credenciales | Restricciones de red, TLS y autoridades de certificación, conectividad requerida, identidad de servicio, permisos mínimos, alta y rotación. Canal privado para entregar credenciales al entorno, con configuraciones independientes para prueba y producción. |
| Operación | Tiempo máximo de respuesta, límites de consulta, disponibilidad, errores interpretables, contacto de soporte, aviso de cambios y forma de detectar bajas. Acordar cuándo revalidar sesiones activas y qué sucede durante una indisponibilidad. |
| Evidencia | Ejemplos sintéticos de autenticación válida e inválida, persona inexistente, inactiva, atributos incompletos y errores de servicio. Las muestras deben representar la versión documentada. |

### Datos mínimos

Los nombres de esta tabla describen cómo Cooperadora interpreta los datos. Sistemas debe indicar el campo, el tipo, los valores permitidos y su procedencia en la interfaz definitiva.

| Dato | Uso |
|---|---|
| Origen e identificador estable de la persona | La combinación identifica el vínculo institucional. El identificador debe ser único en su origen e inmutable ante cambios de correo o nombre, con una política de no reutilización. |
| Nombre visible | Saludo, identificación operativa e historial, según los permisos del sistema. |
| Correo apto para avisos | Comunicación operativa cuando Sistemas confirme procedencia y vigencia. Si no está disponible, acordar cómo completar el dato antes de habilitar el correo. |
| Pertenencia y vigencia | Comprobar que la persona pertenece a la población cubierta y puede iniciar el recorrido institucional. |

Restringir la consulta a esos datos. Un registro encontrado por correo, nombre o legajo acredita su presencia en el padrón. Para abrir sesión se requiere la prueba de identidad acordada. El correo puede cambiar o repetirse entre orígenes y se reserva para comunicación. Cooperadora no solicita contraseñas de Sysadmin en sus formularios ni necesita datos de haberes, domicilio o documentación personal para este recorrido.

## Recorrido esperado

1. La persona inicia el acceso institucional desde la portada cuando el entorno lo habilite. Cooperadora verifica el resultado de autenticación y consulta la vigencia de esa misma identidad por el identificador acordado.
2. Cooperadora busca el vínculo por origen e identificador. Para un primer acceso válido prepara la cuenta interna sin formulario de registro local. Una cuenta ya autorizada accede a su panel. Una cuenta sin autorización sólo puede consultar su estado hasta que Administración la habilite.
3. En cada petición, los permisos operativos salen del contrato `Actor` y de las autorizaciones locales vigentes. Administración puede suspender una cuenta o bloquear nuevas presentaciones por circuito. Una actualización de datos de Sysadmin conserva esas decisiones y la pertenencia a grupos asignados localmente.
4. Un cambio de nombre o correo conserva el `subject_id` de Cooperadora y los trámites vinculados. Una coincidencia de correo con una cuenta preexistente se resuelve explícitamente antes de vincular identidades. Mientras tanto, se mantienen separados los orígenes y sus historiales.
5. Ante identidad no válida, inactiva o incompleta, o imposibilidad de verificarla, el sistema evita abrir una sesión institucional y muestra un mensaje neutro con una alternativa de reintento cuando corresponda. La política de revisión y revocación de sesiones ya abiertas se acuerda con Sistemas antes de habilitar el entorno.

## Pruebas para habilitar la conexión

| Escenario sintético | Resultado esperado |
|---|---|
| Identidad `persona-001` válida y autorizada como solicitante | Ingresa sin completar el registro local y accede a sus trámites propios. |
| Identidad `persona-002` válida con un perfil operador asignado localmente | Recibe sólo las capacidades de ese perfil. Consultar el padrón por sí solo no activa permisos de operador. |
| Primer ingreso válido, autorización pendiente | Puede consultar el estado. Administración decide la habilitación y queda registro de la decisión. |
| Cuenta suspendida o con un circuito bloqueado | La suspensión impide operar. El bloqueo por circuito impide iniciar nuevas solicitudes en ese circuito y conserva la consulta que permita el perfil. |
| Cambio de correo o colisión con una cuenta local | Los trámites permanecen con su titular original y las cuentas no se fusionan por coincidencia de correo. |
| Identidad inválida, baja, respuesta incompleta o servicio indisponible | No se abre una sesión institucional nueva. La aplicación registra el tipo de fallo sin incluir credenciales ni datos personales. Se verifica la revocación según el acuerdo de sesiones. |
| Cuenta local fuera del padrón | Puede seguir usando el recorrido local vigente con sus propios permisos. |

Matías mantiene la integración de identidad y Sistemas confirma la interfaz y el entorno. Franco revisa el recorrido de Gastos. El hito de conexión requiere evidencias de estas pruebas en el entorno de Sistemas con datos sintéticos y una decisión registrada sobre la habilitación del acceso institucional.
