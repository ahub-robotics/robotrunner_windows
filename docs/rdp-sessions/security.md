# Seguridad

## Modelo de amenazas

El servicio corre como `LocalSystem`, la cuenta más privilegiada de la máquina,
y maneja contraseñas de cuentas Windows. Las amenazas que se han considerado:

| Amenaza | Mitigación |
|---|---|
| Contraseña visible en la lista de procesos | Nunca se pasa `/p:<pw>`; sólo por stdin |
| Contraseña en logs / excepciones / estado | Redacción central + `Secret` que no se renderiza |
| Contraseña en el fichero de configuración | El cargador rechaza claves con pinta de secreto |
| Otro usuario local lee el pipe del executor | DACL explícita: sólo SYSTEM y la cuenta robot |
| Un usuario local suplanta el pipe (squatting) | `FILE_FLAG_FIRST_PIPE_INSTANCE` + el cliente verifica que el dueño es SYSTEM |
| El robot escala privilegios vía el pipe | Máscara mínima, sin `FILE_CREATE_PIPE_INSTANCE` ni `WRITE_DAC` |
| Un executor comprometido inyecta órdenes | Validación de dirección de mensaje por peer |
| Acceso al pipe por red (SMB) | `PIPE_REJECT_REMOTE_CLIENTS` |
| Robot Runner cierra sesiones ajenas | `manage_only_owned_sessions` |
| MITM en la conexión RDP local | Validación de certificado por defecto |

## Contraseñas: cómo viajan

### Almacenamiento

Dos backends, ninguno guarda texto plano:

- **Windows Credential Manager** (`CredWrite`/`CredRead`/`CredDelete`,
  `CRED_TYPE_GENERIC`, `CRED_PERSIST_LOCAL_MACHINE`). El SO cifra el blob bajo
  la cuenta que escribe.
- **DPAPI** (`CryptProtectData` con `CRYPTPROTECT_LOCAL_MACHINE` + entropía por
  usuario), con el ciphertext en `%ProgramData%\RobotRunner\credentials`.

### En memoria

La contraseña vive en un objeto `Secret`, que guarda los bytes en un
`bytearray` **mutable**. Eso permite ponerlos a cero de verdad:

```python
with credential_store.get_credential(user) as credential:
    connection = rdp_manager.connect(credential)
# los bytes están a cero al salir del bloque
```

`Secret` no se puede serializar (`__reduce__` lanza `TypeError`), y su `repr`,
`str` y `__format__` devuelven `<Secret … set>`. Una f-string accidental no
puede filtrarlo.

**Limitación honesta y documentada**: las APIs de Win32 devuelven el texto plano
dentro de un `bytes`/`str` inmutable de Python. Lo copiamos al `Secret` y
soltamos la referencia de inmediato, pero ese intermedio **no se puede poner a
cero desde Python** y sobrevive hasta que el recolector lo libere. Por eso toda
la API devuelve `Secret` y no `str`: reducir esa ventana es el objetivo.

### En tránsito hacia FreeRDP

Según lo que soporte la build instalada:

- **FreeRDP 3** — `wfreerdp.exe /args-from:stdin`. Todo el vector de argumentos,
  incluido `/p:…`, se escribe por stdin. El `/p:` se añade **el último** para
  que el buffer que lo contiene viva lo mínimo.
- **FreeRDP 2.4+** — `wfreerdp.exe … /from-stdin`. Sólo la contraseña por stdin.

Si la build no soporta ninguno, se lanza `RdpUnavailableError` y **no se
conecta**. No hay degradación silenciosa a `/p:` en la línea de comandos.

stdin se cierra inmediatamente después de escribir, y su contenido **nunca** se
registra: el log muestra el argv redactado, no el payload.

## Redacción de secretos

`security/redaction.py` es el punto único. Se aplica:

- **por clave** — cualquier clave de diccionario que parezca secreta
  (`password`, `token`, `api_key`, `client_secret`, `license_key`, …);
- **por patrón en texto libre** — `/p:…`, `password=…`, `"password": "…"`,
  `Authorization: Bearer …`, `https://user:pw@host`;
- **por tipo** — un `Secret` siempre se renderiza como `***REDACTED***`;
- **por forma de argv** — una lista bajo `command`/`argv`/`args` se redacta con
  reglas posicionales, porque `["--password", "x"]` es invisible a las reglas de
  texto.

Dos matices deliberados:

1. Un `bool` o `None` bajo una clave con pinta de secreto **no** se enmascara:
   `user_token_available: True` es un diagnóstico, no una credencial, y
   ocultarlo destruiría información útil de troubleshooting. Cualquier otro
   tipo, incluido `int` (podría ser un PIN), sí se enmascara.
2. Un diccionario o lista bajo una clave secreta se **recorre** en vez de
   enmascararse entero: `credentials: {backend: dpapi}` es estructura, no
   secreto, y sus hojas se redactan individualmente.

`RedactingFilter` se engancha a cada **handler** de logging, no al logger: los
filtros de logger no se aplican a los registros que propagan desde loggers hijo,
los de handler sí. El filtro renderiza el mensaje **antes** de redactarlo,
porque redactar la cadena de formato eliminaría los `%s` y `getMessage()`
lanzaría `TypeError`.

`logging.redact_secrets` **no se puede desactivar**: el cargador de
configuración rechaza `false`. Es un control de seguridad, no una preferencia.

## Qué no se registra

Nunca, por diseño:

- contraseñas, en cualquier forma;
- el contenido del Credential Manager (`list_users()` devuelve sólo nombres);
- lo que se escribe por stdin a FreeRDP;
- los argumentos de ejecución sin redactar;
- el nombre completo de la cuenta robot — se enmascara (`SRV\ro***1`).

Qué sí se registra, en JSON estructurado: `execution_id`, `session_id`, usuario
enmascarado, evento, estado, duración, PID de FreeRDP, PID del executor, código
Win32 y su texto vía `FormatMessage`.

El estado persistido en `%ProgramData%\RobotRunner\state` contiene **sólo**
campos no sensibles: ni la línea de comandos ni los argumentos.

## ACL de los named pipes

### Pipe del executor (uno por ejecución)

SDDL generada:

```
O:SY G:SY D:P (D;;FA;;;AN) (A;;FA;;;SY) (A;;0x00120183;;;<SID del robot>)
```

- `O:SY G:SY` — el objeto pertenece a SYSTEM. El cliente lo comprueba antes de
  enviar nada (`verify_pipe_server_is_system`), lo que frustra a un usuario sin
  privilegios que creara el pipe primero para capturar el payload.
- `D:P` — DACL protegida, sin herencia.
- `(D;;FA;;;AN)` — deniega explícitamente el inicio de sesión anónimo.
- `(A;;FA;;;SY)` — control total sólo para SYSTEM.
- `0x00120183` para la cuenta robot: `READ_CONTROL | SYNCHRONIZE |
  FILE_READ_DATA | FILE_WRITE_DATA | FILE_READ_ATTRIBUTES |
  FILE_WRITE_ATTRIBUTES`.

Lo que **no** se concede a la cuenta robot es tan importante como lo que sí:

| Derecho excluido | Por qué |
|---|---|
| `FILE_CREATE_PIPE_INSTANCE` (0x4) | En un pipe, `FILE_APPEND_DATA` **es** "crear una instancia nueva". Concederlo dejaría al robot crear un pipe con el mismo nombre e interceptar el siguiente trabajo. |
| `WRITE_DAC` (0x40000) | Reescribir la ACL |
| `WRITE_OWNER` (0x80000) | Tomar posesión |

Por eso el cliente abre el pipe pidiendo **exactamente** `0x00120183` y no
`GENERIC_READ | GENERIC_WRITE`: los genéricos incluyen implícitamente
`FILE_APPEND_DATA` y la apertura fallaría con `ERROR_ACCESS_DENIED`.

Además: `FILE_FLAG_FIRST_PIPE_INSTANCE` hace que la creación falle si el nombre
ya está ocupado, `PIPE_REJECT_REMOTE_CLIENTS` bloquea el acceso por SMB, y el
servidor **impersona al cliente** (`ImpersonateNamedPipeClient`) para comparar su
SID con el de la cuenta robot esperada antes de intercambiar nada.

### Pipe de control

Igual, pero con `BA` (Administradores locales) añadido, porque el controlador
existente no corre como SYSTEM. Se puede restringir a sólo SYSTEM vaciando
`service.control_allowed_sids` en la configuración.

## Validación del protocolo

Cada extremo declara qué mensajes acepta del otro:

- del servicio: `start`, `cancel`, `ack`;
- del executor: `started`, `heartbeat`, `log`, `completed`, `failed`, `ack`.

Un executor comprometido no puede inyectar un `cancel`. Además se valida la
versión del protocolo, que el `execution_id` coincida, y que la longitud
declarada del frame no exceda 8 MiB (un prefijo hostil no puede agotar memoria).

## Certificados RDP

Tres modos:

- `verify` (por defecto) — FreeRDP valida el certificado del host y aborta si no
  es de confianza. Es lo correcto en producción.
- `tofu` — confianza al primer uso, fijada en el `known_hosts2` de FreeRDP.
- `ignore_development` — **desactiva la validación**. Requiere, además de
  ponerlo en el YAML, un opt-in explícito en código
  (`allow_development_certificate_bypass=True`). Sin ese doble consentimiento
  se lanza `RdpCertificateError`. Cuando se activa, se registra un `WARNING`.

Aunque la conexión sea a `localhost`, desactivar la validación no es inocuo: un
proceso local podría interponerse en el puerto y capturar la contraseña. En
producción, instala un certificado válido en el RD Session Host.

## Licenciamiento — riesgo real

Esto es un riesgo de cumplimiento, no técnico, y conviene que quede escrito.

1. **Cada robot concurrente consume una CAL de RDS.** Cinco robots en paralelo
   necesitan cinco CALs (Per User o Per Device según el modo). Es un coste
   recurrente.
2. **Sin el rol RDS** sólo hay 2 sesiones administrativas y un periodo de gracia
   de 120 días. Al expirar, las conexiones se rechazan y verás
   `RdpLicensingError`.
3. **En Windows 10/11 esto no es viable** para varios robots. Los mecanismos que
   levantan el límite (RDP Wrapper, `termsrv.dll` parcheado) violan los términos
   de licencia de Windows. Robot Runner no los implementa ni los soporta.
4. **FreeRDP es Apache-2.0**, compatible con uso comercial; hay que conservar el
   aviso de licencia si redistribuyes el binario.

## Endurecimiento recomendado

- Cuentas robot **no administradoras**, una por robot.
- Restringir las ACL de `%ProgramData%\RobotRunner` a SYSTEM y Administradores
  (los logs y el estado no llevan secretos, pero sí topología).
- Restringir `%ProgramData%\RobotRunner\credentials` si usas el backend DPAPI.
- Dejar `manage_only_owned_sessions: true`.
- Considerar vaciar `service.control_allowed_sids` para que sólo SYSTEM pueda
  enviar órdenes.
- Rotar las contraseñas de las cuentas robot y volver a registrarlas con
  `register_credentials.py add --force`.
- Vigilar en el registro de eventos de la aplicación los eventos
  `service.privileges_missing` y `ipc.peer_validation_failed`.

## Hallazgo en el repositorio actual

Ajeno a este subsistema, pero conviene señalarlo: **`config.json` está versionado
en git y contiene un `token` y una `license_key` en texto plano**
(`token`/`license_key` = `M32P04WU…`). Cualquiera con acceso al repositorio los
tiene. Recomendación: rotarlos, sacarlos del fichero versionado (variables de
entorno o el propio credential store) y añadir `config.json` a `.gitignore`
dejando un `config.example.json`. No lo he modificado porque queda fuera del
alcance de este trabajo y borrar credenciales activas rompería tu despliegue.
