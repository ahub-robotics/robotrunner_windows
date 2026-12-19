from toolset.desktop.catalog import register

GROUP = "Wait"
TIMEOUT = "timeout_ms:int:o:Límite en ms (30000 por defecto)"

register(GROUP, [
    ("desktop_wait_text", "Espera a que un texto aparezca en la ventana de la app.",
     "wait --text {text} {--app:app} {--window-id:window_id} {--timeout:timeout_ms}",
     "text:str:r:Texto (subcadena sin mayúsculas);app:str:o:App;window_id:str:o:Ventana;" + TIMEOUT),
    ("desktop_wait_element", "Espera a que la ref cumpla un predicado: exists, enabled, visible, "
     "actionable o value.",
     "wait --element {ref} {--predicate:predicate} {--value:value} {--timeout:timeout_ms}",
     "ref:str:r:Ref cualificada;predicate:str:o:exists (defecto), enabled, visible, actionable o value;"
     "value:str:o:Valor esperado para predicate=value;" + TIMEOUT),
    ("desktop_wait_surface", "Espera a que la app muestre un diálogo: sheet, alert, popover, menu o any.",
     "wait --surface {kind} {--app:app} {--window-id:window_id} {--timeout:timeout_ms}",
     "kind:str:r:sheet, alert, popover, menu o any;app:str:o:App;window_id:str:o:Ventana;" + TIMEOUT),
    ("desktop_wait_event", "Espera un evento: window-opened, window-closed, app-launched, "
     "app-terminated, surface-appeared o surface-dismissed.",
     "wait --event {kind} {--app:app} {--window:window} {--window-id:window_id} {--timeout:timeout_ms}",
     "kind:str:r:Evento;app:str:o:App;window:str:o:Título exacto;window_id:str:o:Ventana;" + TIMEOUT),
])
