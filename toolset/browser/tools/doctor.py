from toolset.browser.catalog import register

register("Doctor", [
    ("browser_doctor", "Diagnose Chrome, daemons, config, providers, environment and networking; optionally run quick offline, repairs, or WebGPU test.", "doctor {?--offline:offline} {?--quick:quick} {?--fix:fix} {?--webgpu:webgpu} {?--json:json_output}", "offline:bool:o:No network calls;quick:bool:o:Fast local checks;fix:bool:o:Repair failures potentially destructively;webgpu:bool:o:Test GPU rendering;json_output:bool:o:Structured results"),
])
