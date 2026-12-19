"""Agente de reconocimiento: observa las fuentes antes de planificar.

No se registra en el catálogo del planificador: es una fase previa, no un agente
que el plan pueda invocar. Su construcción es perezosa para que el cargador de
agentes pueda importar este módulo sin crear ejecutores ni modelos.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from agents.utils.model_config import AgentModelConfigMiddleware, default_openrouter_model
from models.Dossier import Dossier
from prompts.recon_prompts import SYSTEM_PROMPT
from services.recon_guard import GRANTABLE, Denied, ReconInteraction, ReconPolicy


# Herramientas de navegador expuestas. Las que interactúan pasan por ReconPolicy.
RECON_BROWSER_TOOLS = frozenset({
    "browser_open", "browser_read", "browser_snapshot", "browser_screenshot",
    "browser_click", "browser_dblclick", "browser_hover", "browser_focus",
    "browser_fill", "browser_type", "browser_press", "browser_select", "browser_check", "browser_uncheck",
    "browser_scroll", "browser_scrollintoview",
    "browser_get_text", "browser_get_html", "browser_get_value", "browser_get_attr", "browser_get_title",
    "browser_get_url", "browser_get_count", "browser_get_box", "browser_get_styles",
    "browser_is_visible", "browser_is_enabled", "browser_is_checked",
    "browser_find_role", "browser_find_text", "browser_find_label", "browser_find_placeholder",
    "browser_find_alt", "browser_find_title", "browser_find_testid", "browser_find_first",
    "browser_find_last", "browser_find_nth",
    "browser_wait_selector", "browser_wait_ms", "browser_wait_text", "browser_wait_url", "browser_wait_load",
    "browser_back", "browser_forward", "browser_reload",
    "browser_tab_list", "browser_tab_new", "browser_tab_switch", "browser_frame_switch",
    "browser_dialog_status", "browser_dialog_dismiss", "browser_dialog_accept",
    "browser_set_viewport",
    "browser_download", "browser_download_wait", "browser_save_resource",
    "browser_inspect_control", "browser_adjust_range",
    "browser_get_links", "browser_check_collection_end", "browser_read_table",
})
RECON_BROWSER_GROUPS = ["Core", "Get info", "Check state", "Find elements", "Wait", "Navigation",
                        "Tabs & frames", "Dialogs", "Downloads", "Settings", "Controls", "Extraction"]

# Herramientas de sistema de solo lectura, más la descarga HTTP restringida al sandbox.
RECON_SYSTEM_TOOLS = (
    "system_get_clock", "system_get_context", "system_known_folder",
    "system_resolve_path", "system_join_path", "system_path_exists", "system_path_info",
    "system_list_directory", "system_find_files", "system_detect_file_type",
    "system_read_text", "system_read_lines", "system_find_in_files", "system_detect_encoding",
    "system_read_json", "system_read_csv", "system_read_xml", "system_list_archive",
    "system_hash_file", "system_inspect_csv",
    "system_normalize_date", "system_normalize_decimal", "system_compare_dates",
    "system_download_file",
)


class _PermissionArgs(BaseModel):
    category: str = Field(description="Una de: " + ", ".join(sorted(GRANTABLE)))
    target: str = Field(description="Control, URL o diálogo sobre el que se actuaría.")
    reason: str = Field(description="Por qué es imprescindible para planificar.")


class _QuestionArgs(BaseModel):
    question: str
    why_it_matters: str
    default_assumption: str = Field(description="Qué se asumirá si el usuario no responde.")


def _interaction_tools(interaction: ReconInteraction) -> list[StructuredTool]:
    def request_permission(category: str, target: str, reason: str) -> str:
        granted, message = interaction.request_permission(category, target, reason)
        return json.dumps({"granted": granted, "message": message}, ensure_ascii=False)

    def ask_user(question: str, why_it_matters: str, default_assumption: str) -> str:
        record = interaction.ask(question, why_it_matters, default_assumption)
        return json.dumps({"answer": record["answer"], "source": record["source"],
                           "note": "Si source=assumption, regístralo en assumptions del dossier."},
                          ensure_ascii=False)

    return [
        StructuredTool.from_function(
            func=request_permission, name="recon_request_permission", args_schema=_PermissionArgs,
            description="Solo tras un BLOQUEO del guardián con categoría concedible (login, unknown, "
                        "external_navigation, dialog_accept). No sirve para acciones ya permitidas ni para "
                        "entregar el dossier (usa la herramienta Dossier). Enviar, iniciar procesos, comprar, "
                        "borrar o subir nunca se conceden."),
        StructuredTool.from_function(
            func=ask_user, name="recon_ask_user", args_schema=_QuestionArgs,
            description="Pregunta al usuario una duda que cambiaría el plan. Según la configuración, "
                        "responde el usuario o se usa el supuesto por defecto."),
    ]


class ReconGuardMiddleware(AgentMiddleware):
    """Aplica ReconPolicy a cada llamada antes de ejecutarla."""

    def __init__(self, policy: ReconPolicy):
        super().__init__()
        self.policy = policy

    def _guarded(self, request):
        call = request.tool_call
        name = call.get("name", "")
        if name == Dossier.__name__:
            return request, None
        try:
            args = self.policy.check(name, call.get("args") or {})
        except Denied as error:
            self.policy.record_block(name, call.get("args") or {}, error)
            content = json.dumps({"ok": False, "blocked": True, "category": error.category,
                                  "error": str(error)}, ensure_ascii=False)
            return request, ToolMessage(content=content, tool_call_id=call["id"], name=name, status="error")
        return request.override(tool_call={**call, "args": args}), None

    def wrap_tool_call(self, request, handler):
        request, blocked = self._guarded(request)
        return blocked if blocked is not None else handler(request)

    async def awrap_tool_call(self, request, handler):
        request, blocked = self._guarded(request)
        return blocked if blocked is not None else await handler(request)


def select_tools(tools, names) -> list:
    wanted = set(names)
    selected, seen = [], set()
    for tool in tools:
        if tool.name in wanted and tool.name not in seen:
            selected.append(tool)
            seen.add(tool.name)
    return selected


def build_recon_tools(*, browser_executor, system_executor, document_executor,
                      interaction: ReconInteraction) -> list:
    tools = select_tools(browser_executor.tools, RECON_BROWSER_TOOLS)
    tools += select_tools(system_executor.tools, RECON_SYSTEM_TOOLS)
    tools += list(document_executor.tools)
    from toolset.data.inspect import inspection_tools
    tools += inspection_tools()  # tablas, SQLite y plantillas de documento (solo lectura)
    tools += _interaction_tools(interaction)
    return tools


def build_recon_agent(*, policy: ReconPolicy, tools: list, model: Any = None):
    model = default_openrouter_model("recon") if model is None else model
    return create_agent(
        model=model,
        tools=tools,
        system_prompt=SYSTEM_PROMPT,
        name="ReconAgent",
        response_format=ToolStrategy(schema=Dossier),
        middleware=[AgentModelConfigMiddleware("recon"), ReconGuardMiddleware(policy)],
    )


def recon_browser_executor(session: str = "recon"):
    from toolset.browser.executor import BrowserExecutor

    return BrowserExecutor(session=session, timeout=90, groups=RECON_BROWSER_GROUPS)


def recon_system_executor(sandbox: Path):
    from toolset.system.executor import SystemExecutor

    return SystemExecutor(base_dir=Path(__file__).resolve().parents[1], state_dir=Path(sandbox) / ".rpa-system")


def recon_document_executor():
    from toolset.document import DocumentExecutor

    return DocumentExecutor(base_dir=Path(__file__).resolve().parents[1])
