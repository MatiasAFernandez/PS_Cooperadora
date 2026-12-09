# Documentos protegidos: prueba local de #19

La prueba usa archivos ficticios y cuentas locales.
Implementa el proveedor documental para solicitudes de gastos existentes; el
modelo técnico de facturación se agrega en el tramo de Matías de #22/#28.
Los recorridos funcionales y la integración final siguen pendientes. Véase el
[contrato de cabecera y proveedor C01](../contracts/i2-tramites-provider-matias.md)
para migraciones, tipos y responsabilidades de Franco. No representa una
configuración institucional.

## Configuración

Usá PostgreSQL como indica el README y configurá `LOCAL_IDENTITY_ENABLED=true`
en el entorno de prueba. Creá dos usuarios Django con contraseñas y correos
sintéticos comprobados, según la [guía de acceso local](acceso-local.md).
Prepará cada cuenta con su nombre de usuario como en el ejemplo de abajo.

```powershell
python manage.py preparar_cuenta_local --username solicitante_prueba --correo-verificado
```

`DOCUMENT_STORAGE_ROOT` define el directorio
privado (por defecto `private_documents` dentro del proyecto); no debe servirse
por el servidor web ni ubicarse bajo `STATIC_ROOT`. La aplicación no registra
una `MEDIA_URL` para estos archivos. El máximo de nuevas cargas es
`5000000` bytes (5 MB) por archivo, inclusive. La variable
`DOCUMENTOS_MAX_UPLOAD_SIZE_BYTES` permite fijar un límite menor. Se aceptan
PDF, JPEG y PNG con extensión, MIME declarado y firma concordantes. Los
archivos vacíos se rechazan. Véase [SPEC-003](../specs/003-matias-documentos.md).

El perfil **Solicitante** que otorga el comando reúne las capacidades para
incorporar, consultar metadatos y descargar documentos de trámites propios.
Los perfiles **Aporte documental**, **Consulta documental** y **Descarga
documental** conceden por separado `documentos.incorporar`,
`documentos.consultar_metadatos` y `documentos.recuperar_contenido`.
Cada operación requiere acceso al trámite. Los códigos previos de lectura y
descarga siguen disponibles como alias para los consumidores de gastos.

## Recorrido

Ingresá con el correo de una de esas cuentas en `/cuentas/acceso/`.
Creá una solicitud de gastos y enviá un PDF ficticio por `POST` multipart a
`/documentos/gastos/<id>/` con campos `archivo`,
`tipo=FACTURA_PROVEEDOR` y `procedencia=SOLICITANTE`, incluyendo CSRF. La
respuesta 201 contiene el ID y
los metadatos, sin la ruta física. `GET` a esa misma URL lista los documentos;
`GET /documentos/<documento_id>/` devuelve metadatos y
`GET /documentos/<documento_id>/archivo/` descarga el archivo.

Para un ticket se usa `tipo=TICKET_NO_FISCAL` (alias previo: `TICKET_PROVEEDOR`);
permanece como respaldo del
trámite, pero no es elegible para el contrato de registro de pago C01 de gastos.
`FACTURA_PROVEEDOR` identifica únicamente facturas.

Repetir las consultas con otra cuenta solicitante: recibe 404 para el trámite
ajeno y para los identificadores directos. La suite verifica las capacidades
documentales por separado con PostgreSQL, un directorio temporal y archivos
ficticios.

```powershell
python -m pytest tests/documentos -q
```

Un fallo de escritura o de base limpia el archivo guardado durante la
incorporación y no deja metadatos utilizables. La matriz aprobada establece
tipos, procedencias y cantidades esperadas por circuito; los mínimos por etapa
se verificarán en las operaciones de cada circuito. El modelo técnico de
facturación ya permite probar documentos con su cabecera y resolver; los
formularios y operaciones funcionales se implementarán en #23–#27. La elección
del almacenamiento institucional y la revisión documental (#24) siguen
separadas. Una reversión posterior de una transacción exterior requiere un
mecanismo adicional de limpieza antes de integrar incorporaciones anidadas.
