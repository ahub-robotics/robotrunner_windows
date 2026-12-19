from toolset.desktop.catalog import register

GROUP = "Mouse"

# desktop_click_window_point retirado: el agent-desktop instalado no admite --window-id/--window-xy.

register(GROUP, [
    ("desktop_hover", "Mueve el cursor sobre un elemento (entrada física).", "hover {ref}",
     "ref:str:r:Ref cualificada"),
    ("desktop_drag", "Arrastra de un elemento a otro (entrada física).", "drag --from {source} --to {target}",
     "source:str:r:Ref de origen;target:str:r:Ref de destino"),
    ("desktop_mouse_wheel", "Rueda del ratón en coordenadas de pantalla (entrada física).",
     "mouse-wheel --x {x} --y {y} --dy {dy}", "x:int:r:X;y:int:r:Y;dy:int:r:Unidades verticales"),
], effect="effect", headed=True)
