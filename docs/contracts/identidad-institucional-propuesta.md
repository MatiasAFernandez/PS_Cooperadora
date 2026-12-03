# Contrato preparatorio — Proveedor de identidad institucional (propuesta para #79)

- **Estado:** Borrador preparatorio pendiente de contrato técnico con Sistemas UTN FRRe.
- **Especificación relacionada:** [SPEC-016](../specs/016-matias-preparacion-identidad-institucional.md) · Issue [#79](https://github.com/MatiasAFernandez/PS_Cooperadora/issues/79).
- **Límite explícito:** este documento describe la interfaz esperada por `identidad/` para incorporar autenticación docente sin alterar `gastos`, `facturacion`, `documentos`, `avisos` ni `gestion`. **No** implementa ni activa consumo HTTP de una API institucional.

## Principio de integración

1. **Separación autenticación / autorización:** el proveedor institucional de Sistemas valida la identidad del docente; los permisos operativos dentro del sistema (`GROUP_CAPABILITIES` → `Actor(subject_id, capabilities, email_registrado)`) siguen resolviéndose en `identidad/services.py`.
2. **Convivencia con cuentas locales:** las personas fuera del padrón institucional (p. ej. no docentes y cuentas operativas) continúan autenticándose mediante `CuentaLocal` (`/cuentas/acceso/`). No se fusionan cuentas automáticamente por coincidencia de correo electrónico.
3. **Estabilidad histórica:** el vínculo institucional debe persistirse mediante un identificador externo inmutable (`external_subject_id`, p. ej. legajo/CUIL/UUID del proveedor) asociado al `User` local, de modo que cambios de correo no alteren la titularidad de trámites históricos.

## Datos mínimos esperados del proveedor institucional

| Campo | Obligatorio | Uso previsto |
|---|---|---|
| `external_subject_id` | Sí | Clave estable del sujeto en el proveedor (inmutable ante cambios de correo). |
| `nombre_completo` | Sí | Nombre visible en cabeceras e historial interno. |
| `email` | Sí | Correo operativo para avisos del circuito (no se usa como clave única de fusión). |
| `activo` | Recomendado | Permite denegar nuevos ingresos ante baja institucional conservando trámites previos (`on_delete=PROTECT`). |

## Criterios de error y degradación

- Toda llamada saliente al futuro proveedor deberá usar timeout acotado y devolver un mensaje neutro ante indisponibilidad, sin bloquear el acceso de cuentas locales existentes.
- Ninguna credencial institucional del usuario se almacena en la base de datos de Cooperadora.
- La asignación inicial por autenticación institucional no otorga capacidades administrativas ni de revisión; el alcance inicial de roles se definirá con Cooperadora y Sistemas al cerrar el contrato.

## Preguntas abiertas para cerrar con Sistemas UTN FRRe

1. Protocolo definitivo ofrecido por Sistemas (OAuth2/OIDC, endpoint REST de validación server-to-server o token firmado desde portal).
2. Atributo exacto que actúa como `external_subject_id` inmutable y formato de los campos devueltos.
3. Cobertura del padrón (docentes únicamente o inclusión de no docentes/becarios).
4. Requisitos de red, entorno de pruebas/sandbox y credenciales de aplicación.
5. Comportamiento ante bajas o licencias (rechazo directo vs. atributo de vigencia).
