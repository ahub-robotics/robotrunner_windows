from toolset.browser.catalog import register

register("Streaming", [
    ("browser_stream_enable", "Enable WebSocket runtime streaming on an automatic or chosen local port.", "stream enable {--port:port}", "port:int:o:Optional port"),
    ("browser_stream_status", "Inspect streaming enabled state, port, connections and screencasting.", "stream status", ""),
    ("browser_stream_disable", "Disable runtime WebSocket streaming.", "stream disable", ""),
])
