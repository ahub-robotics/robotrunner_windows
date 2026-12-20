"""Security primitives for Robot Runner unattended RDP sessions.

Only :mod:`security.redaction` is re-exported here.  ``credential_store`` must
be imported explicitly (``from security.credential_store import ...``) because
it depends on :mod:`models`, and :mod:`models.errors` imports this package --
eager re-export would create an import cycle.
"""
from .redaction import (  # noqa: F401
    REDACTED,
    RedactingFilter,
    Secret,
    SecretAlreadyClearedError,
    is_secret_key,
    redact_command,
    redact_mapping,
    redact_text,
    redact_value,
)

__all__ = [
    "REDACTED",
    "RedactingFilter",
    "Secret",
    "SecretAlreadyClearedError",
    "is_secret_key",
    "redact_command",
    "redact_mapping",
    "redact_text",
    "redact_value",
]
