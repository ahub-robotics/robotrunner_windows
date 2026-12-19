from toolset.browser.catalog import register

register("Settings", [
    ("browser_set_viewport", "Set browser viewport width, height, and optional device pixel scale.", "set viewport {width} {height} {scale}", "width:int:r:Width pixels;height:int:r:Height pixels;scale:float:o:Device pixel ratio"),
    ("browser_set_device", "Emulate a named device such as iPhone 14.", "set device {name}", "name:str:r:Device name"),
    ("browser_set_geo", "Emulate geolocation coordinates.", "set geo {latitude} {longitude}", "latitude:float:r:Latitude;longitude:float:r:Longitude"),
    ("browser_set_offline", "Toggle browser offline network simulation.", "set offline {mode}", "mode:str:r:on or off"),
    ("browser_set_headers", "Set additional HTTP request headers for tabs.", "set headers {headers}", "headers:json:r:JSON object of headers"),
    ("browser_set_credentials", "Set HTTP Basic authentication for current and future tabs; treat password as secret.", "set credentials {username} {password}", "username:str:r:Basic auth username;password:str:r:Basic auth password"),
    ("browser_set_media", "Emulate dark or light color scheme for session.", "set media {scheme}", "scheme:str:r:dark or light"),
])
