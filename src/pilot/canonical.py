# SPDX-License-Identifier: Apache-2.0
"""Strict JSON parsing, canonical serialization (RFC 8785) and digests.

Every identity in Pilot is the SHA-256 of a record's canonical JSON form, so
two rules hold everywhere:

* Input that has more than one possible meaning is refused before it is
  hashed: duplicate keys, non-finite numbers, integers a double cannot hold
  exactly, and strings that are not valid Unicode.
* Serialization is delegated to one implementation of RFC 8785 and pinned by
  the test vectors in ``tests/test_canonical.py``.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

import rfc8785

DIGEST_PREFIX = "sha256:"
MAX_SAFE_INTEGER = 2**53 - 1


class FormatError(ValueError):
    """Input that cannot be read as one unambiguous JSON value.

    ``code`` is a ``format.*`` rejection code from the common schema. ``detail``
    names a key or a position and never repeats a value from the input.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise FormatError("format.duplicate_key", "an object repeats a key")
        out[key] = value
    return out


def _reject_constant(_token: str) -> Any:
    raise FormatError("format.non_finite_number", "NaN and Infinity are not JSON")


def _check_value(value: Any) -> None:
    """Refuse values that survive ``json.loads`` but have no canonical form."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, bool) or item is None:
            continue
        if isinstance(item, int):
            if abs(item) > MAX_SAFE_INTEGER:
                raise FormatError("format.integer_out_of_range", "integer exceeds 2**53 - 1")
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise FormatError("format.non_finite_number", "number overflows a double")
        elif isinstance(item, str):
            _check_text(item)
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            for key, child in item.items():
                _check_text(key)
                stack.append(child)


def _check_text(text: str) -> None:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise FormatError("format.not_utf8", "string holds an unpaired surrogate") from None


def strict_loads(data: bytes | str) -> Any:
    """Parse JSON, refusing anything RFC 8785 cannot serialize unambiguously."""
    if isinstance(data, bytes | bytearray):
        try:
            text = bytes(data).decode("utf-8")
        except UnicodeDecodeError:
            raise FormatError("format.not_utf8", "input is not UTF-8") from None
    else:
        text = data
    try:
        value = json.loads(text, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    except FormatError:
        raise
    except json.JSONDecodeError as exc:
        raise FormatError("format.not_json", f"line {exc.lineno} column {exc.colno}") from None
    except RecursionError:
        raise FormatError("format.not_json", "nesting is too deep") from None
    _check_value(value)
    return value


def canonical_bytes(value: Any) -> bytes:
    """Serialize ``value`` to its RFC 8785 canonical form."""
    try:
        return rfc8785.dumps(value)
    except rfc8785.IntegerDomainError:
        raise FormatError("format.integer_out_of_range", "integer exceeds 2**53 - 1") from None
    except rfc8785.FloatDomainError:
        raise FormatError("format.non_finite_number", "number is not finite") from None
    except rfc8785.CanonicalizationError as exc:
        raise FormatError("format.not_json", str(exc)) from None


def digest_bytes(data: bytes) -> str:
    """Digest of raw bytes, in the ``sha256:<hex>`` form every record uses."""
    return DIGEST_PREFIX + hashlib.sha256(data).hexdigest()


def digest(value: Any) -> str:
    """Digest of a JSON value's canonical form."""
    return digest_bytes(canonical_bytes(value))


def digest_to_raw(text: str) -> bytes:
    """The 32 raw bytes of a ``sha256:<hex>`` digest."""
    if not text.startswith(DIGEST_PREFIX):
        raise ValueError("digest must start with 'sha256:'")
    raw = bytes.fromhex(text[len(DIGEST_PREFIX) :])
    if len(raw) != hashlib.sha256().digest_size:
        raise ValueError("digest must hold 32 bytes")
    return raw
