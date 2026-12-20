"""Credential store contract, exercised against the in-memory backend.

The Windows backends are covered by the ``windows_integration`` suite because
they need a real Credential Manager / DPAPI master key.
"""
from __future__ import annotations

import sys

import pytest

from models.credentials import WindowsUser
from models.errors import CredentialNotFoundError, CredentialStoreError
from security.credential_store import (
    CredentialStore,
    DpapiFileStore,
    InMemoryCredentialStore,
    WindowsCredentialManagerStore,
    create_credential_store,
)
from security.redaction import Secret

pytestmark = pytest.mark.unit

PASSWORD = "not-a-real-password"  # nosec - test fixture
USER = WindowsUser("robot01", "TESTSRV")


@pytest.fixture
def store() -> InMemoryCredentialStore:
    return InMemoryCredentialStore()


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
def test_store_and_retrieve(store):
    store.store(USER, PASSWORD)

    secret = store.get_secret(USER)
    assert secret.reveal_str() == PASSWORD
    secret.clear()


def test_missing_credential_raises(store):
    with pytest.raises(CredentialNotFoundError):
        store.get_secret(USER)


def test_exists_and_delete(store):
    assert store.exists(USER) is False
    store.store(USER, PASSWORD)
    assert store.exists(USER) is True
    assert store.delete(USER) is True
    assert store.delete(USER) is False
    assert store.exists(USER) is False


def test_update_replaces_the_password(store):
    store.store(USER, PASSWORD)
    store.update(USER, "second-password")

    secret = store.get_secret(USER)
    assert secret.reveal_str() == "second-password"
    secret.clear()


def test_overwrite_false_refuses_to_replace(store):
    store.store(USER, PASSWORD)
    with pytest.raises(CredentialStoreError, match="already exists"):
        store.store(USER, "other", overwrite=False)


def test_list_users_never_returns_passwords(store):
    store.store(USER, PASSWORD)
    store.store(WindowsUser("robot02", "TESTSRV"), PASSWORD)

    listed = store.list_users()
    assert len(listed) == 2
    assert PASSWORD not in " ".join(listed)


def test_empty_password_is_refused(store):
    with pytest.raises(CredentialStoreError, match="empty password"):
        store.store(USER, "")


def test_accepts_str_bytes_and_secret(store):
    store.store(USER, PASSWORD)
    store.store(WindowsUser("b", "T"), PASSWORD.encode())
    store.store(WindowsUser("c", "T"), Secret(PASSWORD))

    for user in (USER, WindowsUser("b", "T"), WindowsUser("c", "T")):
        secret = store.get_secret(user)
        assert secret.reveal_str() == PASSWORD
        secret.clear()


def test_rejects_a_non_string_password(store):
    with pytest.raises(CredentialStoreError, match="must be str"):
        store.store(USER, 12345)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Credential objects
# ---------------------------------------------------------------------------
def test_get_credential_returns_a_closable_credential(store):
    store.store(USER, PASSWORD)

    with store.get_credential(USER) as credential:
        assert credential.user == USER
        assert credential.secret.reveal_str() == PASSWORD
        assert PASSWORD not in repr(credential)

    assert credential.secret.cleared is True


def test_credential_public_dict_is_masked(store):
    store.store(USER, PASSWORD)
    credential = store.get_credential(USER)

    public = credential.to_public_dict()
    assert public["user"] == "TESTSRV\\ro***1"
    assert "secret" not in public
    assert PASSWORD not in str(public)
    credential.close()


def test_delete_zeroes_the_buffer(store):
    store.store(USER, PASSWORD)
    buffer = store._items[USER.key]

    store.delete(USER)
    assert all(byte == 0 for byte in buffer)


# ---------------------------------------------------------------------------
# User parsing
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "domain", "username"),
    [
        (r"MACHINE\robot01", "MACHINE", "robot01"),
        ("robot01@corp.local", "corp.local", "robot01"),
        ("robot01", ".", "robot01"),
        (r".\robot01", ".", "robot01"),
    ],
)
def test_windows_user_parsing(raw, domain, username):
    user = WindowsUser.parse(raw)
    assert user.domain == domain
    assert user.username == username


def test_windows_user_key_is_case_insensitive():
    assert WindowsUser.parse(r"SRV\Robot01").key == WindowsUser.parse(
        r"srv\robot01"
    ).key


def test_windows_user_masking_hides_most_of_the_name():
    assert WindowsUser("robot01", "SRV").masked == "SRV\\ro***1"
    assert "robot01" not in WindowsUser("robot01", "SRV").masked


@pytest.mark.parametrize("raw", ["", "   ", "bad\\", "a\\b\\c"])
def test_invalid_users_are_rejected(raw):
    from models.errors import ConfigurationError

    with pytest.raises(ConfigurationError):
        WindowsUser.parse(raw)


def test_local_user_matches_the_machine_name():
    user = WindowsUser("robot01", ".")
    assert user.matches("TESTSRV", "robot01", machine_name="TESTSRV") is True
    assert user.matches("OTHERDOM", "robot01", machine_name="TESTSRV") is False


# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------
def test_factory_returns_the_configured_backend(tmp_path):
    from models.config import CredentialsConfig

    if sys.platform != "win32":
        pytest.skip("the real backends require Windows")

    dpapi = create_credential_store(
        CredentialsConfig(backend="dpapi", dpapi_directory=str(tmp_path))
    )
    assert isinstance(dpapi, DpapiFileStore)

    manager = create_credential_store(CredentialsConfig(backend="credential_manager"))
    assert isinstance(manager, WindowsCredentialManagerStore)


@pytest.mark.skipif(sys.platform == "win32", reason="non-Windows guard")
def test_windows_backends_refuse_to_run_off_windows(tmp_path):
    with pytest.raises(CredentialStoreError, match="requires Windows"):
        WindowsCredentialManagerStore()
    with pytest.raises(CredentialStoreError, match="requires Windows"):
        DpapiFileStore(str(tmp_path))


def test_in_memory_store_implements_the_interface():
    assert issubclass(InMemoryCredentialStore, CredentialStore)
