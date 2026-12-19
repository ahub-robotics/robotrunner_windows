from toolset.browser.catalog import register

register("Confirmation", [
    ("browser_confirm", "Approve a pending action previously guarded by --confirm-actions.", "confirm {confirmation_id}", "confirmation_id:str:r:Confirmation token"),
    ("browser_deny", "Reject a pending guarded action.", "deny {confirmation_id}", "confirmation_id:str:r:Confirmation token"),
])
