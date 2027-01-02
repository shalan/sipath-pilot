# SPDX-License-Identifier: Apache-2.0
"""Properties every schema must have, and how violations are reported."""

from __future__ import annotations

import json
import re

import pytest
from jsonschema import Draft202012Validator

from conftest import ROOT
from pilot.contracts import check_record, record_ids
from pilot.contracts.registry import load_schema, pointer, validate

SCHEMA_FILES = sorted((ROOT / "schemas" / "v1").glob("*.schema.json"))
OPEN_BY_DESIGN = {
    # Keyed maps whose member names are constrained by propertyNames.
    ("execution", "threads_per_tool"),
    ("execution", "runtimes"),
    ("campaign", "resolution"),
    ("campaign", "sampling"),
    ("result", "settings"),
    ("ledger-event", "config"),
    ("calibration", "config"),
    ("calibration", "resolution"),
    # What a worker states its results depend on: each kind of worker names its own.
    ("calibration", "settings"),
    ("calibration", "inputs"),
    # Payloads of the kinds written by later components: charge, final_grade, export.
    ("ledger-event", "payload"),
}


def _objects(node, trail=()):
    if isinstance(node, dict):
        if node.get("type") == "object":
            yield trail, node
        for key, child in node.items():
            yield from _objects(child, (*trail, key))
    elif isinstance(node, list):
        for index, child in enumerate(node):
            yield from _objects(child, (*trail, index))


@pytest.mark.parametrize("path", SCHEMA_FILES, ids=lambda p: p.name)
def test_schema_file_is_well_formed(path):
    schema = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    stem = path.name.removesuffix(".schema.json")
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == f"urn:sipath-pilot:v1:{stem}"
    if stem != "common":
        assert schema["title"] == f"pilot.{stem}/v1"
        assert schema["properties"]["schema"] == {"const": schema["title"]}
        assert "schema" in schema["required"]
        assert schema["description"]


@pytest.mark.parametrize("path", SCHEMA_FILES, ids=lambda p: p.name)
def test_objects_refuse_unknown_members(path):
    stem = path.name.removesuffix(".schema.json")
    schema = json.loads(path.read_text(encoding="utf-8"))
    for trail, node in _objects(schema):
        name = trail[-1] if trail else stem
        if (stem, name) in OPEN_BY_DESIGN:
            assert "propertyNames" in node or name == "payload"
            continue
        assert node.get("additionalProperties") is False, f"{stem}: {pointer(trail)} is open"


def test_one_contract_per_schema_file():
    assert len(record_ids()) == len(SCHEMA_FILES) - 1
    assert all(re.fullmatch(r"pilot\.[a-z-]+/v1", name) for name in record_ids())
    assert load_schema("pilot.proposal/v1")["title"] == "pilot.proposal/v1"


@pytest.mark.parametrize(
    "record",
    [None, [], "pilot.proposal/v1", 7, {}, {"schema": 1}, {"schema": "pilot.proposal/v2"}],
)
def test_unidentified_records_are_refused(record):
    (issue,) = validate(record)
    assert issue.stage == "schema"
    assert issue.code in {"format.not_object", "format.unknown_schema"}


def test_expect_narrows_the_accepted_contracts(example):
    proposal = example("proposal-variant")
    assert validate(proposal, "pilot.proposal/v1") == []
    assert validate(proposal, ("pilot.ready/v1", "pilot.proposal/v1")) == []
    (issue,) = validate(proposal, "pilot.ready/v1")
    assert issue.code == "format.unknown_schema"


def test_union_errors_point_at_the_branch_that_was_meant(example):
    proposal = example("proposal-variant")
    proposal["action"]["value"] = None
    (issue,) = validate(proposal)
    assert (issue.code, issue.pointer) == ("type", "/action/value")

    task = example("task")
    task["snapshot"] = {"id": "snap-1", "digest": "not-a-digest"}
    (issue,) = validate(task)
    assert (issue.code, issue.pointer) == ("pattern", "/snapshot/digest")


def test_issue_messages_never_repeat_a_value(example):
    secret = "PRIVATE-VALUE-42"
    cases = []
    proposal = example("proposal-variant")
    proposal["request"] = f"{secret} with spaces"
    proposal["stop_if"] = {"nested": secret}
    proposal["max_trials"] = -5
    cases.append(proposal)
    result = example("result-improved")
    result["outcome"] = secret
    cases.append(result)
    verdict = example("verdict-ranked-l1")
    verdict["score"]["gain"] = 123456.789
    cases.append(verdict)
    for record in cases:
        issues = check_record(record)
        assert issues
        text = " ".join(issue.message for issue in issues)
        assert secret not in text
        assert "-5" not in text
        assert "123456" not in text


@pytest.mark.parametrize(
    ("path", "expected"),
    [((), ""), (("a", 0, "b"), "/a/0/b"), (("a/b", "c~d"), "/a~1b/c~0d")],
)
def test_json_pointer_escaping(path, expected):
    assert pointer(path) == expected


@pytest.mark.parametrize(
    "knob",
    [
        {"name": "k", "type": "number", "min": 0, "max": 1, "values": [1]},
        {"name": "k", "type": "integer", "min": 0},
        {"name": "k", "type": "choice"},
        {"name": "k", "type": "choice", "values": []},
        {"name": "k", "type": "choice", "values": ["a"], "min": 0},
        {"name": "k", "type": "boolean", "values": ["a"]},
        {"name": "k", "type": "text"},
    ],
)
def test_knob_shape_depends_on_its_type(example, knob):
    platform = example("platform")
    platform["knobs"] = [knob]
    assert validate(platform)


@pytest.mark.parametrize(
    "path",
    ["/abs/file.v", "../up.v", "a/../../b.v", "a/..", "has space.v", ""],
)
def test_relative_paths_cannot_escape(example, path):
    task = example("task")
    task["allowed_edits"]["rtl_paths"] = [path]
    assert validate(task)


@pytest.mark.parametrize("path", ["rtl/top.v", "a.b/c-d_e.sv", "..hidden/x.v", "x..y.v"])
def test_ordinary_relative_paths_are_accepted(example, path):
    task = example("task")
    task["allowed_edits"]["rtl_paths"] = [path]
    assert validate(task) == []


NOT_DISPATCHED = {"status": "not_dispatched", "exit_code": None}
TIMED_OUT = {"status": "timed_out", "exit_code": None}
CANCELLED = {"status": "cancelled", "exit_code": None}


@pytest.mark.parametrize(
    ("outcome", "rejection_class", "execution", "accepted"),
    [
        ("improved", None, None, True),
        ("neutral", None, None, True),
        ("pruned", None, None, True),
        ("cancelled", None, CANCELLED, True),
        ("improved", "engineering", None, False),
        ("regressed", "engineering", None, True),
        ("regressed", None, None, False),
        ("check_failed", "policy", None, False),
        ("rejected_format", "format", NOT_DISPATCHED, True),
        ("rejected_format", "policy", NOT_DISPATCHED, False),
        ("rejected_policy", "policy", NOT_DISPATCHED, True),
        ("rejected_policy", None, NOT_DISPATCHED, False),
        ("infrastructure_error", "infrastructure", None, True),
        ("timed_out", "infrastructure", TIMED_OUT, True),
        ("timed_out", "engineering", TIMED_OUT, False),
    ],
)
def test_each_outcome_has_exactly_one_rejection_class(
    example, outcome, rejection_class, execution, accepted
):
    result = example("result-improved")
    result["outcome"] = outcome
    if rejection_class:
        result["rejection_class"] = rejection_class
    if execution:
        result["execution"] = execution
    assert (validate(result) == []) is accepted


def test_budget_with_spend_needs_a_currency(example):
    task = example("task")
    task["budgets"]["max_spend_micros"] = 5_000_000
    assert [issue.code for issue in validate(task)] == ["dependentRequired"]
    task["budgets"]["currency"] = "USD"
    assert validate(task) == []
