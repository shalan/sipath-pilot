# SPDX-License-Identifier: Apache-2.0
"""The mapping between a campaign's terms and SiPath's, with no tool involved."""

from __future__ import annotations

import pytest

from pilot.workers.sipath import flow

FLOW = ["synth", "floorplan", "place", "cts", "route", "signoff"]


def attempt(step: str, parent: str | None = None, **rest):
    return {"id": f"{step}.0", "step": step, "parent": parent, "status": "selected", **rest}


def chain(**metrics) -> list[dict]:
    out, parent = [], None
    for step in FLOW:
        out.append(attempt(step, parent, metrics=metrics.get(step, {}), seconds=1.5))
        parent = f"{step}.0"
    return out


@pytest.mark.parametrize("name", ["density", ".density", "place.", "place.a.b", "1x.y", "a b.c"])
def test_a_knob_names_a_step_and_a_parameter(name):
    with pytest.raises(flow.PlanError):
        flow.split_knob(name)
    assert flow.split_knob("place.density") == ("place", "density")


def test_knobs_and_seed_become_step_parameters():
    config = {"place.density": 0.6, "cts.max_slew": 0.2, "place.timing_driven": False}
    assert flow.step_parameters(config, 7, ["place.seed"]) == {
        "cts": {"max_slew": 0.2},
        "place": {"density": 0.6, "timing_driven": False, "seed": 7},
    }
    assert flow.step_parameters({}, 7, []) == {}
    with pytest.raises(flow.PlanError, match="campaign seed"):
        flow.step_parameters({"place.seed": 3}, 7, ["place.seed"])


def test_an_integer_knob_fits_a_number_parameter_and_not_the_reverse():
    schemas = {"place": {"properties": {"n": {"type": "number"}, "i": {"type": "integer"}}}}
    fits = [{"name": "place.n", "type": "integer", "min": 0, "max": 3}]
    assert flow.knob_problems(fits, [], schemas, FLOW) == []
    wider = [{"name": "place.i", "type": "number", "min": 0, "max": 3}]
    assert "declares number" in flow.knob_problems(wider, [], schemas, FLOW)[0]
    # A profile may be narrower than SiPath: no bounds on SiPath's side is no problem.
    assert flow.knob_problems(fits, ["place.i"], schemas, FLOW) == []


def test_the_chain_follows_parents_from_the_head():
    attempts = [
        attempt("synth"),
        {"id": "place.0", "step": "place", "parent": "synth.0", "status": "failed"},
        {"id": "place.1", "step": "place", "parent": "synth.0", "status": "selected"},
        {"id": "cts.0", "step": "cts", "parent": "place.1", "status": "selected"},
    ]
    assert [a["id"] for a in flow.selected_chain(attempts, "cts.0")] == [
        "synth.0",
        "place.1",
        "cts.0",
    ]
    assert flow.selected_chain(attempts, None) == []
    assert flow.selected_chain(attempts, "missing.0") == []
    loop = [{"id": "a", "parent": "b"}, {"id": "b", "parent": "a"}]
    assert len(flow.selected_chain(loop, "a")) == 2  # a cycle ends; it does not hang


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (["synth", "floorplan"], False),
        (["synth", "floorplan", "place"], False),
        (["synth", "floorplan", "place", "cts"], True),
    ],
)
def test_promotion_is_any_attempt_past_placement(steps, expected):
    attempts = [attempt(step) for step in steps]
    assert flow.promoted(attempts, FLOW) is expected
    assert flow.promoted(attempts, ["synth", "route"]) is False  # no placement step at all


def test_a_failed_attempt_past_placement_still_counts_as_promotion():
    attempts = [attempt("place"), {"id": "cts.0", "step": "cts", "status": "failed"}]
    assert flow.promoted(attempts, FLOW) is True


def test_only_passed_and_failed_are_verdicts():
    stated = {"drc": "passed", "lvs": "failed", "harness": "skipped", "xor": "omitted", "x y": 1}
    found = flow.checks({"checks": stated}, True, None)
    assert found == [
        {"name": "flow", "status": "pass"},
        {"name": "drc", "status": "pass"},
        {"name": "harness", "status": "inconclusive"},
        {"name": "lvs", "status": "fail"},
        {"name": "xor", "status": "inconclusive"},
    ]


def test_sipath_cannot_state_the_workers_own_checks():
    stated = {"flow": "passed", "applied": "passed", "activity_coverage": "passed"}
    found = flow.checks({"checks": stated}, False, False, False)
    assert found == [
        {"name": "flow", "status": "fail"},
        {"name": "applied", "status": "fail"},
        {"name": "activity_coverage", "status": "fail"},
    ]


def test_timing_is_taken_from_signoff_when_signoff_ran():
    measured = flow.measurements(
        chain(
            synth={"synth_period_ns": 8.0},
            place={"wns_ss": 1.0, "whs_ss": 0.5},
            signoff={"sta_wns_ss": 2.5, "sta_whs_ss": 0.25, "cell_area_um2": 100.0},
        ),
        "func",
        None,
        None,
    )
    by_name = {m["name"]: m for m in measured}
    assert by_name["setup_slack"] == {
        "name": "setup_slack",
        "value": 2.5,
        "unit": "ns",
        "corner": "ss",
        "mode": "func",
    }
    assert by_name["hold_slack"]["value"] == 0.25
    assert by_name["effective_period"]["value"] == 5.5
    assert by_name["clock_period"] == {
        "name": "clock_period",
        "value": 8.0,
        "unit": "ns",
        "mode": "func",
    }
    assert by_name["cell_area"] == {"name": "cell_area", "value": 100.0, "unit": "um^2"}
    assert by_name["tool_seconds"]["value"] == 1.5 * len(FLOW)


def test_without_signoff_timing_the_last_timed_step_is_used():
    measured = flow.measurements(
        chain(synth={"synth_period_ns": 8.0}, place={"wns_ss": 1.0}, cts={"wns_ss": 0.75}),
        None,
        None,
        None,
    )
    by_name = {m["name"]: m for m in measured}
    assert by_name["setup_slack"] == {
        "name": "setup_slack",
        "value": 0.75,
        "unit": "ns",
        "corner": "ss",
    }


def test_a_value_that_is_not_a_finite_number_is_not_a_measurement():
    measured = flow.measurements(
        chain(
            synth={"synth_period_ns": "ten"},
            signoff={"sta_wns_ss": float("nan"), "cell_area_um2": True, "hpwl_um": None},
        ),
        None,
        None,
        None,
    )
    assert {m["name"] for m in measured} == {"tool_seconds"}


def test_default_activity_power_is_not_workload_power():
    measured = flow.measurements(chain(route={"power_total_w_tt": 4e-4}), None, "wl", "tt")
    assert [m for m in measured if m["name"].startswith("power")] == [
        {"name": "power_default_activity", "value": 4e-4, "unit": "W", "corner": "tt"}
    ]
    assert flow.coverage_ok(chain(route={"power_total_w_tt": 4e-4}), 1.0) is None


@pytest.mark.parametrize(
    ("metrics", "expected"),
    [
        ({"power_activity_total_w": 1e-4, "power_activity_coverage": 1.0}, True),
        ({"power_activity_total_w": 1e-4, "power_activity_coverage": 0.99}, False),
        ({"power_activity_total_w": 1e-4}, False),  # a profile that states no coverage
        ({"power_activity_coverage": "all"}, False),
    ],
)
def test_coverage_is_required_of_a_power_profile(metrics, expected):
    assert flow.coverage_ok(chain(route=metrics), 1.0) is expected


def test_parameters_are_compared_with_what_was_recorded_and_used():
    ran = [attempt("place", params={"density": 0.6, "seed": 1}, metrics={"placement_density": 0.6})]
    asked = {"place": {"density": 0.6, "seed": 1}}
    assert flow.applied_problems(ran, asked) == []
    assert flow.applied_problems(ran, {"place": {"density": 0.5, "seed": 1}}) == [
        "place.density: asked 0.5, recorded 0.6"
    ]
    assert flow.applied_problems(ran, {"place": {"density": 0.6, "seed": 1, "extra": True}}) == [
        "place.extra: asked True, recorded None"
    ]
    raised = [attempt("place", params={"density": 0.4}, metrics={"placement_density": 0.46})]
    assert flow.applied_problems(raised, {"place": {"density": 0.4}}) == [
        "place.density: asked 0.4, SiPath used 0.46"
    ]
    # True is not 1: a boolean asked for must be recorded as a boolean.
    flagged = [attempt("place", params={"timing_driven": 1})]
    assert flow.applied_problems(flagged, {"place": {"timing_driven": True}})
    # A step a stopped flow never reached is the flow check's business.
    assert flow.applied_problems([], asked, completed=False) == []
    # In a flow that ran to its end, a parametrised step without an attempt in
    # the chain leaves nothing to compare with, and that is a problem itself.
    assert flow.applied_problems([attempt("signoff")], asked) == [
        "place: no attempt of the step is in the selected chain"
    ]
    assert flow.applied_problems([attempt("signoff")], {"place": {}}) == []


def test_integers_are_compared_exactly():
    ran = [attempt("place", params={"seed": 1234567891})]
    assert flow.applied_problems(ran, {"place": {"seed": 1234567890}}) == [
        "place.seed: asked 1234567890, recorded 1234567891"
    ]
    assert flow.applied_problems(ran, {"place": {"seed": 1234567891}}) == []


def test_a_parameter_type_that_is_not_a_name_is_refused_and_not_an_error():
    knobs = [{"name": "place.density", "type": "number", "min": 0.3, "max": 0.9}]
    schemas = {"place": {"properties": {"density": {"type": [{"odd": 1}, "string"]}}}}
    problems = flow.knob_problems(knobs, [], schemas, ["place"])
    assert problems and "SiPath takes ['string']" in problems[0]


def test_provenance_keeps_what_decides_comparability():
    graph = {
        "pdk": "sky130A",
        "provenance": {
            "kind": "docker",
            "id": "sha256:aa",
            "platform": "linux/arm64",
            "threads": 12,
            "cpus": None,
            "sipath": {"version": "0.1.0", "code_digest": "b2"},
            "pdk_release": {"version": "8afc", "match": True},
            "binary": "/somewhere/openroad",
        },
    }
    assert flow.provenance_of(graph) == {
        "runtime": "docker",
        "image": "sha256:aa",
        "platform": "linux/arm64",
        "threads": 12,
        "cpus": None,
        "sipath": {"version": "0.1.0", "code": "b2"},
        "pdk": {"name": "sky130A", "release": "8afc"},
        "pdk_match": True,
    }
    assert flow.provenance_of({})["image"] is None


def test_flow_names_reads_either_spelling():
    opened = {"flow": [{"step": "synth"}, {"name": "place"}, "junk", {"other": 1}]}
    assert flow.flow_names(opened) == ["synth", "place"]
    assert flow.flow_names({}) == []
