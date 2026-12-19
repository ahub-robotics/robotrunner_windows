"""Show each collected-link sample once without changing runtime artifacts."""

from __future__ import annotations

from collections.abc import Sequence
import json

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage


def _omit_sample(text: str) -> str:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return text
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return text
    data = payload.get("data")
    if not isinstance(data, dict) or not ({"sample_urls", "sample_count"} & data.keys()):
        return text
    data.pop("sample_urls", None)
    data.pop("sample_count", None)
    data["sample_omitted_from_history"] = True
    return json.dumps(payload, ensure_ascii=False)


def _compact_content(content):
    if isinstance(content, str):
        return _omit_sample(content)
    if not isinstance(content, list):
        return content
    compacted = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            text = _omit_sample(block["text"])
            compacted.append({**block, "text": text} if text != block["text"] else block)
        elif isinstance(block, str):
            compacted.append(_omit_sample(block))
        else:
            compacted.append(block)
    return compacted


def compact_link_samples(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """Omit a link sample after the next model response has entered the history.

    A following AIMessage, including one that calls tools, establishes that the
    sample was already available in an earlier model turn. The latest tool round
    keeps its sample until that happens. This is history compaction, not a claim
    that the model checked or approved the sample.

    Only the outgoing view changes. Original content, full URL artifacts, IDs,
    tool-call pairs, errors and unrelated messages remain available to runtime.
    """
    result = list(messages)
    following_model_response = False
    for index in range(len(result) - 1, -1, -1):
        message = result[index]
        if isinstance(message, AIMessage):
            following_model_response = True
            continue
        if (not following_model_response or not isinstance(message, ToolMessage)
                or message.name != "browser_get_links" or message.status == "error"):
            continue
        content = _compact_content(message.content)
        if content != message.content:
            result[index] = message.model_copy(update={"content": content})
    return result


__all__ = ["compact_link_samples"]
