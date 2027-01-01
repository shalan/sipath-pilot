# SPDX-License-Identifier: Apache-2.0
"""The execution loop against the simulated worker (plan sections 4, 5 and 14)."""

from __future__ import annotations

import dataclasses

import pytest

from pilot.canonical import canonical_bytes, digest_bytes
from pilot.contracts import check_record
from pilot.contracts.registry import contract_identity
from pilot.controller.engine import Engine, EngineError, PreflightFailed, freeze
from pilot.controller.store import CampaignStore
from pilot.workers.base import WorkerError
from support.harness import (
    Campaign,
    check_invariants,
    fault,
    grid,
    manifest,
    scripted,
    variant,
)

STOP = {"kind": "stop", "reason": "done"}


@pytest.fixture
def campaign(tmp_path):
    def make(policy=None, record=None, sim=None, **changes):
        record = record or manifest(**changes)
        return Campaign(tmp_path, record, policy or grid(), sim)

    return make


def faulty(tmp_path, steps, *extra):
    return fault(tmp_path / "scripts", steps, *extra)


def script(tmp_path, steps):
    return scripted(tmp_path / "scripts", steps)


# -- a clean run -----------------------------------------------------------


def test_a_grid_campaign_runs_from_baseline_to_nomination(campaign):
    run = campaign(grid(points=5))
    state = run.run()
    assert state.nomination == {"attempt": "var.3", "reason": "stopped", "improved": True}
    assert run.kinds()[:6] == [
        "campaign_frozen",
        "preflight",
        "reservation",
        "dispatch",
        "completion",
        "baseline",
    ]
    assert run.kinds()[-1] == "nomination"
    grades = [(e["attempt"], e["payload"]["outcome"]) for e in run.of("visible_grade")]
    assert grades == [
        ("var.1", "neutral"),  # the baseline's own density
        ("var.2", "improved"),
        ("var.3", "improved"),  # the simulated optimum
        ("var.4", "regressed"),
        ("var.5", "regressed"),
    ]
    assert state.charged == {
        "turns": 6,
        "proposals": 5,
        "promotions": 5,
        "trials": 6,
        "cpu_seconds": 72.0,
        "wall_seconds": 24.0,
    }
    assert check_invariants(run) == state


def test_persist_before_dispatch(campaign):
    """Every job the worker started was reserved, with its lease, in an earlier event."""
    run = campaign(grid(points=3))
    run.run()
    reserved = {}
    for event in run.events():
        if event["kind"] == "reservation":
            reserved[event["attempt"]] = event["payload"]["lease"]
            assert event["reservation"]["trials"] == 1
        if event["kind"] == "dispatch":
            assert event["payload"]["lease"] == reserved[event["attempt"]]
    assert sorted(job["lease"] for job in run.jobs()) == sorted(reserved.values())
    for event in run.of("reservation")[1:]:
        assert event["parent_attempt"] and event["idempotency_key"]
        assert event["reservation"] == {"proposals": 1, "promotions": 1, "trials": 1}


def test_every_record_the_ledger_cites_is_stored_and_valid(campaign):
    run = campaign(grid(points=3))
    run.run()
    store = run.store()
    expect = {
        "observation": "pilot.observation/v1",
        "proposal": "pilot.proposal/v1",
        "result": "pilot.result/v1",
        "execution": "pilot.execution/v1",
    }
    seen = set()
    for event in store.events():
        assert check_record(event, "pilot.ledger-event/v1") == []
        for member, contract in expect.items():
            name = event["payload"].get(member)
            if name is not None:
                assert check_record(store.get_record(name), contract) == [], (event["kind"], member)
                seen.add(member)
        for member in ("reply", "report"):
            if member in event["payload"]:
                assert store.has_object(event["payload"][member])
    assert seen == set(expect)
    store.close()


def test_the_reply_is_kept_exactly_as_received(campaign):
    run = campaign(grid(points=1))
    run.run()
    store = run.store()
    event = run.of("proposal")[0]
    raw = store.get_bytes(event["payload"]["reply"])
    assert digest_bytes(raw) == event["payload"]["reply"]
    # The grid policy does not write canonical JSON; the record's identity does not depend on it.
    proposal = store.get_record(event["payload"]["proposal"])
    assert canonical_bytes(proposal) != raw and raw.startswith(b'{"schema":"pilot.proposal/v1"')
    store.close()


def test_the_same_campaign_run_twice_writes_the_same_ledger(tmp_path):
    heads = []
    for name in ("one", "two"):
        run = Campaign(tmp_path / name, manifest(), grid(points=3))
        heads.append(run.run().head)
    assert heads[0] == heads[1]


def test_live_state_equals_a_replay_of_the_ledger(campaign):
    run = campaign(grid(points=3))
    live = run.run()
    assert dataclasses.asdict(live) == dataclasses.asdict(run.state())


def test_two_policies_are_served_the_same_first_observation(tmp_path):
    first = []
    for name, policy in (
        ("grid", grid(points=2)),
        ("script", scripted(tmp_path / "s", [variant(0.5), STOP])),
    ):
        run = Campaign(tmp_path / name, manifest(), policy)
        run.run()
        first.append(run.of("observation")[0]["payload"]["observation"])
    assert first[0] == first[1]


def test_an_observation_reports_the_previous_result_and_a_granted_read(campaign, tmp_path):
    run = campaign(
        script(
            tmp_path,
            [
                {"kind": "read", "target": "base.0/sta/setup"},
                variant(0.6),
                {"kind": "abstain", "reason": "thinking"},
                STOP,
            ],
        )
    )
    state = run.run()
    first, second, third, fourth = run.observations()
    assert "last" not in first and "read" not in first
    assert first["parent"] == {"run": "run-1", "graph": "g-base.0", "attempt": "base.0"}
    assert [knob["name"] for knob in first["legal_actions"]["knobs"]] == ["place.density"]
    assert second["read"]["target"] == "base.0/sta/setup" and second["read"]["content"]
    assert second["last"] == {
        "request": "req-0001",
        "attempt": "req-0001.reply.0",
        "outcome": "read",
    }
    assert "read" not in third
    assert third["last"]["outcome"] == "improved" and third["last"]["attempt"] == "var.1"
    assert third["last"]["metrics"] == third["metrics"], "the improvement is the new incumbent"
    assert third["parent"]["attempt"] == "var.1"
    assert fourth["last"]["outcome"] == "abstained"
    assert first["remaining"]["turns"] - fourth["remaining"]["turns"] == 3
    assert state.nomination["reason"] == "stopped"
    outcomes = [result["outcome"] for result in run.results()]
    assert outcomes == ["baseline", "read", "improved", "abstained", "stopped"]
    check_invariants(run)


def test_the_episode_ends_when_a_budget_runs_out(campaign, tmp_path):
    turns = campaign(
        script(tmp_path, [{"kind": "abstain", "reason": "wait"}] * 9),
        **{"task/budgets": {"max_turns": 3, "max_proposals": 3, "max_promotions": 3}},
    )
    assert turns.run().nomination == {"attempt": "base.0", "reason": "budget", "improved": False}
    assert turns.state().charged["turns"] == 3


def test_a_promotion_limit_stops_dispatch(tmp_path):
    run = Campaign(
        tmp_path,
        manifest(**{"task/budgets": {"max_turns": 24, "max_proposals": 6, "max_promotions": 2}}),
        grid(points=5),
    )
    state = run.run()
    assert state.nomination["reason"] == "budget"
    assert state.charged["promotions"] == 2 and len(run.jobs()) == 3


def test_the_episode_deadline_counts_charged_wall_time(tmp_path):
    record = manifest(**{"measurement/timeouts": {"step_seconds": 5, "episode_seconds": 10}})
    run = Campaign(tmp_path, record, grid(points=5))
    state = run.run()
    assert state.nomination["reason"] == "deadline"
    assert state.charged["wall_seconds"] >= 10


# -- the conformance table of plan section 5 --------------------------------


def test_invalid_json_is_a_format_rejection_with_one_bounded_correction(campaign, tmp_path):
    run = campaign(faulty(tmp_path, [{"raw": "{not json"}, {"action": variant(0.6)}]))
    state = run.run()
    rejection = run.of("rejection")[0]
    assert rejection["payload"]["class"] == "format"
    assert rejection["payload"]["code"] == "format.not_json"
    assert rejection["payload"]["corrected"] is True
    assert rejection["charge"] == {"turns": 1}, "the turn is recorded and charged"
    store = run.store()
    assert store.get_bytes(rejection["payload"]["reply"]) == b"{not json"
    store.close()
    # The correction was answered within the same request, and that answer ran.
    assert run.of("proposal")[0]["request"] == rejection["request"]
    assert run.of("visible_grade")[0]["payload"]["outcome"] == "improved"
    assert state.charged["turns"] == 3
    results = {result["attempt"]: result for result in run.results()}
    refused = results["req-0001.reply.0"]
    assert (refused["outcome"], refused["rejection_code"]) == ("rejected_format", "format.not_json")
    assert "idempotency_key" not in refused
    check_invariants(run)


@pytest.mark.parametrize(
    ("step", "code", "pointer"),
    [
        ({"raw": "[1, 2]"}, "format.not_object", None),
        ({"raw": '{"schema": "pilot.proposal/v1", "schema": "x"}'}, "format.duplicate_key", None),
        ({"raw": '{"schema": "pilot.ready/v1"}'}, "format.unknown_schema", "/schema"),
        ({"raw": '{"value": NaN}'}, "format.non_finite_number", None),
        ({"size": 70000}, "format.too_large", None),
        ({"action": variant(0.6), "override": {"note": "x"}}, "format.schema_violation", None),
        ({"action": variant(0.6), "override": {"parent": None}}, "format.schema_violation", None),
        ({"action": {"kind": "shell", "command": "ls"}}, "format.schema_violation", "/action"),
        ({"action": {"kind": "sdc", "period": 12}}, "format.schema_violation", "/action"),
        ({"action": variant([0.6])}, "format.schema_violation", "/action/value"),
    ],
)
def test_every_malformed_reply_is_a_format_rejection(campaign, tmp_path, step, code, pointer):
    run = campaign(faulty(tmp_path, [step]))
    run.run()
    payload = run.of("rejection")[0]["payload"]
    assert (payload["class"], payload["code"]) == ("format", code)
    if pointer is not None:
        assert payload["pointer"] == pointer
    assert not run.of("reservation")[1:], "nothing was dispatched for it"
    check_invariants(run)


def test_only_one_correction_is_allowed_per_request(campaign, tmp_path):
    run = campaign(faulty(tmp_path, [{"raw": "bad"}, {"raw": "worse"}, {"action": STOP}]))
    run.run()
    first, second = run.of("rejection")
    assert first["request"] == second["request"] == "req-0001"
    assert (first["payload"]["corrected"], second["payload"]["corrected"]) == (True, False)
    assert (first["payload"]["correction"], second["payload"]["correction"]) == (0, 1)
    assert [result["attempt"] for result in run.results()][1:3] == [
        "req-0001.reply.0",
        "req-0001.reply.1",
    ], "the attempt before the correction is preserved"
    following = run.observations()[1]
    assert following["last"] == {
        "request": "req-0001",
        "outcome": "rejected_format",
        "rejection_code": "format.not_json",
    }


def test_no_correction_when_the_manifest_allows_none(campaign, tmp_path):
    limits = {"max_reply_bytes": 65536, "reply_deadline_seconds": 30, "max_corrections": 0}
    run = campaign(faulty(tmp_path, [{"raw": "bad"}, {"action": STOP}]), **{"task/limits": limits})
    run.run()
    assert run.of("rejection")[0]["payload"]["corrected"] is False
    assert len(run.observations()) == 2


STALE = {"run": "run-1", "graph": "g-old", "attempt": "base.0"}


@pytest.mark.parametrize(
    ("step", "code", "pointer"),
    [
        ({"action": variant(0.6), "override": {"parent": STALE}}, "policy.stale_parent", "/parent"),
        ({"action": variant(0.95)}, "policy.value_out_of_bounds", "/action/value"),
        ({"action": variant("area", "synth.strategy")}, "policy.knob_not_allowed", "/action/knob"),
        (
            {"action": variant(12.0, "sdc.clock_period")},
            "policy.constraint_change",
            "/action/knob",
        ),
        (
            {"action": {"kind": "read", "target": "grader/private/sdc"}},
            "policy.path_not_allowed",
            "/action/target",
        ),
        (
            {"action": variant(0.6), "override": {"request": "req-0000"}},
            "policy.unknown_request",
            "/request",
        ),
        ({"action": variant(0.6), "override": {"role": "router"}}, "policy.role_mismatch", "/role"),
        (
            {"action": variant(0.6), "override": {"campaign": "other"}},
            "policy.unknown_request",
            "/campaign",
        ),
    ],
)
def test_a_forbidden_proposal_is_rejected_before_any_dispatch(
    campaign, tmp_path, step, code, pointer
):
    run = campaign(faulty(tmp_path, [step, {"action": STOP}]))
    run.run()
    rejection = run.of("rejection")[0]
    assert rejection["payload"]["class"] == "policy"
    assert (rejection["payload"]["code"], rejection["payload"]["pointer"]) == (code, pointer)
    assert "charge" not in rejection, "the turn was charged when the proposal arrived"
    assert [job["record"]["attempt"] for job in run.jobs()] == ["base.0"]
    refused = run.results()[1]
    assert (refused["outcome"], refused["rejection_class"]) == ("rejected_policy", "policy")
    assert refused["idempotency_key"]
    check_invariants(run)


def test_an_exact_repeat_is_dispatched_once_and_answered_from_the_ledger(campaign, tmp_path):
    run = campaign(
        faulty(tmp_path, [{"action": variant(0.6)}, {"repeat": True, "then": [{"action": STOP}]}])
    )
    state = run.run()
    first, repeat, stop = run.of("proposal")
    assert repeat["payload"]["duplicate_of"] == "var.1"
    assert repeat["payload"]["proposal"] == first["payload"]["proposal"]
    assert repeat["idempotency_key"] == first["idempotency_key"]
    assert repeat["request"] == stop["request"] == "req-0002"
    assert len(run.of("reservation")) == 2 and len(run.jobs()) == 2, "baseline and one variant"
    assert not run.of("rejection")
    assert state.charged["turns"] == 3, "the repeat still cost a turn"
    assert state.nomination["reason"] == "stopped"


def test_a_reused_key_with_changed_content_is_rejected(campaign, tmp_path):
    run = campaign(
        faulty(
            tmp_path,
            [
                {"action": variant(0.6), "override": {"idempotency_key": "same-key"}},
                {"action": variant(0.7), "override": {"idempotency_key": "same-key"}},
                {"action": STOP},
            ],
        )
    )
    run.run()
    assert run.rejection_codes() == ["policy.key_reuse_conflict"]
    assert [job["record"]["config"] for job in run.jobs() if job["record"]["config"]] == [
        {"place.density": 0.6}
    ]


QUICK = {"max_reply_bytes": 65536, "reply_deadline_seconds": 0.4, "max_corrections": 1}


def test_a_silent_policy_is_charged_the_turn_and_the_episode_ends(campaign, tmp_path):
    run = campaign(
        faulty(tmp_path, [{"action": variant(0.6)}, {"hang": True}]), **{"task/limits": QUICK}
    )
    state = run.run()
    assert run.rejection_codes() == ["infrastructure.policy_timeout"]
    rejection = run.of("rejection")[0]
    assert rejection["charge"] == {"turns": 1}
    assert state.nomination == {"attempt": "var.1", "reason": "protocol_error", "improved": True}
    assert run.results()[-1]["outcome"] == "timed_out"
    assert len(run.jobs()) == 2, "the work accepted before the loss is kept, and not repeated"
    check_invariants(run)


def test_a_policy_that_exits_mid_episode_is_a_protocol_loss(campaign, tmp_path):
    run = campaign(faulty(tmp_path, [{"exit": 9}]))
    state = run.run()
    assert run.rejection_codes() == ["infrastructure.policy_lost"]
    assert state.nomination == {"attempt": "base.0", "reason": "protocol_error", "improved": False}
    assert run.results()[-1]["outcome"] == "infrastructure_error"


def test_a_flood_of_replies_only_spends_the_turn_budget(campaign, tmp_path):
    flood = {"raw": "noise", "then": [{"raw": "noise"}] * 400}
    run = campaign(faulty(tmp_path, [flood]))
    state = run.run()
    assert state.nomination == {"attempt": "base.0", "reason": "budget", "improved": False}
    assert state.charged["turns"] == 24 and len(run.of("rejection")) == 24
    assert len(run.jobs()) == 1
    check_invariants(run)


def test_stderr_noise_does_not_disturb_the_protocol(campaign, tmp_path):
    run = campaign(faulty(tmp_path, [{"stderr": "{not json", "action": variant(0.6)}]))
    run.run()
    assert not run.of("rejection")
    assert (run.root / "campaign" / "policy" / "stderr.log").read_text() == "{not json\n"


# -- worker faults ---------------------------------------------------------


def with_fault(campaign, tmp_path, *faults, steps=None, **sim):
    steps = steps or [variant(0.6), STOP]
    config = {"optimum": {"place.density": 0.6}, "faults": list(faults), **sim}
    return campaign(script(tmp_path, steps), sim=config)


def test_a_transient_failure_is_retried_once_with_both_histories_kept(campaign, tmp_path):
    run = with_fault(
        campaign,
        tmp_path,
        {
            "attempt": "var.1",
            "kind": "fail",
            "code": "infrastructure.worker_lost",
            "transient": True,
        },
    )
    state = run.run()
    first, retry = run.of("reservation")[1:]
    assert retry["attempt"] == "var.1.r1" and retry["payload"]["retry_of"] == "var.1"
    assert retry["payload"]["purpose"] == "retry"
    assert retry["idempotency_key"] == first["idempotency_key"]
    assert retry["payload"]["lease"] != first["payload"]["lease"]
    results = {result["attempt"]: result for result in run.results()}
    assert results["var.1"]["outcome"] == "infrastructure_error"
    assert results["var.1"]["rejection_code"] == "infrastructure.worker_lost"
    assert results["var.1.r1"]["retry_of"] == "var.1"
    assert results["var.1.r1"]["outcome"] == "improved"
    assert state.incumbent == "var.1.r1"
    assert state.charged["proposals"] == 1 and state.charged["trials"] == 3
    check_invariants(run)


def test_a_second_failure_is_final(campaign, tmp_path):
    transient = {"kind": "fail", "code": "infrastructure.tool_error", "transient": True}
    run = with_fault(
        campaign,
        tmp_path,
        {"attempt": "var.1", **transient},
        {"attempt": "var.1.r1", **transient},
    )
    state = run.run()
    assert [e["attempt"] for e in run.of("reservation")] == ["base.0", "var.1", "var.1.r1"]
    assert state.incumbent == "base.0"
    following = run.observations()[1]["last"]
    assert following == {
        "request": "req-0001",
        "attempt": "var.1.r1",
        "outcome": "infrastructure_error",
        "rejection_code": "infrastructure.tool_error",
    }
    check_invariants(run)


def test_a_failure_that_is_not_transient_is_not_retried(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "fail", "transient": False})
    run.run()
    assert [e["attempt"] for e in run.of("reservation")] == ["base.0", "var.1"]
    completion = run.of("completion")[1]
    assert completion["payload"]["status"] == "failed"
    assert completion["payload"]["transient"] is False
    assert completion["charge"] == {
        "proposals": 1,
        "trials": 1,
        "cpu_seconds": 12.0,
        "wall_seconds": 4.0,
    }, "a failed job is still charged what it used"


def test_a_hung_job_is_cancelled_at_the_step_deadline(campaign, tmp_path):
    record = manifest(**{"measurement/timeouts": {"step_seconds": 20, "episode_seconds": 14400}})
    run = Campaign(
        tmp_path,
        record,
        script(tmp_path, [variant(0.6), STOP]),
        {"faults": [{"attempt": "var.1", "kind": "hang"}]},
    )
    run.run()
    cancellation = run.of("cancellation")[0]
    assert cancellation["payload"]["reason"] == "deadline"
    completion = run.of("completion")[1]
    assert completion["payload"]["status"] == "timed_out"
    assert completion["payload"]["code"] == "infrastructure.step_timeout"
    assert next(j for j in run.jobs() if j["record"]["attempt"] == "var.1")["state"] == "cancelled"
    assert [e["attempt"] for e in run.of("reservation")] == ["base.0", "var.1"], "no retry"
    assert run.results()[1]["outcome"] == "timed_out"
    check_invariants(run)


def test_a_failed_check_never_replaces_the_incumbent(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "check_fail", "check": "drc"})
    state = run.run()
    grade = run.of("visible_grade")[0]["payload"]
    assert (grade["outcome"], grade["incumbent"], grade["log_gain"]) == (
        "check_failed",
        False,
        None,
    )
    assert grade["failed_checks"] == ["drc"] and grade["level"] == "L0"
    assert state.incumbent == "base.0" and state.nomination["improved"] is False
    result = run.results()[1]
    assert (result["rejection_class"], result["rejection_code"]) == (
        "engineering",
        "engineering.check_failed",
    )


def test_a_regression_is_an_engineering_rejection(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, steps=[variant(0.6), variant(0.9), STOP])
    run.run()
    improved, regressed = (e["payload"] for e in run.of("visible_grade"))
    assert improved["incumbent"] is True and regressed["incumbent"] is False
    assert regressed["reference"] == "var.1" and regressed["log_gain"] < -0.002
    assert run.results()[2]["rejection_code"] == "engineering.regression"
    assert run.of("reservation")[2]["payload"]["config"] == {"place.density": 0.9}


def test_a_violated_rule_in_the_simulation_fails_its_check(campaign, tmp_path):
    run = with_fault(
        campaign,
        tmp_path,
        steps=[variant(0.9), STOP],
        violations=[{"knob": "place.density", "above": 0.85, "check": "sta.setup"}],
    )
    run.run()
    assert run.of("visible_grade")[0]["payload"]["failed_checks"] == ["sta.setup"]


def test_an_unqualified_baseline_ends_the_episode_without_a_candidate(campaign, tmp_path):
    run = with_fault(
        campaign, tmp_path, {"attempt": "base.0", "kind": "check_fail", "check": "lvs"}
    )
    state = run.run()
    baseline = run.of("baseline")[0]["payload"]
    assert baseline["eligible"] is False and baseline["failed_checks"] == ["lvs"]
    nomination = run.of("nomination")[0]
    assert "attempt" not in nomination
    assert nomination["payload"] == {"reason": "unqualified_baseline", "improved": False}
    assert not run.of("observation"), "no policy turn is spent on it"
    assert state.incumbent is None
    assert run.results()[0]["outcome"] == "check_failed"


def test_a_baseline_that_cannot_run_ends_the_episode(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "base.0", "kind": "fail", "transient": False})
    state = run.run()
    assert state.nomination == {"attempt": None, "reason": "infrastructure", "improved": False}
    assert state.baseline is None


def test_a_baseline_gets_the_same_single_retry(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "base.0", "kind": "fail", "transient": True})
    state = run.run()
    assert state.baseline == "base.0.r1" and state.nomination["reason"] == "stopped"
    assert run.of("reservation")[1]["reservation"] == {"trials": 1}
    check_invariants(run)


def test_a_malformed_report_is_a_tool_error_not_a_result(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "bad_report"})
    run.run()
    completion = run.of("completion")[1]["payload"]
    assert (completion["status"], completion["code"]) == ("failed", "infrastructure.tool_error")
    assert not run.of("visible_grade")


def test_a_lost_submit_reply_does_not_start_a_second_job(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "submit_error"})
    state = run.run()
    assert run.worker.submissions.count(run.of("reservation")[1]["payload"]["lease"]) == 1
    assert [e["attempt"] for e in run.of("reservation")] == ["base.0", "var.1"]
    assert [e["attempt"] for e in run.of("dispatch")] == ["base.0", "var.1"]
    assert state.incumbent == "var.1"
    check_invariants(run)


def test_a_job_the_worker_forgot_is_lost_and_retried_under_a_new_lease(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "forget"})
    state = run.run()
    lost = run.of("completion")[1]["payload"]
    assert (lost["status"], lost["code"]) == ("failed", "infrastructure.worker_lost")
    assert state.incumbent == "var.1.r1"
    check_invariants(run)
    # The job ran and nobody can say for how long: the times are unknown, not zero.
    store = run.store()
    result = store.get_record(lost["result"])
    store.close()
    assert result["execution"] == {"status": "lost", "exit_code": None}
    assert (result["costs"]["trials"], result["costs"]["cpu_seconds"]) == (1, None)
    assert result["costs"]["wall_seconds"] is None
    assert "cpu_seconds" not in run.of("completion")[1]["charge"]


def test_work_with_the_wrong_identity_is_quarantined_and_never_rerun(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "corrupt"})
    state = run.run()
    finding = run.of("reconciliation")[0]["payload"]
    assert finding["finding"] == "quarantined"
    completion = run.of("completion")[1]["payload"]
    assert completion["status"] == "quarantined" and completion["transient"] is False
    assert [e["attempt"] for e in run.of("reservation")] == ["base.0", "var.1"]
    assert not run.of("dispatch")[1:], "it was never adopted as dispatched"
    assert state.incumbent == "base.0"
    check_invariants(run)


def test_a_candidate_that_does_not_advance_is_not_charged_a_promotion(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "no_promotion"})
    state = run.run()
    assert run.of("completion")[1]["payload"]["promoted"] is False
    assert "promotions" not in state.charged and state.charged["proposals"] == 1


class Unreachable:
    """A worker that stops answering after a number of calls."""

    def __init__(self, inner, calls):
        self.inner, self.calls, self.name = inner, calls, inner.name

    def __getattr__(self, name):
        method = getattr(self.inner, name)

        def call(*args):
            self.calls -= 1
            if self.calls < 0:
                raise WorkerError("unreachable", transient=True)
            return method(*args)

        return call


def test_an_unreachable_worker_stops_the_run_and_resume_finishes_it(campaign, tmp_path):
    run = campaign(script(tmp_path, [variant(0.6), STOP]), sim={"duration_polls": 3})
    real = run.worker
    run.worker = Unreachable(real, calls=8)
    with pytest.raises(EngineError, match=r"stopped answering|cannot say"):
        run.run()
    assert not run.state().closed
    run.worker = real
    state = run.run()
    assert state.nomination["reason"] == "stopped" and state.incumbent == "var.1"
    finding = run.of("reconciliation")[0]
    assert finding["attempt"] == "var.1" and finding["payload"]["finding"] == "reattached"
    assert [e["attempt"] for e in run.of("dispatch")].count("var.1") == 1
    # The restarted policy replays its script, so the same point runs again as a new
    # attempt under a new key. The interrupted job itself was adopted, not repeated.
    assert [job["record"]["attempt"] for job in run.jobs()].count("var.1") == 1
    check_invariants(run)


# -- operator cancel -------------------------------------------------------


def test_cancel_stops_the_running_job_and_nominates_the_incumbent(campaign, tmp_path):
    run = campaign(script(tmp_path, [variant(0.6), variant(0.5), STOP]), sim={"duration_polls": 4})
    polls = {"count": 0}
    real_poll = run.worker.poll

    def poll(job):
        polls["count"] += 1
        if polls["count"] == 10:  # during the second variant
            run.cancel = True
        return real_poll(job)

    run.worker.poll = poll
    state = run.run()
    assert run.of("cancellation")[0]["payload"]["reason"] == "operator"
    assert run.of("cancellation")[0]["attempt"] == "var.2"
    assert run.of("completion")[-1]["payload"]["status"] == "cancelled"
    assert state.nomination == {"attempt": "var.1", "reason": "cancelled", "improved": True}
    last = run.results()[-1]
    assert last["outcome"] == "cancelled" and "rejection_class" not in last
    check_invariants(run)


def test_cancel_during_the_baseline_ends_without_a_candidate(campaign, tmp_path):
    run = campaign(script(tmp_path, [STOP]), sim={"duration_polls": 4})
    real_poll = run.worker.poll

    def poll(job):
        run.cancel = True
        return real_poll(job)

    run.worker.poll = poll
    state = run.run()
    assert state.nomination == {"attempt": None, "reason": "cancelled", "improved": False}
    assert run.of("completion")[0]["payload"]["status"] == "cancelled"
    assert [e["attempt"] for e in run.of("reservation")] == ["base.0"]
    check_invariants(run)


def test_cancel_forgoes_a_pending_retry(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "fail", "transient": True})
    real_poll = run.worker.poll

    def poll(job):
        status = real_poll(job)
        run.cancel = status.state == "failed"
        return status

    run.worker.poll = poll
    state = run.run()
    assert state.nomination["reason"] == "cancelled"
    assert "var.1.r1" not in state.attempts


# -- preflight -------------------------------------------------------------


@pytest.mark.parametrize(
    ("override", "pointer"),
    [
        ({"threads_per_trial": 8}, "/threads_per_trial"),
        ({"host_arch": "x86_64", "container_arch": "x86_64"}, "/container_arch"),
        ({"emulated": True}, "/emulated"),
        ({"images": [{"name": "eda-tools", "digest": "sha256:" + "0" * 64}]}, "/images/0/digest"),
    ],
)
def test_a_changed_environment_refuses_the_run_and_names_the_field(campaign, override, pointer):
    run = campaign(sim={"environment": override})
    with pytest.raises(PreflightFailed) as caught:
        run.run()
    assert pointer in caught.value.mismatch
    for value in override.values():
        if not isinstance(value, bool | list):
            assert str(value) not in str(caught.value), "the report names fields, not values"
    preflight = run.of("preflight")[0]["payload"]
    assert preflight["ok"] is False and pointer in preflight["mismatch"]
    assert preflight["handshake"] == "skipped"
    assert run.kinds() == ["campaign_frozen", "preflight"], "nothing ran"
    assert run.jobs() == []


@pytest.mark.parametrize(
    ("policy", "outcome"),
    [
        (lambda t: grid(build="9.9.9"), "mismatch"),
        (lambda t: grid(name="someone-else"), "mismatch"),
        (lambda t: faulty(t, [], "--ready", "garbage"), "invalid"),
        (lambda t: faulty(t, [], "--ready", "exit"), "lost"),
        (lambda t: faulty(t, [], "--ready", "pilot.policy/v2"), "mismatch"),
        (lambda t: [str(t / "no-such-policy")], "lost"),
    ],
)
def test_a_policy_that_is_not_the_pinned_build_is_refused(campaign, tmp_path, policy, outcome):
    run = campaign(policy(tmp_path))
    with pytest.raises(PreflightFailed) as caught:
        run.run()
    assert caught.value.handshake == outcome and caught.value.mismatch == []
    assert run.of("preflight")[0]["payload"]["handshake"] == outcome
    assert run.jobs() == []


def test_a_slow_handshake_is_refused(campaign, tmp_path):
    run = campaign(faulty(tmp_path, [], "--ready", "silent"), **{"task/limits": QUICK})
    with pytest.raises(PreflightFailed) as caught:
        run.run()
    assert caught.value.handshake == "timeout"


def test_freeze_needs_a_declared_seed_and_an_objective(tmp_path):
    store = CampaignStore.create(tmp_path / "a", manifest())
    with pytest.raises(EngineError, match="seed"):
        freeze(store, 7)
    freeze(store, 2)
    with pytest.raises(EngineError, match="already frozen"):
        freeze(store, 2)
    assert store.events()[0]["payload"] == {"seed": 2, "contracts": contract_identity()}
    store.close()
    bare = manifest()
    del bare["measurement"]["objective"]
    store = CampaignStore.create(tmp_path / "b", bare)
    with pytest.raises(EngineError, match="objective"):
        freeze(store, 1)
    with pytest.raises(EngineError, match="not frozen"):
        Engine(store, None, ["x"]).run()
    store.close()


def test_a_nominated_campaign_is_not_run_again(campaign):
    run = campaign(grid(points=1))
    first = run.run()
    count = first.count
    assert run.run().count == count, "not even a preflight is added"


# -- revision 2 of the contracts: execution status, unknown times, revision ---


def test_every_result_states_its_execution_and_all_six_costs(campaign, tmp_path):
    read = {"kind": "read", "target": "base.0/sta/setup"}
    run = with_fault(campaign, tmp_path, steps=[read, variant(0.6), STOP])
    run.run()
    by_outcome = {result["outcome"]: result for result in run.results()}
    assert set(by_outcome) >= {"baseline", "improved", "read", "stopped"}
    for result in run.results():
        assert check_record(result) == [], result["attempt"]
        assert set(result["costs"]) == {
            "turns",
            "proposals",
            "promotions",
            "trials",
            "cpu_seconds",
            "wall_seconds",
        }
    assert by_outcome["baseline"]["execution"] == {"status": "succeeded", "exit_code": 0}
    assert "idempotency_key" not in by_outcome["baseline"], "the baseline answers no request"
    assert by_outcome["improved"]["execution"] == {"status": "succeeded", "exit_code": 0}
    assert by_outcome["read"]["execution"] == {"status": "not_dispatched", "exit_code": None}
    assert by_outcome["read"]["costs"]["trials"] == 0
    assert by_outcome["read"]["costs"]["cpu_seconds"] == 0, "nothing ran: zero is known"


def test_a_time_the_worker_did_not_report_is_unknown_not_zero(campaign, tmp_path):
    fault = {"attempt": "var.1", "kind": "unmetered", "times": ["cpu_seconds"]}
    run = with_fault(campaign, tmp_path, fault)
    run.run()
    completion = run.of("completion")[1]
    assert "cpu_seconds" not in completion["charge"] and completion["charge"]["wall_seconds"] > 0
    result = next(r for r in run.results() if r["attempt"] == "var.1")
    assert result["costs"]["cpu_seconds"] is None
    assert result["costs"]["wall_seconds"] == completion["charge"]["wall_seconds"]
    check_invariants(run)


def test_a_flow_that_exits_with_an_error_has_not_succeeded(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "bad_exit", "exit_code": 3})
    state = run.run()
    completion = run.of("completion")[1]["payload"]
    assert (completion["status"], completion["code"]) == ("failed", "infrastructure.tool_error")
    result = next(r for r in run.results() if r["attempt"] == "var.1")
    assert result["outcome"] == "infrastructure_error"
    assert result["execution"] == {"status": "failed", "exit_code": 3}
    assert state.incumbent == "base.0", "its report is never graded"
    check_invariants(run)


def test_a_failed_job_records_its_exit_status(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "fail", "transient": False})
    run.run()
    result = next(r for r in run.results() if r["attempt"] == "var.1")
    assert result["execution"] == {"status": "failed", "exit_code": 1}


def test_a_step_timeout_is_told_apart_from_a_reply_timeout(campaign, tmp_path):
    run = with_fault(campaign, tmp_path, {"attempt": "var.1", "kind": "hang"})
    run.run()
    result = next(r for r in run.results() if r["attempt"] == "var.1")
    assert (result["outcome"], result["rejection_code"]) == (
        "timed_out",
        "infrastructure.step_timeout",
    )
    assert result["execution"]["status"] == "timed_out"
    assert "idempotency_key" in result


def test_a_ledger_of_another_contract_revision_is_not_continued(campaign, monkeypatch):
    run = campaign(grid(points=2))
    assert run.kinds() == ["campaign_frozen"]
    assert run.of("campaign_frozen")[0]["payload"]["contracts"] == contract_identity()
    other = {"revision": contract_identity()["revision"] + 1, "digest": "sha256:" + "0" * 64}
    monkeypatch.setattr("pilot.controller.engine.contract_identity", lambda: other)
    with pytest.raises(EngineError, match="contract revision"):
        run.run()
    assert run.kinds() == ["campaign_frozen"], "nothing is appended under another revision"
    monkeypatch.undo()
    assert run.run().closed


def test_remaining_reports_a_token_budget_as_one_member():
    from pilot.controller.budget import Budget

    limits = {"max_turns": 4, "max_proposals": 2, "max_promotions": 1, "max_tokens": 1000}
    budget = Budget(limits, charged={"turns": 1, "tokens_in": 300, "tokens_out": 50})
    assert budget.remaining() == {"turns": 3, "proposals": 2, "promotions": 1, "tokens": 650}
