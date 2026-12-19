from toolset.browser.catalog import register

register("Auth vault", [
    ("browser_auth_save", "Save named authentication profile; password is supplied through stdin rather than a CLI flag.", "auth save {name} --url {url} --username {username} --password-stdin {--username-selector:username_selector} {--password-selector:password_selector} {--submit-selector:submit_selector}", "name:str:r:Profile name;url:str:r:Login URL;username:str:r:Username;password:str:r:Password sent via stdin;username_selector:str:o:Username input selector;password_selector:str:o:Password input selector;submit_selector:str:o:Submit button selector"),
    ("browser_auth_login", "Log in with saved auth profile or credential provider, optionally staying on current page and overriding selectors.", "auth login {name} {?--no-navigate:no_navigate} {--credential-provider:credential_provider} {--item:item} {--url:url} {--username-selector:username_selector} {--password-selector:password_selector} {--submit-selector:submit_selector}", "name:str:r:Auth profile;no_navigate:bool:o:Keep current URL after origin validation;credential_provider:str:o:Plugin name;item:str:o:Vault item ref;url:str:o:Expected login origin URL;username_selector:str:o:Username selector;password_selector:str:o:Password selector;submit_selector:str:o:Submit selector"),
    ("browser_auth_list", "List saved credential profile names and URLs without secrets.", "auth list", ""),
    ("browser_auth_show", "Show metadata of a named auth profile without exposing password.", "auth show {name}", "name:str:r:Profile name"),
    ("browser_auth_delete", "Delete a stored authentication profile.", "auth delete {name}", "name:str:r:Profile name"),
    ("browser_plugin_add", "Install an agent-browser plugin from npm or GitHub.", "plugin add {reference}", "reference:str:r:NPM or GitHub plugin reference"),
    ("browser_plugin_list", "List configured plugins.", "plugin list", ""),
    ("browser_plugin_show", "Inspect one installed plugin.", "plugin show {name}", "name:str:r:Plugin name"),
    ("browser_plugin_run", "Invoke a configured plugin capability with JSON payload.", "plugin run {name} {kind} --payload {payload}", "name:str:r:Plugin name;kind:str:r:Plugin request type;payload:json:r:Plugin JSON arguments"),
])
