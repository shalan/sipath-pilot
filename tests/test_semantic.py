# SPDX-License-Identifier: Apache-2.0
"""Cross-field rules, exercised beyond the shipped examples."""

from __future__ import annotations

import math

import pytest

from pilot.contracts import check_record


def codes(record):
    return sorted({issue.code for issue in check_record(record)})


# --- verdict: independence levels and eligibility (plan sections 5 and 15) ---


def test_section_15_example_scores_1_0172(example):
    """10 ns period, 0.50 ns of slack against none, equal energy and area."""
    score = example("verdict-ranked-l1")["score"]
    assert score["performance"]["baseline"] == 10.0
    assert score["performance"]["candidate"] == 9.5
    assert round(score["gain"], 4) == 1.0172
    assert math.isclose(score["log_gain"], math.log(10 / 9.5) / 3)


def test_aggregate_level_is_the_lowest_required_level(example):
    verdict = example("verdict-ranked-l1")
    verdict["checks"][1]["achieved"] = "L2"
    assert check_record(verdict) == []
    verdict["checks"][2]["achieved"] = "L0"
    assert "semantic.level_mismatch" in codes(verdict)


def test_optional_check_does_not_lower_the_level(example):
    verdict = example("verdict-ranked-l1")
    optional = next(check for check in verdict["checks"] if not check["required"])
    optional.update(achieved="L0", status="fail")
    assert check_record(verdict) == []


@pytest.mark.parametrize("status", ["fail", "inconclusive"])
def test_required_check_that_did_not_pass_blocks_eligibility(example, status):
    verdict = example("verdict-ranked-l1")
    verdict["checks"][0]["status"] = status
    found = codes(verdict)
    assert "semantic.eligible_with_open_check" in found
    verdict["eligible"] = False
    verdict["score"] = None
    assert check_record(verdict) == []


def test_missing_required_check_blocks_eligibility_and_level(example):
    verdict = example("verdict-ranked-l1")
    verdict["checks"][3].update(status="missing", achieved=None, evidence=[])
    found = codes(verdict)
    assert "semantic.eligible_with_open_check" in found
    assert "semantic.level_mismatch" in found
    verdict.update(eligible=False, score=None, level=None)
    assert check_record(verdict) == []


def test_pass_below_the_requested_level_is_not_enough(example):
    verdict = example("verdict-ranked-l1")
    for check in verdict["checks"]:
        check["achieved"] = "L0"
    verdict["level"] = "L0"
    found = codes(verdict)
    assert "semantic.eligible_with_open_check" in found
    assert "semantic.score_below_l1" in found


def test_exclusion_cannot_be_promoted_to_a_pass(example):
    verdict = example("verdict-excluded-scope")
    assert check_record(verdict) == []
    verdict["eligible"] = True
    assert "semantic.eligible_with_open_check" in codes(verdict)


def test_exclusion_must_name_a_check(example):
    verdict = example("verdict-excluded-scope")
    verdict["exclusions"].append({"check": "ir_drop", "reason": "Not in this scope."})
    assert "semantic.exclusion_unknown_check" in codes(verdict)


def test_ineligible_candidate_has_no_score(example):
    verdict = example("verdict-ranked-l1")
    verdict["eligible"] = False
    assert codes(verdict) == ["semantic.score_without_eligibility"]


@pytest.mark.parametrize(
    ("status", "achieved"),
    [("pass", None), ("fail", None), ("missing", "L1"), ("excluded", "L1")],
)
def test_achieved_level_matches_whether_the_check_ran(example, status, achieved):
    verdict = example("verdict-failed-check")
    verdict["checks"][5].update(status=status, achieved=achieved)
    assert "semantic.achieved_inconsistent" in codes(verdict)


@pytest.mark.parametrize(
    ("member", "value"),
    [
        (("energy", "log_ratio"), 0.01),
        (("performance", "log_ratio"), 0.0),
        (("log_gain",), 0.05),
        (("gain",), 1.0),
    ],
)
def test_score_terms_must_agree_with_their_costs(example, member, value):
    verdict = example("verdict-ranked-l1")
    target = verdict["score"]
    for key in member[:-1]:
        target = target[key]
    target[member[-1]] = value
    assert "semantic.score_arithmetic" in codes(verdict)


def test_duplicate_check_names_are_refused(example):
    verdict = example("verdict-ranked-l1")
    verdict["checks"][1]["name"] = verdict["checks"][0]["name"]
    assert "semantic.duplicate_name" in codes(verdict)


# --- campaign manifest ---


def test_example_campaign_is_coherent(example):
    assert check_record(example("campaign")) == []


@pytest.mark.parametrize(
    ("path", "value", "code"),
    [
        (("task", "platform"), "another-platform", "semantic.platform_mismatch"),
        (("task", "execution_profile"), "another-host", "semantic.execution_mismatch"),
        (("measurement", "timeouts", "step_seconds"), 99999, "semantic.timeout_order"),
        (("task", "budgets", "max_promotions"), 7, "semantic.budget_order"),
        (("task", "budgets", "max_turns"), 5, "semantic.budget_order"),
    ],
)
def test_campaign_cross_references(example, path, value, code):
    manifest = example("campaign")
    target = manifest
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert code in codes(manifest)


def test_duplicate_names_in_a_campaign(example):
    manifest = example("campaign")
    manifest["platform"]["corners"].append(dict(manifest["platform"]["corners"][0]))
    manifest["task"]["checks"].append(dict(manifest["task"]["checks"][0]))
    manifest["task"]["constraints"]["clocks"].append(
        dict(manifest["task"]["constraints"]["clocks"][0])
    )
    manifest["execution"]["images"].append(dict(manifest["execution"]["images"][0]))
    issues = [i for i in check_record(manifest) if i.code == "semantic.duplicate_name"]
    assert {issue.pointer for issue in issues} == {
        "/platform/corners/1",
        "/task/checks/6",
        "/task/constraints/clocks/1",
        "/execution/images/1",
    }


def test_model_backed_policy_needs_a_brokered_endpoint(example):
    manifest = example("campaign")
    manifest["policy"]["model"] = {
        "provider": "example-provider",
        "revision": "example-model-1",
        "constrained_sampling": {"available": True, "requested": False},
    }
    assert codes(manifest) == ["semantic.model_without_network"]
    manifest["permissions"] = {"network": "broker", "endpoints": ["https://models.example"]}
    assert check_record(manifest) == []


def test_integer_knob_needs_whole_bounds(example):
    platform = example("platform")
    platform["knobs"].append({"name": "cts.fanout", "type": "integer", "min": 2.5, "max": 8})
    assert codes(platform) == ["semantic.knob_bounds"]


def test_emulated_execution_is_valid_when_flagged(example):
    execution = example("execution-declared")
    execution.update(container_arch="x86_64", emulated=True)
    assert check_record(execution) == []


# --- results, observations, bundles ---


def test_observation_knob_rules(example):
    observation = example("observation")
    observation["legal_actions"]["knobs"].append(dict(observation["legal_actions"]["knobs"][0]))
    assert codes(observation) == ["semantic.duplicate_name"]


@pytest.mark.parametrize("field", ["started", "finished"])
def test_result_timestamps_are_real_times(example, field):
    result = example("result-improved")
    result[field] = "2027-13-01T00:00:00Z"
    assert "semantic.invalid_timestamp" in codes(result)


def test_bundle_count_and_paths(example):
    from pilot.contracts.evidence import inventory_digest

    bundle = example("bundle")
    bundle["ledger"]["count"] = 2
    bundle["inventory"] = inventory_digest(bundle)
    assert codes(bundle) == ["semantic.ledger_count"]

    bundle = example("bundle")
    bundle["artifacts"][1]["path"] = bundle["artifacts"][0]["path"]
    bundle["inventory"] = inventory_digest(bundle)
    assert codes(bundle) == ["semantic.duplicate_path"]


def test_segment_bundle_may_start_mid_ledger(example):
    from pilot.contracts.evidence import inventory_digest

    bundle = example("bundle")
    events = [example(f"ledger-event-{index}") for index in range(3)]
    bundle["ledger"].update(
        interval="segment", first_sequence=1, count=2, start_prev=events[0]["digest"]
    )
    bundle["inventory"] = inventory_digest(bundle)
    assert check_record(bundle) == []
