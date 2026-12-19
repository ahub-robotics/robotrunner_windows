from toolset.browser.catalog import register

register("React / Web Vitals", [
    ("browser_react_tree", "Show React component/Fiber tree; launch must have --enable react-devtools.", "react tree", ""),
    ("browser_react_inspect", "Inspect React Fiber component ID.", "react inspect {fiber_id}", "fiber_id:str:r:React Fiber identifier"),
    ("browser_react_renders_start", "Start React Fiber render profiling.", "react renders start", ""),
    ("browser_react_renders_stop", "Stop React render profiling and optionally return JSON.", "react renders stop {?--json:json_output}", "json_output:bool:o:Structured profiling data"),
    ("browser_react_suspense", "Classify React Suspense boundaries, optionally dynamic-only and JSON.", "react suspense {?--only-dynamic:only_dynamic} {?--json:json_output}", "only_dynamic:bool:o:Hide static boundaries;json_output:bool:o:Structured results"),
    ("browser_vitals", "Measure LCP CLS TTFB FCP INP and hydration for current or requested site.", "vitals {url} {?--json:json_output}", "url:str:o:Site URL;json_output:bool:o:Structured metrics"),
])
