# Arquitectura — Sesiones RDP desatendidas

> **Nota sobre la ubicación**: pediste `docs/architecture.md`, pero el repositorio
> ya tiene un **directorio** `docs/architecture/`. Para no crear una colisión
> confusa, este subsistema documenta en `docs/rdp-sessions/`. El resto de nombres
> (`windows-requirements.md`, `security.md`, `troubleshooting.md`) se respeta.

## El problema

Robot Runner ejecuta robots con `executors/server.py`. Cuando el worker corre
como servicio de Windows, corre en la **sesión 0**, que desde Windows Vista es
**no interactiva**: no tiene escritorio visible, no hay estación de ventanas con
la que interactuar. Selenium, PyAutoGUI y pywinauto necesitan un escritorio real
(`WinSta0\Default`). En sesión 0 fallan con pantalla negra, capturas en blanco,
`SetForegroundWindow` sin efecto o `DevToolsActivePort file doesn't exist`.

La solución que usa UiPath en modo unattended —y la que se implementa aquí— es
crear una **sesión de Windows legítima** para una cuenta robot y lanzar la
automatización *dentro* de esa sesión.

## Cómo se crea la sesión

El servidor abre una conexión RDP **contra sí mismo** con FreeRDP
(`wfreerdp.exe /v:localhost`). Windows crea una sesión de Remote Desktop
Services normal, con su `winlogon`, su perfil y su escritorio. No se parchea
`termsrv.dll`, no se usa RDP Wrapper y no se elude ningún límite: en Windows
Server esto consume una CAL de RDS exactamente igual que si un humano se
conectase.

El proceso `wfreerdp.exe` se mantiene vivo durante todo el trabajo. Si se cierra,
la sesión pasa a `Disconnected`: el escritorio sigue existiendo, pero deja de
renderizarse, y algunas automatizaciones basadas en píxeles fallan. Por eso el
supervisor vigila el proceso.

## Diagrama

```mermaid
flowchart TB
    subgraph Session0["Sesión 0 — no interactiva (servicio)"]
        direction TB
        CTRL["Controlador existente<br/>api/ + executors/tasks.py (Celery)"]
        PIPE_CTRL{{"Named pipe<br/>\\.\pipe\RobotRunnerControl<br/>ACL: SYSTEM + Administrators"}}
        SVC["service/robot_runner_service.py<br/><b>LocalSystem</b>"]
        ORCH["service/session_orchestrator.py<br/>RobotSessionManager"]
        LOCKS["service/locks.py<br/>lock por usuario + por session id"]
        STATE["service/state_store.py<br/>estado no sensible (ProgramData)"]
        CRED["security/credential_store.py<br/>Credential Manager / DPAPI"]
        RDPM["rdp/local_rdp_manager.py"]
        SESS["windows/session_manager.py<br/>WTSEnumerateSessions"]
        LAUNCH["windows/process_launcher.py<br/>CreateProcessAsUser"]
    end

    subgraph SessionN["Sesión N — RDP interactiva (WinSta0\\Default)"]
        direction TB
        EXEC["executor/executor.py<br/>cuenta robot01"]
        ROBOT["main.py del robot<br/>Selenium / PyAutoGUI / pywinauto"]
        SHELL["explorer.exe"]
    end

    FRDP["wfreerdp.exe<br/>/v:localhost — se mantiene vivo"]
    WIN["Remote Desktop Services<br/>(termsrv, winlogon)"]
    PIPE_EXEC{{"Named pipe por ejecución<br/>ACL: SYSTEM + robot01"}}

    CTRL -->|"1. start_execution (JSON)"| PIPE_CTRL --> SVC --> ORCH
    ORCH --> LOCKS
    ORCH --> STATE
    ORCH -->|"2. lee la contraseña"| CRED
    CRED -.->|"Secret en memoria, se pone a cero"| RDPM
    ORCH -->|"3. connect()"| RDPM
    RDPM -->|"4. lanza (contraseña por stdin)"| FRDP
    FRDP -->|"5. RDP a 127.0.0.1:3389"| WIN
    WIN ==>|"6. crea la sesión"| SessionN
    ORCH -->|"7. detecta la sesión nueva"| SESS
    SESS -.->|"WTSQuerySessionInformation"| WIN
    SESS -->|"8. espera Active + token + shell"| SHELL
    ORCH -->|"9. WTSQueryUserToken + CreateProcessAsUser"| LAUNCH
    LAUNCH ==>|"lpDesktop = WinSta0\\Default"| EXEC
    EXEC <-->|"10. start/started/heartbeat/log/cancel/completed"| PIPE_EXEC
    PIPE_EXEC <--> ORCH
    EXEC -->|"11. lanza y supervisa"| ROBOT
    ORCH -->|"12. keep / disconnect / logoff"| SESS

    classDef s0 fill:#e8eef7,stroke:#4a6fa5,color:#1a2b42
    classDef sn fill:#e9f5ec,stroke:#4a8f5f,color:#17321f
    classDef ext fill:#f7f0e8,stroke:#a5814a,color:#42311a
    class CTRL,SVC,ORCH,LOCKS,STATE,CRED,RDPM,SESS,LAUNCH,PIPE_CTRL s0
    class EXEC,ROBOT,SHELL sn
    class FRDP,WIN,PIPE_EXEC ext
```

## Módulos

| Módulo | Responsabilidad | Depende de Win32 |
|---|---|---|
| `models/` | Dataclasses tipadas + jerarquía de excepciones | no |
| `security/redaction.py` | `Secret`, redacción central de secretos | no |
| `security/credential_store.py` | Credential Manager / DPAPI | sí |
| `windows/win32_defs.py` | Constantes, structs y prototipos ctypes | sí |
| `windows/_win32.py` | Fachada fina y *mockeable* sobre Win32 | sí |
| `windows/privileges.py` | `SeTcbPrivilege`, `SeAssignPrimaryToken…`, `SeIncreaseQuota…` | sí |
| `windows/session_manager.py` | Enumerar / esperar / desconectar / cerrar sesiones | sí |
| `windows/process_launcher.py` | `CreateProcessAsUser` en `WinSta0\Default` | sí |
| `rdp/freerdp_capabilities.py` | Detección de capacidades vía `/help` | no |
| `rdp/local_rdp_manager.py` | Lanzar y supervisar `wfreerdp.exe` | no |
| `ipc/framing.py` | Framing JSON con longitud delimitada | no |
| `ipc/messages.py` | Tipos de mensaje y validación | no |
| `ipc/pipe_security.py` | Nombres de pipe y DACL (SDDL) | parcial |
| `ipc/named_pipe.py` | Transporte overlapped con timeouts | sí |
| `executor/executor.py` | Proceso dentro de la sesión interactiva | sí |
| `service/session_orchestrator.py` | El flujo completo, la API pública | no |
| `service/control_channel.py` | Canal de órdenes del controlador | no |
| `service/robot_runner_service.py` | Servicio Windows (pywin32) | sí |

**Todo el acceso a Win32 pasa por `windows/_win32.py`.** Eso es lo que permite
que los tests unitarios corran en cualquier sistema operativo con mocks, y que
el manejo de `GetLastError` y `FormatMessage` esté en un único sitio.

## Flujo de ejecución

1. El servicio recibe la solicitud por el pipe de control.
2. Valida usuario, ejecutable, script, argumentos y configuración. **Rechaza
   argumentos con nombre de secreto** (`password`, `token`, …): el executor los
   registra en su log.
3. Toma el lock del usuario robot (falla rápido si otra ejecución lo tiene).
4. Enumera las sesiones con `WTSEnumerateSessions`.
5. Aplica `existing_session_policy`:
   - `reuse` — reutiliza una sesión `Active`; si está `Disconnected`, reconecta
     con FreeRDP para que vuelva a haber un escritorio renderizado.
   - `fail` — aborta con `SessionAlreadyInUseError`.
   - `recreate` — cierra la sesión existente y crea una nueva.
6. Si no hay sesión, lanza FreeRDP contra `localhost`.
7. Espera a detectar una sesión **nueva** del usuario comparando el mapa
   `session_id → usuario` de antes y después (los ids se reciclan).
8. Espera a que la sesión esté `Active`.
9. Espera a que `WTSQueryUserToken` funcione **y** a que el shell esté arrancado.
10. Toma el lock de la sesión (una sola automatización de UI por escritorio) y
    lanza el executor con `CreateProcessAsUser`.
11. Handshake por named pipe: `started` → `start`.
12. Supervisa en bucle: proceso FreeRDP, estado de la sesión, proceso executor,
    heartbeat y timeout del trabajo.
13. Si FreeRDP muere: con `auto_reconnect` se comprueba si la sesión sobrevive
    (normalmente sí, queda `Disconnected`) y se continúa; sin él, se falla.
14. Aplica `completion_policy`: `keep`, `disconnect` o `logoff`.
15. Limpia executor, endpoint, pipe, FreeRDP, locks y secretos, en ese orden.
16. Persiste sólo información no sensible para recuperación tras reinicio.

## API

```python
from service import RobotSessionManager, load_config

manager = RobotSessionManager(load_config())

execution = manager.start_execution(
    windows_user=r"MACHINE\robot01",
    command=[
        r"C:\RobotRunner\.venv\Scripts\python.exe",
        r"C:\Robots\invoice_robot\main.py",
    ],
    arguments={"execution_id": "abc-123"},
)

result = execution.wait(timeout=3600)

execution.cancel()
manager.disconnect(execution.session_id)
manager.logoff(execution.session_id)
manager.list_sessions()
manager.get_execution_status(execution.execution_id)
```

`start_execution` devuelve inmediatamente; el trabajo corre en un hilo. Si
`arguments` incluye `execution_id`, se usa como identificador.

## Concurrencia

- Un lock **por usuario robot**: dos órdenes para `robot01` nunca crean dos
  sesiones a la vez. La segunda falla con `SessionAlreadyInUseError`.
- Un lock **por session id**: nunca dos trabajos visuales en un mismo escritorio.
- Los locks son doble: `threading.Lock` en proceso + fichero con `O_EXCL` en
  `%ProgramData%\RobotRunner\locks`. El fichero registra PID y `boot_id`.
- Tras un reinicio, `recover_after_restart()` recupera los locks abandonados:
  se reclama un lock si la máquina rebotó o si el proceso dueño ya no existe
  (con un periodo de gracia `stale_lock_seconds`). **Nunca** se libera un lock
  cuyo proceso dueño sigue vivo.
- `manage_only_owned_sessions` (por defecto `true`) impide desconectar o cerrar
  sesiones que Robot Runner no creó.

## Recuperación tras reinicio

Al arrancar, el servicio:
1. reclama los locks huérfanos,
2. marca como `failed` con `error_code=service_restarted` las ejecuciones que
   quedaron a medias,
3. purga registros terminales antiguos.

Deliberadamente **no** mata los procesos FreeRDP o executor huérfanos: sólo se
terminan procesos creados y aún rastreados por esta instancia. Los huérfanos se
registran para que un operador decida.
