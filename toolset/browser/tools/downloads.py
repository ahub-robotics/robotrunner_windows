from toolset.browser.catalog import register

register("Downloads", [
    ("browser_download", "Save a verified local file: direct HTTP(S) file links use the Chrome session without a click; other controls use one click and download observation. Preserves filename and extension.", "download {selector} {path}", "selector:str:r:Element selector;path:str:o:Optional output file or directory, omit to preserve original name"),
    ("browser_download_wait", "Resume a prepared download and verify its file; without preparation only observe unverified CLI status.", "wait --download {path}", "path:str:o:Optional destination for a prepared download"),
])
