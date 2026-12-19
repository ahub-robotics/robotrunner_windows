from toolset.browser.catalog import register

register("Tabs & frames", [
    ("browser_tab_list", "List tabs, showing stable tN IDs and labels.", "tab", ""),
    ("browser_tab_new", "Create browser tab with optional URL and stable label.", "tab new {--label:label} {url}", "url:str:o:Initial URL;label:str:o:Unique tab label"),
    ("browser_tab_switch", "Select active browser tab by stable tN ID or label.", "tab {tab}", "tab:str:r:Tab ID or label"),
    ("browser_tab_close", "Close active tab or a specified tab ID or label.", "tab close {tab}", "tab:str:o:Tab ID or label"),
    ("browser_window_new", "Open a new browser window.", "window new", ""),
    ("browser_frame_switch", "Enter iframe by CSS selector, @e ref, frame name or URL, or return to main.", "frame {selector}", "selector:str:r:Frame selector or main"),
])
