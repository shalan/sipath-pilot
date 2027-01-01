# SPDX-License-Identifier: Apache-2.0
"""Framing, version negotiation and reply classification (plan section 5)."""

from __future__ import annotations

import json

import pytest

from conftest import ROOT
from pilot.canonical import FormatError
from pilot.contracts import check_record
from pilot.contracts.manifest import diff_paths, execution_mismatch, manifest_digest
from pilot.contracts.protocol import (
    CONTROLLER_MESSAGES,
    POLICY_MESSAGES,
    PROTOCOLS,
    classify_reply,
    decode_line,
    encode_line,
    negotiate,
)
from pilot.contracts.registry import load_schema, record_ids

LIMIT = 65536
PROPOSAL = "pilot.proposal/v1"


def test_every_protocol_message_has_a_contract():
    known = set(record_ids())
    for protocol in PROTOCOLS:
        assert set(CONTROLLER_MESSAGES[protocol]) <= known
        assert set(POLICY_MESSAGES[protocol]) <= known
        assert not set(CONTROLLER_MESSAGES[protocol]) & set(POLICY_MESSAGES[protocol])


@pytest.mark.parametrize(
    ("offered", "supported", "chosen"),
    [
        (["pilot.policy/v1"], ["pilot.policy/v1"], "pilot.policy/v1"),
        (["pilot.policy/v2", "pilot.policy/v1"], ["pilot.policy/v1"], "pilot.policy/v1"),
        (
            ["pilot.policy/v2", "pilot.policy/v1"],
            ["pilot.policy/v1", "pilot.policy/v2"],
            "pilot.policy/v2",
        ),
        (["pilot.policy/v2"], ["pilot.policy/v1"], None),
        ([], ["pilot.policy/v1"], None),
    ],
)
def test_negotiation_follows_the_controller_preference(offered, supported, chosen):
    assert negotiate(offered, supported) == chosen


def test_hello_and_ready_examples_negotiate(example):
    hello, ready = example("hello"), example("ready")
    assert negotiate(hello["protocols"]) == ready["protocol"] == PROTOCOLS[0]


def test_line_round_trip(example):
    for name in ("hello", "ready", "observation", "proposal-variant", "correction", "close"):
        record = example(name)
        line = encode_line(record)
        assert line.endswith(b"\n") and line.count(b"\n") == 1
        assert decode_line(line, LIMIT) == record


def test_encoded_line_never_contains_a_raw_newline(example):
    proposal = example("proposal-variant")
    proposal["hypothesis"] = "line one\nline two\r\nline three\u2028end"
    line = encode_line(proposal)
    assert line.count(b"\n") == 1 and b"\r" not in line
    assert decode_line(line, LIMIT)["hypothesis"] == proposal["hypothesis"]


def test_decode_accepts_crlf_and_missing_newline(example):
    body = encode_line(example("close"))[:-1]
    assert decode_line(body, LIMIT) == decode_line(body + b"\r\n", LIMIT) == example("close")


@pytest.mark.parametrize(
    ("line", "code"),
    [
        (b"\xff\n", "format.not_utf8"),
        (b"not json\n", "format.not_json"),
        (b"\n", "format.not_json"),
        (b"[1, 2]\n", "format.not_object"),
        (b'"pilot.proposal/v1"\n', "format.not_object"),
        (b'{"a": 1}\n{"b": 2}\n', "format.not_json"),
        (b'{"a": 1, "a": 1}\n', "format.duplicate_key"),
        (b'{"a": NaN}\n', "format.non_finite_number"),
        (b'{"a": 1e400}\n', "format.non_finite_number"),
        (b'{"a": 12345678901234567890}\n', "format.integer_out_of_range"),
    ],
)
def test_decode_classifies_malformed_lines(line, code):
    with pytest.raises(FormatError) as caught:
        decode_line(line, LIMIT)
    assert caught.value.code == code


def test_size_limit_applies_to_the_body_only(example):
    line = encode_line(example("close"))
    body = len(line) - 1
    assert decode_line(line, body) == example("close")
    with pytest.raises(FormatError) as caught:
        decode_line(line, body - 1)
    assert caught.value.code == "format.too_large"


def test_oversized_reply_is_refused_before_parsing():
    reply = classify_reply(b"{" + b" " * 1000 + b"\n", 100, PROPOSAL)
    assert (reply.accepted, reply.code) == (False, "format.too_large")


def test_conforming_reply_is_accepted(example):
    reply = classify_reply(encode_line(example("proposal-variant")), LIMIT, PROPOSAL)
    assert reply.accepted and reply.code is None and reply.issues == ()
    assert reply.record == example("proposal-variant")


def test_pretty_printed_reply_is_not_a_line(example):
    text = json.dumps(example("proposal-variant"), indent=2).encode() + b"\n"
    reply = classify_reply(text, LIMIT, PROPOSAL)
    assert (reply.record, reply.code) == (None, "format.not_json")


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda p: p.update(schema="pilot.proposal/v2"), "format.unknown_schema"),
        (lambda p: p.pop("schema"), "format.unknown_schema"),
        (lambda p: p.update(extra=True), "format.schema_violation"),
        (lambda p: p.pop("parent"), "format.schema_violation"),
        (lambda p: p["action"].update(kind="shell"), "format.schema_violation"),
        (lambda p: p.update(max_trials=0), "format.schema_violation"),
        (lambda p: p.update(evidence="obs-07/sta/setup"), "format.schema_violation"),
    ],
)
def test_well_formed_json_of_the_wrong_shape_is_a_format_rejection(example, change, code):
    proposal = example("proposal-variant")
    change(proposal)
    reply = classify_reply(encode_line(proposal), LIMIT, PROPOSAL)
    assert (reply.record, reply.code) == (None, code)
    assert reply.issues and all(issue.stage == "schema" for issue in reply.issues)


def test_reply_of_another_contract_is_refused(example):
    """A policy may not answer an observation with a record only the controller writes."""
    for name in ("hello", "observation", "correction", "close", "result-improved", "ready"):
        reply = classify_reply(encode_line(example(name)), LIMIT, PROPOSAL)
        assert reply.code == "format.unknown_schema", name
    ready = classify_reply(encode_line(example("ready")), LIMIT, "pilot.ready/v1")
    assert ready.accepted


def test_rejection_codes_in_the_schema_cover_every_code_raised(example):
    common = json.loads((ROOT / "schemas/v1/common.schema.json").read_text(encoding="utf-8"))
    listed = set(common["$defs"]["rejection_code"]["enum"])
    classes = set(common["$defs"]["rejection_class"]["enum"])
    assert {code.split(".", 1)[0] for code in listed} == classes
    raised = {
        "format.not_utf8",
        "format.not_json",
        "format.not_object",
        "format.duplicate_key",
        "format.non_finite_number",
        "format.integer_out_of_range",
        "format.too_large",
        "format.unknown_schema",
        "format.schema_violation",
    }
    assert raised == {code for code in listed if code.startswith("format.")}
    correction = load_schema("pilot.correction/v1")
    assert correction["properties"]["rejection_class"]["enum"] == ["format", "policy"]


def test_correction_carries_no_free_text(example):
    correction = example("correction")
    assert set(correction) == {
        "schema",
        "campaign",
        "request",
        "rejection_class",
        "code",
        "pointer",
        "corrections_left",
    }
    correction["hint"] = "try a lower density"
    assert check_record(correction)


# --- manifest identity ---


def test_manifest_digest_is_stable_under_reordering(example):
    manifest = example("campaign")
    reordered = json.loads(json.dumps(manifest, sort_keys=True))
    assert list(reordered) != list(manifest)
    assert manifest_digest(reordered) == manifest_digest(manifest)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("execution", "threads_per_trial"), 8),
        (("execution", "host_arch"), "x86_64"),
        (("platform", "version"), "2"),
        (("platform", "corners", 0, "voltage_v"), 1.62),
        (("measurement", "seeds"), [1, 3]),
        (("task", "constraints", "clocks", 0, "period_ns"), 9.9),
        (("policy", "build"), "0.1.0a2"),
    ],
)
def test_manifest_digest_changes_with_any_identity_field(example, path, value):
    manifest = example("campaign")
    before = manifest_digest(manifest)
    target = manifest
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert manifest_digest(manifest) != before


def test_matching_effective_environment_has_no_mismatch(example):
    declared, effective = example("execution-declared"), example("execution-effective")
    assert execution_mismatch(declared, effective) == []


def test_mismatch_names_fields_and_never_values(example):
    declared, effective = example("execution-declared"), example("execution-effective")
    effective["host_arch"] = "x86_64"
    effective["threads_per_trial"] = 8
    effective["threads_per_tool"]["openroad"] = 8
    effective["images"][0]["digest"] = "sha256:" + "33" * 32
    effective["runtimes"]["container"] = "example-runtime-1"
    paths = execution_mismatch(declared, effective)
    assert paths == [
        "/host_arch",
        "/images/0/digest",
        "/runtimes/container",
        "/threads_per_tool/openroad",
        "/threads_per_trial",
    ]
    assert not any("x86_64" in path or "33" in path for path in paths)


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ({"a": 1}, {"a": 1.0}, []),
        ({"a": True}, {"a": 1}, ["/a"]),
        ({"a": [1, 2]}, {"a": [1, 2, 3]}, ["/a"]),
        ({"a": [1, 2]}, {"a": [1, 3]}, ["/a/1"]),
        ({"a": {"b": None}}, {"a": {}}, ["/a/b"]),
        ({"a": {"b": 1}}, {"a": [1]}, ["/a"]),
        ({"a/b": 1}, {"a/b": 2}, ["/a~1b"]),
        (1, 1, []),
    ],
)
def test_diff_paths(left, right, expected):
    assert diff_paths(left, right) == expected
