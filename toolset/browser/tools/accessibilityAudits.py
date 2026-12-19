from toolset.browser.catalog import register

register("Accessibility audits", [
    ("browser_a11y", "Run embedded axe-core accessibility audit, optionally navigating to URL; filter WCAG tags, subtree and JSON output.", "a11y {url} {--tags:tags} {--selector:selector} {?--json:json_output}", "url:str:o:URL to audit or current page;tags:str:o:Rule tags like wcag2a,wcag2aa;selector:str:o:Subtree selector;json_output:bool:o:Structured axe results"),
])
