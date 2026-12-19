from toolset.browser.catalog import register

register("State management", [
    ("browser_state_save", "Save current browser authentication/storage state as a JSON file.", "state save {path}", "path:str:r:Output state file"),
    ("browser_state_load", "Load saved browser authentication/storage state from file.", "state load {path}", "path:str:r:Saved state file"),
    ("browser_state_list", "List stored browser-state files.", "state list", ""),
    ("browser_state_show", "Summarize a saved browser state file.", "state show {file}", "file:str:r:State name or file"),
    ("browser_state_rename", "Rename an existing browser state file.", "state rename {old_name} {new_name}", "old_name:str:r:Existing state;new_name:str:r:New state name"),
    ("browser_state_clear", "Clear state for one session or all sessions.", "state clear {name} {?--all:all_states}", "name:str:o:Session name;all_states:bool:o:Clear every saved state"),
    ("browser_state_clean", "Delete saved state files older than a given number of days.", "state clean --older-than {days}", "days:int:r:Age in days"),
])
