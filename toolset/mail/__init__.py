"""Correo por IMAP/SMTP: leer, buscar, descargar adjuntos, enviar y responder."""
from .client import MailClient, MailError
from .executor import MailExecutor, MailSettings

__all__ = ["MailClient", "MailError", "MailExecutor", "MailSettings"]
