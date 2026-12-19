"""Mensajería: Telegram, Slack, Microsoft Teams (webhook) y WhatsApp Cloud API."""
from .executor import MessagingExecutor, MessagingSettings
from .providers import Message, MessagingError

__all__ = ["Message", "MessagingError", "MessagingExecutor", "MessagingSettings"]
