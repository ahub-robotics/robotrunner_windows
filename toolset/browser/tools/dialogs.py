from toolset.browser.catalog import register

register("Dialogs", [
    ("browser_dialog_accept", "Accept alert, confirm, or prompt with optional prompt text.", "dialog accept {text}", "text:str:o:Optional prompt response"),
    ("browser_dialog_dismiss", "Dismiss active browser dialog.", "dialog dismiss", ""),
    ("browser_dialog_status", "Check whether a JavaScript dialog is open.", "dialog status", ""),
])
