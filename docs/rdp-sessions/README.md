# Sesiones RDP desatendidas — Robot Runner

Permite que Robot Runner cree, mantenga, supervise y cierre sesiones RDP locales
en un Windows Server, de forma que los robots con interfaz gráfica (Selenium,
PyAutoGUI, pywinauto) se ejecuten en un escritorio real y no en la sesión 0.

## Documentación

| Documento | Contenido |
|---|---|
| [architecture.md](architecture.md) | Diseño, diagrama Mermaid, flujo de 16 pasos, API, concurrencia |
| [windows-requirements.md](windows-requirements.md) | Requisitos, instalación del servicio, credenciales, RDS, Windows 10/11 vs Server, sesión 0 |
| [security.md](security.md) | Modelo de amenazas, manejo de secretos, ACL de pipes, certificados, licenciamiento |
| [troubleshooting.md](troubleshooting.md) | Errores 1314 / 5 / 1008, timeouts, escritorio negro, `DevToolsActivePort` |

## Puesta en marcha (resumen)

```powershell
# 1. Requisitos: RDP habilitado, rol RDS, FreeRDP instalado, cuenta robot creada
python tests\manual\diagnose_rdp_session.py

# 2. Configuración
copy config\rdp_session.example.yaml C:\ProgramData\RobotRunner\rdp_session.yaml
notepad C:\ProgramData\RobotRunner\rdp_session.yaml

# 3. Credencial del robot (se pide por consola, nunca por argumento)
python tests\manual\register_credentials.py add --user "MACHINE\robot01"

# 4. Servicio (como LocalSystem)
python -m service.robot_runner_service install --startup auto
python -m service.robot_runner_service start

# 5. Comprobar
python -c "from service.control_channel import ControlClient; print(ControlClient().ping())"
```

## Integración con la aplicación HTTP

En `config.json`, activa el despacho RDP y define la cuenta de Windows (la
contraseña no se guarda en este archivo):

```json
{
  "use_rdp_session": true,
  "rdp_windows_user": "MACHINE\\robot01"
}
```

Para cerrar la sesión al finalizar cada ejecución, conserva esta política en
`config/rdp_session.yaml`:

```yaml
sessions:
  completion_policy: logoff
```

Después de registrar las credenciales, instala tanto la API/worker como el
gestor de sesiones desde PowerShell elevado:

```powershell
python tests\manual\register_credentials.py --user "MACHINE\robot01"
.\installers\windows\install_rdp_services.ps1
```

El único servicio `RobotRunner` aloja la API, el worker y el gestor RDP. Una
petición `POST /run` se prepara en el worker, se envía al gestor RDP interno,
se ejecuta en el escritorio interactivo y finalmente se hace logoff.

## Uso

```python
from service import RobotSessionManager, load_config

manager = RobotSessionManager(load_config())
execution = manager.start_execution(
    windows_user=r"MACHINE\robot01",
    command=[r"C:\RobotRunner\.venv\Scripts\python.exe",
             r"C:\Robots\invoice_robot\main.py"],
    arguments={"execution_id": "abc-123"},
)
result = execution.wait(timeout=3600)
```

## Integración con el Robot Runner existente

Está **desactivada por defecto**; nada del flujo actual cambia sin opt-in:

```powershell
$env:ROBOT_RUNNER_USE_RDP_SESSION = "1"
$env:ROBOT_RUNNER_RDP_USER = "MACHINE\robot01"
```

o por trabajo, en el payload: `{"use_rdp_session": true, "windows_user": "..."}`.

## Tests

```powershell
# Unitarios: 281 tests, sin Windows, con mocks de Win32
python -m pytest tests/rdp -q

# Integración en Windows (sólo lectura; no crea ni cierra sesiones)
$env:ROBOT_RUNNER_WINDOWS_INTEGRATION = "1"
python -m pytest tests/integration/test_windows_rdp.py -m windows_integration -q

# Sesión real (consume una CAL de RDS y hace logon de verdad)
$env:ROBOT_RUNNER_RDP_LIVE = "1"
$env:ROBOT_RUNNER_TEST_USER = "MACHINE\robot01"
python -m pytest tests/integration/test_windows_rdp.py -m windows_integration -q
```

## Lo que este subsistema NO hace

- No parchea ni sustituye `termsrv.dll`.
- No usa RDP Wrapper ni ningún mecanismo para eludir límites de sesión.
- No usa PsExec ni herramientas externas para lanzar procesos.
- No usa `cmdkey`, ficheros `.rdp` con contraseña, ni autologon.
- No pasa la contraseña por línea de comandos: si FreeRDP no admite stdin,
  aborta.
- No desactiva la validación de certificados salvo doble opt-in explícito.
- No termina sesiones o procesos que no haya creado o adoptado.
