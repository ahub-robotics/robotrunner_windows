"""Referenced OS credentials, authenticated file encryption and detached signatures.

Secrets are resolved at execution time and are never returned in tool results.
Certificates are inspected for identity and validity dates; chain trust and
revocation are deliberately not inferred from local parsing.
"""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import secrets
from typing import Literal

from pydantic import Field

from ..catalog import register
from ..common import ToolError, atomic_output, hash_path
from ..schemas import SystemArgs, PathArgs
from .platform_support import register_variants


def _dependency(name):
    return lambda executor: None if importlib.util.find_spec(name) is not None else f"Optional dependency unavailable: {name}"


class CredentialRefArgs(SystemArgs):
    reference: str = Field(min_length=1, description="env:NAME or keyring:service/user; tool results never contain the secret")


class CredentialListArgs(SystemArgs):
    environment_names: list[str] = Field(default_factory=list, max_length=100,
                                          description="Only explicitly named environment refs are included; no global secret enumeration")


class StoreCredentialArgs(SystemArgs):
    reference: str = Field(pattern=r"^keyring:[^/\x00]+/[^\x00]+$", description="Destination keyring:service/user")
    source_ref: str = Field(min_length=1, description="Existing env:NAME or keyring:service/user containing the secret")


def _keyring_parts(reference):
    if not reference.startswith("keyring:"):
        raise ToolError("invalid_reference", "Credential mutation requires keyring:service/user")
    service, separator, user = reference[8:].partition("/")
    if not separator or not service or not user or "\0" in reference:
        raise ToolError("invalid_reference", "Use keyring:service/user")
    return service, user


def _credential_index(executor):
    path = executor.state_dir / "credential_refs.json"
    if not path.exists():
        return path, []
    if path.is_symlink() or path.stat().st_size > executor.limits.max_read_bytes:
        raise ToolError("invalid_state", "Credential reference index is invalid or exceeds its read limit")
    refs = json.loads(path.read_text("utf-8"))
    if not isinstance(refs, list) or any(not isinstance(ref, str) or not ref.startswith("keyring:") for ref in refs):
        raise ToolError("invalid_state", "Credential reference index must contain keyring references only")
    return path, refs


def _credentials(executor, operation, **kwargs):
    if operation == "list_credential_refs":
        _, refs = _credential_index(executor)
        return {"references": sorted(set(refs + ["env:" + name for name in kwargs["environment_names"] if name in executor.environment])),
                "scope": "References stored by this agent, plus explicitly requested existing environment names; never all OS-vault contents"}
    if operation == "check_credential":
        try:
            executor.credential(kwargs["reference"])
            return {"reference": kwargs["reference"], "exists": True}
        except ToolError as exc:
            if exc.code == "CredentialMissing":
                return {"reference": kwargs["reference"], "exists": False}
            raise
    import keyring
    reference = kwargs["reference"]
    service, user = _keyring_parts(reference)
    with executor.lock:
        path, refs = _credential_index(executor)
        if operation == "store_credential":
            secret = executor.credential(kwargs["source_ref"])
            keyring.set_password(service, user, secret)
            observed = keyring.get_password(service, user)
            if observed is None or not secrets.compare_digest(secret.encode(), observed.encode()):
                raise ToolError("credential_verification_failed", "Credential was submitted but could not be verified in the OS keyring")
            refs = sorted(set([*refs, reference]))
        else:
            keyring.delete_password(service, user)
            if keyring.get_password(service, user) is not None:
                raise ToolError("credential_verification_failed", "Credential still exists after deletion")
            refs = [ref for ref in refs if ref != reference]
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with atomic_output(path, overwrite=path.exists()) as temporary:
            temporary.write_text(json.dumps(refs, ensure_ascii=False), "utf-8")
    return {"reference": reference, "stored": operation == "store_credential", "deleted": operation == "delete_credential"}


register_variants(register, "Credentials", [
    ("list_credential_refs", CredentialListArgs, False, "List tracked credential references without returning secret values or enumerating the entire OS vault."),
    ("store_credential", StoreCredentialArgs, True, "Copy an existing referenced secret into the OS keyring and verify storage; no secret literals are accepted."),
    ("check_credential", CredentialRefArgs, False, "Check whether a credential reference can be resolved without returning its value."),
    ("delete_credential", CredentialRefArgs, True, "Delete an exact keyring credential and verify its absence; does not mutate environment variables."),
], _credentials, available={"store_credential": _dependency("keyring"), "delete_credential": _dependency("keyring")})


class EncryptionArgs(PathArgs):
    destination: str
    key_ref: str = Field(min_length=1, description="Reference to a nonempty secret passphrase; AES-256-GCM key is derived with scrypt")
    overwrite: bool = False


class CertificateArgs(PathArgs):
    pass


class CertificateExpiryArgs(CertificateArgs):
    within_days: int = Field(default=30, ge=0, le=36500)


class SignArgs(PathArgs):
    private_key_path: str
    signature_path: str
    passphrase_ref: str | None = None
    overwrite: bool = False


class VerifySignatureArgs(PathArgs):
    signature_path: str
    public_key_path: str = Field(description="PEM/DER public key or certificate")


def _read_bounded(path, maximum):
    if not path.is_file():
        raise FileNotFoundError(path)
    with path.open("rb") as stream:
        value = stream.read(maximum + 1)
    if len(value) > maximum:
        raise ToolError("limit_exceeded", "File exceeds configured read/crypto size limit", details={"path": str(path), "limit": maximum})
    return value


_ENCRYPTION_MAGIC = b"RPAENC1\n"


def _encryption(executor, operation, path, destination, key_ref, overwrite=False):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    source = executor.resolve_path(path)
    target = executor.resolve_path(destination)
    if source == target or target.exists() and source.samefile(target):
        raise ToolError("same_file", "Source and destination must be different files")
    passphrase = executor.credential(key_ref)
    if not passphrase:
        raise ToolError("invalid_credential", "Encryption passphrase cannot be empty")
    raw = _read_bounded(source, executor.limits.max_write_bytes + 64)
    if operation == "encrypt_file":
        if len(raw) > executor.limits.max_write_bytes:
            raise ToolError("limit_exceeded", "Plaintext exceeds crypto size limit")
        salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
        key = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1).derive(passphrase.encode("utf-8"))
        output = _ENCRYPTION_MAGIC + salt + nonce + AESGCM(key).encrypt(nonce, raw, _ENCRYPTION_MAGIC)
    else:
        prefix = len(_ENCRYPTION_MAGIC)
        if not raw.startswith(_ENCRYPTION_MAGIC) or len(raw) < prefix + 16 + 12 + 16:
            raise ToolError("invalid_encrypted_file", "Expected RPAENC1 authenticated encryption envelope")
        salt, nonce, ciphertext = raw[prefix:prefix+16], raw[prefix+16:prefix+28], raw[prefix+28:]
        key = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1).derive(passphrase.encode("utf-8"))
        try:
            output = AESGCM(key).decrypt(nonce, ciphertext, _ENCRYPTION_MAGIC)
        except InvalidTag as exc:
            raise ToolError("authentication_failed", "Incorrect secret or modified encrypted file; no plaintext was published") from exc
        if len(output) > executor.limits.max_write_bytes:
            raise ToolError("limit_exceeded", "Decrypted plaintext exceeds the configured write limit")
    with atomic_output(target, overwrite=overwrite) as temporary:
        temporary.write_bytes(output)
    return {"path": str(target), "bytes": len(output), "sha256": hash_path(target),
            "format": "RPAENC1", "cipher": "AES-256-GCM", "kdf": "scrypt N=16384 r=8 p=1"}


def _certificate(executor, operation, path, **kwargs):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    source = executor.resolve_path(path)
    data = _read_bounded(source, executor.limits.max_read_bytes)
    cert = x509.load_pem_x509_certificate(data) if b"-----BEGIN CERTIFICATE-----" in data else x509.load_der_x509_certificate(data)
    now = datetime.now(timezone.utc)
    before, after = cert.not_valid_before_utc, cert.not_valid_after_utc
    result = {"path": str(source), "subject": cert.subject.rfc4514_string(), "issuer": cert.issuer.rfc4514_string(),
              "serial_number": str(cert.serial_number), "not_before": before.isoformat(), "not_after": after.isoformat(),
              "fingerprint_sha256": cert.fingerprint(hashes.SHA256()).hex(), "currently_valid_dates": before <= now <= after,
              "trust_verified": False, "revocation_checked": False}
    if operation == "check_certificate_expiry":
        result.update(expired=now > after, not_yet_valid=now < before, expires_within_days=after <= now + timedelta(days=kwargs["within_days"]),
                      remaining_seconds=max(0, int((after - now).total_seconds())))
    return result


def _public_key(data):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    try:
        return serialization.load_pem_public_key(data) if data.startswith(b"-----") else serialization.load_der_public_key(data)
    except ValueError:
        cert = x509.load_pem_x509_certificate(data) if data.startswith(b"-----") else x509.load_der_x509_certificate(data)
        return cert.public_key()


def _signature(executor, operation, path, signature_path, **kwargs):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa, utils
    source = executor.resolve_path(path)
    signature_file = executor.resolve_path(signature_path)
    if not source.is_file():
        raise ToolError("invalid_file", "Signing and verification require an existing regular file")
    digest_hex = hash_path(source)
    digest = bytes.fromhex(digest_hex)
    if operation == "sign_file":
        key_path = executor.resolve_path(kwargs["private_key_path"])
        def same_file(first, second):
            if first.resolve() == second.resolve():
                return True
            try:
                return first.samefile(second)
            except FileNotFoundError:
                return False
        if same_file(signature_file, source) or same_file(signature_file, key_path):
            raise ToolError("same_file", "Signature output cannot overwrite its source or private key")
        key_data = _read_bounded(key_path, executor.limits.max_read_bytes)
        password = executor.credential(kwargs["passphrase_ref"]).encode() if kwargs.get("passphrase_ref") else None
        key = (serialization.load_pem_private_key(key_data, password=password) if key_data.startswith(b"-----") else
               serialization.load_der_private_key(key_data, password=password))
        if isinstance(key, rsa.RSAPrivateKey):
            algorithm = "rsa-pss-sha256"
            signed = key.sign(digest, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH), utils.Prehashed(hashes.SHA256()))
        elif isinstance(key, ec.EllipticCurvePrivateKey):
            algorithm = "ecdsa-sha256"
            signed = key.sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        elif isinstance(key, ed25519.Ed25519PrivateKey):
            algorithm = "ed25519"
            signed = key.sign(_read_bounded(source, executor.limits.max_write_bytes))
        else:
            raise ToolError("unsupported_key", "Supported signing keys: RSA, elliptic curve and Ed25519")
        envelope = {"format": "rpa-signature-v1", "algorithm": algorithm, "sha256": digest_hex,
                    "signature_base64": base64.b64encode(signed).decode("ascii")}
        with atomic_output(signature_file, overwrite=kwargs["overwrite"]) as temporary:
            temporary.write_text(json.dumps(envelope), "utf-8")
        return {"path": str(signature_file), "source_sha256": digest_hex, "algorithm": algorithm}
    envelope = json.loads(_read_bounded(signature_file, executor.limits.max_read_bytes))
    if not isinstance(envelope, dict) or envelope.get("format") != "rpa-signature-v1":
        raise ToolError("invalid_signature_file", "Expected rpa-signature-v1 JSON envelope")
    if not secrets.compare_digest(digest_hex, str(envelope.get("sha256", ""))):
        return {"valid": False, "reason": "source_hash_mismatch", "path": str(source)}
    key = _public_key(_read_bounded(executor.resolve_path(kwargs["public_key_path"]), executor.limits.max_read_bytes))
    signed = base64.b64decode(envelope["signature_base64"], validate=True)
    algorithm = envelope.get("algorithm")
    try:
        if algorithm == "rsa-pss-sha256" and isinstance(key, rsa.RSAPublicKey):
            key.verify(signed, digest, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH), utils.Prehashed(hashes.SHA256()))
        elif algorithm == "ecdsa-sha256" and isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(signed, digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        elif algorithm == "ed25519" and isinstance(key, ed25519.Ed25519PublicKey):
            key.verify(signed, _read_bounded(source, executor.limits.max_write_bytes))
        else:
            raise ToolError("unsupported_key", "Signature algorithm and public key type do not match")
    except InvalidSignature:
        return {"valid": False, "reason": "cryptographic_verification_failed", "path": str(source)}
    return {"valid": True, "path": str(source), "sha256": digest_hex, "algorithm": algorithm, "identity_trust_verified": False}


for _operation, _schema, _mutates, _description, _handler in [
    ("encrypt_file", EncryptionArgs, True, "Encrypt a bounded file into an authenticated AES-256-GCM envelope using a referenced secret and scrypt.", _encryption),
    ("decrypt_file", EncryptionArgs, True, "Authenticate and decrypt an RPAENC1 file; publishes no plaintext if authentication fails.", _encryption),
    ("inspect_certificate", CertificateArgs, False, "Inspect a PEM/DER X.509 certificate; does not assert trust-chain or revocation validity.", _certificate),
    ("check_certificate_expiry", CertificateExpiryArgs, False, "Check certificate validity dates and approaching expiry against current UTC time.", _certificate),
    ("sign_file", SignArgs, True, "Create a detached RSA-PSS, ECDSA or Ed25519 signature envelope using a local private key.", _signature),
    ("verify_signature", VerifySignatureArgs, False, "Cryptographically verify an rpa-signature-v1 envelope and actual file content using a public key or certificate.", _signature),
]:
    def _bound(executor, _name=_operation, _implementation=_handler, **kwargs):
        return _implementation(executor, _name, **kwargs)
    _bound.__name__ = _operation
    _bound.__doc__ = _description
    register("Cryptography and certificates", "system_" + _operation, _schema,
             mutates=_mutates, available=_dependency("cryptography"))(_bound)
