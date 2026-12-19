# toolset/cloud — archivos remotos (agente `cloud`)

Rutas `remoto:/carpeta/archivo`. Remotos por defecto desde `.env` (se configuran en la web, *Conexiones*):

| Remoto | Variables | Notas |
|---|---|---|
| `gdrive` | `GDRIVE_SERVICE_ACCOUNT_FILE` (+ `GDRIVE_ROOT_FOLDER_ID`) o `GDRIVE_CLIENT_ID/SECRET/REFRESH_TOKEN` | Cuenta de servicio: comparte con su correo la carpeta del robot. Docs/Sheets/Slides se exportan a Office. Borrar = papelera. |
| `onedrive` | `MS_TENANT_ID`, `MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_ONEDRIVE_USER` | App de Entra ID con permiso de aplicación Files.ReadWrite.All. |
| `sharepoint` | las `MS_*` + `MS_SHAREPOINT_SITE` (`empresa.sharepoint.com/sites/X`) | El primer tramo de la ruta es la biblioteca (`sharepoint:/Documentos compartidos/...`). |
| `sftp` | `CLOUD_SFTP_HOST`, `_USERNAME`, `_PASSWORD` o `_KEY_PATH`, `_PORT`, `_ROOT`, `_HOST_KEY` | La huella del servidor se guarda en `.rpa/cloud/known_hosts` y se exige después. Requiere paramiko. |
| `ftp` | `CLOUD_FTP_HOST`, `_USERNAME`, `_PASSWORD`, `_TLS` (true por defecto), `_ROOT` | ftplib (FTPS por defecto). |

Otros remotos con nombre en `configurable.cloud.remotes`:
`{"nas": {"type": "sftp", "env_prefix": "NAS"}}` o `{"sync": {"type": "local", "root": "~/Library/CloudStorage/..."}}`.
Los secretos nunca van en la configuración: `password_ref: "env:NOMBRE"`.

Herramientas: `cloud_status`, `cloud_list`, `cloud_download`, `cloud_upload`, `cloud_mkdir`, `cloud_move`, `cloud_delete`.

Reglas deterministas: subir algo que ya está igual → `already_present` (sin efecto); existe distinto → solo con
`overwrite=true`; SFTP/FTP suben a `.part` y renombran; descargar nunca pisa un archivo local distinto (nombre
libre); borrar solo rutas que el encargo nombra (o `allow_delete`); errores de red se reintentan reconectando;
los valores de variables con nombre de secreto se tachan de cualquier salida.
