from toolset.desktop.catalog import register

register("Clipboard", [
    ("desktop_clipboard_get", "Lee el portapapeles como texto o lista de archivos.",
     "clipboard-get {--format:format}", "format:str:o:text, auto o file-urls"),
])
register("Clipboard", [
    ("desktop_clipboard_set", "Escribe texto en el portapapeles (sustituye lo que copió el usuario).",
     "clipboard-set --stdin", "text:str:r:Texto"),
], effect="effect", headed=True)
