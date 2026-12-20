"""
Central secret redaction for Robot Runner RDP sessions.

This module is intentionally dependency-free (stdlib only) so that every other
module -- including :mod:`models.errors` -- can import it without creating an
import cycle.

Design decision (documented on purpose)
---------------------------------------
We deliberately do **not** keep a global registry of plaintext secrets in order
to scrub them from arbitrary text later.  Such a registry would keep passwords
resident in the process heap for the whole lifetime of the service, which
directly contradicts the "minimise the time a secret stays in memory"
requirement.  Instead redaction is:

* **structural** -- any mapping key that looks like a secret is masked;
* **pattern based** -- well known secret-bearing syntaxes (``/p:``, ``password=``,
  ``Authorization: Bearer ...``) are masked in free text;
* **type based** -- :class:`Secret` values never render their content.

Anything that is genuinely sensitive must be carried in a :class:`Secret`, never
in a plain ``str``.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Mapping, MutableMapping, Optional, Sequence

__all__ = [
    "REDACTED",
    "Secret",
    "SecretAlreadyClearedError",
    "RedactingFilter",
    "is_secret_key",
    "redact_value",
    "redact_mapping",
    "redact_text",
    "redact_command",
]

#: Replacement token used everywhere a secret would have been rendered.
REDACTED = "***REDACTED***"

#: Maximum recursion depth applied when walking nested structures.
_MAX_DEPTH = 12

#: Mapping keys whose *value* must never be logged.
_SECRET_KEY_RE = re.compile(
    r"(?:^|[_\-.])(?:"
    r"pass(?:word|wd|phrase)?|pwd|secret|token|api[_\-]?key|apikey|"
    r"credential|credentials|auth|authorization|private[_\-]?key|"
    r"license[_\-]?key|licence[_\-]?key|cookie|session[_\-]?key|"
    r"client[_\-]?secret|refresh[_\-]?token|access[_\-]?token|shared[_\-]?key"
    r")(?:$|[_\-.])",
    re.IGNORECASE,
)

#: Free-text patterns that carry a secret in a well known syntax.
#: Each pattern must expose the secret in group ``"secret"``.
_TEXT_PATTERNS: Sequence[re.Pattern[str]] = (
    # FreeRDP / mstsc style switches:  /p:hunter2   /gp:hunter2   /smartcard-logon:pin
    re.compile(r"(?P<prefix>(?:^|\s)/(?:g?p|pin|password)\s*:)(?P<secret>\S+)"),
    # key=value  /  key: value  /  key => value  /  "key": "value"
    # `=>` must precede `=` in the alternation, otherwise `token => x` matches
    # `=` and masks the `>` instead of the value.
    re.compile(
        r"(?P<prefix>[\"']?\b(?:pass(?:word|wd|phrase)?|pwd|secret|token|"
        r"api[_-]?key|private[_-]?key|license[_-]?key|client[_-]?secret)\b[\"']?"
        r"\s*(?:=>|=|:)\s*)"
        r"(?P<secret>\"[^\"]*\"|'[^']*'|\S+)",
        re.IGNORECASE,
    ),
    # HTTP authorization headers
    re.compile(
        r"(?P<prefix>\bAuthorization\s*:\s*(?:Bearer|Basic|Token)\s+)(?P<secret>\S+)",
        re.IGNORECASE,
    ),
    # URLs embedding credentials:  https://user:secret@host
    re.compile(r"(?P<prefix>://[^\s:/@]+:)(?P<secret>[^\s@/]+)(?=@)"),
)


#: Mapping keys whose list value is an argv-style command line.
_ARGV_KEYS = frozenset(
    {"command", "cmd", "argv", "args", "arguments_list", "cmdline", "command_line"}
)


class SecretAlreadyClearedError(RuntimeError):
    """Raised when a :class:`Secret` is used after :meth:`Secret.clear`."""


class Secret:
    """A password-like value that never renders itself.

    The payload is stored in a :class:`bytearray` so that :meth:`clear` can
    actually zero the bytes -- something impossible with an immutable ``str``.

    Typical use::

        with credential_store.get_secret(user) as secret:
            proc.stdin.write(secret.reveal_bytes())
        # secret is zeroed on context exit
    """

    __slots__ = ("_buffer", "_cleared", "_label")

    def __init__(self, value: "str | bytes | bytearray", *, label: str = "secret") -> None:
        if isinstance(value, str):
            buffer = bytearray(value.encode("utf-8"))
        elif isinstance(value, (bytes, bytearray)):
            buffer = bytearray(value)
        else:  # pragma: no cover - defensive
            raise TypeError(f"Secret expects str/bytes, got {type(value).__name__}")
        self._buffer: Optional[bytearray] = buffer
        self._cleared = False
        self._label = label

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self) -> "Secret":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.clear()

    def clear(self) -> None:
        """Zero the underlying buffer and mark the secret unusable."""
        buffer, self._buffer = self._buffer, None
        self._cleared = True
        if buffer is not None:
            for index in range(len(buffer)):
                buffer[index] = 0
            del buffer[:]

    @property
    def cleared(self) -> bool:
        return self._cleared

    # -- access ------------------------------------------------------------
    def _require(self) -> bytearray:
        if self._buffer is None:
            raise SecretAlreadyClearedError(
                f"secret '{self._label}' has already been cleared"
            )
        return self._buffer

    def reveal_bytes(self) -> bytes:
        """Return the raw secret. Keep the result alive as briefly as possible."""
        return bytes(self._require())

    def reveal_str(self) -> str:
        """Return the secret decoded as UTF-8."""
        return self._require().decode("utf-8")

    def is_empty(self) -> bool:
        return len(self._require()) == 0

    # -- safety ------------------------------------------------------------
    def __repr__(self) -> str:
        state = "cleared" if self._cleared else "set"
        return f"<Secret {self._label} {state}>"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:  # noqa: D105 - avoid f-string leaks
        return repr(self)

    def __bool__(self) -> bool:
        return self._buffer is not None and len(self._buffer) > 0

    def __eq__(self, other: object) -> bool:  # pragma: no cover - not meaningful
        return self is other

    __hash__ = object.__hash__

    def __reduce__(self):  # pragma: no cover - defensive
        raise TypeError("Secret objects must never be pickled or serialised")

    def __getstate__(self):  # pragma: no cover - defensive
        raise TypeError("Secret objects must never be pickled or serialised")

    def __del__(self) -> None:  # pragma: no cover - GC timing dependent
        try:
            self.clear()
        except Exception:
            pass


def is_secret_key(key: Any) -> bool:
    """Return ``True`` when *key* names a value that must be redacted."""
    if not isinstance(key, str):
        return False
    # `_SECRET_KEY_RE` needs a delimiter on both sides; pad so bare keys match.
    return bool(_SECRET_KEY_RE.search(f".{key}."))


def redact_text(value: str) -> str:
    """Mask well known secret-bearing syntaxes inside free text."""
    if not value:
        return value
    result = value
    for pattern in _TEXT_PATTERNS:
        result = pattern.sub(lambda m: f"{m.group('prefix')}{REDACTED}", result)
    return result


def redact_value(value: Any, *, _depth: int = 0, _key: Any = None) -> Any:
    """Recursively redact *value*.

    ``dict`` keys are inspected with :func:`is_secret_key`; strings are scrubbed
    with :func:`redact_text`; :class:`Secret` instances are replaced by their
    safe ``repr``.
    """
    if isinstance(value, Secret):
        return REDACTED
    if _key is not None and is_secret_key(_key):
        # A bool or None under a secret-sounding key cannot itself be a secret
        # (`user_token_available: True` is a diagnostic, not a credential), and
        # masking it would destroy useful troubleshooting output. Every other
        # scalar -- including int, which could be a PIN -- is masked.
        if value is None or isinstance(value, bool):
            return value
        if not isinstance(value, (Mapping, list, tuple, set, frozenset)):
            return REDACTED
        # Containers under a secret-sounding key (`credentials: {...}`) are
        # structure, not secrets: recurse so the individual leaves get masked
        # and the shape stays readable in logs.
    if _depth >= _MAX_DEPTH:
        return "<max-depth>"
    if _key is not None and isinstance(value, (list, tuple)) \
            and str(_key).lower() in _ARGV_KEYS:
        # Positional secrets (`["--password", "hunter2"]`) are invisible to the
        # per-element text rules, so argv-shaped lists get argv-aware handling.
        redacted_argv = redact_command([str(item) for item in value])
        return tuple(redacted_argv) if isinstance(value, tuple) else redacted_argv
    if isinstance(value, Mapping):
        return {
            key: redact_value(item, _depth=_depth + 1, _key=key)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        redacted: list[Any] = [
            redact_value(item, _depth=_depth + 1) for item in value
        ]
        if isinstance(value, tuple):
            return tuple(redacted)
        if isinstance(value, (set, frozenset)):
            return type(value)(redacted)  # type: ignore[call-arg]
        return redacted
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    return value


def redact_mapping(mapping: Optional[Mapping[str, Any]]) -> "dict[str, Any]":
    """Redact a mapping, tolerating ``None``."""
    if not mapping:
        return {}
    return {key: redact_value(value, _key=key) for key, value in mapping.items()}


def redact_command(command: Optional[Iterable[str]]) -> "list[str]":
    """Redact an argv-style command line.

    Handles both ``["--password", "hunter2"]`` and ``["/p:hunter2"]`` shapes.
    """
    if not command:
        return []
    result: list[str] = []
    mask_next = False
    for raw in command:
        token = str(raw)
        if mask_next:
            result.append(REDACTED)
            mask_next = False
            continue
        stripped = token.lstrip("-/")
        name = stripped.split("=", 1)[0].split(":", 1)[0]
        if is_secret_key(name) or name.lower() in {"p", "gp", "pin"}:
            if "=" in token or ":" in token:
                result.append(redact_text(token) if ":" in token else
                              f"{token.split('=', 1)[0]}={REDACTED}")
            else:
                result.append(token)
                mask_next = True
            continue
        result.append(redact_text(token))
    return result


class RedactingFilter(logging.Filter):
    """Logging filter that redacts messages, args and structured extras.

    Attach it to every handler -- filters on a *logger* are not applied to
    records propagated from child loggers, filters on a *handler* always are.
    """

    #: Record attributes that are part of the structured payload we emit.
    STRUCTURED_FIELDS = ("event", "detail", "details", "context", "error", "extra")

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D102
        if record.args:
            # Render first, then redact. Redacting the *format string* on its
            # own would strip the '%s' placeholders and make the later
            # `msg % args` in getMessage() raise TypeError.
            try:
                rendered = record.getMessage()
            except Exception:  # noqa: BLE001 - malformed format string
                rendered = str(record.msg)
            record.msg = redact_text(rendered)
            record.args = None
        elif isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        elif isinstance(record.msg, Mapping):
            record.msg = redact_value(record.msg)

        for field in self.STRUCTURED_FIELDS:
            if hasattr(record, field):
                setattr(record, field, redact_value(getattr(record, field)))

        return True


def scrub_mutable_mapping(mapping: MutableMapping[str, Any]) -> None:
    """In-place redaction helper for dictionaries about to be serialised."""
    for key in list(mapping.keys()):
        mapping[key] = redact_value(mapping[key], _key=key)
