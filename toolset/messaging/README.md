# toolset/messaging — mensajería (agente `messaging`)

Destinos `proveedor` (su destino por defecto) o `proveedor:destino`. Credenciales en `.env` (web, *Conexiones*):

| Proveedor | Variables | Lee respuestas |
|---|---|---|
| `telegram` | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_DEFAULT_CHAT_ID` | Sí (getUpdates; bandeja local en `.rpa/messaging/telegram_updates.json`) |
| `slack` | `SLACK_BOT_TOKEN`, `SLACK_DEFAULT_CHANNEL` | Sí (historial e hilos) |
| `teams` | `TEAMS_WEBHOOK_URL`, `TEAMS_WEBHOOK_URL_<NOMBRE>` | No (webhook: solo envía, sin adjuntos) |
| `whatsapp` | `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_DEFAULT_TO` | No (hace falta webhook público) |

Herramientas: `msg_status`, `msg_send`, `msg_read`.

Reglas: solo se escribe al destino por defecto, a los destinos citados en el encargo/entradas o a
`configurable.messaging.allowed_destinations`; un envío idéntico en 24 h → `already_sent`; un envío incierto no se
repite; los tokens se tachan de cualquier salida (también de errores de red con la URL del bot).

Validación humana: `HumanTask.channel="messaging"` con assignee `telegram`, `telegram:<chat>` o `slack:#canal`
(o `configurable.human.messaging_assignee`). La petición lleva `[RPA <token>]`; vale la respuesta citando el
mensaje (Telegram), en su hilo (Slack), con el token, o un mensaje posterior en un chat privado de Telegram. En la
web, si el proveedor no está configurado o no lee respuestas, la validación se pide en la propia web.
