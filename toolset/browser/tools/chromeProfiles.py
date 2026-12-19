from toolset.browser.catalog import register

register("Chrome profiles", [
    ("browser_profiles", "List available local Chrome profiles; optionally output JSON.", "profiles {?--json:json_output}", "json_output:bool:o:Return structured JSON"),
])
