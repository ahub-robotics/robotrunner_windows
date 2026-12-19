from toolset.desktop.catalog import register
from toolset.desktop.tools.common import POST_WAIT, POST_WAIT_FLAGS, REF

GROUP = "Interaction"
TIMEOUT = ";timeout_ms:int:o:Límite para resolver la ref y que sea accionable"
FLAGS = " {--timeout-ms:timeout_ms}" + POST_WAIT_FLAGS
ARGS = REF + TIMEOUT + POST_WAIT

register(GROUP, [
    ("desktop_click", "Activa un elemento con su acción principal (pulsar, invocar), sin mover el ratón.",
     "click {ref}" + FLAGS, ARGS),
    ("desktop_right_click", "Abre el menú contextual de un elemento; después léelo con surface=menu.",
     "right-click {ref}" + FLAGS, ARGS),
    ("desktop_double_click", "Doble clic semántico (abrir) en un elemento que lo admite.",
     "double-click {ref}" + FLAGS, ARGS),
    ("desktop_type", "Inserta texto en el punto de inserción de un campo y lo relee. Añade al "
     "contenido existente: para sustituirlo usa desktop_set_value.",
     "type {ref} --stdin" + FLAGS, REF + ";text:str:r:Texto a escribir" + TIMEOUT + POST_WAIT),
], effect="effect")

register(GROUP, [
    ("desktop_set_value", "Sustituye el valor de un campo de texto, área o deslizador y lo relee.",
     "set-value {ref} --stdin" + FLAGS, REF + ";value:str:r:Valor completo" + TIMEOUT + POST_WAIT),
    ("desktop_clear", "Vacía un campo de texto.", "clear {ref}" + FLAGS, ARGS),
    ("desktop_select", "Elige una opción por su texto en una lista, desplegable o combo.",
     "select {ref} {value}" + FLAGS, REF + ";value:str:r:Texto visible de la opción" + TIMEOUT + POST_WAIT),
    ("desktop_check", "Marca una casilla o interruptor (no hace nada si ya lo está).",
     "check {ref}" + FLAGS, ARGS),
    ("desktop_uncheck", "Desmarca una casilla o interruptor (no hace nada si ya lo está).",
     "uncheck {ref}" + FLAGS, ARGS),
    ("desktop_expand", "Despliega un triángulo, nodo de árbol, acordeón o desplegable.",
     "expand {ref}" + FLAGS, ARGS),
    ("desktop_collapse", "Pliega un triángulo, nodo de árbol o acordeón.", "collapse {ref}" + FLAGS, ARGS),
    ("desktop_scroll", "Desplaza un área con scroll en una dirección.",
     "scroll {ref} {--direction:direction} {--amount:amount}" + FLAGS,
     REF + ";direction:str:o:up, down (defecto), left o right;amount:int:o:Unidades (3 por defecto)"
     + TIMEOUT + POST_WAIT),
    ("desktop_scroll_to", "Hace visible un elemento.", "scroll-to {ref}" + FLAGS, ARGS),
], effect="idempotent")

register(GROUP, [
    ("desktop_triple_click", "Triple clic físico (seleccionar una línea).", "triple-click {ref}" + FLAGS, ARGS),
], effect="effect", headed=True)
register(GROUP, [
    ("desktop_focus", "Pone el foco de teclado en un elemento.", "focus {ref}" + FLAGS, ARGS),
], effect="idempotent", headed=True)
