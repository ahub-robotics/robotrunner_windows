from toolset.browser.catalog import register

register("Init scripts", [
    ("browser_removeinitscript", "Remove an earlier registered browser init script by identifier.", "removeinitscript {identifier}", "identifier:str:r:Init script ID"),
])
