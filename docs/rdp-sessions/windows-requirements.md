# Requisitos de Windows

## Sistemas soportados

| Sistema | Estado | Nota |
|---|---|---|
| Windows Server 2019 | Soportado | |
| Windows Server 2022 | Soportado | Probado en esta máquina |
| Windows Server 2025 | Soportado | Mismas APIs; sin cambios conocidos |
| Windows 10 / 11 | **No apto para producción** | Ver más abajo |

### Windows 10/11 frente a Windows Server

Esta es la diferencia que hay que entender antes de nada.

**Windows Server** con el rol *Remote Desktop Session Host* admite **múltiples
sesiones interactivas simultáneas**. Puedes tener la consola, tu sesión de
administración y varias cuentas robot, todas con su escritorio, a la vez. Eso es
lo que hace viable el modo unattended con varios robots concurrentes.

**Windows 10/11** admite **una sola sesión interactiva**. Cuando Robot Runner
abre una sesión RDP para `robot01`, Windows **desconecta** al usuario que
estuviera en la consola. Y al revés: si alguien se sienta en la máquina, tira la
sesión del robot y el trabajo se cae.

Existen parches de terceros (RDP Wrapper, versiones modificadas de
`termsrv.dll`) que levantan ese límite. **Robot Runner no los usa, no los
instala y no los soporta**: violan los términos de licencia de Windows y se
rompen en cada actualización acumulativa. Si necesitas robots desatendidos
concurrentes, la respuesta es Windows Server.

En Windows 10/11 el subsistema funciona, pero sólo con **un** robot y aceptando
que la consola se desconecte. El script de diagnóstico lo avisa con `WARN`.

## Sesión 0, sesiones RDP y `WinSta0\Default`

Windows aísla los servicios desde Vista:

- La **sesión 0** contiene los servicios. Tiene una estación de ventanas
  (`Service-0x0-3e7$`) que **no está conectada a ninguna pantalla**. No hay
  escritorio visible, no hay entrada de usuario. Un `screenshot` devuelve negro,
  `SetForegroundWindow` no hace nada, y Chrome falla al arrancar.
- La **sesión 1, 2, N** son sesiones interactivas: consola o RDP. Cada una tiene
  la estación `WinSta0` y, dentro, el escritorio `Default` — el que ve el
  usuario. La ruta completa es `WinSta0\Default`.

Cuando se llama a `CreateProcessAsUser`, el campo `STARTUPINFO.lpDesktop`
determina en qué escritorio arranca el proceso. Si se deja vacío, el proceso
hereda el escritorio del llamante — es decir, el de la **sesión 0**, y la
automatización gráfica no funciona. Por eso `windows/process_launcher.py` fija
siempre:

```python
startup.lpDesktop = r"WinSta0\Default"
```

El token que se usa proviene de `WTSQueryUserToken(session_id)`, así que el
`WinSta0` al que se refiere es el **de esa sesión**, no el de la sesión 0.

El executor comprueba su propia sesión al arrancar y **se niega a ejecutar si
está en la sesión 0** (código de salida 3).

## Requisitos previos

### 1. Habilitar Remote Desktop

```powershell
# Permitir conexiones RDP
Set-ItemProperty -Path 'HKLM:\System\CurrentControlSet\Control\Terminal Server' `
    -Name 'fDenyTSConnections' -Value 0

# Abrir el firewall
Enable-NetFirewallRule -DisplayGroup "Remote Desktop"

# Comprobar que el puerto escucha
Test-NetConnection -ComputerName localhost -Port 3389
```

NLA (Network Level Authentication) puede quedarse activado; FreeRDP lo soporta.

### 2. Rol de Remote Desktop Session Host y licenciamiento

Sin el rol RDS, Windows Server permite **2 sesiones administrativas** y nada
más. Es suficiente para una prueba, no para producción.

```powershell
Install-WindowsFeature -Name RDS-RD-Server -IncludeManagementTools
Restart-Computer
```

Después hay que configurar el servidor de licencias y el modo (Per User o Per
Device) y **tener CALs de RDS válidas**:

```powershell
# Modo de licenciamiento
$ts = Get-WmiObject -Namespace root\CIMV2\TerminalServices `
      -Class Win32_TerminalServiceSetting
$ts.ChangeMode(4)   # 2 = Per Device, 4 = Per User

# Servidor de licencias
$lic = Get-WmiObject -Namespace root\CIMV2\TerminalServices `
       -Class Win32_TSLicenseServer
$lic.SetSpecifiedLicenseServerList("licensing-server.corp.local")
```

Sin licenciamiento configurado hay un **periodo de gracia de 120 días**. Cuando
expira, las conexiones se rechazan y Robot Runner lanza `RdpLicensingError`.

> **Cada robot concurrente consume una CAL de RDS.** Es un coste real de
> licencia, no un detalle técnico. Ver `docs/rdp-sessions/security.md`.

### 3. Cuentas robot

Una cuenta de Windows **distinta por cada robot concurrente**. Compartir cuenta
no funciona: dos sesiones de la misma cuenta se reutilizan entre sí.

```powershell
# Una cuenta local por robot (sin contraseña en el script: pedirla)
$password = Read-Host -AsSecureString "Contraseña para robot01"
New-LocalUser -Name "robot01" -Password $password -PasswordNeverExpires `
    -AccountNeverExpires -Description "Robot Runner unattended robot"

# Permiso para iniciar sesión por Escritorio Remoto
Add-LocalGroupMember -Group "Remote Desktop Users" -Member "robot01"
```

La cuenta necesita el derecho **"Permitir el inicio de sesión a través de
Servicios de Escritorio remoto"** (`SeRemoteInteractiveLogonRight`). Pertenecer
a *Remote Desktop Users* lo concede por defecto; si una GPO lo restringe, hay
que añadirlo explícitamente en `secpol.msc` →
*Directivas locales* → *Asignación de derechos de usuario*.

**No** hace falta que la cuenta sea administrador. No lo hagas administrador si
no lo necesita el robot.

Comprueba también que ninguna GPO fuerce:
- desconexión por inactividad (`Set time limit for active but idle sessions`),
- cierre de sesión al desconectar (`Set time limit for disconnected sessions`),
- pantalla de bloqueo automática, que congela la automatización gráfica.

### 4. FreeRDP para Windows

Descarga una build oficial de FreeRDP para Windows y apunta
`rdp.executable` al `wfreerdp.exe`.

**Requisito imprescindible**: la build debe soportar una de estas dos formas de
recibir la contraseña sin exponerla:

| FreeRDP | Mecanismo |
|---|---|
| 3.x | `/args-from:stdin` — todo el argv llega por stdin |
| 2.4+ | `/from-stdin` — la contraseña llega por stdin |

Robot Runner ejecuta `wfreerdp.exe /help` al arrancar y **aborta con
`RdpUnavailableError`** si no encuentra ninguno de los dos. No hay
*fallback* a `/p:<contraseña>`: cualquier usuario local podría leerla en la
lista de procesos.

Verifícalo con:

```powershell
python tests\manual\diagnose_rdp_session.py
```

### 5. Python 3.11+ y dependencias

```powershell
pip install -r requirements.txt   # incluye pywin32 y PyYAML en Windows
```

`pywin32` sólo se instala en Windows (marcador `sys_platform == "win32"`), así
que el resto de Robot Runner sigue construyéndose en Linux/macOS.

### 6. El servicio debe correr como LocalSystem

`WTSQueryUserToken` requiere **`SeTcbPrivilege`** ("Actuar como parte del
sistema operativo"). Es el privilegio más potente de Windows: quien lo tiene es
efectivamente SYSTEM. No hay forma soportada de dárselo a una cuenta de servicio
normal sin convertirla de facto en SYSTEM, así que el servicio corre como
`LocalSystem` y punto.

Privilegios necesarios, todos presentes en `LocalSystem`:

| Privilegio | Para qué |
|---|---|
| `SeTcbPrivilege` | `WTSQueryUserToken` |
| `SeAssignPrimaryTokenPrivilege` | `CreateProcessAsUser` (error 1314 si falta) |
| `SeIncreaseQuotaPrivilege` | asignar la cuota al usuario destino |

El servicio los habilita al arrancar y registra el resultado. Si no corre como
LocalSystem, lanza `NotRunningAsLocalSystemError` con instrucciones.

## Instalación del servicio

```powershell
# Desde la raíz del repositorio, en una consola de administrador
python -m service.robot_runner_service install --startup auto
python -m service.robot_runner_service start

# Comprobar
Get-Service RobotRunnerRdp
sc.exe qc RobotRunnerRdp     # SERVICE_START_NAME debe ser LocalSystem
```

Para depurar en primer plano (sigue necesitando privilegios de LocalSystem para
lanzar en sesiones):

```powershell
python -m service.robot_runner_service console
```

Otros comandos: `stop`, `restart`, `remove`, `debug`.

El instalador fuerza `LocalSystem` explícitamente. Si necesitas cambiarlo:

```powershell
sc.exe config RobotRunnerRdp obj= LocalSystem
```

## Registrar credenciales

```powershell
# Ejecutar como la MISMA cuenta que corre el servicio
python tests\manual\register_credentials.py add --user "MACHINE\robot01"
python tests\manual\register_credentials.py list
python tests\manual\register_credentials.py verify --user "MACHINE\robot01"
python tests\manual\register_credentials.py remove --user "MACHINE\robot01"
```

La contraseña se pide por consola sin eco. **Nunca** se acepta como argumento de
línea de comandos.

Detalle importante del backend `credential_manager`: el Credential Manager
guarda el secreto bajo la cuenta que lo escribe. Si registras la credencial como
`Administrator`, `LocalSystem` **no** la verá. Dos opciones:

1. registrar como `LocalSystem` (por ejemplo con una tarea programada puntual
   que corra el comando como SYSTEM), o
2. usar el backend `dpapi`, que cifra con `CRYPTPROTECT_LOCAL_MACHINE` y por
   tanto es legible por cualquier cuenta de la máquina, incluida `LocalSystem`:

```powershell
python tests\manual\register_credentials.py --backend dpapi add --user "MACHINE\robot01"
```

y en la configuración:

```yaml
credentials:
  backend: "dpapi"
```

Ten en cuenta el compromiso: `CRYPTPROTECT_LOCAL_MACHINE` significa que
cualquier proceso de la máquina que conozca la entropía puede descifrarlo. La
entropía se deriva del nombre de usuario, así que la protección real es la ACL
del directorio `%ProgramData%\RobotRunner\credentials`. Restríngela.

## Qué no se puede validar fuera de Windows Server

Esto es importante para interpretar los resultados de las pruebas.

**Sí se valida en cualquier sistema** (tests unitarios con mocks, 281 tests):
lógica de enumeración y detección de sesiones nuevas, política de sesión
existente, framing y protocolo del pipe, construcción de la DACL, redacción de
secretos, locks, persistencia de estado, clasificación de errores de FreeRDP,
construcción de argumentos, y el flujo completo del orquestador.

**Sólo se valida en Windows** (suite `windows_integration`): `WTSEnumerateSessions`
real, `WTSQuerySessionInformation`, privilegios del token, `FormatMessage`,
named pipes reales con ACL, Credential Manager y DPAPI.

**Sólo se valida en un Windows Server con RDS, FreeRDP y una cuenta robot
preparada** — y por tanto **no está verificado en este entorno**:

- que `wfreerdp.exe /args-from:stdin` cree efectivamente la sesión;
- el comportamiento real del licenciamiento RDS y sus errores;
- `WTSQueryUserToken` sobre una sesión RDP recién creada;
- `CreateProcessAsUser` con `lpDesktop=WinSta0\Default` en esa sesión;
- que Selenium/PyAutoGUI/pywinauto funcionen dentro de ella;
- el comportamiento de `LoadUserProfile` con un perfil ya cargado por winlogon;
- los tiempos reales de arranque de sesión y perfil.

Estos puntos están cubiertos por el test
`test_create_a_real_session_and_run_the_executor`, que requiere
`ROBOT_RUNNER_RDP_LIVE=1` y una cuenta robot con credencial registrada.
