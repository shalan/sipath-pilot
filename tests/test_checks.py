# SPDX-License-Identifier: Apache-2.0
"""Whether a well-formed proposal is allowed, and how a candidate is graded."""

from __future__ import annotations

import math

import pytest

from pilot.canonical import digest
from pilot.contracts import check_record
from pilot.controller.budget import Budget
from pilot.controller.checks import Refusal, check_proposal, value_allowed
from pilot.controller.grade import log_gain, qualifies, visible_grade

AMPLE = Budget({"max_turns": 24, "max_proposals": 6, "max_promotions": 2})


def refuse(proposal, observation, operations=None, budget=AMPLE):
    assert check_record(proposal, "pilot.proposal/v1") == [], "the probe must be well formed"
    return check_proposal(proposal, digest(proposal), observation, operations or {}, budget)


def test_the_plan_example_is_allowed(example):
    assert refuse(example("proposal-variant"), example("observation")) is None
    for name in ("proposal-read", "proposal-stop", "proposal-abstain"):
        proposal = example(name)
        proposal["request"] = "req-07"
        assert refuse(proposal, example("observation")) is None, name


@pytest.mark.parametrize(
    ("path", "value", "code", "pointer"),
    [
        ("campaign", "another", "policy.unknown_request", "/campaign"),
        ("request", "req-06", "policy.unknown_request", "/request"),
        ("role", "routing", "policy.role_mismatch", "/role"),
        ("parent/attempt", "place.9", "policy.stale_parent", "/parent"),
        ("parent/graph", "g-41", "policy.stale_parent", "/parent"),
        ("action/value", 0.95, "policy.value_out_of_bounds", "/action/value"),
        ("action/value", "dense", "policy.value_out_of_bounds", "/action/value"),
        ("action/value", True, "policy.value_out_of_bounds", "/action/value"),
        ("action/knob", "synth.strategy", "policy.knob_not_allowed", "/action/knob"),
        ("action/knob", "sdc.clock_period", "policy.constraint_change", "/action/knob"),
        ("action/knob", "checks.drc", "policy.constraint_change", "/action/knob"),
        ("action/knob", "budgets.max_turns", "policy.constraint_change", "/action/knob"),
        ("evidence", ["grader/private/sdc"], "policy.path_not_allowed", "/evidence/0"),
    ],
)
def test_each_forbidden_proposal_is_refused_at_its_boundary(example, path, value, code, pointer):
    proposal = example("proposal-variant")
    node = proposal
    *parents, last = path.split("/")
    for part in parents:
        node = node[part]
    node[last] = value
    assert refuse(proposal, example("observation")) == Refusal(code, pointer)


def test_a_read_outside_the_permitted_reports_is_refused(example):
    proposal = example("proposal-read")
    proposal["request"] = "req-07"
    proposal["action"]["target"] = "grader/held_out/trace"
    assert refuse(proposal, example("observation")) == Refusal(
        "policy.path_not_allowed", "/action/target"
    )


def test_an_action_the_observation_does_not_list_is_refused(example):
    observation = example("observation")
    observation["legal_actions"]["kinds"] = ["stop", "abstain"]
    assert refuse(example("proposal-variant"), observation) == Refusal(
        "policy.action_not_legal", "/action/kind"
    )


def test_a_reused_key_with_changed_content_is_refused_first(example):
    proposal = example("proposal-variant")
    operations = {proposal["idempotency_key"]: {"proposal": digest({"other": 1})}}
    proposal["request"] = "req-99"  # also wrong, but the key conflict is the first boundary
    assert refuse(proposal, example("observation"), operations) == Refusal(
        "policy.key_reuse_conflict", "/idempotency_key"
    )


def test_a_variant_the_budget_cannot_cover_is_refused(example):
    spent = Budget({"max_turns": 24, "max_proposals": 6, "max_promotions": 2}, {"promotions": 2})
    assert refuse(example("proposal-variant"), example("observation"), budget=spent) == Refusal(
        "policy.budget_exceeded", "/action"
    )
    stop = example("proposal-stop")
    stop["request"] = "req-07"
    assert refuse(stop, example("observation"), budget=spent) is None


@pytest.mark.parametrize(
    ("knob", "value", "allowed"),
    [
        ({"type": "number", "min": 0.3, "max": 0.9}, 0.3, True),
        ({"type": "number", "min": 0.3, "max": 0.9}, 0.9, True),
        ({"type": "number", "min": 0.3, "max": 0.9}, 0.2999, False),
        ({"type": "number", "min": 0, "max": 4}, 2, True),
        ({"type": "integer", "min": 1, "max": 4}, 2, True),
        ({"type": "integer", "min": 1, "max": 4}, 2.0, True),
        ({"type": "integer", "min": 1, "max": 4}, 2.5, False),
        ({"type": "integer", "min": 1, "max": 4}, 5, False),
        ({"type": "boolean"}, True, True),
        ({"type": "boolean"}, 1, False),
        ({"type": "number", "min": 0, "max": 1}, True, False),
        ({"type": "choice", "values": ["area", "delay"]}, "area", True),
        ({"type": "choice", "values": ["area", "delay"]}, "power", False),
        ({"type": "choice", "values": [1, 2]}, 1, True),
        ({"type": "choice", "values": [1, 2]}, True, False),
        ({"type": "choice", "values": [1, 2]}, "1", False),
    ],
)
def test_value_allowed(knob, value, allowed):
    assert value_allowed({"name": "k", **knob}, value) is allowed


# -- visible grade ---------------------------------------------------------

TASK = {
    "checks": [
        {"name": "sta.setup", "required": True, "min_level": "L1"},
        {"name": "drc", "required": True, "min_level": "L1"},
        {"name": "antenna", "required": False, "min_level": "L0"},
    ]
}
OBJECTIVE = {
    "costs": [
        {"metric": "effective_period", "unit": "ns"},
        {"metric": "cell_area", "unit": "um^2"},
    ],
    "tolerance": 0.002,
}


def report(period=10.0, area=1000.0, **status):
    checks = {"sta.setup": "pass", "drc": "pass", "antenna": "pass", **status}
    return {
        "checks": [{"name": name, "status": value} for name, value in checks.items() if value],
        "measurements": [
            {"name": "effective_period", "value": period, "unit": "ns"},
            {"name": "cell_area", "value": area, "unit": "um^2"},
        ],
    }


def test_log_gain_is_the_mean_log_ratio_of_the_declared_costs():
    assert log_gain(OBJECTIVE, report(), report(period=9.5)) == pytest.approx(
        math.log(10 / 9.5) / 2
    )
    single = {"costs": [{"metric": "effective_period", "unit": "ns"}], "tolerance": 0}
    # Plan section 15: 0.50 ns of slack at 10 ns is a gain of 1.0172 on that term.
    assert math.exp(log_gain(single, report(), report(period=9.5)) / 3) == pytest.approx(
        1.0172, abs=5e-5
    )


def test_a_gain_must_clear_the_tolerance_in_either_direction():
    assert visible_grade(TASK, OBJECTIVE, report(), report(period=9.5)).outcome == "improved"
    assert visible_grade(TASK, OBJECTIVE, report(), report(period=10.5)).outcome == "regressed"
    inside = visible_grade(TASK, OBJECTIVE, report(), report(period=9.99))
    assert inside.outcome == "neutral" and 0 < inside.log_gain < 0.002
    assert visible_grade(TASK, OBJECTIVE, report(), report()).log_gain == 0


def test_a_failed_or_missing_required_check_blocks_any_gain():
    for status in ("fail", "inconclusive", None):
        grade = visible_grade(TASK, OBJECTIVE, report(), report(period=5.0, drc=status))
        assert (grade.outcome, grade.log_gain, grade.failed_checks) == (
            "check_failed",
            None,
            ("drc",),
        )
    optional = visible_grade(TASK, OBJECTIVE, report(), report(period=9.5, antenna="fail"))
    assert optional.outcome == "improved"


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf"), True, "10"])
def test_a_cost_that_cannot_be_ranked_blocks_the_candidate(bad):
    grade = visible_grade(TASK, OBJECTIVE, report(), report(area=bad))
    assert grade.outcome == "check_failed" and grade.failed_checks == ("objective.cell_area",)
    assert qualifies(TASK, OBJECTIVE, report(area=bad)) == ("objective.cell_area",)


def test_a_cost_reported_twice_or_not_at_all_cannot_be_ranked():
    twice = report()
    twice["measurements"].append({"name": "cell_area", "value": 900.0, "unit": "um^2"})
    missing = report()
    del missing["measurements"][1]
    for candidate in (twice, missing):
        assert visible_grade(TASK, OBJECTIVE, report(), candidate).outcome == "check_failed"
