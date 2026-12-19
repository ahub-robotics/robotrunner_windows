"""Repair a final answer that breaks the engine's JSON output contract.

Every specialist is asked by the engine (orchestration.executor.agents.make_prompt)
to finish with a JSON value of a declared type. A model occasionally ends its turn
with empty text, prose or truncated JSON. The engine cannot parse that, so the task
fails although the work itself may be done.

This guard runs inside the agent's model middleware, after the model has answered
and before the agent loop ends. When the final message has no tool calls and its
text is not valid JSON, it asks the same model once more, in the same conversation,
either to continue the unfinished work with tools (without repeating completed
actions) or to restate the finished result as JSON. A model sometimes stops with an
empty message halfway through a task; forbidding tools there would turn a recoverable
pause into a failure. It applies to every agent and site; it never builds the result.
"""
from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

# Phrase written by orchestration.executor.agents.make_prompt (tested for drift).
EXPECTED_TYPE_PATTERN = re.compile(r"Devuelve el resultado con tipo JSON '([a-z]+)'")
FAILURE_KEY = "__rpa_failure__"

REPAIR_INSTRUCTION = (
    "Tu último mensaje no contiene ninguna llamada a herramienta ni un valor JSON válido de tipo "
    "{expected!r}, y el motor no puede leerlo. Revisa en esta conversación qué pasos del encargo "
    "ya se han completado. Si falta alguno, continúa ahora llamando a las herramientas necesarias, "
    "sin repetir acciones que ya se completaron. Si la tarea está terminada y verificada, responde "
    "únicamente con el valor JSON que exige el contrato, sin Markdown ni explicaciones. Si de verdad "
    "no puedes completarla o verificarla, responde únicamente con {{\"" + FAILURE_KEY + "\": "
    "{{\"message\": \"motivo\", \"evidence\": {{}}}}}}."
)
INVALID_TOOL_CALL_INSTRUCTION = (
    "Tu última llamada a {tools} no se ejecutó: sus argumentos llegaron incompletos o no eran JSON "
    "válido ({error}). Ninguna de esas llamadas tuvo efecto. Vuelve a llamar a la herramienta con "
    "argumentos JSON completos y válidos. Si envías muchos datos (por ejemplo muchas filas o un texto "
    "largo), divídelos en varias llamadas más pequeñas, de unas 20 filas como máximo, y continúa "
    "hasta completar el encargo."
)
# Truncated tool arguments can recur; allow one more attempt than for a bad final text.
MAX_INVALID_TOOL_CALL_REPAIRS = 2


def _text(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block if isinstance(block, str) else block.get("text", "")
            for block in content
            if isinstance(block, str) or (isinstance(block, dict)
                                          and block.get("type") in {"text", "output_text"})
        )
    return ""


def expected_type(messages: list[BaseMessage]) -> str | None:
    """JSON type the engine asked for in the task message, or None if not an engine task."""
    for message in messages:
        if isinstance(message, HumanMessage) or getattr(message, "type", None) == "human":
            match = EXPECTED_TYPE_PATTERN.search(_text(message))
            if match:
                return match.group(1)
    return None


def is_valid_final_text(text: str) -> bool:
    """Same acceptance rule as the engine's extract_result for non-string types."""
    stripped = text.strip()
    fence = chr(96) * 3
    if stripped.startswith(fence) and stripped.endswith(fence):
        lines = stripped.splitlines()
        if lines and lines[0].lower() in {fence, fence + "json"}:
            stripped = "\n".join(lines[1:-1]).strip()
    try:
        json.loads(stripped)
    except (TypeError, ValueError):
        return False
    return True


def _final_message(response: Any) -> AIMessage | None:
    messages = getattr(response, "result", None)
    if messages is None and isinstance(response, AIMessage):
        messages = [response]
    if not messages:
        return None
    last = messages[-1]
    if not isinstance(last, AIMessage) or last.tool_calls:
        return None
    return last


def _invalid_tool_calls(final: AIMessage | None) -> list[dict]:
    """Tool calls whose arguments could not be parsed; the agent loop silently drops them."""
    return list(getattr(final, "invalid_tool_calls", None) or []) if final is not None else []


def needs_repair(request: Any, response: Any) -> tuple[bool, str | None]:
    if getattr(response, "structured_response", None) is not None:
        return False, None
    final = _final_message(response)
    expected = expected_type(list(getattr(request, "messages", []) or []))
    if _invalid_tool_calls(final):
        # Applies to any conversation: an unparsed call would otherwise end the agent
        # loop as if the model had finished, with the requested work never done.
        return True, expected
    if expected in (None, "string"):
        return False, expected
    if final is None:
        return False, expected
    return not is_valid_final_text(_text(final)), expected


def _instruction(final: AIMessage | None, expected: str | None) -> str:
    invalid = _invalid_tool_calls(final)
    if invalid:
        tools = ", ".join(sorted({str(call.get("name") or "una herramienta") for call in invalid}))
        error = " ".join(str(invalid[0].get("error") or "JSON no válido").split())
        marker = "are not valid JSON."
        if marker in error:
            error = "JSON no válido: " + error.split(marker, 1)[1].strip()
        return INVALID_TOOL_CALL_INSTRUCTION.format(tools=tools, error=error[:300])
    return REPAIR_INSTRUCTION.format(expected=expected)


def repair_request(request: Any, response: Any, expected: str | None) -> Any:
    final = _final_message(response)
    previous = [final] if final is not None and _text(final).strip() else []
    return request.override(messages=[
        *request.messages, *previous,
        HumanMessage(content=_instruction(final, expected)),
    ])


def _repairs_allowed(response: Any) -> int:
    return MAX_INVALID_TOOL_CALL_REPAIRS if _invalid_tool_calls(_final_message(response)) else 1


def with_final_answer_repair(request: Any, call):
    """Invoke ``call(request)`` and ask again, in-conversation, when its end is unusable."""
    response = call(request)
    used = 0
    while used < _repairs_allowed(response):
        repair, expected = needs_repair(request, response)
        if not repair:
            break
        used += 1
        response = call(repair_request(request, response, expected))
    return response


async def awith_final_answer_repair(request: Any, call):
    response = await call(request)
    used = 0
    while used < _repairs_allowed(response):
        repair, expected = needs_repair(request, response)
        if not repair:
            break
        used += 1
        response = await call(repair_request(request, response, expected))
    return response
