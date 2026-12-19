"""Fragmentos compartidos por las plantillas de las herramientas de escritorio."""

REF = "ref:str:r:Ref cualificada tal como la imprime snapshot o find (@<snapshot_id>:eN)"
TARGET = ("app:str:o:Nombre de la app según desktop_list_apps o bundle id;"
          "window_id:str:o:Id de ventana de desktop_list_windows (si hay varias)")
TARGET_FLAGS = "{--app:app} {--window-id:window_id}"
# Espera posterior a la acción (flags globales): actúa y verifica en una sola llamada.
POST_WAIT = (";wait_for:str:o:Tras actuar espera a que exista un elemento role:texto, role o :texto"
             ";wait_for_gone:str:o:Tras actuar espera a que desaparezca role:texto"
             ";wait_timeout_ms:int:o:Límite de esa espera en ms (30000 por defecto)")
POST_WAIT_FLAGS = " {--wait-for:wait_for} {--wait-for-gone:wait_for_gone} {--wait-timeout:wait_timeout_ms}"
