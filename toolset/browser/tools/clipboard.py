from toolset.browser.catalog import register

register("Clipboard", [
    ("browser_clipboard_read", "Read text from browser clipboard.", "clipboard read", ""),
    ("browser_clipboard_write", "Write text into browser clipboard.", "clipboard write {text}", "text:str:r:Text to write"),
    ("browser_clipboard_copy", "Copy current browser selection using Ctrl+C.", "clipboard copy", ""),
    ("browser_clipboard_paste", "Paste browser clipboard using Ctrl+V.", "clipboard paste", ""),
])
