# SPDX-License-Identifier: Apache-2.0
"""Strict JSON parsing, canonical serialization (RFC 8785) and digests.

Every identity in Pilot is the SHA-256 of a record's canonical JSON form, so
two rules hold everywhere:

* Input that has more than one possible meaning is refused before it is
  hashed: duplicate keys, non-finite numbers, numbers beyond 2**53 - 1 in
  magnitude, and strings that are not valid Unicode.
* Serialization is delegated to one implementation of RFC 8785 and pinned by
  the test vectors in ``tests/test_canonical.py``.

One number rule holds on every path: a number is finite and at most
2**53 - 1 in magnitude, however it is spelled. Above that bound a double can
no longer tell neighbouring integers apart, and the canonical form of such a
value is an integer literal that could not be read back. ``strict_loads``
applies the rule to text, ``check_value`` to an object built in memory and
``canonical_bytes`` before it serializes. So a value one of them accepts is
accepted by all three, and its canonical form parses back to the same value.
Every refusal is a ``FormatError``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any

import rfc8785

DIGEST_PREFIX = "sha256:"
MAX_SAFE_INTEGER = 2**53 - 1
_MAX_INTEGER_DIGITS = len(str(MAX_SAFE_INTEGER))
MAX_DEPTH = 64
"""Deepest nesting of arrays and objects a value may have.

No record comes near it. Without a stated bound the limit would be whatever
the interpreter's recursion limit happens to allow, which differs between
Python versions.
"""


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


def _parse_integer(token: str) -> int:
    """Read an integer literal without converting one that is out of range.

    JSON allows no leading zeros, so the digit count bounds the magnitude. A
    literal of thousands of digits is refused here, before Python's own limit
    on integer conversion could raise.
    """
    if len(token.lstrip("-")) > _MAX_INTEGER_DIGITS:
        raise FormatError("format.integer_out_of_range", "integer exceeds 2**53 - 1")
    return int(token)


def check_value(value: Any) -> None:
    """Refuse a value that has no canonical form. Raise ``FormatError``.

    This is the rule ``strict_loads`` applies to parsed text, offered for a
    record built in memory: a non-finite number, a number beyond 2**53 - 1 in
    magnitude, a string with an unpaired surrogate, a key that is not a
    string, nesting deeper than ``MAX_DEPTH``, or an object that is not a JSON
    type at all.
    """
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, bool) or item is None:
            continue
        if depth > MAX_DEPTH:
            raise FormatError("format.not_json", "nesting is too deep")
        if isinstance(item, int):
            if abs(item) > MAX_SAFE_INTEGER:
                raise FormatError("format.integer_out_of_range", "integer exceeds 2**53 - 1")
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise FormatError("format.non_finite_number", "number is not finite")
            if abs(item) > MAX_SAFE_INTEGER:
                # Every double this large is a whole number.
                raise FormatError("format.integer_out_of_range", "number exceeds 2**53 - 1")
        elif isinstance(item, str):
            _check_text(item)
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        elif isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str):
                    raise FormatError("format.not_json", "an object key is not a string")
                _check_text(key)
                stack.append((child, depth + 1))
        else:
            raise FormatError("format.not_json", "a value is not a JSON type")


def integral(value: Any) -> int | None:
    """The integer a JSON number stands for, or None if it is not one.

    JSON has one number type: ``2``, ``2.0`` and ``2e0`` are the same value and
    share one canonical form. Code that needs an integer reads it through this
    function, so the spelling a writer chose never changes the answer.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if abs(value) <= MAX_SAFE_INTEGER else None
    if isinstance(value, float) and value.is_integer() and abs(value) <= MAX_SAFE_INTEGER:
        return int(value)
    return None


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
        value = json.loads(
            text,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
            parse_int=_parse_integer,
        )
    except FormatError:
        raise
    except json.JSONDecodeError as exc:
        raise FormatError("format.not_json", f"line {exc.lineno} column {exc.colno}") from None
    except RecursionError:
        raise FormatError("format.not_json", "nesting is too deep") from None
    except ValueError:
        # Nothing known reaches this. It keeps the promise that a reply can
        # only ever be refused with a format code.
        raise FormatError("format.not_json", "a number could not be read") from None
    check_value(value)
    return value


def canonical_bytes(value: Any) -> bytes:
    """Serialize ``value`` to its RFC 8785 canonical form.

    The value is held to ``check_value`` first, so nothing is serialized that
    the parser would refuse to read back.
    """
    check_value(value)
    try:
        return rfc8785.dumps(value)
    except rfc8785.IntegerDomainError:
        raise FormatError("format.integer_out_of_range", "integer exceeds 2**53 - 1") from None
    except rfc8785.FloatDomainError:
        raise FormatError("format.non_finite_number", "number is not finite") from None
    except rfc8785.CanonicalizationError:
        raise FormatError("format.not_json", "a value has no canonical form") from None
    except RecursionError:
        raise FormatError("format.not_json", "nesting is too deep") from None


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


def same_json(one: Any, other: Any) -> bool:
    """Whether two values read from JSON are the same JSON value.

    Python's own equality is not that: it takes ``True`` for 1 and ``False``
    for 0, so a record that states a seed as ``true`` would equal one that
    states seed 1. Here true, false and null equal only themselves, a string
    only a string, and a number only a number of the same value, in
    whichever spelling (1 and 1.0 are one number). Objects are the same when
    they have the same keys with the same values, arrays when they have the
    same values in the same order. Anything that is not JSON equals nothing.
    """
    if one is None or other is None or isinstance(one, bool) or isinstance(other, bool):
        return one is other
    if isinstance(one, str) or isinstance(other, str):
        return isinstance(one, str) and isinstance(other, str) and one == other
    if isinstance(one, int | float) or isinstance(other, int | float):
        return isinstance(one, int | float) and isinstance(other, int | float) and one == other
    if isinstance(one, Mapping) or isinstance(other, Mapping):
        return (
            isinstance(one, Mapping)
            and isinstance(other, Mapping)
            and len(one) == len(other)
            and all(key in other and same_json(value, other[key]) for key, value in one.items())
        )
    if isinstance(one, list) and isinstance(other, list):
        return len(one) == len(other) and all(map(same_json, one, other))
    return False
