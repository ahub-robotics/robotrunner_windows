from toolset.browser.catalog import register

register("Check state", [
    ("browser_is_visible", "Test whether an element is visible.", "is visible {selector}", "selector:str:r:Element selector"),
    ("browser_is_enabled", "Test whether an element is enabled.", "is enabled {selector}", "selector:str:r:Element selector"),
    ("browser_is_checked", "Test whether a checkbox is checked.", "is checked {selector}", "selector:str:r:Checkbox selector"),
])
