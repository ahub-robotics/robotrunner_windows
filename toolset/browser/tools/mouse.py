from toolset.browser.catalog import register

register("Mouse", [
    ("browser_mouse_move", "Move cursor to coordinates, optionally using timed steps or deterministic human path.", "mouse move {x} {y} {--duration:duration} {--steps:steps} {?--human:human} {--seed:seed}", "x:int:r:X coordinate;y:int:r:Y coordinate;duration:int:o:Movement duration ms;steps:int:o:Number of move steps;human:bool:o:Curved eased motion;seed:int:o:Deterministic movement seed"),
    ("browser_mouse_down", "Press mouse button without releasing it.", "mouse down {button}", "button:str:o:left right or middle"),
    ("browser_mouse_up", "Release a pressed mouse button.", "mouse up {button}", "button:str:o:left right or middle"),
    ("browser_mouse_wheel", "Wheel-scroll vertically and optionally horizontally.", "mouse wheel {dy} {dx}", "dy:int:r:Vertical scroll delta;dx:int:o:Horizontal scroll delta"),
])
