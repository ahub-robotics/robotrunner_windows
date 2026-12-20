"""Storage for robot account passwords.

Two backends are provided:

``WindowsCredentialManagerStore`` (default)
    Uses ``CredWrite``/``CredRead``/``CredDelete`` with
    ``CRED_PERSIST_LOCAL_MACHINE``.  The blob is encrypted by the OS under the
    *storing* account -- because the service runs as ``LocalSystem`` and writes
    to the machine store, the credential is readable by ``LocalSystem`` only.

``DpapiFileStore``
    Uses ``CryptProtectData`` with ``CRYPTPROTECT_LOCAL_MACHINE`` plus
    per-target entropy and writes the ciphertext to a file under
    ``%ProgramData%``.  Useful when the Credential Manager is unavailable
    (for example on Server Core images with the service disabled).

Both return a :class:`~security.redaction.Secret`, never a ``str``, and both
refuse to log or serialise the plaintext.

Known limitation (documented on purpose)
----------------------------------------
The Win32 APIs hand the plaintext back inside an immutable Python ``bytes``
object.  We copy it into a mutable :class:`Secret` and drop the reference
immediately, but that intermediate ``bytes`` cannot be zeroed from Python and
lives until the garbage collector reclaims it.  Reducing that window is why
every API here returns a ``Secret`` context manager rather than a string.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import sys
from abc import ABC, abstractmethod
from typing import Iterable, Optional

from models.config import CredentialBackend, CredentialsConfig
from models.credentials import RobotCredential, WindowsUser
from models.errors import CredentialNotFoundError, CredentialStoreError

from .redaction import Secret

__all__ = [
    "CredentialStore",
    "WindowsCredentialManagerStore",
    "DpapiFileStore",
    "InMemoryCredentialStore",
    "create_credential_store",
]

logger = logging.getLogger("robot_runner.rdp.credentials")

IS_WINDOWS = sys.platform == "win32"

#: Application-specific entropy mixed into every DPAPI blob.
_DPAPI_ENTROPY_BASE = b"RobotRunner/RdpSession/v1"


class CredentialStore(ABC):
    """Interface every credential backend implements."""

    @abstractmethod
    def store(self, user: WindowsUser, password: "str | bytes | Secret",
              *, overwrite: bool = True) -> None:
        """Register (or replace) the password for *user*."""

    @abstractmethod
    def get_secret(self, user: WindowsUser) -> Secret:
        """Return the password as a :class:`Secret`.

        Raises :class:`CredentialNotFoundError` when nothing is registered.
        """

    @abstractmethod
    def delete(self, user: WindowsUser) -> bool:
        """Remove the credential. Returns ``True`` if something was removed."""

    @abstractmethod
    def exists(self, user: WindowsUser) -> bool:
        """Return ``True`` when a credential is registered for *user*."""

    @abstractmethod
    def list_users(self) -> "list[str]":
        """Return the qualified user names this store knows about.

        Never returns passwords or blobs.
        """

    # -- shared helpers ----------------------------------------------------
    def update(self, user: WindowsUser, password: "str | bytes | Secret") -> None:
        """Alias of :meth:`store` with ``overwrite=True``."""
        self.store(user, password, overwrite=True)

    def get_credential(self, user: WindowsUser) -> RobotCredential:
        """Return a :class:`RobotCredential` -- use it as a context manager."""
        return RobotCredential(
            user=user,
            secret=self.get_secret(user),
            metadata={"backend": type(self).__name__},
        )

    @staticmethod
    def _to_bytes(password: "str | bytes | Secret") -> bytes:
        if isinstance(password, Secret):
            return password.reveal_bytes()
        if isinstance(password, str):
            return password.encode("utf-8")
        if isinstance(password, (bytes, bytearray)):
            return bytes(password)
        raise CredentialStoreError(
            "password must be str, bytes or Secret",
            details={"got": type(password).__name__},
        )

    @staticmethod
    def _validate(user: WindowsUser, password_bytes: bytes) -> None:
        if not password_bytes:
            raise CredentialStoreError(
                "refusing to store an empty password; unattended RDP logon "
                "requires a real password",
                details={"user": user.masked},
            )


class InMemoryCredentialStore(CredentialStore):
    """Test double. **Never** use in production -- nothing is encrypted."""

    def __init__(self) -> None:
        self._items: dict[str, bytearray] = {}

    def store(self, user: WindowsUser, password: "str | bytes | Secret",
              *, overwrite: bool = True) -> None:
        raw = self._to_bytes(password)
        self._validate(user, raw)
        if not overwrite and user.key in self._items:
            raise CredentialStoreError("credential already exists",
                                       details={"user": user.masked})
        self._items[user.key] = bytearray(raw)

    def get_secret(self, user: WindowsUser) -> Secret:
        try:
            return Secret(bytes(self._items[user.key]), label=user.masked)
        except KeyError as exc:
            raise CredentialNotFoundError(
                "no credential registered for the robot user",
                details={"user": user.masked},
            ) from exc

    def delete(self, user: WindowsUser) -> bool:
        buffer = self._items.pop(user.key, None)
        if buffer is None:
            return False
        for index in range(len(buffer)):
            buffer[index] = 0
        return True

    def exists(self, user: WindowsUser) -> bool:
        return user.key in self._items

    def list_users(self) -> "list[str]":
        return sorted(self._items)


class WindowsCredentialManagerStore(CredentialStore):
    """Windows Credential Manager backend (``CRED_TYPE_GENERIC``)."""

    def __init__(self, *, target_prefix: str = "RobotRunner") -> None:
        if not IS_WINDOWS:
            raise CredentialStoreError(
                "the Windows Credential Manager backend requires Windows",
                details={"platform": sys.platform},
            )
        try:
            import win32cred  # type: ignore  # noqa: F401
        except ImportError as exc:  # pragma: no cover - depends on install
            raise CredentialStoreError(
                "pywin32 (win32cred) is required for the Credential Manager backend",
                details={"error": str(exc)},
            ) from exc
        self._prefix = target_prefix.rstrip("/")

    # -- naming ------------------------------------------------------------
    def target_name(self, user: WindowsUser) -> str:
        """Credential Manager target: ``RobotRunner/DOMAIN\\user``."""
        return f"{self._prefix}/{user.qualified}"

    # -- operations --------------------------------------------------------
    def store(self, user: WindowsUser, password: "str | bytes | Secret",
              *, overwrite: bool = True) -> None:
        import win32cred  # type: ignore

        raw = self._to_bytes(password)
        self._validate(user, raw)
        if not overwrite and self.exists(user):
            raise CredentialStoreError(
                "a credential is already registered for this user",
                details={"user": user.masked},
            )
        # CredWrite expects the blob as raw bytes; Windows stores it opaquely.
        credential = {
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": self.target_name(user),
            "UserName": user.qualified,
            "CredentialBlob": raw.decode("utf-8"),
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
            "Comment": "Robot Runner unattended RDP session account",
        }
        try:
            win32cred.CredWrite(credential, 0)
        except Exception as exc:  # noqa: BLE001
            raise CredentialStoreError(
                "could not write the credential to the Windows Credential Manager",
                details={"user": user.masked, "target": self.target_name(user)},
                cause=exc,
            ) from exc
        finally:
            credential["CredentialBlob"] = ""
            del credential
        logger.info(
            "credential stored",
            extra={"event": "credential.stored", "detail": {"user": user.masked}},
        )

    def get_secret(self, user: WindowsUser) -> Secret:
        import win32cred  # type: ignore

        target = self.target_name(user)
        try:
            entry = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC, 0)
        except Exception as exc:  # noqa: BLE001
            code = exc.args[0] if getattr(exc, "args", None) else None
            if code == 1168:  # ERROR_NOT_FOUND
                raise CredentialNotFoundError(
                    "no credential registered for the robot user",
                    details={"user": user.masked, "target": target},
                ) from exc
            raise CredentialStoreError(
                "could not read the credential from the Windows Credential Manager",
                win32_code=code if isinstance(code, int) else None,
                details={"user": user.masked, "target": target},
                cause=exc,
            ) from exc

        blob = entry.get("CredentialBlob")
        if blob is None:
            raise CredentialNotFoundError(
                "the stored credential has no password blob",
                details={"user": user.masked},
            )
        # pywin32 returns UTF-16-LE bytes for the blob it wrote from a str.
        if isinstance(blob, (bytes, bytearray)):
            try:
                text = bytes(blob).decode("utf-16-le")
            except UnicodeDecodeError:
                text = bytes(blob).decode("utf-8", errors="strict")
            secret = Secret(text, label=user.masked)
        else:
            secret = Secret(str(blob), label=user.masked)
        # Drop every reference we control as early as possible.
        entry["CredentialBlob"] = None
        del entry, blob
        return secret

    def delete(self, user: WindowsUser) -> bool:
        import win32cred  # type: ignore

        try:
            win32cred.CredDelete(self.target_name(user), win32cred.CRED_TYPE_GENERIC, 0)
        except Exception as exc:  # noqa: BLE001
            code = exc.args[0] if getattr(exc, "args", None) else None
            if code == 1168:  # ERROR_NOT_FOUND
                return False
            raise CredentialStoreError(
                "could not delete the credential",
                win32_code=code if isinstance(code, int) else None,
                details={"user": user.masked},
                cause=exc,
            ) from exc
        logger.info(
            "credential deleted",
            extra={"event": "credential.deleted", "detail": {"user": user.masked}},
        )
        return True

    def exists(self, user: WindowsUser) -> bool:
        try:
            secret = self.get_secret(user)
        except CredentialNotFoundError:
            return False
        secret.clear()
        return True

    def list_users(self) -> "list[str]":
        """Enumerate only *our* targets, and only their user names."""
        import win32cred  # type: ignore

        try:
            entries = win32cred.CredEnumerate(f"{self._prefix}/*", 0)
        except Exception as exc:  # noqa: BLE001
            code = exc.args[0] if getattr(exc, "args", None) else None
            if code == 1168:  # ERROR_NOT_FOUND -- nothing registered yet
                return []
            raise CredentialStoreError(
                "could not enumerate credentials",
                win32_code=code if isinstance(code, int) else None,
                cause=exc,
            ) from exc
        return sorted(str(entry.get("UserName") or "") for entry in (entries or []))


class DpapiFileStore(CredentialStore):
    """DPAPI (``CryptProtectData``) backend writing to ``%ProgramData%``."""

    def __init__(self, directory: str) -> None:
        if not IS_WINDOWS:
            raise CredentialStoreError(
                "the DPAPI backend requires Windows",
                details={"platform": sys.platform},
            )
        try:
            import win32crypt  # type: ignore  # noqa: F401
        except ImportError as exc:  # pragma: no cover - depends on install
            raise CredentialStoreError(
                "pywin32 (win32crypt) is required for the DPAPI backend",
                details={"error": str(exc)},
            ) from exc
        self._directory = directory
        os.makedirs(self._directory, exist_ok=True)

    def _path(self, user: WindowsUser) -> str:
        safe = base64.urlsafe_b64encode(user.key.encode("utf-8")).decode("ascii")
        return os.path.join(self._directory, f"{safe}.dpapi")

    @staticmethod
    def _entropy(user: WindowsUser) -> bytes:
        return _DPAPI_ENTROPY_BASE + b"|" + user.key.encode("utf-8")

    def store(self, user: WindowsUser, password: "str | bytes | Secret",
              *, overwrite: bool = True) -> None:
        import win32crypt  # type: ignore

        raw = self._to_bytes(password)
        self._validate(user, raw)
        path = self._path(user)
        if not overwrite and os.path.exists(path):
            raise CredentialStoreError("a credential is already registered",
                                       details={"user": user.masked})
        try:
            # CRYPTPROTECT_LOCAL_MACHINE (0x4): decryptable by this machine, so
            # LocalSystem can read what an administrator registered.
            blob = win32crypt.CryptProtectData(
                raw, "RobotRunner robot account", self._entropy(user), None, None, 0x4
            )
        except Exception as exc:  # noqa: BLE001
            raise CredentialStoreError(
                "CryptProtectData failed",
                details={"user": user.masked},
                cause=exc,
            ) from exc

        payload = {
            "version": 1,
            "user": user.qualified,
            "blob": base64.b64encode(bytes(blob)).decode("ascii"),
        }
        temporary = f"{path}.tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(temporary, path)
        logger.info(
            "credential stored",
            extra={"event": "credential.stored",
                   "detail": {"user": user.masked, "backend": "dpapi"}},
        )

    def get_secret(self, user: WindowsUser) -> Secret:
        import win32crypt  # type: ignore

        path = self._path(user)
        if not os.path.exists(path):
            raise CredentialNotFoundError(
                "no credential registered for the robot user",
                details={"user": user.masked},
            )
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            blob = base64.b64decode(payload["blob"])
        except Exception as exc:  # noqa: BLE001
            raise CredentialStoreError(
                "the stored credential file is unreadable or corrupt",
                details={"user": user.masked, "path": path},
                cause=exc,
            ) from exc

        try:
            _description, plaintext = win32crypt.CryptUnprotectData(
                blob, self._entropy(user), None, None, 0x4
            )
        except Exception as exc:  # noqa: BLE001
            raise CredentialStoreError(
                "CryptUnprotectData failed; the credential was probably "
                "registered on another machine",
                details={"user": user.masked},
                cause=exc,
            ) from exc
        secret = Secret(bytes(plaintext), label=user.masked)
        del plaintext
        return secret

    def delete(self, user: WindowsUser) -> bool:
        path = self._path(user)
        if not os.path.exists(path):
            return False
        os.remove(path)
        logger.info(
            "credential deleted",
            extra={"event": "credential.deleted",
                   "detail": {"user": user.masked, "backend": "dpapi"}},
        )
        return True

    def exists(self, user: WindowsUser) -> bool:
        return os.path.exists(self._path(user))

    def list_users(self) -> "list[str]":
        users: list[str] = []
        if not os.path.isdir(self._directory):
            return users
        for entry in sorted(os.listdir(self._directory)):
            if not entry.endswith(".dpapi"):
                continue
            try:
                with open(os.path.join(self._directory, entry), "r",
                          encoding="utf-8") as handle:
                    users.append(str(json.load(handle).get("user", "")))
            except Exception:  # noqa: BLE001 - a corrupt file must not break listing
                continue
        return sorted(u for u in users if u)


def create_credential_store(config: Optional[CredentialsConfig] = None) -> CredentialStore:
    """Instantiate the configured backend."""
    config = config or CredentialsConfig()
    if config.backend is CredentialBackend.DPAPI:
        return DpapiFileStore(config.dpapi_directory)
    return WindowsCredentialManagerStore(target_prefix=config.target_prefix)


def register_credential(
    store: CredentialStore,
    user: "str | WindowsUser",
    password: "str | bytes | Secret",
) -> None:
    """Convenience helper used by the CLI registration tool."""
    store.store(WindowsUser.parse(user), password, overwrite=True)


def iter_registered_users(store: CredentialStore) -> Iterable[str]:
    """Yield qualified user names known to *store* (never blobs)."""
    yield from store.list_users()
