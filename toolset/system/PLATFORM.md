# Integración de sistema: plataformas y límites

Este documento describe las **83 herramientas** implementadas por `tools/platform.py`,
`tools/platform_services.py`, `tools/platform_operations.py`, `tools/credentials.py` y
`tools/packages.py`. No incluye las herramientas de archivos, procesos, datos o red
de los otros módulos del dominio `system`.

Los nombres de las tablas llevan el prefijo `system_`. La disponibilidad se calcula
al construir el executor y también antes de cada ejecución: sistema operativo,
programa nativo requerido y dependencias Python opcionales. Un backend instalado
no demuestra que la cuenta tenga permisos, que exista una sesión gráfica o que el
servicio del sistema esté activo. Los fallos reales se devuelven como errores; no
se sustituyen por resultados simulados.

## Matriz de capacidades

| Familia y herramientas | macOS | Linux | Windows |
| --- | --- | --- | --- |
| Discos: `list_disks`, `disk_usage`, `list_mounts` | `diskutil`, `shutil.disk_usage`, `mount` | `lsblk`, `shutil.disk_usage`, `findmnt` | CIM mediante PowerShell y `shutil.disk_usage` |
| Recursos montados: `mount_share`, `unmount_share`, `share_status` | `mount`, `umount`; comprobación de ruta/montaje | `mount`, `umount`; comprobación de ruta/montaje | Solo `share_status`; montaje/desmontaje no implementado |
| Acceso: `check_access`, `get_permissions`, `set_permissions` | Acceso y bits POSIX; escritura de modo octal | Acceso y bits POSIX; escritura de modo octal | Acceso y bits que expone Python; usar ACL para modificar permisos |
| Propiedad: `get_owner`, `set_owner` | UID/GID, nombres `pwd`/`grp`, `os.chown` | UID/GID, nombres `pwd`/`grp`, `os.chown` | `Get-Acl` para lectura; `icacls /setowner` para propietario; cambio de grupo no implementado |
| ACL: `get_acl`, `set_acl` | `ls -lde` y `chmod +a/-a` | `getfacl` y `setfacl`, si están instalados | `icacls`; añadir permiso o retirar entradas del principal indicado |
| Atributos extendidos: `get_extended_attributes`, `set_extended_attribute` | API `os.*xattr`, valores base64 | API `os.*xattr`, valores base64 | No implementado mediante esta API; no representa Alternate Data Streams |
| Papelera: `trash_file`, `list_trash`, `restore_from_trash`, `purge_trash_item` | Papelera propia del agente | Papelera propia del agente | Papelera propia del agente |
| Aplicaciones: `list_applications`, `application_status`, `open_application`, `close_application` | Paquetes `.app` en ubicaciones comunes y `Utilities`; `ps`; `open -a`; señales por PID | Archivos `.desktop`; `ps`; ejecutable directo; señales por PID | `Get-StartApps`, `Get-Process`; ejecutable directo; `taskkill` por PID |
| Apertura: `open_file`, `open_url` | `open` | `xdg-open` | `os.startfile` |
| Asociaciones: `get_file_association`, `set_file_association` | `duti`, si está instalado | `xdg-mime`, si está instalado | No implementado |
| Portapapeles: `clipboard_read`, `clipboard_write`, `clipboard_clear`, `clipboard_formats` | `pbpaste`, `pbcopy`; formatos mediante AppleScript | Wayland: `wl-paste`/`wl-copy`; X11: `xclip` | PowerShell; formatos mediante Windows Forms |
| Servicios: `list_services`, `service_status`, `start_service`, `stop_service`, `restart_service` | `launchctl`, dominio de usuario o sistema | `systemctl`, ámbito de usuario o sistema | `sc.exe`; espera de parada y arranque mediante PowerShell para reiniciar |
| Logs de servicios: `read_service_logs` | `log show`, filtro por nombre del proceso | `journalctl`, filtro por unidad | Eventos de `System` que mencionen el nombre del servicio |
| Programaciones: `list_scheduled_jobs`, `get_scheduled_job`, `create_scheduled_job`, `update_scheduled_job`, `delete_scheduled_job`, `run_scheduled_job` | LaunchAgents persistentes gestionados por el agente | No implementado | No implementado |
| Credenciales: `list_credential_refs`, `store_credential`, `check_credential`, `delete_credential` | Variables referenciadas y backend `keyring` disponible | Variables referenciadas y backend `keyring` disponible | Variables referenciadas y backend `keyring` disponible |
| Cifrado: `encrypt_file`, `decrypt_file` | `cryptography` opcional | `cryptography` opcional | `cryptography` opcional |
| Certificados y firma: `inspect_certificate`, `check_certificate_expiry`, `sign_file`, `verify_signature` | `cryptography` opcional | `cryptography` opcional | `cryptography` opcional |
| Impresión: `list_printers`, `printer_status`, `print_file`, `list_print_jobs`, `print_job_status`, `cancel_print_job` | CUPS: `lp`, `lpstat`, `cancel` | CUPS: `lp`, `lpstat`, `cancel` | Solo si existe un cliente CUPS compatible; backend Windows Print Spooler no implementado |
| Registro: `registry_list`, `registry_read`, `registry_write`, `registry_delete`, `registry_export`, `registry_import` | No disponible | No disponible | `winreg` y `reg.exe`; vistas nativa, 32 y 64 bits |
| Sesión y energía: `session_info`, `power_status` | Información de sesión y `pmset -g batt` | Información de sesión y `/sys/class/power_supply` | Información de sesión y CIM `Win32_Battery` |
| Suspensión: `prevent_sleep`, `allow_sleep` | Proceso propio `caffeinate` con duración limitada | Proceso propio `systemd-inhibit` con duración limitada | No implementado |
| Bloqueo: `lock_session` | Atajo de bloqueo mediante System Events | `loginctl lock-session` | `LockWorkStation` |
| Apagado/reinicio: `schedule_restart`, `cancel_restart`, `schedule_shutdown`, `cancel_shutdown` | `shutdown`; cancelación del proceso pendiente mediante `killall shutdown` | `shutdown`; cancelación `shutdown -c` | `shutdown /r` o `/s`; cancelación `/a` |
| Paquetes: `list_installed_packages`, `package_info`, `install_package`, `update_package`, `remove_package` | Homebrew o pip | apt/dpkg o pip; Homebrew si está instalado | winget o pip |
| Eventos: `read_system_events`, `find_system_events` | Unified Logging mediante `log show` | `journalctl` | `Get-WinEvent` |
| Diagnóstico: `inspect_file_handles`, `collect_diagnostics` | `lsof`; resumen de sesión/disco/energía/capacidades | `lsof`; resumen de sesión/disco/energía/capacidades | Resumen disponible; inspección de handles requiere un `lsof` compatible y no ofrece backend Windows nativo |

## Contrato de ejecución

- Los comandos reciben una lista de argumentos; no se usa `shell=True` ni se
  interpolan valores del usuario dentro de scripts. Los scripts PowerShell son
  constantes y reciben sus valores por JSON en stdin.
- La ejecución usa `executor.working_dir` y una copia privada del entorno. No
  modifica el directorio o entorno global de Python.
- `max_timeout` limita los comandos nativos; `max_output_bytes` limita la salida
  devuelta. La captura utiliza archivos temporales para no acumular una salida
  ilimitada en memoria. Estos temporales no tienen una cuota de disco individual.
- Un timeout informa de que los efectos pueden haber ocurrido. La terminación
  afecta al proceso directo: instaladores u otros comandos pueden haber creado
  procesos hijos. Se debe inspeccionar el estado antes de repetir una mutación.
- No hay elevación automática mediante `sudo`, UAC ni mecanismos equivalentes.
  Las acciones utilizan los permisos de la cuenta que ejecuta el agente.
- Los IDs de inhibitor de suspensión identifican procesos propios del executor;
  `allow_sleep` no admite PID arbitrarios. Su cierre también intenta liberarlos.
- Un lanzamiento de aplicación no verifica que su interfaz esté preparada; una
  señal de cierre no certifica que haya terminado. La impresión devuelve el ID de
  trabajo cuando puede extraerse de la respuesta CUPS y distingue la entrega a la
  cola de la impresión física.
- Reinicio, apagado y sus cancelaciones afectan a la máquina. La cancelación
  nativa puede afectar al único apagado/reinicio pendiente aunque otra aplicación
  lo haya programado; no es una cola privada del agente.

## Detalles de archivos, montajes y papelera

`get_permissions` devuelve los bits que expone `stat`; en Windows esos bits no
equivalen a los permisos efectivos de la DACL. `check_access` es orientativo: otra
operación puede fallar por cambios de estado, ACL, disponibilidad o concurrencia.
`set_permissions` rechaza enlaces simbólicos finales para que el destino sea
explícito. Las ACL usan sintaxis nativa; no se transforma una ACL entre plataformas.

Las herramientas de montaje no aceptan contraseñas embebidas en la ruta o en las
opciones. Requieren credenciales configuradas en el sistema operativo y los
privilegios necesarios. `share_status` observa accesibilidad y montaje de una ruta;
no garantiza que un almacenamiento remoto siga disponible para la operación
siguiente.

La papelera reside en `state_dir/trash/<item_id>/`, con manifiesto y contenido.
**No utiliza la papelera de Finder, el Recycle Bin ni la papelera de FreeDesktop.**
Conserva una referencia restaurable tras reiniciar el executor. Rechaza raíces y
directorios que contienen su propio estado. La restauración nunca sobrescribe un
destino existente; permite indicar una ruta alternativa. Para directorios copia
antes de eliminar el contenido recuperable. Una copia interrumpida puede dejar un
destino parcial y el elemento original en la papelera: el error identifica ambos.
Los propietarios, ACL y atributos que una copia no preserve requieren sus
herramientas específicas. `purge_trash_item` borra permanentemente un ID concreto.

## Programaciones y servicios

Las seis herramientas de programación gestionan únicamente archivos
`~/Library/LaunchAgents/com.rpa.agent.<name>.plist`. Admiten argumentos literales,
directorio de trabajo, un intervalo en segundos o campos de calendario launchd y
`RunAtLoad`. No implementan cron, timers systemd ni Windows Task Scheduler.
Requieren una sesión GUI de macOS para el dominio `gui/<uid>`.

Actualizar valida primero el nuevo ejecutable y directorio; después descarga el
trabajo anterior, publica la definición y vuelve a cargarla. Si falla la carga,
la herramienta devuelve un error que identifica la definición guardada. No
promete rollback automático del planificador del sistema.

En macOS `start_service` hace `kickstart` de un servicio ya registrado y
`stop_service` envía `SIGTERM`. Un servicio con `KeepAlive` puede volver a iniciarse.
La herramienta no desactiva ni desinstala servicios. Los logs macOS se filtran por
nombre de proceso, que puede diferir de su etiqueta launchd.

## Credenciales y criptografía

`env:NAME` consulta el entorno privado del executor. `keyring:service/user` usa el
backend de `keyring` disponible en la cuenta actual. `store_credential` copia desde
otra referencia existente; no recibe secretos literales. La lista incluye solo
referencias guardadas por el agente y nombres de variables expresamente
solicitados. No enumera el contenido completo del llavero. La comprobación y los
resultados no devuelven los secretos.

El backend `keyring` puede requerir un llavero desbloqueado o interacción nativa y
no ofrece el mismo timeout cancelable que los subprocess. La importación del
módulo opcional no garantiza que exista un backend operativo; esos fallos se
comunican al usarlo.

El cifrado utiliza un formato propio `RPAENC1`: AES-256-GCM, nonce aleatorio,
salt aleatorio y clave derivada mediante scrypt (`N=16384`, `r=8`, `p=1`). Un secreto
incorrecto o un archivo manipulado falla antes de publicar texto claro. No genera
archivos ZIP cifrados ni implementa compatibilidad directa con OpenPGP. El tamaño
del texto claro está limitado por `max_write_bytes`; la implementación mantiene
el archivo cifrado/descifrado en memoria dentro de ese límite.

Las firmas separadas usan un sobre JSON `rpa-signature-v1` con algoritmo, SHA-256 y
firma base64. Admiten RSA-PSS/SHA-256, ECDSA/SHA-256 y Ed25519. RSA y ECDSA procesan el
hash del archivo por streaming; Ed25519 utiliza el contenido acotado completo.
La verificación vuelve a leer el archivo real y comprueba la firma. Los certificados
PEM/DER se inspeccionan por identidad, huella y fechas UTC; **no se certifica la
confianza de la cadena, revocación, firma Authenticode ni firma electrónica legal**.

Dependencias opcionales: `keyring>=25` y `cryptography>=42`, incluidas en el extra
`system` del proyecto. Las pruebas criptográficas se ejecutaron con
`cryptography 46.0.7` y `keyring 25.7.0` en un directorio temporal independiente; el
llavero real estuvo sustituido por un backend de prueba.

## Registro, paquetes y diagnóstico

El registro admite valores string, string expandible, DWORD, QWORD, multi-string
y binario base64. `registry_delete` elimina un valor o una clave vacía: no realiza
borrado recursivo de subárboles. La importación de un `.reg` puede afectar a varias
claves y producir efectos parciales; el motor no los revierte automáticamente.

El gestor `auto` elige Homebrew en macOS, apt en Linux y winget en Windows, si está
instalado; en otro caso intenta pip. pip utiliza **el intérprete del executor**.
Las actualizaciones requieren un paquete concreto. No se ejecutan actualizaciones
globales, elevación ni aceptación automática de acuerdos adicionales. Homebrew
requiere nombrar una fórmula versionada disponible para fijar una versión; no
acepta una versión arbitraria en el argumento `version`.

APT verifica que la caché resuelva un único nombre real exacto antes de mutar y
rechaza nombres terminados en `+` o `-`, incluidos metapaquetes como `g++`; para
estos casos hay que seleccionar un paquete versionado sin ese sufijo. Instalación
y actualización usan `--no-remove`. Estas restricciones evitan que la sintaxis
nativa cambie una instalación por una retirada o convierta un nombre inexistente
en una selección por expresión regular. Véase el [manual oficial de apt-get](https://manpages.debian.org/trixie/apt/apt-get.8.en.html).

La búsqueda de eventos opera sobre una ventana y una salida acotadas. En Linux
filtra los eventos recientes obtenidos del journal; no garantiza buscar todo el
histórico del intervalo si se alcanzó el límite. La ausencia de resultados no
demuestra ausencia de eventos. `collect_diagnostics` reúne sesión, disco, energía
y disponibilidad de herramientas; no vuelca todas las variables de entorno ni
los secretos del llavero.

## Pruebas

`tests/test_system_platform.py` usa archivos temporales y mocks de comandos/OS.
Comprueba argumentos literales, errores y timeouts nativos, papelera y colisiones,
permisos sobre temporales, validación previa de programaciones, impresión,
registro Windows simulado, servicios, energía, gestores de paquetes y referencias
de credenciales. Con la dependencia opcional instalada también ejecuta cifrado
real, rechazo de manipulación, los tres algoritmos de firma y certificados.

No ejecuta cambios reales de servicios, tareas programadas, paquetes del sistema,
impresoras, portapapeles, reinicios, apagados ni el llavero del usuario. Las pruebas
con mocks verifican el contrato del backend; no sustituyen una prueba de integración
en cada versión del sistema operativo.
