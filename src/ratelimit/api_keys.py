"""High-entropy API-key generation, parsing, and one-way digest helpers."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field

_PREFIX_PATTERN = re.compile(r"^rl_live_[0-9a-f]{8}$")
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,96}$")
_MAX_KEY_LENGTH = 160


@dataclass(frozen=True)
class GeneratedApiKey:
    """A generated key. Only the prefix may appear in repr/logs."""

    prefix: str
    full_key: str = field(repr=False)
    digest: bytes = field(repr=False)


def digest_api_key(full_key: str) -> bytes:
    """Return a 32-byte SHA-256 digest of the complete API-key value."""
    return hashlib.sha256(full_key.encode("utf-8")).digest()


def generate_api_key() -> GeneratedApiKey:
    """Generate a lookup prefix and a high-entropy one-time secret."""
    prefix = f"rl_live_{secrets.token_hex(4)}"
    token = secrets.token_urlsafe(32)
    full_key = f"{prefix}.{token}"
    return GeneratedApiKey(
        prefix=prefix,
        full_key=full_key,
        digest=digest_api_key(full_key),
    )


def parse_api_key(raw_key: str | None) -> tuple[str, str] | None:
    """Return ``(lookup_prefix, full_key)`` for a well-formed key, else None."""
    if not isinstance(raw_key, str):
        return None
    if not raw_key or raw_key != raw_key.strip():
        return None
    if len(raw_key) > _MAX_KEY_LENGTH:
        return None

    prefix, separator, token = raw_key.partition(".")
    if not separator or not _PREFIX_PATTERN.fullmatch(prefix):
        return None
    if not _TOKEN_PATTERN.fullmatch(token):
        return None
    return prefix, raw_key


def verify_api_key_digest(full_key: str, expected_digest: bytes) -> bool:
    """Compare the presented key's digest with the stored digest in constant time."""
    return hmac.compare_digest(digest_api_key(full_key), expected_digest)
