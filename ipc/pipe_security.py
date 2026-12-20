"""Named-pipe naming and access control.

The executor pipe must be reachable by exactly two principals:

* ``NT AUTHORITY\\SYSTEM`` (the service) -- full control, and the *owner*;
* the robot account that will run the executor -- read/write only.

Everyone else, including other robot accounts and local administrators, is
denied by omission (the DACL is not protected against inheritance because pipe
objects have no parent, but we build it explicitly rather than inheriting).

The DACL is expressed as SDDL so that the construction logic is a pure function
and can be unit-tested on any platform.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional, Sequence

from models.errors import IpcError

from windows import _win32 as w32
from windows import win32_defs as defs

__all__ = [
    "PIPE_PREFIX",
    "sanitize_pipe_component",
    "executor_pipe_name",
    "control_pipe_name",
    "build_pipe_sddl",
    "build_pipe_security_attributes",
]

PIPE_PREFIX = r"\\.\pipe"

#: Pipe names may not contain a backslash; keep them boringly safe.
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
#: Runs of dots are collapsed so a caller-supplied id can never look like a
#: relative path component, even though the pipe namespace is flat.
_DOT_RUN = re.compile(r"\.{2,}")

#: Access mask granted to the robot account -- exactly
#: :data:`windows.win32_defs.PIPE_CLIENT_ACCESS`.
#:
#: Deliberately *not* ``FILE_ALL_ACCESS`` and deliberately without
#: ``FILE_CREATE_PIPE_INSTANCE`` (0x4): the robot must not be able to rewrite
#: the DACL, take ownership, or create a rogue instance of the pipe name.
_CLIENT_RIGHTS_SDDL = f"0x{defs.PIPE_CLIENT_ACCESS:08X}"


def sanitize_pipe_component(value: str, *, max_length: int = 64) -> str:
    """Make an arbitrary string safe to embed in a pipe name."""
    cleaned = _DOT_RUN.sub("-", _UNSAFE.sub("-", str(value))).strip("-.")
    if not cleaned:
        raise IpcError("pipe name component is empty after sanitisation")
    return cleaned[:max_length]


def executor_pipe_name(execution_id: str, *, prefix: str = "RobotRunner-exec") -> str:
    """Full pipe path for one execution."""
    return rf"{PIPE_PREFIX}\{prefix}-{sanitize_pipe_component(execution_id)}"


def control_pipe_name(name: str) -> str:
    """Full pipe path for the service control channel."""
    return rf"{PIPE_PREFIX}\{sanitize_pipe_component(name)}"


def build_pipe_sddl(
    client_sids: Optional[Iterable[str]] = None,
    *,
    extra_sddl_sids: Sequence[str] = (),
    owner_sid: str = "SY",
) -> str:
    """Return the SDDL string describing the pipe's security descriptor.

    Parameters
    ----------
    client_sids:
        SID strings (``S-1-5-21-...``) or SDDL aliases (``BA``) allowed to
        connect with read/write rights.
    extra_sddl_sids:
        Additional SDDL aliases, e.g. ``("BA",)`` for local administrators on
        the control pipe.
    owner_sid:
        Owner of the object; ``SY`` (LocalSystem) by default.

    Notes
    -----
    ``D:P`` marks the DACL as *protected* so no inherited ACEs are applied, and
    the absence of an ``A;;;WD`` ACE means ``Everyone`` gets nothing.  We also
    add an explicit deny for anonymous logon (``AN``) as defence in depth.
    """
    aces = [
        # LocalSystem: full control.
        "(A;;FA;;;SY)",
    ]
    for sid in list(client_sids or []) + list(extra_sddl_sids):
        sid = str(sid).strip()
        if not sid:
            continue
        if not re.fullmatch(r"S-1-[0-9-]+|[A-Z]{2,3}", sid):
            raise IpcError("invalid SID for pipe ACL", details={"sid": sid})
        aces.append(f"(A;;{_CLIENT_RIGHTS_SDDL};;;{sid})")
    # Explicit denies come first in the effective evaluation order we build.
    denies = "(D;;FA;;;AN)"
    return f"O:{owner_sid}G:{owner_sid}D:P{denies}{''.join(aces)}"


def build_pipe_security_attributes(
    client_sids: Optional[Iterable[str]] = None,
    *,
    extra_sddl_sids: Sequence[str] = (),
) -> Any:
    """Build a ``SECURITY_ATTRIBUTES`` for :func:`ipc.named_pipe.NamedPipeServer`.

    Raises :class:`models.errors.IpcError` if the descriptor cannot be built --
    we never fall back to a NULL DACL, which would grant everyone access.
    """
    w32.require_windows("build_pipe_security_attributes")
    import win32security  # type: ignore  # pragma: no cover - Windows only

    sddl = build_pipe_sddl(client_sids, extra_sddl_sids=extra_sddl_sids)
    try:  # pragma: no cover - Windows only
        descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            sddl, win32security.SDDL_REVISION_1
        )
    except Exception as exc:  # noqa: BLE001
        raise IpcError(
            "could not build the named pipe security descriptor",
            details={"sddl": sddl},
            cause=exc,
        ) from exc

    attributes = win32security.SECURITY_ATTRIBUTES()  # pragma: no cover
    attributes.SECURITY_DESCRIPTOR = descriptor  # pragma: no cover
    attributes.bInheritHandle = False  # pragma: no cover
    return attributes  # pragma: no cover


def resolve_user_sid(domain: Optional[str], username: str) -> str:
    """Resolve a Windows account to its SID string."""
    return w32.lookup_account_sid_string(domain, username)


def verify_pipe_server_is_system(pipe_handle: Any) -> bool:
    """Client-side check that the pipe we connected to is owned by SYSTEM.

    A client cannot impersonate its server, but it *can* read the object's
    owner.  Since only SYSTEM (or an administrator) can create an object owned
    by SYSTEM, this defeats an unprivileged squatter that created the pipe
    first in order to harvest job payloads.
    """
    owner = w32.get_handle_owner_sid(pipe_handle)
    if owner is None:
        return False
    return owner in (defs.LOCAL_SYSTEM_SID, "S-1-5-32-544")
