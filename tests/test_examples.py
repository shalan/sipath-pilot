# SPDX-License-Identifier: Apache-2.0
"""Every shipped example must behave as labelled."""

from __future__ import annotations

import importlib.util
import json

import pytest

from conftest import EXAMPLES, INVALID, VALID, load_valid
from pilot.contracts import check_text, record_ids

VALID_FILES = sorted(VALID.glob("*.json"))
EXPECTED = json.loads((INVALID / "expected.json").read_text(encoding="utf-8"))


def _builder():
    spec = importlib.util.spec_from_file_location("build_examples", EXAMPLES / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("path", VALID_FILES, ids=lambda p: p.stem)
def test_valid_example_is_accepted(path):
    assert check_text(path.read_bytes()) == []


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_invalid_example_is_refused_for_the_stated_reason(name):
    want = EXPECTED[name]
    issues = check_text((INVALID / name).read_bytes())
    assert issues, "an invalid example was accepted"
    assert {issue.stage for issue in issues} == {want["stage"]}
    found = {(issue.code, issue.pointer) for issue in issues}
    assert (want["code"], want["pointer"]) in found


def test_every_invalid_file_has_an_expectation():
    on_disk = {path.name for path in INVALID.glob("*.json")} - {"expected.json"}
    assert on_disk == set(EXPECTED)


def test_every_contract_has_valid_and_invalid_examples():
    valid = {load_valid(path.stem)["schema"] for path in VALID_FILES}
    invalid = {load_valid(case["base"])["schema"] for case in EXPECTED.values()}
    assert valid == set(record_ids())
    # Messages with no rule beyond their shape are covered by the protocol tests.
    shape_only = {"pilot.hello/v1", "pilot.ready/v1", "pilot.close/v1"}
    assert invalid == set(record_ids()) - shape_only


def test_examples_are_what_the_builder_generates():
    files = _builder().render()
    on_disk = {
        str(path.relative_to(EXAMPLES)): path.read_text(encoding="utf-8")
        for path in EXAMPLES.glob("*/*.json")
    }
    assert on_disk == files, "run: python schemas/examples/build.py"


def test_plan_example_is_reproduced_member_for_member():
    """Section 5 of the plan prints this reply; the contract must accept it as is."""
    assert load_valid("proposal-variant") == {
        "schema": "pilot.proposal/v1",
        "campaign": "demo-01",
        "request": "req-07",
        "idempotency_key": "req-07-a",
        "role": "placement",
        "parent": {"run": "run-1", "graph": "g-42", "attempt": "place.0"},
        "action": {"kind": "variant", "knob": "place.density", "value": 0.55},
        "evidence": ["obs-07/rudy/peak", "obs-07/sta/setup"],
        "hypothesis": "More whitespace may ease congestion near the bus.",
        "stop_if": "no_route_improvement",
        "max_trials": 1,
    }


def test_example_digests_are_consistent():
    from pilot.canonical import digest
    from pilot.contracts.evidence import anchor_mismatch, verify_chain

    manifest = digest(load_valid("campaign"))
    assert load_valid("hello")["manifest"] == manifest
    assert load_valid("verdict-ranked-l1")["manifest"] == manifest
    events = [load_valid(f"ledger-event-{index}") for index in range(3)]
    assert all(event["manifest"] == manifest for event in events)
    assert verify_chain(events, first_sequence=0) is None
    bundle = load_valid("bundle")
    assert bundle["ledger"]["head"] == events[-1]["digest"]
    assert bundle["manifest"]["digest"] == manifest
    assert bundle["verdicts"][0]["digest"] == digest(load_valid("verdict-ranked-l1"))
    assert anchor_mismatch(bundle, load_valid("review-record")) == []
    assert load_valid("campaign")["task"] == load_valid("task")
