"""API-key generation, parsing, and digest tests."""

from __future__ import annotations

import hashlib
import re

import pytest
from ratelimit.api_keys import (
    digest_api_key,
    generate_api_key,
    parse_api_key,
    verify_api_key_digest,
)


def test_generate_api_key_has_high_entropy_and_hidden_secret_repr() -> None:
    generated = [generate_api_key() for _ in range(8)]

    assert len({item.prefix for item in generated}) == 8
    assert len({item.full_key for item in generated}) == 8
    for item in generated:
        assert re.fullmatch(r"rl_live_[0-9a-f]{8}", item.prefix)
        assert item.full_key.startswith(f"{item.prefix}.")
        token = item.full_key.split(".", 1)[1]
        assert len(token) >= 43
        assert len(item.digest) == 32
        assert item.digest == hashlib.sha256(item.full_key.encode("utf-8")).digest()
        rendered = repr(item)
        assert item.full_key not in rendered
        assert item.digest.hex() not in rendered


def test_parse_api_key_returns_prefix_and_full_value() -> None:
    generated = generate_api_key()

    parsed = parse_api_key(generated.full_key)

    assert parsed == (generated.prefix, generated.full_key)


def test_parse_api_key_rejects_malformed_values() -> None:
    generated = generate_api_key()
    token = generated.full_key.split(".", 1)[1]
    invalid_values = [
        None,
        "",
        " ",
        f" {generated.full_key}",
        f"{generated.full_key}\n",
        generated.full_key.replace(".", "_"),
        f"{generated.prefix}.",
        f".{token}",
        f"rl_live_short.{token}",
        f"{generated.prefix}.short",
        f"wrong_prefix.{token}",
        f"{generated.prefix}.{token}!",
        f"{generated.prefix}.{'a' * 200}",
        "x" * 161,
    ]

    for raw_key in invalid_values:
        assert parse_api_key(raw_key) is None


def test_verify_api_key_digest_accepts_matching_key_only() -> None:
    generated = generate_api_key()
    wrong = generate_api_key()

    assert digest_api_key(generated.full_key) == generated.digest
    assert verify_api_key_digest(generated.full_key, generated.digest) is True
    assert verify_api_key_digest(wrong.full_key, generated.digest) is False
    assert verify_api_key_digest(
        generated.full_key, generated.digest[:-1] + bytes([generated.digest[-1] ^ 1])
    ) is False


@pytest.mark.parametrize(
    "raw_digest",
    [b"", b"short", b"x" * 31, b"x" * 33],
)
def test_verify_api_key_digest_handles_bad_stored_digest_lengths(raw_digest: bytes) -> None:
    generated = generate_api_key()

    assert verify_api_key_digest(generated.full_key, raw_digest) is False
