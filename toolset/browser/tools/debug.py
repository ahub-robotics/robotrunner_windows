from toolset.browser.catalog import register

register("Debug", [
    ("browser_trace_start", "Begin browser trace recording.", "trace start", ""),
    ("browser_trace_stop", "Stop browser tracing and save file.", "trace stop {path}", "path:str:o:Trace output path"),
    ("browser_profiler_start", "Start Chrome DevTools performance profiler.", "profiler start", ""),
    ("browser_profiler_stop", "Stop and export Chrome performance profile.", "profiler stop {path}", "path:str:o:Optional profile file"),
    ("browser_record_start", "Record browser video (.webm or .mp4) with configurable FPS, cursor and contact sheet.", "record start {path} {--fps:fps} {?--cursor:cursor} {?--contact-sheet:contact_sheet} {--contact-sheet-threshold:threshold}", "path:str:r:Output .webm or .mp4;fps:int:o:Frames per second 1 to 60;cursor:bool:o:Animated mouse cursor;contact_sheet:bool:o:Timestamped screenshot summary;threshold:float:o:Contact-sheet frame difference threshold"),
    ("browser_record_stop", "Stop recording and save browser video.", "record stop", ""),
    ("browser_record_restart", "Stop current recording and begin a new one.", "record restart {path}", "path:str:r:New video output path"),
    ("browser_console", "Inspect page console messages, clear log, or use raw JSON output.", "console {?--clear:clear} {?--json:json_output}", "clear:bool:o:Clear messages;json_output:bool:o:Structured console entries"),
    ("browser_errors", "Inspect JavaScript page errors or clear error log.", "errors {?--clear:clear}", "clear:bool:o:Clear errors"),
    ("browser_highlight", "Visually highlight a matched element.", "highlight {selector}", "selector:str:r:Element selector"),
    ("browser_inspect", "Open Chrome DevTools on active browser page.", "inspect", ""),
])
