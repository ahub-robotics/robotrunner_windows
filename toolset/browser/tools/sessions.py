from toolset.browser.catalog import register

register("Sessions", [
    ("browser_session", "Display active browser session name.", "session", ""),
    ("browser_session_list", "List active named browser sessions.", "session list", ""),
])
