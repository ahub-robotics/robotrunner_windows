from toolset.browser.catalog import register

register("Chat", [
    ("browser_chat", "Use the built-in AI chat command to perform a natural-language browser task (requires AI_GATEWAY_API_KEY).", "chat {instruction}", "instruction:str:r:Natural-language task"),
])
