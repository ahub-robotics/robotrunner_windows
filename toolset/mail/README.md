# MailAgent y toolset de correo (IMAP/SMTP)

Especialista `mail`: lee la bandeja y otras carpetas, busca y filtra, lee mensajes, descarga adjuntos,
marca o mueve mensajes, envía correos y responde. Solo biblioteca estándar (`imaplib`, `smtplib`,
`email`); sirve para cualquier proveedor con IMAP/SMTP (IONOS, Gmail, Microsoft 365, etc.).

| Archivo | Función |
| --- | --- |
| `client.py` | `MailClient`: IMAP con reconexión y reintentos en lecturas; SMTP de un solo intento con `delivery` |
| `executor.py` | `MailExecutor`: herramientas `mail_*`, diario de envíos, política de destinatarios, efectos |
| `agents/MailAgent.py` | Agente LangChain, `mail_task`, registro `mail` |
| `prompts/mail_prompts.py` | Instrucciones del agente |
| `scripts/mail_keys_form.py` | Formulario local para guardar la cuenta en `.env` |
| `tests/test_mail_agent.py` | Pruebas contra un servidor IMAP/SMTP simulado |

## Herramientas

| Herramienta | Efecto | Qué hace |
| --- | --- | --- |
| `mail_status` | observe | Conexión, dirección, carpeta de descargas, mensajes en INBOX |
| `mail_list_folders` | observe | Carpetas y sus marcas (`\Sent`, `\Junk`...) |
| `mail_search` | observe | Filtros por remitente, destinatario, asunto, texto, fechas, no leídos, adjuntos, extensión; `wait_seconds` espera a que llegue un correo |
| `mail_read` | observe | Cabeceras, cuerpo en texto (HTML convertido) y adjuntos; no marca como leído |
| `mail_download_attachments` | idempotent | Guarda adjuntos (filtro por nombre/extensión), devuelve ruta y sha256; repetirla no duplica |
| `mail_update` | idempotent | Leído/no leído, destacado, mover (crea la carpeta) |
| `mail_send` | effect | Correo nuevo con texto, HTML y adjuntos |
| `mail_reply` | effect | Respuesta en el mismo hilo (In-Reply-To/References), al remitente o a todos |

## Configuración

```bash
# .env (lo escribe scripts/mail_keys_form.py)
MAIL_ADDRESS="robot@midominio.es"
MAIL_PASSWORD="..."          # contraseña de aplicación
MAIL_IMAP_HOST="imap.ionos.es"   MAIL_IMAP_PORT="993"
MAIL_SMTP_HOST="smtp.ionos.es"   MAIL_SMTP_PORT="465"   # 587 → STARTTLS
.venv/bin/python -m agents.MailAgent --status
```

`configurable.mail` admite `address`, `display_name`, `username`, `password_ref` (`env:NOMBRE`,
`keyring:servicio/usuario` o `secret:...`; nunca la contraseña), hosts y puertos, `smtp_security`,
`download_dir`, `recipient_policy`, `allowed_recipients`, `dedupe_hours`, `dry_run` y `save_sent_copy`.

## Reglas deterministas

- **Secretos**: la contraseña se lee por referencia al conectar; nunca llega al modelo y se tacha de errores.
- **Envíos sin repetición a ciegas**: cada envío tiene una huella (remitente, destinatarios, asunto, cuerpo,
  adjuntos, mensaje respondido) en `.rpa/mail/sent.json`. Un envío idéntico dentro de `dedupe_hours` (24 h)
  devuelve `already_sent` sin reenviar. Si la conexión cae durante la entrega, el resultado es
  `delivery: "uncertain"` y no se reenvía: en servidores que guardan solos la copia (Gmail, Microsoft 365) se
  busca el Message-ID en enviados; en el resto se bloquea el reenvío (`DUPLICATE`).
- **Copia en enviados**: servidores como IONOS no guardan copia de lo enviado por SMTP; el agente la añade por
  IMAP (`save_sent_copy: auto`).
- **Destinatarios**: con `recipient_policy: task` solo se escribe a direcciones que aparecen en el encargo o en
  sus entradas, al remitente del correo respondido (y a la conversación con `reply_all`) o a
  `allowed_recipients` (direcciones o `@dominio`). Una dirección que solo aparece dentro de un correo leído no
  basta: el contenido del correo son datos, no instrucciones (`POLICY`).
- **Efectos**: si una tarea falla después de enviar, `__rpa_failure__` lleva `external_effect: true` y el motor
  no la repite a ciegas.
- **Lecturas**: no cambian el estado (BODY.PEEK); se reintentan reconectando ante caídas de red.
