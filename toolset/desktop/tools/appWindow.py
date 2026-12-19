from toolset.desktop.catalog import register
from toolset.desktop.tools.common import TARGET, TARGET_FLAGS

GROUP = "Apps & windows"

register(GROUP, [
    ("desktop_list_apps", "Lista las apps con interfaz en ejecución (nombre, bundle id, pid).",
     "list-apps {--app:app}", "app:str:o:Filtrar por nombre"),
    ("desktop_list_windows", "Lista ventanas con id, título, foco y estado; úsalo para elegir window_id.",
     "list-windows {--app:app}", "app:str:o:Filtrar por app"),
])

register(GROUP, [
    ("desktop_launch", "Abre una app o se une a la que ya está abierta, sin quitar el foco al usuario. "
     "Abre un archivo pasando su ruta absoluta en open_args.",
     "launch {app} {--timeout:timeout_ms}",
     "app:str:r:Nombre, bundle id o ruta de la app;timeout_ms:int:o:Límite en ms;"
     "open_args:list:o:Argumentos o rutas de archivo para la app"),
], effect="idempotent")

# Gestión de ventanas: fuera de los grupos por defecto para no gastar tokens en cada turno.
register("Windows", [
    ("desktop_resize_window", "Cambia el tamaño de una ventana.",
     "resize-window --width {width} --height {height} " + TARGET_FLAGS,
     "width:int:r:Ancho en px;height:int:r:Alto en px;" + TARGET),
    ("desktop_move_window", "Mueve una ventana a coordenadas de pantalla.",
     "move-window " + TARGET_FLAGS,
     "x:int:r:X en px;y:int:r:Y en px;" + TARGET),
    ("desktop_minimize", "Minimiza una ventana.", "minimize " + TARGET_FLAGS, TARGET),
    ("desktop_maximize", "Maximiza una ventana.", "maximize " + TARGET_FLAGS, TARGET),
    ("desktop_restore", "Restaura una ventana maximizada.", "restore " + TARGET_FLAGS, TARGET),
], effect="idempotent")

register(GROUP, [
    ("desktop_close_app", "Cierra una app y todas sus ventanas (no fuerza el cierre).",
     "close-app {app}",
     "app:str:r:Nombre de la app"),
], effect="effect")

register("Windows", [
    ("desktop_focus_window", "Trae una ventana al frente (toma el foco).",
     "focus-window " + TARGET_FLAGS + " {--title:title}", TARGET + ";title:str:o:Texto del título"),
], effect="idempotent", headed=True)
