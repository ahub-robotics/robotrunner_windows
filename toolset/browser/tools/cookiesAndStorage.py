from toolset.browser.catalog import register

register("Cookies & storage", [
    ("browser_cookies", "List all browser cookies.", "cookies", ""),
    ("browser_cookies_set", "Create a browser cookie with optional privacy attributes.", "cookies set {name} {value} {?--http-only:http_only} {--same-site:same_site} {--domain:domain} {--path:path} {?--secure:secure}", "name:str:r:Cookie name;value:str:r:Cookie value;http_only:bool:o:HTTP-only;same_site:str:o:Strict Lax or None;domain:str:o:Cookie domain;path:str:o:Cookie path;secure:bool:o:Secure flag"),
    ("browser_cookies_clear", "Delete browser cookies.", "cookies clear", ""),
    ("browser_storage_local", "Read entire localStorage or one key.", "storage local {key}", "key:str:o:Optional storage key"),
    ("browser_storage_local_set", "Set a key in localStorage.", "storage local set {key} {value}", "key:str:r:Storage key;value:str:r:Storage value"),
    ("browser_storage_local_clear", "Clear localStorage.", "storage local clear", ""),
    ("browser_storage_session", "Read entire sessionStorage or one key.", "storage session {key}", "key:str:o:Optional storage key"),
    ("browser_storage_session_set", "Set a key in sessionStorage.", "storage session set {key} {value}", "key:str:r:Storage key;value:str:r:Storage value"),
    ("browser_storage_session_clear", "Clear sessionStorage.", "storage session clear", ""),
])
