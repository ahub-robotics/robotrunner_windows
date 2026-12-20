# Diagnóstico de problemas

## Empieza siempre por aquí

```powershell
python tests\manual\diagnose_rdp_session.py
```

Comprueba, sin crear ni cerrar ninguna sesión: edición de Windows, versión de
Python, pywin32, configuración, directorios de trabajo, listener RDP,
`fDenyTSConnections`, modo de licenciamiento RDS, privilegios del token, sesión
actual, enumeración de sesiones, FreeRDP y sus capacidades, rutas del executor y
acceso al credential store.

Sale con código 1 si hay algo bloqueante. Con `--json` para procesarlo.

Los logs estructurados están en `%ProgramData%\RobotRunner\logs\rdp-sessions.log`
(una línea JSON por evento) y los eventos importantes en el registro de eventos
de la aplicación, origen `RobotRunnerRdp`.

---

## Códigos de error de Windows

### Error 1314 — `ERROR_PRIVILEGE_NOT_HELD`

> *El cliente no dispone de un privilegio requerido.*

`CreateProcessAsUser` falló porque al token le falta
**`SeAssignPrimaryTokenPrivilege`** o **`SeIncreaseQuotaPrivilege`**.

Casi siempre significa que **el servicio no corre como `LocalSystem`**.

```powershell
sc.exe qc RobotRunnerRdp        # SERVICE_START_NAME debe ser LocalSystem
sc.exe config RobotRunnerRdp obj= LocalSystem
Restart-Service RobotRunnerRdp
```

Comprueba el estado real:

```powershell
python tests\manual\diagnose_rdp_session.py --json | ConvertFrom-Json |
    Select-Object -ExpandProperty checks |
    Where-Object name -in 'identity','privileges'
```

Ojo con un matiz: los privilegios pueden estar **presentes** en el token pero
**deshabilitados**. El servicio los habilita con `AdjustTokenPrivileges` al
arrancar y verifica `GetLastError() != ERROR_NOT_ALL_ASSIGNED` inmediatamente
después, tal y como documenta Microsoft. Si aparecen en `not_enabled`, una
directiva local los está bloqueando.

### Error 5 — `ERROR_ACCESS_DENIED`

Aparece en tres sitios distintos y significa cosas distintas:

**En `CreateProcessAsUser`** — el token no tiene acceso a la estación/escritorio
destino, o una directiva restringe la sesión. Verifica que la cuenta robot puede
iniciar sesión por RDP y que no hay una GPO de bloqueo de escritorio.

**En `CreateNamedPipe`** — otro proceso ya posee ese nombre de pipe. Como usamos
`FILE_FLAG_FIRST_PIPE_INSTANCE`, esto es una **detección deliberada de
squatting**. Busca el proceso:

```powershell
Get-ChildItem \\.\pipe\ | Where-Object Name -like 'RobotRunner*'
```

**En `CreateFile` desde el executor** — la ACL del pipe no incluye a la cuenta
robot, o se están pidiendo más derechos de los concedidos. Recuerda:
`GENERIC_READ | GENERIC_WRITE` implica `FILE_APPEND_DATA`, que en un pipe es
"crear instancia" y **no se concede a propósito**. El cliente pide exactamente
`0x00120183`.

### Error 1008 — `ERROR_NO_TOKEN`

> *Se ha intentado hacer referencia a un token que no existe.*

`WTSQueryUserToken` no encontró token para esa sesión. La sesión existe pero
**todavía no hay un usuario con el logon completo**: se llamó demasiado pronto.

El orquestador ya espera con `wait_for_session_ready`, que exige token **y**
shell antes de lanzar. Si aun así ocurre, sube el margen:

```yaml
sessions:
  session_ready_timeout_seconds: 180
```

También aparece si la sesión pasó a `Disconnected` entre la comprobación y el
lanzamiento, o si el servicio no tiene `SeTcbPrivilege`.

### Error 1326 — `ERROR_LOGON_FAILURE`

Credenciales incorrectas. Verifica la que está registrada:

```powershell
python tests\manual\register_credentials.py verify --user "MACHINE\robot01"
```

Si es legible pero FreeRDP la rechaza, la contraseña almacenada está
desactualizada (¿caducó y se cambió?). Vuelve a registrarla con `add --force`.

---

## Problemas de RDP y FreeRDP

### `RdpUnavailableError`: "supports neither /args-from:stdin nor /from-stdin"

La build de FreeRDP instalada no permite entregar la contraseña fuera de la
línea de comandos. Robot Runner **se niega a conectar** en vez de exponerla.

Instala FreeRDP 3.x (recomendado) o 2.4+. Comprueba:

```powershell
& "C:\Program Files\FreeRDP\wfreerdp.exe" /help | Select-String "args-from|from-stdin"
```

### `RdpAuthenticationError`

FreeRDP devolvió `ERRCONNECT_LOGON_FAILURE`, `ACCOUNT_LOCKED_OUT`,
`PASSWORD_EXPIRED` o similar. Además de la contraseña, revisa:

- ¿la cuenta está bloqueada o caducada?
- ¿tiene "Permitir el inicio de sesión a través de Servicios de Escritorio
  remoto"?
- ¿la contraseña debe cambiarse en el próximo inicio de sesión? Eso impide el
  logon desatendido: pon `PasswordNeverExpires`.

No se reintenta: un fallo de autenticación no se arregla solo, y reintentar
bloquearía la cuenta.

### `RdpCertificateError`

FreeRDP no pudo validar el certificado del RD Session Host. En producción,
instala un certificado de confianza. Para una prueba, y **sólo** para eso:

```yaml
rdp:
  certificate_mode: "ignore_development"
```

…que además requiere pasar `allow_development_certificate_bypass=True` al crear
el `RobotSessionManager`. El doble consentimiento es intencionado.

### `RdpLicensingError`

Licenciamiento de RDS. Comprueba el rol, el servidor de licencias, el modo y que
haya CALs disponibles. Si el periodo de gracia de 120 días expiró, no hay atajo
técnico: hay que licenciar. Ver `windows-requirements.md`.

### `RdpConnectionTimeoutError` / `SessionNotCreatedError`

FreeRDP arrancó pero no apareció ninguna sesión nueva. Mira la cola de salida de
FreeRDP en el log (`detail.output`). Causas frecuentes:

- el listener no escucha → `Test-NetConnection localhost -Port 3389`;
- una GPO impide el logon remoto de esa cuenta;
- el servidor está en el límite de sesiones (sin rol RDS: 2);
- el perfil del usuario tarda más que el timeout (perfiles roaming grandes).

Sube `sessions.session_appear_timeout_seconds`.

### FreeRDP muere durante el trabajo

Con `auto_reconnect: true` se comprueba si la sesión de Windows sobrevive
(normalmente sí, queda `Disconnected`) y el trabajo continúa. Con `false`, se
falla inmediatamente.

Importante: una sesión `Disconnected` **conserva el escritorio**, pero deja de
renderizarse. La automatización basada en handles (pywinauto, Selenium) sigue
funcionando; la basada en píxeles o capturas (PyAutoGUI con `locateOnScreen`)
puede fallar. Si tu robot depende de píxeles, usa `auto_reconnect: false` para
que un cliente caído sea un fallo explícito.

---

## Problemas dentro de la sesión

### Escritorio negro / capturas en blanco

Casi siempre significa que el proceso **no está en `WinSta0\Default`**.
Comprueba, como la cuenta robot y dentro de la sesión:

```powershell
python C:\RobotRunner\executor\executor.py --self-test
```

Debe mostrar `"interactive": true` y un `session_id` distinto de 0. Si sale 0,
el proceso está en la sesión 0 y la automatización gráfica no puede funcionar.

Otras causas:
- la sesión está `Disconnected` (ver arriba);
- el escritorio está bloqueado por una GPO de inactividad;
- se lanzó antes de que `explorer.exe` estuviera listo → mantén
  `sessions.require_shell: true`.

### `DevToolsActivePort file doesn't exist` (Chrome / Selenium)

Chrome no arrancó. En este contexto las causas típicas son:

1. **Se ejecuta en la sesión 0.** Chrome necesita un escritorio. Confirma con
   `--self-test`.
2. **El perfil de usuario no está cargado.** Chrome escribe en
   `%LOCALAPPDATA%\Google\Chrome\User Data`. Si `%LOCALAPPDATA%` no está bien
   definido, falla. Mantén `executor.load_user_profile: true`; el executor
   construye el entorno con `CreateEnvironmentBlock` a partir del token real del
   usuario.
3. **Directorio de usuario en conflicto.** Dos robots con el mismo
   `--user-data-dir` chocan. Da a cada robot su propio directorio:
   ```python
   options.add_argument(rf"--user-data-dir=C:\Robots\profiles\{execution_id}")
   ```
4. **Restos de una ejecución anterior.** El executor mata el árbol de procesos al
   cancelar, pero un `chrome.exe` huérfano de un fallo previo puede bloquear el
   perfil.
5. **`--no-sandbox`**: en una sesión RDP normal no debería hacer falta. Si sólo
   funciona con él, probablemente sigues en la sesión 0 — arregla eso en vez de
   desactivar el sandbox.

### El executor no conecta al pipe (`ExecutorStartError`)

El proceso arrancó pero no llegó al pipe dentro de
`rdp.executor_start_timeout_seconds`. El error incluye `executor_exit_code`.

- **exit 2** — faltan argumentos (no debería ocurrir).
- **exit 3** — está en la sesión 0.
- **exit 4** — no pudo abrir el pipe: revisa la ACL y el error 5 de arriba.
- **`None`** (sigue vivo) — el intérprete tarda en arrancar; sube el timeout.
- **el proceso no existe** — `executor.python_executable` o `executor.script` no
  existen *para la cuenta robot*. Un venv en el perfil de otro usuario no es
  legible. Ponlo en una ruta accesible, p. ej. `C:\RobotRunner\.venv`.

Verifícalo manualmente iniciando sesión como el robot y ejecutando `--self-test`.

### `ExecutorHeartbeatTimeoutError`

El executor dejó de latir durante más de `heartbeat_timeout_seconds`. El robot
se termina junto con su árbol de procesos.

- Si el robot bloquea el hilo principal del executor con trabajo pesado, sube
  `heartbeat_timeout_seconds` (el latido va en un hilo aparte, pero el GIL puede
  retrasarlo bajo carga extrema).
- Si el executor murió, mira `executor_exit_code` en el detalle del error.
- Si la sesión se cerró bajo sus pies, verás `SessionDisconnectedError` antes.

### `SessionAlreadyInUseError`

Dos casos, distinguibles por el detalle:

- **lock de usuario** — otra ejecución ya está usando esa cuenta robot. Es el
  comportamiento correcto: una cuenta, una sesión, un trabajo. Para
  concurrencia, usa cuentas distintas (`robot01`, `robot02`, …).
- **lock de sesión** — ya hay una automatización de UI en ese escritorio. Dos
  robots peleándose por el foco en la misma pantalla no funciona.

Si el lock quedó huérfano tras un cierre brusco, el servicio lo recupera al
arrancar. Para inspeccionarlo:

```powershell
Get-ChildItem C:\ProgramData\RobotRunner\locks
Get-Content C:\ProgramData\RobotRunner\locks\*.lock | ConvertFrom-Json
```

Un lock **nunca** se libera si su proceso dueño sigue vivo, a propósito.

### "refusing to logoff a session Robot Runner did not create"

Protección de `manage_only_owned_sessions`. Robot Runner sólo cierra sesiones
que creó él. Si de verdad quieres gestionar sesiones ajenas:

```yaml
sessions:
  manage_only_owned_sessions: false
```

Piénsalo dos veces: con esto puedes tirar la sesión de un administrador.

---

## Problemas del servicio

### El servicio no arranca

```powershell
Get-EventLog -LogName Application -Source RobotRunnerRdp -Newest 20
python -m service.robot_runner_service console   # en primer plano
```

En modo consola los errores de configuración se ven directamente.

### La configuración no se aplica

Orden de búsqueda:

1. `%ROBOT_RUNNER_RDP_CONFIG%`
2. `%ProgramData%\RobotRunner\rdp_session.yaml`
3. `<repo>\config\rdp_session.yaml`
4. `<repo>\config\rdp_session.example.yaml`

El log de arranque dice cuál cargó (`config.loaded`, campo `path`). Si no
encuentra ninguna, avisa y usa los valores por defecto.

### "the configuration file must not contain credentials"

Has puesto una clave con pinta de secreto en el YAML. Quítala y registra la
contraseña en el credential store. El detalle del error dice qué clave es.

### El controlador no llega al servicio

```powershell
python -c "from service.control_channel import ControlClient; print(ControlClient().ping())"
```

Si falla:
- ¿está el servicio arrancado?
- ¿corres como administrador? El pipe de control admite SYSTEM y `BA`.
- ¿coincide `service.control_pipe_name` con `ROBOT_RUNNER_CONTROL_PIPE`?

### Los trabajos siguen ejecutándose en la sesión 0

La ruta RDP es **opcional y está desactivada por defecto**. Actívala:

```powershell
$env:ROBOT_RUNNER_USE_RDP_SESSION = "1"
$env:ROBOT_RUNNER_RDP_USER = "MACHINE\robot01"
```

o pasa `"use_rdp_session": true` y `"windows_user"` en el payload del trabajo.

---

## Referencia rápida de excepciones

| Excepción | Significado | Primer sitio donde mirar |
|---|---|---|
| `RdpUnavailableError` | FreeRDP ausente/inservible o RDP inalcanzable | diagnóstico, puerto 3389 |
| `RdpAuthenticationError` | Credenciales rechazadas | `register_credentials verify` |
| `RdpCertificateError` | Certificado no validado | certificado del RD host |
| `RdpLicensingError` | Licenciamiento RDS | rol RDS y CALs |
| `RdpConnectionTimeoutError` | FreeRDP no llegó a estado usable | salida de FreeRDP en el log |
| `SessionNotCreatedError` | No apareció sesión nueva / perfil no cargó | timeouts, GPO de logon |
| `SessionAlreadyInUseError` | Lock de usuario o de sesión | directorio `locks` |
| `SessionDisconnectedError` | La sesión desapareció | GPO de tiempo límite |
| `ExecutorStartError` | El executor no arrancó o no conectó | `executor_exit_code` |
| `ExecutorHeartbeatTimeoutError` | Sin latido | log del robot |
| `MissingWindowsPrivilegeError` | Faltan privilegios | correr como LocalSystem |
| `CredentialStoreError` | Store inaccesible | backend y cuenta que registró |

Todas incluyen `win32_code`, el texto de `FormatMessage` y un `details`
estructurado. Ninguna contiene contraseñas.
