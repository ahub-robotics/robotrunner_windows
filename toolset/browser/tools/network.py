from toolset.browser.catalog import register

register("Network", [
    ("browser_network_route", "Intercept matching network requests; optionally abort, mock response or specify allowed CORS origin.", "network route {url} {?--abort:abort} {--body:body} {--allow-origin:allow_origin}", "url:str:r:URL glob pattern;abort:bool:o:Block matching requests;body:str:o:Mock response body;allow_origin:str:o:CORS allowed origin"),
    ("browser_network_unroute", "Remove one or all network intercept routes.", "network unroute {url}", "url:str:o:URL pattern or omit all"),
    ("browser_network_requests", "Inspect recorded network requests with URL type method and status filters or clear log.", "network requests {?--clear:clear} {--filter:filter} {--type:resource_type} {--method:method} {--status:status}", "clear:bool:o:Clear log;filter:str:o:URL pattern;resource_type:str:o:Types e.g. xhr,fetch;method:str:o:HTTP method;status:str:o:Status e.g. 2xx"),
    ("browser_network_request", "Inspect full request and response details by request ID.", "network request {request_id}", "request_id:str:r:Tracked request ID"),
    ("browser_network_har_start", "Start HAR recording, optionally including all bodies or metadata only.", "network har start {--content:content}", "content:str:o:all none or omit for text bodies"),
    ("browser_network_har_stop", "Stop and export HAR to file.", "network har stop {path}", "path:str:o:Optional .har output"),
])
