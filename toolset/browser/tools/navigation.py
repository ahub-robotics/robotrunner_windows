from toolset.browser.catalog import register

register("Navigation", [
    ("browser_back", "Navigate backward in browsing history.", "back", ""),
    ("browser_forward", "Navigate forward in browsing history.", "forward", ""),
    ("browser_reload", "Reload current page.", "reload", ""),
    ("browser_pushstate", "Navigate inside an SPA using Next.js router or History API.", "pushstate {url}", "url:str:r:Client-side route URL"),
])
