"""Limit screenshot images sent to a model without editing the agent's history."""

from __future__ import annotations

from collections.abc import Sequence

from langchain_core.messages import BaseMessage, ToolMessage


_IMAGE_TYPES = {"image_url", "image", "input_image"}
_OMITTED_SCREENSHOT = (
    "Captura anterior omitida del contexto visual; conserva los resultados de texto. "
    "Solicita una captura actual si necesitas verificar el estado."
)


def _is_image(block: object) -> bool:
    return (
        isinstance(block, dict)
        and isinstance(block.get("type"), str)
        and block.get("type") in _IMAGE_TYPES
        and block.get("omitted") is not True
    )


def _is_screenshot(message: BaseMessage) -> bool:
    return (
        isinstance(message, ToolMessage)
        and message.name == "browser_screenshot"
        and message.status != "error"
        and isinstance(message.content, list)
        and any(_is_image(block) for block in message.content)
    )


def limit_screenshot_history(
    messages: Sequence[BaseMessage], max_screenshots: int,
) -> list[BaseMessage]:
    """Retain images from the latest N successful screenshot tool messages.

    Only the outgoing view changes: text, tool-call pairs, IDs and other message
    metadata survive, and the original messages remain available to the runtime.
    User images and other tools' images are untouched. Failed screenshots and
    text-only results do not displace a successful screenshot from the window.
    """
    if type(max_screenshots) is not int or max_screenshots < 0:
        raise ValueError("max_screenshots must be a non-negative integer")

    result = list(messages)
    remaining = max_screenshots
    for index in range(len(result) - 1, -1, -1):
        message = result[index]
        if not _is_screenshot(message):
            continue
        if remaining:
            remaining -= 1
            continue
        content = [
            {"type": "text", "text": _OMITTED_SCREENSHOT} if _is_image(block) else block
            for block in message.content
        ]
        result[index] = message.model_copy(update={"content": content})
    return result


__all__ = ["limit_screenshot_history"]
