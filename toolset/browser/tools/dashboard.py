from toolset.browser.catalog import register

register("Dashboard", [
    ("browser_dashboard_start", "Start browser dashboard server with optional port and explicit HTTPS allowed origins.", "dashboard start {--port:port} {--allowed-origins:allowed_origins}", "port:int:o:Dashboard port;allowed_origins:str:o:Allowed HTTPS reverse-proxy origins"),
    ("browser_dashboard_stop", "Stop browser dashboard server.", "dashboard stop", ""),
])
