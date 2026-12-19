from toolset.browser.catalog import register

register("Get info", [
    ("browser_get_text", "Return an element's textContent.", "get text {selector}", "selector:str:r:Element selector"),
    ("browser_get_html", "Return an element's innerHTML.", "get html {selector}", "selector:str:r:Element selector"),
    ("browser_get_value", "Return an input element's current value.", "get value {selector}", "selector:str:r:Element selector"),
    ("browser_get_attr", "Return an attribute of an element.", "get attr {selector} {attribute}", "selector:str:r:Element selector;attribute:str:r:Attribute name"),
    ("browser_get_title", "Read active page title.", "get title", ""),
    ("browser_get_url", "Read active page URL.", "get url", ""),
    ("browser_get_cdp_url", "Read browser CDP WebSocket endpoint.", "get cdp-url", ""),
    ("browser_get_count", "Count elements matching selector.", "get count {selector}", "selector:str:r:Element selector"),
    ("browser_get_box", "Read element bounding box.", "get box {selector}", "selector:str:r:Element selector"),
    ("browser_get_styles", "Read element computed CSS styles.", "get styles {selector}", "selector:str:r:Element selector"),
])
