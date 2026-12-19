"""Internal, journaled readiness check for an explicitly configured CDP target."""
from __future__ import annotations

import json

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict

from toolset.browser.cdp import configured_target


class _ProbeInputs(BaseModel):
    model_config = ConfigDict(extra="forbid")


def configured_cdp(executor) -> str | None:
    """Honor the same flag-over-environment precedence as the installed CLI."""
    # Reusable adapters also accept injected executors without browser-specific
    # configuration. Only an explicitly available target enables this probe.
    return configured_target(getattr(executor, "_process_env", {}),
                             getattr(executor, "extra_global_args", ()))


def connection_probe(executor, target: str) -> StructuredTool:
    """Build a private tool; never expose it or the connection target to the actor.

    One invocation attaches to the explicit target and then reads the current
    page. It does not navigate, fall back to a local browser, or retry. The
    invocation's existing callbacks journal this complete readiness boundary.
    """
    def probe() -> dict:
        checks = []
        with executor.lock:
            for operation, arguments in (("connect", ["connect", target]), ("read", ["get", "url"])):
                try:
                    if not isinstance(target, str) or not target.strip() or target.startswith("-"):
                        raise ValueError("The configured CDP target is invalid")
                    response = json.loads(executor.run(arguments))
                    checks.append({"operation": operation, "response": response})
                    inner = json.loads(response.get("stdout", "")) if isinstance(response, dict) else None
                    if (not isinstance(response, dict) or response.get("ok") is not True
                            or not isinstance(inner, dict) or inner.get("success") is not True):
                        error = (inner.get("error") if isinstance(inner, dict) else None)
                        error = error or (response.get("error") or response.get("stderr")
                                          if isinstance(response, dict) else None)
                        raise ValueError(str(error or "Browser readiness returned no successful JSON response"))
                    if operation == "read":
                        data = inner.get("data")
                        if not isinstance(data, dict) or not isinstance(data.get("url"), str) or not data["url"]:
                            raise ValueError("Browser readiness returned no current page URL")
                except Exception as exc:
                    cause = f"Browser connection readiness failed during {operation}: {exc}"
                    return {"ok": False, "error": cause, "checks": checks,
                            "technical_error": {"code": "browser_connection_unavailable", "scope": "resource",
                                                "cause": cause, "action": "reconnect", "stage": "connection"}}
        return {"ok": True, "data": {"connection_checked": True, "page_read": True}, "checks": checks}

    return StructuredTool.from_function(
        probe, name="browser_connection_probe", args_schema=_ProbeInputs,
        description="Check the installed browser connection before starting an objective.",
    )
