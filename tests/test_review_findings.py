# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the independent review of PR A1.

One section per finding, numbered as in the review. Each section pins the
behaviour the reviewed commit (73f408e) got wrong, and the neighbouring
behaviour that must keep working.
"""

from __future__ import annotations

import copy
import itertools
import json
import math
import random
import shutil

import pytest

from conftest import ROOT, VALID, load_valid
from pilot.canonical import (
    MAX_SAFE_INTEGER,
    FormatError,
    canonical_bytes,
    check_value,
    digest,
    integral,
    strict_loads,
)
from pilot.cli.main import EXIT_INVALID, EXIT_OK, EXIT_USAGE, main
from pilot.contracts import check_record, check_text, qualify_verdict
from pilot.contracts import registry as contract_registry
from pilot.contracts.evidence import (
    anchor_mismatch,
    bundle_gaps,
    cited_digests,
    inventory_digest,
    redaction_mismatch,
    seal,
    verify_chain,
)
from pilot.contracts.protocol import classify_reply, decode_line
from pilot.contracts.registry import load_schema, pointer
from pilot.contracts.semantic import log_ratio

LARGEST = float(MAX_SAFE_INTEGER)
"""The largest number a record may hold."""
SMALLEST = 5e-324
DOUBLE_MAX = 1.7976931348623157e308


def codes(record):
    return [issue.code for issue in check_record(record)]


def found(record):
    return {(issue.code, issue.pointer) for issue in check_record(record)}


# == 01. A scored verdict can have no supporting evidence =====================


def test_01_a_scored_verdict_with_no_evidence_is_refused(example):
    verdict = example("verdict-ranked-l1")
    for check in verdict["checks"]:
        check["evidence"] = []
    assert found(verdict) == {
        ("semantic.pass_without_evidence", f"/checks/{index}/evidence")
        for index in range(len(verdict["checks"]))
    }


@pytest.mark.parametrize("name", ["verdict-ranked-l1", "verdict-screening-l0"])
def test_01_every_passing_check_needs_evidence_scored_or_not(example, name):
    verdict = example(name)
    for index, check in enumerate(verdict["checks"]):
        assert check["status"] == "pass"
        changed = copy.deepcopy(verdict)
        changed["checks"][index]["evidence"] = []
        assert found(changed) == {("semantic.pass_without_evidence", f"/checks/{index}/evidence")}


def test_01_a_check_that_did_not_pass_may_cite_nothing(example):
    assert example("verdict-excluded-scope")["checks"][4]["evidence"] == []
    verdict = example("verdict-failed-check")
    verdict["checks"][0]["evidence"] = []
    assert check_record(verdict) == []


def test_01_a_verdict_with_no_required_check_makes_nothing_eligible(example):
    verdict = example("verdict-screening-l0")
    for check in verdict["checks"]:
        check["required"] = False
    verdict["level"] = None
    assert codes(verdict) == ["semantic.eligible_without_required_check"]
    verdict["eligible"] = False
    assert check_record(verdict) == [], "it stays valid as a diagnostic record"
    verdict["score"] = load_valid("verdict-ranked-l1")["score"]
    assert "semantic.score_without_eligibility" in codes(verdict)


# == 02. Verdict validation does not establish coverage of the campaign =======


def against(verdict, manifest):
    """Point a verdict at a changed manifest, so only the change under test differs."""
    verdict = copy.deepcopy(verdict)
    verdict["manifest"] = digest(manifest)
    return verdict


def qualification(verdict, manifest):
    return {(issue.code, issue.pointer) for issue in qualify_verdict(verdict, manifest)}


VERDICTS = [
    "verdict-ranked-l1",
    "verdict-screening-l0",
    "verdict-failed-check",
    "verdict-excluded-scope",
]


@pytest.mark.parametrize("name", VERDICTS)
def test_02_the_shipped_verdicts_qualify_against_the_shipped_campaign(example, name):
    assert qualify_verdict(example(name), example("campaign")) == []


def test_02_a_verdict_must_cover_every_check_of_the_task(example):
    """The reviewer's case: keep only setup timing of five required checks."""
    verdict = example("verdict-ranked-l1")
    verdict["checks"] = verdict["checks"][:1]
    assert check_record(verdict) == [], "standalone validation cannot see the gap"
    issues = qualify_verdict(verdict, example("campaign"))
    assert [issue.code for issue in issues] == ["qualification.check_not_covered"] * 5
    assert all(issue.stage == "qualification" for issue in issues)
    assert [issue.message for issue in issues] == [
        f"the verdict omits check {index} of the task" for index in range(1, 6)
    ]


def test_02_a_final_verdict_needs_a_campaign_that_permits_final_grading(example):
    manifest = example("campaign")
    manifest["measurement"]["verification_scope"] = ["development"]
    final = against(example("verdict-failed-check"), manifest)
    assert final["scope"] == "final" and check_record(final) == []
    assert qualification(final, manifest) == {("qualification.scope_not_permitted", "/scope")}
    assert qualify_verdict(against(example("verdict-ranked-l1"), manifest), manifest) == []


def test_02_identity_is_the_campaign_and_the_manifest_digest(example):
    manifest = example("campaign")
    verdict = example("verdict-ranked-l1")
    other = example("campaign")
    other["created"] = "2027-01-05T09:00:00Z"
    assert qualification(verdict, other) == {("qualification.manifest_mismatch", "/manifest")}
    verdict["campaign"] = "demo-99"
    assert qualification(verdict, manifest) == {("qualification.campaign_mismatch", "/campaign")}


def test_02_required_flags_must_match_the_task(example):
    manifest = example("campaign")
    verdict = example("verdict-ranked-l1")
    verdict["checks"][3]["required"] = False  # DRC quietly made optional
    assert check_record(verdict) == []
    assert qualification(verdict, manifest) == {
        ("qualification.required_flag_mismatch", "/checks/3/required")
    }


def test_02_a_check_the_task_does_not_define_is_refused(example):
    verdict = example("verdict-ranked-l1")
    verdict["checks"][5]["name"] = "density"
    assert qualification(verdict, example("campaign")) == {
        ("qualification.unknown_check", "/checks/5/name"),
        ("qualification.check_not_covered", "/checks"),
    }


def test_02_a_ranked_verdict_meets_the_minimum_level_of_every_required_check(example):
    manifest = example("campaign")
    manifest["task"]["checks"][3]["min_level"] = "L2"  # DRC must be repeated by a second engine
    ranked = against(example("verdict-ranked-l1"), manifest)
    assert check_record(ranked) == [], "L1 everywhere satisfies the standalone score rule"
    assert qualification(ranked, manifest) == {
        ("qualification.level_below_minimum", "/checks/3/achieved")
    }
    # The same evidence may still screen in the development scope ...
    ranked["score"] = None
    assert qualify_verdict(ranked, manifest) == []
    # ... but cannot make a candidate eligible in the final scope.
    ranked["scope"] = "final"
    assert qualification(ranked, manifest) == {
        ("qualification.level_below_minimum", "/checks/3/achieved")
    }


def test_02_ranking_needs_a_calibrated_task(example):
    manifest = example("campaign")
    manifest["task"]["tolerance_report"] = None
    assert check_record(manifest) == []
    ranked = against(example("verdict-ranked-l1"), manifest)
    assert qualification(ranked, manifest) == {("qualification.uncalibrated", "/score")}
    screening = against(example("verdict-screening-l0"), manifest)
    assert qualify_verdict(screening, manifest) == [], "screening needs no calibration"


def test_02_a_score_is_stated_in_the_platform_units(example):
    verdict = example("verdict-ranked-l1")
    verdict["score"]["performance"]["unit"] = "ps"
    assert qualification(verdict, example("campaign")) == {
        ("qualification.unit_mismatch", "/score/performance/unit")
    }


def test_02_nothing_qualifies_against_an_invalid_record(example):
    manifest = example("campaign")
    manifest["task"]["budgets"]["max_proposals"] = 99
    verdict = against(example("verdict-ranked-l1"), manifest)
    assert qualification(verdict, manifest) == {("qualification.manifest_invalid", "")}
    assert qualification(verdict, example("task")) == {("qualification.manifest_invalid", "")}
    broken = example("verdict-ranked-l1")
    broken["score"]["gain"] = 2.0
    assert [i.code for i in qualify_verdict(broken, example("campaign"))] == [
        "semantic.score_arithmetic"
    ]
    assert [i.stage for i in qualify_verdict({"measure": float("nan")}, manifest)] == ["parse"]


def test_02_qualify_command(tmp_path, capsys):
    campaign = str(VALID / "campaign.json")
    assert main(["qualify", str(VALID / "verdict-ranked-l1.json"), "--campaign", campaign]) == 0
    assert "qualified for ranking" in capsys.readouterr().out
    argv = ["qualify", str(VALID / "verdict-screening-l0.json"), "--campaign", campaign]
    assert main(argv) == EXIT_OK
    assert "screening or diagnosis; it carries no score" in capsys.readouterr().out

    verdict = load_valid("verdict-ranked-l1")
    verdict["checks"] = verdict["checks"][:1]
    partial = tmp_path / "partial.json"
    partial.write_text(json.dumps(verdict))
    assert main(["validate", str(partial)]) == EXIT_OK, "valid on its own"
    capsys.readouterr()
    assert main(["qualify", str(partial), "--campaign", campaign, "--format", "json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["qualified"] is False and report["scored"] is False
    assert {issue["code"] for issue in report["issues"]} == {"qualification.check_not_covered"}
    assert main(["qualify", str(partial), "--campaign", campaign]) == EXIT_INVALID
    assert "not qualified" in capsys.readouterr().out

    assert main(["qualify", str(tmp_path / "none.json"), "--campaign", campaign]) == EXIT_USAGE
    (tmp_path / "bad.json").write_text("{")
    assert main(["qualify", str(tmp_path / "bad.json"), "--campaign", campaign]) == EXIT_INVALID
    assert "format.not_json" in capsys.readouterr().err


# == 03. A very long integer raised an unhandled ValueError ===================

LONG_INTEGERS = ["9" * 4301, "-" + "9" * 4301, "1" + "0" * 100000, "9" * 17]


@pytest.mark.parametrize("digits", LONG_INTEGERS, ids=lambda d: f"{len(d)}-characters")
def test_03_a_long_integer_is_a_format_rejection_on_every_path(digits, tmp_path, capsys):
    proposal = json.dumps(load_valid("proposal-variant")).replace(
        '"max_trials": 1', f'"max_trials": {digits}'
    )
    assert digits in proposal
    line = proposal.encode()
    assert len(line) < 1 << 20, "well inside a permitted reply size"

    with pytest.raises(FormatError) as caught:
        strict_loads(line)
    assert caught.value.code == "format.integer_out_of_range"
    assert digits[:20] not in str(caught.value), "the message does not repeat the value"

    with pytest.raises(FormatError):
        decode_line(line + b"\n", 1 << 20)
    reply = classify_reply(line + b"\n", 1 << 20, "pilot.proposal/v1")
    assert reply.code == "format.integer_out_of_range" and reply.record is None
    assert [(i.stage, i.code) for i in check_text(line)] == [
        ("parse", "format.integer_out_of_range")
    ]

    path = tmp_path / "reply.json"
    path.write_bytes(line)
    assert main(["validate", str(path)]) == EXIT_INVALID
    assert "format.integer_out_of_range" in capsys.readouterr().out
    assert main(["digest", str(path)]) == EXIT_INVALID
    assert "format.integer_out_of_range" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("[" + "9" * 5000 + "]", "format.integer_out_of_range"),
        ('{"a": {"b": -' + "1" * 4400 + "}}", "format.integer_out_of_range"),
        ("9" * 4301 + ".5", "format.non_finite_number"),
        ("1e" + "9" * 4301, "format.non_finite_number"),
        ("[" * 100000 + "]" * 100000, "format.not_json"),
    ],
)
def test_03_no_number_or_nesting_escapes_as_another_exception(text, code):
    with pytest.raises(FormatError) as caught:
        strict_loads(text)
    assert caught.value.code == code


def test_03_nesting_has_one_stated_limit_on_every_python():
    from pilot.canonical import MAX_DEPTH

    deepest = "[" * MAX_DEPTH + "1" + "]" * MAX_DEPTH
    value = strict_loads(deepest)
    assert canonical_bytes(value) == deepest.encode()
    too_deep = "[" + deepest + "]"
    with pytest.raises(FormatError) as caught:
        strict_loads(too_deep)
    assert caught.value.code == "format.not_json"
    for refuse in (check_value, canonical_bytes):
        with pytest.raises(FormatError):
            refuse([value])
    objects = '{"a":' * (MAX_DEPTH + 1) + "1" + "}" * (MAX_DEPTH + 1)
    with pytest.raises(FormatError):
        strict_loads(objects)


def test_03_long_but_representable_numbers_still_parse():
    assert strict_loads(str(MAX_SAFE_INTEGER)) == MAX_SAFE_INTEGER
    assert strict_loads(str(-MAX_SAFE_INTEGER)) == -MAX_SAFE_INTEGER
    assert strict_loads("0." + "3" * 5000) == pytest.approx(1 / 3)
    assert strict_loads("1" + "0" * 15 + "." + "0" * 5000) == 1e15


# == 04. Numbers are held to one rule on every path ===========================

LITERALS = [
    "0", "-0", "-0.0", "1", "1.0", "1e0", "2.50", "1E-7", "0.1", "5e-324", "-5e-324", "1e-400",
    "-1e-400", "2.2250738585072014e-308", "9007199254740991", "-9007199254740991",
    "9007199254740991.0", "-9.007199254740991e15", "1e15", "9e15", "4.35e-10", "0.000001", "1e-7",
    "333333333.33333329", "1424953923781206.2", "8999999999999999.0", "1000000000000000.0",
]  # fmt: skip

# Each of these was accepted by the reviewed parser, and each has a canonical
# form it then refused to read: an integer literal beyond 2**53 - 1.
TOO_LARGE = [
    "9007199254740992.0", "9007199254740993.0", "1e16", "1e17", "3.0e20", "-1e16",
    "123456789012345680000.0", "1e21", "1e22", "1e300", "1.7976931348623157e308",
    "9007199254740992", "10000000000000000",
]  # fmt: skip


@pytest.mark.parametrize("literal", TOO_LARGE)
def test_04_a_number_beyond_the_safe_range_is_refused_however_it_is_spelled(literal):
    with pytest.raises(FormatError) as caught:
        strict_loads(literal)
    assert caught.value.code == "format.integer_out_of_range"
    native = float(literal)
    for check in (check_value, canonical_bytes):
        with pytest.raises(FormatError) as caught:
            check(native)
        assert caught.value.code == "format.integer_out_of_range"


@pytest.mark.parametrize("literal", LITERALS)
def test_04_every_number_the_parser_accepts_has_a_canonical_form(literal):
    value = strict_loads(literal)
    encoded = canonical_bytes(value)
    assert strict_loads(encoded) == value, "and the canonical form reads back as the same value"
    assert canonical_bytes(strict_loads(encoded)) == encoded


def test_04_random_doubles_round_trip_through_the_canonical_form():
    rng = random.Random(8785)
    for _ in range(2000):
        value = rng.choice([1, -1]) * rng.random() * 10.0 ** rng.randint(-330, 308)
        text = repr(value)
        try:
            parsed = strict_loads(text)
        except FormatError:
            assert abs(value) > MAX_SAFE_INTEGER
            with pytest.raises(FormatError):
                canonical_bytes(value)
            continue
        assert abs(value) <= MAX_SAFE_INTEGER
        assert strict_loads(canonical_bytes(parsed)) == parsed


NOT_A_NUMBER = [float("nan"), float("inf"), float("-inf")]


@pytest.mark.parametrize("value", NOT_A_NUMBER, ids=repr)
def test_04_a_native_non_finite_measurement_is_refused(example, value):
    result = example("result-improved")
    result["measurements"][0]["value"] = value
    assert [(i.stage, i.code) for i in check_record(result)] == [
        ("parse", "format.non_finite_number")
    ]
    verdict = example("verdict-ranked-l1")
    verdict["score"]["log_gain"] = value
    assert codes(verdict) == ["format.non_finite_number"]
    assert [i.code for i in qualify_verdict(verdict, example("campaign"))] == [
        "format.non_finite_number"
    ]


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (2**53, "format.integer_out_of_range"),
        (2.0**53, "format.integer_out_of_range"),
        (1e300, "format.integer_out_of_range"),
        (-(2**60), "format.integer_out_of_range"),
        (10**5000, "format.integer_out_of_range"),
        (float("nan"), "format.non_finite_number"),
        ("\ud800", "format.not_utf8"),
        ((1, 2), "format.not_json"),
        (b"bytes", "format.not_json"),
        ({1: "integer key"}, "format.not_json"),
        ({"\udfff": 1}, "format.not_utf8"),
    ],
    ids=lambda v: type(v).__name__ if not isinstance(v, str) else None,
)
def test_04_native_values_get_the_parser_rules_and_the_serializer_agrees(example, value, code):
    with pytest.raises(FormatError) as caught:
        check_value({"nested": [value]})
    assert caught.value.code == code
    with pytest.raises(FormatError):
        canonical_bytes({"nested": [value]})
    result = example("result-improved")
    result["measurements"][0]["value"] = value
    assert [(i.stage, i.code) for i in check_record(result)] == [("parse", code)]


@pytest.mark.parametrize("path", sorted(VALID.glob("*.json")), ids=lambda p: p.stem)
def test_04_an_accepted_record_always_has_a_digest(path):
    record = json.loads(path.read_text(encoding="utf-8"))
    assert check_record(record) == []
    assert digest(record) == digest(strict_loads(canonical_bytes(record)))


# == 05. A successful attempt could retry itself or omit its key ==============

NEEDS_KEY = {
    "improved": {},
    "neutral": {},
    "pruned": {},
    "regressed": {"rejection_class": "engineering"},
    "check_failed": {"rejection_class": "engineering"},
    "read": {"execution": {"status": "not_dispatched", "exit_code": None}},
    "stopped": {"execution": {"status": "not_dispatched", "exit_code": None}},
    "abstained": {"execution": {"status": "not_dispatched", "exit_code": None}},
    "rejected_policy": {
        "rejection_class": "policy",
        "execution": {"status": "not_dispatched", "exit_code": None},
    },
}


def test_05_an_attempt_cannot_retry_itself(example):
    result = example("result-improved")
    result["retry_of"] = result["attempt"]
    assert found(result) == {("semantic.self_retry", "/retry_of")}
    result["retry_of"] = "place.0"
    assert check_record(result) == []


@pytest.mark.parametrize("outcome", sorted(NEEDS_KEY))
def test_05_an_attempt_that_carried_out_a_proposal_names_its_key(example, outcome):
    result = {**example("result-improved"), "outcome": outcome, **NEEDS_KEY[outcome]}
    assert check_record(result) == []
    del result["idempotency_key"]
    assert [(i.code, i.pointer) for i in check_record(result)] == [("required", "")]


@pytest.mark.parametrize("name", ["result-rejected-format", "result-policy-timeout"])
def test_05_only_an_attempt_with_no_proposal_may_omit_the_key(example, name):
    result = example(name)
    assert "idempotency_key" not in result and check_record(result) == []


# == 06. Accounting members, zero against missing, and execution status =======

ACCOUNTING = ["turns", "proposals", "promotions", "trials", "cpu_seconds", "wall_seconds"]


def test_06_empty_costs_are_refused(example):
    result = example("result-rejected-format")
    result["costs"] = {}
    assert [(i.code, i.pointer) for i in check_record(result)] == [("required", "/costs")] * 6


@pytest.mark.parametrize("member", ACCOUNTING)
def test_06_every_accounting_member_is_stated(example, member):
    result = example("result-improved")
    del result["costs"][member]
    assert [(i.code, i.pointer) for i in check_record(result)] == [("required", "/costs")]
    result["costs"][member] = 0
    assert check_record(result) == [], "zero is a statement"


def test_06_unmeasured_time_is_null_and_a_count_is_never_unknown(example):
    result = example("result-step-timeout")
    assert result["costs"]["cpu_seconds"] is None and check_record(result) == []
    result["costs"]["trials"] = None
    assert [i.pointer for i in check_record(result)] == ["/costs/trials"]


def test_06_a_model_backed_reply_states_its_tokens(example):
    result = example("result-improved")
    result["revisions"]["model"] = "example-model-2027-01-01"
    # Its sampling is stated as well (post-merge finding 24); here it is, as unconfirmed.
    result["sampling"] = {"constrained": None}
    assert [(i.code, i.pointer) for i in check_record(result)] == [("required", "/costs")] * 2
    result["costs"].update(tokens_in=1200, tokens_out=0)
    assert check_record(result) == []


def test_06_remaining_always_states_the_three_mandatory_budgets(example):
    observation = example("observation")
    observation["remaining"] = {}
    assert [(i.code, i.pointer) for i in check_record(observation)] == [
        ("required", "/remaining")
    ] * 3
    for member in ("turns", "proposals", "promotions"):
        observation = example("observation")
        del observation["remaining"][member]
        assert codes(observation) == ["required"]
    observation = example("observation")
    observation["remaining"].update(trials=0, cpu_seconds=0.0, tokens=0, spend_micros=0)
    assert check_record(observation) == []
    observation["remaining"]["cpu_seconds"] = None
    assert check_record(observation), "a budget is never unknown"


def test_06_a_ledger_event_never_reserves_or_charges_nothing(example):
    for member in ("reservation", "charge"):
        event = example("ledger-event-1")
        event[member] = {}
        assert ("minProperties", f"/{member}") in found(seal(event))


STATUSES = load_schema("pilot.result/v1")["properties"]["execution"]["properties"]["status"]["enum"]


@pytest.mark.parametrize(
    ("status", "exit_code", "accepted"),
    [
        ("not_dispatched", None, True),
        ("not_dispatched", 0, False),
        ("succeeded", 0, True),
        ("succeeded", 0.0, True),
        ("succeeded", None, True),
        ("succeeded", 1, False),
        ("failed", 1, True),
        ("failed", 137, True),
        ("failed", None, True),
        ("failed", 0, False),
        ("timed_out", None, True),
        ("cancelled", None, True),
        ("lost", None, True),
        ("quarantined", None, True),
        ("succeeded", 256, False),
        ("succeeded", -1, False),
        ("succeeded", 0.5, False),
        ("exited", 0, False),
    ],
)
def test_06_exit_status_is_recorded_and_consistent(example, status, exit_code, accepted):
    result = example("result-improved")
    result.update(outcome="infrastructure_error", rejection_class="infrastructure")
    result["execution"] = {"status": status, "exit_code": exit_code}
    assert (check_record(result) == []) is accepted


def test_06_execution_status_is_mandatory(example):
    result = example("result-improved")
    del result["execution"]
    assert [(i.code, i.pointer) for i in check_record(result)] == [("required", "")]
    result["execution"] = {"status": "succeeded"}
    assert [(i.code, i.pointer) for i in check_record(result)] == [("required", "/execution")]


ALLOWED_STATUS = {
    "baseline": {"succeeded"},
    "improved": {"succeeded"},
    "neutral": {"succeeded"},
    "regressed": {"succeeded"},
    "check_failed": {"succeeded", "failed"},
    "read": {"not_dispatched"},
    "stopped": {"not_dispatched"},
    "abstained": {"not_dispatched"},
    "rejected_policy": {"not_dispatched"},
    "rejected_format": {"not_dispatched"},
    "timed_out": {"timed_out", "not_dispatched"},
    "cancelled": {"cancelled", "not_dispatched"},
    "pruned": set(STATUSES),
    "infrastructure_error": set(STATUSES),
}
CLASS_OF = {
    "regressed": "engineering",
    "check_failed": "engineering",
    "rejected_policy": "policy",
    "rejected_format": "format",
    "timed_out": "infrastructure",
    "infrastructure_error": "infrastructure",
}


@pytest.mark.parametrize("outcome", sorted(ALLOWED_STATUS))
def test_06_the_outcome_and_the_execution_status_agree(example, outcome):
    common = json.loads((ROOT / "schemas/v1/common.schema.json").read_text())
    assert set(ALLOWED_STATUS) == set(common["$defs"]["outcome"]["enum"])
    for status in STATUSES:
        # The baseline answers no request, so it starts from its own example.
        result = example("result-baseline" if outcome == "baseline" else "result-improved")
        result["outcome"] = outcome
        if outcome in CLASS_OF:
            result["rejection_class"] = CLASS_OF[outcome]
        result["execution"] = {"status": status, "exit_code": None}
        if outcome == "rejected_format":
            # A reply that could not be parsed caused no accepted work, and the
            # record may not charge any: only the execution status is varied here.
            result["costs"].update(proposals=0, trials=0, promotions=0)
        accepted = check_record(result) == []
        assert accepted is (status in ALLOWED_STATUS[outcome]), (outcome, status)


def test_06_a_timeout_code_matches_what_timed_out(example):
    step = example("result-step-timeout")
    step["execution"] = {"status": "not_dispatched", "exit_code": None}
    assert found(step) == {("semantic.timeout_without_job", "/rejection_code")}
    reply = example("result-policy-timeout")
    reply["execution"] = {"status": "timed_out", "exit_code": None}
    # A job that ran names its proposal's key (post-merge finding 22). With the
    # key there, what remains wrong is the code.
    reply["idempotency_key"] = "req-10-a"
    assert found(reply) == {("semantic.timeout_with_job", "/rejection_code")}


# == 07. Codes could contradict their class or outcome ========================

CODES = load_schema("pilot.result/v1")  # resolved below through the common schema
ALL_CODES = json.loads((ROOT / "schemas/v1/common.schema.json").read_text())["$defs"][
    "rejection_code"
]["enum"]


@pytest.mark.parametrize("rejection_class", ["format", "policy"])
def test_07_a_correction_code_belongs_to_its_class(example, rejection_class):
    for code in ALL_CODES:
        correction = example("correction")
        correction.update(rejection_class=rejection_class, code=code)
        accepted = check_record(correction) == []
        assert accepted is code.startswith(rejection_class + "."), code


def test_07_a_correction_is_never_sent_for_another_class(example):
    correction = example("correction")
    correction.update(rejection_class="engineering", code="engineering.regression")
    assert ("enum", "/rejection_class") in found(correction)


CODES_FOR = {
    "regressed": {"engineering.regression"},
    "check_failed": {"engineering.check_failed"},
    "rejected_format": {code for code in ALL_CODES if code.startswith("format.")},
    "rejected_policy": {code for code in ALL_CODES if code.startswith("policy.")},
    "timed_out": {"infrastructure.policy_timeout", "infrastructure.step_timeout"},
    "infrastructure_error": {
        code
        for code in ALL_CODES
        if code.startswith("infrastructure.") and not code.endswith("_timeout")
    },
}


@pytest.mark.parametrize("outcome", sorted(CODES_FOR))
def test_07_a_result_code_agrees_with_its_outcome(example, outcome):
    status = sorted(ALLOWED_STATUS[outcome] - {"quarantined", "lost"})[0]
    for code in ALL_CODES:
        result = example("result-improved")
        result.update(outcome=outcome, rejection_class=CLASS_OF[outcome], rejection_code=code)
        result["execution"] = {"status": status, "exit_code": None}
        issues = check_record(result)
        # Rules about what else such a record may state, which this test does not vary:
        # whether a job stands behind a timeout, and what a reply that gave no proposal
        # may be charged.
        elsewhere = {
            "semantic.timeout_with_job",
            "semantic.timeout_without_job",
            "semantic.no_proposal_with_job",
            "semantic.no_proposal_charged",
        }
        accepted = all(issue.code in elsewhere for issue in issues)
        assert accepted is (code in CODES_FOR[outcome]), (outcome, code)


def test_07_a_successful_outcome_has_no_code(example):
    result = example("result-improved")
    result["rejection_code"] = "engineering.regression"
    assert check_record(result)


# == 08. Extreme finite costs raised an arithmetic exception ==================

EXTREMES = [SMALLEST, 2.2250738585072014e-308, 1e-300, 1.0, 1e15, LARGEST]


def test_08_log_ratio_is_finite_for_every_pair_of_positive_doubles():
    for baseline, candidate in itertools.product([*EXTREMES, DOUBLE_MAX], repeat=2):
        value = log_ratio(baseline, candidate)
        assert math.isfinite(value)
        assert value == pytest.approx(-log_ratio(candidate, baseline))
    assert log_ratio(DOUBLE_MAX, SMALLEST) == pytest.approx(1454.2, abs=0.1)
    # The quotient form this replaces: one underflows to zero, whose logarithm
    # raised; the other overflows to infinity.
    assert SMALLEST / LARGEST == 0.0 and math.inf == DOUBLE_MAX / SMALLEST
    with pytest.raises(ValueError):
        math.log(SMALLEST / LARGEST)


def test_08_extreme_costs_never_raise_whatever_the_record_claims(example):
    base = example("verdict-ranked-l1")
    for baseline, candidate in itertools.product(EXTREMES, repeat=2):
        for name in ("energy", "performance", "area"):
            verdict = copy.deepcopy(base)
            verdict["score"][name].update(baseline=baseline, candidate=candidate)
            issues = check_record(verdict)  # must return, never raise
            assert all(issue.stage == "semantic" for issue in issues)


def test_08_a_correct_extreme_score_is_accepted(example):
    verdict = example("verdict-ranked-l1")
    ratio = log_ratio(LARGEST, 1e-30)
    verdict["score"]["energy"].update(baseline=LARGEST, candidate=1e-30, log_ratio=ratio)
    mean = (ratio + verdict["score"]["performance"]["log_ratio"]) / 3
    verdict["score"].update(log_gain=mean, gain=math.exp(mean))
    assert 1e15 < verdict["score"]["gain"] < LARGEST
    assert check_record(verdict) == []
    # A tiny gain is as acceptable as a huge one.
    verdict["score"]["energy"].update(baseline=SMALLEST, candidate=LARGEST, log_ratio=0.0)
    verdict["score"]["energy"]["log_ratio"] = log_ratio(SMALLEST, LARGEST)
    mean = (log_ratio(SMALLEST, LARGEST) + verdict["score"]["performance"]["log_ratio"]) / 3
    verdict["score"].update(log_gain=mean, gain=math.exp(mean))
    assert 0 < verdict["score"]["gain"] < 1e-100
    assert check_record(verdict) == []


def test_08_a_gain_no_double_can_hold_is_reported_not_raised(example):
    verdict = example("verdict-ranked-l1")
    ratio = log_ratio(LARGEST, SMALLEST)
    for name in ("energy", "performance", "area"):
        verdict["score"][name].update(baseline=LARGEST, candidate=SMALLEST, log_ratio=ratio)
    verdict["score"]["log_gain"] = ratio
    assert found(verdict) == {("semantic.score_out_of_range", "/score/gain")}
    for name in ("energy", "performance", "area"):
        verdict["score"][name].update(baseline=SMALLEST, candidate=LARGEST, log_ratio=-ratio)
    verdict["score"].update(log_gain=-ratio)
    assert found(verdict) == {("semantic.score_out_of_range", "/score/gain")}


def test_08_validation_never_raises_on_extreme_numbers_anywhere():
    """Put an extreme in every numeric position of every example, one at a time."""
    rng = random.Random(15)
    extremes = [0, -1, 0.5, SMALLEST, -SMALLEST, LARGEST, -LARGEST, MAX_SAFE_INTEGER, 1e-300, 2.0]

    def numbers(node, trail=()):
        if isinstance(node, bool):
            return
        if isinstance(node, int | float):
            yield trail
        elif isinstance(node, dict):
            for key, child in node.items():
                yield from numbers(child, (*trail, key))
        elif isinstance(node, list):
            for index, child in enumerate(node):
                yield from numbers(child, (*trail, index))

    tried = 0
    for path in sorted(VALID.glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        for trail in numbers(record):
            for value in rng.sample(extremes, 4):
                changed = copy.deepcopy(record)
                target = changed
                for part in trail[:-1]:
                    target = target[part]
                target[trail[-1]] = value
                check_record(changed)
                if changed["schema"] == "pilot.verdict/v1":
                    qualify_verdict(changed, load_valid("campaign"))
                tried += 1
    assert tried > 500


# == 09. Sequence numbers written as integral floats ==========================


def as_float(event):
    return seal({**event, "sequence": float(event["sequence"])})


def test_09_the_digest_does_not_depend_on_how_a_sequence_is_spelled(example):
    event = example("ledger-event-1")
    assert as_float(event)["digest"] == event["digest"]
    assert check_record(as_float(event)) == []


def test_09_a_chain_verifies_however_its_sequence_numbers_are_spelled(example):
    events = [example(f"ledger-event-{index}") for index in range(3)]
    floats = [as_float(event) for event in events]
    mixed = [events[0], floats[1], events[2]]
    for chain in (floats, mixed):
        assert all(check_record(event) == [] for event in chain)
        assert verify_chain(chain) is None
        assert verify_chain(chain, first_sequence=0) is None
        assert verify_chain(chain, first_sequence=0.0) is None
    segment = floats[1:]
    assert verify_chain(segment, start_prev=events[0]["digest"], first_sequence=1) is None
    fault = verify_chain([floats[0], floats[2]])
    assert (fault.reason, fault.sequence) == ("sequence", 2), "a gap is still a gap"
    assert isinstance(fault.sequence, int)


@pytest.mark.parametrize("sequence", [1.5, -1, -1.0, True, "1", None, 2.0**60, float("nan")])
def test_09_both_interfaces_refuse_what_is_not_a_sequence_number(example, sequence):
    event = {**example("ledger-event-1"), "sequence": sequence}
    assert check_record(event), "the schema refuses it"
    fault = verify_chain([example("ledger-event-0"), event])
    assert fault is not None and fault.reason == "sequence", "and so does the chain"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(2, 2), (2.0, 2), (-3.0, -3), (0, 0), (-0.0, 0), (2.5, None), (True, None), ("2", None),
     (None, None), (2**53, None), (2.0**53, None), (float("inf"), None), (float("nan"), None),
     (MAX_SAFE_INTEGER, MAX_SAFE_INTEGER), (float(2**52), 2**52)],
)  # fmt: skip
def test_09_integral_reads_the_integer_a_number_stands_for(value, expected):
    assert integral(value) == expected
    assert expected is None or type(integral(value)) is int


def test_09_bundle_bounds_accept_the_same_spellings(example):
    bundle = example("bundle")
    bundle["ledger"].update(first_sequence=0.0, last_sequence=2.0, count=3.0)
    bundle["candidate"]["lineage"] = [1.0, 2]
    bundle["inventory"] = inventory_digest(bundle)
    assert bundle["inventory"] == load_valid("bundle")["inventory"]
    assert check_record(bundle) == []
    assert anchor_mismatch(bundle, load_valid("review-record")) == []


# == 10. Profiles could omit what reproduces a result =========================


def test_10_the_harness_interpreter_is_always_recorded(example):
    execution = example("execution-declared")
    execution["runtimes"] = {}
    assert found(execution) == {("required", "/runtimes")}
    manifest = example("campaign")
    del manifest["execution"]["runtimes"]["python"]
    assert found(manifest) == {("required", "/execution/runtimes")}


def test_10_a_campaign_states_at_least_one_reporting_resolution(example):
    manifest = example("campaign")
    manifest["measurement"]["resolution"] = {}
    assert found(manifest) == {("minProperties", "/measurement/resolution")}


MODEL_MEMBERS = ["provider", "revision", "endpoint", "sampling", "constrained_sampling"]


@pytest.mark.parametrize("member", MODEL_MEMBERS)
def test_10_a_model_backed_policy_pins_every_model_setting(example, member):
    manifest = example("campaign-model-backed")
    del manifest["policy"]["model"][member]
    assert ("required", "/policy/model") in found(manifest)


def test_10_a_model_backed_policy_pins_its_adapter_prompt_and_sampling(example):
    for member in ("adapter", "prompt"):
        manifest = example("campaign-model-backed")
        del manifest["policy"][member]
        assert found(manifest) == {("dependentRequired", "/policy")}
    manifest = example("campaign-model-backed")
    manifest["policy"]["model"]["sampling"] = {}
    assert found(manifest) == {("minProperties", "/policy/model/sampling")}
    assert example("campaign-model-backed")["policy"]["model"]["sampling"]["top_p"] is None


def test_10_network_permissions_are_complete_in_both_directions(example):
    manifest = example("campaign-model-backed")
    manifest["permissions"]["endpoints"] = []
    assert ("minItems", "/permissions/endpoints") in found(manifest)
    manifest["permissions"] = {"network": "broker"}
    assert ("required", "/permissions") in found(manifest)
    manifest = example("campaign-model-backed")
    manifest["permissions"]["endpoints"] = ["https://elsewhere.example/v1"]
    assert found(manifest) == {("semantic.endpoint_not_approved", "/policy/model/endpoint")}
    offline = example("campaign")
    offline["permissions"]["endpoints"] = ["https://broker.example/v1/messages"]
    assert found(offline) == {("not", "/permissions")}, "no endpoints without a broker"


def test_10_grading_scopes_are_a_closed_vocabulary(example):
    manifest = example("campaign")
    manifest["measurement"]["verification_scope"] = ["development", "anything"]
    assert found(manifest) == {("enum", "/measurement/verification_scope/1")}


# == 11. The redaction reference made a cycle =================================


def test_11_a_bundle_index_no_longer_cites_a_redaction_record(example):
    assert "redaction" not in load_schema("pilot.bundle/v1")["properties"]
    bundle = example("bundle-restricted")
    bundle["redaction"] = digest(example("redaction"))
    bundle["inventory"] = inventory_digest(bundle)
    assert found(bundle) == {("additionalProperties", "")}


def test_11_the_detached_record_binds_two_final_inventories(example):
    original, restricted = example("bundle"), example("bundle-restricted")
    redaction = example("redaction")
    assert check_record(restricted) == [] and check_record(redaction) == []
    assert redaction["original_inventory"] == inventory_digest(original)
    assert redaction["redacted_inventory"] == inventory_digest(restricted)
    assert redaction_mismatch(redaction, original, restricted) == []
    # Neither index depends on the record, so writing it changes neither inventory.
    assert digest(redaction) not in json.dumps([original, restricted])


def test_11_the_review_record_of_the_export_anchors_the_redaction(example):
    restricted, review = example("bundle-restricted"), example("review-record-restricted")
    assert check_record(review) == []
    assert review["redaction"] == digest(example("redaction"))
    assert anchor_mismatch(restricted, review) == []
    assert "redaction" not in example("review-record")
    assert anchor_mismatch(restricted, example("review-record")) == ["/manifest", "/inventory"]


def test_11_a_redaction_record_that_does_not_fit_is_reported(example):
    original, restricted = example("bundle"), example("bundle-restricted")
    redaction = example("redaction")
    assert redaction_mismatch(redaction, restricted, original) == [
        "/original_inventory",
        "/redacted_inventory",
        "/entries/0",
    ]
    unredacted = copy.deepcopy(original)
    unredacted["created"] = restricted["created"]
    claimed = {**redaction, "redacted_inventory": inventory_digest(unredacted)}
    assert redaction_mismatch(claimed, original, unredacted) == ["/entries/0"], (
        "the layout it says was removed is still included"
    )
    stranger = copy.deepcopy(redaction)
    stranger["entries"][0]["digest"] = "sha256:" + "ab" * 32
    assert redaction_mismatch(stranger, original, restricted) == ["/entries/0"]
    assert redaction_mismatch({**redaction, "campaign": "demo-02"}, original, restricted) == [
        "/campaign"
    ]


# == 12. The example bundle omitted the evidence its verdict cites ============


def test_12_the_bundle_lists_everything_its_verdict_cites(example):
    bundle, verdict = example("bundle"), example("verdict-ranked-l1")
    cited = cited_digests(verdict)
    assert len(cited) == 3 + 6, "three graded artifacts and one report per check"
    assert len({item for _, item in cited}) == 9
    assert bundle_gaps(bundle, verdict) == []
    assert bundle_gaps(example("bundle-restricted"), verdict) == [], "withheld is still listed"


def test_12_an_uncited_object_is_a_gap_at_the_place_that_cites_it(example):
    verdict = example("verdict-ranked-l1")
    for where, item in cited_digests(verdict):
        bundle = example("bundle")
        bundle["artifacts"] = [a for a in bundle["artifacts"] if a["digest"] != item]
        assert bundle_gaps(bundle, verdict) == [where]


def test_12_the_bundle_of_the_reviewed_commit_would_have_failed(example):
    bundle, verdict = example("bundle"), example("verdict-ranked-l1")
    bundle["artifacts"] = [a for a in bundle["artifacts"] if a["role"] != "report"]
    assert bundle_gaps(bundle, verdict) == [f"/checks/{index}/evidence/0" for index in range(6)]


def test_12_a_verdict_the_bundle_does_not_carry_is_a_gap(example):
    assert "" in bundle_gaps(example("bundle"), example("verdict-screening-l0"))


# == 13. Invalid JSON Pointer escapes =========================================

GOOD_POINTERS = ["", "/", "/a", "/a/b", "/a~0b", "/a~1b", "/~0~1", "/0/1", "/a//b", "/ ", "/%~0"]
BAD_POINTERS = ["/~", "/~2", "/a~", "/a~b", "/~01~", "a", "a/b", "~0", "/a/~x/b", "/" + "a" * 256]


@pytest.mark.parametrize("text", GOOD_POINTERS)
def test_13_rfc_6901_pointers_are_accepted(example, text):
    correction = example("correction")
    correction["pointer"] = text
    assert check_record(correction) == []
    if text:
        redaction = example("redaction")
        redaction["entries"][1]["pointer"] = text
        assert check_record(redaction) == []


@pytest.mark.parametrize("text", BAD_POINTERS)
def test_13_invalid_pointers_are_refused_by_both_contracts(example, text):
    correction = example("correction")
    correction["pointer"] = text
    assert ("/pointer") in {pointer for _, pointer in found(correction)}
    redaction = example("redaction")
    redaction["entries"][1]["pointer"] = text
    assert "/entries/1/pointer" in {pointer for _, pointer in found(redaction)}


def test_13_a_redaction_never_points_at_the_whole_record(example):
    redaction = example("redaction")
    redaction["entries"][1]["pointer"] = ""
    assert found(redaction) == {("minLength", "/entries/1/pointer")}


def test_13_one_shared_definition_and_the_pointers_we_emit_satisfy_it():
    import re

    common = json.loads((ROOT / "schemas/v1/common.schema.json").read_text())
    pattern = re.compile(common["$defs"]["pointer"]["pattern"])
    used = json.dumps([load_schema("pilot.correction/v1"), load_schema("pilot.redaction/v1")])
    assert used.count("common#/$defs/pointer") == 2
    for path in [(), ("a",), ("a/b", "c~d", 0), ("~", "/", "~1", "~0")]:
        assert pattern.fullmatch(pointer(path)), path


# == Schema revision tracking =================================================


def test_the_schema_set_is_the_recorded_revision():
    assert contract_registry.revision_fault() is None, (
        "a schema changed: add an entry to schemas/v1/revision.json with the digest "
        "printed by 'pilot schemas --revision'"
    )
    identity = contract_registry.contract_identity()
    assert identity["revision"] == contract_registry.contract_revision() >= 2
    assert load_valid("bundle")["contracts"] == identity


def test_a_schema_edit_without_a_new_revision_is_caught(tmp_path, monkeypatch, capsys):
    copy_root = tmp_path / "schemas"
    shutil.copytree(ROOT / "schemas" / "v1", copy_root / "v1")
    monkeypatch.setenv(contract_registry.SCHEMA_DIR_ENV, str(copy_root))
    contract_registry._revisions.cache_clear()
    try:
        assert contract_registry.revision_fault() is None
        before = contract_registry.contract_digest()
        path = copy_root / "v1" / "close.schema.json"
        path.write_text(path.read_text().replace('"completed"', '"completed", "paused"'))
        assert contract_registry.contract_digest() != before
        assert "changed since the last recorded revision" in contract_registry.revision_fault()
        assert main(["schemas", "--revision"]) == EXIT_INVALID
        assert "out of date" in capsys.readouterr().err
    finally:
        contract_registry._revisions.cache_clear()


def test_the_revision_history_is_numbered_and_the_first_entry_is_the_reviewed_commit():
    record = json.loads((ROOT / "schemas/v1/revision.json").read_text())
    assert record["status"] == "provisional"
    assert [entry["revision"] for entry in record["history"]] == list(
        range(1, record["revision"] + 1)
    )
    assert record["history"][0]["digest"] == (
        "sha256:5f123fa05fc3088b78f4624367af6714204e134d4af332481bf8f0e5678206f2"
    )


def test_schemas_command_reports_the_revision(capsys):
    assert main(["schemas", "--revision"]) == EXIT_OK
    out = capsys.readouterr().out
    assert out.startswith(f"v1 revision {contract_registry.contract_revision()} (provisional) ")
    assert contract_registry.contract_digest() in out
