r"""Register, list, verify and remove robot account credentials.

Run **as the account the service runs as** (normally ``LocalSystem``) so the
credential is stored where the service can read it. The easiest way to do that
is with PsExec-style elevation *for this tool only*::

    # As an administrator, register the password for a robot account:
    python tests\manual\register_credentials.py add --user "MACHINE\robot01"

    python tests\manual\register_credentials.py list
    python tests\manual\register_credentials.py verify --user "MACHINE\robot01"
    python tests\manual\register_credentials.py remove --user "MACHINE\robot01"

The password is read from an interactive prompt (never echoed) or from stdin
with ``--stdin``. It is never accepted as a command-line argument: arguments
are visible to every local user through the process list.

IMPORTANT: because the Credential Manager backend stores the secret under the
*calling* account, register the credential as the same account that runs the
service. Use ``--backend dpapi`` with ``CRYPTPROTECT_LOCAL_MACHINE`` if you
need an administrator to register a secret that ``LocalSystem`` will read.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from typing import Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from models.config import CredentialBackend, CredentialsConfig  # noqa: E402
from models.credentials import WindowsUser  # noqa: E402
from models.errors import CredentialNotFoundError, RobotRunnerError  # noqa: E402
from security.credential_store import create_credential_store  # noqa: E402
from security.redaction import Secret  # noqa: E402


def _build_store(args: argparse.Namespace):
    from service.config import load_config

    config = load_config(args.config)
    credentials = config.credentials
    if args.backend:
        credentials = CredentialsConfig(
            backend=CredentialBackend(args.backend),
            target_prefix=credentials.target_prefix,
            dpapi_directory=credentials.dpapi_directory,
        )
    return create_credential_store(credentials), credentials


def _read_password(use_stdin: bool) -> Secret:
    """Read the password without echoing it and without touching argv."""
    if use_stdin:
        raw = sys.stdin.readline()
        if raw.endswith("\n"):
            raw = raw[:-1]
        if raw.endswith("\r"):
            raw = raw[:-1]
        return Secret(raw, label="input")

    first = getpass.getpass("Robot account password: ")
    second = getpass.getpass("Confirm password: ")
    if first != second:
        del first, second
        raise SystemExit("the passwords do not match")
    secret = Secret(first, label="input")
    del first, second
    return secret


def command_add(args: argparse.Namespace) -> int:
    store, credentials = _build_store(args)
    user = WindowsUser.parse(args.user)

    if store.exists(user) and not args.force:
        print(f"a credential is already registered for {user.masked}; "
              f"use --force to replace it")
        return 1

    secret = _read_password(args.stdin)
    try:
        if secret.is_empty():
            print("refusing to store an empty password")
            return 1
        store.store(user, secret, overwrite=True)
    finally:
        secret.clear()

    print(f"credential stored for {user.masked} "
          f"(backend: {credentials.backend.value})")
    return 0


def command_list(args: argparse.Namespace) -> int:
    store, credentials = _build_store(args)
    users = store.list_users()

    print(f"backend: {credentials.backend.value}")
    if not users:
        print("no robot credentials are registered")
        return 0
    print(f"{len(users)} credential(s):")
    for entry in users:
        print(f"  - {entry}")
    return 0


def command_verify(args: argparse.Namespace) -> int:
    store, _ = _build_store(args)
    user = WindowsUser.parse(args.user)

    try:
        secret = store.get_secret(user)
    except CredentialNotFoundError:
        print(f"no credential registered for {user.masked}")
        return 1

    length = len(secret.reveal_bytes())
    secret.clear()
    print(f"credential for {user.masked} is readable ({length} bytes; "
          f"the value is never printed)")
    return 0


def command_remove(args: argparse.Namespace) -> int:
    store, _ = _build_store(args)
    user = WindowsUser.parse(args.user)

    if store.delete(user):
        print(f"credential removed for {user.masked}")
        return 0
    print(f"no credential registered for {user.masked}")
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage Robot Runner robot account credentials"
    )
    parser.add_argument("--config", help="path to rdp_session.yaml")
    parser.add_argument(
        "--backend", choices=[b.value for b in CredentialBackend],
        help="override the configured credential backend",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    add = subparsers.add_parser("add", help="register or replace a password")
    add.add_argument("--user", required=True, metavar=r"DOMAIN\USER")
    add.add_argument("--stdin", action="store_true",
                     help="read the password from stdin instead of prompting")
    add.add_argument("--force", action="store_true",
                     help="replace an existing credential")
    add.set_defaults(func=command_add)

    listing = subparsers.add_parser("list", help="list registered robot users")
    listing.set_defaults(func=command_list)

    verify = subparsers.add_parser("verify", help="check that a credential is readable")
    verify.add_argument("--user", required=True, metavar=r"DOMAIN\USER")
    verify.set_defaults(func=command_verify)

    remove = subparsers.add_parser("remove", help="delete a credential")
    remove.add_argument("--user", required=True, metavar=r"DOMAIN\USER")
    remove.set_defaults(func=command_remove)

    return parser


def main(argv: Optional[list] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except RobotRunnerError as exc:
        print(f"error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
