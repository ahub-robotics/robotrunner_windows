"""Compatibility entry points for the browser's per-invocation model options."""

from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.messages import AIMessage

from agents.utils.model_config import AgentModelConfigMiddleware, resolve_agent_model_settings


def resolve_browser_model_settings(config: RunnableConfig | None = None) -> dict[str, Any]:
    """Keep the old two-option API while accepting the shared models config."""
    settings = resolve_agent_model_settings(config, "browser")
    return {key: settings[key] for key in ("temperature", "parallel_tool_calls")}


class BrowserModelConfigMiddleware(AgentModelConfigMiddleware):
    """Apply the common model configuration for the browser role."""

    def __init__(self):
        super().__init__("browser")

    def _guard_tool(self, request):
        # ToolNode puede paralelizar las llamadas de un mismo mensaje aunque
        # el proveedor normalmente respete parallel_tool_calls=False.
        messages = request.state.get("messages", [])
        latest = next((message for message in reversed(messages)
                       if isinstance(message, AIMessage)), None)
        if latest is not None and len(latest.tool_calls) > 1 and any(
            call.get("name") == "browser_solve_captcha" for call in latest.tool_calls
        ):
            raise ValueError(
                "browser_solve_captcha debe ejecutarse sola: comparte la sesión "
                "del navegador. Repite únicamente esa llamada, sin otras tools."
            )
        super()._guard_tool(request)
