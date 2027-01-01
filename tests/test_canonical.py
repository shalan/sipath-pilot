# SPDX-License-Identifier: Apache-2.0
"""Canonical JSON must match RFC 8785 exactly: every digest depends on it."""

from __future__ import annotations

import hashlib
import json
import struct

import pytest
import rfc8785

from pilot.canonical import (
    MAX_SAFE_INTEGER,
    FormatError,
    canonical_bytes,
    digest,
    digest_bytes,
    digest_to_raw,
    strict_loads,
)

# RFC 8785, section 3.2.2 (input) and section 3.2.3 (canonical form).
RFC_SAMPLE = r"""{
  "numbers": [333333333.33333329, 1E30, 4.50, 2e-3, 0.000000000000000000000000001],
  "string": "\u20ac$\u000F\u000aA'\u0042\u0022\u005c\\\"\/",
  "literals": [null, true, false]
}"""
RFC_CANONICAL = (
    r"""{"literals":[null,true,false],"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],"""
    r""""string":"€$\u000f\nA'B\"\\\\\"/"}"""
).encode()

# RFC 8785, section 3.2.3: property names sort by UTF-16 code unit.
RFC_SORT_SAMPLE = r"""{
  "\u20ac": "Euro Sign",
  "\r": "Carriage Return",
  "\ufb33": "Hebrew Letter Dalet With Dagesh",
  "1": "One",
  "\ud83d\ude00": "Emoji: Grinning Face",
  "\u0080": "Control",
  "\u00f6": "Latin Small Letter O With Diaeresis"
}"""
RFC_SORT_ORDER = [
    "Carriage Return",
    "One",
    "Control",
    "Latin Small Letter O With Diaeresis",
    "Euro Sign",
    "Emoji: Grinning Face",
    "Hebrew Letter Dalet With Dagesh",
]

# RFC 8785, appendix B: IEEE 754 bit pattern -> serialized number.
RFC_NUMBERS = [
    ("0000000000000000", "0"),
    ("8000000000000000", "0"),
    ("0000000000000001", "5e-324"),
    ("8000000000000001", "-5e-324"),
    ("7fefffffffffffff", "1.7976931348623157e+308"),
    ("ffefffffffffffff", "-1.7976931348623157e+308"),
    ("4340000000000000", "9007199254740992"),
    ("c340000000000000", "-9007199254740992"),
    ("4430000000000000", "295147905179352830000"),
    ("44b52d02c7e14af5", "9.999999999999997e+22"),
    ("44b52d02c7e14af6", "1e+23"),
    ("44b52d02c7e14af7", "1.0000000000000001e+23"),
    ("444b1ae4d6e2ef4e", "999999999999999700000"),
    ("444b1ae4d6e2ef4f", "999999999999999900000"),
    ("444b1ae4d6e2ef50", "1e+21"),
    ("3eb0c6f7a0b5ed8c", "9.999999999999997e-7"),
    ("3eb0c6f7a0b5ed8d", "0.000001"),
    ("41b3de4355555553", "333333333.3333332"),
    ("41b3de4355555554", "333333333.33333325"),
    ("41b3de4355555555", "333333333.3333333"),
    ("41b3de4355555556", "333333333.3333334"),
    ("41b3de4355555557", "333333333.33333343"),
    ("becbf647612f3696", "-0.0000033333333333333333"),
    ("43143ff3c1cb0959", "1424953923781206.2"),
]


def test_rfc_sample_canonical_form():
    """The RFC's own sample pins the serializer Pilot delegates to.

    The sample holds 1E30. Pilot refuses a number that large (see
    ``test_review_findings.py``, finding 04), so the sample is checked against
    the serializer directly and, with that one number brought into range,
    through Pilot's own entry points.
    """
    assert rfc8785.dumps(json.loads(RFC_SAMPLE)) == RFC_CANONICAL
    with pytest.raises(FormatError):
        strict_loads(RFC_SAMPLE)
    in_range = strict_loads(RFC_SAMPLE.replace("1E30", "1E15"))
    assert canonical_bytes(in_range) == RFC_CANONICAL.replace(b"1e+30", b"1000000000000000")


def test_rfc_property_order_uses_utf16_code_units():
    canonical = canonical_bytes(strict_loads(RFC_SORT_SAMPLE)).decode()
    assert list(json.loads(canonical).values()) == RFC_SORT_ORDER


@pytest.mark.parametrize(("bits", "expected"), RFC_NUMBERS)
def test_rfc_number_serialization(bits, expected):
    (value,) = struct.unpack(">d", bytes.fromhex(bits))
    assert rfc8785.dumps(value) == expected.encode()
    if abs(value) <= MAX_SAFE_INTEGER:
        assert canonical_bytes(value) == expected.encode()
        assert strict_loads(expected) == value
    else:
        for refuse, argument in ((canonical_bytes, value), (strict_loads, expected)):
            with pytest.raises(FormatError) as caught:
                refuse(argument)
            assert caught.value.code == "format.integer_out_of_range"


@pytest.mark.parametrize("bits", ["7fffffffffffffff", "7ff0000000000000"])
def test_non_finite_numbers_have_no_canonical_form(bits):
    (value,) = struct.unpack(">d", bytes.fromhex(bits))
    with pytest.raises(FormatError) as caught:
        canonical_bytes(value)
    assert caught.value.code == "format.non_finite_number"


def test_digest_is_independent_of_member_order_and_number_spelling():
    left = strict_loads('{"a": 1, "b": [4.50, 2e-3], "c": {"y": null, "x": true}}')
    right = strict_loads('{"c": {"x": true, "y": null}, "b": [4.5, 0.002], "a": 1.0}')
    assert digest(left) == digest(right)


def test_digest_matches_a_standard_library_computation():
    """The section 5 example, canonicalized by hand and hashed without Pilot."""
    by_hand = (
        '{"action":{"kind":"variant","knob":"place.density","value":0.55},'
        '"campaign":"demo-01","evidence":["obs-07/rudy/peak","obs-07/sta/setup"],'
        '"hypothesis":"More whitespace may ease congestion near the bus.",'
        '"idempotency_key":"req-07-a","max_trials":1,'
        '"parent":{"attempt":"place.0","graph":"g-42","run":"run-1"},'
        '"request":"req-07","role":"placement","schema":"pilot.proposal/v1",'
        '"stop_if":"no_route_improvement"}'
    )
    expected = "sha256:" + hashlib.sha256(by_hand.encode()).hexdigest()
    assert expected == "sha256:bd71ed3fad11e40bfd2553cbc2ea2f62d403d0b1e8c0ec9590fc213a9d2fcb03"
    assert digest(json.loads(by_hand)) == expected


def test_digest_forms():
    assert digest_bytes(b"") == (
        "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )
    assert digest_to_raw("sha256:" + "00" * 32) == bytes(32)
    for bad in ("md5:" + "00" * 32, "sha256:" + "00" * 31, "sha256:zz"):
        with pytest.raises(ValueError):
            digest_to_raw(bad)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ('{"a": 1, "a": 2}', "format.duplicate_key"),
        ('{"a": {"b": 1, "b": 1}}', "format.duplicate_key"),
        ('{"a": NaN}', "format.non_finite_number"),
        ('{"a": -Infinity}', "format.non_finite_number"),
        ('{"a": 1e999}', "format.non_finite_number"),
        ('{"a": 9007199254740992}', "format.integer_out_of_range"),
        ('{"a": -9007199254740992}', "format.integer_out_of_range"),
        ('{"a": "\\ud800"}', "format.not_utf8"),
        ('{"\\udfff": 1}', "format.not_utf8"),
        ('{"a": 1', "format.not_json"),
        ("", "format.not_json"),
        ("{'a': 1}", "format.not_json"),
        ('{"a": 1} trailing', "format.not_json"),
        (b"\xff\xfe{}", "format.not_utf8"),
        (b'\xef\xbb\xbf{"a": 1}', "format.not_json"),
    ],
)
def test_strict_loads_refuses_ambiguous_input(text, code):
    with pytest.raises(FormatError) as caught:
        strict_loads(text)
    assert caught.value.code == code


def test_strict_loads_accepts_the_largest_safe_integer():
    assert strict_loads('{"a": 9007199254740991}') == {"a": 9007199254740991}
    assert canonical_bytes({"a": 9007199254740991}) == b'{"a":9007199254740991}'


def test_format_error_detail_never_repeats_the_input():
    secret = "PRIVATE-NET-NAME"
    with pytest.raises(FormatError) as caught:
        strict_loads(f'{{"{secret}": 1, "{secret}": 2}}')
    assert secret not in str(caught.value)


def test_deep_nesting_is_refused_not_crashed():
    with pytest.raises(FormatError) as caught:
        strict_loads("[" * 100_000)
    assert caught.value.code == "format.not_json"
