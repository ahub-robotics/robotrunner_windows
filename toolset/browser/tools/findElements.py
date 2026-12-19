from toolset.browser.catalog import register

register("Find elements", [
    ("browser_find_role", "Locate by accessibility role; optional accessible name, exact match, then click/fill/check/hover/read text.", "find role {locator} {action} {value} {--name:name} {?--exact:exact}", "locator:str:r:ARIA role;action:str:r:click fill check hover or text;value:str:o:Value required for fill;name:str:o:Accessible name;exact:bool:o:Exact case-sensitive accessible-name match"),
    ("browser_find_text", "Locate by visible text and perform an action.", "find text {locator} {action} {value} {?--exact:exact}", "locator:str:r:Visible text;action:str:r:click fill check hover or text;value:str:o:Fill value;exact:bool:o:Exact matching"),
    ("browser_find_label", "Locate by associated form label and perform an action.", "find label {locator} {action} {value} {?--exact:exact}", "locator:str:r:Form label;action:str:r:click fill check hover or text;value:str:o:Fill value;exact:bool:o:Exact matching"),
    ("browser_find_placeholder", "Locate by placeholder and perform an action.", "find placeholder {locator} {action} {value} {?--exact:exact}", "locator:str:r:Placeholder;action:str:r:click fill check hover or text;value:str:o:Fill value;exact:bool:o:Exact matching"),
    ("browser_find_alt", "Locate by image alt text and perform an action.", "find alt {locator} {action} {value} {?--exact:exact}", "locator:str:r:Alt text;action:str:r:click fill check hover or text;value:str:o:Fill value;exact:bool:o:Exact matching"),
    ("browser_find_title", "Locate by title attribute and perform an action.", "find title {locator} {action} {value} {?--exact:exact}", "locator:str:r:Title attribute;action:str:r:click fill check hover or text;value:str:o:Fill value;exact:bool:o:Exact matching"),
    ("browser_find_testid", "Locate by data-testid attribute and perform an action.", "find testid {locator} {action} {value}", "locator:str:r:Test ID;action:str:r:click fill check hover or text;value:str:o:Fill value"),
    ("browser_find_first", "Target first element matching CSS selector and perform an action.", "find first {locator} {action} {value}", "locator:str:r:CSS selector;action:str:r:click fill check hover or text;value:str:o:Fill value"),
    ("browser_find_last", "Target last element matching CSS selector and perform an action.", "find last {locator} {action} {value}", "locator:str:r:CSS selector;action:str:r:click fill check hover or text;value:str:o:Fill value"),
    ("browser_find_nth", "Target zero-based Nth element matching CSS selector and perform an action.", "find nth {index} {locator} {action} {value}", "index:int:r:Zero-based index;locator:str:r:CSS selector;action:str:r:click fill check hover or text;value:str:o:Fill value"),
])
