from toolset.browser.catalog import register

register("Pre-navigation setup", [
    ("browser_batch", "Execute several CLI commands in one process; use JSON arrays of argument tokens, stop on failure if requested.", "batch {?--bail:bail} {?--omit-command:omit_command}", "commands:list:r:List of tokenized command lists;bail:bool:o:Stop on first error;omit_command:bool:o:Hide commands in JSON output"),
])
