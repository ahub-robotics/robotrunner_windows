from toolset.desktop.catalog import register
from toolset.desktop.tools.common import POST_WAIT, POST_WAIT_FLAGS, TARGET, TARGET_FLAGS

register("Keyboard", [
    ("desktop_press", "Envía una tecla o combinación a una app (return, escape, tab, cmd+s...). "
     "Exige app o window_id. Sin foco solo funcionan return y escape sobre el elemento enfocado; "
     "para comandos de menú pulsa el elemento del menú.",
     "press {combo} " + TARGET_FLAGS + POST_WAIT_FLAGS,
     "combo:str:r:Tecla o combinación;" + TARGET + POST_WAIT),
], effect="effect")
