"""Encryption (MultiFernet), API key hashing, and constant-time HMAC helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from collections.abc import Sequence

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class EncryptionError(RuntimeError):
    """Raised when encrypting or decrypting tenant secrets fails."""


class TokenCipher:
    """Zero-downtime rotatable Fernet wrapper using cryptography.fernet.MultiFernet."""

    def __init__(self, keys: Sequence[str]) -> None:
        cleaned = [k.strip() for k in keys if k and k.strip()]
        if not cleaned:
            raise EncryptionError("TOKEN_ENCRYPTION_KEYS must contain at least one Fernet key.")
        try:
            fernets = [Fernet(k.encode("ascii")) for k in cleaned]
        except Exception as exc:  # pragma: no cover - defensive validation
            raise EncryptionError("Invalid Fernet key in TOKEN_ENCRYPTION_KEYS.") from exc
        self._multi = MultiFernet(fernets)

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            raise EncryptionError("Cannot encrypt an empty secret.")
        token = self._multi.encrypt(plaintext.encode("utf-8"))
        return token.decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        if not ciphertext:
            raise EncryptionError("Cannot decrypt an empty ciphertext.")
        try:
            data = self._multi.decrypt(ciphertext.encode("ascii"))
            return data.decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            raise EncryptionError("Failed to decrypt secret with configured keys.") from exc

    def rotate(self, ciphertext: str) -> str:
        """Re-encrypt ciphertext under the primary (first) Fernet key."""
        try:
            return self._multi.rotate(ciphertext.encode("ascii")).decode("ascii")
        except (InvalidToken, ValueError) as exc:
            raise EncryptionError("Failed to rotate ciphertext with configured keys.") from exc


def generate_api_key(prefix: str = "ziva_live") -> tuple[str, str, str]:
    """Generate a CSPRNG >=32-byte API key.

    Returns (raw_key, key_prefix, sha256_hex_hash).
    """
    token = secrets.token_urlsafe(32)
    raw_key = f"{prefix}_{token}"
    key_prefix = raw_key[:16]
    return raw_key, key_prefix, hash_api_key(raw_key)


def hash_api_key(raw_key: str) -> str:
    """Compute SHA-256 hex digest of an API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def constant_time_eq(left: str, right: str) -> bool:
    """Constant-time string equality check."""
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def compute_hmac_sha256_hex(secret: str, payload: bytes) -> str:
    """Return lowercase hex HMAC-SHA256 digest."""
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def verify_hmac_sha256_hex(secret: str, payload: bytes, provided_hex: str) -> bool:
    """Constant-time verification of a hex HMAC-SHA256 signature."""
    if not secret or not provided_hex:
        return False
    expected = compute_hmac_sha256_hex(secret, payload)
    return hmac.compare_digest(expected, provided_hex.strip().lower())


def verify_meta_signature(app_secret: str, raw_body: bytes, header_value: str | None) -> bool:
    """Verify Meta X-Hub-Signature-256 ('sha256=<hex>') over exact raw body bytes."""
    if not app_secret or not header_value:
        return False
    if not header_value.startswith("sha256="):
        return False
    provided_hex = header_value[7:]
    if len(provided_hex) != 64:
        return False
    return verify_hmac_sha256_hex(app_secret, raw_body, provided_hex)


def verify_hmac_sha256_base64(secret: str, payload: bytes, provided_b64: str) -> bool:
    """Constant-time verification of a base64-encoded HMAC-SHA256 signature (Shopify)."""
    if not secret or not provided_b64:
        return False
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()
    expected_b64 = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected_b64, provided_b64.strip())


def anonymize_hash(value: str, salt: str = "") -> str:
    """Return a short non-reversible SHA-256 digest for deletion receipts and logs."""
    material = f"{salt}:{value}".encode()
    return hashlib.sha256(material).hexdigest()[:24]
