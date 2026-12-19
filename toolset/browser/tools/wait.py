from toolset.browser.catalog import register

register("Wait", [
    ("browser_wait_selector", "Wait for an element, optionally until hidden or another state.", "wait {selector} {--state:state}", "selector:str:r:CSS selector;state:str:o:Element state such as hidden"),
    ("browser_wait_ms", "Wait a fixed number of milliseconds; prefer condition-based waits.", "wait {milliseconds}", "milliseconds:int:r:Milliseconds"),
    ("browser_wait_text", "Wait until the page contains a substring.", "wait --text {text}", "text:str:r:Substring"),
    ("browser_wait_url", "Wait for a URL glob pattern.", "wait --url {pattern}", "pattern:str:r:Glob pattern"),
    ("browser_wait_load", "Wait for DOMContentLoaded, load or networkidle event.", "wait --load {state}", "state:str:r:domcontentloaded load or networkidle"),
    ("browser_wait_fn", "Wait for a JavaScript predicate to become true.", "wait --fn {javascript}", "javascript:str:r:JavaScript condition"),
    ("browser_wait_download", "Resume a prepared download and verify its file; without preparation only observe unverified CLI status.", "wait --download {path}", "path:str:o:Optional output path for a prepared download"),
])
