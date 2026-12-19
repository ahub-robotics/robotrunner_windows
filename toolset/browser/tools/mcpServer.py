from toolset.browser.catalog import register

register("MCP server", [
    ("browser_mcp_server_info", "Explain how to launch 'agent-browser mcp' in a separate persistent stdio subprocess; do not run a blocking server as a tool.", "mcp --help", ""),
])
