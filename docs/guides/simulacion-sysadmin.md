# Simulación de identidad Sysadmin

Desde la raíz del proyecto, con el entorno virtual de desarrollo instalado,
ejecutá en PowerShell 5.1 el siguiente comando. La prueba configura
`SYSADMIN_IDENTITY_ENABLED=true` sólo en los casos correspondientes y usa
respuestas y vínculos en memoria. El valor por defecto del proyecto es `false`.

```powershell
.\.venv\Scripts\python.exe -m pytest -v tests/identidad/test_sysadmin.py
```

Los casos cubren primer ingreso, autorización, baja, falta de pertenencia,
respuestas inválidas o incompletas, cambio de correo, colisión con `CuentaLocal`
y convivencia con el acceso local. La ejecución es independiente de la web y de
PostgreSQL. [Casos de prueba](../../tests/identidad/test_sysadmin.py).

## Respuestas y vínculos de prueba

`ProveedorSysadminJSON` recibe un diccionario de textos JSON indexado por
`(origen, id_externo)`. La forma del ejemplo corresponde a la simulación.

```json
{
  "origen": "sysadmin",
  "id_externo": "persona-001",
  "nombre_visible": "Persona Sintética",
  "email": "persona.001@example.invalid",
  "pertenece": true,
  "vigente": true
}
```

`simular_ingreso_sysadmin` contrasta la identidad recibida con la clave
consultada y busca el `VinculoSysadmin` bajo esa misma clave. El primer ingreso
queda `pendiente`. Un vínculo autorizado aporta el `subject_id` interno y los
grupos de Cooperadora con los que se construye el `Actor`. Un cambio de correo
actualiza el dato de contacto del `Actor` y conserva el sujeto. Si el correo
coincide con el de una `CuentaLocal`, cada origen conserva su titularidad.

## Punto de conexión para Sistemas

El futuro cliente implementará `ProveedorSysadmin.consultar(origen, id_externo)`
en la capa de identidad y adaptará la respuesta de padrón a `IdentidadSysadmin`.
La consulta usará el identificador estable de la persona acreditada mediante el
mecanismo de autenticación que acuerde Sistemas. El endpoint, la prueba de
autenticación y la apertura de sesión institucional quedan para ese tramo.
[Código de la simulación](../../identidad/sysadmin.py) ·
[Contrato preparatorio](../contracts/identidad-sysadmin.md).
