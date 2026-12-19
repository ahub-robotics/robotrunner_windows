from toolset.desktop.catalog import register
from toolset.desktop.tools.common import REF, TARGET, TARGET_FLAGS

GROUP = "Observation"
SURFACE = ("surface:str:o:window (defecto), focused, sheet, alert, popover, menu, menubar, "
           "dock o menu-bar-extras")

register(GROUP, [
    ("desktop_snapshot", "Lee el árbol de accesibilidad de la ventana como líneas 'rol \"nombre\" "
     "=valor [estados] eN'. Por defecto solo elementos con ref; text_nodes=true incluye textos "
     "estáticos para leer datos. En apps densas: skeleton=true y luego root=<ref> de la región.",
     "snapshot " + TARGET_FLAGS + " {--root:root} {--surface:surface} {?--skeleton:skeleton} "
     "{--max-depth:max_depth} {?--include-bounds:include_bounds} {--timeout-ms:timeout_ms}",
     TARGET + ";root:str:o:Ref de la región a desplegar;" + SURFACE + ";"
     "skeleton:bool:o:Mapa de 3 niveles con contadores de hijos;"
     "text_nodes:bool:o:Incluir textos sin ref (lectura de datos);"
     "max_depth:int:o:Profundidad máxima (10 por defecto);"
     "include_bounds:bool:o:Incluir coordenadas;timeout_ms:int:o:Límite de lectura en ms"),
    ("desktop_find", "Busca elementos por rol, nombre, valor, texto o estado y devuelve sus refs. "
     "Más barato que un snapshot cuando sabes qué buscas. Usa limit=2 antes de actuar para "
     "comprobar que el destino es único.",
     "find " + TARGET_FLAGS + " {--role:role} {--name:name} {--value:value} {--text:text} "
     "{--description:description} {--native-id:native_id} {?--exact:exact} {--root:root} "
     "{--surface:surface} {--timeout-ms:timeout_ms} {?--first:first}",
     TARGET + ";role:str:o:Rol (button, textfield, checkbox, menuitem, cell...);"
     "name:str:o:Nombre accesible (aproximado salvo exact);value:str:o:Valor actual;"
     "text:str:o:Texto en nombre, valor o descripción;description:str:o:Descripción accesible;"
     "native_id:str:o:Identificador nativo;exact:bool:o:Coincidencia exacta;"
     "states:list:o:Estados requeridos (focused, disabled, checked, selected, expanded...);"
     "root:str:o:Buscar solo bajo esta ref;" + SURFACE + ";first:bool:o:Solo la primera coincidencia;"
     "limit:int:o:Máximo de coincidencias (20 por defecto);timeout_ms:int:o:Límite en ms"),
    ("desktop_get", "Lee una propiedad viva de una ref: text (defecto), value, title, bounds, role o states.",
     "get {ref} {--property:property}",
     REF + ";property:str:o:text, value, title, bounds, role o states"),
    ("desktop_is", "Comprueba un estado de una ref: visible (defecto), enabled, checked, focused, "
     "expanded o selected.",
     "is {ref} {--property:property}",
     REF + ";property:str:o:Estado a comprobar"),
    ("desktop_list_surfaces", "Lista menús, hojas, alertas y popovers abiertos de la app (diálogos "
     "nativos). Mientras uno está abierto, las refs de la ventana de detrás no sirven.",
     "list-surfaces {--app:app}", "app:str:r:Nombre de la app (el CLI no filtra por ventana)"),
])

register("Capture", [
    ("desktop_screenshot", "Guarda una captura PNG de una ventana (requiere permiso de Grabación "
     "de pantalla). Es evidencia, no prueba de que una acción funcionó.",
     "screenshot {path} " + TARGET_FLAGS,
     "path:str:o:Ruta del PNG;" + TARGET),
])
